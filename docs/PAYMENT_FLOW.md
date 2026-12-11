# جریان پرداخت، قالب داده‌ها و قواعد تأیید

## ۱. لینک پرداخت
دریافت‌کننده با `/links` و انتخاب یک کیف پول (پیش‌فرض باید با signData **تأییدشده** باشد) لینک می‌سازد:
`https://t.me/<BOT_USERNAME>?start=PAY_<16 نویسه Crockford>`. آدرس دریافت در لحظهٔ ساخت **Snapshot** می‌شود و تغییر
نمی‌کند. کانال‌ها فقط همین لینک را منتشر می‌کنند؛ Widget در کانال ارسال نمی‌شود.

## ۲. ورود پرداخت‌کننده
1. `/start PAY_xxx` → کارت دریافت‌کننده: نام انتخابی (با برچسب «مدرک هویت نیست»)، Telegram ID، آدرس ثابت و وضعیت تأیید آدرس.
2. مبلغ (یا مبلغ ثابت لینک) → **Payment Intent** با `tracking_code = comment = TP + 10 نویسه تصادفی` (حدود ۵۰ بیت).
3. یک intent باز برای هر (پرداخت‌کننده، لینک) وجود دارد (Unique Index جزئی). کلیک دوباره همان را برمی‌گرداند تا پرداخت دوبار انجام نشود.
4. ربات `sendWidget` با `allow_queries=true` و `chat_data={"r":code,"s":status,"a":nano}` و یک Caption با دکمه‌های جایگزین ارسال می‌کند.

## ۳. پرسش‌های Widget (Bot API 10.5)
| کلیک در Widget | Query دریافتی | پاسخ ربات |
|---|---|---|
| «پرداخت» → `TelegramWidget.request("p:<code>")` | `type.type="data"` | `{"transaction":{"valid_until","network":"-239","messages":[{"address","amount","payload"}]}}` |
| پس از تأیید کاربر → `wallet.sendTransaction(tx,"s:<code>")` | `type.type="sent_transaction"`، `type.wallet`، `type.msg_hash` | `"pending"` |
| «بررسی وضعیت» → `request("q:<code>")` | `data` | `{"status":..}` |
| امضا → `wallet.signData({type:"text",text},"v:<challenge>")` | `type.type="sign_data"`، `type.sign_data` (JSON) | `"checking"` |

- `address` به‌صورت user-friendly و **bounceable** است تا اگر حساب گیرنده فعال نباشد، پول به پرداخت‌کننده برگردد.
- `payload` بدنهٔ Comment است (op=0 به‌همراه متن، BoC با Base64).
- `valid_until` حداکثر ۳۰۰ ثانیه است و همیشه قبل از پایان مهلت intent تمام می‌شود.
- تمام پاسخ‌ها کمتر از ۱۰۲۴ بایت و دادهٔ درخواست‌ها کمتر از ۶۴ بایت است (با تست کنترل می‌شود).
- **رزرو تلاش (Attempt):** تا وقتی `valid_until` تلاش قبلی معتبر است، همان تراکنش برگردانده می‌شود. پس از انقضا،
  تلاش جدید فقط زمانی صادر می‌شود که (الف) هیچ `sent_transaction`ی ثبت نشده باشد و (ب) Scanner حساب گیرنده را تا بعد
  از `valid_until + grace` خوانده باشد. در غیر این صورت پاسخ `checking` است (مطابق توصیهٔ مستند TON دربارهٔ Timeout).

## ۴. پردازش `sent_transaction`
1. `from.id` باید پرداخت‌کنندهٔ intent باشد؛ `msg_hash` باید ۶۴ نویسهٔ hex باشد؛ آدرس wallet باید معتبر باشد.
2. **پیش از هر کار دیگر** در `sent_reports` ذخیره می‌شود (`msg_hash` UNIQUE؛ ارسال دوبارهٔ همان Query رکورد تازه نمی‌سازد).
3. intent به `submitted` می‌رود، Job `verify_report` ساخته می‌شود و پاسخ `pending` برمی‌گردد.
4. آدرس کیف پول گزارش‌شده در `wallet_observations` ثبت می‌شود (به‌عنوان «مشاهده‌شده»، نه «تأییدشده»).

