# راهنمای استقرار عملیاتی METAL INTELLIGENCE AI

> این سند راهنمای اجرایی است، نه گزارش انجام استقرار. مخزن بستهٔ self-hosted مبتنی بر Docker Compose دارد، اما workflow انتشار خودکار و مقصد میزبانی مشخصی ندارد. تا وقتی میزبان، دسترسی عملیاتی، Secretها، مسئول اجرا و پنجرهٔ تغییر مشخص نشده‌اند، هیچ تغییری روی production انجام ندهید.

## ۱. معماری و مرزهای عملیاتی

اجزای لازم از هم جدا هستند:

1. PostgreSQL 16 با کدگذاری UTF8 برای داده‌های اصلی، صف Worker، ممیزی بازبینی و ledger بودجه.
2. محیط اجرای Python 3.12+ برای فرمان‌های اپراتوری و چرخه‌های Worker.
3. WordPress روی HTTPS به‌همراه افزونهٔ `wordpress-plugin/metal-intelligence-idempotency` و حساب اختصاصی با حداقل مجوز لازم.
4. ارائه‌دهندهٔ OIDC برای هویت بازبین‌ها؛ فقط توکن ID کوتاه‌عمر معتبر، issuer و audience مورداعتماد پذیرفته می‌شوند.
5. Secret manager برای DSN دیتابیس، Application Password وردپرس، تنظیمات OIDC و در صورت نیاز کلید و سقف‌های هزینهٔ AI.

این مخزن CLI/Worker است، نه یک وب‌اپلیکیشن با API عمومی بازبینی. فرمان‌های review و excerpt-approve را فقط از محیط اپراتوری کنترل‌شده اجرا کنید. CLI را به‌عنوان endpoint عمومی در معرض اینترنت قرار ندهید.

## ۲. پیش‌نیازها و کنترل‌های قبل از تغییر

پیش از استقرار، این موارد باید با مالک هر سرویس تأیید شوند:

- PostgreSQL نسخهٔ 16 یا سازگار، دیتابیس UTF8، backup قابل بازیابی و کاربر دیتابیس با مجوز Migrationها.
- Python حداقل 3.12 و نصب وابستگی‌ها دقیقاً از `uv.lock` با `uv sync --locked`.
- دسترسی HTTPS از محیط برنامه به WordPress و IdP؛ کنترل خروجی شبکه نیز باید مقصدهای خصوصی، loopback و link-local را مسدود کند. اعتبارسنجی SSRF برنامه جایگزین Egress Firewall نیست.
- نصب و فعال‌سازی افزونه در WordPress واقعی؛ کاربر اختصاصی WordPress با حداقل capability لازم (`edit_posts`) و Application Password مجزا.
- پیکربندی OIDC برای ID tokenهای RS256 با issuer، audience و role claim مورد انتظار؛ بازبین‌های مجاز باید جداگانه provision شوند.
- پایش لاگ، فضای دیسک، اتصال دیتابیس، عمر leaseهای صف و وضعیت Jobها.
- پنجرهٔ تغییر، مسئول اجرا، مسئول بازگشت و روش تماس اضطراری مشخص باشند.

**توقف استقرار:** اگر backup قابل بازیابی، تأیید مالک WordPress، مقادیر OIDC، یا مسیر دسترسی به Secretها آماده نیست، به مرحلهٔ تغییر production نروید.

## ۳. متغیرهای محیطی تولید

این متغیرها را در Secret manager یا تنظیمات امن سرویس اجرا قرار دهید؛ فایل `.env` حاوی Secret واقعی را وارد Git یا artifact نکنید.

حداقل تنظیمات:

```dotenv
METAL_AI_ENVIRONMENT=production
METAL_AI_LOG_LEVEL=INFO
METAL_AI_DATABASE_URL=<postgresql+psycopg DSN from secret store>
```

برای WordPress هر سه مقدار باید با هم تنظیم شوند و URL باید HTTPS باشد:

