# پایگاه داده (PostgreSQL 16)

Migrationها در `migrations/NNNN_*.sql` نسخه‌بندی شده‌اند و با `python -m tonpay migrate` اعمال می‌شوند. اجرای آن‌ها
Advisory Lock دارد، Checksum هر فایل ثبت می‌شود و تغییر فایلی که قبلاً اعمال شده با خطا متوقف می‌شود. سرویس `migrate`
در Compose پیش از Bot و Worker اجرا می‌شود و در CI با `migrate --check` بررسی می‌شود.

| جدول | نقش | Constraintهای کلیدی |
|---|---|---|
| `users` | Telegram ID (کلید پایدار)، username، first_name، نام نمایشی، تاریخ و وضعیت | PK روی telegram_id؛ نام ۱ تا ۳۲ نویسه |
| `wallets` | کیف پول‌های کاربر | `UNIQUE(user_id,address_raw)`؛ وضعیت verified فقط با sign_data و public_key؛ حداکثر یک پیش‌فرض |
| `wallet_observations` | کیف پول‌هایی که تلگرام در `sent_transaction` گزارش کرده | فقط مشاهده، نه اثبات |
| `sign_challenges` | challengeهای یکبارمصرف | مصرف اتمیک (`used_at IS NULL AND expires_at > now`) |
| `payment_links` | لینک‌ها و Snapshot آدرس ثابت | `code UNIQUE` |
| `payment_intents` | پرداخت‌ها (همچنین anonymous و duplicate) | `tracking_code`، `comment` و `matched_tx_hash` UNIQUE؛ CHECK وضعیت‌ها؛ CHECK «بدون tx تأیید ممکن نیست»؛ یک intent باز برای هر لینک و پرداخت‌کننده؛ شبکه فقط `-239`؛ دارایی فقط `TON` |
| `payment_events` | زمان‌بندی تغییر وضعیت‌ها | فقط افزودنی |
| `sent_reports` | گزارش‌های `sent_transaction` | `msg_hash UNIQUE` (هش پیام خارجی) |
| `transactions` | شواهد زنجیره (تراکنش گیرنده) | `tx_hash` PK، `UNIQUE(account,lt)` |
| `account_cursors` | آخرین `lt` و زمان اسکن هر حساب | برای ادامهٔ کار پس از Restart |
| `jobs` | صف کار پایدار با Lease | Unique برای Job فعال `(kind,ref)` |
| `notifications` | صف رسید و اعلان | `UNIQUE(intent,kind,user)` برای جلوگیری از ارسال تکراری |
| `providers` | Providerهای TON | Token فقط به‌صورت رمزشده (`api_key_enc`) و Hint ماسک‌شده؛ URL فقط https |
| `admin_users` | جدول ثبت مدیران (منبع حقیقت دسترسی، `ADMIN_IDS` در env است) | — |
| `audit_logs` | عملیات حساس | **Trigger: فقط افزودنی** (UPDATE/DELETE رد می‌شود) |
| `webhook_events` | Idempotency آپدیت‌های تلگرام | `update_id` PK |
| `system_settings` | Heartbeat Worker، نسخهٔ Providerها | — |
| `system_events` | هشدارها و خطاهای Log (پس از حذف Secret) | — |
| `reconciliation_logs` | سابقهٔ تطبیق، خطاهای Provider و تعارض‌ها | — |

## سیاست نگهداری و دسترسی
- **داده‌های مالی** (`payment_intents`، `transactions`، `sent_reports`، `payment_events`، `audit_logs`) حذف نمی‌شوند.
- **داده‌های عملیاتی** با `SELECT tonpay_purge_operational(90);` پاکسازی می‌شوند: `webhook_events` موفق، `system_events`،
  Jobهای تمام‌شده، challengeهای منقضی و stateهای گفتگو. می‌توانید آن را با cron اجرا کنید:
  `docker compose exec db psql -U tonpay -c "SELECT tonpay_purge_operational(90)"`.
- محتوای پیام‌های کاربران ذخیره نمی‌شود؛ فقط متادیتای آپدیت (نوع و شناسه).
- پایگاه داده فقط در شبکهٔ داخلی Docker در دسترس است (پورت آن Publish نشده). Backupها رمزنگاری می‌شوند.
- داده‌های شخصی: Telegram ID، username، نام و آدرس‌های کیف پول. آدرس‌ها ذاتاً روی بلاکچین عمومی‌اند.
