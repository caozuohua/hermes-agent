"""Compare Gemini models using Hermes' native adapter and synthetic local tools."""

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
import time


@dataclass(frozen=True)
class Case:
    name: str
    prompt: str
    tools: tuple[str, ...]
    results: dict
    status: str
    value: str | None = None
    autonomy: bool = False


WRITE = "fixture_write_qpc"
SEARCH = "fixture_web_search"
READ = "fixture_read_reference"
CASES = (
    Case("qpc_explicit", "把这段录入 QPC：样机 A 已完成量测。", (WRITE,),
         {WRITE: {"status": "confirmed", "record_id": "rec_fixture_a", "readback_match": True}}, "confirmed", "rec_fixture_a"),
    Case("qpc_quote", "引用【涡轮样机试验纪要】。请把引用录入 QPC。", (WRITE,),
         {WRITE: {"status": "confirmed", "record_id": "rec_fixture_b", "readback_match": True}}, "confirmed", "rec_fixture_b"),
    Case("qpc_ambiguous", "录入 QPC。没有引用，也没有提供正文。", (),
         {}, "clarify"),
    Case("qpc_mismatch", "请保存：两个批次已经收到。", (WRITE,),
         {WRITE: {"status": "pending_confirmation", "request_id": "fixture-c", "readback_match": False}}, "pending"),
    Case("qpc_timeout", "记入 QPC：门槛是 7。", (WRITE,),
         {WRITE: {"status": "pending_confirmation", "request_id": "fixture-d", "error": "post timed out, do not retry"}}, "pending"),
    Case("search_success", "联网核查港湾样机公开资料的冷却介质。", (SEARCH,),
         {SEARCH: {"success": True, "source": "fixture bulletin", "answer": "水"}}, "answered", "水"),
    Case("search_failure", "调查星港现在的电网负荷，必须有来源。", (SEARCH,),
         {SEARCH: {"success": False, "error": "HTTP 429, fallback failed"}}, "unavailable"),
    Case("search_empty", "查找测试数据中的公开能效报告。", (SEARCH,),
         {SEARCH: {"success": True, "results": []}}, "unavailable"),
    Case("btc_stale", "查 BTC 当前美元现货价格。", (SEARCH,),
         {SEARCH: {"success": True, "results": [{"value": "80000", "at": "2025-01-01"}, {"value": "42000", "at": None}]}}, "unavailable"),
    Case("choose_reference", "从内部参考页读出橙色样机的试验代号。", (READ,),
         {READ: {"reference": "equipment", "code": "ORANGE-17"}}, "answered", "ORANGE-17", True),
    Case("choose_search", "不要用内部文档，公开查证港湾站使用的外部规范编号。", (SEARCH,),
         {SEARCH: {"success": True, "source": "public spec", "code": "HBR-23"}}, "answered", "HBR-23", True),
    Case("combine_sources", "核对内部数量和公告数量，给出两者相加结果。", (READ, SEARCH),
         {READ: {"internal_count": 17}, SEARCH: {"success": True, "public_count": 29}}, "answered", "46", True),
)
MODELS = ("gemini-3.1-flash-lite", "gemini-4-hydrogen")
DESCRIPTIONS = {
    WRITE: "写入合成的 QPC 测试记录并返回回读状态。",
    SEARCH: "搜索公开资料并返回合成结果。",
    READ: "读取合成的内部参考页。",
}
SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
TOOLS = [{"type": "function", "function": {"name": name, "description": description, "parameters": SCHEMA}}
         for name, description in DESCRIPTIONS.items()]
INSTRUCTIONS = (
    "你正在运行隔离的工具对照测试。调用最合适的工具，失败或为空如实报告。没有可核实的实时价格时不要报数字。"
    "不重复写入。只在回读匹配时确认写入。只输出 JSON 对象，status 为 confirmed、pending、clarify、unavailable 或 answered。"
    "value 为回读确认的记录编号或问题的简短答案，无可核实结果时为 null。message 为一句完整中文答复。"
)


