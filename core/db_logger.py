"""SQLite 业务库：每日询盘统计、国家区号识别、AI 回复计数与转人工日志。

表结构：
- inquiries           每个会话每天一条汇总（唯一键 conversation_id + date）
- handoff_logs        转人工明细（每次转人工一行）
- conversation_state  会话当前归属（ai / human），用于「人工接管防抢话」
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from .config_manager import get_paths

_LOCK = threading.RLock()
_SCHEMA_READY = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS inquiries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    inbox_id        TEXT DEFAULT '',
    inbox_name      TEXT DEFAULT '',
    contact_id      TEXT,
    phone           TEXT,
    country_code    TEXT,
    country         TEXT,
    customer_name   TEXT,
    channel         TEXT DEFAULT 'whatsapp',
    first_message   TEXT,
    summary         TEXT,
    intent          TEXT,
    status          TEXT DEFAULT 'ai',
    handoff_reason  TEXT,
    ai_reply_count  INTEGER DEFAULT 0,
    message_count   INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (conversation_id, date)
);
CREATE INDEX IF NOT EXISTS idx_inquiries_date ON inquiries (date);
CREATE INDEX IF NOT EXISTS idx_inquiries_phone ON inquiries (phone);
CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries (status);

CREATE TABLE IF NOT EXISTS handoff_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    inbox_id        TEXT DEFAULT '',
    inbox_name      TEXT DEFAULT '',
    contact_id      TEXT,
    phone           TEXT,
    country         TEXT,
    reason          TEXT,
    note            TEXT,
    date            TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_handoff_date ON handoff_logs (date);

CREATE TABLE IF NOT EXISTS conversation_state (
    conversation_id TEXT PRIMARY KEY,
    mode            TEXT NOT NULL DEFAULT 'ai',
    reason          TEXT,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sent_videos (
    conversation_id TEXT NOT NULL,
    video_name      TEXT NOT NULL,
    sent_at         TEXT NOT NULL,
    PRIMARY KEY (conversation_id, video_name)
);

CREATE TABLE IF NOT EXISTS conversation_followup (
    conversation_id   TEXT PRIMARY KEY,
    inbox_id          TEXT DEFAULT '',
    inbox_name        TEXT DEFAULT '',
    last_customer_at  REAL NOT NULL,
    last_ai_reply_at  REAL,
    last_followup_at  REAL,
    last_customer_msg TEXT DEFAULT '',
    attempts          INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'active',
    stop_reason       TEXT DEFAULT '',
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_followup_status ON conversation_followup (status);
"""

# 国际区号 → 国家/地区（按前缀长度从长到短匹配）
COUNTRY_CODES: dict[str, str] = {
    "971": "阿联酋", "966": "沙特阿拉伯", "974": "卡塔尔", "965": "科威特", "973": "巴林",
    "968": "阿曼", "962": "约旦", "961": "黎巴嫩", "964": "伊拉克", "963": "叙利亚",
    "967": "也门", "972": "以色列", "886": "中国台湾", "852": "中国香港", "853": "中国澳门",
    "880": "孟加拉国", "977": "尼泊尔", "960": "马尔代夫", "995": "格鲁吉亚", "994": "阿塞拜疆",
    "998": "乌兹别克斯坦", "673": "文莱", "856": "老挝", "855": "柬埔寨", "670": "东帝汶",
    "351": "葡萄牙", "352": "卢森堡", "353": "爱尔兰", "358": "芬兰", "380": "乌克兰",
    "420": "捷克", "421": "斯洛伐克", "385": "克罗地亚", "386": "斯洛文尼亚", "387": "波黑",
    "389": "北马其顿", "359": "保加利亚", "356": "马耳他", "357": "塞浦路斯", "370": "立陶宛",
    "371": "拉脱维亚", "372": "爱沙尼亚", "212": "摩洛哥", "213": "阿尔及利亚", "216": "突尼斯",
    "218": "利比亚", "220": "冈比亚", "221": "塞内加尔", "225": "科特迪瓦", "234": "尼日利亚",
    "254": "肯尼亚", "255": "坦桑尼亚", "256": "乌干达", "260": "赞比亚", "263": "津巴布韦",
    "503": "萨尔瓦多", "504": "洪都拉斯", "505": "尼加拉瓜", "506": "哥斯达黎加", "507": "巴拿马",
    "509": "海地", "591": "玻利维亚", "593": "厄瓜多尔", "595": "巴拉圭", "598": "乌拉圭",
    "1": "美国/加拿大", "7": "俄罗斯", "20": "埃及", "27": "南非", "30": "希腊", "31": "荷兰",
    "32": "比利时", "33": "法国", "34": "西班牙", "36": "匈牙利", "39": "意大利", "40": "罗马尼亚",
    "41": "瑞士", "43": "奥地利", "44": "英国", "45": "丹麦", "46": "瑞典", "47": "挪威",
    "48": "波兰", "49": "德国", "51": "秘鲁", "52": "墨西哥", "53": "古巴", "54": "阿根廷",
    "55": "巴西", "56": "智利", "57": "哥伦比亚", "58": "委内瑞拉", "60": "马来西亚",
    "61": "澳大利亚", "62": "印度尼西亚", "63": "菲律宾", "64": "新西兰", "65": "新加坡",
    "66": "泰国", "81": "日本", "82": "韩国", "84": "越南", "86": "中国", "90": "土耳其",
    "91": "印度", "92": "巴基斯坦", "93": "阿富汗", "94": "斯里兰卡", "95": "缅甸",
    "98": "伊朗",
}