## ۵. تأیید روی بلاکچین (Worker)
```
msg_hash ──transactionsByMessage(in)──► تراکنش فرستنده (پیام external-in با hash_norm = msg_hash)
   ├ حساب = همان wallet گزارش‌شده توسط تلگرام
   ├ نهایی (mc_block_seqno) · compute/action موفق · aborted=false
   └ دقیقاً یک پیام خروجی به گیرنده ──hash──► transactionsByMessage(in) ──► تراکنش گیرنده
        ├ حساب و مقصد = آدرس ثابت گیرنده        ├ source = wallet فرستنده
        ├ comment = کد پیگیری                   ├ bounced=false و بدون فاز bounce
        ├ aborted=false، compute موفق، credit موجود ├ نهایی
        └ مقایسهٔ value با مبلغ ← Confirmed / Underpaid / Overpaid
```
- **نهایی‌بودن (از 1.0.2):** «نهایی» یعنی `emulated=false`، وجود `mc_block_seqno`، و اینکه همان Indexer دست‌کم
  `FINALITY_MC_MARGIN` بلوک Masterchain بعد از آن را ثبت کرده باشد (head پیش از هر جستجو از `/api/v3/masterchainInfo`
  خوانده می‌شود). head نامعلوم یعنی «غیرنهایی». `TONCENTER_FINALIZED_VALUE` پس از کالیبره‌شدن، مقدار عددی `finality` را هم اجباری می‌کند.
- **پوشش اسکن:** Scanner حساب را فقط تا «زمان آخرین بلوک Masterchain همان Indexer منهای `INDEXER_LAG_MARGIN_SECONDS`»
  خوانده‌شده می‌داند؛ انقضا و تلاش پرداخت جدید به همین زمان وابسته‌اند، نه ساعت سرور.
- `msg_hash` هش **پیام خارجی** است و `tx_hash` هش **تراکنش گیرنده** است. هر دو جداگانه ذخیره می‌شوند
  (`sent_reports.msg_hash` و `transactions.tx_hash`/`payment_intents.matched_tx_hash`). رسید فقط `tx_hash` را نشان می‌دهد.
- **CONFIRMATION_QUORUM=2:** قبل از تأیید، Provider دوم همان تراکنش را با hash می‌خواند و فیلدهای کلیدی را مقایسه
  می‌کند. اگر Provider دوم در دسترس نباشد تأیید انجام نمی‌شود؛ اگر اختلاف باشد پرداخت به بررسی دستی می‌رود.
- اگر Provider در دسترس نباشد، Job با Backoff تکرار می‌شود و از بین نمی‌رود.
- **گزارش حل‌نشدنی (از 1.0.1):** اگر تأیید یک گزارش (قطع Provider، تراکنش غیرنهایی، دادهٔ ناقص و…) پس از
  `REPORT_REVIEW_AFTER_SECONDS` (پیش‌فرض ۳ ساعت) نتیجه ندهد، سفارش به `manual_review` می‌رود و به مدیر هشدار داده می‌شود.
  چیزی تأیید نمی‌شود. «بررسی مجدد» در پنل گزارش را دوباره باز می‌کند و پنجرهٔ زمانی از همان لحظه از نو شروع می‌شود.

## ۶. پرداخت خارج از Widget (Tonkeeper / MyTonWallet / دستی)
- دکمهٔ «پرداخت با Tonkeeper» لینک `https://app.tonkeeper.com/transfer/<addr>?amount=<nano>&text=<code>` را باز می‌کند.
  برای سایر کیف پول‌ها `ton://transfer/<addr>?amount=..&text=..` به‌صورت متن قابل کپی نمایش داده می‌شود.
  (این قالب‌ها استاندارد رایج TON هستند و تست دستی روی هر کیف پول لازم است؛ [محدودیت‌ها](KNOWN_LIMITATIONS.md))
- Scanner تراکنش‌های ورودی آدرس گیرنده را با Cursor (بر اساس `lt`) می‌خواند:
  - Comment با کد پیگیری یکی از intentهای **همین گیرنده** → به‌صورت پیش‌فرض `manual_review` با هویت `unproven`
    (با `ALLOW_COMMENT_ONLY_CONFIRMATION=true` تأیید خودکار انجام می‌شود، ولی هویت همچنان «اثبات‌نشده» است).
  - کد پیگیری متعلق به گیرندهٔ دیگر → ثبت به‌عنوان `anonymous` و هشدار به مدیر. هرگز به سفارش دیگر نسبت داده نمی‌شود.
  - بدون Comment یا Comment ناشناخته → `anonymous` (پرداخت‌کننده ناشناس).
  - اگر بعداً `sent_transaction` همان تراکنش برسد و زنجیره تطبیق یابد، هویت به `telegram_attested` ارتقا می‌یابد.
  - **از 1.0.1:** اگر Scanner تراکنشی برای سفارشی ببیند که گزارش Widget آن هنوز در حال تأیید است، آن را کنار نمی‌گذارد:
    یک Job ماندگار `match_tx` می‌سازد که پس از روشن شدن نتیجهٔ Widget (حداکثر `DEFERRED_MATCH_WAIT_SECONDS`) تراکنش را
    دوباره از Provider می‌خواند. اگر همان تراکنش Widget باشد کاری نمی‌کند، اگر سفارش قبلاً پرداخت شده باشد `duplicate`
    ثبت می‌شود و در غیر این صورت مثل بالا به بررسی دستی می‌رود. تا تسویهٔ این Job سفارش منقضی نمی‌شود.
  - اگر دادهٔ Provider برای تراکنش ناقص باشد (مثلاً فاز اجرا غایب)، همان Job دوباره می‌خواند و پس از
    `INCOMPLETE_DATA_REVIEW_SECONDS` تراکنش با علت «دادهٔ ناقص» ثبت و سفارش به بررسی دستی فرستاده می‌شود (بدون تأیید).
