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
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(force: bool = False) -> None:
    global _SCHEMA_READY
    with _LOCK:
        if _SCHEMA_READY and not force:
            return
        with _connect() as conn:
            conn.executescript(SCHEMA)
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
    lowered = str(text or "").lower()
    for intent, keywords in INTENT_RULES:
        if any(keyword in lowered for keyword in keywords):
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
) -> None:
    """记录一次客户消息（含 AI 是否回复），同一会话同一天累加计数。"""
    _ensure_db()
    conv = str(conversation_id)
    day = date_str or today_str()
    normalized = normalize_phone(phone)
    country_code, country = detect_country(normalized)
    now = _now()
    increment = 1 if ai_replied else 0
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO inquiries (
                date, conversation_id, contact_id, phone, country_code, country, customer_name,
                first_message, ai_reply_count, message_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT (conversation_id, date) DO UPDATE SET
                updated_at = excluded.updated_at,
                ai_reply_count = inquiries.ai_reply_count + ?,
                message_count = inquiries.message_count + 1,
                phone = COALESCE(NULLIF(excluded.phone, ''), inquiries.phone),
                country = COALESCE(NULLIF(excluded.country, ''), inquiries.country),
                country_code = COALESCE(NULLIF(excluded.country_code, ''), inquiries.country_code),
                customer_name = COALESCE(NULLIF(excluded.customer_name, ''), inquiries.customer_name),
                first_message = COALESCE(inquiries.first_message, excluded.first_message)
            """,
            (
                day, conv, str(contact_id or ""), normalized, country_code, country,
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


def mark_handoff(conversation_id: str, reason: str, note: str = "") -> None:
    """标记会话转人工：更新当天询盘状态并写入转人工日志。"""
    _ensure_db()
    conv = str(conversation_id)
    day = today_str()
    now = _now()
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT contact_id, phone, country FROM inquiries WHERE conversation_id = ? ORDER BY date DESC LIMIT 1",
            (conv,),
        ).fetchone()
        conn.execute(
            "UPDATE inquiries SET status = 'handoff', handoff_reason = ?, updated_at = ? "
            "WHERE conversation_id = ? AND date = ?",
            (reason, now, conv, day),
        )
        conn.execute(
            "INSERT INTO handoff_logs (conversation_id, contact_id, phone, country, reason, note, date, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conv,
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
    with _LOCK, _connect() as conn:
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
# 查询与统计
# --------------------------------------------------------------------------- #
def get_inquiries(
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
    keyword: str = "",
    limit: int = 2000,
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
    if keyword:
        clauses.append("(phone LIKE ? OR customer_name LIKE ? OR first_message LIKE ? OR summary LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like, like])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM inquiries {where} ORDER BY date DESC, updated_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_daily_stats(start_date: str, end_date: str) -> list[dict]:
    _ensure_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT date,
                   COUNT(*) AS inquiries,
                   COALESCE(SUM(ai_reply_count), 0) AS ai_replies,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs
              FROM inquiries
             WHERE date BETWEEN ? AND ?
             GROUP BY date
             ORDER BY date
            """,
            (start_date, end_date),
        ).fetchall()
    return [dict(row) for row in rows]


def get_country_stats(start_date: str, end_date: str, limit: int = 10) -> list[dict]:
    _ensure_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(country, ''), '未知') AS country,
                   COUNT(*) AS inquiries,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs
              FROM inquiries
             WHERE date BETWEEN ? AND ?
             GROUP BY country
             ORDER BY inquiries DESC
             LIMIT ?
            """,
            (start_date, end_date, int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def get_totals(start_date: str, end_date: str) -> dict:
    _ensure_db()
    with _LOCK, _connect() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS inquiries,
                   COALESCE(SUM(ai_reply_count), 0) AS ai_replies,
                   COALESCE(SUM(CASE WHEN status = 'handoff' THEN 1 ELSE 0 END), 0) AS handoffs,
                   COALESCE(SUM(message_count), 0) AS messages,
                   COUNT(DISTINCT COALESCE(NULLIF(country, ''), '未知')) AS countries
              FROM inquiries
             WHERE date BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchone()
    data = dict(row) if row else {}
    inquiries = int(data.get("inquiries") or 0)
    handoffs = int(data.get("handoffs") or 0)
    data["handoff_rate"] = round(handoffs / inquiries, 4) if inquiries else 0.0
    return data


def get_handoff_logs(start_date: str, end_date: str, limit: int = 1000) -> list[dict]:
    _ensure_db()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM handoff_logs WHERE date BETWEEN ? AND ? ORDER BY created_at DESC LIMIT ?",
            (start_date, end_date, int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]
