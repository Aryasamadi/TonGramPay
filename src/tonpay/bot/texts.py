"""User-facing Persian texts and formatting helpers (Telegram HTML parse mode).

Style rules: short screens, one idea per line, bold for labels, <code> for anything the user copies
(addresses, amounts, codes), <blockquote> for warnings and explanations. Every screen stays well under
Telegram's 4096-character limit.
"""
from __future__ import annotations

import html
import time

from ..payments.states import PAID, label
from ..store.models import Intent, PaymentLink, User, Wallet
from ..ton.address import parse_address
from ..ton.units import format_ton


def e(v: object) -> str:
    return html.escape("" if v is None else str(v), quote=False)


def ts(t: float | int | None) -> str:
    if not t:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(t)))


def day(t: float | int | None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(float(t))) if t else "—"


def friendly(raw: str | None, bounceable: bool = True) -> str:
    if not raw:
        return "—"
    try:
        return parse_address(raw)[0].friendly(bounceable=bounceable)
    except ValueError:
        return raw


def short_addr(addr: str | None) -> str:
    return f"{addr[:6]}…{addr[-6:]}" if addr and len(addr) > 14 else (addr or "—")


def ton(nano: int | None) -> str:
    return f"{format_ton(nano)} TON" if nano is not None else "—"


# ------------------------------------------------------------------ identity labels
IDENTITY = {
    "telegram_attested": "✅ اثبات‌شده توسط تلگرام (پرداخت از Widget و تطبیق با بلاکچین)",
    "wallet_verified": "✅ اثبات‌شده: از کیف پول تأییدشدهٔ همین کاربر پرداخت شد",
    "unproven": "⚠️ اثبات‌نشده (فقط کد پیگیری تطبیق یافت)",
    "anonymous": "❔ پرداخت‌کنندهٔ ناشناس",
    "pending": "⏳ هنوز مشخص نیست",
}

WALLET_STATUS = {"verified": "✅ تأییدشده", "unverified": "⚠️ تأییدنشده", "removed": "حذف‌شده"}
WALLET_METHOD = {"sign_data": "با امضای کیف پول", "micro_payment": "با پرداخت آزمایشی از همین کیف پول"}

NEVER_SEED = "🔒 ربات هرگز عبارت بازیابی (Seed) یا کلید خصوصی نمی‌خواهد. آن را برای هیچ‌کس نفرستید."

# ------------------------------------------------------------------ onboarding
WELCOME = ("👋 <b>به TonPay خوش آمدید</b>\n\n"
           "پرداخت TON با <b>هویت قابل‌اثبات</b> برای هر دو طرف:\n"
           "• دریافت‌کننده با آدرس تأییدشده لینک پرداخت می‌سازد.\n"
           "• پرداخت‌کننده با نام خودش پرداخت می‌کند و هر دو رسید قابل رهگیری می‌گیرند.\n\n"
           "<blockquote>ربات پولی نگه نمی‌دارد و کارمزدی نمی‌گیرد.</blockquote>\n"
           "راهنمای کامل: /help")

ASK_NAME = ("✍️ <b>نام شما در ربات</b>\n\n"
            "نامی را بفرستید که طرف مقابل در رسیدها ببیند (۱ تا ۳۲ نویسه).\n"
            "<blockquote>این نام انتخابی شماست و در همهٔ رسیدها کنار Telegram ID شما نمایش داده می‌شود. "
            "استفاده از نام گمراه‌کننده یا جعل هویت دیگران باعث مسدودشدن حساب می‌شود.</blockquote>")

NAME_INVALID = "❌ نام نامعتبر است (۱ تا ۳۲ نویسه، بدون &lt; و &gt;). دوباره بفرستید یا /cancel."