```dotenv
METAL_AI_WORDPRESS_BASE_URL=https://wordpress.example.com
METAL_AI_WORDPRESS_USERNAME=metal-ai-editor
METAL_AI_WORDPRESS_APPLICATION_PASSWORD=<secret>
METAL_AI_WORDPRESS_TIMEOUT_SECONDS=15
```

برای OIDC، issuer و audience باید هر دو تنظیم شوند:

```dotenv
METAL_AI_OIDC_ISSUER=https://identity.example.com/realms/metals
METAL_AI_OIDC_AUDIENCE=metal-intelligence-cli
METAL_AI_OIDC_REQUIRED_ROLE=reviewer
METAL_AI_OIDC_ROLES_CLAIM=roles
METAL_AI_OIDC_TIMEOUT_SECONDS=5
METAL_AI_OIDC_CLOCK_SKEW_SECONDS=60
METAL_AI_OIDC_JWKS_CACHE_SECONDS=300
```

توکن کاربر بازبین را در زمان اجرای همان فرمان و فقط به‌صورت کوتاه‌عمر به متغیر `METAL_AI_OIDC_ID_TOKEN` تزریق کنید. آن را در آرگومان command، فایل، log یا ticket ثبت نکنید.

### Provider هوش مصنوعی

پیش‌فرض امن `METAL_AI_AI_PROVIDER=mock` است و تماس خارجی AI انجام نمی‌شود. Provider خارجی را فقط پس از تأیید مالک داده/حقوقی و بررسی محل پردازش، retention و شرایط سرویس فعال کنید.

فعال‌سازی `openai-compatible` به API key، مدل، HTTPS base URL، سقف token، نرخ، هم‌زمانی، سقف هزینهٔ هر run، سقف هزینهٔ rolling و قیمت جاری ورودی/خروجی مدل نیاز دارد. مقادیر قیمت/بودجه باید با تعرفهٔ جاری و سقف بودجهٔ مصوب جایگزین شوند. سقف هزینه را در پنل خود Provider نیز فعال کنید.

## ۴. انتشار نسخه و اعمال دیتابیس

این مراحل را ابتدا در staging با نسخه و تنظیمات معادل production اجرا کنید.

1. نسخهٔ موردنظر را از یک commit مشخص و تأییدشده بسازید؛ از checkout یک branch متحرک یا `latest` خودداری کنید.
2. backup سازگار با PostgreSQL از دیتابیس بگیرید و بازیابی آن را در محیط جداگانه آزموده باشید.
3. وابستگی‌ها را از lockfile نصب کنید:

   ```bash
   uv sync --locked
   ```

4. Migrationها را اعمال و تطابق schema را بررسی کنید:

   ```bash
   uv run --locked alembic upgrade head
   uv run --locked alembic check
   uv run --locked python -m metal_intelligence db-check
   uv run --locked alembic current
   ```

   Migration head مورد انتظار در این نسخه `20261220_0009` است. مقدار واقعی را با `alembic current` و وضعیت دیتابیس بررسی کنید؛ صرفاً به مقدار مستندات اکتفا نکنید.

5. افزونهٔ همراه مخزن را در WordPress نصب/به‌روزرسانی و فعال کنید. در نصب واقعی، endpoint اختصاصی `/wp-json/metal-intelligence/v1/drafts` باید فقط از HTTPS و با حساب WordPress مجاز قابل استفاده باشد. آزمون پذیرش CI جایگزین نصب و smoke test در WordPress مقصد نیست.
6. نسخهٔ برنامه را با همان commit و تنظیمات staging بالا بیاورید و smoke testهای مرحلهٔ بعد را اجرا کنید.

**مهاجرت را خودکار downgrade نکنید.** رویدادهای بازبینی و تأیید گزیده append-only هستند و برخی ارجاعات عمداً حذف را محدود می‌کنند. در rollback نسخه، ابتدا Worker را متوقف و سازگاری نسخهٔ قبلی با schema جدید را بررسی کنید. بازیابی backup دیتابیس فقط با تصمیم مالک داده، طرح بازیابی آزموده‌شده و هماهنگی با WordPress انجام شود.

## ۵. اجرای Worker و زمان‌بندی

