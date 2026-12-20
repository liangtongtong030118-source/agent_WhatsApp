"""Streamlit 管理后台：知识库管理 / 检索测试 / Prompt 与模型配置 / 每日询盘看板。

启动：streamlit run admin_ui.py
"""

from __future__ import annotations

import io
import os
import re
import time
from datetime import date, timedelta
from typing import Any

import pandas as pd
import requests
import streamlit as st

from core.chatwoot_api import ChatwootClient
from core.config_manager import (
    CONFIG_PATH,
    PROMPT_PATH,
    ensure_data_dirs,
    get_paths,
    load_config,
    load_prompt,
    mask_secret,
    save_prompt,
    update_config,
)
from core.db_logger import (
    get_country_stats,
    get_daily_stats,
    get_handoff_logs,
    get_inquiries,
    get_totals,
    init_db,
)
from core.kb_engine import KBEngine
from core.llm_client import LLMClient

st.set_page_config(page_title="外贸 WhatsApp AI 客服后台", layout="wide")

ensure_data_dirs()
init_db()

BACKEND_PORT = os.getenv("BACKEND_PORT", "8000")
BACKEND_HEALTH_URL = f"http://127.0.0.1:{BACKEND_PORT}/health"

STATUS_LABELS = {
    "全部": "全部",
    "ai": "AI自动",
    "handoff": "已转人工",
}

INQUIRY_COLUMNS = {
    "date": "日期",
    "phone": "客户号码",
    "country": "国家",
    "customer_name": "客户名称",
    "intent": "询盘意图",
    "summary": "询盘摘要",
    "status": "状态",
    "ai_reply_count": "AI回复次数",
    "message_count": "消息条数",
    "handoff_reason": "转人工原因",
    "conversation_id": "会话ID",
    "updated_at": "更新时间",
}

HANDOFF_COLUMNS = {
    "date": "日期",
    "phone": "客户号码",
    "country": "国家",
    "reason": "转人工原因",
    "note": "客户原话",
    "created_at": "时间",
    "conversation_id": "会话ID",
}

FORM_PREFIXES = ("p_", "llm_", "rag_", "b_", "d_window", "d_max_wait", "cw_")


@st.cache_resource(show_spinner="首次使用正在加载向量库与向量模型，请稍候…")
def get_kb() -> KBEngine:
    return KBEngine()


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def _default(key: str, value: Any) -> None:
    if key not in st.session_state:
        st.session_state[key] = value


def _clear_form_state() -> None:
    for key in list(st.session_state.keys()):
        if key.startswith(FORM_PREFIXES):
            st.session_state.pop(key, None)


def _excel_bytes(sheets: dict[str, pd.DataFrame]) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for sheet_name, frame in sheets.items():
            frame.to_excel(writer, sheet_name=sheet_name, index=False)
    return buffer.getvalue()


def _pick(mapping: dict, key: str, default: Any) -> Any:
    value = mapping.get(key)
    return default if value is None else value


