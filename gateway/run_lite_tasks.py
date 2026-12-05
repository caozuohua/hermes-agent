"""Opt-in workflows for the private Lite Feishu profile."""

import logging
import re

import httpx

from agent.turn_search_evidence import search_kind
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

_QPC_BODY = re.compile(r"^qpc[ \t]*[:：][ \t]*", re.IGNORECASE)
_QPC_CONTEXT = re.compile(
    r"^(?:(?:好|好的)[，,、\s]*)?(?:请|帮我)?(?:录入|记入|存入|写入|记录(?:到|至)?|保存(?:到|至)?)"
    r"\s*qpc[\s。！!]*$", re.IGNORECASE,
)
_AMBIGUOUS_SOURCE = re.compile(
    r"^(?:好[的啊]?|嗯[嗯嗯]?|继续|对|谢谢|确认|就这样|可以|没问题)[\s。！!]*$"
    r"|^(?:看下|查[一下]*|调研|搜索|看看|请问|什么是|怎么|如何)|[?？]$"
)


def lite_task(event, source):
    if source.platform.value != "feishu" or source.chat_type != "dm" or event.internal:
        return None
    from gateway.run import _load_gateway_config

    settings = _load_gateway_config().get("lite_tasks")
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return None
    text = (event.text or "").strip()
    if _QPC_BODY.match(text) or _QPC_CONTEXT.fullmatch(text):
        return "qpc"
    return search_kind(text)


def _body_from_history(event, history):
    raw = event.text or ""
    match = _QPC_BODY.match(raw.lstrip())
    if match:
        body = raw.lstrip()[match.end():]
        if body.strip():
            return body
        if not event.reply_to_message_id:
            return None

    quote_id = event.reply_to_message_id
    if quote_id:
        row = next((item for item in reversed(history)
                    if str(item.get("platform_message_id") or item.get("message_id") or "") == str(quote_id)), None)
        if row is None and event.reply_to_text:
            # Some delivered assistant rows have no transport ID. Require one exact match
            # in the current transcript before using the adapter's quoted text.
            matches = [item for item in history if item.get("content") == event.reply_to_text
                       and item.get("role") in {"assistant", "user"} and not item.get("tool_calls")]
            if len(matches) == 1:
                row = matches[0]
    else:
        row = next((item for item in reversed(history) if item.get("role") == "user"
                    and (not event.message_id or (item.get("platform_message_id") or item.get("message_id"))
                         != str(event.message_id))), None)
    if row is None or row.get("role") not in {"user", "assistant"} or row.get("tool_calls"):
        return None
    if (row.get("observed") or row.get("display_kind") or row.get("_compressed_summary")
            or (row.get("display_metadata") or {}).get("qpc_receipt")):
        return None
    body = row.get("content")
    if not isinstance(body, str):
        return None
    prefix = _QPC_BODY.match(body.lstrip())
    if prefix:
        body = body.lstrip()[prefix.end():]
    if not body.strip() or _QPC_CONTEXT.fullmatch(body.strip()):
        return None
    if not quote_id and _AMBIGUOUS_SOURCE.search(body.strip()):
        return None
    return body


def qpc_reply(event, history):
    """Return the final user-visible status and its durable transcript metadata."""
    body = _body_from_history(event, history)
    if body is None:
        return "要录入 QPC 的是哪段内容？请贴上正文，或引用那条消息。", {"status": "needs_source"}
    fields = {
        "个人知识类型": "事实C",
        "标题": next(line.strip() for line in body.splitlines() if line.strip())[:50],
        "原始记录": body,
        "状态": "待整理",
    }
    from scripts.qpc_receipt import open_qpc_writer

    profile = get_hermes_home()
    try:
        with open_qpc_writer(profile / ".env.lark", profile / "qpc-receipts") as writer:
            receipt = writer.write(fields)
    except (httpx.HTTPError, OSError, KeyError, ValueError, RuntimeError) as exc:
        logger.warning("QPC workflow failed before confirmation (%s)", type(exc).__name__)
        return "QPC 写入未获确认。请检查配置或接口权限后重试。", {"status": "unavailable"}
    if receipt.get("status") == "confirmed" and receipt.get("record_id"):
        return f"已记入 QPC。记录 ID：`{receipt['record_id']}`", receipt
    return f"QPC 写入待确认。请求 ID：`{receipt['request_id']}`。再次执行会先核对已有记录。", receipt


async def qpc_turn_result(runner, event, prepared, session_id):
    """Resume a torn transcript write without submitting a duplicate QPC record."""
    import asyncio
    import time

    message_id = str(event.message_id) if event.message_id else None
    history = prepared.history
    if message_id and any(
        (row.get("display_metadata") or {}).get("qpc_inbound_id") == message_id for row in history
    ):
        return None
    reply, receipt = await asyncio.to_thread(qpc_reply, event, history)
    partial_user_row = message_id and await runner.async_session_store.has_platform_message_id(session_id, message_id)
    messages = [] if partial_user_row else [runner._hmwa_user_transcript_entry(event, prepared, time.time())]
    messages.append({
        "role": "assistant", "content": reply,
        "display_metadata": {"qpc_receipt": receipt, "qpc_inbound_id": message_id},
    })
    return {"final_response": reply, "completed": True, "agent_persisted": False,
            "history_offset": 0, "messages": messages}