TERMS = ("📜 <b>قوانین استفاده از TonPay</b>\n\n"
         "<b>۱. ربات امانت‌دار نیست.</b> ربات هیچ پولی دریافت یا نگهداری نمی‌کند و به کیف پول شما دسترسی ندارد. "
         "پول مستقیم از کیف پول شما به آدرس دریافت‌کننده روی بلاکچین TON می‌رود.\n"
         "<b>۲. ربات کارمزد نمی‌گیرد.</b> تنها هزینه، کارمزد شبکهٔ TON است که شبکه دریافت می‌کند، نه ربات.\n"
         "<b>۳. تراکنش برگشت‌ناپذیر است.</b> پیش از ارسال، نام، آدرس و مبلغ را بررسی کنید.\n"
         "<b>۴. همه‌چیز قابل رهگیری است.</b> هر پرداخت با کد پیگیری، Telegram ID، نام شما و شناسهٔ تراکنش "
         "بلاکچین ثبت می‌شود.\n"
         "<b>۵. فعالیت مجرمانه یا مشکوک</b> (کلاهبرداری، جعل هویت، پول‌شویی) باعث محدود یا مسدودشدن دائمی "
         "حساب می‌شود و قابل بازگشت نیست.\n"
         "<b>۶.</b> ربات هرگز Seed Phrase یا کلید خصوصی نمی‌خواهد.\n\n"
         "<blockquote>بدون پذیرش این قوانین امکان استفاده از خدمات ربات وجود ندارد.</blockquote>")

TERMS_REJECTED = ("⛔️ <b>قوانین پذیرفته نشد</b>\n\n"
                  "تا وقتی قوانین را نپذیرید، ساخت لینک، ثبت کیف پول و پرداخت ممکن نیست.\n"
                  "هر زمان خواستید دوباره مرور کنید.")


def ready_text(user: User) -> str:
    return (f"✅ <b>{e(user.display_name)}</b>، حساب شما آماده است.\n\n"
            "• برای <b>دریافت پول</b>: اول کیف پول خود را تأیید کنید، سپس لینک پرداخت بسازید.\n"
            "• برای <b>پرداخت</b>: لینکی را که دریافت‌کننده داده باز کنید.")


def home_text(user: User) -> str:
    return (f"🏠 <b>منوی اصلی</b>\n"
            f"👤 {e(user.display_name or user.tg_name)} · <code>{user.telegram_id}</code>\n\n"
            "برای پرداخت، لینک دریافت‌کننده را باز کنید. راهنما: /help")


def profile_text(user: User, wallets: list[Wallet]) -> str:
    verified = sum(1 for w in wallets if w.status == "verified")
    uname = f"@{e(user.username)}" if user.username else "—"
    return ("👤 <b>پروفایل من</b>\n\n"
            f"<b>نام در ربات:</b> {e(user.display_name)}\n"
            f"<b>Telegram ID:</b> <code>{user.telegram_id}</code>\n"
            f"<b>نام کاربری تلگرام:</b> {uname}\n"
            f"<b>عضویت از:</b> {day(user.registered_at)}\n"
            f"<b>کیف پول‌ها:</b> {len(wallets)} ({verified} تأییدشده)\n"
            f"<b>قوانین:</b> {'✅ پذیرفته‌شده' if user.terms_accepted_at else '⛔️ پذیرفته‌نشده'}\n\n"
            "<blockquote>نام شما در رسید طرف مقابل نمایش داده می‌شود.</blockquote>")


# ------------------------------------------------------------------ wallets
def wallet_line(w: Wallet) -> str:
    star = "⭐ " if w.is_default else ""
    lbl = f" — {e(w.label)}" if w.label else ""
    how = f" ({WALLET_METHOD[w.method]})" if w.status == "verified" and w.method in WALLET_METHOD else ""
    return f"{star}<code>{e(w.address_friendly)}</code>{lbl}\n    {WALLET_STATUS.get(w.status, w.status)}{how}"


def wallets_text(ws: list[Wallet], page: int, pages: int) -> str:
    head = "👛 <b>کیف پول‌های من</b>"
    if not ws:
        return (head + "\n\nهنوز کیف پولی ثبت نکرده‌اید.\n\n"
                "<blockquote>برای دریافت پول، آدرس کیف پول TON خود را اضافه و سپس تأیید کنید. "
                "فرق کیف پول‌ها در /help توضیح داده شده است.</blockquote>")
    lines = [head + (f" · صفحهٔ {page + 1} از {pages}" if pages > 1 else ""), ""]
    for w in ws:
        star = "⭐ " if w.is_default else ""
        lines.append(f"{star}{WALLET_STATUS.get(w.status, w.status)} <code>{e(short_addr(w.address_friendly))}</code>")
    lines.append("\nبرای مدیریت، روی کیف پول بزنید.")
    return "\n".join(lines)