- **هیچ پرداختی فقط با مبلغ، زمان یا شباهت Comment تطبیق داده نمی‌شود** (تست `test_same_amount_and_time_never_attributed`).

## ۷. State Machine
```
created ─► awaiting_payment ─► submitted ─► pending_verification ─► confirmed | overpaid  (نهایی)
   │              │                 │               ├─► underpaid ─► manual_review
   │              │                 │               ├─► bounced ──► manual_review
   │              │                 │               ├─► failed ───► manual_review
   └──────────────┴─────► expired ◄─┘               └─► manual_review ─► (تصمیم مدیر با شواهد زنجیره)
expired ─► (پرداخت دیرهنگام) manual_review / pending_verification
duplicate (رکورد فرزند با شناسهٔ مستقل؛ سفارش اصلی دوباره تأیید نمی‌شود)  ·  anonymous ─► manual_review
```
- Constraint پایگاه داده: وضعیت‌های `confirmed/underpaid/overpaid/duplicate/anonymous/bounced` **بدون**
  `matched_tx_hash` قابل ثبت نیستند.
- Expired فقط زمانی ثبت می‌شود که هیچ گزارش در حال تأییدی نباشد، از `valid_until + grace` گذشته باشد و Scanner حساب گیرنده
  را تا آن زمان خوانده باشد.
- تأیید دستی مدیر فقط برای `manual_review`ی ممکن است که تراکنش ثبت‌شده و مبلغ دریافتی دارد؛ وضعیت نهایی از مقایسهٔ
  مبلغ واقعی تعیین می‌شود (مدیر نمی‌تواند مبلغ را دلخواه کند) و در Audit Log ثبت می‌شود.

## ۸. رسید
پس از `confirmed`/`overpaid` دو پیام جداگانه برای پرداخت‌کننده و دریافت‌کننده ارسال می‌شود: کد پیگیری، وضعیت، نام تلگرامی
و Telegram ID پرداخت‌کننده، **برچسب هویت** (اثبات‌شده توسط تلگرام / اثبات‌نشده / ناشناس)، آدرس واقعی فرستنده از زنجیره،
نام دریافت‌کننده (انتخابی)، آدرس دریافت‌کننده، مبلغ سفارش و مبلغ دریافتی، زمان ثبت روی بلاکچین، `tx_hash` و لینک Explorer.
اگر ارسال با خطای 403 (بلاک یا Start نشدن ربات) روبه‌رو شود، اعلان `failed_blocked` می‌شود و در پنل مدیر دیده می‌شود.

## ۹. تأیید کیف پول با signData
1. ربات challenge یکبارمصرف (۱۶ نویسه، TTL پنج دقیقه) می‌سازد. متن امضا شامل Telegram ID، challenge و زمان است.
   مقدار `data` امضا نمی‌شود، پس challenge داخل متن امضاشده قرار دارد.
2. در Query `sign_data`: `from.id` باید صاحب challenge باشد؛ `domain` باید `bot<BOT_ID>` باشد؛ متن باید دقیقاً همان
   challenge باشد؛ آدرس امضا باید با `wallet.address` برابر باشد؛ timestamp باید در بازهٔ مجاز و بعد از صدور challenge باشد.
3. کلید معتبر: StateInit باید دقیقاً به آدرس برسد؛ حساب باید روی زنجیره `active` باشد و کد فعال آن با کد StateInit یکی باشد؛
   کلید از Getter `get_public_key` خوانده می‌شود (این کار چرخش کلید WalletTg را هم پوشش می‌دهد). کلید ارسالی در Query فقط اگر
   با کلید زنجیره برابر باشد پذیرفته می‌شود.
4. امضای Ed25519 روی `sha256(0xFFFF‖"ton-connect/sign-data/"‖wc‖hash‖len(domain)‖domain‖ts‖"txt"‖len‖text)` بررسی می‌شود.
5. «مصرف challenge» و «ذخیرهٔ کیف پول تأییدشده» در **یک تراکنش** پایگاه داده انجام می‌شوند تا Replay ممکن نباشد.