def _init_form_state(cfg: dict, prompt: dict) -> None:
    llm = cfg.get("llm") or {}
    rag = cfg.get("rag") or {}
    behavior = cfg.get("behavior") or {}
    chatwoot = cfg.get("chatwoot") or {}
    debounce = cfg.get("debounce") or {}
    defaults: dict[str, Any] = {
        "p_system": prompt.get("system_prompt") or "",
        "p_fallback": prompt.get("fallback_reply") or "",
        "p_handoff": prompt.get("handoff_message") or "",
        "llm_provider": str(_pick(llm, "provider", "deepseek")),
        "llm_base_url": str(_pick(llm, "base_url", "")),
        "llm_api_key": str(_pick(llm, "api_key", "")),
        "llm_model": str(_pick(llm, "model", "")),
        "llm_temperature": float(_pick(llm, "temperature", 0.3)),
        "llm_max_tokens": int(_pick(llm, "max_tokens", 800)),
        "llm_timeout": int(_pick(llm, "timeout", 60)),
        "llm_history": int(_pick(llm, "history_messages", 8)),
        "rag_threshold": float(_pick(rag, "similarity_threshold", 0.35)),
        "rag_top_k": int(_pick(rag, "top_k", 6)),
        "rag_chunk_size": int(_pick(rag, "chunk_size", 800)),
        "rag_chunk_overlap": int(_pick(rag, "chunk_overlap", 120)),
        "b_auto_reply": bool(_pick(behavior, "enable_auto_reply", True)),
        "b_use_history": bool(_pick(behavior, "use_history", True)),
        "b_auto_handoff": bool(_pick(behavior, "auto_handoff_on_no_knowledge", True)),
        "b_handoff_note": bool(_pick(behavior, "send_handoff_note", True)),
        "b_keywords": "\n".join(behavior.get("handoff_keywords") or []),
        "d_window": float(_pick(debounce, "window_seconds", 4.0)),
        "d_max_wait": float(_pick(debounce, "max_wait_seconds", 15.0)),
        "cw_base_url": str(_pick(chatwoot, "base_url", "")),
        "cw_token": str(_pick(chatwoot, "api_access_token", "")),
        "cw_account_id": int(_pick(chatwoot, "account_id", 1)),
        "cw_secret": str(_pick(chatwoot, "webhook_secret", "")),
        "cw_assignee": "" if chatwoot.get("human_assignee_id") is None else str(chatwoot.get("human_assignee_id")),
        "cw_label": str(_pick(chatwoot, "handoff_label", "")),
    }
    for key, value in defaults.items():
        _default(key, value)


# --------------------------------------------------------------------------- #
# 侧边栏
# --------------------------------------------------------------------------- #
def render_sidebar(cfg: dict) -> None:
    paths = get_paths(cfg)
    st.sidebar.title("系统状态")
    llm = cfg.get("llm") or {}
    chatwoot = cfg.get("chatwoot") or {}
    if not str(llm.get("api_key") or "").strip():
        st.sidebar.warning("未配置大模型 API Key：当前只会发送兜底话术，请到「Prompt 与模型配置」填写。")
    if not str(chatwoot.get("api_access_token") or "").strip():
        st.sidebar.warning("未配置 Chatwoot Access Token：后端无法回写消息。")
    if st.sidebar.button("检查后端服务", width="stretch"):
        try:
            response = requests.get(BACKEND_HEALTH_URL, timeout=3)
            data = response.json()
            chunks_val = data.get("kb_chunks")
            chunks_label = "待加载" if chunks_val is None else str(chunks_val)
            st.sidebar.success(
                f"后端在线 · 模型 {(data.get('llm_model') or '-')} · 切片 {chunks_label}"
            )
            if data.get("kb_error"):
                st.sidebar.warning(f"向量库异常：{data['kb_error']}")
        except Exception as exc:  # noqa: BLE001 - 展示层
            st.sidebar.error(f"后端未启动或不可达：{exc}")

    st.sidebar.markdown("---")
    st.sidebar.caption(
        f"模型：{llm.get('model') or '-'}（{llm.get('provider') or '-'}）\n\n"
        f"API Key：{mask_secret(llm.get('api_key'))}\n\n"
        f"Chatwoot：{chatwoot.get('base_url') or '-'}\n\n"
        f"Token：{mask_secret(chatwoot.get('api_access_token'))}\n\n"
        f"相似度阈值：{(cfg.get('rag') or {}).get('similarity_threshold')}"
    )
    st.sidebar.markdown("---")
    st.sidebar.caption(
        f"数据目录：`{paths['data_dir']}`\n\n"
        f"向量库：`{paths['chroma_dir']}`\n\n"
        f"询盘库：`{paths['sqlite_path']}`"
    )
    with st.sidebar.expander("Chatwoot 接入说明"):
        st.markdown(
            "1. 在 Chatwoot「设置 → 集成 → Agent Bots」新建 Bot，回调地址填 "
            "`http://host.docker.internal:8000/webhook/chatwoot`（Chatwoot 在 Docker 内时）；\n"
            "2. 把 Bot 设为 WhatsApp 收件箱的 Agent Bot，负责把客户消息推给本系统；\n"
            "3. 本页「API Access Token」要填**用户 Access Token**"
            "（个人设置 → Access Token），Bot Token 只能收 webhook、不能读历史与发消息；\n"
            "4. 人工客服在 Chatwoot 接待会话后写入人工接管标记，AI 自动停止抢话；"
            "会话 Resolved 后自动恢复 AI。"
        )


