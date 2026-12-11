# مستندات رسمی بررسی‌شده (2026-12-11)

| منبع | موارد تأییدشده |
|---|---|
| https://core.telegram.org/bots/api (Changelog Bot API 10.5) | اضافه‌شدن `sendWidget`، `WidgetQuery`/`widget_query`، `SharedWidgetQuery`، `WidgetQueryType*`، `WidgetQueryWallet`، `answerWidgetQuery`، `editMessageWidgetData`، `editSharedWidgetData`، `TonWalletCard`؛ Widget فقط در چت خصوصی و Protected در Production؛ پارامترهای `setWebhook` (`secret_token`، `allowed_updates`) |
| https://core.telegram.org/bots/widgets | محدودیت‌ها (32 KB/4 KB، 1024 بایت، 64 بایت، 15 ثانیه، 5 در 5 ثانیه)، QuickJS بدون شبکه، `TelegramWidget.request/wallet.sendTransaction/signData`، کدهای خطا (`REJECTED`، `TIMEOUT`، …)، `from` غیرقابل‌جعل، `chat_data` و `editMessageWidgetData`، domain `bot<bot_id>` |
| https://docs.ton.org/applications/telegram/widgets | انواع Query، فیلدهای `sent_transaction` (`wallet`، `msg_hash` نرمال‌شده با ۶۴ نویسهٔ hex)، قالب تراکنش (`valid_until`، `network`، آدرس ۴۸ نویسه، `amount` نانو)، Wallet Card مدرک کنترل نیست، مراحل تأیید signData، رفتار Timeout و «پیش از پرداخت دوباره، زنجیره را بررسی کنید»، رزرو یک تلاش برای هر سفارش |
| https://docs.ton.org/applications/ton-connect/how-to/sign-data | قالب دقیق پیام امضاشده (`0xFFFF`، `ton-connect/sign-data/`، …)، نحوهٔ استخراج کلید، چرخش کلید WalletTg |
| https://docs.ton.org/applications/ton-connect/how-to/message-lookup | نرمال‌سازی پیام External (TEP-467)؛ «برای پردازش پرداخت به ردیابی پیام External اکتفا نکنید» |
| https://docs.ton.org/api/v3/blockchain-data/get-transactions-by-message | `/api/v3/transactionsByMessage` (`msg_hash`، `direction`)، Schema تراکنش (`mc_block_seqno`، `emulated`، `description.*`، `in_msg.hash_norm`، `message_content.body`) |
| https://docs.ton.org/applications/payments/gram | پرداخت فاکتوری با Comment روی آدرس مشترک، الگوهای سوءاستفاده، ذخیرهٔ آخرین `lt`، Backoff و چند Endpoint |
| https://docs.ton.org/contracts/standard/wallets/telegram/integrate | وجود Getter `get_public_key` در WalletTg و الزام بررسی آن |
| docs.ton.org (Streaming API overview) | معنای pending/confirmed/finalized |
| grammy.dev/ref/types (آینهٔ نوع‌های Bot API) | فیلدهای دقیق `WidgetQuery`، `WidgetQueryTypeSentTransaction`، `WidgetQueryTypeSignData`، `WidgetQueryWallet`، `TonWalletCard` |
