# TonPay Bot — ربات تلگرامی شناسایی و تأیید پرداخت‌های TON

ربات تلگرامی مستقل برای ثبت کاربران، مدیریت کیف پول‌ها، ساخت لینک پرداخت با **آدرس ثابت دریافت‌کننده**،
پرداخت از طریق **Telegram Widgets** (کیف پول داخلی تلگرام / Telegram Money)، **تأیید مستقل روی بلاکچین TON** و
صدور رسید دوطرفه — به‌همراه پنل مدیریت کامل داخل خود تلگرام.

> ربات هرگز کلید خصوصی یا عبارت بازیابی نمی‌گیرد، پول کسی را نگه نمی‌دارد و هیچ تراکنشی امضا یا ارسال نمی‌کند.
> منبع نهایی تأیید هر پرداخت، تراکنش نهایی‌شده روی بلاکچین است؛ نه پاسخ کیف پول و نه پیام تلگرام.

## ویژگی‌های اصلی
- پرداخت با Widget در چت خصوصی (Bot API 10.5: `sendWidget`، `widget_query`، `answerWidgetQuery`، `editMessageWidgetData`)
- اتصال **اثبات‌شده** Telegram ID ↔ کیف پول فرستنده فقط برای پرداخت‌هایی که `sent_transaction` آن از تلگرام رسیده و
  زنجیرهٔ `msg_hash → تراکنش فرستنده → پیام خروجی → تراکنش گیرنده` روی بلاکچین تطبیق داده شده است
- تأیید کنترل کیف پول با `signData` و challenge یکبارمصرف (domain، timestamp، StateInit، کلید عمومی روی زنجیره)
- روش جایگزین Tonkeeper / `ton://transfer` با Comment؛ هویت تلگرامی این روش «اثبات‌نشده» ثبت می‌شود
- State Machine کامل: Created، Awaiting Payment، Submitted، Pending Verification، Confirmed، Underpaid، Overpaid،
  Duplicate، Failed، Bounced، Expired، Anonymous، Manual Review
- Worker پایدار با صف کار در PostgreSQL، Retry با Backoff، Failover بین Providerها، Reconciliation و Cursor
- Token سرویس‌ها با AES-256-GCM و Master Key محیطی رمز می‌شوند؛ Audit Log فقط-افزودنی
- Docker Compose، نصب یک‌مرحله‌ای، Backup رمزنگاری‌شده، Restore و راهنمای مهاجرت VPS
- GitHub Actions: Lint، تست واحد/سناریو، تست با PostgreSQL واقعی، بررسی آسیب‌پذیری، ساخت Image و ZIP

## شروع سریع (VPS لینوکس)
```bash
unzip tonpay-bot-1.0.8.zip && cd tonpay-bot
./scripts/install.sh        # .env را با Secretهای تصادفی می‌سازد و سرویس‌ها را بالا می‌آورد
./scripts/logs.sh           # مشاهدهٔ Log
```
جزئیات: [docs/INSTALL_VPS.md](docs/INSTALL_VPS.md)

## مستندات
| فایل | موضوع |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | معماری، انتخاب زبان (Rust یا Python) و دلیل آن |
| [docs/PAYMENT_FLOW.md](docs/PAYMENT_FLOW.md) | جریان پرداخت، قالب Queryها، قواعد تأیید، State Machine |
| [docs/DATABASE.md](docs/DATABASE.md) | جداول، Constraintها، سیاست نگهداری داده |
| [docs/ADMIN_PANEL.md](docs/ADMIN_PANEL.md) | راهنمای پنل مدیریت |
| [docs/INSTALL_VPS.md](docs/INSTALL_VPS.md) | نصب، Webhook/HTTPS، مهاجرت، تغییر Token، بازیابی |
| [docs/GITHUB_ACTIONS.md](docs/GITHUB_ACTIONS.md) | راه‌اندازی CI و Secrets |
| [docs/MAINNET_TESTING.md](docs/MAINNET_TESTING.md) | آزمایش واقعی Mainnet با مبلغ بسیار کم |
| [docs/SECURITY.md](docs/SECURITY.md) | مدل تهدید و کنترل‌های امنیتی |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | رفع خطا |
| [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md) | محدودیت‌های شناخته‌شده |
| [docs/TEST_REPORT.md](docs/TEST_REPORT.md) | گزارش شفاف تست‌ها |
| [docs/USDT_ROADMAP.md](docs/USDT_ROADMAP.md) | طرح مرحلهٔ بعد: USDT روی TON |
| [docs/SOURCES.md](docs/SOURCES.md) | مستندات رسمی بررسی‌شده |

## ساختار پروژه
```
tonpay-bot/
├── src/tonpay/
│   ├── ton/            # آدرس، Cell/BoC، Comment، StateInit، signData، Providerها (Toncenter v3, TonAPI v2)
│   ├── payments/       # State Machine، قواعد تأیید (pure)، تصمیم‌گیری، موتور پرداخت
│   ├── store/          # PostgreSQL (asyncpg) + نسخهٔ حافظه‌ای برای تست
│   ├── telegram/       # کلاینت مستقیم Bot API و HTML ویجت‌ها
│   ├── bot/            # Handlerها، متن‌ها، پنل مدیریت
│   ├── services/       # تأیید کیف پول، ارسال رسید، ثبت رویداد
│   ├── tools/          # Backup رمزنگاری‌شده، چرخش کلید، ابزار تأیید زنده
│   ├── worker.py       # Monitor Worker
│   └── app.py          # راه‌اندازی Bot (Webhook/Polling) و Worker
├── migrations/         # Migrationهای SQL نسخه‌بندی‌شده
├── tests/              # 106 تست (+26 تست تکراری روی PostgreSQL در CI)
├── scripts/            # install/start/stop/backup/restore/update/release
├── deploy/Caddyfile    # HTTPS خودکار
├── .github/workflows/  # CI، Release، تست زنده Provider، تأیید دستی Mainnet
├── Dockerfile, docker-compose.yml, .env.example
└── docs/
```

## دستورات CLI
```
python -m tonpay bot | worker | migrate [--check] | healthcheck bot|worker
python -m tonpay backup create | restore FILE | verify FILE
python -m tonpay gen-secrets | rotate-master-key
python -m tonpay provider-smoke --account ADDR          # فقط خواندنی، داده واقعی
python -m tonpay verify-tx --msg-hash .. --wallet .. --recipient .. --amount-nano .. --comment ..
```