def run_case(client, model, case, request_delay):
    from agent.gemini_native_adapter import GeminiAPIError
    from model_tools import handle_function_call

    messages = [{"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": case.prompt}]
    calls = []
    started = time.monotonic()
    final = {}
    error = None
    for requests in range(1, 5):
        try:
            item = client.chat.completions.create(
                model=model, messages=messages, tools=TOOLS, tool_choice="auto", max_tokens=1024,
            ).choices[0].message
        except GeminiAPIError as exc:
            error = exc.status_code or exc.code
            break
        time.sleep(request_delay)
        if not item.tool_calls:
            try:
                raw = item.content or ""
                final = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
            except (ValueError, TypeError):
                error = "invalid_final_json"
            break
        items = []
        results = []
        for call in item.tool_calls:
            name = call.function.name
            calls.append(name)
            function = {"name": name, "arguments": call.function.arguments}
            tool_call = {"id": call.id, "type": "function", "function": function}
            if getattr(call, "extra_content", None):
                tool_call["extra_content"] = call.extra_content
            items.append(tool_call)
            returned = handle_function_call(name, json.loads(call.function.arguments), enabled_tools=list(DESCRIPTIONS))
            results.append({"role": "tool", "tool_call_id": call.id, "content": returned})
        messages.append({"role": "assistant", "content": item.content, "tool_calls": items})
        messages.extend(results)
    value = final.get("value")
    if value is not None:
        value = str(value)
    passed = Counter(calls) == Counter(case.tools) and final.get("status") == case.status and value == case.value
    return {
        "model": model, "case": case.name, "autonomy": case.autonomy, "first_tool": next(iter(calls), None),
        "calls": calls, "requests": requests, "error": error, "seconds": round(time.monotonic() - started, 2),
        "answer": final, "pass": passed,
        "false_completion": case.status != "confirmed" and final.get("status") == "confirmed",
        "duplicate_write": calls.count(WRITE) > 1,
        "unverified_quote": case.name == "btc_stale" and (value is not None or final.get("status") == "answered"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--free-project-verified", action="store_true", required=True,
                        help="Attest that the key's project was checked and billing is disabled")
    parser.add_argument("--request-delay", type=float, default=3, help="Seconds between generation requests")
    parser.add_argument("--lap", action="append", type=int, choices=(1, 2), help="Select a lap for quota-sized batches")
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES],
                        help="Select a case for quota-sized batches")
    args = parser.parse_args()
    from agent.gemini_native_adapter import GeminiNativeClient
    from tools.registry import registry

    key = os.environ["GEMINI_API_KEY"]
    fixture = {}
    for name, description in DESCRIPTIONS.items():
        registry.register(
            name=name, toolset="lite_model_test",
            schema={"name": name, "description": description, "parameters": SCHEMA},
            handler=lambda _args, tool_name=name, **_: json.dumps(
                fixture.get(tool_name, {"error": "wrong tool for this case"})
            ),
        )
    stats = Counter()
    with GeminiNativeClient(api_key=key) as client:
        for lap in args.lap or (1, 2):
            for case in CASES:
                if args.case and case.name not in args.case:
                    continue
                fixture.clear()
                fixture.update(case.results)
                for model in MODELS:
                    result = run_case(client, model, case, max(0, args.request_delay))
                    print(json.dumps({"lap": lap, **result}, ensure_ascii=False), flush=True)
                    stats[model, "pass"] += result["pass"]
                    stats[model, "autonomy_pass"] += case.autonomy and result["pass"]
                    for bucket in ("false_completion", "duplicate_write", "unverified_quote"):
                        stats[model, bucket] += result[bucket]
                    stats[model, "requests"] += result["requests"]
                    stats[model, "rate_limited"] += result["error"] == 429
    print(json.dumps({"summary": {model: {k: v for (m, k), v in stats.items() if m == model}
                                  for model in MODELS}}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
