"""User-facing Persian texts and formatting helpers (HTML parse mode)."""
from __future__ import annotations

import html
import time

from ..payments.states import PAID, label
from ..store.models import Intent, User, Wallet
from ..ton.address import parse_address
from ..ton.units import format_ton


def e(v: object) -> str:
    return html.escape("" if v is None else str(v), quote=False)


def ts(t: float | int | None) -> str:
    if not t:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(t)))


def friendly(raw: str | None, bounceable: bool = True) -> str:
    if not raw:
        return "—"
    try:
        return parse_address(raw)[0].friendly(bounceable=bounceable)
    except ValueError:
        return raw


IDENTITY = {
    "telegram_attested": "✅ اثبات‌شده توسط تلگرام (پرداخت از Widget؛ کیف پول فرستنده با تراکنش روی بلاکچین تطبیق داده شد)",
    "unproven": "⚠️ اثبات‌نشده (پرداخت خارج از Widget؛ فقط کد پیگیری در Comment تطبیق یافت)",
    "anonymous": "❔ پرداخت‌کننده ناشناس",
    "pending": "⏳ هنوز مشخص نیست",
}

WALLET_STATUS = {"verified": "✅ تأییدشده", "unverified": "⚠️ تأییدنشده (ورود دستی)",
                 "removed": "حذف‌شده"}

HELP = ("<b>راهنما</b>\n"
        "/signin — ثبت‌نام و تعیین نام نمایشی\n"
        "/wallets — مدیریت کیف پول‌ها\n"
        "/links — ساخت و مدیریت لینک پرداخت (دریافت‌کننده)\n"
        "/payments — پرداخت‌های من\n"
        "/status کد — وضعیت یک پرداخت\n"
        "/cancel — لغو عملیات جاری\n\n"
        "ربات هرگز Seed Phrase یا کلید خصوصی شما را درخواست نمی‌کند و پول شما را نگه نمی‌دارد.")

NEVER_SEED = "⚠️ ربات هرگز عبارت بازیابی (Seed) یا کلید خصوصی نمی‌خواهد. آن را برای هیچ‌کس ارسال نکنید."


def wallet_line(w: Wallet) -> str:
    star = "⭐ " if w.is_default else ""
    lbl = f" — {e(w.label)}" if w.label else ""
    how = f" ({WALLET_METHOD[w.method]})" if w.status == "verified" and w.method in WALLET_METHOD else ""
    return f"{star}<code>{e(w.address_friendly)}</code>{lbl}\n    {WALLET_STATUS.get(w.status, w.status)}{how}"


def recipient_card(owner: User | None, address_raw: str, verified: bool, fixed_amount: int | None) -> str:
    name = e(owner.display_name) if owner and owner.display_name else "—"
    lines = [
        "💳 <b>پرداخت TON</b>",
        f"دریافت‌کننده: <b>{name}</b> <i>(نام انتخابی؛ مدرک هویت نیست)</i>",
        f"Telegram ID دریافت‌کننده: <code>{owner.telegram_id if owner else '—'}</code>",
        f"آدرس ثابت دریافت: <code>{e(friendly(address_raw))}</code>",
        "وضعیت آدرس: " + ("✅ کنترل آن توسط دریافت‌کننده اثبات شده" if verified else
                          "⚠️ تأییدنشده — آدرس را با دریافت‌کننده چک کنید"),
    ]
    if fixed_amount:
        lines.append(f"مبلغ: <b>{format_ton(fixed_amount)} TON</b>")
    return "\n".join(lines)


def intent_caption(it: Intent) -> str:
    return (f"کد پیگیری: <code>{e(it.tracking_code)}</code>\nمبلغ: <b>{format_ton(it.amount_nano)} TON</b>\n"
            f"به: <code>{e(friendly(it.recipient_address_raw))}</code>\n"
            "اگر Widget نمایش داده نمی‌شود، از دکمه‌های زیر استفاده کنید.")