def wallet_view(w: Wallet) -> str:
    how = WALLET_METHOD.get(w.method, "ورود دستی") if w.status == "verified" else "هنوز تأیید نشده"
    text = ("👛 <b>جزئیات کیف پول</b>\n\n"
            f"<b>آدرس:</b>\n<code>{e(w.address_friendly)}</code>\n\n"
            f"<b>وضعیت:</b> {WALLET_STATUS.get(w.status, w.status)}\n"
            f"<b>روش تأیید:</b> {how}\n"
            f"<b>پیش‌فرض:</b> {'بله ⭐' if w.is_default else 'خیر'}\n"
            f"<b>ثبت:</b> {day(w.created_at)}")
    if w.status != "verified":
        text += ("\n\n<blockquote>تا تأیید نشود، نمی‌توانید با این آدرس لینک دریافت بسازید و پرداخت‌های شما از "
                 "این کیف پول «اثبات‌نشده» ثبت می‌شوند.</blockquote>")
    return text


ASK_ADDRESS = ("➕ <b>افزودن کیف پول</b>\n\n"
               "آدرس کیف پول TON خود را بفرستید (مثلاً با <code>UQ</code> یا <code>EQ</code> شروع می‌شود).\n"
               "<blockquote>فقط آدرس را بفرستید؛ هرگز Seed یا کلید خصوصی نفرستید. "
               "آدرس کیف پول امانی (مثل @wallet) قابل تأیید نیست؛ /help را ببینید.</blockquote>")


def wallet_added(address: str) -> str:
    return ("✅ <b>کیف پول اضافه شد</b>\n"
            f"<code>{e(address)}</code>\n\n"
            "وضعیت: ⚠️ تأییدنشده\n"
            "برای تأیید، یک «پرداخت آزمایشی» کوچک از همین کیف پول به خودش بفرستید. "
            "مبلغ به خودتان برمی‌گردد و فقط کارمزد شبکه کم می‌شود.")


WALLET_DELETE_CONFIRM = ("🗑 <b>حذف کیف پول؟</b>\n\n"
                         "<blockquote>⚠️ با حذف، تأیید این آدرس از بین می‌رود و برای استفادهٔ دوباره باید دوباره "
                         "تأییدش کنید. لینک‌های قبلی همچنان به همان آدرس پول دریافت می‌کنند؛ اگر نمی‌خواهید، "
                         "آن‌ها را هم غیرفعال کنید.</blockquote>")


def micropay_instructions(address_friendly: str, amount_nano: int, code: str, expires_at: float) -> str:
    return ("💸 <b>تأیید کیف پول با پرداخت آزمایشی</b>\n\n"
            f"<b>از این کیف پول:</b>\n<code>{e(address_friendly)}</code>\n\n"
            f"<b>دقیقاً این مبلغ را بفرستید:</b>\n<code>{format_ton(amount_nano)}</code> TON\n\n"
            "<blockquote>• بهتر است به <b>آدرس خودتان</b> بفرستید تا مبلغ به خودتان برگردد و فقط کارمزد شبکه "
            "کم شود.\n"
            "• همهٔ ارقام اعشار را دقیق وارد کنید؛ همین مبلغ یکتا اثبات است. مبلغ گرد (مثلاً 0.1) پذیرفته "
            "نمی‌شود.\n"
            f"• اگر کیف پول فیلد پیام (Comment) دارد، این کد را هم بنویسید (اختیاری): <code>{e(code)}</code>\n"
            f"• مهلت: تا {ts(expires_at)}</blockquote>\n\n"
            "پس از ارسال، «بررسی پرداخت آزمایشی» را بزنید.")