# --------------------------------------------------------------------------- #
# Tab 1 知识库管理
# --------------------------------------------------------------------------- #
def tab_knowledge(cfg: dict) -> None:
    kb = get_kb()
    stats = kb.stats()
    if stats.get("error"):
        st.error(f"向量库异常：{stats['error']}")

    col1, col2, col3 = st.columns(3)
    col1.metric("向量切片总数", stats.get("chunks", 0))
    col2.metric("知识源文件数", stats.get("sources", 0))
    col3.metric("Embedding 模型", stats.get("embedding_model") or "-")

    st.divider()
    st.subheader("上传文档生成知识库")
    st.caption("支持 PDF / Word / Excel / CSV / TXT / Markdown，解析后保留表格结构为 Markdown 再切片。")
    files = st.file_uploader(
        "拖拽或选择文档（可多选）",
        type=["pdf", "docx", "doc", "xlsx", "xls", "csv", "txt", "md", "pptx"],
        accept_multiple_files=True,
    )
    if st.button("开始解析并生成向量", type="primary", disabled=not files):
        paths = get_paths(cfg)
        upload_dir = paths["upload_dir"]
        upload_dir.mkdir(parents=True, exist_ok=True)
        progress = st.progress(0.0, text="准备中…")
        results: list[dict] = []
        for index, file in enumerate(files, 1):
            safe_name = re.sub(r"[^\w\u4e00-\u9fff.\-]+", "_", file.name)
            target = upload_dir / f"{int(time.time())}_{safe_name}"
            old_paths = kb.get_source_paths(file.name)
            target.write_bytes(file.getbuffer())
            try:
                info = kb.ingest_file(target, source_name=file.name)
                kb.cleanup_superseded_uploads(old_paths, target)
                results.append({
                    "文件": file.name, "状态": "成功", "切片数": info["chunks"], "字数": info["chars"], "说明": "",
                })
            except Exception as exc:  # noqa: BLE001 - 单文件失败继续处理
                target.unlink(missing_ok=True)
                results.append({
                    "文件": file.name, "状态": "失败", "切片数": 0, "字数": 0, "说明": str(exc),
                })
            progress.progress(index / len(files), text=f"已处理 {index}/{len(files)}：{file.name}")
        progress.empty()
        st.dataframe(pd.DataFrame(results), width="stretch", hide_index=True)
        success = sum(1 for row in results if row["状态"] == "成功")
        if success:
            st.success(f"完成：成功 {success} / {len(results)} 个文件，后端下一条消息即可检索到新内容。")
        else:
            st.error("全部文件处理失败，请检查上方说明。")

    st.divider()
    st.subheader("已入库知识源")
    try:
        sources = kb.list_sources()
    except Exception as exc:  # noqa: BLE001 - 展示层
        sources = []
        st.error(f"读取知识源失败：{exc}")

    if not sources:
        st.info("暂无知识源，请先上传 PDF / Word / Excel / TXT 文档。")
    else:
        frame = pd.DataFrame(sources).rename(columns={
            "source": "知识源", "chunks": "切片数", "chars": "字数",
            "file_type": "类型", "ingested_at": "入库时间",
        })
        st.dataframe(frame, width="stretch", hide_index=True)

        col_a, col_b, col_c = st.columns([2.5, 1, 1.2])
        target = col_a.selectbox("选择要删除的知识源", [item["source"] for item in sources])
        if col_b.button("删除该知识源", width="stretch"):
            removed = kb.delete_source(target, remove_file=True)
            st.success(f"已删除「{target}」的 {removed} 个切片（并清理不再引用的上传文件）。")
            st.rerun()
        if col_c.button("重新解析全部知识库", width="stretch"):
            with st.spinner("正在使用结构化解析器重建知识库索引…"):
                rebuilt = kb.reingest_all()
            st.dataframe(pd.DataFrame(rebuilt), width="stretch", hide_index=True)
            ok_cnt = sum(1 for r in rebuilt if r["status"] == "成功")
            st.success(f"重建完成：成功 {ok_cnt} / {len(rebuilt)} 个文件（若修改了解析代码，请先重启后台）。")

    with st.expander("危险操作：清空整个知识库"):
        confirmed = st.checkbox("我确认清空全部向量数据（不可恢复）")
        if st.button("清空知识库", disabled=not confirmed):
            kb.reset()
            st.success("已清空，请重新上传文档。")
            st.rerun()


