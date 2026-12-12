"""Update router: commands, conversations, callbacks and widget queries.

UX model (v1.0.8): one "screen" per message. Callback buttons edit the message they belong to instead of
sending a new one; long lists are paginated (6 per page); destructive actions ask for confirmation.
A user must choose a display name and accept the rules before using any feature; a payment link opened
before that is resumed automatically afterwards.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable
from urllib.parse import quote

from ..config import Settings
from ..payments.codes import LINK_RE, TRACKING_RE, new_link_code
from ..payments.engine import PaymentEngine, PaymentError
from ..payments.states import PAID, label
from ..security.ratelimit import RateLimiter
from ..services.micropay import MicroPayVerifier
from ..services.wallet_verify import WalletVerifier
from ..store.base import DuplicateError, Store
from ..store.models import Cursor, Intent, PaymentLink, User
from ..telegram.client import BotApi, TelegramError
from ..telegram.widgets import CHECKOUT_HTML, SIGN_HTML
from ..ton.address import AddressError, validate_user_address
from ..ton.units import AmountError, format_ton, parse_ton_amount
from . import texts as T
from .keyboards import HOME_ROWS, back, btn, kb, pager, paginate

log = logging.getLogger(__name__)
# A failing update is retried (Telegram re-delivers it) at most this many times per process, then dropped.
MAX_UPDATE_ATTEMPTS = 3
_NAME_RE = re.compile(r"^[^\x00-\x1f<>]{1,32}$")


class BotHandlers:
    def __init__(self, api: BotApi, store: Store, engine: PaymentEngine, verifier: WalletVerifier,
                 settings: Settings, admin: Any = None, clock: Callable[[], float] = time.time) -> None:
        self.api = api
        self.store = store
        self.engine = engine
        self.verifier = verifier
        self.s = settings
        self.admin = admin
        self.clock = clock
        self.bot_username = settings.bot_username
        self.msg_limiter = RateLimiter(capacity=20, refill_per_second=0.5)
        self.intent_limiter = RateLimiter(capacity=5, refill_per_second=1 / 120)
        self._bg: set[asyncio.Task[Any]] = set()
        self._failures: dict[int, int] = {}
        self.micropay = MicroPayVerifier(store, verifier.pool, settings, clock=clock)
        self.check_limiter = RateLimiter(capacity=6, refill_per_second=1 / 10)

    # ------------------------------------------------------------------ entry
    async def handle_update(self, update: dict[str, Any]) -> None:
        """Process one update. Exceptions propagate so the webhook can ask Telegram to redeliver."""
        uid = update.get("update_id")
        if not isinstance(uid, int):
            return
        kind = next((k for k in update if k != "update_id"), "unknown")
        body = update.get(kind) if isinstance(update.get(kind), dict) else {}
        user_id = (body.get("from") or {}).get("id") if isinstance(body, dict) else None
        if not await self.store.begin_update(uid, kind, user_id):
            return
        try:
            if kind == "message":
                await self.on_message(body)
            elif kind == "callback_query":
                await self.on_callback(body)
            elif kind == "widget_query":
                await self.on_widget_query(body)
            elif kind == "shared_widget_query":
                await self.api.answer_widget_query(body["id"], json.dumps({"error": "unsupported"}))
            elif kind == "my_chat_member":
                await self.on_my_chat_member(body)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"[:500]
            n = self._failures.get(uid, 0) + 1
            if n < MAX_UPDATE_ATTEMPTS:
                self._failures[uid] = n
                await self.store.finish_update(uid, False, err)
                raise  # Telegram re-delivers it (polling: offset not advanced; webhook: HTTP 500)
            # Give up: record it as finished with the error, so it is never processed again and cannot
            # block later updates. Payment evidence is never dropped by this: chain data is rescanned
            # independently and sent_transaction reports are persisted before any reply.
            self._failures.pop(uid, None)
            log.error("update %s dropped after %d failed attempts: %s", uid, n, err)
            await self.store.finish_update(uid, True, f"dropped after {n} attempts: {err}"[:500])
            await self.store.add_system_event("ERROR", "updates", f"update {uid} ({kind}) dropped: {err}"[:500])
            await self._notify_gave_up(kind, body)
            return
        self._failures.pop(uid, None)
        await self.store.finish_update(uid, True)

    async def _notify_gave_up(self, kind: str, body: dict[str, Any]) -> None:
        """Best effort: tell the user their action failed instead of leaving a spinner or silence."""
        try:
            if kind == "widget_query" and body.get("id"):
                await self.api.answer_widget_query(str(body["id"]), json.dumps({"error": "server"}))
            frm = body.get("from") or {}
            if kind in ("message", "callback_query") and isinstance(frm.get("id"), int):
                await self.api.send_message(int(frm["id"]), T.UPDATE_GAVE_UP)
        except Exception:  # noqa: BLE001 - notification must never re-raise into the update loop
            log.info("could not notify user about dropped update", exc_info=True)

    async def _user(self, frm: dict[str, Any]) -> User:
        return await self.store.upsert_user(int(frm["id"]), frm.get("username"), frm.get("first_name"),
                                            frm.get("last_name"))

    async def send(self, chat_id: int, text: str, markup: dict[str, Any] | None = None) -> dict[str, Any] | None:
        try:
            return await self.api.send_message(chat_id, text, reply_markup=markup)
        except TelegramError as exc:
            if exc.blocked:
                await self.store.set_bot_blocked(chat_id, True)
                return None
            raise

    async def show(self, cid: int, mid: int | None, text: str, markup: dict[str, Any] | None = None) -> None:
        """Render a screen: edit the message the button belongs to; send a new one only when that fails."""
        if mid is not None:
            try:
                await self.api.edit_message_text(cid, mid, text, reply_markup=markup)
                return
            except TelegramError as exc:
                if exc.blocked:
                    await self.store.set_bot_blocked(cid, True)
                    return
                log.info("edit failed (%s); sending a new message", exc.description)
        await self.send(cid, text, markup)

    # ------------------------------------------------------------------ onboarding gate
    async def gate(self, user: User, cid: int, mid: int | None = None, resume: str | None = None) -> bool:
        """True when the user may use the bot. Otherwise shows the next onboarding step and returns False.

        ``resume`` (e.g. a payment link code) is remembered and continued after onboarding."""
        if user.registered and user.display_name and user.terms_accepted_at:
            return True
        data = {"resume": resume} if resume else {}
        if not (user.registered and user.display_name):
            _, old = await self.store.get_user_state(user.telegram_id)
            if not resume and old.get("resume"):
                data = {"resume": old["resume"]}
            await self.store.set_user_state(user.telegram_id, "await_display_name", data, ttl=3600)
            await self.show(cid, mid, T.ASK_NAME)
            return False
        if resume:
            await self.store.set_user_state(user.telegram_id, "await_terms", data, ttl=3600)
        await self.show(cid, mid, T.TERMS, kb([btn("✅ قوانین را میپذیرم", "t:ok")], [btn("✖️ نمیپذیرم", "t:no")]))
        return False

    async def set_display_name(self, user: User, cid: int, text: str, data: dict[str, Any]) -> None:
        if not _NAME_RE.match(text):
            await self.send(cid, T.NAME_INVALID)
            return
        user = await self.store.register_user(user.telegram_id, text)
        await self.store.audit(user.telegram_id, "user.signin", "user", str(user.telegram_id), {"display_name": text})
        if not user.terms_accepted_at:
            await self.store.set_user_state(user.telegram_id, "await_terms", data, ttl=3600)
            await self.send(cid, f"✅ نام شما ثبت شد: <b>{T.e(text)}</b>")
            await self.gate(user, cid)
            return
        await self.store.set_user_state(user.telegram_id, None)
        await self.send(cid, f"✅ نام شما به <b>{T.e(text)}</b> تغییر کرد.", kb(back("m:home", "🏠 منوی اصلی")))

    async def accept_terms(self, user: User, cid: int, mid: int | None) -> None:
        _, data = await self.store.get_user_state(user.telegram_id)
        await self.store.accept_terms(user.telegram_id, self.clock())
        await self.store.set_user_state(user.telegram_id, None)
        await self.store.audit(user.telegram_id, "user.terms_accepted", "user", str(user.telegram_id))
        user = await self.store.get_user(user.telegram_id) or user
        resume = data.get("resume")
        if resume and LINK_RE.match(resume):
            await self.show(cid, mid, "✅ قوانین پذیرفته شد. ادامهٔ پرداخت…")
            await self.open_link(user, cid, resume)
            return
        await self.show(cid, mid, T.ready_text(user), kb(*HOME_ROWS))

    # ------------------------------------------------------------------ messages
    async def on_message(self, m: dict[str, Any]) -> None:
        chat = m.get("chat") or {}
        frm = m.get("from") or {}
        if chat.get("type") != "private" or frm.get("is_bot") or "id" not in frm:
            return
        user = await self._user(frm)
        cid = int(chat["id"])
        text = (m.get("text") or "").strip()
        if not self.msg_limiter.allow(user.telegram_id):
            return
        if user.status == "blocked" and not (self.admin and self.admin.is_admin(user.telegram_id)):
            await self.send(cid, "⛔️ حساب شما مسدود است.")
            return
        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            cmd = cmd.split("@")[0].lower()
            state, data = await self.store.get_user_state(user.telegram_id)
            keep = {"resume": data["resume"]} if data.get("resume") and cmd != "/cancel" else None
            await self.store.set_user_state(user.telegram_id, None)
            if keep and state in ("await_display_name", "await_terms"):
                await self.store.set_user_state(user.telegram_id, state, keep, ttl=3600)
            await self.command(cmd, arg.strip(), user, cid)
            return
        state, data = await self.store.get_user_state(user.telegram_id)
        if state and state.startswith("ad_") and self.admin:
            await self.admin.on_text(user, cid, text, state, data, m)
            return
        if state == "await_display_name":
            await self.set_display_name(user, cid, text, data)
            return
        if not await self.gate(user, cid):
            return
        if state == "await_amount":
            await self.amount_entered(user, cid, text, int(data["link_id"]))
        elif state == "await_wallet_address":
            await self.manual_wallet(user, cid, text)
        elif state == "await_link_amount":
            await self.link_amount(user, cid, text, int(data["wallet_id"]))
        else:
            await self.home(user, cid, None)

    async def command(self, cmd: str, arg: str, user: User, cid: int) -> None:
        if cmd == "/help":
            await self.send(cid, T.HELP)
            return
        if cmd == "/cancel":
            await self.send(cid, "✖️ عملیات لغو شد.", kb(back("m:home", "🏠 منوی اصلی")))
            return
        if cmd == "/admin" and self.admin:
            await self.admin.open(user, cid)
            return
        if cmd == "/start" and not (user.registered and user.terms_accepted_at):
            if not user.registered:
                await self.send(cid, T.WELCOME)
            await self.gate(user, cid, resume=arg if LINK_RE.match(arg) else None)
            return
        if cmd == "/signin":
            if not user.registered:
                await self.gate(user, cid)
                return
            await self.store.set_user_state(user.telegram_id, "await_display_name", {}, ttl=900)
            await self.send(cid, f"✍️ نام فعلی: <b>{T.e(user.display_name)}</b>\nنام جدید را بفرستید یا /cancel.")
            return
        if not await self.gate(user, cid):
            return
        if cmd == "/start":
            if LINK_RE.match(arg):
                await self.open_link(user, cid, arg)
            elif TRACKING_RE.match(arg):
                await self.show_status(user, cid, None, arg)
            else:
                await self.home(user, cid, None)
        elif cmd == "/wallets":
            await self.wallets(user, cid, None)
        elif cmd == "/links":
            await self.links(user, cid, None)
        elif cmd == "/newlink":
            await self.new_link(user, cid, None)
        elif cmd == "/payments":
            await self.payments(user, cid, None)
        elif cmd == "/status":
            await self.show_status(user, cid, None, arg.upper())
        else:
            await self.send(cid, "دستور ناشناخته است. راهنما: /help")

    async def home(self, user: User, cid: int, mid: int | None) -> None:
        await self.show(cid, mid, T.home_text(user), kb(*HOME_ROWS))

    async def profile(self, user: User, cid: int, mid: int | None) -> None:
        ws = await self.store.list_wallets(user.telegram_id)
        await self.show(cid, mid, T.profile_text(user, ws), kb([btn("✍️ تغییر نام", "u:name")], back()))

    # ------------------------------------------------------------------ wallets
    async def wallets(self, user: User, cid: int, mid: int | None, page: int = 0) -> None:
        ws = await self.store.list_wallets(user.telegram_id)
        part, page, pages = paginate(ws, page)
        rows = [[btn(f"{'⭐ ' if w.is_default else ''}{'✅' if w.status == 'verified' else '⚠️'} "
                     f"{T.short_addr(w.address_friendly)}", f"w:v:{w.id}")] for w in part]
        rows.append(pager("w:list", page, pages))
        rows.append([btn("➕ افزودن کیف پول", "w:add")])
        if any(w.status != "verified" for w in ws):
            rows.append([btn("💸 تأیید با پرداخت آزمایشی", "w:mp")])
        rows.append(back())
        await self.show(cid, mid, T.wallets_text(part, page, pages), kb(*rows))

    async def wallet_view(self, user: User, cid: int, mid: int | None, wallet_id: int) -> None:
        w = await self.store.get_wallet(wallet_id)
        if w is None or w.user_id != user.telegram_id or w.status == "removed":
            await self.show(cid, mid, "کیف پول یافت نشد.", kb(back("w:list")))
            return
        rows = []
        if w.status != "verified":
            rows.append([btn("💸 تأیید با پرداخت آزمایشی", f"w:mp:{w.id}")])
            rows.append([btn("🔐 تأیید با امضا (Widget)", "w:sig")])
        if not w.is_default:
            rows.append([btn("⭐ انتخاب بهعنوان پیشفرض", f"w:def:{w.id}")])
        rows.append([btn("🗑 حذف کیف پول", f"w:del:{w.id}")])
        rows.append(back("w:list"))
        await self.show(cid, mid, T.wallet_view(w), kb(*rows))

    async def manual_wallet(self, user: User, cid: int, text: str) -> None:
        try:
            addr = validate_user_address(text)
        except AddressError as exc:
            await self.send(cid, f"❌ آدرس نامعتبر: {T.e(exc)}\nدوباره بفرستید یا /cancel.")
            return
        w = await self.store.add_wallet(user.telegram_id, addr.raw, addr.friendly(bounceable=False), label=None,
                                        status="unverified", method="manual")
        await self.store.set_user_state(user.telegram_id, None)
        await self.store.audit(user.telegram_id, "wallet.add_manual", "wallet", str(w.id), {"address": addr.raw})
        if w.status == "verified":
            await self.send(cid, "این کیف پول قبلاً تأیید شده است.", kb([btn("👛 کیف پولهای من", "w:list")]))
            return
        await self.send(cid, T.wallet_added(w.address_friendly),
                        kb([btn("💸 تأیید با پرداخت آزمایشی", f"w:mp:{w.id}")], [btn("👛 کیف پولهای من", "w:list")]))

    async def pick_micropay(self, user: User, cid: int, mid: int | None) -> None:
        ws = [w for w in await self.store.list_wallets(user.telegram_id) if w.status == "unverified"]
        if not ws:
            await self.show(cid, mid, "همهٔ کیف پولهای شما تأیید شدهاند یا کیف پولی ندارید.",
                            kb([btn("➕ افزودن کیف پول", "w:add")], back("w:list")))
            return
        if len(ws) == 1:
            await self.start_micropay(user, cid, mid, ws[0].id)
            return
        rows = [[btn(T.short_addr(w.address_friendly), f"w:mp:{w.id}")] for w in ws[:8]]
        await self.show(cid, mid, T.MICROPAY_PICK, kb(*rows, back("w:list")))

    async def start_micropay(self, user: User, cid: int, mid: int | None, wallet_id: int) -> None:
        w = await self.store.get_wallet(wallet_id)
        if w is None or w.user_id != user.telegram_id or w.status == "removed":
            await self.show(cid, mid, "کیف پول یافت نشد.", kb(back("w:list")))
            return
        if w.status == "verified":
            await self.show(cid, mid, "✅ این کیف پول قبلاً تأیید شده است.", kb(back("w:list")))
            return
        ch, status = await self.micropay.start(user.telegram_id, w)
        if status == "busy":
            await self.show(cid, mid, T.MICROPAY_BUSY, kb(back("w:list")))
            return
        await self.show(cid, mid,
                        T.micropay_instructions(w.address_friendly, int(ch.amount_nano or 0), ch.id, ch.expires_at),
                        kb([btn("💎 باز کردن Money تلگرام", url=self.money_link(w.address_friendly,
                                                                              int(ch.amount_nano or 0)))],
                           [btn("🔄 بررسی پرداخت آزمایشی", f"w:mpc:{ch.id}")], back("w:list")))

    async def check_micropay(self, user: User, cid: int, mid: int | None, challenge_id: str) -> None:
        if not self.check_limiter.allow(user.telegram_id):
            await self.show(cid, mid, "⏳ کمی صبر کنید و دوباره بررسی کنید.",
                            kb([btn("🔄 بررسی دوباره", f"w:mpc:{challenge_id}")], back("w:list")))
            return
        res = await self.micropay.check(user.telegram_id, challenge_id)
        if res.status == "verified" and res.wallet is not None:
            await self.show(cid, mid, f"✅ <b>{T.e(res.message)}</b>\n<code>{T.e(res.wallet.address_friendly)}</code>\n"
                                      f"<b>تراکنش:</b> <code>{T.e(res.tx_hash)}</code>\n\n"
                                      "اکنون میتوانید لینک دریافت بسازید.",
                            kb([btn("➕ ساخت لینک دریافت", "l:new")], [btn("👛 کیف پولهای من", "w:list")]))
        elif res.status in ("pending", "unavailable"):
            await self.show(cid, mid, f"⏳ {T.e(res.message)}\n\n<blockquote>پس از ارسال، چند ثانیه صبر کنید؛ "
                                      "تراکنش باید روی بلاکچین نهایی شود.</blockquote>",
                            kb([btn("🔄 بررسی دوباره", f"w:mpc:{challenge_id}")], back("w:list")))
        else:
            await self.show(cid, mid, f"❌ {T.e(res.message)}", kb([btn("💸 درخواست جدید", "w:mp")], back("w:list")))

    def money_link(self, address: str, amount_nano: int | None) -> str:
        """Telegram Money transfer link (docs.ton.org: t.me/sendgrams?to=&amount= in GRAM, not nano)."""
        url = f"https://t.me/sendgrams?to={quote(address, safe='')}"
        if amount_nano:
            url += f"&amount={quote(format_ton(amount_nano), safe='')}"
        return url

    async def start_sign(self, user: User, cid: int) -> None:
        ch = await self.verifier.new_challenge(user.telegram_id)
        try:
            msg = await self.api.send_widget(cid, SIGN_HTML, caption="تأیید کنترل کیف پول تلگرام با signData",
                                             chat_data=self.verifier.chat_data(ch))
        except TelegramError as exc:
            if not exc.widget_not_allowed:
                raise
            # signData only works inside a widget; the micro-payment path is the working alternative.
            log.warning("widget not allowed for chat %s: %s", cid, exc.description)
            await self.store.add_system_event("WARNING", "widgets", f"sendWidget refused (sign): {exc.description}"[:500])
            await self.send(cid, T.WIDGET_UNAVAILABLE_SIGN, kb([btn("💸 تأیید با پرداخت آزمایشی", "w:mp")],
                                                               [btn("👛 کیف پولهای من", "w:list")]))
            return
        await self.store.set_challenge_message(ch.id, cid, int(msg["message_id"]))

    # ------------------------------------------------------------------ links
    def link_url(self, code: str) -> str:
        return f"https://t.me/{self.bot_username}?start={code}" if self.bot_username else f"/start {code}"

    async def links(self, user: User, cid: int, mid: int | None, page: int = 0) -> None:
        ls = await self.store.list_links(user.telegram_id)
        part, page, pages = paginate(ls, page)
        rows = [[btn(f"{'🟢' if x.status == 'active' else '⏸'} {T.link_amount(x)} · …{x.code[-6:]}", f"l:v:{x.id}")]
                for x in part]
        rows.append(pager("l:list", page, pages))
        rows.append([btn("➕ ساخت لینک دریافت", "l:new")])
        rows.append(back())
        await self.show(cid, mid, T.links_text(part, page, pages), kb(*rows))

    async def link_view(self, user: User, cid: int, mid: int | None, link_id: int) -> None:
        x = await self.store.get_link(link_id)
        if x is None or x.owner_user_id != user.telegram_id or x.status == "deleted":
            await self.show(cid, mid, "لینک یافت نشد.", kb(back("l:list")))
            return
        paid = await self.store.count_link_paid(x.id)
        toggle = (btn("⏸ غیرفعالسازی", f"l:off:{x.id}") if x.status == "active"
                  else btn("▶️ فعالسازی دوباره", f"l:on:{x.id}"))
        url = self.link_url(x.code)
        share = f"https://t.me/share/url?url={quote(url, safe='')}" if url.startswith("https://") else None
        rows = [[btn("📤 اشتراکگذاری لینک", url=share)]] if share else []
        rows += [[toggle, btn("🗑 حذف لینک", f"l:del:{x.id}")], back("l:list")]
        await self.show(cid, mid, T.link_view(x, url, paid), kb(*rows))

    async def set_link(self, user: User, cid: int, mid: int | None, link_id: int, status: str) -> None:
        x = await self.store.get_link(link_id)
        if x is None or x.owner_user_id != user.telegram_id or x.status == "deleted":
            await self.show(cid, mid, "لینک یافت نشد.", kb(back("l:list")))
            return
        if status == "active":
            w = await self.store.get_wallet(x.wallet_id)
            if self.s.require_verified_recipient and (w is None or w.status != "verified"
                                                      or w.address_raw != x.recipient_address_raw):
                await self.show(cid, mid, "❌ کیف پول این لینک دیگر تأییدشده نیست؛ ابتدا آن را دوباره تأیید کنید.",
                                kb(back(f"l:v:{x.id}")))
                return
        if await self.store.set_link_status(x.id, user.telegram_id, status):
            action = {"active": "link.enable", "disabled": "link.disable", "deleted": "link.delete"}[status]
            await self.store.audit(user.telegram_id, action, "link", str(x.id))
        if status == "deleted":
            await self.show(cid, mid, "🗑 لینک حذف شد. تاریخچهٔ پرداختهای آن حفظ شده است.",
                            kb([btn("🔗 لینکهای دریافت", "l:list")]))
            return
        await self.link_view(user, cid, mid, x.id)

    async def new_link(self, user: User, cid: int, mid: int | None) -> None:
        ws = await self.store.list_wallets(user.telegram_id)
        ok = [w for w in ws if w.status == "verified" or not self.s.require_verified_recipient]
        if not ok:
            await self.show(cid, mid, T.NEED_VERIFIED, kb([btn("👛 کیف پولهای من", "w:list")], back("l:list")))
            return
        if len(ok) == 1:
            await self.ask_link_amount(user, cid, mid, ok[0].id)
            return
        rows = [[btn(f"{'✅' if w.status == 'verified' else '⚠️'} {T.short_addr(w.address_friendly)}", f"l:w:{w.id}")]
                for w in ok[:8]]
        await self.show(cid, mid, "🔗 <b>ساخت لینک دریافت</b>\n\nپول به کدام آدرس واریز شود؟", kb(*rows, back("l:list")))

    async def ask_link_amount(self, user: User, cid: int, mid: int | None, wallet_id: int) -> None:
        await self.store.set_user_state(user.telegram_id, "await_link_amount", {"wallet_id": wallet_id})
        await self.show(cid, mid, T.ASK_LINK_AMOUNT, kb([btn("🔓 مبلغ آزاد", f"l:free:{wallet_id}")], back("l:list")))

    async def link_amount(self, user: User, cid: int, text: str, wallet_id: int) -> None:
        try:
            amount = parse_ton_amount(text)
        except AmountError:
            await self.send(cid, "❌ مبلغ نامعتبر است. مثال: <code>1.5</code>", kb([btn("🔓 مبلغ آزاد", f"l:free:{wallet_id}")]))
            return
        await self.create_link(user, cid, wallet_id, amount)

    async def create_link(self, user: User, cid: int, wallet_id: int, amount: int | None) -> None:
        w = await self.store.get_wallet(wallet_id)
        if w is None or w.user_id != user.telegram_id or w.status == "removed":
            await self.send(cid, "کیف پول یافت نشد.")
            return
        if self.s.require_verified_recipient and w.status != "verified":
            await self.send(cid, "❌ فقط کیف پول تأییدشده مجاز است.")
            return
        if amount is not None and not self.s.min_amount_nano <= amount <= self.s.max_amount_nano:
            await self.send(cid, f"❌ مبلغ باید بین {format_ton(self.s.min_amount_nano)} و "
                                 f"{format_ton(self.s.max_amount_nano)} TON باشد.")
            return
        for _ in range(5):
            try:
                link = await self.store.create_link(PaymentLink(0, new_link_code(), user.telegram_id, w.id,
                                                                w.address_raw, None, amount))
                break
            except DuplicateError:
                continue
        else:
            await self.send(cid, "خطا در ساخت لینک؛ دوباره تلاش کنید.")
            return
        if await self.store.get_cursor(w.address_raw) is None:
            await self.store.save_cursor(Cursor(w.address_raw, 0, None, min_utime=int(self.clock()) - 60))
        await self.store.set_user_state(user.telegram_id, None)
        await self.store.audit(user.telegram_id, "link.create", "link", str(link.id),
                               {"wallet": w.address_raw, "amount": amount})
        await self.send(cid, T.link_created(self.link_url(link.code), link),
                        kb([btn("🔗 مدیریت این لینک", f"l:v:{link.id}")], [btn("🏠 منوی اصلی", "m:home")]))

    # ----------------------------------------------------------------- paying
    async def open_link(self, user: User, cid: int, code: str) -> None:
        link = await self.store.get_link_by_code(code)
        if link is None or link.status != "active":
            await self.send(cid, "⛔️ این لینک پرداخت معتبر یا فعال نیست.", kb(back("m:home", "🏠 منوی اصلی")))
            return
        owner = await self.store.get_user(link.owner_user_id)
        w = await self.store.get_wallet(link.wallet_id)
        verified = bool(w and w.status == "verified" and w.address_raw == link.recipient_address_raw)
        card = T.recipient_card(owner, link.recipient_address_raw, verified, link.fixed_amount_nano)
        if link.fixed_amount_nano:
            await self.send(cid, card, kb([btn(f"💳 ادامهٔ پرداخت {format_ton(link.fixed_amount_nano)} TON",
                                              f"pay:go:{link.id}")], [btn("✖️ انصراف", "m:home")]))
        else:
            await self.store.set_user_state(user.telegram_id, "await_amount", {"link_id": link.id})
            await self.send(cid, card + "\n\n" + T.ASK_PAY_AMOUNT)

    async def amount_entered(self, user: User, cid: int, text: str, link_id: int) -> None:
        try:
            amount = parse_ton_amount(text)
        except AmountError:
            await self.send(cid, "❌ مبلغ نامعتبر است. مثال: <code>2.5</code> — یا /cancel")
            return
        await self.start_payment(user, cid, link_id, amount)

    async def start_payment(self, user: User, cid: int, link_id: int, amount: int) -> None:
        link = await self.store.get_link(link_id)
        if link is None or link.status != "active":
            await self.send(cid, "⛔️ این لینک پرداخت فعال نیست.")
            return
        if not self.intent_limiter.allow(user.telegram_id):
            await self.send(cid, "⏳ تعداد درخواستها زیاد است؛ کمی بعد تلاش کنید.")
            return
        try:
            it, created = await self.engine.create_intent(user, link, amount)
        except PaymentError as exc:
            await self.send(cid, f"❌ {T.e(exc)}")
            return
        await self.store.set_user_state(user.telegram_id, None)
        if not created:
            await self.send(cid, "ℹ️ یک پرداخت باز برای این لینک دارید؛ همان ادامه مییابد تا دو بار پرداخت نکنید.")
        markup = self.checkout_markup(it)
        try:
            msg = await self.api.send_widget(cid, CHECKOUT_HTML, caption=T.intent_caption(it),
                                             chat_data=self.engine.chat_data(it), reply_markup=markup)
        except TelegramError as exc:
            if not exc.widget_not_allowed:
                raise
            # The intent is already stored; payment through the Money link / any wallet still works.
            log.warning("widget not allowed for chat %s: %s", cid, exc.description)
            await self.store.add_system_event("WARNING", "widgets", f"sendWidget refused (pay): {exc.description}")
            has_verified = any(w.status == "verified" for w in await self.store.list_wallets(user.telegram_id))
            await self.send(cid, T.checkout_text(it, has_verified), markup)
            return
        await self.store.set_widget_message(it.id, cid, int(msg["message_id"]))

    def checkout_markup(self, it: Intent) -> dict[str, Any]:
        addr = T.friendly(it.recipient_address_raw)
        return kb([btn("💎 پرداخت با Money تلگرام", url=self.money_link(addr, it.amount_nano))],
                  [btn("📋 پرداخت دستی (هر کیف پول)", f"pay:ext:{it.tracking_code}")],
                  [btn("🔄 بررسی وضعیت پرداخت", f"pay:st:{it.tracking_code}")])

    async def show_external(self, user: User, cid: int, mid: int | None, code: str) -> None:
        it = await self.store.get_intent_by_tracking(code)
        if it is None or it.payer_user_id != user.telegram_id:
            await self.show(cid, mid, "پرداخت یافت نشد.")
            return
        links = self.engine.external_links(it)
        await self.send(cid, T.manual_pay_text(it, links["ton"]),
                        kb([btn("Tonkeeper", url=links["tonkeeper"])],
                           [btn("🔄 بررسی وضعیت پرداخت", f"pay:st:{it.tracking_code}")]))

    async def show_status(self, user: User, cid: int, mid: int | None, code: str, back_to: str | None = None) -> None:
        it = await self.store.get_intent_by_tracking(code) if TRACKING_RE.match(code) else None
        if it is None or user.telegram_id not in (it.payer_user_id, it.recipient_user_id):
            await self.show(cid, mid, "پرداختی با این کد برای شما یافت نشد.", kb(back("pm:list")))
            return
        payer = await self.store.get_user(it.payer_user_id) if it.payer_user_id else None
        rows = []
        if it.status not in {s.value for s in PAID}:
            rows.append([btn("🔄 بررسی دوباره", f"pay:st:{it.tracking_code}")])
        rows.append(back(back_to or "pm:list", "‹ تاریخچهٔ پرداختها"))
        await self.show(cid, mid, T.receipt(it, for_recipient=user.telegram_id == it.recipient_user_id,
                                            explorer_tx_url=self.s.explorer_tx_url, payer=payer), kb(*rows))

    async def payments(self, user: User, cid: int, mid: int | None, page: int = 0) -> None:
        items = await self.store.list_user_payments(user.telegram_id, 300)
        part, page, pages = paginate(items, page)
        lines, rows = [], []
        for it in part:
            outgoing = it.payer_user_id == user.telegram_id
            if outgoing:
                other = it.recipient_name_snapshot or "—"
            else:
                payer = await self.store.get_user(it.payer_user_id) if it.payer_user_id else None
                other = (payer.display_name if payer and payer.display_name else None) or it.payer_name_snapshot \
                    or "ناشناس"
            lines.append(T.payment_line(it, outgoing=outgoing, other=other))
            if TRACKING_RE.match(it.tracking_code):
                rows.append([btn(f"{'⬆️' if outgoing else '⬇️'} {format_ton(it.amount_nano)} TON · {other[:16]}",
                                 f"pay:st:{it.tracking_code}")])
        rows.append(pager("pm:list", page, pages))
        rows.append(back())
        await self.show(cid, mid, T.payments_text(lines, page, pages), kb(*rows))

    # ---------------------------------------------------------------- callbacks
    async def on_callback(self, q: dict[str, Any]) -> None:
        frm = q.get("from") or {}
        data = str(q.get("data") or "")
        msg = q.get("message") or {}
        cid = int((msg.get("chat") or {}).get("id") or frm.get("id"))
        mid = int(msg["message_id"]) if isinstance(msg.get("message_id"), int) and not msg.get("widget") else None
        user = await self._user(frm)
        await self.api.answer_callback(q["id"])
        if (msg.get("chat") or {}).get("type") not in (None, "private"):
            return
        if user.status == "blocked" and not (self.admin and self.admin.is_admin(user.telegram_id)):
            return
        if data.startswith("ad:") and self.admin:
            await self.admin.on_callback(user, cid, data, msg)
            return
        if data == "m:noop":
            return
        if data == "t:ok":
            if user.registered and user.display_name:
                await self.accept_terms(user, cid, mid)
            else:
                await self.gate(user, cid, mid)
            return
        if data == "t:no":
            await self.store.audit(user.telegram_id, "user.terms_rejected", "user", str(user.telegram_id))
            await self.show(cid, mid, T.TERMS_REJECTED, kb([btn("📜 مرور دوبارهٔ قوانین", "t:show")]))
            return
        if data == "t:show":
            await self.gate(user, cid, mid)
            return
        if not await self.gate(user, cid, mid):
            return
        parts = data.split(":")
        try:
            await self.route(user, cid, mid, data, parts)
        except (ValueError, IndexError):
            log.info("bad callback data from %s", user.telegram_id)

    async def route(self, user: User, cid: int, mid: int | None, data: str, parts: list[str]) -> None:
        uid = user.telegram_id
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if data == "m:home":
            await self.home(user, cid, mid)
        elif data == "u:me":
            await self.profile(user, cid, mid)
        elif data == "u:name":
            await self.store.set_user_state(uid, "await_display_name", {}, ttl=900)
            await self.show(cid, mid, f"✍️ نام فعلی: <b>{T.e(user.display_name)}</b>\nنام جدید را بفرستید یا /cancel.")
        elif parts[:2] == ["w", "list"]:
            await self.wallets(user, cid, mid, page)
        elif data == "w:add":
            await self.store.set_user_state(uid, "await_wallet_address")
            await self.show(cid, mid, T.ASK_ADDRESS, kb(back("w:list", "✖️ انصراف")))
        elif parts[:2] == ["w", "v"]:
            await self.wallet_view(user, cid, mid, int(parts[2]))
        elif data == "w:sig":
            await self.start_sign(user, cid)
        elif data == "w:mp":
            await self.pick_micropay(user, cid, mid)
        elif parts[:2] == ["w", "mp"]:
            await self.start_micropay(user, cid, mid, int(parts[2]))
        elif parts[:2] == ["w", "mpc"]:
            await self.check_micropay(user, cid, mid, parts[2])
        elif parts[:2] == ["w", "def"]:
            await self.store.set_default_wallet(uid, int(parts[2]))
            await self.wallet_view(user, cid, mid, int(parts[2]))
        elif parts[:2] == ["w", "del"]:
            await self.show(cid, mid, T.WALLET_DELETE_CONFIRM,
                            kb([btn("🗑 بله، حذف شود", f"w:delok:{parts[2]}")], back(f"w:v:{parts[2]}", "✖️ انصراف")))
        elif parts[:2] == ["w", "delok"]:
            ok = await self.store.remove_wallet(uid, int(parts[2]))
            if ok:
                await self.store.audit(uid, "wallet.remove", "wallet", parts[2])
            await self.show(cid, mid, "🗑 کیف پول حذف شد." if ok else "کیف پول یافت نشد.",
                            kb([btn("👛 کیف پولهای من", "w:list")]))
        elif parts[:2] == ["l", "list"]:
            await self.links(user, cid, mid, page)
        elif data == "l:new":
            await self.new_link(user, cid, mid)
        elif parts[:2] == ["l", "v"]:
            await self.link_view(user, cid, mid, int(parts[2]))
        elif parts[:2] == ["l", "w"]:
            await self.ask_link_amount(user, cid, mid, int(parts[2]))
        elif parts[:2] == ["l", "free"]:
            await self.create_link(user, cid, int(parts[2]), None)
        elif parts[:2] == ["l", "off"]:
            await self.set_link(user, cid, mid, int(parts[2]), "disabled")
        elif parts[:2] == ["l", "on"]:
            await self.set_link(user, cid, mid, int(parts[2]), "active")
        elif parts[:2] == ["l", "del"]:
            await self.show(cid, mid, T.LINK_DELETE_CONFIRM,
                            kb([btn("🗑 بله، حذف شود", f"l:delok:{parts[2]}")], back(f"l:v:{parts[2]}", "✖️ انصراف")))
        elif parts[:2] == ["l", "delok"]:
            await self.set_link(user, cid, mid, int(parts[2]), "deleted")
        elif parts[:2] == ["pay", "go"]:
            link = await self.store.get_link(int(parts[2]))
            if link and link.fixed_amount_nano:
                await self.start_payment(user, cid, link.id, link.fixed_amount_nano)
        elif parts[:2] == ["pay", "ext"]:
            await self.show_external(user, cid, mid, parts[2])
        elif parts[:2] == ["pay", "st"]:
            await self.show_status(user, cid, mid, parts[2])
        elif parts[:2] == ["pm", "list"]:
            await self.payments(user, cid, mid, page)

    # ------------------------------------------------------------ widget queries
    async def on_widget_query(self, q: dict[str, Any]) -> None:
        qid = str(q["id"])
        frm = q.get("from") or {}
        uid = int(frm["id"])
        data = str(q.get("data") or "")
        typ = q.get("type") if isinstance(q.get("type"), dict) else {}
        t = typ.get("type")
        chat = q.get("chat") or {}
        answer: str | None = json.dumps({"error": "server"})
        followup: Callable[[], Any] | None = None
        try:
            await self._user(frm)
            if chat.get("type") != "private":
                answer = json.dumps({"error": "private_only"})
            elif t not in ("data", "sent_transaction", "sign_data"):
                answer = json.dumps({"error": "unsupported"})
            elif t == "data" and data.startswith("p:"):
                answer = json.dumps(await self.engine.prepare_widget_transaction(uid, data[2:]),
                                    separators=(",", ":"))
                followup = lambda: self._refresh_widget(data[2:])  # noqa: E731
            elif t == "data" and data.startswith("q:"):
                answer = json.dumps(await self.engine.status_answer(uid, data[2:]))
            elif t == "sent_transaction" and data.startswith("s:"):
                wallet = typ.get("wallet") if isinstance(typ.get("wallet"), dict) else {}
                answer = await self.engine.report_sent_transaction(uid, data[2:], str(typ.get("msg_hash") or ""),
                                                                   str(wallet.get("address") or ""), qid)
                followup = lambda: self._refresh_widget(data[2:])  # noqa: E731
            elif t == "sign_data" and data.startswith("v:"):
                answer = "checking"
                wallet = typ.get("wallet") if isinstance(typ.get("wallet"), dict) else {}
                payload = dict(from_id=uid, data=data, sign_data_json=str(typ.get("sign_data") or ""),
                               wallet_address=str(wallet.get("address") or ""),
                               state_init=wallet.get("state_init"), public_key_hex=wallet.get("public_key"))
                followup = lambda: self._verify_sign(payload)  # noqa: E731
        finally:
            try:
                await self.api.answer_widget_query(qid, answer)
            except TelegramError as exc:
                log.warning("answerWidgetQuery failed: %s", exc.description)
        if followup:
            task = asyncio.create_task(self._safe(followup))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

    async def _safe(self, fn: Callable[[], Any]) -> None:
        try:
            await fn()
        except Exception:  # noqa: BLE001
            log.exception("background follow-up failed")

    async def _refresh_widget(self, tracking: str) -> None:
        it = await self.store.get_intent_by_tracking(tracking)
        if it and it.widget_chat_id and it.widget_message_id:
            await self.api.edit_widget_data(it.widget_chat_id, it.widget_message_id, self.engine.chat_data(it))

    async def _verify_sign(self, p: dict[str, Any]) -> None:
        ch = await self.store.get_challenge(p["data"][2:])
        if ch and ch.chat_id and ch.message_id and ch.user_id == p["from_id"]:
            await self.api.edit_widget_data(ch.chat_id, ch.message_id, self.verifier.chat_data(ch, "checking"))
        res = await self.verifier.verify(**p)
        if ch and ch.chat_id and ch.message_id and ch.user_id == p["from_id"]:
            await self.api.edit_widget_data(ch.chat_id, ch.message_id,
                                            self.verifier.chat_data(ch, "verified" if res.ok else "failed",
                                                                    None if res.ok else res.message))
        await self.send(p["from_id"], ("✅ " if res.ok else "❌ ") + T.e(res.message))

    async def on_my_chat_member(self, u: dict[str, Any]) -> None:
        chat = u.get("chat") or {}
        if chat.get("type") != "private":
            return
        status = (u.get("new_chat_member") or {}).get("status")
        await self.store.set_bot_blocked(int(chat["id"]), status == "kicked")


def status_text(status: str) -> str:
    return label(status)