MICROPAY_PICK = ("💸 <b>تأیید با پرداخت آزمایشی</b>\n\n"
                 "کدام کیف پول را می‌خواهید تأیید کنید؟")
MICROPAY_BUSY = ("⏳ برای این آدرس یک درخواست تأیید باز از حساب دیگری وجود دارد. پس از پایان مهلت آن دوباره "
                 "تلاش کنید.")

WIDGET_UNAVAILABLE_SIGN = (
    "⚠️ <b>تأیید با امضا فعلاً در دسترس نیست</b>\n\n"
    "تلگرام اجازهٔ ارسال Widget را به این چت نمی‌دهد و امضا (signData) فقط داخل Widget کار می‌کند.\n\n"
    "<blockquote>به‌جای آن از «💸 تأیید با پرداخت آزمایشی» استفاده کنید؛ بدون Widget و بدون امضا کار می‌کند.</blockquote>")

# ------------------------------------------------------------------ links
def link_status(x: PaymentLink) -> str:
    return "🟢 فعال" if x.status == "active" else "⏸ غیرفعال"


def link_amount(x: PaymentLink) -> str:
    return ton(x.fixed_amount_nano) if x.fixed_amount_nano else "مبلغ آزاد"


def links_text(ls: list[PaymentLink], page: int, pages: int) -> str:
    head = "🔗 <b>لینک‌های دریافت پول</b>"
    if not ls:
        return (head + "\n\nهنوز لینکی نساخته‌اید.\n\n"
                "<blockquote>لینک دریافت را در کانال یا برای پرداخت‌کننده بفرستید؛ او با باز کردن لینک، "
                "نام و آدرس تأییدشدهٔ شما را می‌بیند و پرداخت می‌کند.</blockquote>")
    lines = [head + (f" · صفحهٔ {page + 1} از {pages}" if pages > 1 else ""), ""]
    for x in ls:
        lines.append(f"{link_status(x)} · <b>{e(link_amount(x))}</b> · <code>…{e(x.code[-6:])}</code>")
    lines.append("\nبرای مشاهده و مدیریت، روی لینک بزنید.")
    return "\n".join(lines)


def link_view(x: PaymentLink, url: str, paid_count: int) -> str:
    return ("🔗 <b>جزئیات لینک دریافت</b>\n\n"
            f"<b>وضعیت:</b> {link_status(x)}\n"
            f"<b>مبلغ:</b> {e(link_amount(x))}\n"
            f"<b>آدرس دریافت:</b>\n<code>{e(friendly(x.recipient_address_raw))}</code>\n"
            f"<b>پرداخت‌های موفق:</b> {paid_count}\n"
            f"<b>ساخت:</b> {day(x.created_at)}\n\n"
            f"<b>لینک:</b>\n<code>{e(url)}</code>")


def link_created(url: str, x: PaymentLink) -> str:
    return ("✅ <b>لینک دریافت ساخته شد</b>\n\n"
            f"<b>مبلغ:</b> {e(link_amount(x))}\n"
            f"<b>لینک:</b>\n{e(url)}\n\n"
            "<blockquote>این لینک را منتشر کنید. آدرس دریافت آن ثابت است و تغییر نمی‌کند.</blockquote>")


LINK_DELETE_CONFIRM = ("🗑 <b>حذف لینک؟</b>\n\n"
                       "<blockquote>⚠️ لینک حذف‌شده دیگر کار نمی‌کند و قابل بازگرداندن نیست. تاریخچهٔ پرداخت‌های "
                       "آن حفظ می‌شود. اگر فقط موقتاً نمی‌خواهید پول دریافت کنید، «غیرفعال‌سازی» را بزنید.</blockquote>")

NEED_VERIFIED = ("🔐 <b>کیف پول تأییدشده لازم است</b>\n\n"
                 "برای ساخت لینک دریافت، اول یکی از کیف پول‌های خود را تأیید کنید.")

ASK_LINK_AMOUNT = ("💰 <b>مبلغ لینک</b>\n\n"
                   "مبلغ ثابت را به TON بفرستید (مثلاً <code>2.5</code>)\n"
                   "یا «مبلغ آزاد» را بزنید تا پرداخت‌کننده مبلغ را وارد کند.")

