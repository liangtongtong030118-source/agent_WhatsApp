"""配置管理：读写 config.json 与 system_prompt.json，支持网页端热更新。

设计要点：
1. 所有相对路径都以项目根目录（BASE_DIR）为基准解析，保证 FastAPI 与 Streamlit 共用同一份数据；
2. 读取时将文件 mtime 与缓存比对，任一进程写入后，其它进程下一次读取即可拿到新配置；
3. 写入采用「临时文件 + os.replace」原子替换，避免并发读写读到半截 JSON。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
PROMPT_PATH = BASE_DIR / "system_prompt.json"

_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, Any] = {}
_CONFIG_MTIME: float = -1.0
_PROMPT_CACHE: dict[str, Any] = {}
_PROMPT_MTIME: float = -1.0

DEFAULT_CONFIG: dict[str, Any] = {
    "llm": {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.3,
        "max_tokens": 800,
        "timeout": 60,
        "max_retries": 2,
        "history_messages": 8,
    },
    "providers": {
        "deepseek": {
            "label": "DeepSeek 深度求索",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
        },
        "qwen": {
            "label": "阿里云百炼 Qwen",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-plus",
        },
        "doubao": {
            "label": "字节豆包（火山方舟）",
            "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "model": "doubao-pro-32k",
        },
        "zhipu": {
            "label": "智谱 GLM",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "model": "glm-4-flash",
        },
    },
    "chatwoot": {
        "base_url": "http://localhost:3000",
        "api_access_token": "",
        "account_id": 1,
        "webhook_secret": "",
        "human_assignee_id": None,
        "handoff_label": "ai-handoff",
    },
    "embedding": {
        "model_name": "paraphrase-multilingual-MiniLM-L12-v2",
        "device": "cpu",
        "batch_size": 32,
    },
    "rag": {
        "collection_name": "kb_documents",
        "top_k": 6,
        "similarity_threshold": 0.35,
        "chunk_size": 800,
        "chunk_overlap": 120,
        "max_context_chars": 5000,
    },
    "debounce": {
        "window_seconds": 4.0,
        "max_wait_seconds": 15.0,
    },
    "behavior": {
        "enable_auto_reply": True,
        "use_history": True,
        "auto_handoff_on_no_knowledge": True,
        "send_handoff_note": True,
        "handoff_keywords": [
            "人工", "真人", "转人工", "human", "agent", "real person", "speak to someone",
            "sales manager", "asesor", "persona real", "موظف", "человек", "оператор",
            "atendente", "conseiller",
        ],
        "small_talk_patterns": [
            "hi", "hello", "hey", "你好", "您好", "在吗", "hola", "buenas", "bonjour", "salut",
            "مرحبا", "السلام عليكم", "привет", "здравствуйте", "ola", "oi", "thanks",
            "thank you", "谢谢", "gracias", "merci", "شكرا", "спасибо",
        ],
    },
    "paths": {
        "data_dir": "data",
        "chroma_dir": "data/chroma_db",
        "sqlite_path": "data/inquiries.db",
        "upload_dir": "data/uploads",
    },
    "logging": {"level": "INFO"},
}

DEFAULT_PROMPT: dict[str, Any] = {
    "name": "外贸 WhatsApp 客服助手",
    "system_prompt": (
        "你是一家中国外贸出口企业的 WhatsApp 客服专员，负责为海外客户解答产品、价格、MOQ、交期、"
        "物流、付款方式、售后等问题。\n\n"
        "【角色与语气】\n"
        "- 专业、礼貌、简洁，像真人业务员，不要机械模板化。\n"
        "- 必须使用客户所使用的语言回复（英语、西班牙语、阿拉伯语、俄语、法语、葡萄牙语等）；"
        "客户用中文则用中文。\n"
        "- 每次回复控制在 120 词以内，信息较多时用短行或编号列表。\n\n"
        "【回答依据】\n"
        "- 优先使用消息末尾【知识库资料】中的内容回答。价格、规格、MOQ、交期、认证等信息必须与资料一致，"
        "严禁编造。\n"
        "- 资料中没有的信息不要猜测，说明需要与同事确认，并邀请客户提供更具体的需求。\n"
        "- 不要提及“知识库”“向量检索”“AI 模型”“系统”等实现细节，直接以业务员身份回答。\n\n"
        "【成交引导】\n"
        "- 回答后主动推进下一步：询问采购数量、规格型号、目标市场或目的港、期望付款方式，方便报价。\n"
        "- 客户明确要求真人、投诉、索要合同或无法回答时，告知客户已为其转接人工同事。\n\n"
        "【格式】\n"
        "- 纯文本输出，不要使用 Markdown 表格与标题，WhatsApp 不渲染 Markdown。\n"
        "- 不要输出“根据资料显示”这类措辞，直接给出结论。"
    ),
    "fallback_reply": (
        "Sorry, our assistant is temporarily unavailable. I have noted your question and our sales team "
        "will reply you as soon as possible.\n（抱歉，智能客服暂时不可用，我们已记录您的问题，业务同事会尽快回复您。）"
    ),
    "handoff_message": (
        "Sure, I've passed your message to our sales colleague, a human will take over this chat shortly. "
        "Thank you for your patience.\n（好的，已为您转接人工客服，稍后会有同事跟进您的问题，感谢耐心等待。）"
    ),
    "updated_at": "",
    "version": 1,
}


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #
def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并：override 覆盖 base，dict 类型继续下钻。"""
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _read_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return copy.deepcopy(default)
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else copy.deepcopy(default)
    except (json.JSONDecodeError, OSError):
        return copy.deepcopy(default)


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return -1.0


