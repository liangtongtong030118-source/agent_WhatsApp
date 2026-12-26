"""机器运行视频与广告映射管理：
1. 扫描 data/videos/ 目录，支持按文件名直接让大模型匹配并选择对应机型视频；
2. 校验文件名安全性（防路径穿越）与 WhatsApp 16MB 附件大小限制；
3. 解析与剥离大模型输出的 [[VIDEO:文件名]] 标记，确保内部指令不会发给客户；
4. 匹配 Facebook Click-to-WhatsApp 广告关键词/Ad ID → 对应机型。
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Any

from .config_manager import get_paths

SUPPORTED_VIDEO_SUFFIXES = {".mp4", ".mov", ".webm"}
MAX_WHATSAPP_VIDEO_BYTES = 16 * 1024 * 1024  # WhatsApp Cloud API 视频上限 16 MB
_VIDEO_TAG_RE = re.compile(r"\[\[\s*VIDEO\s*:\s*([^\]]+?)\s*\]\]", re.IGNORECASE)
_MAX_MENU_ITEMS = 80


def _guess_mime(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed and guessed.startswith("video/"):
        return guessed
    return {
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
    }.get(path.suffix.lower(), "video/mp4")


def list_videos(config: dict | None = None) -> list[dict[str, Any]]:
    """列出 data/videos/ 中所有受支持的视频文件。"""
    video_dir = get_paths(config)["videos_dir"]
    if not video_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(video_dir.iterdir(), key=lambda p: p.name.lower()):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_VIDEO_SUFFIXES:
            continue
        try:
            size_bytes = path.stat().st_size
        except OSError:
            continue
        items.append({
            "name": path.name,
            "stem": path.stem,
            "path": path,
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "sendable": size_bytes <= MAX_WHATSAPP_VIDEO_BYTES,
            "mime_type": _guess_mime(path),
        })
    return items


def find_video_by_name(raw_name: str, config: dict | None = None) -> dict[str, Any] | None:
    """仅在 data/videos/ 目录内安全匹配视频（防 ../ 路径穿越），兼容大小写与省略后缀。"""
    target = Path(str(raw_name or "").strip()).name.lower()
    if not target:
        return None
    videos = list_videos(config)
    for item in videos:
        if item["name"].lower() == target:
            return item
    # 容错：若模型只输出了去掉扩展名的文件名
    for item in videos:
        if item["stem"].lower() == target:
            return item
    return None


def format_video_menu(videos: list[dict[str, Any]]) -> str:
    """生成给大模型参考的可用视频文件名清单。"""
    if not videos:
        return ""
    lines = []
    for item in videos[:_MAX_MENU_ITEMS]:
        note = "" if item["sendable"] else "（超过16MB，仅记录提醒人工）"
        lines.append(f"- {item['name']}{note}")
    return "\n".join(lines)


def extract_video_tag(reply_text: str) -> tuple[str, list[str]]:
    """剥离回复中的 [[VIDEO:文件名]] 标记，返回 (干净回复正文, 请求发送的视频名列表)。"""
    text = reply_text or ""
    requested = [match.strip() for match in _VIDEO_TAG_RE.findall(text) if match.strip()]
    cleaned = _VIDEO_TAG_RE.sub("", text)
    # 收拾因移除标记留下的多余空行
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, list(dict.fromkeys(requested))


def match_ad_mapping(ad_text: str, mappings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """按广告 ID / 关键词匹配对应机型配置，优先匹配较长的关键词。"""
    haystack = str(ad_text or "").strip().lower()
    if not haystack or not mappings:
        return None
    candidates = sorted(
        (m for m in mappings if isinstance(m, dict) and str(m.get("match_text") or "").strip() and str(m.get("machine") or "").strip()),
        key=lambda m: len(str(m.get("match_text") or "").strip()),
        reverse=True,
    )
    for entry in candidates:
        needle = str(entry.get("match_text") or "").strip().lower()
        if needle.isascii() and len(needle) <= 4 and needle.isalnum():
            if re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack):
                return entry
        elif needle in haystack:
            return entry
    return None