# ------------------------------------------------------------------ paying
def recipient_card(owner: User | None, address_raw: str, verified: bool, fixed_amount: int | None) -> str:
    name = e(owner.display_name) if owner and owner.display_name else "—"
    lines = [
        "💳 <b>پرداخت TON</b>\n",
        f"<b>دریافت‌کننده:</b> {name}",
        f"<b>Telegram ID:</b> <code>{owner.telegram_id if owner else '—'}</code>",
        f"<b>عضو از:</b> {day(owner.registered_at) if owner else '—'}",
        f"<b>آدرس دریافت:</b>\n<code>{e(friendly(address_raw))}</code>",
        "<b>وضعیت آدرس:</b> " + ("✅ کنترل آن توسط دریافت‌کننده اثبات شده" if verified else
                                 "⚠️ تأییدنشده — آدرس را با دریافت‌کننده چک کنید"),
    ]
    if fixed_amount:
        lines.append(f"<b>مبلغ:</b> <code>{format_ton(fixed_amount)}</code> TON")
    lines.append("\n<blockquote>نام دریافت‌کننده انتخابی خود اوست؛ مطمئن شوید همان کسی است که می‌خواهید به او "
                 "پول بدهید.</blockquote>")
    return "\n".join(lines)


ASK_PAY_AMOUNT = "💰 مبلغ را به TON بفرستید (مثلاً <code>2.5</code>) یا /cancel."


def checkout_text(it: Intent, payer_has_verified: bool) -> str:
    comment_note = ("اگر از <b>کیف پول تأییدشدهٔ خودتان</b> پرداخت کنید، Comment لازم نیست."
                    if payer_has_verified else
                    "⚠️ Comment را حتماً وارد کنید؛ بدون آن پرداخت شما «ناشناس» ثبت می‌شود. "
                    "برای پرداخت بدون Comment، اول کیف پول خود را در ربات تأیید کنید.")
    return ("🧾 <b>آمادهٔ پرداخت</b>\n\n"
            f"<b>مبلغ:</b> <code>{format_ton(it.amount_nano)}</code> TON\n"
            f"<b>به آدرس:</b>\n<code>{e(friendly(it.recipient_address_raw))}</code>\n"
            f"<b>Comment:</b> <code>{e(it.comment)}</code>\n"
            f"<b>کد پیگیری:</b> <code>{e(it.tracking_code)}</code>\n"
            f"<b>مهلت:</b> تا {ts(it.expires_at)}\n\n"
            "<b>پرداخت با Money تلگرام:</b> دکمهٔ «💎 پرداخت با Money تلگرام» فرم ارسال را با آدرس و مبلغ آماده "
            "باز می‌کند؛ Comment را دستی بنویسید.\n\n"
            f"<blockquote>{comment_note}\nکارمزد را شبکهٔ TON می‌گیرد، نه ربات. پس از پرداخت، «بررسی وضعیت» "
            "را بزنید.</blockquote>")


def intent_caption(it: Intent) -> str:
    return (f"کد پیگیری: <code>{e(it.tracking_code)}</code>\nمبلغ: <b>{format_ton(it.amount_nano)} TON</b>\n"
            f"به: <code>{e(friendly(it.recipient_address_raw))}</code>\n"
            "اگر Widget نمایش داده نمی‌شود، از دکمه‌های زیر استفاده کنید.")


def manual_pay_text(it: Intent, ton_link: str) -> str:
    return ("📋 <b>پرداخت دستی با هر کیف پول TON</b>\n\n"
            f"<b>آدرس:</b>\n<code>{e(friendly(it.recipient_address_raw))}</code>\n"
            f"<b>مبلغ دقیق:</b> <code>{format_ton(it.amount_nano)}</code> TON\n"
            f"<b>Comment:</b> <code>{e(it.comment)}</code>\n\n"
            f"<b>لینک انتقال:</b>\n<code>{e(ton_link)}</code>\n\n"
            "<blockquote>روی هر مقدار بزنید تا کپی شود. بدون Comment، پرداخت فقط وقتی به نام شما ثبت می‌شود که از "
            "کیف پول تأییدشدهٔ خودتان باشد.</blockquote>")


