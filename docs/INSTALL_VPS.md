# نصب روی VPS لینوکس، Webhook/HTTPS، مهاجرت و بازیابی

## پیش‌نیاز
- Ubuntu 22.04/24.04 یا Debian 12، حداقل ۱ vCPU و ۱ گیگابایت RAM (۲ گیگابایت پیشنهادی) و ۱۰ گیگابایت دیسک.
- Docker Engine و Docker Compose v2: `curl -fsSL https://get.docker.com | sh`
- برای Webhook: دامنه‌ای که رکورد A آن به IP سرور اشاره کند، و باز بودن پورت‌های 80 و 443.
- از @BotFather: Bot Token. Telegram ID مدیران (مثلاً از @userinfobot).
- (پیشنهادی) API Key از Toncenter (بدون کلید حدود ۱ درخواست در ثانیه مجاز است).

## نصب
```bash
sudo mkdir -p /opt/tonpay-bot && sudo chown $USER /opt/tonpay-bot
cd /opt/tonpay-bot && unzip ~/tonpay-bot-1.0.3.zip
./scripts/install.sh
```
`install.sh` موارد زیر را انجام می‌دهد:
- `.env` را با `MASTER_KEY`، `WEBHOOK_SECRET`، `POSTGRES_PASSWORD` و `BACKUP_PASSPHRASE` تصادفی و مجوز 600 می‌سازد.
- Bot Token را به‌صورت مخفی می‌پرسد.
- Image را می‌سازد.
- Migrationها را اجرا و سرویس‌ها را راه‌اندازی می‌کند.

**فوراً** `MASTER_KEY` و `BACKUP_PASSPHRASE` را در یک Password Manager خارج از سرور ذخیره کنید.

## Webhook و HTTPS
- با تنظیم `PUBLIC_DOMAIN` و `BOT_MODE=webhook`، Profile `https` فعال می‌شود و Caddy به‌طور خودکار گواهی Let's Encrypt می‌گیرد.
  فقط مسیر `/telegram/webhook` بیرون باز است و بقیهٔ مسیرها پاسخ 404 می‌دهند.
- ربات هنگام راه‌اندازی `setWebhook` را با `secret_token` و `allowed_updates=[message, callback_query, widget_query,
  shared_widget_query, my_chat_member]` تنظیم می‌کند. هر درخواست بدون Header درستِ `X-Telegram-Bot-Api-Secret-Token`
  با پاسخ 401 رد می‌شود.
- اگر Reverse Proxy دیگری (مثل Nginx) دارید، Caddy را اجرا نکنید و `https://domain/telegram/webhook` را به
  `127.0.0.1:8080` پراکسی کنید.
- بدون دامنه از `BOT_MODE=polling` استفاده کنید (هیچ پورت ورودی لازم نیست).
- بررسی: `curl -s https://api.telegram.org/bot<TOKEN>/getWebhookInfo` (این دستور را در تاریخچهٔ Shell نگه ندارید).

## عملیات روزمره
| کار | دستور |
|---|---|
| شروع/به‌روزرسانی | `./scripts/start.sh` |
| توقف | `./scripts/stop.sh` |
| Log | `./scripts/logs.sh` |
| وضعیت و Health | `docker compose ps` |
| Migration دستی | `./scripts/migrate.sh` (یا `--check`) |
| Backup | `./scripts/backup.sh` (cron روزانه، ۳۰ نسخهٔ آخر نگه داشته می‌شود) |
| به‌روزرسانی نسخه | `./scripts/update.sh` (ابتدا Backup می‌گیرد) |

Restart Policy `unless-stopped` است، Log Rotation با json-file تنظیم شده (حداکثر ۲۰ مگابایت × ۵ فایل)، Containerها
read-only و بدون Capability اجرا می‌شوند و کاربر داخل آن‌ها non-root (UID 10001) است.

## مهاجرت به VPS جدید
1. روی سرور قدیم: `./scripts/backup.sh`. سپس فایل `backups/tonpay-*.dump.enc` و `.env` را با روشی امن (مثلاً `scp`) منتقل کنید.
2. روی سرور جدید: Docker را نصب کنید، Release را Unzip کنید، `.env` را با مجوز 600 کپی کنید و `mkdir backups` بزنید.
3. `docker compose up -d db` و سپس `./scripts/restore.sh backups/<file>`.
4. DNS دامنه را به IP جدید تغییر دهید. اگر از Webhook استفاده می‌کنید، `./scripts/start.sh` آدرس Webhook را دوباره تنظیم می‌کند.
5. **سرور قدیم را خاموش کنید** (`./scripts/stop.sh`). دو Bot با یک Token نباید همزمان فعال باشند.
6. Worker از Cursorهای ذخیره‌شده ادامه می‌دهد و پرداخت‌هایی که در مدت جابه‌جایی انجام شده‌اند پیدا می‌شوند.

## تغییر Bot Token
1. از @BotFather با `/revoke` Token جدید بگیرید.
2. مقدار `BOT_TOKEN` را در `.env` عوض کنید و `./scripts/start.sh` را اجرا کنید.
3. Domain امضای signData برابر `bot<BOT_ID>` است. اگر ربات دیگری بسازید (BOT_ID جدید)، کیف پول‌های قبلاً تأییدشده
   معتبر می‌مانند، اما challengeهای باز باطل می‌شوند.

## تغییر API Provider
از پنل: 🔌 → افزودن یا تغییر Token → 🧪 آزمایش → ⭐ اصلی. Token قبلی بلافاصله جایگزین و رمزنگاری می‌شود.
متغیرهای `TONCENTER_API_KEY` و `TONAPI_API_KEY` فقط در **اولین** راه‌اندازی جدول را پر می‌کنند.

## چرخش Master Key
1. `.env`: مقدار فعلی را در `MASTER_KEYS_OLD=k1=<old>` بگذارید و `MASTER_KEY=<new>` و `MASTER_KEY_ID=k2` را تنظیم کنید.
2. `docker compose run --rm --no-deps bot rotate-master-key` و بعد `./scripts/start.sh`.
3. `MASTER_KEYS_OLD` را پاک کنید.

## بازیابی پس از خرابی
| وضعیت | اقدام |
|---|---|
| Container از کار افتاد | Restart خودکار. Jobها Lease دارند و دوباره اجرا می‌شوند. |
| Provider قطع است | Job با Backoff تکرار می‌شود؛ پنل ⚙️ و 🔌 وضعیت را نشان می‌دهند. Provider جایگزین اضافه کنید. |
| دیسک یا سرور از دست رفت | سرور جدید → Restore آخرین Backup (بخش مهاجرت). داده‌های پس از Backup: Worker حساب‌ها را از Cursor بازیابی‌شده دوباره اسکن می‌کند و تراکنش‌های روی زنجیره دوباره کشف می‌شوند؛ `sent_reports`ی که پس از Backup رسیده‌اند از دست رفته‌اند، پس آن پرداخت‌ها به‌صورت «فقط Comment / اثبات‌نشده» به بررسی دستی می‌روند. |
| Master Key از دست رفت | Tokenهای Provider غیرقابل خواندن می‌شوند. Token جدید را از پنل وارد کنید. سایر داده‌ها سالم‌اند. |
| BACKUP_PASSPHRASE از دست رفت | Backupهای قبلی غیرقابل بازیابی‌اند. فوراً Passphrase جدید بگذارید و Backup تازه بگیرید. |
