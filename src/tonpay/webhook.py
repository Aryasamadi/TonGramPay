"""Telegram webhook endpoint."""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from aiohttp import web

log = logging.getLogger(__name__)
MAX_BODY = 1 << 20


def make_webhook_app(handlers: Any, secret_token: str, path: str) -> web.Application:
    """Webhook endpoint: constant-time secret check, bounded body, 500 on failure so Telegram redelivers."""
    app = web.Application(client_max_size=MAX_BODY)
    secret = secret_token.encode()

    async def webhook(request: web.Request) -> web.Response:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode()
        if not secret or not hmac.compare_digest(got, secret):
            return web.Response(status=401)
        try:
            update = json.loads(await request.read())
        except ValueError:
            return web.Response(status=400)
        if not isinstance(update, dict):
            return web.Response(status=400)
        try:
            await handlers.handle_update(update)
        except Exception:  # noqa: BLE001 - ask Telegram to redeliver; handlers are idempotent
            log.exception("update processing failed")
            return web.Response(status=500)
        return web.Response(text="ok")

    app.router.add_post(path, webhook)
    return app