# --------------------------------------------------------------------------- #
# Tab 2 检索测试
# --------------------------------------------------------------------------- #
def tab_search(cfg: dict) -> None:
    kb = get_kb()
    rag = cfg.get("rag") or {}

    st.subheader("单条检索测试")
    query = st.text_area(
        "测试问题",
        value="What is your MOQ for stainless steel water bottles?",
        height=90,
    )
    col1, col2 = st.columns(2)
    top_k = col1.slider("Top K", 1, 20, int(_pick(rag, "top_k", 6)))
    threshold = col2.slider(
        "相似度阈值", 0.0, 1.0, float(_pick(rag, "similarity_threshold", 0.35)), 0.01
    )

    if st.button("开始检索", type="primary"):
        started = time.perf_counter()
        try:
            hits = kb.search(query, top_k=top_k, threshold=threshold)
        except Exception as exc:  # noqa: BLE001 - 展示层
            hits = []
            st.error(f"检索失败：{exc}")
        cost = (time.perf_counter() - started) * 1000
        st.caption(f"耗时 {cost:.0f} ms · 命中 {len(hits)} 条 · 阈值 {threshold}")
        if not hits:
            st.warning("未命中任何片段：后端会按「知识库未命中」策略转人工（纯寒暄除外）。")
        for index, hit in enumerate(hits, 1):
            vec_info = f" · 向量分 {hit['vec_score']:.3f}" if "vec_score" in hit else ""
            with st.expander(f"#{index} {hit['source']} · 混合分 {hit['score']:.3f}{vec_info}"):
                st.markdown(hit["text"])
                meta = hit.get("metadata") or {}
                st.caption(
                    f"切片 {meta.get('chunk_index')} / {meta.get('chunk_count')} · "
                    f"入库时间 {meta.get('ingested_at')}"
                )
        if hits:
            with st.expander("查看实际注入大模型的【知识库资料】上下文"):
                st.text(kb.build_context(hits))

    st.divider()
    st.subheader("批量命中率测试")
    batch_text = st.text_area(
        "每行一个问题",
        height=150,
        placeholder="你们的 MOQ 是多少？\nCan you ship to Dubai?\nWhat payment terms do you accept?",
    )
    if st.button("运行批量测试", disabled=not batch_text.strip()):
        questions = [line.strip() for line in batch_text.splitlines() if line.strip()]
        rows: list[dict] = []
        for question in questions:
            try:
                hits = kb.search(question, top_k=top_k, threshold=threshold)
                rows.append({
                    "问题": question,
                    "命中": "是" if hits else "否",
                    "命中条数": len(hits),
                    "最高相似度": round(hits[0]["score"], 3) if hits else 0.0,
                    "来源": hits[0]["source"] if hits else "",
                })
            except Exception as exc:  # noqa: BLE001 - 单条失败继续
                rows.append({
                    "问题": question, "命中": "异常", "命中条数": 0, "最高相似度": 0.0,
                    "来源": str(exc)[:80],
                })

        frame = pd.DataFrame(rows)
        hit_count = int((frame["命中"] == "是").sum()) if len(frame) else 0
        rate = hit_count / len(frame) if len(frame) else 0.0
        c1, c2, c3 = st.columns(3)
        c1.metric("问题数", len(frame))
        c2.metric("命中率", f"{rate:.1%}")
        c3.metric("未命中", int((frame["命中"] == "否").sum()))
        st.dataframe(frame, width="stretch", hide_index=True)
        st.download_button(
            "下载测试结果 CSV",
            frame.to_csv(index=False).encode("utf-8-sig"),
            file_name="hit_rate_test.csv",
            mime="text/csv",
        )


