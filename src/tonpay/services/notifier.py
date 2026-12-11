"""Delivers receipts, notices, admin alerts and widget state updates (durable, idempotent, retried)."""
from __future__ import annotations

import logging
import time
from typing import Callable

from ..bot import texts as T
from ..bot.keyboards import btn, kb
from ..config import Settings
from ..payments.engine import PaymentEngine
from ..payments.states import label
from ..ton.units import format_ton
from ..store.base import Store
from ..store.models import Intent, Notification
from ..telegram.client import BotApi, TelegramError

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 8


def refund_hint(it: Intent) -> str:
    """Extra admin guidance when part (overpaid) or all (duplicate) of a received amount is excess."""
    try:
        received = int(it.received_nano) if it.received_nano is not None else None
        amount = int(it.amount_nano or 0)
    except (TypeError, ValueError):
        return ""
    if it.status == "overpaid" and received is not None and received > amount:
        excess = format_ton(received - amount)
    elif it.status == "duplicate" and received is not None and received > 0:
        excess = format_ton(received)
    else:
        return ""
    return (f"\n💸 مبلغ اضافه: <b>{excess} TON</b>. سفارش دوباره تأیید نمی‌شود. ربات به کیف پول‌ها دسترسی ندارد؛ "
            "بازگرداندن این مبلغ (در صورت لزوم) باید توسط دریافت‌کننده و خارج از ربات انجام شود.")


class Notifier:
    def __init__(self, api: BotApi, store: Store, settings: Settings, clock: Callable[[], float] = time.time) -> None:
        self.api = api
        self.store = store
        self.s = settings
        self.clock = clock

    async def run_once(self, limit: int = 30) -> int:
        sent = 0
        for n in await self.store.due_notifications(self.clock(), limit):
            try:
                await self.deliver(n)
                await self.store.mark_notification(n.id, "sent", None, None)
                sent += 1
            except TelegramError as exc:
                if exc.blocked:
                    await self.store.mark_notification(n.id, "failed_blocked", exc.description[:300], None)
                    await self.store.set_bot_blocked(n.user_id, True)
                    await self.store.add_system_event("WARNING", "notifier",
                                                      f"{n.kind} to {n.user_id} failed: bot blocked/not started")
                elif n.attempts + 1 >= MAX_ATTEMPTS:
                    await self.store.mark_notification(n.id, "failed", exc.description[:300], None)
                    await self.store.add_system_event("ERROR", "notifier", f"{n.kind} to {n.user_id} gave up: {exc}")
                else:
                    delay = exc.retry_after or min(600, 5 * 2 ** n.attempts)
                    await self.store.mark_notification(n.id, "pending", exc.description[:300], self.clock() + delay)
            except Exception as exc:  # noqa: BLE001
                log.exception("notification %s failed", n.id)
                await self.store.mark_notification(n.id, "pending", str(exc)[:300],
                                                   self.clock() + min(600, 5 * 2 ** n.attempts))
        return sent

    async def deliver(self, n: Notification) -> None:
        it = await self.store.get_intent(n.intent_id)
        if it is None:
            return
        if n.kind == "widget_update":
            target = it
            if it.parent_id:  # duplicates update the parent's widget
                parent = await self.store.get_intent(it.parent_id)
                target = parent or it
            if target.widget_chat_id and target.widget_message_id:
                await self.api.edit_widget_data(target.widget_chat_id, target.widget_message_id,
                                                PaymentEngine.chat_data(target))
            return
        payer = await self.store.get_user(it.payer_user_id) if it.payer_user_id else None
        if n.kind == "admin_alert":
            text = (f"🚨 <b>نیازمند توجه</b>: {T.e(label(it.status))}\nکد: <code>{T.e(it.tracking_code)}</code>\n"
                    f"علت: {T.e(it.status_reason or '—')}")
            text += refund_hint(it)
            await self.api.send_message(n.user_id, text, reply_markup=kb([btn("مشاهده در پنل", f"ad:pv:{it.id}")]))
            return
        for_recipient = n.kind.startswith("recipient")
        body = T.receipt(it, for_recipient=for_recipient, explorer_tx_url=self.s.explorer_tx_url, payer=payer)
        if it.status == "anonymous":
            body = ("📥 <b>واریز با پرداخت‌کنندهٔ ناشناس</b> به آدرس شما ثبت شد (بدون ارتباط قابل‌اثبات با حساب "
                    "تلگرام).\n" + body)
        elif it.status == "duplicate":
            body = "♻️ <b>پرداخت تکراری شناسایی شد</b> — سفارش دوباره تأیید نمی‌شود.\n" + body
        await self.api.send_message(n.user_id, body)