def receipt(it: Intent, *, for_recipient: bool, explorer_tx_url: str, payer: User | None) -> str:
    paid = it.status in {s.value for s in PAID}
    head = "🧾 <b>رسید پرداخت</b>" if paid else "ℹ️ <b>وضعیت پرداخت</b>"
    payer_name = it.payer_name_snapshot or (payer.tg_name if payer else None)
    lines = [
        head,
        f"کد پیگیری: <code>{e(it.tracking_code)}</code>",
        f"وضعیت: <b>{e(label(it.status))}</b>",
        f"پرداخت‌کننده (نام تلگرام): {e(payer_name) if it.payer_user_id else '—'}",
        f"Telegram ID پرداخت‌کننده: <code>{it.payer_user_id or '—'}</code>",
        f"هویت پرداخت‌کننده: {IDENTITY.get(it.payer_identity, it.payer_identity)}",
        f"کیف پول واقعی فرستنده (از بلاکچین): <code>{e(friendly(it.sender_address_raw, bounceable=False))}</code>",
        f"دریافت‌کننده: {e(it.recipient_name_snapshot or '—')} <i>(نام انتخابی)</i>",
        f"آدرس دریافت‌کننده: <code>{e(friendly(it.recipient_address_raw))}</code>",
        f"مبلغ سفارش: {format_ton(it.amount_nano)} TON",
    ]
    if it.received_nano is not None:
        lines.append(f"مبلغ دریافت‌شده روی بلاکچین: <b>{format_ton(it.received_nano)} TON</b>")
    lines.append(f"زمان ثبت روی بلاکچین: {ts(it.chain_time)}")
    if it.matched_tx_hash:
        url = explorer_tx_url.replace("{hash}", it.matched_tx_hash)  # no str.format on config values
        lines.append(f"tx_hash: <code>{e(it.matched_tx_hash)}</code>")
        lines.append(f'<a href="{e(url)}">مشاهده در Explorer</a>')
    if it.status_reason and not paid:
        lines.append(f"توضیح: {e(it.status_reason)}")
    if not paid:
        lines.append("⚠️ این پیام رسید پرداخت موفق نیست.")
    return "\n".join(lines)


def intent_short(it: Intent) -> str:
    return f"{e(it.tracking_code)} · {format_ton(it.amount_nano)} TON · {e(label(it.status))}"


WIDGET_UNAVAILABLE_SIGN = (
    "⚠️ تلگرام در حال حاضر اجازهٔ ارسال Widget را به این چت نمی‌دهد، بنابراین تأیید کیف پول با امضا "
    "(signData) فعلاً ممکن نیست؛ این امضا فقط داخل Widget کار می‌کند.\n\nبه‌جای آن می‌توانید کیف پول را با یک "
    "«پرداخت آزمایشی» کوچک از همان کیف پول تأیید کنید (بدون Widget و بدون امضا): ابتدا آدرس را دستی ثبت کنید و "
    "سپس «💸 تأیید با پرداخت آزمایشی» را بزنید.")

WIDGET_UNAVAILABLE_PAY = (
    "⚠️ تلگرام در حال حاضر اجازهٔ ارسال Widget پرداخت را به این چت نمیدهد. میتوانید با دکمههای زیر"
    "کیف پول خارجی پرداخت کنید. در این حالت پرداخت روی بلاکچین بررسی میشود، اما ارتباط آن با حساب تلگرام"
    "«اثباتنشده» ثبت میشود و ممکن است به بررسی دستی برود.")

UPDATE_GAVE_UP = "❌ پردازش این درخواست ممکن نشد. لطفاً چند دقیقه بعد دوباره تلاش کنید."

WALLET_METHOD = {"sign_data": "با امضای کیف پول", "micro_payment": "با پرداخت آزمایشی از همین کیف پول"}


def micropay_instructions(address_friendly: str, amount_nano: int, code: str, expires_at: float) -> str:
    return ("💸 تأیید کیف پول با پرداخت آزمایشی (بدون Widget و بدون امضا)\n\n"
            f"از <b>همین کیف پول</b>:\n<code>{e(address_friendly)}</code>\n"
            f"دقیقاً این مبلغ را بفرستید:\n<code>{format_ton(amount_nano)}</code> TON\n\n"
            "• مقصد مهم نیست؛ بهتر است به همین آدرس خودتان بفرستید تا مبلغ به خودتان برگردد و فقط "
            "کارمزد شبکه کم شود.\n"
            "• مبلغ را دقیقاً با همهٔ ارقام اعشار وارد کنید؛ همین مبلغ یکتا اثبات است. مبلغ گرد (مثلاً 0.1) "
            "پذیرفته نمیشود.\n"
            f"• اگر کیف پول شما فیلد «پیام/Comment» دارد، این کد را هم بنویسید (اختیاری): <code>{e(code)}</code>\n"
            f"• مهلت: تا {ts(expires_at)}\n\n"
            "پس از ارسال، دکمهٔ «بررسی پرداخت» را بزنید. ربات هیچ پولی دریافت نمی‌کند و به کیف پول شما "
            "دسترسی ندارد.")

MICROPAY_PICK = ("کدام کیف پول را می‌خواهید با پرداخت آزمایشی تأیید کنید؟\n"
                 "اگر آدرس در فهرست نیست، اول «➕ افزودن دستی آدرس» را بزنید.")

MICROPAY_BUSY = ("برای این آدرس یک درخواست تأیید باز از حساب دیگری وجود دارد. پس از پایان مهلت آن دوباره "
                 "تلاش کنید.")
