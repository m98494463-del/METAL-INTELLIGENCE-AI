# METAL INTELLIGENCE AI

سامانه‌ای قابل‌پیکربندی برای رصد اخبار و مقالات حوزه معدن، مواد، فلزات و صنایع وابسته.

راهنمای استقرار عملیاتی و معیارهای Go/No-Go: [docs/production-runbook-fa.md](docs/production-runbook-fa.md).

استقرار self-hosted با Docker Compose: [docs/container-deployment-fa.md](docs/container-deployment-fa.md).

## وضعیت فعلی

- مرحلهٔ ۲: دریافت امن HTTP(S)، محدودسازی منابع و دفاع چندلایه در برابر SSRF.
- مرحلهٔ ۳: استخراج محتوا، مدل‌های Article و URL Alias و Worker idempotent.
- مرحلهٔ ۴: پیاده‌سازی شده — بازبینی انسانی، کنترل حقوق، OIDC/JWKS، گزیدهٔ تأییدشده و ایجاد idempotent WordPress Draft؛ استقرار نهایی به تنظیم اسرار و سرویس‌های محیط مقصد نیاز دارد.

## اصول غیرقابل‌مذاکره

- ارسال به WordPress فقط پس از تأیید محتوایی و حقوقی و فقط با وضعیت **Draft** انجام می‌شود.
- خلاصه‌ها باید به URL، عنوان و تاریخ منبع قابل ردیابی باشند و نباید واقعیتی خارج از منبع اضافه کنند.
- محتوای دریافت‌شده از وب دادهٔ غیرقابل‌اعتماد است و هرگز به‌عنوان دستورالعمل اجرا نمی‌شود.
- دریافت وب فقط HTTP/HTTPS را می‌پذیرد، مقصدهای محلی و خصوصی را حتی پس از redirect مسدود می‌کند و محدودیت زمان و اندازه دارد.
- DNS در هر hop دوباره بررسی می‌شود و اتصال به IP عمومی اعتبارسنجی‌شده pin می‌شود تا DNS rebinding نتواند مقصد اتصال را تغییر دهد.
- Jobها باید در برابر اجرای مجدد ایمن باشند.
- اسرار فقط از متغیرهای محیطی دریافت می‌شوند و نباید در مخزن یا گزارش‌ها ثبت شوند.
- پرس‌وجوهای SQL باید پارامتری باشند و تغییرات Schema فقط از طریق Alembic Migration انجام شوند.
- هیچ قابلیتی بدون اجرای تست و بررسی خروجی واقعی، تکمیل‌شده اعلام نمی‌شود.

## نیازمندی‌ها

- Python 3.12 یا بالاتر
- PostgreSQL 16 یا سازگار
- کدگذاری دیتابیس PostgreSQL باید UTF8 باشد. دیتابیس‌های SQL_ASCII پشتیبانی نمی‌شوند.

برای ساخت دیتابیس جدید با کدگذاری UTF8:

~~~sql
CREATE DATABASE metal_intelligence
    WITH ENCODING 'UTF8'
    TEMPLATE template0;
~~~

## راه‌اندازی محیط توسعه

ابتدا ابزار `uv` نسخهٔ `0.13.17` را مستقل از محیط مجازی پروژه نصب کنید؛ برای نمونه با `pipx`:

~~~bash
pipx install uv==0.13.17
uv sync --locked --extra dev
cp .env.example .env
~~~

فرمان `uv sync` محیط مجازی `.venv` را ایجاد و دقیقاً نسخه‌های ثبت‌شده در `uv.lock` را نصب می‌کند. پس از تغییر وابستگی‌ها، فایل قفل را با `uv lock` به‌روزرسانی و همراه تغییرات ثبت کنید.

سپس مقدار `METAL_AI_DATABASE_URL` را در فایل محلی `.env` تنظیم کنید. فایل `.env` در Git ثبت نمی‌شود.

## فرمان‌های موجود

| کار | فرمان |
|---|---|
| نصب وابستگی‌های قفل‌شده | uv sync --locked --extra dev |
| اجرای Migrationها | uv run --locked alembic upgrade head |
| بررسی اختلاف مدل و دیتابیس | uv run --locked alembic check |
| بررسی اتصال و کدگذاری دیتابیس | uv run --locked python -m metal_intelligence db-check |
| تست‌ها | uv run --locked pytest -q |
| اجرای یک دور Worker | uv run --locked python -m metal_intelligence worker-once |
| اجرای Worker با سقف منابع | uv run --locked python -m metal_intelligence worker-once --limit 10 |
| اجرای یک چرخهٔ صف پایدار | uv run --locked python -m metal_intelligence worker --max-jobs 20 |
| ثبت یا فعال‌سازی بازبین | uv run --locked python -m metal_intelligence reviewer-register --issuer <issuer> --subject <subject> --display-name <name> |
| ثبت تصمیم بازبینی در تولید | `METAL_AI_OIDC_ID_TOKEN="$SHORT_LIVED_ID_TOKEN" uv run --locked python -m metal_intelligence review --article-id <uuid> --decision approve --legal-basis licensed` |
| رد مقاله در تولید (note اجباری) | `METAL_AI_OIDC_ID_TOKEN="$SHORT_LIVED_ID_TOKEN" uv run --locked python -m metal_intelligence review --article-id <uuid> --decision reject --note <دلیل>` |
| ثبت محدودهٔ گزیدهٔ مجاز | `METAL_AI_OIDC_ID_TOKEN="$SHORT_LIVED_ID_TOKEN" uv run --locked python -m metal_intelligence excerpt-approve --article-id <uuid> --start-offset <n> --end-offset <n>` |
| ایجاد WordPress Draft | uv run --locked python -m metal_intelligence publish-draft --article-id <uuid> |
| ثبت منبع صفحه | uv run --locked python -m metal_intelligence source-add --name <name> --url <url> |
| ثبت منبع feed | uv run --locked python -m metal_intelligence source-add --name <name> --url <url> --kind feed |