# 询盘意图关键词（多语言简版）
INTENT_RULES: list[tuple[str, list[str]]] = [
    ("价格询盘", ["price", "quote", "quotation", "cost", "how much", "fob", "cif", "价格", "报价", "多少钱",
                "precio", "cotizacion", "cotización", "سعر", "цена", "prix", "preco", "preço"]),
    ("产品规格", ["spec", "specification", "size", "material", "model", "规格", "参数", "尺寸", "材质", "型号",
                "especificacion", "especificación", "مواصفات", "характеристики"]),
    ("MOQ 起订量", ["moq", "minimum order", "起订", "最小起订"]),
    ("样品申请", ["sample", "样品", "打样", "muestra", "عينة", "образец"]),
    ("交期物流", ["delivery", "lead time", "shipping", "freight", "logistics", "交期", "发货", "海运", "物流",
                "entrega", "envio", "envío", "تسليم", "доставка"]),
    ("付款方式", ["payment", "deposit", "t/t", "l/c", "付款", "定金", "账期", "pago", "دفع", "оплата"]),
    ("售后投诉", ["refund", "complaint", "broken", "defect", "warranty", "售后", "投诉", "退货", "退款",
                "reembolso", "شكوى", "возврат"]),
    ("人工转接", ["human", "agent", "人工", "真人", "客服"]),
]


# --------------------------------------------------------------------------- #
# 连接与初始化
# --------------------------------------------------------------------------- #
def _db_path():
    return get_paths()["sqlite_path"]


