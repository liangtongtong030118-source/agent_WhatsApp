"""Chatwoot REST API 封装：发送回复、转人工改状态、分配客服、打标签、拉取会话历史。

所有方法失败统一抛出 ChatwootError，并带上接口路径与响应片段，便于后台排查。
"""

from __future__ import annotations

from typing import Any

from .config_manager import load_config


class ChatwootError(RuntimeError):
    """Chatwoot 接口调用异常。"""


class ChatwootClient:
    def __init__(self, config: dict | None = None):
        self._config = config
        conf = (self._config or load_config()).get("chatwoot") or {}
        self.base_url = str(conf.get("base_url") or "").rstrip("/")
        self.api_access_token = str(conf.get("api_access_token") or "")
        self.account_id = conf.get("account_id") or 1
        self.timeout = 20
        self._session_obj: Any = None

    # ------------------------------------------------------------------ #
    # 基础请求
    # ------------------------------------------------------------------ #
    @property
    def session(self) -> Any:
        if self._session_obj is None:
            import requests
            from requests.adapters import HTTPAdapter

            session = requests.Session()
            try:
                from urllib3.util.retry import Retry

                retry = Retry(
                    total=2,
                    backoff_factor=0.5,
                    status_forcelist=(429, 500, 502, 503, 504),
                    # 仅对幂等方法自动重试，避免 send_message (POST) 在代理超时/502 时重复发送 WhatsApp 消息
                    allowed_methods=frozenset(["GET", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE"]),
                )
                adapter = HTTPAdapter(max_retries=retry)
            except Exception:  # noqa: BLE001 - 无 urllib3 重试模块时降级
                adapter = HTTPAdapter()
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            self._session_obj = session
        return self._session_obj

    def close(self) -> None:
        if self._session_obj is not None:
            try:
                self._session_obj.close()
            finally:
                self._session_obj = None

    def __enter__(self) -> ChatwootClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self.base_url:
            raise ChatwootError("未配置 Chatwoot base_url，请在管理后台填写后保存。")
        if not self.api_access_token:
            raise ChatwootError("未配置 Chatwoot api_access_token，请在管理后台填写后保存。")

        url = f"{self.base_url}/api/v1/accounts/{self.account_id}{path}"
        headers = {
            "api_access_token": self.api_access_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = self.session.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 网络异常类型较多
            raise ChatwootError(f"请求 Chatwoot 失败：{exc}") from exc

        if response.status_code >= 400:
            raise ChatwootError(
                f"Chatwoot 接口 {method} {path} 返回 {response.status_code}：{response.text[:300]}"
            )
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    # ------------------------------------------------------------------ #
    # 业务接口
    # ------------------------------------------------------------------ #
    def send_message(
        self,
        conversation_id: int | str,
        content: str,
        message_type: str = "outgoing",
        private: bool = False,
    ) -> dict:
        """发送机器人回复；private=True 时为仅客服可见的备注。"""
        return self._request(
            "POST",
            f"/conversations/{conversation_id}/messages",
            json={"content": content, "message_type": message_type, "private": private},
        )

    def send_attachment(
        self,
        conversation_id: int | str,
        file_path: str | Any,
        content: str = "",
        message_type: str = "outgoing",
        private: bool = False,
        mime_type: str = "video/mp4",
    ) -> dict:
        """发送附件消息（如机器运行视频 MP4，multipart/form-data）。"""
        from pathlib import Path

        if not self.base_url:
            raise ChatwootError("未配置 Chatwoot base_url，请在管理后台填写后保存。")
        if not self.api_access_token:
            raise ChatwootError("未配置 Chatwoot api_access_token，请在管理后台填写后保存。")

        path = Path(file_path)
        if not path.is_file():
            raise ChatwootError(f"附件文件不存在：{path}")

        url = f"{self.base_url}/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/messages"
        headers = {
            "api_access_token": self.api_access_token,
            "Accept": "application/json",
        }
        data = {
            "content": content or "",
            "message_type": message_type,
            "private": "true" if private else "false",
        }
        try:
            with path.open("rb") as fh:
                files = {"attachments[]": (path.name, fh, mime_type)}
                # 上传视频给予更长超时，且不走 POST 自动重试避免重复发送
                response = self.session.post(
                    url, headers=headers, data=data, files=files, timeout=max(self.timeout, 90)
                )
        except Exception as exc:  # noqa: BLE001
            raise ChatwootError(f"发送附件到 Chatwoot 失败（{path.name}）：{exc}") from exc

        if response.status_code >= 400:
            raise ChatwootError(
                f"Chatwoot 附件接口返回 {response.status_code}：{response.text[:300]}"
            )
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    def toggle_status(self, conversation_id: int | str, status: str = "open") -> dict:
        """变更会话状态，status='open' 即转人工（重新打开）。"""
        return self._request(
            "POST",
            f"/conversations/{conversation_id}/toggle_status",
            json={"status": status},
        )

    def assign(self, conversation_id: int | str, assignee_id: int | str) -> dict:
        return self._request(
            "POST",
            f"/conversations/{conversation_id}/assignments",
            json={"assignee_id": int(assignee_id)},
        )

    def add_labels(self, conversation_id: int | str, labels: list[str]) -> dict:
        return self._request(
            "POST",
            f"/conversations/{conversation_id}/labels",
            json={"labels": labels},
        )

    def get_conversation(self, conversation_id: int | str) -> dict:
        data = self._request("GET", f"/conversations/{conversation_id}")
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            return data["payload"]
        return data if isinstance(data, dict) else {}

    def list_inboxes(self) -> list[dict]:
        """获取当前 Account 下全部收件箱（可同时接入多个 WhatsApp 号）。"""
        data = self._request("GET", "/inboxes")
        payload = data.get("payload") if isinstance(data, dict) else None
        if payload is None and isinstance(data, list):
            payload = data
        return payload or []

    def get_inbox(self, inbox_id: int | str) -> dict:
        data = self._request("GET", f"/inboxes/{inbox_id}")
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            return data["payload"]
        return data if isinstance(data, dict) else {}

    def get_messages(self, conversation_id: int | str) -> list[dict]:
        data = self._request("GET", f"/conversations/{conversation_id}/messages")
        payload = data.get("payload") if isinstance(data, dict) else None
        if payload is None and isinstance(data, list):
            payload = data
        return payload or []

    @staticmethod
    def _created_at_sort_key(item: dict) -> float:
        value = item.get("created_at")
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            text = value.strip()
            try:
                return float(text)
            except ValueError:
                try:
                    from datetime import datetime

                    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    return 0.0
        return 0.0

    def conversation_history(
        self,
        conversation_id: int | str,
        limit: int = 10,
        exclude_ids: set[str] | None = None,
    ) -> list[dict]:
        """把最近的会话消息转成 OpenAI messages 的 user/assistant 形式。"""
        messages = self.get_messages(conversation_id)
        try:
            messages = sorted(
                messages,
                key=lambda item: (self._created_at_sort_key(item), int(item.get("id") or 0) if str(item.get("id") or "").isdigit() else 0),
            )
        except Exception:  # noqa: BLE001 - 异常时保持原顺序
            pass

        skip_ids = {str(mid) for mid in (exclude_ids or set()) if mid is not None and str(mid) != ""}
        history: list[dict] = []
        for message in messages:
            if message.get("private"):
                continue
            mid = message.get("id")
            if mid is not None and str(mid) in skip_ids:
                continue
            raw_type = str(message.get("message_type"))
            if raw_type in ("1", "outgoing"):
                role = "assistant"
            elif raw_type in ("0", "incoming"):
                role = "user"
            else:
                continue
            content = str(message.get("content") or "").strip()
            if content:
                history.append({"role": role, "content": content})
        return history[-limit:] if limit else history

    def ping(self) -> tuple[bool, str]:
        """管理后台「测试 Chatwoot 连接」使用。"""
        try:
            data = self._request("GET", "")
            name = ""
            if isinstance(data, dict):
                name = str(data.get("name") or (data.get("account") or {}).get("name") or "")
            return True, f"连接成功，账号：{name or self.account_id}"
        except ChatwootError as exc:
            return False, str(exc)