## استخراج محتوا و Worker

ماژول `extraction` با `html.parser` استاندارد و بدون وابستگی خارجی، عنوان، پاراگراف‌ها و تاریخ انتشار را از HTML دریافت‌شده استخراج می‌کند. محتوای اجرایی `script` و `style` وارد خروجی نمی‌شود و ورودی فقط به‌عنوان داده پردازش می‌شود. `dateModified` به‌عنوان تاریخ انتشار پذیرفته نمی‌شود. رمزگشایی بدنه strict انجام می‌شود؛ charset مبهم/متعارض، bytes غیرقابل‌رمزگشایی و نویسهٔ جایگزین `U+FFFD` با `EncodingError` رد می‌شوند و Worker مقالهٔ خراب را ذخیره نمی‌کند.

Worker منابع فعال را دریافت و مقاله را در جدول `articles` ذخیره می‌کند. URLهای درخواستی جایگزین در جدول `article_url_aliases` ثبت می‌شوند تا اجرای مجدد حتی در حالت چند منبع با یک URL نهایی مشترک، بدون درخواست HTTP اضافی انجام شود. خطاهای گذرا ذخیره نمی‌شوند تا در اجرای بعدی دوباره تلاش شوند.

## منابع RSS/Atom

هر منبع `kind` مشخصی دارد: `page` (پیش‌فرض، صفحهٔ منفرد مقاله) یا `feed` (RSS 2.0 یا Atom 1.0). هر feed یک Source است؛ یک سایت با چند feed، چند Source ثبت می‌کند. فعال/غیرفعال کردن feed با همان ستون `enabled` منابع انجام می‌شود.

پردازش یک دور feed این‌گونه است:

1. دریافت با Conditional GET: مقدار `ETag`/`Last-Modified` آخرین پاسخ موفق همان URL در جدول `feed_states` نگه داشته می‌شود و در درخواست بعدی به‌صورت `If-None-Match`/`If-Modified-Since` فرستاده می‌شود. این هدها در redirect به مقصد دیگر ارسال نمی‌شوند و 304 فقط برای همان URL اولیه معتبر است. اگر redirect URL نهایی را عوض کند، Validatorهای آن ذخیره نمی‌شوند و درخواست بعدی کامل انجام می‌شود.
2. پارس با `feedparser`: feedهای واقعی و ناقص تحمل می‌شوند؛ `DOCTYPE` و entityهای خارجی هرگز گسترش نمی‌یابند (بدون XXE و بدون درخواست شبکه از لایهٔ پارس) و سقف ۲۰۰ آیتم در هر poll داریم.
3. هر آیتم با کلید پایدار (`guid`/`id` و در نبود آن لینک نرمال‌شده) در جدول `feed_entries` ثبت می‌شود؛ قید یکتایی `(feed_source_id, entry_key)` تضمین می‌کند pollهای مکرر رکورد یا مقالهٔ تکراری نسازند.
4. لینک معتبرِ آیتم تازه به‌صورت Source صفحه‌ای materialize می‌شود و در دور بعدی Worker از همان مسیر استاندارد دریافت امن/استخراج/بازبینی انسانی عبور می‌کند. محتوای feed هرگز مستقیم مقاله نمی‌شود؛ feed صرفاً «کشف لینک» است و هیچ تأیید حقوقی یا انتشار خودکاری ایجاد نمی‌کند.

رفتارهای تعریف‌شده:

- **آیتم بدون GUID و بدون لینک معتبر** ثبت نمی‌شود (شناسهٔ پایدار ندارد).
- **تغییر محتوای آیتم** فقط متادیتای entry را به‌روز می‌کند؛ مقاله و وضعیت بازبینی آن دست نمی‌خورد. لینک نرمال‌شده نیز در fingerprint است، بنابراین تغییر لینک زیر GUID ثابت تشخیص داده می‌شود و `materialized_source_id` به Source صفحه‌ای جدید یا موجود متصل می‌شود؛ Source قبلی حذف نمی‌شود.
- **پردازش یک پاسخ 200 اتمیک است:** همهٔ entryها و Validatorها با هم commit می‌شوند. شکست در میانهٔ ثبت، Validator قبلی را حفظ و ورود ناقص را rollback می‌کند تا poll بعدی با دریافت کامل بازیابی شود.
- **تاریخ انتشار فقط از `published`/`pubDate` می‌آید:** `updated` یا `dc:date` به‌عنوان `published_at` جایگزین نمی‌شوند؛ در نبود published معتبر، مقدار `None` ذخیره می‌شود.
- **لینک‌های مخرب** (اعتبارنامه در URL، scheme غیر HTTP، IP خصوصی/loopback/link-local از جمله metadata) لینک‌شان حذف می‌شود و هرگز materialize نمی‌شوند؛ نام‌های DNS در زمان دریافت با پینینگ IP توسط fetcher امن بررسی می‌شوند.
- آخرین وضعیت هر feed در `feed_states.last_status` است: `fetched`، `not_modified` یا `failed:<نام خطا>`.

