"""Update router: commands, conversations, callbacks and widget queries."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable

from ..config import Settings
from ..payments.codes import LINK_RE, TRACKING_RE, new_link_code
from ..payments.engine import PaymentEngine, PaymentError
from ..payments.states import label
from ..security.ratelimit import RateLimiter
from ..services.micropay import MicroPayVerifier
from ..services.wallet_verify import WalletVerifier
from ..store.base import DuplicateError, Store
from ..store.models import Cursor, PaymentLink, User
from ..telegram.client import BotApi, TelegramError
from ..telegram.widgets import CHECKOUT_HTML, SIGN_HTML
from ..ton.address import AddressError, validate_user_address
from ..ton.units import AmountError, format_ton, parse_ton_amount
from . import texts as T
from .keyboards import MAIN, btn, kb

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

    # --------------------------------------------------------------- messages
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
            await self.send(cid, "حساب شما مسدود است. برای پیگیری با پشتیبانی تماس بگیرید.")
            return
        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            cmd = cmd.split("@")[0].lower()
            await self.store.set_user_state(user.telegram_id, None)
            await self.command(cmd, arg.strip(), user, cid, m)
            return
        state, data = await self.store.get_user_state(user.telegram_id)
        if state and state.startswith("ad_") and self.admin:
            await self.admin.on_text(user, cid, text, state, data, m)
            return
        if state == "await_display_name":
            await self.set_display_name(user, cid, text)
        elif state == "await_amount":
            await self.amount_entered(user, cid, text, int(data["link_id"]))
        elif state == "await_wallet_address":
            await self.manual_wallet(user, cid, text)
        elif state == "await_link_amount":
            await self.link_amount(user, cid, text, int(data["wallet_id"]))
        else:
            await self.send(cid, "از منو یا دستورات استفاده کنید.", MAIN)

    async def command(self, cmd: str, arg: str, user: User, cid: int, m: dict[str, Any]) -> None:
        if cmd == "/start":
            if LINK_RE.match(arg):
                await self.open_link(user, cid, arg)
            elif TRACKING_RE.match(arg):
                await self.show_status(user, cid, arg)
            else:
                await self.welcome(user, cid)
        elif cmd == "/signin":
            await self.signin(user, cid)
        elif cmd == "/wallets":
            await self.wallets(user, cid)
        elif cmd in ("/links", "/newlink"):
            await self.links(user, cid) if cmd == "/links" else await self.new_link(user, cid)
        elif cmd == "/payments":
            await self.payments(user, cid)
        elif cmd == "/status":
            await self.show_status(user, cid, arg.upper())
        elif cmd == "/help":
            await self.send(cid, T.HELP, MAIN)
        elif cmd == "/cancel":
            await self.send(cid, "لغو شد.", MAIN)
        elif cmd == "/admin" and self.admin:
            await self.admin.open(user, cid)
        else:
            await self.send(cid, "دستور ناشناخته. /help", MAIN)

    async def welcome(self, user: User, cid: int) -> None:
        hi = f"سلام {T.e(user.first_name or '')}!\n"
        if not user.registered:
            hi += "برای استفاده کامل ابتدا /signin را بزنید.\n"
        await self.send(cid, hi + "\n" + T.NEVER_SEED, MAIN)

    async def signin(self, user: User, cid: int) -> None:
        if user.registered:
            await self.send(cid, f"شما ثبت‌نام کرده‌اید.\nTelegram ID: <code>{user.telegram_id}</code>\n"
                                 f"نام نمایشی: <b>{T.e(user.display_name)}</b>\n"
                                 "برای تغییر نام نمایشی، نام جدید را بفرستید یا /cancel.")
        else:
            await self.send(cid, "نام نمایشی خود را بفرستید (حداکثر ۳۲ نویسه).\n"
                                 "<i>این نام انتخابی شماست و مدرک هویت محسوب نمی‌شود.</i>")
        await self.store.set_user_state(user.telegram_id, "await_display_name")

    async def set_display_name(self, user: User, cid: int, text: str) -> None:
        if not _NAME_RE.match(text):
            await self.send(cid, "نام نامعتبر است (۱ تا ۳۲ نویسه، بدون < >). دوباره بفرستید یا /cancel.")
            return
        await self.store.register_user(user.telegram_id, text)
        await self.store.set_user_state(user.telegram_id, None)
        await self.store.audit(user.telegram_id, "user.signin", "user", str(user.telegram_id), {"display_name": text})
        await self.send(cid, f"✅ ثبت شد. نام نمایشی: <b>{T.e(text)}</b>\nحالا کیف پول خود را از /wallets اضافه کنید.",
                        MAIN)

    # ------------------------------------------------------------------ wallets
    async def wallets(self, user: User, cid: int) -> None:
        ws = await self.store.list_wallets(user.telegram_id)
        obs = await self.store.list_wallet_observations(user.telegram_id)
        lines = ["👛 <b>کیف پول‌های شما</b>"]
        lines += [T.wallet_line(w) for w in ws] or ["هنوز کیف پولی ثبت نشده است."]
        if obs:
            lines.append("\n<b>کیف پول‌هایی که در پرداخت Widget استفاده کرده‌اید</b> (گزارش تلگرام):")
            seen = set()
            for o in obs:
                if o["address_raw"] not in seen:
                    seen.add(o["address_raw"])
                    lines.append(f"• <code>{T.e(T.friendly(o['address_raw'], False))}</code>")
        rows = [[btn("💸 تأیید با پرداخت آزمایشی (بدون Widget)", "w:mp")],
                [btn("🔐 تأیید کیف پول تلگرام با امضا", "w:sig")], [btn("➕ افزودن دستی آدرس", "w:add")]]
        for w in ws[:8]:
            rows.append([btn(f"⭐ پیش‌فرض {w.address_friendly[-6:]}", f"w:def:{w.id}"),
                         btn(f"🗑 حذف {w.address_friendly[-6:]}", f"w:del:{w.id}")])
        await self.send(cid, "\n".join(lines) + "\n\n" + T.NEVER_SEED, kb(*rows))

    async def manual_wallet(self, user: User, cid: int, text: str) -> None:
        try:
            addr = validate_user_address(text)
        except AddressError as exc:
            await self.send(cid, f"آدرس نامعتبر: {T.e(exc)}\nدوباره بفرستید یا /cancel.")
            return
        w = await self.store.add_wallet(user.telegram_id, addr.raw, addr.friendly(bounceable=False), label=None,
                                        status="unverified", method="manual")
        await self.store.set_user_state(user.telegram_id, None)
        await self.store.audit(user.telegram_id, "wallet.add_manual", "wallet", str(w.id), {"address": addr.raw})
        await self.send(cid, "ثبت شد با وضعیت ⚠️ تأییدنشده. این آدرس به‌عنوان کیف پول اثبات‌شده نمایش "
                             "داده نمی‌شود.\nبرای تأیید، یک پرداخت آزمایشی کوچک از همین کیف پول بفرستید "
                             "(بدون Widget و بدون امضا).",
                        kb([btn("💸 تأیید با پرداخت آزمایشی", f"w:mp:{w.id}")], [btn("👛 کیف پول‌ها", "w:list")]))

    async def pick_micropay(self, user: User, cid: int) -> None:
        ws = [w for w in await self.store.list_wallets(user.telegram_id) if w.status == "unverified"]
        if not ws:
            await self.send(cid, "کیف پول تأییدنشده‌ای ندارید. ابتدا آدرس را اضافه کنید.",
                            kb([btn("➕ افزودن دستی آدرس", "w:add")]))
            return
        if len(ws) == 1:
            await self.start_micropay(user, cid, ws[0].id)
            return
        rows = [[btn(f"{w.address_friendly[:6]}…{w.address_friendly[-6:]}", f"w:mp:{w.id}")] for w in ws[:8]]
        await self.send(cid, T.MICROPAY_PICK, kb(*rows))

    async def start_micropay(self, user: User, cid: int, wallet_id: int) -> None:
        w = await self.store.get_wallet(wallet_id)
        if w is None or w.user_id != user.telegram_id or w.status == "removed":
            await self.send(cid, "کیف پول یافت نشد.")
            return
        if w.status == "verified":
            await self.send(cid, "این کیف پول قبلاً تأیید شده است.", MAIN)
            return
        ch, status = await self.micropay.start(user.telegram_id, w)
        if status == "busy":
            await self.send(cid, T.MICROPAY_BUSY)
            return
        await self.send(cid, T.micropay_instructions(w.address_friendly, int(ch.amount_nano or 0), ch.id, ch.expires_at),
                        kb([btn("🔄 بررسی پرداخت", f"w:mpc:{ch.id}")], [btn("👛 کیف پول‌ها", "w:list")]))

    async def check_micropay(self, user: User, cid: int, challenge_id: str) -> None:
        if not self.check_limiter.allow(user.telegram_id):
            await self.send(cid, "کمی صبر کنید و دوباره بررسی کنید.")
            return
        res = await self.micropay.check(user.telegram_id, challenge_id)
        if res.status == "verified" and res.wallet is not None:
            await self.send(cid, f"✅ {T.e(res.message)}\n<code>{T.e(res.wallet.address_friendly)}</code>\n"
                                 f"تراکنش: <code>{T.e(res.tx_hash)}</code>\nاکنون می‌توانید لینک پرداخت بسازید.",
                            kb([btn("➕ ساخت لینک پرداخت", "l:new")], [btn("👛 کیف پول‌ها", "w:list")]))
        elif res.status in ("pending", "unavailable"):
            await self.send(cid, f"⏳ {T.e(res.message)}", kb([btn("🔄 بررسی دوباره", f"w:mpc:{challenge_id}")]))
        else:
            await self.send(cid, f"❌ {T.e(res.message)}", kb([btn("💸 درخواست جدید", "w:mp")]))

    async def start_sign(self, user: User, cid: int) -> None:
        ch = await self.verifier.new_challenge(user.telegram_id)
        try:
            msg = await self.api.send_widget(cid, SIGN_HTML, caption="تأیید کنترل کیف پول تلگرام با signData",
                                             chat_data=self.verifier.chat_data(ch))
        except TelegramError as exc:
            if not exc.widget_not_allowed:
                raise
            # signData only works inside a widget; there is no other proof path without a Mini App.
            log.warning("widget not allowed for chat %s: %s", cid, exc.description)
            await self.store.add_system_event("WARNING", "widgets", f"sendWidget refused (sign): {exc.description}"[:500])
            await self.send(cid, T.WIDGET_UNAVAILABLE_SIGN, kb([btn("💸 تأیید با پرداخت آزمایشی", "w:mp")],
                                                               [btn("➕ ثبت دستی آدرس (تأییدنشده)", "w:add")],
                                                               [btn("👛 کیف پول‌ها", "w:list")]))
            return
        await self.store.set_challenge_message(ch.id, cid, int(msg["message_id"]))

    # -------------------------------------------------------------------- links
    async def links(self, user: User, cid: int) -> None:
        ls = await self.store.list_links(user.telegram_id)
        lines = ["🔗 <b>لینک‌های پرداخت شما</b>"]
        rows = [[btn("➕ ساخت لینک جدید", "l:new")]]
        for x in ls[:10]:
            amt = f"{format_ton(x.fixed_amount_nano)} TON" if x.fixed_amount_nano else "مبلغ آزاد"
            st = "فعال" if x.status == "active" else "غیرفعال"
            lines.append(f"• <code>{self.link_url(x.code)}</code>\n   {amt} · {st} · به "
                         f"<code>{T.e(T.friendly(x.recipient_address_raw))}</code>")
            if x.status == "active":
                rows.append([btn(f"⛔ غیرفعال‌سازی …{x.code[-5:]}", f"l:off:{x.id}")])
        if not ls:
            lines.append("لینکی ندارید.")
        await self.send(cid, "\n".join(lines), kb(*rows))

    def link_url(self, code: str) -> str:
        return f"https://t.me/{self.bot_username}?start={code}" if self.bot_username else f"/start {code}"

    async def new_link(self, user: User, cid: int) -> None:
        if not user.registered:
            await self.send(cid, "ابتدا /signin را انجام دهید.")
            return
        ws = await self.store.list_wallets(user.telegram_id)
        ok = [w for w in ws if w.status == "verified" or not self.s.require_verified_recipient]
        if not ok:
            await self.send(cid, "برای ساخت لینک، یک کیف پول " + ("تأییدشده" if self.s.require_verified_recipient
                                                                   else "") + " لازم است. /wallets")
            return
        rows = [[btn(f"{'✅' if w.status == 'verified' else '⚠️'} {w.address_friendly[:6]}…{w.address_friendly[-6:]}",
                     f"l:w:{w.id}")] for w in ok[:8]]
        await self.send(cid, "آدرس ثابت دریافت را انتخاب کنید:", kb(*rows))

    async def link_amount(self, user: User, cid: int, text: str, wallet_id: int) -> None:
        try:
            amount = parse_ton_amount(text)
        except AmountError:
            await self.send(cid, "مبلغ نامعتبر است. مثال: 1.5", kb([btn("مبلغ آزاد", f"l:free:{wallet_id}")]))
            return
        await self.create_link(user, cid, wallet_id, amount)

    async def create_link(self, user: User, cid: int, wallet_id: int, amount: int | None) -> None:
        w = await self.store.get_wallet(wallet_id)
        if w is None or w.user_id != user.telegram_id or w.status == "removed":
            await self.send(cid, "کیف پول یافت نشد.")
            return
        if self.s.require_verified_recipient and w.status != "verified":
            await self.send(cid, "فقط کیف پول تأییدشده مجاز است.")
            return
        if amount is not None and not self.s.min_amount_nano <= amount <= self.s.max_amount_nano:
            await self.send(cid, "مبلغ خارج از محدوده است.")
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
        await self.send(cid, f"✅ لینک پرداخت ساخته شد:\n{self.link_url(link.code)}\n\n"
                             "این لینک را در کانال یا برای پرداخت‌کننده منتشر کنید. آدرس دریافت این لینک ثابت است "
                             "و تغییر نمی‌کند.", MAIN)

    # ----------------------------------------------------------------- payment
    async def open_link(self, user: User, cid: int, code: str) -> None:
        link = await self.store.get_link_by_code(code)
        if link is None or link.status != "active":
            await self.send(cid, "این لینک پرداخت معتبر یا فعال نیست.")
            return
        owner = await self.store.get_user(link.owner_user_id)
        w = await self.store.get_wallet(link.wallet_id)
        verified = bool(w and w.status == "verified" and w.address_raw == link.recipient_address_raw)
        card = T.recipient_card(owner, link.recipient_address_raw, verified, link.fixed_amount_nano)
        if link.fixed_amount_nano:
            await self.send(cid, card, kb([btn("ادامه و پرداخت", f"pay:go:{link.id}")]))
        else:
            await self.store.set_user_state(user.telegram_id, "await_amount", {"link_id": link.id})
            await self.send(cid, card + "\n\nمبلغ را به TON وارد کنید (مثال: 2.5):")

    async def amount_entered(self, user: User, cid: int, text: str, link_id: int) -> None:
        try:
            amount = parse_ton_amount(text)
        except AmountError:
            await self.send(cid, "مبلغ نامعتبر است. مثال: 2.5 — یا /cancel")
            return
        await self.start_payment(user, cid, link_id, amount)

    async def start_payment(self, user: User, cid: int, link_id: int, amount: int) -> None:
        link = await self.store.get_link(link_id)
        if link is None:
            await self.send(cid, "لینک یافت نشد.")
            return
        if not self.intent_limiter.allow(user.telegram_id):
            await self.send(cid, "تعداد درخواست‌ها زیاد است؛ کمی بعد تلاش کنید.")
            return
        try:
            it, created = await self.engine.create_intent(user, link, amount)
        except PaymentError as exc:
            await self.send(cid, f"❌ {T.e(exc)}")
            return
        await self.store.set_user_state(user.telegram_id, None)
        if not created:
            await self.send(cid, "شما یک پرداخت باز برای این لینک دارید؛ همان ادامه می‌یابد (برای جلوگیری از پرداخت دوباره).")
        links = self.engine.external_links(it)
        markup = kb([btn("پرداخت با Tonkeeper", url=links["tonkeeper"])],
                    [btn("سایر کیف پول‌ها / پرداخت دستی", f"pay:ext:{it.tracking_code}")],
                    [btn("🔄 بررسی وضعیت", f"pay:st:{it.tracking_code}")])
        try:
            msg = await self.api.send_widget(cid, CHECKOUT_HTML, caption=T.intent_caption(it),
                                             chat_data=self.engine.chat_data(it), reply_markup=markup)
        except TelegramError as exc:
            if not exc.widget_not_allowed:
                raise
            # The intent is already stored; external-wallet payment (unproven identity) still works.
            log.warning("widget not allowed for chat %s: %s", cid, exc.description)
            await self.store.add_system_event("WARNING", "widgets", f"sendWidget refused (pay): {exc.description}"[:500])
            await self.send(cid, T.intent_caption(it) + "\n\n" + T.WIDGET_UNAVAILABLE_PAY, markup)
            return
        await self.store.set_widget_message(it.id, cid, int(msg["message_id"]))

    async def show_external(self, user: User, cid: int, code: str) -> None:
        it = await self.store.get_intent_by_tracking(code)
        if it is None or it.payer_user_id != user.telegram_id:
            await self.send(cid, "پرداخت یافت نشد.")
            return
        links = self.engine.external_links(it)
        await self.send(cid, "<b>پرداخت با کیف پول خارجی (Tonkeeper / MyTonWallet / …)</b>\n"
                             f"آدرس: <code>{T.e(T.friendly(it.recipient_address_raw))}</code>\n"
                             f"مبلغ دقیق: <code>{format_ton(it.amount_nano)}</code> TON\n"
                             f"Comment (الزامی، دقیقاً): <code>{T.e(it.comment)}</code>\n"
                             f"لینک انتقال: <code>{T.e(links['ton'])}</code>\n\n"
                             "⚠️ در این روش، ارتباط کیف پول شما با حساب تلگرام <b>اثبات نمی‌شود</b> و پرداخت با برچسب "
                             "«اثبات‌نشده» ثبت و پیش از صدور رسید بررسی می‌شود. پرداخت بدون Comment به‌عنوان "
                             "«پرداخت‌کننده ناشناس» ثبت می‌شود.")

    async def show_status(self, user: User, cid: int, code: str) -> None:
        it = await self.store.get_intent_by_tracking(code) if TRACKING_RE.match(code) else None
        if it is None or user.telegram_id not in (it.payer_user_id, it.recipient_user_id):
            await self.send(cid, "پرداختی با این کد برای شما یافت نشد.")
            return
        payer = await self.store.get_user(it.payer_user_id) if it.payer_user_id else None
        await self.send(cid, T.receipt(it, for_recipient=user.telegram_id == it.recipient_user_id,
                                       explorer_tx_url=self.s.explorer_tx_url, payer=payer))

    async def payments(self, user: User, cid: int) -> None:
        items = await self.store.list_user_payments(user.telegram_id, 10)
        if not items:
            await self.send(cid, "پرداختی ندارید.", MAIN)
            return
        lines = ["🧾 <b>آخرین پرداخت‌ها</b>"]
        rows = []
        for it in items:
            role = "ارسال" if it.payer_user_id == user.telegram_id else "دریافت"
            lines.append(f"• [{role}] {T.intent_short(it)}")
            if TRACKING_RE.match(it.tracking_code):
                rows.append([btn(f"جزئیات {it.tracking_code}", f"pay:st:{it.tracking_code}")])
        await self.send(cid, "\n".join(lines), kb(*rows[:10]))

    # ---------------------------------------------------------------- callbacks
    async def on_callback(self, q: dict[str, Any]) -> None:
        frm = q.get("from") or {}
        data = str(q.get("data") or "")
        msg = q.get("message") or {}
        cid = int((msg.get("chat") or {}).get("id") or frm.get("id"))
        user = await self._user(frm)
        await self.api.answer_callback(q["id"])
        if (msg.get("chat") or {}).get("type") not in (None, "private"):
            return
        if user.status == "blocked" and not (self.admin and self.admin.is_admin(user.telegram_id)):
            return
        if data.startswith("ad:") and self.admin:
            await self.admin.on_callback(user, cid, data, msg)
            return
        parts = data.split(":")
        try:
            if data == "m:help":
                await self.send(cid, T.HELP, MAIN)
            elif data == "w:list":
                await self.wallets(user, cid)
            elif data == "w:add":
                await self.store.set_user_state(user.telegram_id, "await_wallet_address")
                await self.send(cid, "آدرس کیف پول TON را بفرستید (فقط آدرس؛ هرگز Seed نفرستید).")
            elif data == "w:sig":
                await self.start_sign(user, cid)
            elif data == "w:mp":
                await self.pick_micropay(user, cid)
            elif parts[:2] == ["w", "mp"]:
                await self.start_micropay(user, cid, int(parts[2]))
            elif parts[:2] == ["w", "mpc"]:
                await self.check_micropay(user, cid, parts[2])
            elif parts[:2] == ["w", "def"]:
                ok = await self.store.set_default_wallet(user.telegram_id, int(parts[2]))
                await self.send(cid, "✅ پیش‌فرض شد." if ok else "یافت نشد.")
            elif parts[:2] == ["w", "del"]:
                await self.send(cid, "حذف این کیف پول؟ (لینک‌های قبلی همچنان آدرس ثبت‌شدهٔ خود را دارند)",
                                kb([btn("بله، حذف", f"w:delok:{parts[2]}")]))
            elif parts[:2] == ["w", "delok"]:
                ok = await self.store.remove_wallet(user.telegram_id, int(parts[2]))
                if ok:
                    await self.store.audit(user.telegram_id, "wallet.remove", "wallet", parts[2])
                await self.send(cid, "حذف شد." if ok else "یافت نشد.")
            elif data == "l:list":
                await self.links(user, cid)
            elif data == "l:new":
                await self.new_link(user, cid)
            elif parts[:2] == ["l", "w"]:
                await self.store.set_user_state(user.telegram_id, "await_link_amount", {"wallet_id": int(parts[2])})
                await self.send(cid, "مبلغ ثابت لینک را به TON بفرستید یا «مبلغ آزاد» را بزنید.",
                                kb([btn("مبلغ آزاد (پرداخت‌کننده وارد کند)", f"l:free:{parts[2]}")]))
            elif parts[:2] == ["l", "free"]:
                await self.create_link(user, cid, int(parts[2]), None)
            elif parts[:2] == ["l", "off"]:
                ok = await self.store.set_link_status(int(parts[2]), user.telegram_id, "disabled")
                if ok:
                    await self.store.audit(user.telegram_id, "link.disable", "link", parts[2])
                await self.send(cid, "غیرفعال شد." if ok else "یافت نشد.")
            elif parts[:2] == ["pay", "go"]:
                link = await self.store.get_link(int(parts[2]))
                if link and link.fixed_amount_nano:
                    await self.start_payment(user, cid, link.id, link.fixed_amount_nano)
            elif parts[:2] == ["pay", "ext"]:
                await self.show_external(user, cid, parts[2])
            elif parts[:2] == ["pay", "st"]:
                await self.show_status(user, cid, parts[2])
            elif data == "pm:list":
                await self.payments(user, cid)
        except (ValueError, IndexError):
            log.info("bad callback data from %s", user.telegram_id)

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
