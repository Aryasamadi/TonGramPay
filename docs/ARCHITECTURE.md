# معماری و انتخاب فناوری

## ۱. تصمیم زبان: Python (نه Rust) — با دلیل فنی

ترجیح شما Rust بود، به شرطی که پیاده‌سازی کامل، قابل نگهداری و سازگار با مستندات رسمی ممکن باشد. بررسی شد:

| معیار | Rust | Python (انتخاب‌شده) |
|---|---|---|
| پشتیبانی Bot API 10.5 (Widget) | کتابخانه‌های تلگرام Rust هنوز `sendWidget`/`widget_query` را ندارند؛ باید HTTP خام نوشت | همان HTTP خام؛ با httpx ساده و یکنواخت |
| ابزار TON (Cell/BoC، StateInit، signData) | `tonlib-rs` و … موجودند ولی پوشش و نگهداری محدودتری دارند | پیاده‌سازی کوچک و قابل‌ممیزی داخل پروژه + تست با بردارهای رسمی docs.ton.org |
| آزمودن واقعی در این محیط ساخت | **کامپایلر Rust در دسترس نبود**؛ تحویل کد مالیِ کامپایل‌نشده و تست‌نشده خلاف قوانین پروژه است | تمام 106 تست واقعاً اجرا شدند |
| مصرف RAM در مقیاس ۱۰۰ تا ۱۰۰۰ کاربر روزانه | کمتر | حدود 60 تا 90 مگابایت برای هر پروسه (Bot و Worker) — برای یک VPS یک‌گیگابایتی کاملاً کافی است |
| همزمانی | Tokio | asyncio؛ گلوگاه واقعی Rate Limit تلگرام و Providerهاست، نه CPU |

**نتیجه:** گلوگاه سیستم I/O است (Bot API، Providerهای TON و PostgreSQL)، نه CPU. صحت مالی نیز از Constraintهای
پایگاه داده، تراکنش‌های اتمیک و قواعد تأیید قطعی می‌آید، نه از زبان. چون Rust قابل آزمودن نبود، Python با
asyncio انتخاب شد. معماری تک‌زبانه است و Rust در صورت نیاز آینده (مثلاً Indexer اختصاصی) می‌تواند به‌عنوان
سرویس جدا اضافه شود.

**چرا aiogram استفاده نشد؟** پشتیبانی aiogram 3 از متدهای Widget در Bot API 10.5 در زمان ساخت قابل تأیید نبود.
طبق دستور شما («در صورت نبود پشتیبانی، درخواست مستقیم HTTP»)، همهٔ متدها با یک کلاینت HTTPS سبک و یکنواخت
(`src/tonpay/telegram/client.py`) فراخوانی می‌شوند. این کار یک وابستگی بزرگ را حذف و مسیر اعتبارسنجی را یکسان می‌کند.

> نکتهٔ نسخه: مستند TON نوشته Widgetها به «Bot API 10.4 یا بالاتر» نیاز دارند؛ Changelog رسمی تلگرام اضافه‌شدن
> `sendWidget`، `WidgetQuery`، `answerWidgetQuery` و `editMessageWidgetData` را در **Bot API 10.5** ثبت کرده است.
> این پروژه بر اساس نسخهٔ 10.5 ساخته شده است.

## ۲. اجزا

```
 کانال ──(لینک t.me/BOT?start=PAY_xxx)──► چت خصوصی کاربر ◄──► Telegram (Widget + Telegram Money)
                                                   │ widget_query / پیام / callback
                                                   ▼  HTTPS Webhook (Secret Token)
                                     ┌──────── Bot Server (aiohttp) ────────┐
                                     │ Handlers · Admin Panel · signData     │
                                     │ PaymentEngine (ثبت intent/report)    │
                                     └──────────────┬────────────────────────┘
                                                    │ تراکنش اتمیک
                                              ┌─────▼─────┐
                                              │ PostgreSQL│ jobs · cursors · notifications · audit
                                              └─────▲─────┘
                                     ┌──────────────┴──────────────┐
                                     │ Monitor Worker               │
                                     │ ├ verify_report jobs (lease) │──► Toncenter v3 (اصلی، دارای finality)
                                     │ ├ match_tx jobs (بازخوانی)    │
                                     │ ├ account scanner (cursor)   │──► TonAPI v2 (کمکی / quorum)
                                     │ ├ expiry sweeper (با چک زنجیره)│
                                     │ ├ notifier (رسید دوطرفه)      │──► Bot API
                                     │ └ heartbeat / provider reload│
                                     └──────────────────────────────┘
```

