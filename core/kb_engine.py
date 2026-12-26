"""知识库引擎：结构化文档解析（PDF/Excel/Word）→ 原子切片 → 向量化 → 混合检索重排。

核心优化：
1. 报价表（Excel / PDF）与机器配置表（DOCX）按条目/机型结构化解析，保留表头与完整参数，避免跨页丢表头、行内腰斩及多行表格错位；
2. 自动修正阿拉伯语 PDF 视觉反转（Presentation Forms + RTL 行序），过滤 DOCX 内嵌图片噪点；
3. 混合检索（ChromaDB 向量语义 + 关键词/型号数字精确匹配 + 跨语种属性锚点 + 语种去重），解决多语言重复报价表稀释与型号数字不敏感问题；
4. Embedding 模型优先从本地 HuggingFace 缓存加载，避免冷启动阻塞。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .config_manager import get_paths, load_config

logger = logging.getLogger("whatsapp.kb")


class KBError(RuntimeError):
    """知识库相关异常（解析失败、依赖缺失等）。"""


SUPPORTED_SUFFIXES = {
    ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".csv", ".txt", ".md", ".markdown", ".pptx", ".html", ".htm",
}

_EMBEDDER_CACHE: dict[tuple[str, str], Any] = {}
_EMBEDDER_LOCK = threading.Lock()

_UPSERT_BATCH = 64

# 跨语种外贸询盘属性/品类锚点：将常见外语词映射到对应中英文技术词汇，辅助混合重排跨语种召回配置表/报价表
_CROSS_LINGUAL_ANCHORS: dict[str, tuple[str, ...]] = {
    "precio": ("price", "usd", "价格", "报价"),
    "preço": ("price", "usd", "价格", "报价"),
    "preis": ("price", "usd", "价格", "报价"),
    "prix": ("price", "usd", "价格", "报价"),
    "price": ("usd", "价格", "报价"),
    "cost": ("price", "usd", "价格"),
    "多少钱": ("price", "usd", "价格"),
    "价格": ("price", "usd"),
    "报价": ("price", "usd"),
    "potencia": ("power", "kw", "功率", "电机"),
    "power": ("kw", "功率", "主电机功率"),
    "leistung": ("power", "kw", "功率"),
    "功率": ("power", "kw"),
    "voltaje": ("voltage", "380v", "220v", "电压"),
    "voltage": ("380v", "220v", "电压", "工作电压"),
    "spannung": ("voltage", "380v", "电压"),
    "电压": ("voltage", "380v"),
    "dimension": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "dimensiones": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "size": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "abmessungen": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "尺寸": ("tamanho", "mm", "外形尺寸"),
    "外形尺寸": ("tamanho", "mm"),
    "peso": ("weight", "kg", "重量", "整机重量"),
    "weight": ("peso", "kg", "重量", "整机重量"),
    "gewicht": ("peso", "kg", "重量", "整机重量"),
    "重量": ("peso", "kg", "整机重量"),
    "spec": ("config", "参数", "配置", "规格", "型号"),
    "specs": ("config", "参数", "配置", "规格"),
    "specification": ("config", "参数", "配置", "规格"),
    "specifications": ("config", "参数", "配置", "规格"),
    "config": ("参数", "配置"),
    "配置": ("spec", "参数"),
    "参数": ("spec", "配置"),
    "maquina": ("machine", "saw", "锯", "机"),
    "máquina": ("machine", "saw", "锯", "机"),
    "maquinas": ("machine", "saw", "双头锯", "门窗"),
    "máquinas": ("machine", "saw", "双头锯", "门窗"),
    "ventanas": ("window", "aluminum", "铝门窗", "双头锯"),
    "machine": ("锯", "机", "加工中心"),
    "maschine": ("machine", "锯", "机"),
    "saw": ("锯", "双头锯", "säge"),
    "säge": ("saw", "锯", "双头锯"),
    "sierra": ("saw", "锯", "双头锯"),
    "double": ("双头", "doppelkopf"),
    "doppelkopf": ("double", "双头", "双头锯"),
    "fixed": ("固定", "fest"),
    "fija": ("fixed", "固定"),
    "fest": ("fixed", "固定"),
    "internal": ("内摆", "innen"),
    "external": ("外摆", "außen"),
    "crimping": ("组角", "组角机", "angle assembly", "eckverbinder"),
    "corner": ("组角", "组角机", "角码", "护角", "angle assembly", "eckverbinder"),
    "angle": ("组角", "angle assembly"),
    "assembly": ("组角", "组装", "angle assembly"),
    "esquina": ("corner", "组角", "angle assembly"),
    "eckverbinder": ("corner", "组角", "护角"),
    "углообжимной": ("corner", "组角", "angle assembly"),
    "drilling": ("钻", "钻铣", "打孔"),
    "milling": ("铣", "铣床", "端面铣"),
    "glass": ("玻璃", "glas"),
    "bending": ("弯弧", "弯弧机"),
    "cutting": ("切割", "切割机"),
    # 俄语 / 法语 / 葡萄牙语 / 阿语常用外贸锚点
    "цена": ("price", "usd", "价格", "报价"),
    "мощность": ("power", "kw", "功率", "电机"),
    "напряжение": ("voltage", "380v", "220v", "电压"),
    "размер": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "размеры": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "вес": ("weight", "peso", "kg", "重量"),
    "характеристики": ("config", "参数", "配置", "规格"),
    "станок": ("machine", "锯", "机"),
    "пила": ("saw", "锯", "双头锯"),
    "puissance": ("power", "kw", "功率"),
    "tension": ("voltage", "380v", "220v", "电压"),
    "poids": ("weight", "peso", "kg", "重量"),
    "dimensions": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "scie": ("saw", "锯", "双头锯"),
    "potência": ("power", "kw", "功率"),
    "tensão": ("voltage", "380v", "220v", "电压"),
    "dimensões": ("tamanho", "mm", "外形尺寸", "尺寸"),
    "serra": ("saw", "锯", "双头锯"),
    "سعر": ("price", "usd", "价格", "报价"),
    "السعر": ("price", "usd", "价格", "报价"),
    "قوة": ("power", "kw", "功率"),
    "جهد": ("voltage", "380v", "220v", "电压"),
    "وزن": ("weight", "peso", "kg", "重量"),
    "مواصفات": ("config", "参数", "配置", "规格"),
    "منشار": ("saw", "锯", "双头锯"),
}

_STOP_TOKENS = {
    "the", "a", "an", "is", "are", "was", "were", "of", "for", "to", "in", "on", "at", "and", "or",
    "with", "what", "how", "much", "your", "you", "can", "do", "does", "this", "that", "from",
    "it", "my", "me", "we", "us", "he", "be", "am", "pm", "no", "id",
    "de", "la", "el", "en", "y", "por", "para", "que", "como", "cual", "cuanto", "hola", "hi", "hello",
    "es", "un", "una", "los", "las", "del", "con", "sin", "se", "si", "sí",
    "le", "les", "des", "une", "et", "ou",
    "der", "die", "das", "und", "wie", "ist", "ein", "eine", "für", "mit", "von", "zu",
    "请", "问", "的", "了", "吗", "呢", "是", "有", "和", "与", "在", "一下", "多少", "什么",
}

_ARABIC_PRESENTATION_RE = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LTR_RUN_RE = re.compile(r"[A-Za-z0-9]+(?:[.*:/+\-][A-Za-z0-9]+)*")
_OTHER_SCRIPT_RE = re.compile(r"[\u0900-\u097F\u10A0-\u10FF\u0600-\u06FF]")  # Devanagari / Georgian / Arabic


def get_embedder(model_name: str, device: str = "cpu") -> Any:
    """进程内复用同一个 Embedding 模型，优先离线缓存秒级加载。"""
    key = (model_name, device)
    with _EMBEDDER_LOCK:
        if key not in _EMBEDDER_CACHE:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:  # pragma: no cover - 依赖缺失
                raise KBError("未安装 sentence-transformers，请先执行 pip install -r requirements.txt") from exc
            try:
                _EMBEDDER_CACHE[key] = SentenceTransformer(model_name, device=device, local_files_only=True)
            except Exception:  # noqa: BLE001 - 本地尚无缓存时再联网拉取
                _EMBEDDER_CACHE[key] = SentenceTransformer(model_name, device=device)
        return _EMBEDDER_CACHE[key]


# --------------------------------------------------------------------------- #
# 文本清洗与结构化解析辅助
# --------------------------------------------------------------------------- #
def _clean_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat"}:
        return ""
    # 清理 Excel 浮点数序号（如 "1.0" -> "1"）
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "; ".join(lines)


def _fix_visual_rtl_line(line: str) -> str:
    """将 PDF 按视觉从左到右输出的阿语行恢复为逻辑顺序，同时保持数字/英文片段正向。"""
    norm = unicodedata.normalize("NFKC", line)
    if not _ARABIC_CHAR_RE.search(norm):
        return norm
    reversed_line = norm[::-1]
    return _LTR_RUN_RE.sub(lambda m: m.group(0)[::-1], reversed_line)


def _clean_pdf_cell(value: Any, fix_rtl: bool = False) -> str:
    if value is None:
        return ""
    raw = str(value)
    has_presentation = bool(_ARABIC_PRESENTATION_RE.search(raw))
    raw_lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
    raw_lines = [line for line in raw_lines if line]
    if not raw_lines:
        return ""

    is_rtl = fix_rtl or has_presentation
    if is_rtl:
        # 仅在 RTL 场景下剔除 PDF 边缘换行产生的孤立单字母行（如末尾残留的 ا / ر）
        while len(raw_lines) > 1 and len(raw_lines[-1]) == 1 and not raw_lines[-1].isdigit():
            raw_lines.pop()
        lines = [_fix_visual_rtl_line(line) for line in raw_lines]
        # 规格列通常是多行 "键: 值"（从上到下）；长句描述在部分阿语 PDF 中会被按从下到上提取（首行以句点开头）
        is_kv_block = len(lines) >= 2 and sum(1 for ln in lines if ":" in ln or "：" in ln) >= max(2, len(lines) - 1)
        if len(lines) >= 2 and not is_kv_block:
            if raw_lines[0].startswith((".", "。")) or (len(raw_lines[-1]) <= 8 and not raw_lines[-1].startswith((".", "。"))):
                lines.reverse()
        return "; ".join(lines)

    return "; ".join(raw_lines)


def _normalize_header_cell(cell: str, idx: int) -> str:
    col_clean = re.sub(r"\s+", " ", cell).strip()
    if not col_clean:
        return "序号" if idx == 0 else f"列{idx + 1}"
    # 修复 PDF 窄列表头换行造成的断裂单词（如 "Quan; tity" -> "Quantity"）
    col_clean = re.sub(r"([A-Za-z]{2,});\s+([a-z]{2,})", r"\1\2", col_clean)
    return col_clean


def _looks_like_header(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    if len(non_empty) < 3:
        return False
    # 若包含过多纯数字或长描述/价格数字，通常不是表头而是数据行
    if any(re.search(r"\d{3,}\s*(?:usd|rmb|eur|\$)|\*", c.lower()) for c in non_empty):
        return False
    avg_len = sum(len(c) for c in non_empty) / len(non_empty)
    return avg_len <= 32


def _format_table_records(
    rows: list[list[str]],
    source_label: str,
    active_headers: list[str] | None = None,
) -> tuple[list[str], list[str] | None]:
    """把二维表格 rows 转为原子结构化条目（保留表头，返回 (sections, updated_headers)）。"""
    if not rows:
        return [], active_headers

    headers = list(active_headers) if active_headers else None
    sections: list[str] = []
    banner_notes: list[str] = []

    for row in rows:
        non_empty = [c for c in row if c]
        if not non_empty:
            continue
        # 只有 1 列非空通常是顶部标题横幅（如 "Professional aluminum window equipment manufacturer..."）
        if len(non_empty) == 1 and len(row) >= 3:
            banner_notes.append(non_empty[0])
            continue

        if _looks_like_header(row):
            # 补齐空白表头占位名（如第 0 列序号列），并拼接换行断裂的英文表头
            headers = [_normalize_header_cell(col, idx) for idx, col in enumerate(row)]
            continue

        if headers is None:
            headers = [("序号" if idx == 0 else f"字段{idx + 1}") for idx in range(len(row))]

        # 构造结构化单条产品记录
        fields: list[tuple[str, str]] = []
        title_candidate = ""
        seq_candidate = ""
        for idx, value in enumerate(row):
            if not value:
                continue
            key = headers[idx] if idx < len(headers) else f"字段{idx + 1}"
            if idx == 0 and re.fullmatch(r"\d{1,4}", value):
                seq_candidate = value
            elif not title_candidate and not re.fullmatch(r"\d{1,4}", value):
                title_candidate = value
            fields.append((key, value))

        if not fields:
            continue

        short_title = (title_candidate or fields[0][1])[:72]
        heading = f"## [{source_label}] #{seq_candidate} {short_title}" if seq_candidate else f"## [{source_label}] {short_title}"
        lines = [heading]
        if banner_notes:
            lines.append(f"- 文档说明: {' | '.join(banner_notes[:2])}")
        for key, value in fields:
            lines.append(f"- {key}: {value}")
        sections.append("\n".join(lines))

    return sections, headers


# --------------------------------------------------------------------------- #
# 混合检索分词与评分辅助
# --------------------------------------------------------------------------- #
def _detect_query_lang_hint(query: str) -> str:
    if re.search(r"[\u4e00-\u9fff]", query):
        return "zh"
    if re.search(r"[\u0600-\u06ff]", query):
        return "ar"
    if re.search(r"[\u0900-\u097f]", query):
        return "hi"
    if re.search(r"[\u10a0-\u10ff]", query):
        return "ka"
    if re.search(r"[\u0400-\u04ff]", query):
        return "ru"
    lowered = query.lower()
    if any(w in lowered for w in ("preis", "maschine", "doppelkopf", "wie ", "für ", "und ")):
        return "de"
    return "latin"


def _extract_query_features(query: str) -> dict[str, Any]:
    lowered = (query or "").lower()
    raw_words = re.findall(r"[a-z0-9\u00c0-\u024f\u0400-\u04ff]+|[\u4e00-\u9fff]+|[\u0600-\u06ff]+", lowered)

    numbers: set[str] = set()
    keywords: set[str] = set()
    expanded: set[str] = set()

    for token in raw_words:
        if token in _STOP_TOKENS:
            continue
        if re.fullmatch(r"\d{2,5}", token):
            numbers.add(token)
            keywords.add(token)
        elif re.search(r"\d", token):
            keywords.add(token)
            for num in re.findall(r"\d{2,5}", token):
                numbers.add(num)
        elif re.search(r"[\u4e00-\u9fff]", token):
            keywords.add(token)
            # 切分 2-3 字中文片段，便于匹配长复合词（如 "550数控固定双头锯多少钱"）
            if len(token) >= 2:
                for n in (2, 3, 4):
                    for i in range(len(token) - n + 1):
                        sub = token[i : i + n]
                        if sub not in _STOP_TOKENS:
                            keywords.add(sub)
        elif len(token) >= 2:
            keywords.add(token)

    for kw in list(keywords):
        if kw in _CROSS_LINGUAL_ANCHORS:
            expanded.update(_CROSS_LINGUAL_ANCHORS[kw])

    return {
        "numbers": numbers,
        "keywords": keywords,
        "expanded": expanded,
        "lang": _detect_query_lang_hint(query),
    }


def _extract_doc_edition(source: str) -> str:
    """从文件名提取报价期次（如 2026-07 / 2026-12），防止不同月份序号错位的条目被误合并。"""
    m = re.search(r"(20\d{2}).{0,6}?(\d{1,2})月", source or "")
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.search(r"(20\d{2})[-_/](\d{1,2})", source or "")
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    return ""


def _source_label_from(file_path: Path, source_name: str | None = None) -> str:
    if source_name:
        return Path(source_name).stem
    return re.sub(r"^\d{8,}_", "", file_path.stem)


def _strip_heading_source(header_line: str) -> str:
    """剥离 '## [来源文件名] #序号 ' 前缀，避免文件名中的年份（如 2026）被误判为产品型号。"""
    title = re.sub(r"^#{1,6}\s*\[[^\]]*\]\s*", "", header_line or "")
    title = re.sub(r"^#\d+\s*", "", title)
    return title.strip()


def _chunk_item_key(doc: str, meta: dict) -> str:
    """识别同期次不同语种报价表中的同一条目（跨月份序号可能错位，因此必须带期次）。"""
    first_line = (doc or "").splitlines()[0] if doc else ""
    title = _strip_heading_source(first_line)
    m = re.search(r"#(\d+)\b", first_line)
    src = str(meta.get("source") or "")
    is_spec = "配置" in src or "spec" in src.lower()
    kind = "spec" if is_spec else "quote"
    edition = _extract_doc_edition(src)
    if m:
        return f"{kind}:{edition}:#{m.group(1)}" if edition else f"{kind}:#{m.group(1)}"
    # 按标题里的关键型号归并（已剥离文件名中的年份）
    nums = re.findall(r"\b\d{3,4}\b", title)
    if nums:
        prefix = f"{kind}:{edition}" if edition else kind
        return f"{prefix}:model:{'-'.join(nums[:2])}"
    return f"{src}:{meta.get('chunk_index', '')}"


class KBEngine:
    """ChromaDB 知识库读写与混合检索封装。"""

    def __init__(self, config: dict | None = None):
        self._config_override = config
        self._client: Any = None
        self._client_dir: str = ""
        self._collection: Any = None
        self._collection_name: str = ""
        self._embedder: Any = None
        self._embedder_key: tuple[str, str] | None = None
        self._init_lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # 基础资源
    # ------------------------------------------------------------------ #
    @property
    def config(self) -> dict:
        return self._config_override or load_config()

    @property
    def embedder(self) -> Any:
        with self._init_lock:
            emb = self.config.get("embedding") or {}
            key = (
                str(emb.get("model_name") or "paraphrase-multilingual-MiniLM-L12-v2"),
                str(emb.get("device") or "cpu"),
            )
            if self._embedder is None or self._embedder_key != key:
                self._embedder = get_embedder(key[0], key[1])
                self._embedder_key = key
            return self._embedder

    @property
    def client(self) -> Any:
        with self._init_lock:
            paths = get_paths(self.config)
            chroma_dir = str(paths["chroma_dir"])
            if self._client is None or self._client_dir != chroma_dir:
                try:
                    import chromadb
                    from chromadb.config import Settings
                except ImportError as exc:  # pragma: no cover - 依赖缺失
                    raise KBError("未安装 chromadb，请先执行 pip install -r requirements.txt") from exc
                paths["chroma_dir"].mkdir(parents=True, exist_ok=True)
                self._client = chromadb.PersistentClient(
                    path=chroma_dir,
                    settings=Settings(anonymized_telemetry=False, allow_reset=True),
                )
                self._client_dir = chroma_dir
                self._collection = None
            return self._client

    @property
    def collection(self) -> Any:
        with self._init_lock:
            name = str((self.config.get("rag") or {}).get("collection_name") or "kb_documents")
            # 先访问 self.client，确保路径变更时清空旧 collection 句柄
            client = self.client
            if self._collection is None or self._collection_name != name:
                self._collection = client.get_or_create_collection(
                    name=name,
                    metadata={"hnsw:space": "cosine"},
                )
                self._collection_name = name
            return self._collection

    def _invalidate_collection(self) -> None:
        with self._init_lock:
            self._collection = None
            self._collection_name = ""

    @staticmethod
    def _is_stale_collection_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return any(k in text for k in ("does not exist", "not found", "deleted", "no such collection"))

    def _embed(self, texts: list[str]) -> list[list[float]]:
        emb = self.config.get("embedding") or {}
        vectors = self.embedder.encode(
            texts,
            batch_size=int(emb.get("batch_size") or 32),
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return [list(map(float, vec)) for vec in vectors]

    # ------------------------------------------------------------------ #
    # 结构化文档解析（Excel / PDF / Word / 通用 Markdown）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _read_plain(path: Path) -> str:
        for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
            try:
                return path.read_text(encoding=encoding)
            except (UnicodeDecodeError, LookupError):
                continue
        return ""

    @staticmethod
    def _parse_excel(file_path: Path, label: str | None = None) -> str:
        """解析 .xls / .xlsx，按产品行保留表头，避免合并单元格/NaN/截断丢失价格。"""
        suffix = file_path.suffix.lower()
        base_label = label or _source_label_from(file_path)
        sections: list[str] = []

        if suffix == ".xls":
            try:
                import xlrd
            except ImportError:
                xlrd = None
            if xlrd is not None:
                wb = xlrd.open_workbook(str(file_path))
                for sheet_name in wb.sheet_names():
                    sh = wb.sheet_by_name(sheet_name)
                    if sh.nrows == 0 or sh.ncols == 0:
                        continue
                    rows = [
                        [_clean_cell(sh.cell_value(r, c)) for c in range(sh.ncols)]
                        for r in range(sh.nrows)
                    ]
                    sheet_sections, _ = _format_table_records(rows, f"{base_label}/{sheet_name}")
                    sections.extend(sheet_sections)
                if sections:
                    return "\n\n".join(sections)

        if suffix == ".xlsx":
            try:
                import openpyxl
            except ImportError:
                openpyxl = None
            if openpyxl is not None:
                wb = openpyxl.load_workbook(str(file_path), data_only=True, read_only=True)
                try:
                    for sheet_name in wb.sheetnames:
                        ws = wb[sheet_name]
                        rows = [
                            [_clean_cell(cell) for cell in row]
                            for row in ws.iter_rows(values_only=True)
                        ]
                        sheet_sections, _ = _format_table_records(rows, f"{base_label}/{sheet_name}")
                        sections.extend(sheet_sections)
                finally:
                    wb.close()
                if sections:
                    return "\n\n".join(sections)

        return ""

    @staticmethod
    def _parse_pdf(file_path: Path, label: str | None = None) -> str:
        """优先使用 pdfplumber 抽取跨页表格与正文，修复阿语视觉反转，保留完整产品行。"""
        try:
            import pdfplumber
        except ImportError:
            return ""

        base_label = label or _source_label_from(file_path)
        sections: list[str] = []
        active_headers: list[str] | None = None
        is_arabic_doc = False

        with pdfplumber.open(str(file_path)) as pdf:
            for page_idx, page in enumerate(pdf.pages, 1):
                tables = page.extract_tables() or []
                if tables:
                    for table in tables:
                        if not table:
                            continue
                        sample = " ".join(str(c or "") for row in table[:3] for c in row)
                        if _ARABIC_PRESENTATION_RE.search(sample):
                            is_arabic_doc = True

                        cleaned_rows: list[list[str]] = []
                        for row in table:
                            cleaned = [_clean_pdf_cell(cell, fix_rtl=is_arabic_doc) for cell in row]
                            if is_arabic_doc:
                                cleaned = list(reversed(cleaned))
                            if any(cleaned):
                                cleaned_rows.append(cleaned)

                        page_sections, active_headers = _format_table_records(
                            cleaned_rows, base_label, active_headers=active_headers
                        )
                        sections.extend(page_sections)
                else:
                    text = (page.extract_text() or "").strip()
                    if text:
                        if _ARABIC_PRESENTATION_RE.search(text):
                            is_arabic_doc = True
                        if is_arabic_doc:
                            text = "\n".join(_fix_visual_rtl_line(line) for line in text.splitlines())
                        # 跳过仅含孤立尺寸/页码碎片（几乎无文字）的空白尾页，避免生成向量噪点
                        alpha_chars = re.findall(r"[^\d\s*×xX.,:/+\-()\[\]{}|_#]", text)
                        if len(alpha_chars) < 3:
                            continue
                        sections.append(f"## [{base_label}] P.{page_idx}\n{text}")

        return "\n\n".join(sections)

    @staticmethod
    def _parse_docx(file_path: Path, label: str | None = None) -> str:
        """直接按文档顺序解析 DOCX 段落与配置表，把标题与紧随其后的参数表绑定为完整条目。"""
        base_label = label or _source_label_from(file_path)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        try:
            with zipfile.ZipFile(str(file_path)) as zf:
                if "word/document.xml" not in zf.namelist():
                    return ""
                root = ET.fromstring(zf.read("word/document.xml"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("DOCX XML 解析失败（%s）：%s", file_path.name, exc)
            return ""

        body = root.find("w:body", ns)
        if body is None:
            return ""

        def _cell_text(el: ET.Element) -> str:
            parts = []
            for p in el.findall(".//w:p", ns):
                txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                if txt:
                    parts.append(txt)
            if not parts:
                txt = "".join(t.text or "" for t in el.findall(".//w:t", ns)).strip()
                return txt
            return " ".join(parts)

        sections: list[str] = []
        pending_title = ""

        for child in body:
            tag = child.tag.split("}")[-1]
            if tag == "p":
                txt = "".join(t.text or "" for t in child.findall(".//w:t", ns)).strip()
                if not txt:
                    continue
                if pending_title:
                    sections.append(f"## [{base_label}] {pending_title}")
                pending_title = txt
            elif tag == "tbl":
                rows: list[list[str]] = []
                for tr in child.findall("w:tr", ns):
                    cells = [_clean_cell(_cell_text(tc)) for tc in tr.findall("w:tc", ns)]
                    if any(cells):
                        rows.append(cells)
                if not rows:
                    continue

                title = pending_title or f"{base_label} 参数表"
                pending_title = ""

                # 判断是否为 4 列（或偶数对）键值对配置表，如 [外形尺寸, 6000*1500, 整机重量, 1200KG]
                even_kv = all(len(r) in (2, 4, 6) for r in rows)
                first_row_looks_kv = len(rows[0]) == 4 and bool(rows[0][0]) and bool(rows[0][1]) and not _looks_like_header(rows[0])
                if even_kv and (len(rows[0]) == 2 or first_row_looks_kv):
                    lines = [f"## [{base_label}] {title}"]
                    for r in rows:
                        for i in range(0, len(r), 2):
                            k = r[i] if i < len(r) else ""
                            v = r[i + 1] if i + 1 < len(r) else ""
                            if k and v:
                                lines.append(f"- {k}: {v}")
                            elif k or v:
                                lines.append(f"- {k or v}")
                    sections.append("\n".join(lines))
                else:
                    tbl_sections, _ = _format_table_records(rows, f"{base_label}/{title}")
                    if tbl_sections:
                        sections.extend(tbl_sections)

        if pending_title:
            sections.append(f"## [{base_label}] {pending_title}")

        return "\n\n".join(sections)

    def parse_document(self, path: str | Path, source_name: str | None = None) -> str:
        """按文档类型选择最佳结构化解析器，失败时记录日志并回退 MarkItDown / 纯文本。"""
        file_path = Path(path)
        if not file_path.exists():
            raise KBError(f"文件不存在: {file_path}")
        suffix = file_path.suffix.lower()
        label = _source_label_from(file_path, source_name)

        if suffix in {".txt", ".md", ".markdown", ".csv"}:
            text = self._read_plain(file_path)
            if text.strip():
                return text

        if suffix in {".xls", ".xlsx"}:
            try:
                parsed = self._parse_excel(file_path, label=label)
                if parsed.strip():
                    return parsed
            except Exception as exc:  # noqa: BLE001 - 解析异常回退 MarkItDown
                logger.warning("Excel 结构化解析失败，回退 MarkItDown（%s）：%s", file_path.name, exc)

        if suffix == ".pdf":
            try:
                parsed = self._parse_pdf(file_path, label=label)
                if parsed.strip():
                    return parsed
            except Exception as exc:  # noqa: BLE001
                logger.warning("PDF 结构化解析失败，回退 MarkItDown（%s）：%s", file_path.name, exc)

        if suffix == ".docx":
            try:
                parsed = self._parse_docx(file_path, label=label)
                if parsed.strip():
                    return parsed
            except Exception as exc:  # noqa: BLE001
                logger.warning("DOCX 结构化解析失败，回退 MarkItDown（%s）：%s", file_path.name, exc)

        try:
            from markitdown import MarkItDown
        except ImportError as exc:
            raise KBError("未安装 markitdown，请先执行 pip install -r requirements.txt") from exc

        try:
            try:
                converter = MarkItDown(enable_plugins=False)
            except TypeError:  # 兼容旧版本签名
                converter = MarkItDown()
            result = converter.convert(str(file_path))
            text = (getattr(result, "text_content", "") or "").strip()
        except Exception as exc:  # noqa: BLE001 - 不同格式抛错类型不统一
            text = self._read_plain(file_path).strip()
            if not text:
                raise KBError(f"文档解析失败：{file_path.name}（{exc}）") from exc

        # 清理 MarkItDown 可能残留的 base64 图片占位
        text = re.sub(r"!\[[^\]]*\]\(data:image/[^)]+\)", "", text)
        if not text.strip():
            raise KBError(f"文档内容为空或无法提取文本：{file_path.name}")
        return text

    def split_text(self, text: str) -> list[str]:
        """优先按结构化产品/机型标题（## ）原子切分，确保单台设备参数与价格不被腰斩。"""
        try:
            from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter
        except ImportError as exc:
            raise KBError("未安装 langchain-text-splitters，请先执行 pip install -r requirements.txt") from exc

        rag = self.config.get("rag") or {}
        chunk_size = int(rag.get("chunk_size") or 800)
        chunk_overlap = int(rag.get("chunk_overlap") or 120)
        # 单个完整产品条目或配置表适当放宽原子上限，宁可略大也不把名称和价格拆到两块
        atomic_limit = max(chunk_size, 1500)

        sections: list[str] = []
        if re.search(r"^#{1,6}\s+\S", text or "", flags=re.MULTILINE):
            try:
                header_splitter = MarkdownHeaderTextSplitter(
                    headers_to_split_on=[("#", "h1"), ("##", "h2"), ("###", "h3")],
                    strip_headers=False,
                )
                sections = [doc.page_content.strip() for doc in header_splitter.split_text(text) if doc.page_content.strip()]
            except Exception:  # noqa: BLE001
                sections = [text]
        if not sections:
            sections = [text]

        recursive = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            separators=["\n## ", "\n### ", "\n\n", "\n", "。 ", "。", "；", "; ", ". ", "! ", "? ", "，", ", ", " ", ""],
            length_function=len,
        )
        chunks: list[str] = []
        for section in sections:
            if len(section) <= atomic_limit and section.startswith("#"):
                chunks.append(section)
            else:
                parts = recursive.split_text(section)
                if section.startswith("#") and len(parts) > 1:
                    header_line = section.splitlines()[0].strip()
                    parts = [
                        part if part.startswith("#") else f"{header_line}\n{part}"
                        for part in parts
                    ]
                chunks.extend(parts)

        cleaned = [chunk.strip() for chunk in chunks]
        return [chunk for chunk in cleaned if len(chunk) >= 10]

    # ------------------------------------------------------------------ #
    # 写入与重建
    # ------------------------------------------------------------------ #
    @staticmethod
    def _source_id(source: str) -> str:
        return hashlib.md5(source.encode("utf-8")).hexdigest()[:12]

    def ingest_file(
        self,
        file_path: str | Path,
        source_name: str | None = None,
        extra_metadata: dict | None = None,
    ) -> dict:
        """解析并入库单个文件；同名文件重复上传时为覆盖更新。"""
        path = Path(file_path)
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise KBError(f"不支持的文档类型：{suffix or path.name}（支持 {', '.join(sorted(SUPPORTED_SUFFIXES))}）")

        final_source = source_name or path.name
        text = self.parse_document(path, source_name=final_source)
        metadata = {
            "file_type": suffix.lstrip("."),
            "source_path": str(path),
            **(extra_metadata or {}),
        }
        return self.ingest_text(text, final_source, metadata=metadata)

    def ingest_text(self, text: str, source: str, metadata: dict | None = None) -> dict:
        """文本切片、向量化并安全覆盖写入 ChromaDB（先算向量并 upsert，再删多余旧切片）。"""
        clean = (text or "").strip()
        if len(clean) < 10:
            raise KBError(f"文本内容过短，无法入库：{source}")

        chunks = self.split_text(clean)
        if not chunks:
            raise KBError(f"切片结果为空，请检查文档内容：{source}")

        # 先计算向量，确保失败时不会把原有知识源清空
        vectors = self._embed(chunks)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prefix = self._source_id(source)
        base_meta = {k: v for k, v in (metadata or {}).items() if isinstance(v, (str, int, float, bool))}

        ids: list[str] = []
        metas: list[dict] = []
        for index, chunk in enumerate(chunks):
            ids.append(f"{prefix}-{index:04d}")
            metas.append({
                **base_meta,
                "source": source,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "char_count": len(chunk),
                "ingested_at": now,
            })

        collection = self.collection
        for start in range(0, len(chunks), _UPSERT_BATCH):
            end = start + _UPSERT_BATCH
            collection.upsert(
                ids=ids[start:end],
                embeddings=vectors[start:end],
                documents=chunks[start:end],
                metadatas=metas[start:end],
            )

        # 仅删除新版本不再需要的旧切片 ID
        new_id_set = set(ids)
        existing = collection.get(where={"source": source}, include=[])
        stale_ids = [eid for eid in (existing.get("ids") or []) if eid not in new_id_set]
        if stale_ids:
            collection.delete(ids=stale_ids)

        return {"source": source, "chunks": len(chunks), "chars": len(clean), "updated_at": now}

    def reingest_all(self) -> list[dict]:
        """根据已有知识源记录的原文件路径，重新解析并重建向量索引。"""
        data = self.collection.get(include=["metadatas"])
        source_paths: dict[str, Path] = {}
        for meta in data.get("metadatas") or []:
            meta = meta or {}
            src = str(meta.get("source") or "")
            raw_path = str(meta.get("source_path") or "")
            if src and raw_path:
                source_paths[src] = Path(raw_path)

        # 若向量库为空但 uploads 目录有文件，也自动扫描补全
        if not source_paths:
            upload_dir = get_paths(self.config)["upload_dir"]
            if upload_dir.exists():
                for file_path in sorted(upload_dir.iterdir()):
                    if file_path.is_file() and file_path.suffix.lower() in SUPPORTED_SUFFIXES:
                        clean_name = re.sub(r"^\d{8,}_", "", file_path.name)
                        source_paths[clean_name] = file_path

        results: list[dict] = []
        for source, path in sorted(source_paths.items()):
            if not path.exists():
                results.append({"source": source, "status": "跳过（原文件不存在）", "chunks": 0, "chars": 0})
                continue
            try:
                info = self.ingest_file(path, source_name=source)
                results.append({"source": source, "status": "成功", "chunks": info["chunks"], "chars": info["chars"]})
            except Exception as exc:  # noqa: BLE001
                results.append({"source": source, "status": f"失败：{exc}", "chunks": 0, "chars": 0})
        return results

    # ------------------------------------------------------------------ #
    # 混合检索与重排
    # ------------------------------------------------------------------ #
    @staticmethod
    def _term_matches(term: str, text_lower: str) -> bool:
        if term.isascii() and len(term) <= 3 and term.isalpha():
            return bool(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", text_lower))
        return term in text_lower

    @staticmethod
    def _lexical_score(doc: str, source: str, features: dict[str, Any]) -> tuple[float, float]:
        """计算文档与查询的词法/型号匹配增益及语种亲和微调。返回 (lex_boost, lang_adjust)。"""
        doc_lower = (doc or "").lower()
        header_line = doc_lower.splitlines()[0] if doc_lower else ""
        header_title = _strip_heading_source(header_line)
        src_lower = (source or "").lower()

        numbers: set[str] = features["numbers"]
        keywords: set[str] = features["keywords"]
        expanded: set[str] = features["expanded"]
        query_lang: str = features["lang"]

        boost = 0.0

        # 1) 型号/数字精确匹配：外贸询盘最关键区分度（如 550 vs 450 vs 1250）
        if numbers:
            matched_nums = sum(1 for n in numbers if re.search(rf"(?<!\d){re.escape(n)}(?!\d)", doc_lower))
            header_nums = sum(1 for n in numbers if re.search(rf"(?<!\d){re.escape(n)}(?!\d)", header_title))
            if matched_nums > 0:
                boost += 0.28 * (matched_nums / len(numbers))
                if header_nums > 0:
                    boost += 0.22
            else:
                # 查询明确包含型号数字，而候选标题出现了其他型号数字，则强降权避免串台（已剥离文件名年份）
                other_models = re.findall(r"\b\d{3,4}\b", header_title)
                if other_models:
                    boost -= 0.25

        # 2) 原词关键词命中（对数饱和，短 ASCII 词按字母边界匹配避免误撞子串）
        non_num_kw = [k for k in keywords if k not in numbers]
        if non_num_kw:
            kw_hits = sum(1 for k in non_num_kw if KBEngine._term_matches(k, doc_lower))
            if kw_hits:
                boost += min(0.28, 0.14 * math.log1p(kw_hits) / math.log1p(max(len(non_num_kw), 2)) * 2.2)

        # 3) 跨语种同义锚点命中（帮助西/德/俄/法/葡/阿/英询盘召回中文配置表与英文报价表）
        if expanded:
            exp_hits = sum(1 for term in expanded if KBEngine._term_matches(term, doc_lower))
            if exp_hits:
                boost += min(0.22, 0.05 * exp_hits)

        # 4) 语种亲和微调：避免非目标语种（印地/格鲁吉亚/阿语）挤占中文/西语/英语/德语/俄语查询窗口
        lang_adjust = 0.0
        has_other_script = bool(_OTHER_SCRIPT_RE.search(doc))
        if query_lang in ("zh", "latin", "de", "ru"):
            if query_lang == "de" and ("德语" in src_lower or "german" in src_lower):
                lang_adjust += 0.12
            elif query_lang == "ru" and re.search(r"[\u0400-\u04ff]", doc):
                lang_adjust += 0.12
            elif has_other_script:
                lang_adjust -= 0.18
            elif query_lang == "zh" and re.search(r"[\u4e00-\u9fff]", doc):
                lang_adjust += 0.10
            elif query_lang in ("latin", "de", "ru") and not has_other_script:
                if query_lang == "latin":
                    lang_adjust += 0.08
                if re.search(r"[\u4e00-\u9fff]", doc) and "配置" in src_lower:
                    lang_adjust += 0.04
        elif query_lang == "ar" and _ARABIC_CHAR_RE.search(doc):
            lang_adjust += 0.15
        elif query_lang == "hi" and re.search(r"[\u0900-\u097f]", doc):
            lang_adjust += 0.15
        elif query_lang == "ka" and re.search(r"[\u10a0-\u10ff]", doc):
            lang_adjust += 0.15

        return boost, lang_adjust

    def _query_collection(self, vector: list[float], n_results: int) -> tuple[Any, dict, int]:
        """读取集合并执行向量查询；若其他进程 reset 过集合，自动刷新句柄并重试一次。"""
        for attempt in range(2):
            try:
                collection = self.collection
                total = collection.count()
                if total == 0:
                    return collection, {}, 0
                result = collection.query(
                    query_embeddings=[vector],
                    n_results=min(total, n_results),
                    include=["documents", "metadatas", "distances"],
                )
                return collection, result, total
            except Exception as exc:  # noqa: BLE001
                if attempt == 0 and self._is_stale_collection_error(exc):
                    logger.warning("检测到向量集合句柄失效（可能已被其他进程重置），正在刷新并重试")
                    self._invalidate_collection()
                    continue
                raise
        return self.collection, {}, 0

    def search(
        self,
        query: str,
        top_k: int | None = None,
        threshold: float | None = None,
    ) -> list[dict]:
        """混合检索（向量语义 + 词法/型号精确匹配 + 跨语种重排与同期次去重）。"""
        question = (query or "").strip()
        if not question:
            return []

        rag = self.config.get("rag") or {}
        limit = max(1, int(top_k if top_k is not None else rag.get("top_k") or 6))
        raw_threshold = rag.get("similarity_threshold") if threshold is None else threshold
        min_score = float(0.0 if raw_threshold is None else raw_threshold)

        features = _extract_query_features(question)
        vector = self._embed([question])[0]
        candidate_k = max(limit * 10, 60)

        collection, result, total = self._query_collection(vector, candidate_k)
        if total == 0:
            return []
        candidate_k = min(total, candidate_k)

        documents = (result.get("documents") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]

        scored_pool: list[dict] = []
        seen_ids: set[str] = set()

        def _score_candidate(doc: str, meta: dict, vec_sim: float) -> dict:
            lex_boost, lang_adj = self._lexical_score(doc, str(meta.get("source") or ""), features)
            # 无任何语义/词法相关性时，不叠加正向语种亲和分，防止无关问题仅靠语种加分跨过阈值
            if lang_adj > 0 and vec_sim < 0.25 and lex_boost <= 0.0:
                lang_adj = 0.0
            raw_score = vec_sim + lex_boost + lang_adj
            hybrid = max(0.0, min(1.0, raw_score))
            has_num_match = False
            if features["numbers"]:
                doc_lower = (doc or "").lower()
                has_num_match = any(
                    re.search(rf"(?<!\d){re.escape(n)}(?!\d)", doc_lower) for n in features["numbers"]
                )
            return {
                "text": doc or "",
                "source": str(meta.get("source") or "unknown"),
                "score": round(hybrid, 4),
                "vec_score": round(vec_sim, 4),
                "metadata": dict(meta),
                "_raw_score": raw_score,
                "_has_num_match": has_num_match,
                "_item_key": _chunk_item_key(doc or "", meta),
            }

        for doc, meta, distance in zip(documents, metadatas, distances):
            meta = meta or {}
            cid = f"{meta.get('source', '')}:{meta.get('chunk_index', '')}"
            seen_ids.add(cid)
            vec_sim = 1.0 - float(distance) if distance is not None else 0.0
            vec_sim = max(0.0, min(1.0, vec_sim))
            scored_pool.append(_score_candidate(doc or "", meta, vec_sim))

        # 若查询包含明确型号数字且当前库规模适中，补充一次精确数字预筛并按标题匹配数排序
        if features["numbers"] and total > candidate_k and total <= 5000:
            all_docs = collection.get(include=["documents", "metadatas"])
            num_patterns = [re.compile(rf"(?<!\d){re.escape(n)}(?!\d)") for n in features["numbers"]]
            ranked_extras: list[tuple[int, int, str, dict]] = []
            for doc, meta in zip(all_docs.get("documents") or [], all_docs.get("metadatas") or []):
                meta = meta or {}
                cid = f"{meta.get('source', '')}:{meta.get('chunk_index', '')}"
                if cid in seen_ids:
                    continue
                text = doc or ""
                total_hits = sum(1 for pat in num_patterns if pat.search(text))
                if total_hits > 0:
                    seen_ids.add(cid)
                    title = _strip_heading_source(text.splitlines()[0] if text else "")
                    header_hits = sum(1 for pat in num_patterns if pat.search(title))
                    ranked_extras.append((header_hits, total_hits, text, meta))
            if ranked_extras:
                ranked_extras.sort(key=lambda item: (item[0], item[1]), reverse=True)
                top_extras = ranked_extras[:40]
                extra_docs = [item[2] for item in top_extras]
                extra_metas = [item[3] for item in top_extras]
                # 对补充命中的条目计算真实余弦向量相似度再参与统一重排
                extra_vecs = self._embed(extra_docs)
                for doc, meta, evec in zip(extra_docs, extra_metas, extra_vecs):
                    vec_sim = max(0.0, min(1.0, sum(a * b for a, b in zip(vector, evec))))
                    scored_pool.append(_score_candidate(doc, meta, vec_sim))

        # 按未截断混合分降序，剔除未达阈值或语义相关性过低（且无型号精确命中）的条目，防止无关提问误命中
        min_vec_floor = min(0.22, min_score) if min_score > 0 else 0.0
        filtered = [
            item for item in scored_pool
            if item["score"] >= min_score and (item["vec_score"] >= min_vec_floor or item["_has_num_match"])
        ]
        filtered.sort(key=lambda item: (item["_raw_score"], item["vec_score"]), reverse=True)

        # 产品条目去重：同序号同类型（如多语种翻译的同一款机器报价）优先保留最高分 1 份，让配置表与不同型号都能进入上下文
        selected: list[dict] = []
        seen_keys: set[str] = set()
        deferred: list[dict] = []

        for item in filtered:
            key = item.pop("_item_key")
            item.pop("_raw_score", None)
            item.pop("_has_num_match", None)
            if key not in seen_keys:
                seen_keys.add(key)
                selected.append(item)
                if len(selected) >= limit:
                    break
            else:
                deferred.append(item)

        if len(selected) < limit:
            for item in deferred:
                selected.append(item)
                if len(selected) >= limit:
                    break

        return selected

    def build_context(self, hits: list[dict], max_chars: int | None = None) -> str:
        """把命中片段拼成提示词中的【知识库资料】区块。"""
        if not hits:
            return ""
        limit = int(max_chars if max_chars is not None else (self.config.get("rag") or {}).get("max_context_chars") or 5000)
        blocks: list[str] = []
        used = 0
        for index, hit in enumerate(hits, 1):
            block = f"【资料 {index}｜来源：{hit['source']}｜相关度：{hit['score']:.2f}】\n{hit['text']}"
            if used + len(block) > limit:
                remain = limit - used
                if remain > 80:
                    blocks.append(block[:remain] + "…")
                break
            blocks.append(block)
            used += len(block)
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------ #
    # 管理
    # ------------------------------------------------------------------ #
    def list_sources(self) -> list[dict]:
        for attempt in range(2):
            try:
                data = self.collection.get(include=["metadatas"])
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 0 and self._is_stale_collection_error(exc):
                    self._invalidate_collection()
                    continue
                raise
        stats: dict[str, dict] = {}
        for meta in data.get("metadatas") or []:
            meta = meta or {}
            source = str(meta.get("source") or "unknown")
            entry = stats.setdefault(source, {
                "source": source,
                "chunks": 0,
                "chars": 0,
                "file_type": str(meta.get("file_type") or ""),
                "ingested_at": str(meta.get("ingested_at") or ""),
            })
            entry["chunks"] += 1
            entry["chars"] += int(meta.get("char_count") or 0)
            if meta.get("ingested_at"):
                entry["ingested_at"] = max(entry["ingested_at"], str(meta.get("ingested_at")))
        return sorted(stats.values(), key=lambda item: item["source"])

    def _safe_unlink_upload(self, raw_path: str) -> None:
        if not raw_path:
            return
        try:
            upload_dir = get_paths(self.config)["upload_dir"].resolve()
            candidate = Path(raw_path).resolve()
            if upload_dir in candidate.parents and candidate.is_file():
                candidate.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理上传文件失败（%s）：%s", raw_path, exc)

    def get_source_paths(self, source: str) -> set[str]:
        try:
            existing = self.collection.get(where={"source": source}, include=["metadatas"])
        except Exception:  # noqa: BLE001
            return set()
        return {
            str((meta or {}).get("source_path") or "")
            for meta in (existing.get("metadatas") or [])
            if (meta or {}).get("source_path")
        }

    def cleanup_superseded_uploads(self, old_paths: set[str], keep_path: Path) -> None:
        """上传同名文件成功后，清理 upload_dir 内已被替代的旧文件（避免磁盘无限膨胀）。"""
        safe_keep = keep_path.resolve()
        for raw in old_paths:
            if raw and Path(raw).resolve() != safe_keep:
                self._safe_unlink_upload(raw)

    def delete_source(self, source: str, remove_file: bool = False) -> int:
        existing = self.collection.get(where={"source": source}, include=["metadatas"] if remove_file else [])
        ids = existing.get("ids") or []
        paths_to_remove = set()
        if remove_file:
            for meta in existing.get("metadatas") or []:
                raw = str((meta or {}).get("source_path") or "")
                if raw:
                    paths_to_remove.add(raw)
        if ids:
            self.collection.delete(ids=ids)
        if remove_file and paths_to_remove:
            # 确认没有其他知识源引用相同磁盘文件后再删除
            remaining = self.collection.get(include=["metadatas"])
            still_used = {
                str((meta or {}).get("source_path") or "")
                for meta in (remaining.get("metadatas") or [])
            }
            for raw in paths_to_remove:
                if raw not in still_used:
                    self._safe_unlink_upload(raw)
        return len(ids)

    def reset(self) -> None:
        """清空整个向量库（删除 collection 后重建）。"""
        name = str((self.config.get("rag") or {}).get("collection_name") or "kb_documents")
        try:
            self.client.delete_collection(name)
        except Exception:  # noqa: BLE001 - collection 不存在时忽略
            pass
        self._invalidate_collection()

    def stats(self) -> dict:
        rag = self.config.get("rag") or {}
        try:
            for attempt in range(2):
                try:
                    chunks = self.collection.count()
                    break
                except Exception as exc:  # noqa: BLE001
                    if attempt == 0 and self._is_stale_collection_error(exc):
                        self._invalidate_collection()
                        continue
                    raise
            sources = len(self.list_sources())
        except Exception as exc:  # noqa: BLE001 - 展示层不因向量库异常崩溃
            return {"chunks": 0, "sources": 0, "error": str(exc)}
        return {
            "chunks": chunks,
            "sources": sources,
            "collection": str(rag.get("collection_name") or "kb_documents"),
            "embedding_model": str((self.config.get("embedding") or {}).get("model_name") or ""),
            "chroma_dir": str(get_paths(self.config)["chroma_dir"]),
        }


def clean_query(text: str) -> str:
    """去掉多余空白，便于检索测试。"""
    return re.sub(r"\s+", " ", text or "").strip()