## صف پایدار Source

فرمان `worker` یک چرخهٔ PostgreSQL را اجرا می‌کند: منابع فعال در هر schedule slot در جدول `ingestion_jobs` ثبت می‌شوند، سپس Jobهای آماده با `FOR UPDATE SKIP LOCKED` claim می‌شوند. هر Job فقط یک `Source` را پردازش می‌کند و از همان `worker.run_once` و `poll_feed_source` استفاده می‌کند؛ بنابراین Feed همچنان فقط لینک کشف می‌کند و محتوا‌ی آن مستقیم Article نمی‌شود.

- `attempts` و `max_attempts` retry محدود را کنترل می‌کنند و backoff نمایی با `worker_retry_base_seconds` و `worker_retry_max_seconds` اعمال می‌شود.
- `lease_expires_at` مالک اجرای Running را مشخص می‌کند. heartbeat با Session مستقل lease را تمدید می‌کند و قبل از هر commit، مالکیت attempt با `FOR UPDATE` در همان تراکنش Source بررسی می‌شود؛ Worker منقضی‌شده یا جایگزین‌شده نمی‌تواند مقاله یا وضعیت Feed را ذخیره کند.
- زمان هر claim و نهایی‌سازی lease با elapsed monotonic تازه محاسبه می‌شود؛ timestamp اولیهٔ چرخه برای Jobهای بعدی reuse نمی‌شود و انتظار برای `FOR UPDATE` نیز در بررسی انقضا لحاظ می‌شود.
- lease منقضی‌شده با attempt باقی‌مانده توسط claim بعدی reclaim می‌شود. اگر تمام تلاش‌ها مصرف شده باشد، reaper آن را به `failed` با `WorkerLeaseExpired` نهایی می‌کند.
- فقط نوع خطا در `last_error_type` ذخیره می‌شود؛ URL، DSN و متن exception در Job یا خروجی CLI ثبت نمی‌شوند. `worker-once` همچنان مسیر legacy بدون صف باقی می‌ماند.

تنظیمات اختیاری صف:

~~~dotenv
METAL_AI_WORKER_POLL_INTERVAL_MINUTES=15
METAL_AI_WORKER_MAX_ATTEMPTS=3
METAL_AI_WORKER_JOB_LEASE_SECONDS=1800
METAL_AI_WORKER_JOB_TIMEOUT_SECONDS=300
METAL_AI_WORKER_RETRY_BASE_SECONDS=30
METAL_AI_WORKER_RETRY_MAX_SECONDS=3600
~~~

Migration صف (`20261219_0005`) فرزند مستقیم Migration RSS/Atom (`20261218_0005`) است و زنجیرهٔ واحد می‌سازد. تغییرات retention و Content Hash مربوط به PR #9 در این مرحله منتقل نشده‌اند.

## مرحلهٔ ۳: مغز هوش مصنوعی (provider-neutral، Mock پیش‌فرض و OpenAI-compatible)

لایهٔ `ai.provider` یک contract مستقل از provider برای خلاصه‌سازی، ترجمه، استخراج اطلاعات ساخت‌یافته و تشخیص رابطه بین مقالات تعریف می‌کند. `MockAiProvider` همچنان Provider پیش‌فرض و آفلاین است؛ یک Adapter واقعی `openai-compatible` نیز برای APIهای پیاده‌ساز `POST /chat/completions` اضافه شده و فقط با انتخاب صریح Provider و تنظیم کلید API فعال می‌شود. در حالت Mock، `summary` با `[mock]` و فیلدهای ترجمه با `[mock-fa]` علامت‌گذاری می‌شوند؛ این خروجی‌ها ترجمهٔ واقعی یا درک معنایی مدل نیستند.

تحلیل هر مقاله در جدول `article_analyses` و روابط canonical در `article_relations` ذخیره می‌شود؛ اطلاعات استخراج‌شده در `extracted_data` JSON است. hash ورودی فقط شامل شناسه و محتوای همان مقاله، نام Provider، مدل و نسخهٔ prompt است؛ اضافه‌شدن یا تغییر مقالهٔ کاندید، خلاصه و ترجمهٔ مقاله‌های قبلی را باطل نمی‌کند. تحلیل اصلی (`analyze`) از کشف روابط (`find_relations`) جداست. برای روابط، حداکثر ۱۰۰ رکورد تازه به‌صورت محلی بررسی می‌شود؛ فقط حداکثر ۱۵ کاندید با هم‌پوشانی کلیدواژه انتخاب می‌شوند و برای هرکدام عنوان و گزیدهٔ حداکثر ۵۰۰ نویسه به Provider می‌رسد. متن اصلی تحلیل پیش از Provider به ۳۲٬۰۰۰ نویسه محدود است و کل زمینهٔ روابط سقف ۱۰٬۰۰۰ نویسه دارد. در لایهٔ سرویس، متن و context به سقف نویسه‌ای محدود می‌شوند؛ Adapter پیش از ارسال، اندازهٔ بایتِ بدنهٔ سریال‌شده را به‌عنوان سقف محافظه‌کارانه کنترل می‌کند. Provider باید prompt/completion token usage واقعی را برگرداند و این usage پس از هر درخواست در برابر رزرو هزینه و سقف token بررسی می‌شود؛ tokenizer محلی برای تخمین پیش از ارسال استفاده نمی‌شود. روابط به‌صورت canonical و یکتا با `source_article_id` (صاحب تصمیم) ذخیره می‌شوند؛ بازتحلیل یک مقاله فقط تصمیم‌های همان صاحب را جایگزین می‌کند.