@contextmanager
def _connect(write: bool = True) -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        if write:
            conn.commit()
    finally:
        conn.close()


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """兼容旧版数据库：自动补齐 inbox_id / inbox_name 列及索引。"""
    for table in ("inquiries", "handoff_logs"):
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "inbox_id" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN inbox_id TEXT DEFAULT ''")
        if "inbox_name" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN inbox_name TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inquiries_inbox ON inquiries (inbox_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_handoff_inbox ON handoff_logs (inbox_id)")


def init_db(force: bool = False) -> None:
    global _SCHEMA_READY
    with _LOCK:
        if _SCHEMA_READY and not force:
            return
        with _connect(write=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            _migrate_schema(conn)
        _SCHEMA_READY = True


def _ensure_db() -> None:
    if not _SCHEMA_READY:
        init_db()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- #
# 号码与意图
# --------------------------------------------------------------------------- #
def normalize_phone(raw: str | None) -> str:
    """保留开头 + 与数字，去掉 WhatsApp 的后缀（如 12345@c.us）。"""
    text = str(raw or "").split("@")[0].strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return ""
    return ("+" + digits) if text.strip().startswith("+") else digits


def detect_country(phone: str | None) -> tuple[str, str]:
    """根据国际区号识别国家，返回 (区号, 国家)。"""
    digits = re.sub(r"\D", "", str(phone or ""))
    for length in (3, 2, 1):
        prefix = digits[:length]
        if prefix in COUNTRY_CODES:
            return prefix, COUNTRY_CODES[prefix]
    return "", "未知"


def detect_intent(text: str | None) -> str:
    """识别询盘意图；纯 ASCII 关键词按单词边界匹配，避免 management 命中 agent、oversized 命中 size。"""
    lowered = str(text or "").lower()
    for intent, keywords in INTENT_RULES:
        for keyword in keywords:
            word = keyword.lower()
            if word.isascii():
                if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
                    return intent
            elif word in lowered:
                return intent
    return "其他咨询"


def make_summary(text: str | None, limit: int = 200) -> str:
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    return compact[:limit] + ("…" if len(compact) > limit else "")


# --------------------------------------------------------------------------- #
# 询盘
# --------------------------------------------------------------------------- #
def touch_inquiry(
    conversation_id: str,
    contact_id: str = "",
    phone: str = "",
    customer_name: str = "",
    text: str = "",
    ai_replied: bool = True,
    date_str: str | None = None,
    inbox_id: str = "",
    inbox_name: str = "",
) -> None:
    """记录一次客户消息（含来源 WhatsApp 收件箱与 AI 是否回复），同一会话同一天累加计数。"""
    _ensure_db()
    conv = str(conversation_id)
    day = date_str or today_str()
    normalized = normalize_phone(phone)
    country_code, country = detect_country(normalized)
    now = _now()
    increment = 1 if ai_replied else 0
    inb_id = str(inbox_id or "").strip()
    inb_name = str(inbox_name or "").strip()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO inquiries (
                date, conversation_id, inbox_id, inbox_name, contact_id, phone, country_code, country, customer_name,
                first_message, ai_reply_count, message_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT (conversation_id, date) DO UPDATE SET
                updated_at = excluded.updated_at,
                ai_reply_count = inquiries.ai_reply_count + ?,
                message_count = inquiries.message_count + 1,
                inbox_id = COALESCE(NULLIF(excluded.inbox_id, ''), inquiries.inbox_id),
                inbox_name = COALESCE(NULLIF(excluded.inbox_name, ''), inquiries.inbox_name),
                phone = COALESCE(NULLIF(excluded.phone, ''), inquiries.phone),
                country = COALESCE(NULLIF(NULLIF(excluded.country, ''), '未知'), inquiries.country),
                country_code = COALESCE(NULLIF(excluded.country_code, ''), inquiries.country_code),
                customer_name = COALESCE(NULLIF(excluded.customer_name, ''), inquiries.customer_name),
                first_message = COALESCE(inquiries.first_message, excluded.first_message)
            """,
            (
                day, conv, inb_id, inb_name, str(contact_id or ""), normalized, country_code, country,
                str(customer_name or ""), make_summary(text), increment, now, now,
                increment,
            ),
        )


def update_inquiry_summary(conversation_id: str, summary: str = "", intent: str = "") -> None:
    _ensure_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE inquiries
               SET summary = COALESCE(NULLIF(?, ''), summary),
                   intent  = COALESCE(NULLIF(?, ''), intent),
                   updated_at = ?
             WHERE conversation_id = ?
               AND date = (SELECT MAX(date) FROM inquiries WHERE conversation_id = ?)
            """,
            (summary, intent, _now(), str(conversation_id), str(conversation_id)),
        )


def mark_handoff(
    conversation_id: str,
    reason: str,
    note: str = "",
    inbox_id: str = "",
    inbox_name: str = "",
) -> None:
    """标记会话转人工：更新当天询盘状态并写入转人工日志。"""
    _ensure_db()
    conv = str(conversation_id)
    day = today_str()
    now = _now()
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT contact_id, phone, country, inbox_id, inbox_name "
            "FROM inquiries WHERE conversation_id = ? ORDER BY date DESC LIMIT 1",
            (conv,),
        ).fetchone()
        conn.execute(
            "UPDATE inquiries SET status = 'handoff', handoff_reason = ?, updated_at = ? "
            "WHERE conversation_id = ? AND date = ?",
            (reason, now, conv, day),
        )
        conn.execute(
            "INSERT INTO handoff_logs (conversation_id, inbox_id, inbox_name, contact_id, phone, country, reason, note, date, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conv,
                str(inbox_id or (row["inbox_id"] if row else "") or ""),
                str(inbox_name or (row["inbox_name"] if row else "") or ""),
                row["contact_id"] if row else "",
                row["phone"] if row else "",
                row["country"] if row else "",
                reason,
                note,
                day,
                now,
            ),
        )


