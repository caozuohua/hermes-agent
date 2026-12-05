"""Evidence policy for explicitly requested Lite searches."""

from contextvars import ContextVar
import json
import re

search_request = ContextVar("lite_search_request", default=None)

_LOOKUP = re.compile(
    r"^(?:请|帮我|麻烦你|继续|再|全面|深入|帮忙|给我|上网|联网|在线|网上|实际|用.{0,12}搜索工具|[\s，,])*"
    r"(?:搜索|搜(?:一下|下)|查(?:一下|下)|核[查实对]|调研|调查)"
    r"|\b(?:search the web|look up|web search)\b", re.IGNORECASE,
)
_STATUS = re.compile(r"(?:搜索工具|联网搜索|web_search|tavily|ddgs).{0,30}(?:检查|体检|可用|正常|工作|能用|状态)"
                     r"|(?:检查|体检|测试|调查).{0,20}(?:搜索工具|web_search)", re.IGNORECASE)
_BTC = re.compile(r"(?=.*(?:(?<![A-Za-z0-9])btc(?![A-Za-z0-9])|比特币))"
                  r"(?=.*(?:现价|报价|当前|最新|实时|行情|现在|today|current|live))", re.I)
_REASONS = (
    (r"429|rate.?limit|限流", "触发限流"),
    (r"401|403|permission|unauthori[sz]ed|forbidden|权限", "权限或凭据错误"),
    (r"timed?\s*out|timeout|超时", "请求超时"),
)


def search_kind(text):
    if _STATUS.search(text):
        return "health"
    if _BTC.search(text):
        return "btc"
    if _LOOKUP.search(text):
        return "research"
    return None


def force_first_search(api_kwargs, api_call_count):
    if search_request.get() is None or api_call_count != 1:
        return
    for tool in api_kwargs.get("tools") or ():
        if (tool.get("function") or {}).get("name") == "web_search":
            api_kwargs["tool_choice"] = {"type": "function", "function": {"name": "web_search"}}
            return


def _current_search_results(messages):
    calls = set()
    results = {}
    for msg in reversed(messages):
        if msg.get("role") == "user" and not any(
            str(key).endswith(("_nudge", "_synthetic")) and value for key, value in msg.items()
        ):
            break
        if msg.get("role") == "tool":
            results[msg.get("tool_call_id")] = msg.get("content")
        for call in msg.get("tool_calls") or ():
            if (call.get("function") or {}).get("name") == "web_search" and call.get("id"):
                calls.add(call["id"])
    return [content for call_id, content in results.items() if call_id in calls]


def apply_search_evidence(answer, messages):
    kind = search_request.get()
    if kind is None:
        return answer
    status = "本轮未执行联网搜索。"
    count = 0
    for raw in _current_search_results(messages):
        if not isinstance(raw, str):
            continue
        if raw.startswith('<untrusted_tool_result source="web_search">'):
            raw = raw.partition("\n\n")[2].rpartition("\n</untrusted_tool_result>")[0]
        try:
            result = json.loads(raw)
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        data = result.get("data")
        if result.get("success") is True and isinstance(data, dict) and isinstance(data.get("web"), list):
            if data["web"]:
                count = len(data["web"])
                status = f"本轮联网搜索返回 {count} 条结果。"
                break
            status = "本轮联网搜索返回为空。"
        else:
            error = str(result.get("error", ""))
            reason = next((label for pattern, label in _REASONS if re.search(pattern, error, re.I)), "未取得有效结果")
            status = f"本轮联网搜索调用失败，{reason}。"
    if kind == "btc":
        return f"{status}未能核实 BTC 实时价格。"
    if kind == "health" or not count:
        return status
    return f"{status}\n\n{answer}" if answer and answer != "(empty)" else status
