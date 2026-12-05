import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from scripts.qpc_receipt import QPCWriter


@pytest.fixture
def qpc_server():
    state = {'records': [], 'posts': 0, 'mode': 'success'}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, code=0):
            body = json.dumps({'code': code, 'data': data}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?')[0]
            if path.endswith('/fields'):
                self.reply({'items': [{'field_name': k, 'type': 1} for k in ['个人知识类型', '标题', '原始记录', '状态']]})
            elif path.endswith('/records'):
                self.reply({'items': state['records']})
            else:
                record = dict(state['records'][0])
                if state['mode'] == 'mismatch':
                    record['fields'] = {**record['fields'], '标题': 'wrong'}
                self.reply({'record': record})

        def do_POST(self):
            state['posts'] += 1
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if state['mode'] == 'denied':
                self.reply({}, code=99991672)
                return
            record = {'record_id': 'test-record', **body}
            state['records'].append(record)
            if state['mode'] == 'lost_reply':
                self.close_connection = True
                return
            self.reply({'record': record})
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}', timeout=2) as client:
            yield client, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize('mode', ['success', 'lost_reply', 'denied', 'mismatch'])
def test_real_http_requires_readback_and_never_blindly_reposts(qpc_server, tmp_path, mode):
    client, state = qpc_server
    state['mode'] = mode
    writer = QPCWriter(client, 'isolated-app', 'isolated-table', tmp_path)
    fields = {'个人知识类型': '事实C', '标题': 'test', '原始记录': 'isolated content', '状态': '待整理'}
    result = writer.write(fields)
    assert result['status'] == ('confirmed' if mode == 'success' else 'pending_confirmation')
    if mode != 'success':
        assert result['request_id'] and not result.get('record_id')
    result = writer.write(fields)
    assert state['posts'] == 1
    assert result['status'] == ('pending_confirmation' if mode in {'denied', 'mismatch'} else 'confirmed')


@pytest.mark.asyncio
async def test_feishu_qpc_admission_delivery_and_durable_receipt(qpc_server, tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    import gateway.run as gateway_run
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from plugins.platforms.feishu.adapter import FeishuAdapter

    client, state = qpc_server
    state['mode'] = 'lost_reply'
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("FEISHU_ALLOWED_USERS", "ou_fixture_allowed")
    monkeypatch.setenv("FEISHU_UNAUTHORIZED_DM", "ignore")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    (tmp_path / "config.yaml").write_text("lite_tasks:\n  enabled: true\n", encoding="utf-8")

    @contextmanager
    def fixture_writer(_env_file, journal):
        yield QPCWriter(client, "isolated-app", "isolated-table", journal)

    monkeypatch.setattr("scripts.qpc_receipt.open_qpc_writer", fixture_writer)
    runner = gateway_run.GatewayRunner(GatewayConfig())
    adapter = FeishuAdapter(PlatformConfig(enabled=True, typing_indicator=False))
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="fixture-response"))
    adapter.set_message_handler(runner._handle_message)
    runner.adapters[Platform.FEISHU] = adapter
    runner._run_agent = AsyncMock(side_effect=AssertionError("QPC bypasses the model"))

    def event(message_id, text, user_id="ou_fixture_allowed", quote=None):
        return MessageEvent(
            text=text, message_id=message_id, reply_to_message_id=quote,
            source=SessionSource(platform=Platform.FEISHU, chat_id=user_id, user_id=user_id, chat_type="dm"),
        )

    async def deliver(message):
        await adapter.handle_message(message)
        while adapter._background_tasks:
            await asyncio.gather(*list(adapter._background_tasks))

    await deliver(event("forbidden", "QPC：不得写入", "ou_fixture_other"))
    assert state["posts"] == 0
    await deliver(event("one", "QPC：字面正文\n原样保留"))
    assert "待确认" in adapter.send.await_args.kwargs["content"]
    await deliver(event("one", "QPC：字面正文\n原样保留"))
    assert state["posts"] == 1
    await deliver(event("two", "录入 QPC", quote="one"))
    assert state["posts"] == 1
    delivered = adapter.send.await_args.kwargs["content"]
    assert "已记入 QPC" in delivered and "test-record" in delivered
    await deliver(event("three", "录入 QPC", quote="foreign-message"))
    assert "哪段内容" in adapter.send.await_args.kwargs["content"]
    assert state["posts"] == 1
    with sqlite3.connect(tmp_path / "state.db") as db:
        finals = db.execute("select content, display_metadata from messages where role='assistant' order by id").fetchall()
    assert len(finals) == 3
    assert finals[1][0] == delivered
    assert json.loads(finals[1][1])["qpc_receipt"]["record_id"] == "test-record"

    with sqlite3.connect(tmp_path / "state.db") as db:
        session_id = db.execute("select session_id from messages where platform_message_id='one'").fetchone()[0]
    await runner.async_session_store.append_to_transcript(session_id, {
        "role": "user", "content": "QPC：字面正文\n原样保留", "message_id": "torn",
        "timestamp": 1796455200,
    })
    await deliver(event("torn", "QPC：字面正文\n原样保留"))
    assert state["posts"] == 1
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert db.execute("select count(*) from messages where platform_message_id='torn'").fetchone()[0] == 1
        recovered = db.execute("select content from messages where role='assistant' order by id desc limit 1").fetchone()[0]
    assert recovered == adapter.send.await_args.kwargs["content"] == delivered


def test_quoted_assistant_text_requires_a_unique_message_in_the_same_transcript():
    from types import SimpleNamespace
    from gateway.run_lite_tasks import _body_from_history

    event = SimpleNamespace(text="录入 QPC", reply_to_message_id="outbound-id", reply_to_text="试验记录")
    message = {"role": "assistant", "content": "试验记录"}
    assert _body_from_history(event, [message]) == "试验记录"
    assert _body_from_history(event, [message, message]) is None
    assert _body_from_history(event, [{"role": "user", "content": "另一段"}]) is None
