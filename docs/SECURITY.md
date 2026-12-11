# امنیت

## اصول
- **بدون نگهداری دارایی:** ربات کلید خصوصی ندارد، Seed نمی‌گیرد و تراکنشی امضا نمی‌کند. پرداخت مستقیم از کیف پول کاربر به آدرس ثابت دریافت‌کننده انجام می‌شود.
- **Fail-closed:** نبود هر فیلد لازم در دادهٔ Provider به «دادهٔ ناکافی» تبدیل می‌شود، و «دادهٔ ناکافی» هرگز به تأیید نمی‌رسد.
- **دفاع لایه‌ای:** قواعد Python (State Machine) به‌علاوهٔ Constraintهای PostgreSQL (بدون tx تأیید ممکن نیست؛ کلیدهای یکتا).

## کنترل‌ها در برابر تهدیدها
| تهدید | کنترل |
|---|---|
| جعل Update یا Webhook | Header `X-Telegram-Bot-Api-Secret-Token` با مقایسهٔ زمان‌ثابت؛ محدودیت ۱ مگابایت برای Body؛ HTTPS |
| جعل هویت در Widget | فقط `from.id` احرازشده توسط تلگرام استفاده می‌شود؛ `data` ورودی نامعتبر فرض و با رکورد سمت سرور مقایسه می‌شود |
| جعل Comment به‌عنوان هویت | Comment فقط کلید جستجوست؛ پرداخت فقط-Comment «اثبات‌نشده» است و به‌صورت پیش‌فرض به بررسی دستی می‌رود |
| استفاده از کد پیگیری فرد دیگر | کد فقط برای مقصد همان سفارش معتبر است؛ پرداخت به مقصد دیگر Anonymous و هشدار مدیر |
| Query یا Update تکراری | `webhook_events.update_id`، `sent_reports.msg_hash` و `notifications(intent,kind,user)` همه UNIQUE |
| پرداخت تکراری | Duplicate فرزند؛ `matched_tx_hash` و `transactions.tx_hash` یکتا؛ سفارش دوباره تأیید نمی‌شود |
| Race Condition | `SELECT … FOR UPDATE` روی intent؛ CAS برای رزرو تلاش؛ `SKIP LOCKED` برای Jobها؛ Unique Index جزئی برای intent باز |
| Replay در signData | challenge یکبارمصرف + TTL + کنترل timestamp + domain `bot<ID>` + مصرف اتمیک |
| کلید جعلی در signData | کلید فقط از Getter روی زنجیره (پس از بررسی StateInit و کد فعال)؛ کلید ارسالی فقط در صورت برابری پذیرفته می‌شود |
| Wallet Card | هرگز استفاده نمی‌شود |
| تأخیر یا قطع Provider | Retry، Backoff و Failover؛ Circuit Breaker؛ عدم انقضا بدون چک زنجیره؛ Quorum اختیاری |
| تراکنش نهایی‌نشده | فقط با `mc_block_seqno` و `emulated=false`؛ Cursor از روی تراکنش نهایی‌نشده عبور نمی‌کند |
| Restart یا Crash | همهٔ وضعیت‌ها در DB هستند؛ Lease برای Jobها؛ Cursor برای هر تراکنش |
| نشت Token | AES-256-GCM با AAD وابسته به نام Provider؛ Master Key فقط در env؛ حذف پیام Token از چت؛ Hint ماسک‌شده؛ فیلتر Redaction در Log (Bot Token داخل URL، Header، Secretهای ثبت‌شده) |
| نشت Backup | AES-256-GCM با کلید scrypt از Passphrase؛ تشخیص Truncation و دست‌کاری؛ فایل با مجوز 600 |
| سوءاستفادهٔ مدیر | فهرست مدیران فقط از env؛ Audit فقط-افزودنی (Trigger)؛ تأیید دستی فقط با tx ثبت‌شده؛ تعیین وضعیت از مبلغ واقعی |
| Spam و Flood | Rate Limit برای هر کاربر (پیام و ساخت intent)؛ حداکثر intent باز برای هر کاربر؛ محدودیت ۵ درخواست در ۵ ثانیهٔ خود تلگرام برای Widget |
| CSV Injection | پیشوند `'` برای مقادیر شروع‌شده با `= + - @` |
| Container | non-root، read-only، `cap_drop: ALL`، `no-new-privileges`؛ DB بدون پورت Publish‌شده |
| زنجیرهٔ تأمین | نسخه‌های Pin‌شده، pip-audit، Dependency Review و Dependabot |

## یافته‌ای که در طول ساخت با تست پیدا و رفع شد
- Regex حذف Bot Token در حالتی که Token داخل URL (`/bot123:ABC/`) بود، کار نمی‌کرد (به‌دلیل `\b`). این مشکل اصلاح شد و تست آن اضافه شد.

## موارد باقی‌مانده (توصیه‌ها)
- برای هر انتشار، تست دستی دستگاه‌ها ([MAINNET_TESTING.md](MAINNET_TESTING.md)) را انجام دهید.
- `requirements.txt` را با `pip-compile --generate-hashes` قفل کنید (Hashها در این محیط قابل تولید نبودند).
- پورت‌های غیرضروری VPS را با UFW ببندید (فقط 22، 80 و 443). برای SSH ورود با کلید را اجباری کنید.
- Backupها را رمزنگاری‌شده به مکان دوم منتقل کنید (rclone یا S3).
- نقش «مدیر فقط‌خواندنی» پیاده‌سازی نشده است؛ همهٔ مدیران دسترسی کامل دارند و همهٔ عملیات حساس Audit می‌شود.
