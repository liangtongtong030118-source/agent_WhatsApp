"""FastAPI 后端：接收 Chatwoot Agent Bot Webhook → 消息防抖聚合 → RAG 检索 → 大模型回复 → 转人工。

核心逻辑：
1. 只处理 message_type=incoming 且非私有的客户消息，其余（客服回复、备注、活动流）直接忽略；
2. 同一会话的消息先进入防抖队列，窗口期内连续多条消息合并成一次提问，避免逐条回复、节省 Token；
3. 接入人工（会话已有 assignee）或本地标记为 human 时直接跳过，保证「人工接管防抢话」；
4. 命中人工关键词或知识库无命中时，发送转人工话术并 toggle_status=open，同时落库统计。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from core.chatwoot_api import ChatwootClient, ChatwootError
from core.config_manager import ensure_data_dirs, load_ad_mappings, load_config, load_prompt
from core.db_logger import (
    detect_intent,
    format_inbox_label,
    get_conversation_mode,
    has_sent_video,
    init_db,
    make_summary,
    mark_handoff,
    mark_video_sent,
    normalize_phone,
    set_conversation_mode,
    touch_inquiry,
    update_inquiry_summary,
)
from core.kb_engine import KBEngine
from core.llm_client import LLMClient, LLMError
from core.video_manager import (
    extract_video_tag,
    find_video_by_name,
    format_video_menu,
    list_videos,
    match_ad_mapping,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("whatsapp.backend")

_KB: KBEngine | None = None
_KB_LOCK = threading.Lock()
_CONV_LOCKS: dict[str, threading.Lock] = {}
_CONV_LOCKS_GUARD = threading.Lock()
_INBOX_CACHE: dict[str, tuple[str, float]] = {}
_INBOX_CACHE_LOCK = threading.Lock()
_INBOX_CACHE_TTL = 300.0
_INBOX_MISS_TTL = 60.0


def get_kb() -> KBEngine:
    """进程内单例，避免每条消息重复加载 Embedding 模型。"""
    global _KB
    with _KB_LOCK:
        if _KB is None:
            _KB = KBEngine()
        return _KB


def _get_conv_lock(conversation_id: str) -> threading.Lock:
    """同一会话串行处理，避免上一批还在调大模型时下一批并发抢跑或重复转人工。"""
    key = str(conversation_id)
    with _CONV_LOCKS_GUARD:
        lock = _CONV_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CONV_LOCKS[key] = lock
        return lock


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


def _was_unassigned(payload: dict) -> bool:
    """检测 Chatwoot conversation_updated 事件是否由人工主动取消分配。"""
    changed = payload.get("changed_attributes")
    if not isinstance(changed, list):
        return False
    for entry in changed:
        if isinstance(entry, dict) and "assignee_id" in entry:
            change = entry["assignee_id"]
            if isinstance(change, dict) and change.get("previous_value") and not change.get("current_value"):
                return True
    return False


def _describe_attachments(attachments: Any) -> str:
    if not isinstance(attachments, list) or not attachments:
        return ""
    type_map = {
        "image": "图片",
        "audio": "语音/音频",
        "video": "视频",
        "file": "文件/文档",
        "location": "位置",
        "fallback": "附件",
        "contact": "联系人名片",
        "share": "分享内容",
        "ig_reel": "短视频",
    }
    labels: list[str] = []
    for item in attachments:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("file_type") or "file").lower()
        labels.append(type_map.get(raw, raw))
    return "、".join(dict.fromkeys(labels)) if labels else "附件"


def _verify_webhook_secret(request: Request, raw_body: bytes, secret: str) -> bool:
    """兼容 Chatwoot 原生 HMAC 签名与自定义 Header / Query Secret。"""
    # 1) Chatwoot 原生签名：X-Chatwoot-Signature + X-Chatwoot-Timestamp
    signature = request.headers.get("x-chatwoot-signature")
    timestamp = request.headers.get("x-chatwoot-timestamp")
    if signature and timestamp:
        signed_payload = timestamp.encode("utf-8") + b"." + raw_body
        expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
        supplied_sig = signature.strip()
        if supplied_sig.lower().startswith("sha256="):
            supplied_sig = supplied_sig[7:].strip()
        if hmac.compare_digest(supplied_sig.lower(), expected.lower()):
            return True

    # 2) 自定义 Header 或 URL query ?secret=
    supplied = (
        request.headers.get("x-webhook-secret")
        or request.query_params.get("secret")
        or request.headers.get("x-chatwoot-secret")
        or ""
    )
    return bool(supplied) and hmac.compare_digest(str(supplied), secret)


def _extract_inbox(payload: dict | None, conversation: dict | None) -> tuple[str, str]:
    """从 Webhook 消息或会话中提取 (inbox_id, inbox_name)。"""
    inbox_candidates = []
    if isinstance(payload, dict) and isinstance(payload.get("inbox"), dict):
        inbox_candidates.append(payload["inbox"])
    if isinstance(conversation, dict):
        if isinstance(conversation.get("inbox"), dict):
            inbox_candidates.append(conversation["inbox"])
        meta = conversation.get("meta")
        if isinstance(meta, dict) and isinstance(meta.get("inbox"), dict):
            inbox_candidates.append(meta["inbox"])

    inbox_id = ""
    inbox_name = ""
    for item in inbox_candidates:
        if not inbox_id and item.get("id") is not None:
            inbox_id = str(item.get("id")).strip()
        if not inbox_name and item.get("name"):
            inbox_name = str(item.get("name")).strip()

    if not inbox_id:
        raw_id = None
        if isinstance(conversation, dict):
            raw_id = conversation.get("inbox_id")
        if raw_id is None and isinstance(payload, dict):
            raw_id = payload.get("inbox_id")
        if raw_id is not None:
            inbox_id = str(raw_id).strip()
    return inbox_id, inbox_name


def _resolve_inbox(
    client: ChatwootClient,
    payload: dict | None,
    conversation: dict | None,
) -> tuple[str, str]:
    """解析来源 WhatsApp 收件箱；若 Webhook 未带名称，则按 TTL 缓存向 Chatwoot 补查一次。"""
    inbox_id, inbox_name = _extract_inbox(payload, conversation)
    if not inbox_id:
        return "", inbox_name

    now = time.time()
    if inbox_name:
        with _INBOX_CACHE_LOCK:
            _INBOX_CACHE[inbox_id] = (inbox_name, now + _INBOX_CACHE_TTL)
        return inbox_id, inbox_name

    with _INBOX_CACHE_LOCK:
        cached = _INBOX_CACHE.get(inbox_id)
        if cached and cached[1] > now:
            return inbox_id, cached[0]

    fetched_name = ""
    try:
        info = client.get_inbox(inbox_id)
        if isinstance(info, dict):
            fetched_name = str(info.get("name") or "").strip()
    except ChatwootError as exc:
        logger.debug("查询收件箱名称失败 inbox=%s：%s", inbox_id, exc)
    except Exception:  # noqa: BLE001 - 不影响正常回复流程
        logger.debug("查询收件箱名称异常 inbox=%s", inbox_id, exc_info=True)

    ttl = _INBOX_CACHE_TTL if fetched_name else _INBOX_MISS_TTL
    with _INBOX_CACHE_LOCK:
        _INBOX_CACHE[inbox_id] = (fetched_name, now + ttl)
    return inbox_id, fetched_name


def _extract_ad_text(batch: list[dict], conversation: dict | None) -> str:
    """从 Meta Click-to-WhatsApp 广告 referral 字段或会话属性中汇总广告文本/ID。"""
    parts: list[str] = []

    def _collect(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        for key in ("source_id", "headline", "body", "source_url", "ad_id", "ctwa_clid"):
            val = obj.get(key)
            if val:
                parts.append(str(val).strip())

    for item in batch:
        if not isinstance(item, dict):
            continue
        _collect(item.get("referral"))
        ca = item.get("content_attributes")
        if isinstance(ca, dict):
            _collect(ca.get("referral"))
            _collect(ca)
        if item.get("content"):
            parts.append(str(item["content"]).strip())

    if isinstance(conversation, dict):
        for attr_key in ("additional_attributes", "custom_attributes"):
            attrs = conversation.get(attr_key)
            if isinstance(attrs, dict):
                _collect(attrs.get("referral"))
                _collect(attrs)

    return " | ".join(dict.fromkeys(p for p in parts if p))
def _conversation_status(conversation: dict | None) -> str:
    if not isinstance(conversation, dict):
        return ""
    return str(conversation.get("status") or "").lower()


def _maybe_send_video(
    client: ChatwootClient,
    cfg: dict,
    conversation_id: str,
    video_names: list[str],
) -> None:
    """按大模型选出的视频文件名，校验存在/未发过/<=16MB 后发送给客户或备注提醒人工。"""
    if not video_names:
        return
    chosen = None
    for raw_name in video_names:
        found = find_video_by_name(raw_name, cfg)
        if found:
            chosen = found
            break
    if not chosen:
        logger.debug("大模型请求的视频不在 data/videos/ 中：%s", video_names)
        return

    if has_sent_video(conversation_id, chosen["name"]):
        logger.info("[跳过视频] 本会话已发送过 %s | conv=%s", chosen["name"], conversation_id)
        return

    if not chosen["sendable"]:
        logger.warning("[视频超限] %s (%.2f MB > 16 MB) | conv=%s", chosen["name"], chosen["size_mb"], conversation_id)
        if (cfg.get("behavior") or {}).get("send_handoff_note", True):
            try:
                client.send_message(
                    conversation_id,
                    f"[AI 提示] 已匹配运行视频「{chosen['name']}」（{chosen['size_mb']} MB），"
                    "超过 WhatsApp 16MB 直发限制，请同事手动发送或发视频链接。",
                    private=True,
                )
            except ChatwootError as exc:
                logger.warning("发送视频超限备注失败：%s", exc)
        return

    if _agent_took_over(client, conversation_id):
        logger.warning("[防抢话] 人工已接管，取消发送视频 | conv=%s", conversation_id)
        return

    try:
        client.send_attachment(
            conversation_id,
            chosen["path"],
            content="",
            mime_type=chosen["mime_type"],
        )
        mark_video_sent(conversation_id, chosen["name"])
        logger.info("[已发视频] conv=%s video=%s (%.2f MB)", conversation_id, chosen["name"], chosen["size_mb"])
    except ChatwootError as exc:
        logger.error("发送运行视频失败 conv=%s video=%s：%s", conversation_id, chosen["name"], exc)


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
_SEEN_MAX_SIZE = 10000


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
        if len(_SEEN_MESSAGES) >= _SEEN_MAX_SIZE:
            # 超出上限时清理最早的一批记录，防止内存无限增长
            oldest = sorted(_SEEN_MESSAGES.items(), key=lambda kv: kv[1])[: _SEEN_MAX_SIZE // 5]
            for old_key, _ in oldest:
                _SEEN_MESSAGES.pop(old_key, None)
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
    inbox_id: str = "",
    inbox_name: str = "",
) -> None:
    """发送转人工话术 + 私有备注，变更会话状态并落库。"""
    inbox_label = format_inbox_label(inbox_id, inbox_name)
    message = str(prompt_cfg.get("handoff_message") or "").strip() or "已为您转接人工客服，请稍候。"
    try:
        client.send_message(conversation_id, message)
    except ChatwootError as exc:
        logger.error("发送转人工话术失败：%s", exc)

    behavior = cfg.get("behavior") or {}
    if behavior.get("send_handoff_note", True):
        try:
            source_line = f"\n来源账号：{inbox_label}" if inbox_id or inbox_name else ""
            client.send_message(
                conversation_id,
                f"[AI 转人工] 原因：{reason}{source_line}\n客户原话：{make_summary(user_text, 300)}",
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
            inbox_id=inbox_id,
            inbox_name=inbox_name,
        )
        mark_handoff(
            conversation_id,
            reason=reason,
            note=make_summary(user_text, 300),
            inbox_id=inbox_id,
            inbox_name=inbox_name,
        )
        update_inquiry_summary(conversation_id, summary=make_summary(user_text), intent=detect_intent(user_text))
    except Exception:  # noqa: BLE001 - 落库失败不影响回复
        logger.exception("写入转人工记录失败")

    logger.info("[转人工] conv=%s inbox=%s 原因=%s", conversation_id, inbox_label, reason)


def process_batch(conversation_id: str, batch: list[dict]) -> None:
    """处理聚合后的一批客户消息（同一会话加锁串行，在独立线程中执行）。"""
    lock = _get_conv_lock(conversation_id)
    with lock:
        _process_batch_locked(conversation_id, batch)


def _process_batch_locked(conversation_id: str, batch: list[dict]) -> None:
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
    all_attachments = [
        att
        for item in batch
        for att in (item.get("attachments") if isinstance(item.get("attachments"), list) else [])
    ]
    attachment_desc = _describe_attachments(all_attachments)

    if not user_text and not attachment_desc:
        return

    phone = normalize_phone(
        contact.get("phone_number")
        or sender.get("phone_number")
        or contact.get("identifier")
        or sender.get("identifier")
    )
    customer_name = str(contact.get("name") or sender.get("name") or "")
    contact_id = str(sender.get("id") or contact.get("id") or "")
    logger.info(
        "[处理] conv=%s phone=%s 消息数=%s 附件=%s",
        conversation_id, phone or "-", len(batch), attachment_desc or "无",
    )

    with ChatwootClient(cfg) as client:
        inbox_id, inbox_name = _resolve_inbox(client, last, conversation)
        inbox_label = format_inbox_label(inbox_id, inbox_name)

        # 纯图片/语音/文档消息：直接礼貌转人工，避免已读不回
        if not user_text and attachment_desc:
            if _agent_took_over(client, conversation_id):
                logger.warning("[防抢话] 人工已接管，跳过附件转人工 | conv=%s", conversation_id)
                return
            _do_handoff(
                client, cfg, prompt_cfg, conversation_id, contact_id, phone, customer_name,
                f"[客户发送了附件：{attachment_desc}]",
                f"客户发送了非文本消息（{attachment_desc}），需人工查看",
                inbox_id=inbox_id,
                inbox_name=inbox_name,
            )
            return

        kb = get_kb()

        # 1) 多轮历史（优先按消息 ID 精准剔除当前防抖批次，并过滤历史里的兜底/转人工话术避免模型照抄）
        history: list[dict] = []
        if behavior.get("use_history", True):
            try:
                keep_n = int((cfg.get("llm") or {}).get("history_messages") or 8)
                batch_ids = {str(item.get("id")) for item in batch if item.get("id") is not None}
                history = client.conversation_history(
                    conversation_id,
                    limit=max(10, keep_n + len(batch) + 4),
                    exclude_ids=batch_ids,
                )
                # 兜底：若某些消息缺 id，仅在尾部内容完全匹配当前批次时才剔除
                if len(batch_ids) < len(batch):
                    batch_contents = {str(item.get("content") or "").strip() for item in batch if str(item.get("content") or "").strip()}
                    removed = 0
                    while history and history[-1]["role"] == "user" and removed < len(batch):
                        if history[-1]["content"].strip() in batch_contents:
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

        # 2) 识别 Facebook/Click-to-WhatsApp 广告对应机型（热更新 ad_mappings.json）
        ad_text = _extract_ad_text(batch, conversation)
        ad_match = match_ad_mapping(ad_text, load_ad_mappings())
        ad_machine = str(ad_match.get("machine") or "").strip() if ad_match else ""
        ad_note = str(ad_match.get("note") or "").strip() if ad_match else ""
        if ad_match:
            logger.info("[识别广告] conv=%s 匹配='%s' -> 机型='%s'", conversation_id, ad_match.get("match_text"), ad_machine)

        # 3) 人工关键词
        keyword = _match_handoff_keyword(user_text, behavior.get("handoff_keywords") or [])

        # 4) RAG 检索（命中广告机型时自动把机型名并入检索词，确保“你好/多给点信息”也能精准召回）
        search_query = f"{ad_machine}\n{user_text}" if ad_machine else user_text
        hits: list[dict] = []
        kb_failed = False
        kb_error_msg = ""
        try:
            rag = cfg.get("rag") or {}
            raw_threshold = rag.get("similarity_threshold")
            hits = kb.search(
                search_query,
                top_k=int(rag.get("top_k") or 6),
                threshold=float(0.0 if raw_threshold is None else raw_threshold),
            )
        except Exception as exc:  # noqa: BLE001
            kb_failed = True
            kb_error_msg = str(exc)[:160]
            logger.exception("知识库检索失败")

        small_talk = _is_small_talk(user_text, behavior.get("small_talk_patterns") or [])

        handoff_reason = ""
        if keyword:
            handoff_reason = f"命中人工关键词：{keyword}"
        elif kb_failed and behavior.get("auto_handoff_on_no_knowledge", True):
            handoff_reason = f"知识库检索异常，已转人工核实（{kb_error_msg or '未知错误'}）"
        elif not hits and not small_talk and not ad_machine and behavior.get("auto_handoff_on_no_knowledge", True):
            handoff_reason = "知识库未命中，无法自动回答"

        if handoff_reason:
            if _agent_took_over(client, conversation_id):
                logger.warning("[防抢话] 人工已接管，跳过转人工话术 | conv=%s", conversation_id)
                return
            _do_handoff(
                client, cfg, prompt_cfg, conversation_id, contact_id, phone, customer_name,
                user_text, handoff_reason,
                inbox_id=inbox_id,
                inbox_name=inbox_name,
            )
            return

        # 5) 生成回复（注入广告机型提示、附件提示与可用运行视频清单）
        context = kb.build_context(hits)
        available_videos = list_videos(cfg)
        video_menu = format_video_menu(available_videos)
        if video_menu:
            video_block = f"【可用机器运行视频】\n{video_menu}"
            context = f"{context}\n\n{video_block}" if context else video_block

        question_for_llm = user_text
        hints: list[str] = []
        if ad_machine:
            extra = f"，补充说明：{ad_note}" if ad_note else ""
            hints.append(
                f"客户通过广告进入，该广告对应机型为【{ad_machine}】{extra}。"
                "即使用户只说了简短问候，也请直接用客户使用的语言重点介绍该机型。"
            )
        if attachment_desc:
            hints.append(
                f"客户同时发送了【{attachment_desc}】，你无法直接查看附件内容。"
                "请先回答文字问题，并礼貌说明已收到附件，如需确认附件细节将安排同事跟进。"
            )
        if hints:
            question_for_llm = f"{user_text}\n\n（系统提示：{' '.join(hints)}）"

        used_fallback = False
        llm_error_msg = ""
        requested_videos: list[str] = []
        try:
            result = LLMClient(cfg).generate_reply(
                question=question_for_llm, context=context, history=history, prompt=prompt_cfg
            )
            raw_reply = str(result.get("reply") or "").strip()
            reply, requested_videos = extract_video_tag(raw_reply)
        except LLMError as exc:
            logger.error("大模型调用失败：%s", exc)
            reply = ""
            llm_error_msg = str(exc)[:180]
        if not reply:
            used_fallback = True
            reply = str(prompt_cfg.get("fallback_reply") or "").strip() or "抱歉，我们稍后回复您。"

        # 6) 发送前再次确认无人接管
        if _agent_took_over(client, conversation_id):
            logger.warning("[防抢话] 人工已接管，丢弃本次自动回复 | conv=%s", conversation_id)
            return

        try:
            client.send_message(conversation_id, reply)
            if used_fallback:
                logger.warning("[兜底回复] conv=%s inbox=%s 大模型失败，已发送兜底话术", conversation_id, inbox_label)
            else:
                logger.info(
                    "[已回复] conv=%s inbox=%s 命中%s条资料 | %s",
                    conversation_id, inbox_label, len(hits), make_summary(reply, 80),
                )
        except ChatwootError as exc:
            logger.error("发送回复失败：%s", exc)
            return

        # 7) 若回复成功且大模型匹配到了对应机器运行视频，紧接着发送视频（同会话不重复发）
        if not used_fallback and requested_videos:
            _maybe_send_video(client, cfg, conversation_id, requested_videos)

        if used_fallback and behavior.get("send_handoff_note", True):
            try:
                client.send_message(
                    conversation_id,
                    f"[AI 异常] 大模型调用失败，已向客户发送兜底话术，请同事跟进。\n错误信息：{llm_error_msg or '返回为空'}",
                    private=True,
                )
            except ChatwootError as exc:
                logger.warning("发送兜底异常备注失败：%s", exc)

        try:
            touch_inquiry(
                conversation_id=conversation_id,
                contact_id=contact_id,
                phone=phone,
                customer_name=customer_name,
                text=user_text if not attachment_desc else f"{user_text} [附件:{attachment_desc}]",
                ai_replied=not used_fallback,
                inbox_id=inbox_id,
                inbox_name=inbox_name,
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
    cfg = load_config()
    admin_port = os.getenv("ADMIN_PORT", "8501")
    backend_port = os.getenv("BACKEND_PORT", "8000")
    chatwoot_url = str((cfg.get("chatwoot") or {}).get("base_url") or "http://localhost:3000")
    return f"""
    <!doctype html>
    <html lang="zh-CN"><head><meta charset="utf-8"><title>WhatsApp AI 客服后端</title>
    <style>body{{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:760px;margin:56px auto;padding:0 20px;color:#1f2328;line-height:1.7}}
    code{{background:#f3f4f6;padding:2px 6px;border-radius:4px}}h1{{font-size:22px}}li{{margin:6px 0}}
    a{{color:#0b6bcb;text-decoration:none}}a:hover{{text-decoration:underline}}</style></head>
    <body>
      <h1>WhatsApp AI 客服后端（运行中）</h1>
      <p>本端口只提供 API，没有可视化界面。以下入口都在同一台机器上：</p>
      <ul>
        <li>管理后台（知识库 / Prompt / 询盘看板）：<a href="http://127.0.0.1:{admin_port}" target="_blank">http://127.0.0.1:{admin_port}</a></li>
        <li>Chatwoot 客服系统：<a href="{chatwoot_url}" target="_blank">{chatwoot_url}</a></li>
        <li>接口文档（Swagger）：<a href="/docs" target="_blank">/docs</a></li>
        <li>健康检查：<a href="/health" target="_blank">/health</a></li>
        <li>Chatwoot 回调地址：<code>http://host.docker.internal:{backend_port}/webhook/chatwoot</code></li>
      </ul>
    </body></html>
    """


@app.get("/health")
async def health() -> dict:
    """轻量健康检查：不阻塞事件循环，也不在首次探活时强行加载向量库。"""
    cfg = load_config()
    kb_ready = _KB is not None
    stats: dict[str, Any] = {}
    if kb_ready:
        try:
            stats = await asyncio.to_thread(lambda: _KB.stats() if _KB is not None else {})
        except Exception as exc:  # noqa: BLE001
            stats = {"error": str(exc)}
    return {
        "status": "ok",
        "llm_model": (cfg.get("llm") or {}).get("model"),
        "similarity_threshold": (cfg.get("rag") or {}).get("similarity_threshold"),
        "kb_ready": kb_ready,
        "kb_chunks": stats.get("chunks") if kb_ready else None,
        "kb_sources": stats.get("sources") if kb_ready else None,
        "kb_error": stats.get("error"),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.post("/webhook/chatwoot")
async def chatwoot_webhook(request: Request) -> JSONResponse:
    cfg = load_config()
    raw = await request.body()
    secret = str((cfg.get("chatwoot") or {}).get("webhook_secret") or "").strip()
    if secret and not _verify_webhook_secret(request, raw, secret):
        raise HTTPException(status_code=401, detail="invalid webhook secret")

    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="invalid json payload")

    event = str(payload.get("event") or "")

    # 会话状态变更：人工接管 / 取消分配 / 关闭后恢复 AI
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
            elif event == "conversation_updated" and _was_unassigned(payload):
                set_conversation_mode(conversation_id, "ai", "人工取消分配，恢复 AI")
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
    attachments = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
    if not content and not attachments:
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