فرمان `worker` یک **چرخهٔ صف** را اجرا می‌کند و سپس خارج می‌شود؛ daemon بی‌نهایت‌مانند نیست. آن را با systemd timer، scheduler پلتفرم یا cron در بازهٔ مصوب اجرا کنید. مقدار پیش‌فرض فاصلهٔ slot برابر ۱۵ دقیقه است.

نمونهٔ اجرای یک چرخه با سقف ۲۰ Job:

```bash
uv run --locked python -m metal_intelligence worker --max-jobs 20
```

تنظیمات صف:

```dotenv
METAL_AI_WORKER_POLL_INTERVAL_MINUTES=15
METAL_AI_WORKER_MAX_ATTEMPTS=3
METAL_AI_WORKER_JOB_LEASE_SECONDS=1800
METAL_AI_WORKER_JOB_TIMEOUT_SECONDS=300
METAL_AI_WORKER_RETRY_BASE_SECONDS=30
METAL_AI_WORKER_RETRY_MAX_SECONDS=3600
```

Scheduler باید exit code غیرصفر را به‌عنوان رخداد قابل هشدار ثبت کند. خروجی Worker فقط شمارنده‌ها و نوع خطای امن را می‌دهد؛ URLها و متن exception را به log اضافه نکنید. چند Worker می‌توانند با PostgreSQL و claim مبتنی بر `SKIP LOCKED` کار کنند، اما تعداد هم‌زمانی را بر اساس ظرفیت دیتابیس و حدود شبکه تعیین کنید. اجرای مکرر با فاصلهٔ بسیار کوتاه، حتی اگر idempotent باشد، بار غیرضروری ایجاد می‌کند.

### زمان‌بندی تحلیل AI

تحلیل AI یک سرویس جدا از ingestion است. در صورت فعال‌کردن Compose profile با نام `ai`، سرویس `ai-analyzer` batchهای محدود اجرا می‌کند. سرویس فقط با Provider صریح `openai-compatible`، مدل/API key، قیمت token و سقف هزینهٔ هر run و rolling راه‌اندازی می‌شود؛ حالت `mock` به‌صورت fail-closed متوقف می‌شود.

خود منطق تحلیل خارجی همچنان فقط مقالات `approved` دارای مبنای حقوقی مجاز را می‌پذیرد. مقالهٔ `excerpt_only` فقط با گزیدهٔ دقیق تأییدشده پردازش می‌شود. AI analysis نه تصمیم بازبینی را تغییر می‌دهد و نه WordPress Draft می‌سازد.

## ۶. Provision بازبین و جریان Draft

Provision هویت بازبین یک عملیات مدیریتی است:

```bash
uv run --locked python -m metal_intelligence reviewer-register \
  --issuer "$METAL_AI_OIDC_ISSUER" \
  --subject "$REVIEWER_SUBJECT" \
  --display-name "Reviewer"
```

مقدار subject باید از IdP و با فرایند مدیریت هویت تأیید شود. ثبت بازبین، احراز هویت توکن در زمان review را جایگزین نمی‌کند.

برای هر تصمیم، توکن ID کوتاه‌عمر و معتبر را فقط در محیط process قرار دهید:

```bash
export METAL_AI_OIDC_ID_TOKEN="$SHORT_LIVED_ID_TOKEN"
uv run --locked python -m metal_intelligence review \
  --article-id <uuid> --decision approve --legal-basis licensed
```

مبنای حقوقی را بر اساس مجوز واقعی انتخاب کنید؛ مثال بالا صرفاً syntax است و به معنی مجاز بودن `licensed` برای هر مقاله نیست. برای `excerpt_only` ابتدا تصمیم بازبینی و سپس گزیدهٔ دقیق را با offsetهای متن ذخیره‌شده تأیید کنید:

```bash
uv run --locked python -m metal_intelligence review \
  --article-id <uuid> --decision approve --legal-basis excerpt_only
uv run --locked python -m metal_intelligence excerpt-approve \
  --article-id <uuid> --start-offset <start> --end-offset <end>
```