WIDGET_UNAVAILABLE_PAY = (
    "<blockquote>Widget پرداخت در این چت در دسترس نیست؛ از دکمه‌های زیر استفاده کنید.</blockquote>")

# ------------------------------------------------------------------ history & receipts
def payments_text(lines: list[str], page: int, pages: int) -> str:
    head = "🧾 <b>تاریخچهٔ پرداخت‌ها</b>"
    if not lines:
        return head + "\n\nهنوز پرداختی ندارید."
    return "\n".join([head + (f" · صفحهٔ {page + 1} از {pages}" if pages > 1 else ""), ""] + lines +
                     ["\nبرای رسید کامل، روی پرداخت بزنید."])


def payment_line(it: Intent, *, outgoing: bool, other: str) -> str:
    arrow = "⬆️ پرداخت به" if outgoing else "⬇️ دریافت از"
    return f"{arrow} <b>{e(other)}</b> · <code>{format_ton(it.amount_nano)}</code> TON · {e(label(it.status))}"


def receipt(it: Intent, *, for_recipient: bool, explorer_tx_url: str, payer: User | None) -> str:
    paid = it.status in {s.value for s in PAID}
    head = "🧾 <b>رسید پرداخت</b>" if paid else "ℹ️ <b>وضعیت پرداخت</b>"
    payer_name = it.payer_name_snapshot or (payer.tg_name if payer else None)
    lines = [
        head,
        f"<b>کد پیگیری:</b> <code>{e(it.tracking_code)}</code>",
        f"<b>وضعیت:</b> {e(label(it.status))}",
        "",
        "<b>پرداخت‌کننده</b>",
        f"نام در ربات: <b>{e(payer.display_name) if payer and payer.display_name else '—'}</b>",
        f"نام تلگرام: {e(payer_name) if it.payer_user_id else '—'}",
        f"Telegram ID: <code>{it.payer_user_id or '—'}</code>",
        f"هویت: {IDENTITY.get(it.payer_identity, it.payer_identity)}",
        f"کیف پول فرستنده (از بلاکچین): <code>{e(friendly(it.sender_address_raw, bounceable=False))}</code>",
        "",
        "<b>دریافت‌کننده</b>",
        f"نام در ربات: <b>{e(it.recipient_name_snapshot or '—')}</b>",
        f"آدرس: <code>{e(friendly(it.recipient_address_raw))}</code>",
        "",
        f"<b>مبلغ سفارش:</b> {format_ton(it.amount_nano)} TON",
    ]
    if it.received_nano is not None:
        lines.append(f"<b>مبلغ دریافت‌شده روی بلاکچین:</b> <b>{format_ton(it.received_nano)} TON</b>")
    lines.append(f"<b>زمان ثبت روی بلاکچین:</b> {ts(it.chain_time)}")
    if it.matched_tx_hash:
        url = explorer_tx_url.replace("{hash}", it.matched_tx_hash)  # no str.format on config values
        lines.append(f"<b>tx_hash:</b> <code>{e(it.matched_tx_hash)}</code>")
        lines.append(f'<a href="{e(url)}">مشاهده در Explorer</a>')
    if it.status_reason and not paid:
        lines.append(f"<b>توضیح:</b> {e(it.status_reason)}")
    if not paid:
        lines.append("\n<blockquote>⚠️ این پیام رسید پرداخت موفق نیست.</blockquote>")
    return "\n".join(lines)


def intent_short(it: Intent) -> str:
    return f"{e(it.tracking_code)} · {format_ton(it.amount_nano)} TON · {e(label(it.status))}"


UPDATE_GAVE_UP = "❌ پردازش این درخواست ممکن نشد. لطفاً چند دقیقه بعد دوباره تلاش کنید."