هر Provider ناشناخته به‌طور پیش‌فرض خارجی فرض می‌شود. Provider خارجی فقط در صورت تأیید انسانی مقاله و داشتن `legal_basis` از نوع `licensed`، `permission`، `fair_use` یا `public_domain` می‌تواند متن کامل مقاله را دریافت کند. مبنای `excerpt_only` فقط پس از ثبت گزیدهٔ دقیق و provenance تأییدشده مجاز است؛ Provider فقط همان گزیده را دریافت می‌کند و مقاله‌های کاندید نیز باید مجوز و گزیدهٔ معتبر خود را داشته باشند. Provider محلی باید صریحاً `sends_data_externally = False` اعلام کند. Provider پیش‌فرض همچنان Mock است و Adapter خارجی فقط با انتخاب صریح `openai-compatible` فعال می‌شود.

فرمان‌های اپراتوری:

~~~bash
uv run --locked python -m metal_intelligence ai-analyze --article-id <uuid>
uv run --locked python -m metal_intelligence ai-analyze --limit 20
~~~

تنظیمات پیش‌فرض `METAL_AI_AI_PROVIDER=mock` و `METAL_AI_AI_MODEL=mock-v1` است. برای استفاده از API خارجی، بخش «اتصال به API سازگار با OpenAI» و کنترل‌های سخت‌گیرانهٔ حقوقی/بودجه را دنبال کنید. batch فقط مقاله‌های بدون تحلیل یا دارای hash قدیمی را انتخاب می‌کند و `--limit` بعد از این فیلتر اعمال می‌شود؛ مقاله‌های دارای تحلیل موفق سهمیه را مصرف نمی‌کنند. تحلیل derived-data وضعیت بازبینی، Audit یا عملیات WordPress را تغییر نمی‌دهد و ایجاد Draft یا انتشار عمومی خودکار را فعال نمی‌کند. برای اجرای زمان‌بندی‌شدهٔ تحلیل مقاله‌های دارای مجوز، سرویس اختیاری `ai-analyzer` در Docker Compose با `--profile ai` ارائه شده است؛ این سرویس در حالت mock یا بدون API key، قیمت و سقف هزینه شروع نمی‌شود و تنها پس از تأیید انسانی، مقالات واجد شرایط را به Provider خارجی می‌فرستد. تنظیمات و safeguards مربوط به Provider خارجی در بخش «اتصال به API سازگار با OpenAI» آمده است؛ رزرو تراکنشی PostgreSQL، کنترل نرخ و هم‌زمانی، سقف هزینهٔ هر run و سقف rolling در لایهٔ برنامه اعمال می‌شوند. Migration `20261220_0006` فرزند `20261219_0005` است؛ migrationهای سخت‌سازی حقوق/گزیده و ledger بودجه به‌ترتیب تا `20261220_0009` ادامه دارند.

## مرحلهٔ ۴: بازبینی انسانی و WordPress Draft

وضعیت بازبینی مستقل از وضعیت استخراج مقاله است. `review_status` فقط یکی از `pending`، `approved` یا `rejected` است. برای هر تصمیم، هویت بازبین از ترکیب `issuer` و `subject` یک ارائه‌دهندهٔ هویت معتبر در جدول `reviewers` resolve می‌شود و رویداد آن در `article_review_events` ثبت می‌گردد.

چرخه‌های وضعیت مقاله و WordPress جدا هستند: `Article.status` فقط وضعیت دریافت/استخراج داخلی را ثبت می‌کند. ساخت WordPress Draft این مقدار را از `extracted` تغییر نمی‌دهد؛ مقدار `published` فقط برای انتشار عمومیِ صریحاً تأییدشده رزرو است. وضعیت عملیات سمت WordPress فقط در `wordpress_publications.status` نگهداری می‌شود (`creating`، `uncertain`، `conflict`، `failed` یا `created`). بنابراین `created` در جدول انتشار به معنی Draft ساخته‌شده است، نه انتشار عمومی مقاله.

`VerifiedReviewerIdentity` فقط از claims خروجی `OIDCVerifier` که امضا، issuer، audience، تاریخ اعتبار و نقش را بررسی کرده ساخته می‌شود. اگر `METAL_AI_ENVIRONMENT` تنظیم نشود، مقدار پیش‌فرض `production` است؛ برای کار محلی صریحاً `development` یا `test` بگذارید. در محیط تولید، فرمان `review` بدون توکن معتبر در متغیر `METAL_AI_OIDC_ID_TOKEN` fail-closed است؛ مسیر خام `--issuer` و `--subject` فقط برای عملیات اپراتوری در محیط غیرتولیدی قابل استفاده است. فرمان `reviewer-register` همچنان یک عملیات provision مدیریتی است و باید فقط توسط اپراتور مورداعتماد اجرا شود. قبل از قرار دادن سرویس پشت HTTP عمومی، endpoint احراز هویت‌شده، مدیریت session/CSRF و مجوزدهی درخواست باید در لایهٔ وب طراحی و آزموده شود؛ این مخزن endpoint عمومی review ارائه نمی‌کند.

تأیید یک مقاله بدون اعلام مبنای حقوقی پذیرفته نمی‌شود. `legal_basis` باید یکی از `licensed`، `permission`، `fair_use`، `public_domain` یا `excerpt_only` باشد؛ در سطح دیتابیس نیز constraint تأیید بدون مبنای حقوقی و رد همراه با مبنای حقوقی را رد می‌کند و مقدار در رویداد ممیزی هم ثبت می‌شود.

