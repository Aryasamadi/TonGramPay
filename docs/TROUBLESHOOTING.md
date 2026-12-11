# رفع خطا

| نشانه | علت محتمل | راه‌حل |
|---|---|---|
| Container `bot` با `ConfigError` بالا نمی‌آید | مقدار ناقص در `.env` | پیام خطا دقیقاً متغیر مشکل‌دار را نام می‌برد |
| `BOT_TOKEN id does not match getMe` | Token اشتباه | Token را از BotFather دوباره کپی کنید |
| Webhook کار نمی‌کند | DNS، پورت 443 یا گواهی | `docker compose logs caddy`؛ `getWebhookInfo` → `last_error_message` |
| `401` در Log Proxy | `WEBHOOK_SECRET` تغییر کرده ولی Webhook دوباره تنظیم نشده است | `./scripts/start.sh` (ربات هنگام راه‌اندازی Webhook را دوباره تنظیم می‌کند) |
| Widget دکمهٔ پرداخت ندارد | `TelegramWidget.wallet` مقدار null دارد (دستگاه یا کشور بدون کیف پول، نسخهٔ قدیمی) | از دکمه‌های زیر پیام (Tonkeeper یا دستی) استفاده کنید |
| `INPUT_MEDIA_WIDGET_TOO_LARGE` | تغییر HTML ویجت | تست `test_size_limits` را اجرا کنید (حد ۴۰۹۶ بایت فشرده) |
| Widget عبارت «TIMEOUT» نشان می‌دهد | ربات ظرف ۱۵ ثانیه پاسخ نداده (DB یا شبکه کند است) | پرداخت ممکن است انجام شده باشد. کاربر نباید دوباره پرداخت کند؛ Scanner آن را پیدا می‌کند |
| پرداخت در `submitted` یا `pending_verification` مانده است | Provider کند یا قطع است، یا تراکنش هنوز نهایی نشده | پنل ⚙️ → صف Retry؛ 🔌 → آزمایش اتصال؛ 🔁 بررسی مجدد |
| `providers unavailable` | Token نامعتبر (401) یا Rate Limit | پنل 🔌 → Token؛ RPS را کم کنید؛ Provider جایگزین اضافه کنید |
| `manual_review` با علت `comment_only` | پرداخت خارج از Widget یا گم‌شدن `sent_transaction` | تراکنش را در Explorer بررسی کنید و سپس ✅ تأیید یا ❌ رد کنید |
| تأیید کیف پول: «wallet is not deployed» | کیف پول هنوز هیچ تراکنش خروجی نداشته است | یک انتقال کوچک از همان کیف پول انجام دهید و دوباره امضا کنید |
| تأیید کیف پول: «active wallet code differs» | کد کیف پول با StateInit فرق دارد | این حالت پشتیبانی نمی‌شود؛ آدرس را دستی (تأییدنشده) ثبت کنید |
| رسید به دریافت‌کننده نرسید | ربات را بلاک کرده یا Start نکرده است | پنل ⚙️ → 📨 اعلان ناموفق؛ از کاربر بخواهید `/start` بزند |
| Worker در پنل قرمز است | Container Worker متوقف است | `docker compose ps`، `./scripts/logs.sh worker` |
| `migration … checksum mismatch` | فایل Migration قبلی ویرایش شده است | هرگز فایل اعمال‌شده را ویرایش نکنید؛ تغییر را در Migration جدید بنویسید |
| `backup … authentication failed` | Passphrase اشتباه یا فایل خراب | `python -m tonpay backup verify FILE` |