| جزء | فایل | وظیفه |
|---|---|---|
| Telegram Bot | `bot/handlers.py` | دستورات، گفتگوها، callbackها، widget_query |
| Telegram Widgets | `telegram/widgets.py` | HTML ویجت پرداخت و امضا (کمتر از 4 KB فشرده) |
| Bot Server | `app.py`, `webhook.py` | Webhook با Secret Token؛ حالت Polling برای محیط بدون HTTPS |
| PostgreSQL | `migrations/`, `store/pg.py` | منبع حقیقت؛ Constraintها از خطای مالی جلوگیری می‌کنند |
| Monitor Worker | `worker.py` | تأیید، اسکن، انقضا، اعلان |
| TON Blockchain API | `ton/providers/*` | Toncenter v3، TonAPI v2، Pool با Failover |
| رویداد و خطا | `logging_setup.py`, `services/syslog.py` | Log ساخت‌یافته JSON با حذف Secret؛ رویدادهای هشدار در DB |
| تنظیمات و Tokenها | `config.py`, `security/crypto.py`, `ton/providers/registry.py` | Env، رمزنگاری AES-GCM |

## ۳. چرا دو پروسه؟
- **Bot** باید به هر `widget_query` ظرف ۱۵ ثانیه پاسخ دهد؛ پس کار کند (بررسی بلاکچین) در آن انجام نمی‌شود.
  `sent_transaction` فقط **ذخیره** می‌شود و یک Job پایدار می‌سازد؛ بلافاصله `pending` برگردانده می‌شود.
- **Worker** کارهای کند و قابل‌تکرار را انجام می‌دهد. Jobها Lease دارند؛ اگر Worker وسط کار Crash کند، Job پس
  از پایان Lease دوباره برداشته می‌شود. هیچ رویدادی گم نمی‌شود.
- اجرای چند Worker همزمان امن است: `FOR UPDATE SKIP LOCKED` و Unique Index روی Jobهای فعال.

## ۴. منابع حقیقت و ترتیب اعتماد
1. **تراکنش نهایی‌شدهٔ گیرنده روی بلاکچین** (`mc_block_seqno` دارد و `emulated=false`): تنها مبنای اعتبار پرداخت.
2. `from.id` در `widget_query`: تلگرام آن را احراز می‌کند و جعل‌شدنی نیست؛ مبنای اتصال هویت.
3. `sent_transaction.wallet` و `msg_hash`: فقط برای **یافتن** تراکنش. همیشه با زنجیره تطبیق داده می‌شوند.
4. Wallet Card و موجودی Cache‌شده: هرگز مدرک نیستند و استفاده نمی‌شوند.
5. Comment: فقط کلید جستجو (کد پیگیری یکتا و یکبارمصرف)، **نه مدرک هویت**.

## ۵. مقیاس
برای ۱۰۰ تا ۱۰۰۰ کاربر روزانه: یک VPS با ۱ vCPU و ۱ تا ۲ گیگابایت RAM. Polling فقط روی حساب‌هایی انجام می‌شود که
intent باز دارند (هر ۱۵ ثانیه) و بقیه با فاصلهٔ ۵ برابر. Token Bucket برای هر Provider، Circuit Breaker پس از ۵
خطای پیاپی و Retry با Backoff و Jitter دارد. برای مقیاس بزرگ‌تر می‌توانید Toncenter Streaming یا SSE را جایگزین
Polling کنید (اکنون پیاده‌سازی نشده است).
