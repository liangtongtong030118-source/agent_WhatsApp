"""国内大模型调用封装：统一走 openai SDK，仅替换 base_url / api_key 即可切换服务商。

支持的默认预设：DeepSeek、阿里云百炼 Qwen、字节豆包（火山方舟）、智谱 GLM。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .config_manager import load_config, load_prompt

_CLIENT_CACHE: dict[tuple[str, str, float], Any] = {}
_CLIENT_LOCK = threading.Lock()


class LLMError(RuntimeError):
    """大模型调用异常（配置缺失、鉴权失败、网络超时等）。"""


class LLMClient:
    def __init__(self, config: dict | None = None):
        self._config = config

    @property
    def config(self) -> dict:
        return self._config or load_config()

    @property
    def llm(self) -> dict:
        return self.config.get("llm") or {}

    # ------------------------------------------------------------------ #
    # 底层调用
    # ------------------------------------------------------------------ #
    def _openai_client(self) -> Any:
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - 依赖缺失
            raise LLMError("未安装 openai SDK，请先执行 pip install -r requirements.txt") from exc

        api_key = str(self.llm.get("api_key") or "").strip()
        base_url = str(self.llm.get("base_url") or "").strip() or None
        timeout = float(self.llm.get("timeout") or 60)
        if not api_key:
            raise LLMError("尚未配置大模型 API Key，请在管理后台「Prompt 与模型配置」中填写并保存。")
        cache_key = (base_url or "", api_key, timeout)
        with _CLIENT_LOCK:
            client = _CLIENT_CACHE.get(cache_key)
            if client is None:
                # 限制缓存条目数，防止频繁换 Key 占用连接池
                if len(_CLIENT_CACHE) >= 8:
                    _CLIENT_CACHE.clear()
                client = OpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    timeout=timeout,
                    max_retries=0,  # 重试逻辑由本类控制，便于记录日志
                )
                _CLIENT_CACHE[cache_key] = client
            return client

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if isinstance(status, int):
            if status in (400, 401, 403, 404, 422):
                return False
            if status in (429, 500, 502, 503, 504):
                return True
        name = type(exc).__name__.lower()
        text = str(exc).lower()
        if "authentication" in name or "permissiondenied" in name or "badrequest" in name or "notfound" in name:
            return False
        if "invalid api key" in text or "invalid_api_key" in text or "401" in text or "403" in text:
            return False
        keywords = (
            "timeout", "timed out", "connection", "ratelimit", "rate limit", "429",
            "500", "502", "503", "504", "overloaded", "temporarily",
        )
        return any(word in name or word in text for word in keywords)

    def chat(
        self,
        messages: list[dict],
        temperature: float | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        """发起一次非流式对话，返回纯文本内容。"""
        client = self._openai_client()
        temperature = float(self.llm.get("temperature", 0.3) if temperature is None else temperature)
        max_tokens = int(self.llm.get("max_tokens", 800) if max_tokens is None else max_tokens)
        model = model or str(self.llm.get("model") or "deepseek-chat")
        retries = max(0, int(self.llm.get("max_retries") or 0))

        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                )
                if not response.choices:
                    raise LLMError("大模型未返回任何候选结果（choices 为空）")
                choice = response.choices[0]
                content = (getattr(choice.message, "content", None) or "").strip()
                if not content:
                    finish = getattr(choice, "finish_reason", "")
                    hint = "（输出可能被 max_tokens 截断或模型仅输出了思考内容）" if finish == "length" else ""
                    raise LLMError(f"大模型返回内容为空{hint}")
                return content
            except LLMError:
                raise
            except Exception as exc:  # noqa: BLE001 - SDK 异常类型较多，统一兜底
                last_error = exc
                if attempt >= retries or not self._is_retryable(exc):
                    break
                time.sleep(1.5 * (attempt + 1))

        raise LLMError(f"大模型调用失败：{last_error}") from last_error

    # ------------------------------------------------------------------ #
    # 业务封装
    # ------------------------------------------------------------------ #
    def generate_reply(
        self,
        question: str,
        context: str = "",
        history: list[dict] | None = None,
        prompt: dict | None = None,
    ) -> dict:
        """按 System Prompt + 知识库上下文 + 多轮历史生成客服回复。"""
        prompt = prompt if prompt is not None else load_prompt()
        system_prompt = str(prompt.get("system_prompt") or "").strip()
        if not system_prompt:
            system_prompt = "你是一名专业、礼貌的外贸客服，使用客户的语言简洁回答，不要编造价格与参数。"

        if context:
            system_prompt += f"\n\n【知识库资料】\n{context}"
        else:
            system_prompt += (
                "\n\n【知识库资料】\n（本次未检索到相关资料：不要编造具体价格、参数与承诺，"
                "可基于外贸常识简单回应，并邀请客户提供更详细需求。）"
            )

        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        keep = max(0, int(self.llm.get("history_messages") or 0))
        selected = (history or [])[-keep:] if keep else []
        for item in selected:
            role = item.get("role")
            content = str(item.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": (question or "").strip()})

        reply = self.chat(messages)
        return {"reply": reply, "model": str(self.llm.get("model") or ""), "messages": messages}

    def test_connection(self) -> tuple[bool, str]:
        """管理后台「测试连接」按钮使用。"""
        try:
            reply = self.chat(
                [{"role": "user", "content": "只回复两个字：收到"}],
                temperature=0.0,
                max_tokens=64,
            )
            return True, f"连接成功（模型 {self.llm.get('model')}）：{reply[:60]}"
        except LLMError as exc:
            return False, str(exc)