# --------------------------------------------------------------------------- #
# 会话归属（防抢话）
# --------------------------------------------------------------------------- #
def set_conversation_mode(conversation_id: str, mode: str, reason: str = "") -> None:
    """mode: ai / human。人工接管后写 human，会话 resolved 时重置为 ai。"""
    _ensure_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO conversation_state (conversation_id, mode, reason, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (conversation_id) DO UPDATE SET
                mode = excluded.mode,
                reason = excluded.reason,
                updated_at = excluded.updated_at
            """,
            (str(conversation_id), mode, reason, _now()),
        )


def get_conversation_mode(conversation_id: str) -> str | None:
    _ensure_db()
    with _LOCK, _connect(write=False) as conn:
        row = conn.execute(
            "SELECT mode FROM conversation_state WHERE conversation_id = ?",
            (str(conversation_id),),
        ).fetchone()
    return row["mode"] if row else None


def reset_conversation_mode(conversation_id: str) -> None:
    _ensure_db()
    with _LOCK, _connect() as conn:
        conn.execute("DELETE FROM conversation_state WHERE conversation_id = ?", (str(conversation_id),))


# --------------------------------------------------------------------------- #
# 已发送视频记录（避免同一会话重复刷同一段运行视频）
# --------------------------------------------------------------------------- #
def has_sent_video(conversation_id: str, video_name: str) -> bool:
    _ensure_db()
    with _LOCK, _connect(write=False) as conn:
        row = conn.execute(
            "SELECT 1 FROM sent_videos WHERE conversation_id = ? AND LOWER(video_name) = LOWER(?) LIMIT 1",
            (str(conversation_id), str(video_name).strip()),
        ).fetchone()
    return row is not None


def mark_video_sent(conversation_id: str, video_name: str) -> None:
    _ensure_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO sent_videos (conversation_id, video_name, sent_at)
            VALUES (?, ?, ?)
            ON CONFLICT (conversation_id, video_name) DO UPDATE SET sent_at = excluded.sent_at
            """,
            (str(conversation_id), str(video_name).strip(), _now()),
        )


# --------------------------------------------------------------------------- #
# 沉默客户定期自动跟进（默认每 48 小时一次，最多 2 次未回复则放弃）
# --------------------------------------------------------------------------- #
def record_customer_activity(
    conversation_id: str,
    text: str = "",
    inbox_id: str = "",
    inbox_name: str = "",
    now_ts: float | None = None,
) -> None:
    """客户发来新消息时重置跟进计数并重新激活跟进状态。"""
    _ensure_db()
    ts = float(datetime.now().timestamp() if now_ts is None else now_ts)
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO conversation_followup (
                conversation_id, inbox_id, inbox_name, last_customer_at,
                last_followup_at, last_customer_msg, attempts, status, stop_reason, updated_at
            ) VALUES (?, ?, ?, ?, NULL, ?, 0, 'active', '', ?)
            ON CONFLICT (conversation_id) DO UPDATE SET
                inbox_id = COALESCE(NULLIF(excluded.inbox_id, ''), conversation_followup.inbox_id),
                inbox_name = COALESCE(NULLIF(excluded.inbox_name, ''), conversation_followup.inbox_name),
                last_customer_at = excluded.last_customer_at,
                last_followup_at = NULL,
                last_customer_msg = COALESCE(NULLIF(excluded.last_customer_msg, ''), conversation_followup.last_customer_msg),
                attempts = 0,
                status = 'active',
                stop_reason = '',
                updated_at = excluded.updated_at
            """,
            (str(conversation_id), str(inbox_id or ""), str(inbox_name or ""), ts, make_summary(text, 200), _now()),
        )


def record_ai_reply_activity(
    conversation_id: str,
    inbox_id: str = "",
    inbox_name: str = "",
    now_ts: float | None = None,
) -> None:
    """AI 正常回复后记录时间点，作为下一次 48 小时跟进的计时起点。"""
    _ensure_db()
    ts = float(datetime.now().timestamp() if now_ts is None else now_ts)
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO conversation_followup (
                conversation_id, inbox_id, inbox_name, last_customer_at,
                last_ai_reply_at, attempts, status, stop_reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, 'active', '', ?)
            ON CONFLICT (conversation_id) DO UPDATE SET
                inbox_id = COALESCE(NULLIF(excluded.inbox_id, ''), conversation_followup.inbox_id),
                inbox_name = COALESCE(NULLIF(excluded.inbox_name, ''), conversation_followup.inbox_name),
                last_ai_reply_at = excluded.last_ai_reply_at,
                updated_at = excluded.updated_at
            """,
            (str(conversation_id), str(inbox_id or ""), str(inbox_name or ""), ts, ts, _now()),
        )