مقالهٔ `excerpt_only` تا ثبت گزیدهٔ دقیق با provenance شامل URL منبع، offsetهای متن اصلی، hash متن، بازبین و timestamp قابل انتشار نیست؛ هر بار تأیید گزیده در جدول ممیزی append-only `article_excerpt_approval_events` حفظ می‌شود. فرمان excerpt-approve فقط با توکن OIDC معتبر و نقش بازبین این گزیده را ثبت می‌کند. پس از آن WordPress فقط همان گزیدهٔ تأییدشده را دریافت می‌کند؛ متن کامل، عنوان اصلی و بخش‌های خارج از محدوده ارسال نمی‌شوند.

تنظیمات WordPress اختیاری‌اند و از Environment خوانده می‌شوند:

~~~dotenv
METAL_AI_WORDPRESS_BASE_URL=https://wordpress.example.com
METAL_AI_WORDPRESS_USERNAME=metal-ai-editor
METAL_AI_WORDPRESS_APPLICATION_PASSWORD=xxxx xxxx xxxx xxxx xxxx xxxx
METAL_AI_WORDPRESS_TIMEOUT_SECONDS=15
~~~

در محیط عملیاتی Application Password فقط روی HTTPS استفاده می‌شود. کلاینت redirect را دنبال نمی‌کند، بدنهٔ پاسخ را به اندازهٔ محدود می‌خواند و هیچ header یا credentialای را در خطاها و لاگ‌ها افشا نمی‌کند. متد کلاینت فقط `operation_id`، عنوان و محتوا می‌پذیرد؛ فیلد status از سمت برنامه قابل تعیین نیست.

برای جلوگیری از Draft تکراری پس از timeout، این پروژه به افزونهٔ همراه مخزن نیاز دارد: `wordpress-plugin/metal-intelligence-idempotency`. افزونه endpoint اختصاصی `/wp-json/metal-intelligence/v1/drafts` را فراهم می‌کند. رزرو عملیات و نگاشت نهایی در حالت autocommit انجام می‌شود و قفل نام‌دار MySQL درخواست‌های هم‌زمان با یک `operation_id` را serialize می‌کند؛ `wp_insert_post` داخل transaction دستی اجرا نمی‌شود، بنابراین hookهای WordPress و callbackهای ثالث در transactionای که افزونه بعداً rollback کند اجرا نخواهند شد. در صورت شکست بین درج پست و ذخیرهٔ نگاشت، retry همان operation را از meta خصوصی یا slug قطعی بازیابی می‌کند. افزونه وضعیت پست را در سمت سرور به `draft` محدود می‌کند؛ کلاینت عمومی `/wp/v2/posts` به‌عنوان مسیر جایگزین استفاده نمی‌شود.

برای نصب، پوشهٔ افزونه را در `wp-content/plugins` قرار دهید و آن را در پنل WordPress فعال کنید. افزونه جدول خودش را با InnoDB می‌سازد و پیش از هر درخواست موتور ذخیره‌سازی `wp_posts`، `wp_postmeta` و جدول افزونه را بررسی می‌کند؛ اگر هرکدام InnoDB نباشد یا قابل‌بررسی نباشد، endpoint با خطای امن متوقف می‌شود. این قفل نام‌دار به MySQL/MariaDB با پشتیبانی `GET_LOCK` نیاز دارد. برای Application Password یک کاربر اختصاصی با حداقل مجوز لازم بسازید. جزئیات قرارداد endpoint، بازیابی retry و مرز transaction hookها در `wordpress-plugin/README.md` آمده است.

عملیات هر مقاله در جدول `wordpress_publications` ثبت می‌شود. `operation_id` در retryها ثابت می‌ماند. timeout یا پاسخ مبهم به وضعیت `uncertain` می‌رود و درخواست بعدی با همان شناسه به endpoint idempotent ارسال می‌شود. موفقیت فقط وقتی ثبت می‌شود که WordPress شناسهٔ پست و وضعیت `draft` را تأیید کند.

پاسخ HTTP 409 تعارض مشخص و تکرارپذیر است (پستِ متصل به `operation_id` حذف شده یا دیگر Draft نیست) و به وضعیت نهایی `conflict` می‌رود، نه `uncertain`. retry با همان `operation_id` مجاز است و تا رفع تعارض در سمت WordPress دوباره 409 می‌گیرد. رسیدگی اپراتور: پستِ مربوط به `operation_id` را در WordPress بررسی کنید (بازگرداندن وضعیت پست به Draft یا پذیرش اینکه این انتشار کامل/ناممکن است) و سپس `publish-draft` را دوباره اجرا کنید. تکرار بی‌پایان در وضعیت `uncertain` رخ نمی‌دهد.

درخواست‌هایی که هرگز معتبر نخواهند بود (عنوان خالی، محتوای escape‌شدهٔ بیش از ۲ میلیون نویسه) پیش از ساخت رکورد عملیات با `InvalidPublicationRequestError` رد می‌شوند؛ رکوردی در وضعیت `creating` باقی نمی‌ماند و retry بی‌فایده انجام نمی‌شود. عنوان جایگزین (URL) نیز به سقف ۵۰۰ نویسهٔ endpoint کوتاه می‌شود.