# --------------------------------------------------------------------------- #
# Tab 3 Prompt 与模型配置
# --------------------------------------------------------------------------- #
def tab_config(cfg: dict, prompt: dict) -> None:
    st.caption(
        f"配置文件：`{CONFIG_PATH}` · Prompt 文件：`{PROMPT_PATH}` · "
        "保存后后端下一条消息立即生效，无需重启。"
    )
    if st.button("从文件重新加载全部表单值"):
        _clear_form_state()
        st.rerun()

    # ---------------- System Prompt ---------------- #
    st.subheader("1. 外贸客服 System Prompt")
    st.text_area("System Prompt", key="p_system", height=320)
    col1, col2 = st.columns(2)
    with col1:
        st.text_area("兜底回复（大模型异常时发送）", key="p_fallback", height=110)
    with col2:
        st.text_area("转人工话术", key="p_handoff", height=110)

    save_col, reload_col = st.columns([1, 1])
    if save_col.button("保存 Prompt（热更新）", type="primary"):
        save_prompt({
            "system_prompt": st.session_state["p_system"],
            "fallback_reply": st.session_state["p_fallback"],
            "handoff_message": st.session_state["p_handoff"],
        })
        st.success("System Prompt 已保存，后端下一条消息即生效。")
    if reload_col.button("放弃修改并重新加载 Prompt"):
        for key in ("p_system", "p_fallback", "p_handoff"):
            st.session_state.pop(key, None)
        st.rerun()

    st.divider()

    # ---------------- 大模型 ---------------- #
    st.subheader("2. 国内大模型 API 配置")
    providers = cfg.get("providers") or {}
    options = list(providers.keys()) + ["custom"]
    current = st.session_state.get("llm_provider", "deepseek")

    def _format_provider(key: str) -> str:
        if key == "custom":
            return "自定义（手动填写 base_url 与模型）"
        return str((providers.get(key) or {}).get("label") or key)

    st.selectbox(
        "服务商预设",
        options,
        index=options.index(current) if current in options else 0,
        format_func=_format_provider,
        key="llm_provider",
    )
    if st.button("应用所选服务商预设（填充 base_url 与模型名）"):
        preset = providers.get(st.session_state.get("llm_provider"))
        if preset:
            st.session_state["llm_base_url"] = preset.get("base_url", "")
            st.session_state["llm_model"] = preset.get("model", "")
            st.rerun()
        else:
            st.info("自定义模式：请直接填写下方 base_url 与模型名。")

    col1, col2 = st.columns(2)
    with col1:
        st.text_input("Base URL", key="llm_base_url", placeholder="https://api.deepseek.com/v1")
        st.text_input("API Key", key="llm_api_key", type="password")
        st.number_input("超时（秒）", min_value=5, max_value=300, step=5, key="llm_timeout")
    with col2:
        st.text_input("模型名称", key="llm_model", placeholder="deepseek-chat")
        st.number_input(
            "Temperature", min_value=0.0, max_value=2.0, step=0.05, format="%.2f", key="llm_temperature"
        )
        st.number_input("最大输出 Token", min_value=64, max_value=8192, step=64, key="llm_max_tokens")
    st.number_input("携带历史消息条数", min_value=0, max_value=40, step=1, key="llm_history")

    col_a, col_b = st.columns([1, 1])
    if col_a.button("保存模型配置", type="primary"):
        try:
            update_config({
                "llm": {
                    "provider": st.session_state["llm_provider"],
                    "base_url": st.session_state["llm_base_url"].strip(),
                    "api_key": st.session_state["llm_api_key"].strip(),
                    "model": st.session_state["llm_model"].strip(),
                    "temperature": float(st.session_state["llm_temperature"]),
                    "max_tokens": int(st.session_state["llm_max_tokens"]),
                    "timeout": int(st.session_state["llm_timeout"]),
                    "history_messages": int(st.session_state["llm_history"]),
                }
            })
            st.success("模型配置已保存，后端下一条消息即生效。")
        except Exception as exc:  # noqa: BLE001
            st.error(f"保存失败：{exc}")

    if col_b.button("测试大模型连接"):
        test_cfg = load_config()
        test_cfg.setdefault("llm", {}).update({
            "base_url": st.session_state["llm_base_url"].strip(),
            "api_key": st.session_state["llm_api_key"].strip(),
            "model": st.session_state["llm_model"].strip(),
            "temperature": float(st.session_state["llm_temperature"]),
            "max_tokens": int(st.session_state["llm_max_tokens"]),
            "timeout": int(st.session_state["llm_timeout"]),
        })
        with st.spinner("正在请求大模型…"):
            ok, message = LLMClient(test_cfg).test_connection()
        if ok:
            st.success(message)
        else:
            st.error(message)

    st.divider()

    # ---------------- RAG 与防抖 ---------------- #
    st.subheader("3. 检索参数与消息防抖")
    col1, col2 = st.columns(2)
    with col1:
        st.slider("相似度阈值", 0.0, 1.0, key="rag_threshold", step=0.01)
        st.number_input("Top K", min_value=1, max_value=20, step=1, key="rag_top_k")
    with col2:
        st.number_input("切片长度（字符）", min_value=200, max_value=2000, step=50, key="rag_chunk_size")
        st.number_input("切片重叠（字符）", min_value=0, max_value=500, step=10, key="rag_chunk_overlap")
    col3, col4 = st.columns(2)
    with col3:
        st.number_input("防抖窗口（秒）", min_value=1.0, max_value=30.0, step=0.5, format="%.1f", key="d_window")
    with col4:
        st.number_input("最长等待（秒）", min_value=5.0, max_value=120.0, step=1.0, format="%.1f", key="d_max_wait")

    st.checkbox("开启 AI 自动回复", key="b_auto_reply")
    st.checkbox("回复时携带多轮会话历史", key="b_use_history")
    st.checkbox("知识库未命中时自动转人工（纯寒暄不转）", key="b_auto_handoff")
    st.checkbox("转人工时发送私有备注给客服", key="b_handoff_note")
    st.text_area(
        "人工关键词（每行一个，命中即转人工；英文按单词边界匹配）",
        key="b_keywords",
        height=150,
    )

    if st.button("保存检索与回复策略", type="primary"):
        keywords = [line.strip() for line in st.session_state["b_keywords"].splitlines() if line.strip()]
        if int(st.session_state["rag_chunk_overlap"]) >= int(st.session_state["rag_chunk_size"]):
            st.error("切片重叠必须小于切片长度。")
        elif float(st.session_state["d_max_wait"]) < float(st.session_state["d_window"]):
            st.error("最长等待时间必须大于或等于防抖窗口。")
        else:
            try:
                update_config({
                    "rag": {
                        "similarity_threshold": float(st.session_state["rag_threshold"]),
                        "top_k": int(st.session_state["rag_top_k"]),
                        "chunk_size": int(st.session_state["rag_chunk_size"]),
                        "chunk_overlap": int(st.session_state["rag_chunk_overlap"]),
                    },
                    "debounce": {
                        "window_seconds": float(st.session_state["d_window"]),
                        "max_wait_seconds": float(st.session_state["d_max_wait"]),
                    },
                    "behavior": {
                        "enable_auto_reply": bool(st.session_state["b_auto_reply"]),
                        "use_history": bool(st.session_state["b_use_history"]),
                        "auto_handoff_on_no_knowledge": bool(st.session_state["b_auto_handoff"]),
                        "send_handoff_note": bool(st.session_state["b_handoff_note"]),
                        "handoff_keywords": keywords,
                    },
                })
                st.success("已保存。切片长度变更后，请重新上传文档以重新切片入库。")
            except Exception as exc:  # noqa: BLE001
                st.error(f"保存失败：{exc}")

    st.divider()

    # ---------------- Chatwoot ---------------- #
    st.subheader("4. Chatwoot 接入配置")
    st.text_input("Chatwoot 地址", key="cw_base_url", placeholder="http://localhost:3000")
    col1, col2 = st.columns(2)
    with col1:
        st.text_input("用户 Access Token（个人设置 → Access Token）", key="cw_token", type="password")
        st.text_input("Webhook Secret（可选，校验回调来源）", key="cw_secret", type="password")
    with col2:
        st.number_input("Account ID", min_value=1, max_value=9999, step=1, key="cw_account_id")
        st.text_input("转人工指定客服 ID（可选）", key="cw_assignee")
    st.text_input("转人工标签（可选）", key="cw_label")

    col_a, col_b = st.columns([1, 1])
    if col_a.button("保存 Chatwoot 配置", type="primary"):
        assignee = st.session_state["cw_assignee"].strip()
        if assignee and not assignee.isdigit():
            st.error("转人工指定客服 ID 必须是纯数字（留空表示不指定）。")
        else:
            try:
                update_config({
                    "chatwoot": {
                        "base_url": st.session_state["cw_base_url"].strip(),
                        "api_access_token": st.session_state["cw_token"].strip(),
                        "account_id": int(st.session_state["cw_account_id"]),
                        "webhook_secret": st.session_state["cw_secret"].strip(),
                        "human_assignee_id": int(assignee) if assignee else None,
                        "handoff_label": st.session_state["cw_label"].strip(),
                    }
                })
                st.success("Chatwoot 配置已保存。")
            except Exception as exc:  # noqa: BLE001
                st.error(f"保存失败：{exc}")
    if col_b.button("测试 Chatwoot 连接"):
        test_cfg = load_config()
        test_cfg.setdefault("chatwoot", {}).update({
            "base_url": st.session_state["cw_base_url"].strip(),
            "api_access_token": st.session_state["cw_token"].strip(),
            "account_id": int(st.session_state["cw_account_id"]),
        })
        ok, message = ChatwootClient(test_cfg).ping()
        if ok:
            st.success(message)
        else:
            st.error(message)