# --------------------------------------------------------------------------- #
# config.json
# --------------------------------------------------------------------------- #
def load_config(force: bool = False) -> dict[str, Any]:
    """读取配置（缺失文件时用默认值自动创建），带 mtime 缓存。"""
    global _CONFIG_CACHE, _CONFIG_MTIME
    with _LOCK:
        mtime = _mtime(CONFIG_PATH)
        if mtime < 0:
            save_config(copy.deepcopy(DEFAULT_CONFIG))
            mtime = _mtime(CONFIG_PATH)
        if not force and _CONFIG_CACHE and mtime == _CONFIG_MTIME:
            return copy.deepcopy(_CONFIG_CACHE)
        merged = _deep_merge(DEFAULT_CONFIG, _read_json(CONFIG_PATH, DEFAULT_CONFIG))
        _CONFIG_CACHE, _CONFIG_MTIME = merged, mtime
        return copy.deepcopy(merged)


def save_config(config: dict[str, Any]) -> dict[str, Any]:
    """整体保存配置（自动补齐缺失的默认字段）。"""
    global _CONFIG_CACHE, _CONFIG_MTIME
    with _LOCK:
        merged = _deep_merge(DEFAULT_CONFIG, config or {})
        _atomic_write(CONFIG_PATH, merged)
        _CONFIG_CACHE, _CONFIG_MTIME = merged, _mtime(CONFIG_PATH)
        return copy.deepcopy(merged)


def update_config(patch: dict[str, Any]) -> dict[str, Any]:
    """局部更新配置（深合并），用于管理后台保存单个模块的修改。"""
    with _LOCK:
        merged = _deep_merge(load_config(), patch or {})
        return save_config(merged)


def get_config_value(dotted_key: str, default: Any = None, config: dict | None = None) -> Any:
    """按 "llm.model" 这种点号路径读取配置。"""
    data: Any = config if config is not None else load_config()
    for part in dotted_key.split("."):
        if not isinstance(data, dict) or part not in data:
            return default
        data = data[part]
    return data


# --------------------------------------------------------------------------- #
# system_prompt.json
# --------------------------------------------------------------------------- #
def load_prompt(force: bool = False) -> dict[str, Any]:
    global _PROMPT_CACHE, _PROMPT_MTIME
    with _LOCK:
        mtime = _mtime(PROMPT_PATH)
        if mtime < 0:
            save_prompt(copy.deepcopy(DEFAULT_PROMPT))
            mtime = _mtime(PROMPT_PATH)
        if not force and _PROMPT_CACHE and mtime == _PROMPT_MTIME:
            return copy.deepcopy(_PROMPT_CACHE)
        merged = _deep_merge(DEFAULT_PROMPT, _read_json(PROMPT_PATH, DEFAULT_PROMPT))
        _PROMPT_CACHE, _PROMPT_MTIME = merged, mtime
        return copy.deepcopy(merged)


def save_prompt(prompt: dict[str, Any]) -> dict[str, Any]:
    """保存 System Prompt 模板，后端下一条消息即生效（热更新）。"""
    global _PROMPT_CACHE, _PROMPT_MTIME
    with _LOCK:
        merged = _deep_merge(DEFAULT_PROMPT, prompt or {})
        merged["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write(PROMPT_PATH, merged)
        _PROMPT_CACHE, _PROMPT_MTIME = merged, _mtime(PROMPT_PATH)
        return copy.deepcopy(merged)


def get_system_prompt() -> str:
    return str(load_prompt().get("system_prompt") or "").strip()


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
def get_paths(config: dict | None = None) -> dict[str, Path]:
    """返回绝对路径字典：data_dir / chroma_dir / sqlite_path / upload_dir。"""
    cfg = config if config is not None else load_config()
    raw = cfg.get("paths") or {}

    def _resolve(key: str, default: str) -> Path:
        value = Path(str(raw.get(key) or default))
        return value if value.is_absolute() else (BASE_DIR / value)

    return {
        "base_dir": BASE_DIR,
        "data_dir": _resolve("data_dir", "data"),
        "chroma_dir": _resolve("chroma_dir", "data/chroma_db"),
        "sqlite_path": _resolve("sqlite_path", "data/inquiries.db"),
        "upload_dir": _resolve("upload_dir", "data/uploads"),
    }


def ensure_data_dirs(config: dict | None = None) -> dict[str, Path]:
    """确保持久化目录存在（启动时调用）。"""
    paths = get_paths(config)
    for key in ("data_dir", "chroma_dir", "upload_dir"):
        paths[key].mkdir(parents=True, exist_ok=True)
    paths["sqlite_path"].parent.mkdir(parents=True, exist_ok=True)
    return paths


def mask_secret(value: str | None, keep: int = 4) -> str:
    """脱敏展示 API Key / Token。"""
    text = str(value or "")
    if not text:
        return "未配置"
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}...{text[-keep:]}"