سابقهٔ ممیزی بازبینی با حذف مقاله پاک نمی‌شود: کلید خارجی `article_review_events.article_id` از نوع `RESTRICT` است و حذف مقالهٔ دارای رویداد بازبینی در سطح دیتابیس رد می‌شود تا مسیر بایگانی یا حذف نرم رویدادها بعداً تعیین تکلیف شود.

فعال‌سازی افزونه روی WordPress واقعی، provision بازبین‌ها، اتصال به ارائه‌دهندهٔ هویت و آزمون end-to-end در محیط آزمایشی، مراحل استقرار هستند و با تست‌های محلی/CI جایگزین نمی‌شوند.

## آزمون پذیرش WordPress/MySQL

پشتهٔ آزمون پذیرش در `docker-compose.acceptance.yml` است: MySQL 8، WordPress با افزونهٔ `metal-intelligence-idempotency` (سوارشده از مخزن) و wp-cli. سناریوها در `tests/acceptance/test_wordpress_acceptance.py` هستند: ساخت Draft واقعی، retry با همان `operation_id` برگرداندن همان پست، درخواست‌های هم‌زمان فقط یک پست می‌سازند، تغییر وضعیت پست سمت سرور به 409 قطعی می‌رسد و پس از بازگرداندن وضعیت همان پست بازیابی می‌شود، و `operation_id` نامعتبر با 400 رد می‌شود.

اجرای محلی (روی هر ماشین دارای Docker):