# --------------------------------------------------------------------------- #
# Tab 4 每日询盘看板
# --------------------------------------------------------------------------- #
def tab_dashboard() -> None:
    today = date.today()
    col1, col2, col3 = st.columns([2, 2, 1])
    start = col1.date_input("开始日期", value=today - timedelta(days=6), key="dash_start")
    end = col2.date_input("结束日期", value=today, key="dash_end")
    col3.write("")
    col3.button("刷新数据", width="stretch")

    start_str, end_str = str(start), str(end)
    if start > end:
        st.warning("开始日期不能晚于结束日期，请重新选择。")
        return
    totals = get_totals(start_str, end_str)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("询盘会话数", totals.get("inquiries", 0))
    m2.metric("AI 回复次数", totals.get("ai_replies", 0))
    m3.metric("转人工会话", totals.get("handoffs", 0))
    m4.metric("转人工率", f"{float(totals.get('handoff_rate', 0)):.1%}")
    m5.metric("覆盖国家/地区", totals.get("countries", 0))

    st.divider()
    daily = pd.DataFrame(get_daily_stats(start_str, end_str))
    left, right = st.columns(2)
    with left:
        st.subheader("每日询盘趋势")
        if daily.empty:
            st.info("所选时间段暂无数据")
        else:
            chart = daily.rename(
                columns={"date": "日期", "inquiries": "询盘数", "ai_replies": "AI回复", "handoffs": "转人工"}
            ).set_index("日期")
            st.line_chart(chart[["询盘数", "转人工"]])
    with right:
        st.subheader("国家/地区分布")
        countries = pd.DataFrame(get_country_stats(start_str, end_str))
        if countries.empty:
            st.info("所选时间段暂无数据")
        else:
            country_chart = countries.rename(columns={"country": "国家", "inquiries": "询盘数"}).set_index("国家")
            st.bar_chart(country_chart["询盘数"])

    st.divider()
    st.subheader("询盘明细与导出")
    filter_col1, filter_col2 = st.columns([1, 2])
    status_filter = filter_col1.selectbox(
        "状态筛选",
        ["全部", "ai", "handoff"],
        format_func=lambda val: STATUS_LABELS.get(val, val),
        key="dash_status",
    )
    keyword = filter_col2.text_input("搜索（号码 / 客户名 / 消息内容）", key="dash_keyword")

    rows = get_inquiries(start_str, end_str, status=status_filter, keyword=keyword)
    inquiries = pd.DataFrame(rows)
    logs = pd.DataFrame(get_handoff_logs(start_str, end_str))

    if inquiries.empty:
        st.info("该时间段暂无询盘记录。")
    else:
        display = inquiries.rename(columns=INQUIRY_COLUMNS)
        if "状态" in display.columns:
            display["状态"] = display["状态"].map(lambda val: STATUS_LABELS.get(str(val), val))
        ordered = [name for name in INQUIRY_COLUMNS.values() if name in display.columns]
        display = display[ordered]
        st.dataframe(display, width="stretch", hide_index=True)

        handoff_frame = logs.rename(columns=HANDOFF_COLUMNS)
        if handoff_frame.empty:
            handoff_sheet = pd.DataFrame({"提示": ["该时间段无转人工记录"]})
        else:
            handoff_sheet = handoff_frame[
                [name for name in HANDOFF_COLUMNS.values() if name in handoff_frame.columns]
            ]
        st.download_button(
            "导出 Excel（询盘明细 + 转人工日志）",
            _excel_bytes({"询盘明细": display, "转人工日志": handoff_sheet}),
            file_name=f"询盘统计_{start_str}_{end_str}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    with st.expander("转人工日志"):
        if logs.empty:
            st.info("该时间段无转人工记录。")
        else:
            st.dataframe(logs.rename(columns=HANDOFF_COLUMNS), width="stretch", hide_index=True)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main() -> None:
    cfg = load_config()
    prompt = load_prompt()

    render_sidebar(cfg)
    st.title("外贸 WhatsApp AI 客服管理后台")
    st.caption(
        f"向量库与询盘库位于 `{get_paths(cfg)['data_dir']}` · "
        f"后端 Webhook：`http://<服务器IP>:{BACKEND_PORT}/webhook/chatwoot`"
    )

    _init_form_state(cfg, prompt)

    knowledge_tab, search_tab, config_tab, dashboard_tab = st.tabs(
        ["知识库管理", "检索测试", "Prompt 与模型配置", "每日询盘看板"]
    )
    with knowledge_tab:
        tab_knowledge(cfg)
    with search_tab:
        tab_search(cfg)
    with config_tab:
        tab_config(cfg, prompt)
    with dashboard_tab:
        tab_dashboard()


main()