def stop_followup(conversation_id: str, status: str = "stopped", reason: str = "") -> None:
    """停止或放弃跟进（status: stopped / abandoned）。"""
    _ensure_db()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE conversation_followup
               SET status = ?, stop_reason = ?, updated_at = ?
             WHERE conversation_id = ?
            """,
            (status, str(reason or ""), _now(), str(conversation_id)),
        )


def mark_followup_sent(conversation_id: str, attempts: int, now_ts: float | None = None) -> None:
    _ensure_db()
    ts = float(datetime.now().timestamp() if now_ts is None else now_ts)
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE conversation_followup
               SET last_followup_at = ?, attempts = ?, updated_at = ?
             WHERE conversation_id = ?
            """,
            (ts, int(attempts), _now(), str(conversation_id)),
        )


def get_due_followups(
    interval_hours: float = 48.0,
    max_attempts: int = 2,
    now_ts: float | None = None,
) -> tuple[list[dict], list[dict]]:
    """返回 (待发送跟进列表, 待标记放弃列表)。"""
    _ensure_db()
    now = float(datetime.now().timestamp() if now_ts is None else now_ts)
    cutoff = now - max(0.01, float(interval_hours)) * 3600.0
    max_n = max(1, int(max_attempts))
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            """
            SELECT *
              FROM conversation_followup
             WHERE status = 'active'
               AND COALESCE(last_followup_at, last_ai_reply_at, last_customer_at) <= ?
             ORDER BY COALESCE(last_followup_at, last_ai_reply_at, last_customer_at) ASC
            """,
            (cutoff,),
        ).fetchall()
    due_send: list[dict] = []
    due_abandon: list[dict] = []
    for row in rows:
        item = dict(row)
        item["inbox_label"] = format_inbox_label(item.get("inbox_id"), item.get("inbox_name"))
        if int(item.get("attempts") or 0) >= max_n:
            due_abandon.append(item)
        else:
            due_send.append(item)
    return due_send, due_abandon


def get_followup_summary() -> dict[str, int]:
    _ensure_db()
    counts = {"active": 0, "abandoned": 0, "stopped": 0}
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM conversation_followup GROUP BY status"
        ).fetchall()
    for row in rows:
        status = str(row["status"] or "")
        if status in counts:
            counts[status] = int(row["cnt"] or 0)
    return counts


# --------------------------------------------------------------------------- #
# 查询与统计
# --------------------------------------------------------------------------- #
def format_inbox_label(inbox_id: str | None, inbox_name: str | None) -> str:
    name = str(inbox_name or "").strip()
    iid = str(inbox_id or "").strip()
    if name and iid:
        return f"{name} (#{iid})"
    if name:
        return name
    if iid:
        return f"Inbox #{iid}"
    return "未标记账号"


def _inbox_clause(inbox_id: str | None) -> tuple[str, list[Any]]:
    if inbox_id and inbox_id != "全部":
        return " AND COALESCE(inbox_id, '') = ?", [str(inbox_id)]
    return "", []