ساخت Draft عملیاتی جداگانه است:

```bash
uv run --locked python -m metal_intelligence publish-draft --article-id <uuid>
```

این فرمان فقط WordPress Draft می‌سازد؛ مقدار `created` در جدول publication به معنی انتشار عمومی نیست. انتشار عمومی خارج از گردش خودکار این پروژه است.

## ۷. آزمون‌های پس از استقرار

در staging و قبل از فعال‌سازی منابع واقعی:

- `alembic check` و `db-check` موفق باشند.
- یک چرخهٔ Worker با source آزمایشی محدود اجرا شود؛ شمارنده‌های enqueue/succeeded/retried/failed/lease_lost بررسی شوند.
- یک مقالهٔ آزمایشی با محتوای مجاز تا مرحلهٔ review پیش برود؛ رویداد ممیزی، هویت بازبین، مبنای حقوقی و وضعیت مقاله بررسی شوند.
- Draft آزمایشی در WordPress ایجاد شود؛ status باید دقیقاً `draft` باشد. تکرار همان operation باید همان پست را برگرداند و پست دوم نسازد.
- برای `excerpt_only`، درخواست Provider باید فقط شامل گزیدهٔ تأییدشده باشد و خروجی‌های مشتق‌شده فقط متن verbatim مجاز داشته باشند.
- اگر Provider خارجی فعال است، یک تست با بودجهٔ بسیار محدود و محتوای دارای مجوز مشخص اجرا شود؛ usage، هزینه و سقف‌های ledger و Provider تطبیق داده شوند.
- لاگ‌ها از نظر نبود DSN، token، Application Password، API key، متن مقاله و URLهای حاوی query محرمانه بررسی شوند.

آزمون پذیرش خودکار WordPress/MySQL در CI با محیط containerized انجام می‌شود. در حال حاضر آزمون production واقعی یا اتصال live به WordPress مقصد از این CI انجام نمی‌شود.

## ۸. پایش، توقف و بازگشت

حداقل این موارد را پایش کنید:

- سلامت PostgreSQL، ظرفیت connectionها، فضای دیسک، backup و عمر آخرین backup موفق.
- شمار Jobهای queued/running/retry/failed، leaseهای منقضی و مقدار `lease_lost`.
- خطاهای WordPress، وضعیت‌های `uncertain` و `conflict` در publicationها.
- مصرف token، هزینهٔ ledger، رزروهای uncertain و سقف‌های Provider خارجی.
- شکست‌های OIDC/JWKS و وضعیت فعال بودن Reviewerها.
- نرخ و نوع خطاهای Fetch و هشدارهای Egress Firewall.

در رخداد امنیتی یا هزینه‌ای، ابتدا زمان‌بندی Worker را متوقف کنید؛ در صورت لزوم Provider را به `mock` برگردانید، کلید افشاشده را در سرویس مالک revoke/rotate کنید و دسترسی بازبین مشکوک را غیرفعال کنید. رکوردهای uncertain بودجه را بدون تطبیق billing حذف یا صفر نکنید.

برای rollback کد، Workerها و scheduler را متوقف کنید، نسخهٔ قبلی را فقط پس از تأیید سازگاری schema بالا بیاورید و عملکرد WordPress Draftها و وضعیت دیتابیس را دوباره بررسی کنید. هیچ migration downgrade یا حذف رویداد ممیزی را بدون طرح بازیابی مصوب اجرا نکنید.

## ۹. معیار Go / No-Go

**Go** فقط وقتی مجاز است که همهٔ موارد زیر مدرک داشته باشند: commit انتشار مشخص، CI سبز روی همان commit، backup/restore آزموده، Migration موفق، WordPress plugin فعال و smoke test موفق، OIDC تأییدشده، Secretها در secret manager، سقف‌های هزینهٔ مصوب (در صورت استفاده از Provider خارجی)، Egress policy، زمان‌بندی Worker، پایش و مسئول rollback.

در غیر این صورت وضعیت انتشار **No-Go** است. ادغام موفق در `main` یا CI سبز به‌تنهایی مجوز انتشار production نیست.
