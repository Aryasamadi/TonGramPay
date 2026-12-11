# طرح مرحلهٔ بعد: USDT روی TON (غیرفعال در این نسخه)

**وضعیت:** پیاده‌سازی نشده. `ENABLE_USDT=true` باعث خطای پیکربندی می‌شود. CHECK پایگاه داده فقط `asset='TON'` را می‌پذیرد.

## چرا جدا؟
در Jetton، پول از کیف پول اصلی منتقل نمی‌شود، بلکه از **Jetton Wallet** فرستنده به Jetton Wallet گیرنده می‌رود.
تأیید آن به قواعد متفاوتی نیاز دارد و اشتباه در آن می‌تواند به پذیرش توکن جعلی منجر شود.

## طرح فنی
1. **ساخت تراکنش:** تراکنش Jetton به آدرس فرستنده وابسته است. طبق مستند Widget، ابتدا با signData کیف پول دستگاه را
   شناسایی کنید و `from` را برابر آن آدرس بگذارید. سپس آدرس Jetton Wallet فرستنده را با `get_wallet_address` روی
   **Jetton Master رسمی USDT** (آدرس Allowlist‌شده در تنظیمات) محاسبه کنید. پیام `transfer#0f8a7ea5` با `destination` برابر
   آدرس اصلی گیرنده، `response_destination` برابر فرستنده، `forward_ton_amount` بزرگ‌تر از صفر و `forward_payload` حاوی Comment است.
2. **تأیید:** روی Jetton Wallet گیرنده (که از Master محاسبه شده) تراکنش `internal_transfer` موفق و نهایی پیدا کنید و
   `transfer_notification#7362d09c` رسیده به آدرس اصلی گیرنده را بررسی کنید: `sender` برابر کیف پول اصلی فرستنده،
   `amount` (با ۶ رقم اعشار برای USDT)، و forward payload برابر کد پیگیری. منبع پیام Notification باید **Jetton Wallet
   محاسبه‌شدهٔ گیرنده** باشد. پیام از هر آدرس دیگر جعلی است.
3. **مدل داده:** ستون‌های `asset`، `jetton_master`، `decimals` و مقدار به واحد پایهٔ Jetton؛ رکورد جداگانه برای `excesses`.
4. **تست پیش از فعال‌سازی:** ماتریس واحد (Master جعلی، Notification جعلی، مقدار ناقص، Bounce در Jetton Wallet، `forward_ton_amount=0`)،
   سپس Integration با دادهٔ واقعی و در آخر تست Mainnet با 0.01 USDT. تنها پس از موفقیت همهٔ این مراحل، CHECK پایگاه داده
   با Migration جدید گسترش می‌یابد.

مسیر TON بومی به هیچ‌یک از این تغییرات وابسته نیست و با اضافه شدن USDT تغییر نمی‌کند.
