# راه‌اندازی GitHub Actions

## Workflowها
| فایل | محرک | نوع تست | پول واقعی؟ |
|---|---|---|---|
| `ci.yml` | push/PR | Ruff، Bandit، Mypy (فقط هشدار)، Shellcheck، تست واحد و سناریو (Python 3.11/3.12)، **Integration با PostgreSQL 16 واقعی** (Migration، `migrate --check`، همهٔ سناریوها روی PG، Constraint، Claim همزمان Job)، pip-audit، Dependency Review، Build Docker، اعتبارسنجی Compose و ساخت ZIP | خیر (زنجیره شبیه‌سازی‌شده) |
| `release.yml` | Tag `v*` | اجرای کامل CI و سپس انتشار ZIP و SHA256 در GitHub Release | خیر |
| `provider-integration.yml` | دستی یا هفتگی | Ping و پارس **دادهٔ واقعی Mainnet** از Toncenter/TonAPI (فقط خواندنی) | خیر |
| `mainnet-verify.yml` | فقط دستی، Environment محافظت‌شده | تأیید یک پرداخت واقعی که **انسان** قبلاً با مبلغ ≤ 0.05 TON انجام داده است | Workflow پولی جابه‌جا نمی‌کند |

هیچ Workflowی کلید خصوصی کیف پول ندارد و نمی‌تواند تراکنش ارسال کند. تراکنش واقعی هرگز به‌صورت خودکار در CI انجام نمی‌شود.

## راه‌اندازی
1. Repository خصوصی بسازید و محتوای ZIP را Push کنید (`.env` در `.gitignore` است).
2. **Settings → Environments**:
   - `mainnet`: گزینهٔ *Required reviewers* (حداقل یک مدیر) را فعال کنید و Branch را فقط به `main` محدود کنید.
   - `providers`: اختیاری.
3. **Settings → Secrets and variables → Actions**:
   - Secrets: `TONCENTER_API_KEY` (و در صورت نیاز `TONAPI_API_KEY`) را فقط در Environmentهای `providers` و `mainnet` تعریف کنید.
   - Variable: `SMOKE_ACCOUNT` (یک آدرس Mainnet، مثلاً آدرس دریافت خودتان) برای اجرای هفتگی.
   - Bot Token، Master Key و Backup Passphrase **لازم نیستند** و نباید در GitHub قرار بگیرند. CI فقط از Secretهای
     تستی موقت (مثل رمز PostgreSQL سرویس CI) استفاده می‌کند.
4. **Settings → Branches**: برای `main` بررسی‌های CI را Required کنید.
5. Dependabot (`.github/dependabot.yml`) هر هفته به‌روزرسانی‌های pip، Actions و Docker را پیشنهاد می‌دهد.

## اجرای محلی همان تست‌ها
```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
PYTHONPATH=src python -m unittest discover -s tests -t . -v
# با PostgreSQL:
docker run -d --name pgtest -e POSTGRES_PASSWORD=t -p 5432:5432 postgres:16-alpine
export TEST_DATABASE_URL=postgresql://postgres:t@localhost:5432/postgres DATABASE_URL=$TEST_DATABASE_URL
PYTHONPATH=src python -m tonpay migrate && PYTHONPATH=src python -m unittest discover -s tests -t . -v
```

## خوانش گزارش
- در نام تست‌ها و مستندات، تست‌های شبیه‌سازی‌شده با «SIMULATED» مشخص شده‌اند. گزارش CI را به‌جای تست واقعی Widget در نظر نگیرید.
- Artifactها: `unit-report-py*`، `integration-report`، `provider-smoke` و `mainnet-verify`.
