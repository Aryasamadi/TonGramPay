"""Thin Telegram Bot API client over HTTPS (httpx).

Direct HTTP is used for every method so that Bot API 10.5 widget methods (sendWidget,
answerWidgetQuery, editMessageWidgetData) work without waiting for a framework release.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)


class TelegramError(Exception):
    def __init__(self, method: str, code: int, description: str, retry_after: float | None = None) -> None:
        super().__init__(f"{method}: {code} {description}")
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after

    @property
    def blocked(self) -> bool:
        d = self.description.lower()
        return self.code == 403 or "bot was blocked" in d or "user is deactivated" in d or "chat not found" in d

    @property
    def widget_not_allowed(self) -> bool:
        """Telegram refused to deliver a widget to this chat (e.g. INPUT_MEDIA_WIDGET_NOT_ALLOWED).

        Not documented in the Bot API; observed when widgets are unavailable for the bot/chat pair.
        Retrying the same request does not help, so callers must fall back instead of raising.
        """
        d = self.description.upper()
        return self.code == 400 and "WIDGET" in d and "NOT_ALLOWED" in d

    @property
    def not_modified(self) -> bool:
        return "message is not modified" in self.description.lower()


class BotApi:
    def __init__(self, token: str, *, base_url: str = "https://api.telegram.org", timeout: float = 20.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = f"{base_url.rstrip('/')}/bot{token}/"
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, *, _retries: int = 2, **params: Any) -> Any:
        body = {k: v for k, v in params.items() if v is not None}
        for attempt in range(_retries + 1):
            try:
                resp = await self._client.post(self._url + method, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= _retries:
                    raise TelegramError(method, 0, f"network error: {type(exc).__name__}") from None
                await asyncio.sleep(1 + attempt)
                continue
            try:
                data = resp.json()
            except ValueError:
                raise TelegramError(method, resp.status_code, "invalid JSON response") from None
            if data.get("ok"):
                return data.get("result")
            code = int(data.get("error_code") or resp.status_code)
            desc = str(data.get("description") or "")
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if code == 429 and retry_after and attempt < _retries and float(retry_after) <= 10:
                await asyncio.sleep(float(retry_after))
                continue
            raise TelegramError(method, code, desc, float(retry_after) if retry_after else None)
        raise TelegramError(method, 0, "retries exhausted")

    async def _multipart(self, method: str, data: dict[str, Any], files: dict[str, tuple[str, bytes]]) -> Any:
        resp = await self._client.post(self._url + method, data={k: (json.dumps(v) if isinstance(v, dict | list)
                                                                     else str(v)) for k, v in data.items()
                                                                 if v is not None},
                                       files={k: (n, c) for k, (n, c) in files.items()})
        out = resp.json()
        if not out.get("ok"):
            raise TelegramError(method, int(out.get("error_code") or resp.status_code), str(out.get("description")))
        return out.get("result")

    # ---- convenience wrappers ---------------------------------------------------
    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe")

    async def send_message(self, chat_id: int, text: str, *, reply_markup: dict[str, Any] | None = None,
                           parse_mode: str = "HTML") -> dict[str, Any]:
        return await self.call("sendMessage", chat_id=chat_id, text=text, parse_mode=parse_mode,
                               reply_markup=reply_markup, link_preview_options={"is_disabled": True})

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, *,
                                reply_markup: dict[str, Any] | None = None) -> Any:
        try:
            return await self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                                   parse_mode="HTML", reply_markup=reply_markup,
                                   link_preview_options={"is_disabled": True})
        except TelegramError as exc:
            if exc.not_modified:
                return None
            raise

    async def answer_callback(self, callback_id: str, text: str | None = None, alert: bool = False) -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text, show_alert=alert,
                            _retries=0)
        except TelegramError as exc:  # expired callbacks are harmless
            log.info("answerCallbackQuery failed: %s", exc.description)

    async def send_widget(self, chat_id: int, html: str, *, caption: str, chat_data: str,
                          reply_markup: dict[str, Any] | None = None, height: int | None = None) -> dict[str, Any]:
        return await self.call("sendWidget", chat_id=chat_id, html=html, caption=caption, parse_mode="HTML",
                               chat_data=chat_data, allow_queries=True, reply_markup=reply_markup,
                               height=height, protect_content=True)

    async def answer_widget_query(self, query_id: str, data: str | None) -> None:
        await self.call("answerWidgetQuery", widget_query_id=query_id, data=data, _retries=0)

    async def edit_widget_data(self, chat_id: int, message_id: int, chat_data: str) -> None:
        try:
            await self.call("editMessageWidgetData", chat_id=chat_id, message_id=message_id, chat_data=chat_data)
        except TelegramError as exc:
            if not exc.not_modified:
                raise

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        try:
            await self.call("deleteMessage", chat_id=chat_id, message_id=message_id, _retries=0)
        except TelegramError as exc:
            log.info("deleteMessage failed: %s", exc.description)

    async def send_document(self, chat_id: int, filename: str, content: bytes, caption: str | None = None) -> Any:
        return await self._multipart("sendDocument", {"chat_id": chat_id, "caption": caption},
                                     {"document": (filename, content)})