# ------------------------------------------------------------------ help (/help only)
HELP = ("📘 <b>راهنمای TonPay</b>\n\n"
        "<b>TonPay چه می‌کند؟</b>\n"
        "پرداخت TON بین دو نفر را با <b>هویت قابل‌اثبات</b> و <b>رسید قابل رهگیری</b> انجام می‌دهد. "
        "هر طرف نام انتخابی، Telegram ID و آدرس کیف پول طرف مقابل را در رسید می‌بیند.\n\n"
        "<blockquote>🔒 ربات امانت‌دار نیست: پولی دریافت یا نگهداری نمی‌کند، به کیف پول شما دسترسی ندارد و "
        "کارمزدی نمی‌گیرد. تنها هزینه، کارمزد شبکهٔ TON است که شبکه می‌گیرد. هر تراکنش روی بلاکچین عمومی "
        "ثبت و قابل رهگیری است.</blockquote>\n\n"
        "<b>💎 تفاوت کیف پول‌ها</b>\n"
        "• <b>Money تلگرام (نمایش موجودی به GRAM)</b>: کیف پول TON داخل خود تلگرام (منوی کناری ← Money). "
        "آدرس آن مال خود شماست و <b>قابل تأیید است</b>.\n"
        "• <b>Tonkeeper، MyTonWallet و…</b>: کیف پول‌های مستقل TON؛ <b>قابل تأیید هستند</b>.\n"
        "• <b>@wallet و کیف پول صرافی‌ها</b>: امانی هستند؛ پول از آدرس مشترک ارسال می‌شود، پس "
        "<b>قابل تأیید نیستند</b> و پرداخت از آن‌ها «ناشناس» ثبت می‌شود.\n"
        "• <b>TON</b> نام شبکه و ارز است؛ GRAM همان TON است که Money تلگرام نشان می‌دهد.\n\n"
        "<b>✅ تأیید کیف پول</b>\n"
        # The RLM before /wallets below keeps it positioned correctly in the RTL help text.
        "۱. ‏/wallets ← «افزودن کیف پول» ← آدرس را بفرستید.\n"  # nosec B613
        "۲. «تأیید با پرداخت آزمایشی» ← مبلغ یکتای کوچک (حدود 0.1 TON) را <b>از همان کیف پول به آدرس خودش</b> "
        "بفرستید. پول به خودتان برمی‌گردد و فقط کارمزد شبکه کم می‌شود.\n"
        "۳. «بررسی پرداخت آزمایشی» را بزنید.\n"
        "<blockquote>چرا امن است؟ فقط صاحب کیف پول می‌تواند از آن پول بفرستد؛ پس ارسال آن مبلغ یکتا ثابت "
        "می‌کند کیف پول مال شماست.</blockquote>\n\n"
        "<b>⬇️ دریافت پول</b>\n"
        "کیف پول را تأیید کنید ← /links ← «ساخت لینک دریافت» ← لینک را منتشر کنید. "
        "پس از هر پرداخت، رسید با نام پرداخت‌کننده برایتان می‌آید.\n\n"
        "<b>⬆️ پرداخت</b>\n"
        "لینک دریافت‌کننده را باز کنید ← نام و آدرس را بررسی کنید ← «💎 پرداخت با Money تلگرام». "
        "اگر از کیف پول تأییدشدهٔ خود بپردازید، Comment لازم نیست؛ در غیر این صورت Comment را دقیق بنویسید.\n\n"
        "<b>⛔️ کارهایی که نباید کرد</b>\n"
        "• Seed یا کلید خصوصی را برای هیچ‌کس نفرستید؛ ربات هرگز آن را نمی‌خواهد.\n"
        "• به آدرسی جز آدرس نمایش‌داده‌شده پول نفرستید.\n"
        "• با نام جعلی فعالیت نکنید؛ حساب‌های مشکوک برای همیشه مسدود می‌شوند.\n\n"
        "<b>دستورها</b>\n"
        "/start منوی اصلی · /wallets کیف پول‌ها · /links لینک‌های دریافت\n"
        "/payments تاریخچه · /signin تغییر نام · /status <i>کد</i> وضعیت پرداخت · /cancel لغو")