~~~bash
docker compose -f docker-compose.acceptance.yml up -d --wait wordpress
docker compose -f docker-compose.acceptance.yml run --rm wpcli core install --url=http://127.0.0.1:8090 --title=Acceptance --admin_user=metal-ai --admin_password=acceptance-only-password --admin_email=metal-ai@example.test --skip-email
docker compose -f docker-compose.acceptance.yml run --rm wpcli --url=http://127.0.0.1:8090 plugin activate metal-intelligence-idempotency
docker compose -f docker-compose.acceptance.yml run --rm wpcli --url=http://127.0.0.1:8090 rewrite structure '/%postname%/'
docker compose -f docker-compose.acceptance.yml run --rm wpcli --url=http://127.0.0.1:8090 rewrite flush --hard
APP_PASSWORD=$(docker compose -f docker-compose.acceptance.yml run --rm wpcli --url=http://127.0.0.1:8090 user application-password create metal-ai acceptance --porcelain)
export METAL_AI_ACCEPTANCE_BASE_URL=http://127.0.0.1:8090
export METAL_AI_ACCEPTANCE_USERNAME=metal-ai
export METAL_AI_ACCEPTANCE_APPLICATION_PASSWORD="$APP_PASSWORD"
export METAL_AI_ACCEPTANCE_WPCLI="docker compose -f docker-compose.acceptance.yml run --rm wpcli"
uv run --locked pytest -q tests/acceptance
~~~

بدون این متغیرهای محیطی، آزمون‌های یکپارچه skip می‌شوند؛ آزمون‌های واحدِ محافظ URL همیشه اجرا می‌شوند. اگر `METAL_AI_ACCEPTANCE_BASE_URL` تنظیم شده باشد ولی مقصد IP عددی loopback با HTTP و پورت صریح نباشد، collection آزمون فوراً با خطا متوقف می‌شود و هیچ درخواست شبکه‌ای ارسال نمی‌کند. job مستقل `acceptance` در CI همین پشته را روی GitHub Actions بالا می‌آورد.

**حالت loopback ناامن:** استثنای HTTP فقط برای آزمون محلی است و تنها IP عددی loopback (`127.0.0.0/8` یا `::1`) با پورت صریح را می‌پذیرد؛ نام‌هایی مانند `localhost`، مقصدهای HTTPS خارجی، URL دارای userinfo/path/query/fragment و هر مقصد غیر-loopback رد می‌شوند. پورت Docker نیز فقط روی `127.0.0.1` میزبان منتشر می‌شود. این استثنا هرگز برای محیط تولید نیست؛ تولید فقط HTTPS است.

## دریافت امن وب

تابع `fetch_url` فقط URLهای HTTP(S) معتبر را می‌پذیرد. نام میزبان با DNS به رکوردهای A و AAAA resolve می‌شود؛ وجود حتی یک IP غیرعمومی باعث رد مقصد می‌شود و اتصال مستقیماً به IP عمومی اعتبارسنجی‌شده pin می‌شود. در HTTPS، نام میزبان اصلی برای SNI و بررسی گواهی TLS حفظ می‌شود. هر redirect از ابتدا resolve و اعتبارسنجی می‌شود.

مهلت کلی دریافت شامل اتصال TCP، مذاکرهٔ TLS، دریافت status و headerها و خواندن بدنهٔ پاسخ است. watchdog در صورت پایان مهلت socket فعال را قطع می‌کند. اندازهٔ پاسخ، تعداد redirectها و User-Agent محدودند. هدرهای framing تکراری یا مبهم رد می‌شوند؛ Content-Length نامعتبر، پاسخ ناقص و محتوای فشردهٔ اعلام‌نشده نیز پذیرفته نمی‌شوند.

اعتبارسنجی IP علاوه بر محدوده‌های غیرعمومی، multicast، IPv4-mapped IPv6، prefixهای استاندارد NAT64 شناخته‌شده، Teredo و 6to4 حاوی IPv4 غیرعمومی را نیز بررسی می‌کند. مقصدهای زیرساختی شناخته‌شده‌ای که ممکن است با IP ظاهراً عمومی در شبکهٔ ابری به‌صورت داخلی route شوند نیز مسدودند: Azure WireServer یعنی `168.63.129.16` و endpointهای خصوصی IBM Cloud در `161.26.0.0/16` و `166.8.0.0/14`. در محیط عملیاتی باید کنترل خروجی شبکه (egress firewall) نیز دسترسی به شبکه‌های خصوصی، link-local و مقصدهای داخلی را مسدود کند. اعتبارسنجی برنامه جایگزین سیاست شبکه نیست.

مقادیر پیش‌فرض `fetch_url`: سقف بدنهٔ پاسخ ۲٬۰۰۰٬۰۰۰ بایت، مهلت کلی ۱۵ ثانیه و حداکثر ۵ redirect است. محتوای دریافت‌شده همچنان دادهٔ غیرقابل‌اعتماد محسوب می‌شود.

## آزمون‌ها و CI

آزمون‌ها علاوه بر mockهای DNS و HTTP، از socket واقعی روی loopback برای بررسی پاسخ ناقص، پاسخ تدریجی و TLS handshake معطل‌شده استفاده می‌کنند. CI قالب کد، Migrationهای PostgreSQL، تطابق مدل و Schema، بررسی اتصال و مجموعهٔ تست‌ها را اجرا می‌کند. Job اجباری `test` پس از `acceptance` اجرا می‌شود و در صورت شکست یا لغو پذیرش WordPress/MySQL عمداً fail می‌شود؛ بنابراین با الزام فعلی check با نام `test`، آزمون پذیرش نیز شرط ادغام است. افزونهٔ PHP نیازمند آزمون استقرار روی WordPress آزمایشی است و سبز شدن CI پایتون به‌تنهایی آن را تأیید نمی‌کند.


## اتصال به API سازگار با OpenAI

برای فعال‌کردن تحلیل واقعی، متغیرهای زیر را در secret store محیط اجرا تنظیم کنید (کلید را در Git یا فایل نمونه ثبت نکنید):

~~~dotenv
METAL_AI_AI_PROVIDER=openai-compatible
METAL_AI_AI_MODEL=gpt-4.1-mini
METAL_AI_AI_API_KEY=<secret>
METAL_AI_AI_BASE_URL=https://api.openai.com/v1
METAL_AI_AI_TIMEOUT_SECONDS=45
METAL_AI_AI_MAX_OUTPUT_TOKENS=4096
METAL_AI_AI_MAX_INPUT_TOKENS=12000
METAL_AI_AI_MAX_REQUESTS_PER_MINUTE=30
METAL_AI_AI_MAX_CONCURRENT_REQUESTS=4
METAL_AI_AI_PER_RUN_SPEND_LIMIT_USD=<numeric-budget>
METAL_AI_AI_ROLLING_SPEND_LIMIT_USD=<numeric-budget>
METAL_AI_AI_ROLLING_WINDOW_DAYS=30
METAL_AI_AI_INPUT_PRICE_PER_MILLION_USD=<current-provider-price>
METAL_AI_AI_OUTPUT_PRICE_PER_MILLION_USD=<current-provider-price>
~~~

سپس فرمان زیر را اجرا کنید:

~~~bash
uv run --locked python -m metal_intelligence ai-analyze --article-id <uuid>
# یا برای batch محدود:
uv run --locked python -m metal_intelligence ai-analyze --limit 10
~~~

Adapter از مسیر استاندارد `POST /chat/completions` و خروجی JSON استفاده می‌کند و برای endpointهای سازگار دیگر می‌توان `METAL_AI_AI_BASE_URL` را تغییر داد. آدرس endpoint باید HTTPS باشد. redirectهای خودکار دنبال نمی‌شوند تا `Authorization` و دادهٔ مقاله به مقصد دیگر منتقل نشوند. خروجی analysis و relation با validator مشترک contract بررسی می‌شود. هر درخواست single-shot است و retry خودکار ندارد؛ اگر timeout رخ دهد، ممکن است provider درخواست را پردازش کرده باشد، بنابراین تکرار خودکار می‌تواند هزینهٔ مضاعف ایجاد کند. خطاها فقط به‌صورت نوع امن گزارش می‌شوند و بدنهٔ پاسخ، prompt، متن مقاله و کلید API در log چاپ نمی‌شوند.

**مرز حقوقی و داده:** Provider خارجی فقط پس از تأیید انسانی و وجود مبنای `licensed`، `permission`، `fair_use`، `public_domain` یا گزیدهٔ معتبر `excerpt_only` قابل استفاده است. برای مبنای `excerpt_only` فقط بخش تأییدشده و provenance آن درخواستی است؛ title اصلی و متن خارج از محدوده کنار گذاشته می‌شوند. خروجی متنی باید یک span contiguous verbatim از همان گزیده باشد؛ `translated_title` و `extracted_data` غیرمجاز و دلیل رابطه نیز فقط می‌تواند از excerpt مربوط نقل‌قول verbatim باشد. نسخهٔ policy در input hash تحلیل‌های قدیمی excerpt-only را invalid می‌کند. قبل از فعال‌سازی، سیاست نگهداری داده، محل پردازش، شرایط سرویس و مجوز ارسال محتوای منبع را بررسی کنید.

کنترل عملیاتی: پیش از هر درخواست خارجی، رزرو تراکنشی در PostgreSQL سقف نرخ، هم‌زمانی، هزینهٔ batch و هزینهٔ rolling را کنترل می‌کند. حداکثر prompt/completion tokens و قیمت هر یک از پنل provider تنظیم می‌شوند؛ نبود قیمت یا usage موجب fail-closed است. usage واقعی به‌صورت token و هزینهٔ redacted ثبت می‌شود. خطای مبهم، رزرو هزینه را به‌عنوان uncertain نگه می‌دارد تا هزینهٔ نامعلوم دوباره مصرف‌پذیر نشود. همچنان محدودیت hard spend را در خود پنل provider نیز فعال کنید؛ کنترل application جای سقف provider را نمی‌گیرد. Provider پیش‌فرض همچنان `mock` است و هیچ تماس خارجی بدون تنظیم صریح `METAL_AI_AI_PROVIDER=openai-compatible` انجام نمی‌شود.


## تکمیل سخت‌سازی تولید

### هویت بازبین با OIDC

در محیط تولید، فرمان review فقط وقتی اجرا می‌شود که متغیر METAL_AI_OIDC_ID_TOKEN حاوی یک ID token کوتاه‌عمر معتبر باشد و تنظیمات METAL_AI_OIDC_ISSUER و METAL_AI_OIDC_AUDIENCE تعریف شده باشند. Verifier فقط RS256 را می‌پذیرد، کلید را از JWKS ارائه‌شده در metadata issuer با HTTPS می‌گیرد و امضا، issuer، audience، azp در حالت چند audience، exp، iat، nbf، subject و نقش را بررسی می‌کند. نقش پیش‌فرض reviewer است و claim آن پیش‌فرض roles؛ این دو با METAL_AI_OIDC_REQUIRED_ROLE و METAL_AI_OIDC_ROLES_CLAIM قابل تنظیم‌اند. Reviewer باید جداگانه توسط اپراتور ثبت و فعال شده باشد. مسیر issuer/subject خام فقط در CLI غیرتولیدی مجاز است و در تولید رد می‌شود.

~~~bash
# توکن کوتاه‌عمر را از جریان OIDC مورداعتماد بگیرید و فقط در محیط تزریق کنید.
export METAL_AI_OIDC_ID_TOKEN="$SHORT_LIVED_ID_TOKEN"
uv run --locked python -m metal_intelligence review \
  --article-id <uuid> --decision approve --legal-basis excerpt_only
~~~

Provision بازبین همچنان عملیات اپراتور/مدیر است، نه API عمومی:

~~~bash
uv run --locked python -m metal_intelligence reviewer-register \
  --issuer "$METAL_AI_OIDC_ISSUER" --subject "$REVIEWER_SUBJECT" \
  --display-name "Reviewer"
~~~

برای ثبت محدودهٔ مجاز دقیق، offsetها از متن استخراج‌شدهٔ ذخیره‌شده و به‌صورت ابتدا-شامل/انتها-غیرشامل هستند:

~~~bash
uv run --locked python -m metal_intelligence excerpt-approve \
  --article-id <uuid> --start-offset 120 --end-offset 640
~~~

### سقف مصرف AI

Provider خارجی نیازمند قیمت ورودی و خروجی به ازای یک میلیون token، سقف input/output token، سقف درخواست در دقیقه، هم‌زمانی، سقف هزینهٔ هر run و سقف rolling است. این مقادیر با prefix METAL_AI_AI_ در .env یا secret/config store قرار می‌گیرند. مقادیر `<current-provider-price>` و بودجه‌ها placeholder هستند و باید پیش از اجرا با قیمت جاری همان مدل/منطقه و سقف‌های واقعی جایگزین شوند؛ بدون قیمت یا با usage ناقص درخواست رد می‌شود. PostgreSQL row lock هماهنگ‌کنندهٔ مشترک بین processهاست؛ ledger فقط شناسهٔ مقاله/run، provider/model، تعداد token، هزینه، وضعیت رزرو و خطای امن را ذخیره می‌کند و هیچ prompt یا متن مقاله‌ای در آن ثبت نمی‌شود.

### عملیات و پاسخ به رخداد

- پردازش خارجی فقط با PostgreSQL فعال می‌شود؛ در SQLite کنترل‌های توزیع‌شده قابل تضمین نیستند و Provider fail-closed می‌شود.
- پیش از فعال‌سازی، اجرای migration تا revision 20261220_0009 و بررسی وجود جدول‌های ai_provider_controls و ai_usage_events اجباری است.
- کلید AI و credentialهای OIDC را فقط در secret manager قرار دهید؛ token بازبین کوتاه‌عمر است و نباید در آرگومان command یا log قرار گیرد.
- در رخداد افشای کلید، ابتدا provider را به mock تغییر دهید یا provider خارجی را از deployment بردارید، سپس کلید را در پنل provider revoke/rotate کنید و دسترسی OIDC بازبین مشکوک را غیرفعال کنید.
- رویدادهای uncertain در ai_usage_events را پیش از بازگشت به ترافیک بررسی کنید. هزینهٔ رزروشدهٔ آن‌ها عمداً در سقف rolling باقی می‌ماند؛ آن را دستی پاک یا صفر نکنید مگر با تطبیق billing واقعی provider.
- اگر قیمت مدل تغییر کرد، پردازش خارجی را متوقف کنید، قیمت‌ها و سقف‌ها را اصلاح کنید و فقط پس از بررسی سقف provider دوباره فعال کنید.
- قبل از اتصال پشت HTTP عمومی، علاوه بر این CLI، باید endpoint احراز هویت‌شده، CSRF/rate controls، مدیریت session و مانیتورینگ عملیاتی در لایهٔ وب طراحی و آزموده شود؛ این مخزن در حال حاضر API عمومی review ندارد.