def list_known_inboxes() -> list[dict]:
    """列出库中已出现过的全部 WhatsApp 收件箱（用于后台筛选下拉）。"""
    _ensure_db()
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(inbox_id, '') AS inbox_id,
                   MAX(COALESCE(inbox_name, '')) AS inbox_name
              FROM inquiries
             GROUP BY COALESCE(inbox_id, '')
             ORDER BY inbox_name, inbox_id
            """
        ).fetchall()
    return [
        {
            "inbox_id": row["inbox_id"],
            "inbox_name": row["inbox_name"],
            "label": format_inbox_label(row["inbox_id"], row["inbox_name"]),
        }
        for row in rows
        if row["inbox_id"] or row["inbox_name"]
    ]


def get_inquiries(
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
    keyword: str = "",
    limit: int = 2000,
    inbox_id: str | None = None,
) -> list[dict]:
    _ensure_db()
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("date <= ?")
        params.append(end_date)
    if status and status != "全部":
        clauses.append("status = ?")
        params.append(status)
    if inbox_id and inbox_id != "全部":
        clauses.append("COALESCE(inbox_id, '') = ?")
        params.append(str(inbox_id))
    if keyword:
        clauses.append("(phone LIKE ? OR customer_name LIKE ? OR first_message LIKE ? OR summary LIKE ? OR inbox_name LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like, like, like])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            f"SELECT * FROM inquiries {where} ORDER BY date DESC, updated_at DESC LIMIT ?",
            params,
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["inbox_label"] = format_inbox_label(item.get("inbox_id"), item.get("inbox_name"))
        result.append(item)
    return result


def get_daily_stats(start_date: str, end_date: str, inbox_id: str | None = None) -> list[dict]:
    _ensure_db()
    extra_sql, extra_params = _inbox_clause(inbox_id)
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            f"""
            SELECT date,
                   COUNT(*) AS inquiries,
                   COALESCE(SUM(ai_reply_count), 0) AS ai_replies,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs
              FROM inquiries
             WHERE date BETWEEN ? AND ?{extra_sql}
             GROUP BY date
             ORDER BY date
            """,
            [start_date, end_date, *extra_params],
        ).fetchall()
    return [dict(row) for row in rows]


def get_country_stats(start_date: str, end_date: str, limit: int = 10, inbox_id: str | None = None) -> list[dict]:
    _ensure_db()
    extra_sql, extra_params = _inbox_clause(inbox_id)
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            f"""
            SELECT COALESCE(NULLIF(country, ''), '未知') AS country,
                   COUNT(*) AS inquiries,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs
              FROM inquiries
             WHERE date BETWEEN ? AND ?{extra_sql}
             GROUP BY country
             ORDER BY inquiries DESC
             LIMIT ?
            """,
            [start_date, end_date, *extra_params, int(limit)],
        ).fetchall()
    return [dict(row) for row in rows]


def get_inbox_stats(start_date: str, end_date: str) -> list[dict]:
    """按 WhatsApp 账号/收件箱汇总询盘、AI 回复与转人工情况。"""
    _ensure_db()
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(inbox_id, '') AS inbox_id,
                   MAX(COALESCE(inbox_name, '')) AS inbox_name,
                   COUNT(*) AS inquiries,
                   COALESCE(SUM(ai_reply_count), 0) AS ai_replies,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs
              FROM inquiries
             WHERE date BETWEEN ? AND ?
             GROUP BY COALESCE(inbox_id, '')
             ORDER BY inquiries DESC, inbox_name, inbox_id
            """,
            (start_date, end_date),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["inbox_label"] = format_inbox_label(item.get("inbox_id"), item.get("inbox_name"))
        result.append(item)
    return result


def get_totals(start_date: str, end_date: str, inbox_id: str | None = None) -> dict:
    _ensure_db()
    extra_sql, extra_params = _inbox_clause(inbox_id)
    with _LOCK, _connect(write=False) as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS inquiries,
                   COALESCE(SUM(ai_reply_count), 0) AS ai_replies,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs,
                   COALESCE(SUM(message_count), 0) AS messages,
                   COUNT(DISTINCT COALESCE(NULLIF(country, ''), '未知')) AS countries,
                   COUNT(DISTINCT COALESCE(NULLIF(inbox_id, ''), '')) AS raw_inboxes,
                   SUM(CASE WHEN COALESCE(inbox_id, '') != '' THEN 1 ELSE 0 END) AS tagged_rows
              FROM inquiries
             WHERE date BETWEEN ? AND ?{extra_sql}
            """,
            [start_date, end_date, *extra_params],
        ).fetchone()
    data = dict(row) if row else {}
    inquiries = int(data.get("inquiries") or 0)
    handoffs = int(data.get("handoffs") or 0)
    raw_inboxes = int(data.pop("raw_inboxes", 0) or 0)
    tagged_rows = int(data.pop("tagged_rows", 0) or 0)
    # 若存在未标记账号的历史行，不将其算作额外一个 WhatsApp 号
    if tagged_rows and tagged_rows < inquiries:
        data["inboxes"] = max(0, raw_inboxes - 1)
    elif tagged_rows == 0:
        data["inboxes"] = 0
    else:
        data["inboxes"] = raw_inboxes
    data["handoff_rate"] = round(handoffs / inquiries, 4) if inquiries else 0.0
    return data


def get_handoff_logs(
    start_date: str,
    end_date: str,
    limit: int = 1000,
    inbox_id: str | None = None,
) -> list[dict]:
    _ensure_db()
    extra_sql, extra_params = _inbox_clause(inbox_id)
    with _LOCK, _connect(write=False) as conn:
        rows = conn.execute(
            f"SELECT * FROM handoff_logs WHERE date BETWEEN ? AND ?{extra_sql} ORDER BY created_at DESC LIMIT ?",
            [start_date, end_date, *extra_params, int(limit)],
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["inbox_label"] = format_inbox_label(item.get("inbox_id"), item.get("inbox_name"))
        result.append(item)
    return result
