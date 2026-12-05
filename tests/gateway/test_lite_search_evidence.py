import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent.turn_search_evidence import apply_search_evidence, search_kind, search_request


def test_chinese_adjacent_btc_symbol_uses_the_quote_guard():
    assert search_kind("看下btc最新行情") == "btc"
    assert search_kind("继续搜索比特币实时价格") == "btc"
    assert search_kind("调研后量子加密，及其应用场景") == "research"


@pytest.mark.parametrize(
    ("kind", "outcome", "expected"),
    [
        ("research", {"success": False, "error": "HTTP 429"}, "调用失败，触发限流"),
        ("research", {"success": False, "error": "HTTP 403"}, "权限或凭据错误"),
        ("research", {"success": False, "error": "timed out"}, "请求超时"),
        ("health", {"success": True, "data": {"web": []}}, "返回为空"),
        ("health", {"success": True, "data": {"web": [{"title": "fixture"}]}}, "返回 1 条结果"),
        ("btc", {"success": True, "data": {"web": [{"description": "2025年 $10,000"}]}}, "未能核实 BTC 实时价格"),
        ("research", None, "本轮未执行联网搜索"),
    ],
)
def test_final_reply_uses_only_results_from_current_turn(kind, outcome, expected):
    old = {"success": True, "data": {"web": [{"title": "historical"}]}}
    history = [
        {"role": "user", "content": "earlier request"},
        {"role": "assistant", "tool_calls": [{"id": "old", "function": {"name": "web_search"}}]},
        {"role": "tool", "tool_call_id": "old", "content": json.dumps(old)},
        {"role": "user", "content": "current request"},
    ]
    if outcome is not None:
        history += [
            {"role": "assistant", "tool_calls": [{"id": "new", "function": {"name": "web_search"}}]},
            {"role": "tool", "tool_call_id": "new", "content": json.dumps(outcome)},
        ]
    token = search_request.set(kind)
    try:
        rendered = apply_search_evidence("都正常，实时价格 $12345。", history)
    finally:
        search_request.reset(token)
    assert expected in rendered
    assert "$12345" not in rendered


def test_gemini_compatible_tool_loop_and_configured_search_fallback(tmp_path, monkeypatch):
    from agent import web_search_registry
    from agent.web_search_provider import WebSearchProvider
    from run_agent import AIAgent
    import httpx

    sent = []
    providers_called = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send_json(self, data, status=200):
            payload = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            name = self.path.removeprefix("/")
            if name not in {"fixture-primary", "fixture-backup"}:
                self._send_json({}, 404)
                return
            providers_called.append(name)
            self._send_json({}, 429 if name == "fixture-primary" else 403)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self.path.endswith("/chat/completions"):
                self._send_json({}, 404)
                return
            if payload.get("stream"):
                self._send_json({}, 400)
                return
            sent.append(payload)
            if payload.get("tool_choice") == {"type": "function", "function": {"name": "web_search"}}:
                message = {"role": "assistant", "tool_calls": [{
                    "id": "fixture-call", "type": "function",
                    "function": {"name": "web_search", "arguments": '{"query":"fixture primary failure"}'},
                }]}
                reason = "tool_calls"
            else:
                message = {"role": "assistant", "content": "我查过了，搜索完全正常。"}
                reason = "stop"
            self._send_json({
                "id": "fixture-response", "object": "chat.completion", "created": 0, "model": payload["model"],
                "choices": [{"index": 0, "finish_reason": reason, "message": message}],
            })

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "web:\n  search_backend: fixture-primary\n  search_fallback_backends: [fixture-backup]\n"
        "  keyless_rescue: false\n", encoding="utf-8",
    )

    class FixtureProvider(WebSearchProvider):
        def __init__(self, name):
            self._name = name

        @property
        def name(self):
            return self._name

        def is_available(self):
            return True

        def search(self, query, limit=5):
            response = httpx.get(f"{url}/{self.name}")
            return {"success": False, "error": f"HTTP {response.status_code}"}

    for provider in ("fixture-primary", "fixture-backup"):
        web_search_registry.register_provider(FixtureProvider(provider))

    token = search_request.set("research")
    try:
        agent = AIAgent(
            model="fixture", provider="custom", base_url=f"{url}/v1", api_key="fixture",
            api_mode="chat_completions", enabled_toolsets=["web"], quiet_mode=True,
            skip_memory=True, skip_context_files=True, max_iterations=4,
        )
        agent._disable_streaming = True
        reply = agent.run_conversation("联网搜索合成案例")
    finally:
        search_request.reset(token)
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    assert providers_called == ["fixture-primary", "fixture-backup"]
    assert len(sent) == 2
    assert sent[1]["messages"][-1]["tool_call_id"] == "fixture-call"
    assert "调用失败，触发限流" in reply["final_response"]
    assert reply["messages"][-1]["content"] == reply["final_response"]
    assert "完全正常" not in reply["final_response"]
