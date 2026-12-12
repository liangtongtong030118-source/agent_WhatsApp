"""FastAPI 后端：接收 Chatwoot Agent Bot Webhook → 消息防抖聚合 → RAG 检索 → 大模型回复 → 转人工。

核心逻辑：
1. 只处理 message_type=incoming 且非私有的客户消息，其余（客服回复、备注、活动流）直接忽略；
2. 同一会话的消息先进入防抖队列，窗口期内连续多条消息合并成一次提问，避免逐条回复、节省 Token；
3. 接入人工（会话已有 assignee）或本地标记为 human 时直接跳过，保证「人工接管防抢话」；
4. 命中人工关键词或知识库无命中时，发送转人工话术并 toggle_status=open，同时落库统计。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from core.chatwoot_api import ChatwootClient, ChatwootError
from core.config_manager import ensure_data_dirs, load_config, load_prompt
from core.db_logger import (
    detect_intent,
    get_conversation_mode,
    init_db,
    make_summary,
    mark_handoff,
    set_conversation_mode,
    touch_inquiry,
    update_inquiry_summary,
)
from core.kb_engine import KBEngine
from core.llm_client import LLMClient, LLMError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("whatsapp.backend")

_KB: KBEngine | None = None
_KB_LOCK = threading.Lock()


def get_kb() -> KBEngine:
    """进程内单例，避免每条消息重复加载 Embedding 模型。"""
    global _KB
    with _KB_LOCK:
        if _KB is None:
            _KB = KBEngine()
        return _KB


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def _normalize_message_type(value: Any) -> str:
    """Chatwoot Webhook 用 incoming/outgoing 字符串，REST API 用 0/1 整数。"""
    text = str(value).strip().lower()
    if text in ("0", "incoming"):
        return "incoming"
    if text in ("1", "outgoing"):
        return "outgoing"
    return text


def _clean_phone(raw: Any) -> str:
    text = str(raw or "").split("@")[0].strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return ""
    return ("+" + digits) if text.startswith("+") else digits


def _extract_assignee(conversation: dict | None) -> dict:
    """提取「人工」客服；Chatwoot 会把 Agent Bot 自己放进 assignee，必须排除。"""
    if not isinstance(conversation, dict):
        return {}
    meta = conversation.get("meta") or {}
    candidate = conversation.get("assignee") or (meta.get("assignee") if isinstance(meta, dict) else None)
    if not isinstance(candidate, dict) or not candidate.get("id"):
        return {}

    assignee_type = str(
        candidate.get("type") or conversation.get("assignee_type") or (meta.get("assignee_type") if isinstance(meta, dict) else "")
    ).lower()
    if assignee_type in ("agent_bot", "agentbot", "bot"):
        return {}
    return candidate


def _conversation_status(conversation: dict | None) -> str:
    if not isinstance(conversation, dict):
        return ""
    return str(conversation.get("status") or "").lower()


def _match_handoff_keyword(text: str, keywords: list[str]) -> str:
    """英文关键词按单词边界匹配，中文按子串匹配，避免 agent 命中 management 之类误判。"""
    lowered = (text or "").lower()
    for keyword in keywords:
        word = str(keyword or "").strip().lower()
        if not word:
            continue
        if word.isascii():
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
                return keyword
        elif word in lowered:
            return keyword
    return ""


def _is_small_talk(text: str, patterns: list[str]) -> bool:
    """仅当整条消息除去寒暄/礼貌用语外无其他实质内容时才视为纯寒暄。"""
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff\u0600-\u06ff]+", " ", (text or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > 30:
        return False

    remainder = cleaned
    matched = False
    # 优先匹配较长短语（如 thank you / السلام عليكم），再匹配单词
    sorted_patterns = sorted((str(p or "").strip().lower() for p in patterns), key=len, reverse=True)
    for item in sorted_patterns:
        if not item:
            continue
        if item.isascii():
            new_rem, count = re.subn(rf"(?<!\w){re.escape(item)}(?!\w)", " ", remainder)
        else:
            count = 1 if item in remainder else 0
            new_rem = remainder.replace(item, " ") if count else remainder
        if count:
            matched = True
            remainder = new_rem

    return matched and not remainder.strip()


# 重复投递去重（Chatwoot 偶发重试）
_SEEN_LOCK = asyncio.Lock()
_SEEN_MESSAGES: dict[str, float] = {}
_SEEN_TTL = 600


async def _is_duplicate(message_id: Any) -> bool:
    if not message_id:
        return False
    key = str(message_id)
    async with _SEEN_LOCK:
        now = time.time()
        for existing, stamp in list(_SEEN_MESSAGES.items()):
            if now - stamp > _SEEN_TTL:
                _SEEN_MESSAGES.pop(existing, None)
        if key in _SEEN_MESSAGES:
            return True
        _SEEN_MESSAGES[key] = now
        return False


# --------------------------------------------------------------------------- #
# 防抖队列
# --------------------------------------------------------------------------- #
class MessageDebouncer:
    """同一会话的连续消息聚合后再处理：窗口内最后一条消息后 delay 秒触发，最长等待 max_wait 秒。"""

    def __init__(self, handler, window: float, max_wait: float):
        self._handler = handler
        self._window = window
        self._max_wait = max(max_wait, window)
        self._buffers: dict[str, dict] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def update_timings(self, window: float, max_wait: float) -> None:
        self._window = max(0.5, float(window))
        self._max_wait = max(float(max_wait), self._window)

    async def push(self, key: str, message: dict) -> None:
        now = time.monotonic()
        buffer = self._buffers.setdefault(key, {"messages": [], "first_at": now})
        buffer["messages"].append(message)

        running = self._tasks.pop(key, None)
        if running and not running.done():
            running.cancel()

        elapsed = now - buffer["first_at"]
        delay = max(0.0, min(self._window, self._max_wait - elapsed))
        self._tasks[key] = asyncio.create_task(self._wait_and_flush(key, delay))

    async def _wait_and_flush(self, key: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        self._tasks.pop(key, None)
        buffer = self._buffers.pop(key, None)
        if not buffer or not buffer["messages"]:
            return
        try:
            await self._handler(key, buffer["messages"])
        except Exception:  # noqa: BLE001 - 单条会话失败不影响服务
            logger.exception("处理会话 %s 时发生未捕获异常", key)

    async def shutdown(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._buffers.clear()


async def _handle_batch(conversation_id: str, batch: list[dict]) -> None:
    await asyncio.to_thread(process_batch, conversation_id, batch)


def _debounce_conf() -> tuple[float, float]:
    conf = load_config().get("debounce") or {}
    return float(conf.get("window_seconds") or 4.0), float(conf.get("max_wait_seconds") or 15.0)


debouncer = MessageDebouncer(_handle_batch, 4.0, 15.0)


# --------------------------------------------------------------------------- #
# 业务处理
# --------------------------------------------------------------------------- #
def _human_owns(conversation_id: str, conversation: dict) -> bool:
    """判断会话是否已由人工接管（并顺带同步本地状态）。"""
    conv = str(conversation_id)
    status = _conversation_status(conversation)

    if status == "resolved":
        set_conversation_mode(conv, "ai", "会话已解决，恢复 AI 自动回复")
        return True
    if get_conversation_mode(conv) == "human":
        return True

    assignee = _extract_assignee(conversation)
    if assignee:
        name = assignee.get("name") or assignee.get("id")
        set_conversation_mode(conv, "human", f"已分配给客服 {name}")
        return True
    return False


def _agent_took_over(client: ChatwootClient, conversation_id: str) -> bool:
    """调用大模型期间人工可能已经介入，发送前再确认一次（防抢话）。"""
    if get_conversation_mode(str(conversation_id)) == "human":
        return True
    try:
        conversation = client.get_conversation(conversation_id)
    except ChatwootError:
        return False
    if _conversation_status(conversation) == "resolved":
        return True
    return bool(_extract_assignee(conversation))


def _do_handoff(
    client: ChatwootClient,
    cfg: dict,
    prompt_cfg: dict,
    conversation_id: str,
    contact_id: str,
    phone: str,
    customer_name: str,
    user_text: str,
    reason: str,
) -> None:
    """发送转人工话术 + 私有备注，变更会话状态并落库。"""
    message = str(prompt_cfg.get("handoff_message") or "").strip() or "已为您转接人工客服，请稍候。"
    try:
        client.send_message(conversation_id, message)
    except ChatwootError as exc:
        logger.error("发送转人工话术失败：%s", exc)

    behavior = cfg.get("behavior") or {}
    if behavior.get("send_handoff_note", True):
        try:
            client.send_message(
                conversation_id,
                f"[AI 转人工] 原因：{reason}\n客户原话：{make_summary(user_text, 300)}",
                private=True,
            )
        except ChatwootError as exc:
            logger.warning("发送转人工备注失败：%s", exc)

    try:
        client.toggle_status(conversation_id, "open")
    except ChatwootError as exc:
        logger.error("变更会话状态为 open 失败：%s", exc)

    assignee_id = (cfg.get("chatwoot") or {}).get("human_assignee_id")
    if assignee_id:
        try:
            client.assign(conversation_id, assignee_id)
        except ChatwootError as exc:
            logger.warning("分配客服失败：%s", exc)

    label = (cfg.get("chatwoot") or {}).get("handoff_label")
    if label:
        try:
            client.add_labels(conversation_id, [str(label)])
        except ChatwootError as exc:
            logger.warning("添加标签失败：%s", exc)

    set_conversation_mode(conversation_id, "human", reason)

    try:
        touch_inquiry(
            conversation_id=conversation_id,
            contact_id=contact_id,
            phone=phone,
            customer_name=customer_name,
            text=user_text,
            ai_replied=False,
        )
        mark_handoff(conversation_id, reason=reason, note=make_summary(user_text, 300))
        update_inquiry_summary(conversation_id, summary=make_summary(user_text), intent=detect_intent(user_text))
    except Exception:  # noqa: BLE001 - 落库失败不影响回复
        logger.exception("写入转人工记录失败")

    logger.info("[转人工] conv=%s 原因=%s", conversation_id, reason)


def process_batch(conversation_id: str, batch: list[dict]) -> None:
    """处理聚合后的一批客户消息（在独立线程中执行，避免阻塞事件循环）。"""
    cfg = load_config()
    prompt_cfg = load_prompt()
    behavior = cfg.get("behavior") or {}

    if not behavior.get("enable_auto_reply", True):
        logger.info("[跳过] 自动回复已关闭 | conv=%s", conversation_id)
        return

    last = batch[-1]
    conversation = last.get("conversation") or {}
    sender = last.get("sender") or {}
    contact = (conversation.get("meta") or {}).get("sender") or sender or {}

    if _human_owns(conversation_id, conversation):
        logger.info("[跳过] 会话已由人工接管或已解决 | conv=%s", conversation_id)
        return

    user_text = "\n".join(
        str(item.get("content") or "").strip() for item in batch if str(item.get("content") or "").strip()
    )
    if not user_text:
        return

    phone = _clean_phone(
        contact.get("phone_number")
        or sender.get("phone_number")
        or contact.get("identifier")
        or sender.get("identifier")
    )
    customer_name = str(contact.get("name") or sender.get("name") or "")
    contact_id = str(sender.get("id") or contact.get("id") or "")
    logger.info("[处理] conv=%s phone=%s 消息数=%s", conversation_id, phone or "-", len(batch))

    client = ChatwootClient(cfg)
    kb = get_kb()

    # 1) 多轮历史（去掉当前防抖批次的尾部 user 消息，并剔除历史里的兜底/转人工话术，避免模型照抄）
    history: list[dict] = []
    if behavior.get("use_history", True):
        try:
            keep_n = int((cfg.get("llm") or {}).get("history_messages") or 8)
            history = client.conversation_history(conversation_id, limit=max(10, keep_n + len(batch) + 4))
            batch_contents = {str(item.get("content") or "").strip() for item in batch}
            removed = 0
            while history and history[-1]["role"] == "user" and removed < len(batch):
                if history[-1]["content"].strip() in batch_contents or removed == 0:
                    history.pop()
                    removed += 1
                else:
                    break
        except ChatwootError as exc:
            logger.warning("获取会话历史失败：%s", exc)

        canned = [
            str(prompt_cfg.get("fallback_reply") or "").strip()[:40],
            str(prompt_cfg.get("handoff_message") or "").strip()[:40],
        ]
        canned = [item for item in canned if item]
        if canned:
            history = [
                item for item in history
                if not (item.get("role") == "assistant" and any(text in item.get("content", "") for text in canned))
            ]

    # 2) 人工关键词
    keyword = _match_handoff_keyword(user_text, behavior.get("handoff_keywords") or [])

    # 3) RAG 检索
    hits: list[dict] = []
    try:
        rag = cfg.get("rag") or {}
        hits = kb.search(
            user_text,
            top_k=int(rag.get("top_k") or 4),
            threshold=float(rag.get("similarity_threshold") or 0.0),
        )
    except Exception:  # noqa: BLE001 - 知识库异常时降级为无上下文回答
        logger.exception("知识库检索失败，本次降级为无资料回答")

    small_talk = _is_small_talk(user_text, behavior.get("small_talk_patterns") or [])

    handoff_reason = ""
    if keyword:
        handoff_reason = f"命中人工关键词：{keyword}"
    elif not hits and not small_talk and behavior.get("auto_handoff_on_no_knowledge", True):
        handoff_reason = "知识库未命中，无法自动回答"

    if handoff_reason:
        _do_handoff(
            client, cfg, prompt_cfg, conversation_id, contact_id, phone, customer_name, user_text, handoff_reason
        )
        return

    # 4) 生成回复
    context = kb.build_context(hits)
    try:
        result = LLMClient(cfg).generate_reply(
            question=user_text, context=context, history=history, prompt=prompt_cfg
        )
        reply = str(result.get("reply") or "").strip()
    except LLMError as exc:
        logger.error("大模型调用失败：%s", exc)
        reply = ""
    if not reply:
        reply = str(prompt_cfg.get("fallback_reply") or "").strip() or "抱歉，我们稍后回复您。"

    # 5) 发送前再次确认无人接管
    if _agent_took_over(client, conversation_id):
        logger.warning("[防抢话] 人工已接管，丢弃本次自动回复 | conv=%s", conversation_id)
        return

    try:
        client.send_message(conversation_id, reply)
        logger.info("[已回复] conv=%s 命中%s条资料 | %s", conversation_id, len(hits), make_summary(reply, 80))
    except ChatwootError as exc:
        logger.error("发送回复失败：%s", exc)
        return

    try:
        touch_inquiry(
            conversation_id=conversation_id,
            contact_id=contact_id,
            phone=phone,
            customer_name=customer_name,
            text=user_text,
            ai_replied=True,
        )
        update_inquiry_summary(
            conversation_id, summary=make_summary(user_text), intent=detect_intent(user_text)
        )
    except Exception:  # noqa: BLE001 - 落库失败不影响回复
        logger.exception("写入询盘记录失败")


# --------------------------------------------------------------------------- #
# 应用生命周期
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_data_dirs()
    init_db()
    window, max_wait = _debounce_conf()
    global debouncer
    debouncer = MessageDebouncer(_handle_batch, window, max_wait)
    cfg = load_config()
    logger.info(
        "服务启动 | 模型=%s | 相似度阈值=%s | 防抖窗口=%ss | 最长等待=%ss",
        (cfg.get("llm") or {}).get("model"),
        (cfg.get("rag") or {}).get("similarity_threshold"),
        window,
        max_wait,
    )
    if not str((cfg.get("llm") or {}).get("api_key") or "").strip():
        logger.warning("未配置大模型 API Key：AI 回复将使用兜底话术，请在管理后台「Prompt 与模型配置」填写。")
    yield
    await debouncer.shutdown()


app = FastAPI(title="WhatsApp AI 客服后端", version="1.0.0", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    """后端没有可视化界面，这里给出各端口的入口，避免误以为服务挂了。"""
    return """
    <!doctype html>
    <html lang="zh-CN"><head><meta charset="utf-8"><title>WhatsApp AI 客服后端</title>
    <style>body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:760px;margin:56px auto;padding:0 20px;color:#1f2328;line-height:1.7}
    code{background:#f3f4f6;padding:2px 6px;border-radius:4px}h1{font-size:22px}li{margin:6px 0}
    a{color:#0b6bcb;text-decoration:none}a:hover{text-decoration:underline}</style></head>
    <body>
      <h1>WhatsApp AI 客服后端（运行中）</h1>
      <p>本端口只提供 API，没有可视化界面。以下入口都在同一台机器上：</p>
      <ul>
        <li>管理后台（知识库 / Prompt / 询盘看板）：<a href="http://127.0.0.1:8501" target="_blank">http://127.0.0.1:8501</a></li>
        <li>Chatwoot 客服系统：<a href="http://localhost:3000" target="_blank">http://localhost:3000</a></li>
        <li>接口文档（Swagger）：<a href="/docs" target="_blank">/docs</a></li>
        <li>健康检查：<a href="/health" target="_blank">/health</a></li>
        <li>Chatwoot 回调地址：<code>http://host.docker.internal:8000/webhook/chatwoot</code></li>
      </ul>
    </body></html>
    """


@app.get("/health")
async def health() -> dict:
    cfg = load_config()
    try:
        initialised = get_kb() is not None
    except Exception:  # noqa: BLE001 - 未初始化时不影响健康检查
        initialised = False
    stats = await asyncio.to_thread(lambda: get_kb().stats()) if initialised else {}
    return {
        "status": "ok",
        "llm_model": (cfg.get("llm") or {}).get("model"),
        "similarity_threshold": (cfg.get("rag") or {}).get("similarity_threshold"),
        "kb_chunks": stats.get("chunks", 0),
        "kb_sources": stats.get("sources", 0),
        "kb_error": stats.get("error"),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.post("/webhook/chatwoot")
async def chatwoot_webhook(request: Request) -> JSONResponse:
    cfg = load_config()
    secret = str((cfg.get("chatwoot") or {}).get("webhook_secret") or "").strip()
    if secret:
        supplied = (
            request.headers.get("x-webhook-secret")
            or request.query_params.get("secret")
            or request.headers.get("x-chatwoot-secret")
            or ""
        )
        if not hmac.compare_digest(str(supplied), secret):
            raise HTTPException(status_code=401, detail="invalid webhook secret")

    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="invalid json payload")

    event = str(payload.get("event") or "")

    # 会话状态变更：人工接管 / 关闭后恢复 AI
    if event in {"conversation_updated", "conversation_opened", "conversation_resolved", "conversation_status_changed"}:
        conversation = payload.get("conversation") or payload.get("payload") or {}
        conversation_id = str(conversation.get("id") or payload.get("conversation_id") or "")
        if conversation_id:
            if _conversation_status(conversation) == "resolved":
                set_conversation_mode(conversation_id, "ai", "会话已解决")
            elif _extract_assignee(conversation):
                assignee = _extract_assignee(conversation)
                set_conversation_mode(
                    conversation_id, "human", f"会话分配给 {assignee.get('name') or assignee.get('id')}"
                )
        return JSONResponse({"status": "ignored", "reason": "conversation_event"})

    if event != "message_created":
        return JSONResponse({"status": "ignored", "reason": f"event={event or 'unknown'}"})

    if payload.get("private"):
        return JSONResponse({"status": "ignored", "reason": "private_note"})

    if _normalize_message_type(payload.get("message_type")) != "incoming":
        return JSONResponse({"status": "ignored", "reason": "not_incoming"})

    sender = payload.get("sender") or {}
    if sender and str(sender.get("type") or "").lower() not in ("contact", ""):
        return JSONResponse({"status": "ignored", "reason": "sender_not_contact"})

    content = str(payload.get("content") or "").strip()
    if not content:
        return JSONResponse({"status": "ignored", "reason": "empty_content"})

    if await _is_duplicate(payload.get("id")):
        return JSONResponse({"status": "ignored", "reason": "duplicate"})

    conversation = payload.get("conversation") or {}
    conversation_id = str(conversation.get("id") or payload.get("conversation_id") or "")
    if not conversation_id:
        return JSONResponse({"status": "ignored", "reason": "missing_conversation_id"})

    window, max_wait = _debounce_conf()
    debouncer.update_timings(window, max_wait)
    await debouncer.push(conversation_id, payload)
    return JSONResponse(
        {
            "status": "queued",
            "conversation_id": conversation_id,
            "debounce_window": window,
        }
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend_api:app", host="0.0.0.0", port=8000, reload=False)
