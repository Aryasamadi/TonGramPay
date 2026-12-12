"""Process wiring: bot (webhook or polling) and worker."""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from typing import Any

from aiohttp import web

from .bot.admin import AdminPanel
from .bot.handlers import BotHandlers
from .config import Settings
from .logging_setup import setup_logging
from .payments.engine import PaymentEngine
from .security.crypto import SecretBox
from .services.syslog import DbLogHandler
from .services.wallet_verify import WalletVerifier
from .store.pg import PgStore
from .telegram.client import BotApi, TelegramError
from .tools.backup import create_backup
from .ton.providers.registry import bootstrap_from_env, build_pool
from .version import VERSION
from .webhook import make_webhook_app
from .worker import Worker

log = logging.getLogger(__name__)
ALLOWED_UPDATES = ["message", "callback_query", "widget_query", "shared_widget_query", "my_chat_member"]
COMMANDS = [("start", "منوی اصلی"), ("wallets", "کیف پول‌های من"), ("links", "لینک‌های دریافت پول"),
            ("payments", "تاریخچهٔ پرداخت‌ها"), ("help", "راهنمای کامل"), ("signin", "تغییر نام نمایشی"),
            ("status", "وضعیت یک پرداخت با کد پیگیری"), ("cancel", "لغو عملیات جاری")]


async def _common(settings: Settings) -> tuple[PgStore, SecretBox, BotApi, DbLogHandler]:
    setup_logging(settings.log_level, settings.log_json, settings.secrets())
    store = await PgStore.connect(settings.database_url)
    box = SecretBox(settings.master_key, settings.master_key_id, settings.old_master_keys)
    api = BotApi(settings.bot_token)
    dbh = DbLogHandler()
    logging.getLogger().addHandler(dbh)
    return store, box, api, dbh


def _stop_event() -> asyncio.Event:
    ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, ev.set)
        except NotImplementedError:  # pragma: no cover
            pass
    return ev


async def run_bot(settings: Settings) -> None:
    store, box, api, dbh = await _common(settings)
    drain = asyncio.create_task(dbh.drain_forever(store))
    me = await api.get_me()
    if settings.bot_username is None:
        settings = Settings(**{**vars(settings), "bot_username": me.get("username")})
    if int(me.get("id", 0)) != settings.bot_id:
        raise RuntimeError("BOT_TOKEN id does not match getMe")
    await bootstrap_from_env(store, box, settings)
    pool = await build_pool(store, box)
    engine = PaymentEngine(store, pool, settings)
    verifier = WalletVerifier(store, pool, settings, bot_username=settings.bot_username)

    async def backup_runner() -> str:
        if not settings.backup_passphrase:
            raise RuntimeError("BACKUP_PASSPHRASE is not configured")
        return await create_backup(settings.database_url, settings.backup_passphrase, settings.backup_dir)

    admin = AdminPanel(api, store, engine, settings, box, backup_runner=backup_runner)
    handlers = BotHandlers(api, store, engine, verifier, settings, admin)
    for aid in settings.admin_ids:
        await store.audit(None, "admin.configured", "admin", str(aid))
    try:
        await api.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
    except TelegramError as exc:
        log.warning("setMyCommands failed: %s", exc.description)
    stop = _stop_event()
    started = time.time()
    health = web.Application()

    async def healthz(_: web.Request) -> web.Response:
        try:
            ms = await store.ping()
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "db": str(exc)[:100]}, status=503)
        return web.json_response({"ok": True, "version": VERSION, "db_ms": round(ms, 1),
                                  "uptime": int(time.time() - started)})

    health.router.add_get("/healthz", healthz)
    runners = []
    hr = web.AppRunner(health)
    await hr.setup()
    # Only the in-container healthcheck (python -m tonpay healthcheck bot) calls this: loopback is enough.
    await web.TCPSite(hr, "127.0.0.1", settings.health_port).start()
    runners.append(hr)

    async def reload_pool_loop() -> None:
        version = await store.get_setting("providers_version")
        while not stop.is_set():
            await asyncio.sleep(15)
            v = await store.get_setting("providers_version")
            if v != version:
                version = v
                new_pool = await build_pool(store, box)
                old, engine.pool, verifier.pool = engine.pool, new_pool, new_pool
                await old.aclose()
                log.info("bot provider pool reloaded")

    reload_task = asyncio.create_task(reload_pool_loop())
    if settings.mode == "webhook":
        app = make_webhook_app(handlers, settings.webhook_secret or "", settings.webhook_path)
        wr = web.AppRunner(app, access_log=None)
        await wr.setup()
        await web.TCPSite(wr, settings.listen_host, settings.listen_port).start()
        runners.append(wr)
        await api.call("setWebhook", url=f"{settings.webhook_public_url}{settings.webhook_path}",
                       secret_token=settings.webhook_secret, allowed_updates=ALLOWED_UPDATES, max_connections=20)
        log.info("webhook mode on port %s", settings.listen_port)
        await stop.wait()
    else:
        await api.call("deleteWebhook", drop_pending_updates=False)
        offset = 0
        log.info("polling mode")
        while not stop.is_set():
            try:
                updates = await api.call("getUpdates", offset=offset, timeout=25, allowed_updates=ALLOWED_UPDATES)
            except TelegramError as exc:
                log.warning("getUpdates failed: %s", exc.description)
                await asyncio.sleep(3)
                continue
            for u in updates or []:
                try:
                    await handlers.handle_update(u)
                except Exception:  # noqa: BLE001
                    log.exception("update processing failed; will retry")
                    await asyncio.sleep(2)
                    break  # do not advance offset: Telegram re-sends the update
                offset = max(offset, int(u["update_id"]) + 1)
    reload_task.cancel()
    drain.cancel()
    for r in runners:
        await r.cleanup()
    await pool.aclose()
    await api.aclose()
    await store.close()


async def run_worker(settings: Settings) -> None:
    store, box, api, dbh = await _common(settings)
    drain = asyncio.create_task(dbh.drain_forever(store))
    worker = Worker(store, settings, api, box)
    stop = _stop_event()
    task = asyncio.create_task(worker.run())
    await stop.wait()
    worker.stop()
    await task
    drain.cancel()
    await api.aclose()
    await store.close()


async def healthcheck(settings: Settings, what: str) -> int:
    if what == "bot":
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"http://127.0.0.1:{settings.health_port}/healthz")
            return 0 if r.status_code == 200 else 1
        except httpx.HTTPError:
            return 1
    store = await PgStore.connect(settings.database_url, min_size=1, max_size=1)
    try:
        hb = await store.get_setting("worker_heartbeat")
        return 0 if hb and time.time() - float(hb) < 90 else 1
    finally:
        await store.close()


def env_summary(settings: Settings) -> dict[str, Any]:
    return {"mode": settings.mode, "bot_id": settings.bot_id, "admins": len(settings.admin_ids),
            "quorum": settings.confirmation_quorum, "comment_only": settings.allow_comment_only_confirmation}
