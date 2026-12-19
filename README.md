# METAL INTELLIGENCE AI

سامانه‌ای قابل‌پیکربندی برای رصد اخبار و مقالات حوزه معدن، مواد، فلزات و صنایع وابسته.

## وضعیت فعلی

هستهٔ فعلی شامل دریافت امن HTTP(S)، استخراج HTML، مدل‌های Article و Source، ثبت بازبینی انسانی، اتصال محدودشده به WordPress Draft و صف پایدار PostgreSQL برای دریافت RSS/Atom و صفحات HTML است.

این پروژه هنوز محصول عملیاتی کامل نیست: پنل مدیریتی، API مدیریت منابع، Robots.txt، rate limiting per-host، موتور AI، خلاصه‌سازی، مانیتورینگ عملیاتی و فرایند استقرار/بازیابی production در مراحل بعدی قرار دارند.

## اصول غیرقابل‌مذاکره

- WordPress فقط پس از تأیید انسانی محتوایی و حقوقی، و فقط با وضعیت **Draft** دریافت‌کنندهٔ محتواست.
- ایجاد Draft به‌معنای انتشار عمومی نیست؛ وضعیت Article، وضعیت Review و وضعیت عملیات WordPress مستقل‌اند.
- خلاصه و description داخل RSS/Atom متن مقاله محسوب نمی‌شوند؛ متن از صفحهٔ HTML اصلی استخراج می‌شود.
- محتوای دریافت‌شده از وب دادهٔ غیرقابل‌اعتماد است و هرگز به‌عنوان دستورالعمل اجرا نمی‌شود.
- دریافت وب فقط از مسیر Fetcher امن انجام می‌شود؛ parser فید و extractor هیچ downloader شبکه‌ای ندارند.
- مقصدهای محلی و خصوصی حتی پس از redirect مسدود می‌شوند؛ DNS در هر hop دوباره بررسی و socket به IP اعتبارسنجی‌شده pin می‌شود.
- Jobها باید در برابر اجرای مجدد، رقابت چند Worker و crash فرایند ایمن باشند.
- اسرار و URLهای حاوی query محرمانه نباید در log، پیام خطا یا خروجی CLI چاپ شوند.
- حذف Article دارای سابقهٔ Review یا Publication و حذف Source دارای Article/Job از طریق FKهای RESTRICT مسدود است؛ حذف Aliasهای وابسته به Article مجاز به cascade است.
- تغییر Schema فقط از طریق Alembic Migration انجام می‌شود.
- سبز بودن CI فقط همان مسیرهای آزموده‌شده را تأیید می‌کند؛ جایگزین تست عملیاتی یا ممیزی امنیتی نیست.

## نیازمندی‌ها

- Python 3.12 یا بالاتر
- PostgreSQL 16 یا سازگار
- کدگذاری دیتابیس PostgreSQL باید UTF8 باشد؛ SQL_ASCII پشتیبانی نمی‌شود.

ساخت دیتابیس جدید با کدگذاری UTF8:

~~~sql
CREATE DATABASE metal_intelligence
    WITH ENCODING 'UTF8'
    TEMPLATE template0;
~~~

## راه‌اندازی محیط توسعه

ابتدا uv نسخهٔ 0.13.17 را نصب کنید:

~~~bash
pipx install uv==0.13.17
uv sync --locked --extra dev
cp .env.example .env
~~~

سپس مقدار METAL_AI_DATABASE_URL را در .env تنظیم کنید. این فایل در Git ثبت نمی‌شود.

اجرای migrationها و بررسی پایگاه داده:

~~~bash
uv run --locked alembic upgrade head
uv run --locked alembic check
uv run --locked python -m metal_intelligence db-check
~~~

## فرمان‌ها

| کار | فرمان |
|---|---|
| اجرای تست‌ها | uv run --locked pytest -q |
| اجرای lint | uv run --locked ruff check . |
| بررسی قالب | uv run --locked ruff format --check . |
| اجرای یک چرخهٔ صف پایدار | uv run --locked python -m metal_intelligence worker |
| محدود کردن تعداد Jobهای چرخه | uv run --locked python -m metal_intelligence worker --max-jobs 10 |
| اجرای Worker قدیمی و بدون صف پایدار | uv run --locked python -m metal_intelligence worker-once |
| ثبت بازبین | uv run --locked python -m metal_intelligence reviewer-register --issuer <issuer> --subject <subject> --display-name <name> |
| تصمیم Review | uv run --locked python -m metal_intelligence review --article-id <uuid> --issuer <issuer> --subject <subject> --decision approve --legal-basis <basis> |
| ایجاد WordPress Draft | uv run --locked python -m metal_intelligence publish-draft --article-id <uuid> |

فرمان worker یک چرخهٔ کوتاه اجرا می‌کند و daemon دائمی یا scheduler داخلی نیست. آن را می‌توان از cron یا systemd timer مثلاً هر ۳۰ ثانیه فراخوانی کرد. اجرای دوباره در همان schedule slot Job تکراری ایجاد نمی‌کند.

## دریافت امن وب

تابع fetch_url فقط URLهای HTTP(S) معتبر را می‌پذیرد. نام میزبان با DNS به رکوردهای A و AAAA resolve می‌شود؛ وجود IP غیرعمومی باعث رد مقصد می‌شود و اتصال مستقیماً به IP عمومی اعتبارسنجی‌شده pin می‌شود. در HTTPS نام میزبان اصلی برای SNI و بررسی گواهی TLS حفظ می‌شود. هر redirect از ابتدا resolve و اعتبارسنجی می‌شود.

مهلت کلی دریافت شامل اتصال TCP، مذاکرهٔ TLS، دریافت status و headerها و خواندن بدنهٔ پاسخ است. اندازهٔ پاسخ، تعداد redirectها و User-Agent محدودند. پاسخ ناقص، framing مبهم و محتوای فشردهٔ اعلام‌نشده پذیرفته نمی‌شوند.

اعتبارسنجی IP علاوه بر محدوده‌های غیرعمومی، multicast، IPv4-mapped IPv6، prefixهای استاندارد NAT64 شناخته‌شده، Teredo و 6to4 حاوی IPv4 غیرعمومی را نیز بررسی می‌کند. endpointهای زیرساختی شناخته‌شدهٔ ابری که ممکن است با IP ظاهراً عمومی به‌صورت داخلی route شوند نیز مسدودند. اعتبارسنجی برنامه جایگزین سیاست egress firewall نیست؛ محیط عملیاتی باید دسترسی خروجی به شبکه‌های خصوصی، link-local و مقصدهای داخلی را نیز مسدود کند.

مقادیر پیش‌فرض fetch_url: حداکثر بدنهٔ ۲٬۰۰۰٬۰۰۰ بایت، مهلت کلی ۱۵ ثانیه و حداکثر ۵ redirect. Feed parser سقف ۲٬۰۰۰٬۰۰۰ بایت و ۱۰۰ ورودی دارد.

## دریافت RSS و Atom

ماژول parse_feed فقط bytes دریافتی را می‌پذیرد. URL فید هرگز به feedparser داده نمی‌شود؛ دریافت فید فقط از مسیر fetch_url انجام می‌شود. parser از RSS و Atom پشتیبانی می‌کند، لینک‌های نسبی را نسبت به URL نهایی Feed resolve می‌کند، ورودی‌های تکراری را حذف می‌کند و URLهای غیر HTTP(S) را نمی‌پذیرد.

DTD و ENTITY، XML خراب، payload خالی، Feed بزرگ‌تر از ۲ MB و Feed دارای بیش از ۱۰۰ ورودی رد می‌شوند. فقط تاریخ انتشار publication پذیرفته می‌شود؛ updated یا زمان دریافت جایگزین آن نیستند. تاریخ بدون timezone به‌صورت NULL باقی می‌ماند.

description و summary فید برای ساخت متن مقاله استفاده نمی‌شوند. Worker برای هر ورودی صفحهٔ اصلی را از طریق Fetcher امن دریافت و سپس آن را استخراج می‌کند. اگر Source مستقیماً یک صفحهٔ HTML باشد، همان پاسخ دریافت‌شده پردازش می‌شود و درخواست شبکهٔ دوم ساخته نمی‌شود. Feedهای mislabelled با تشخیص نوع محتوا و ریشهٔ XML از HTML تفکیک می‌شوند.

## Article، Canonical URL و Deduplication

جدول articles مدل جاری سامانه است و با مدل قدیمی PR #2 جایگزین نشده است:

- requested_url: URLای که برای دریافت مقاله درخواست شده است.
- url: URL نهایی پس از redirect؛ قید یکتای سراسری دارد.
- extracted_text: متن استخراج‌شده از صفحهٔ HTML، نه summary فید.
- published_at: تاریخ انتشار قابل‌اعتماد و timezone-aware؛ در نبود شواهد NULL می‌ماند.
- content_hash: SHA-256 متن استخراج‌شده.
- status: چرخهٔ دریافت/استخراج Article؛ مقادیر فعلی new، extracted و published هستند.

جدول article_url_aliases URLهای ورودی جایگزین را به Article موجود نگاشت می‌کند. اگر چند Feed یا Source به یک URL نهایی redirect شوند، قید یکتای articles.url از ثبت Article تکراری جلوگیری می‌کند و aliasها برای اجرای بعدی حفظ می‌شوند. محتوای Article دارای وضعیت extracted یا published در اجرای مجدد بازنویسی نمی‌شود.

استخراج HTML از FetchResponse دریافت‌شده انجام می‌شود. Trafilatura فقط بایت‌های پاسخ را پردازش می‌کند و هیچ تابع downloader شبکه‌ای فراخوانی نمی‌شود. response.final_url صرفاً context استخراج است؛ URL اصلی مقاله از ورودی Feed/Source نگهداری می‌شود و rel=canonical صفحه به‌تنهایی URL اصلی یا کلید Deduplication را تغییر نمی‌دهد.

## صف پایدار PostgreSQL

جدول ingestion_jobs هر Source فعال را در schedule slotهای زمان‌بندی‌شده ثبت می‌کند. قید یکتایی (source_id, scheduled_for) enqueue هم‌زمان و تکراری را مهار می‌کند.

- Claim با SELECT ... FOR UPDATE SKIP LOCKED انجام می‌شود؛ چند Worker می‌توانند Jobهای متفاوت را هم‌زمان بردارند.
- افزایش attempts، ایجاد lease و تغییر وضعیت به running در یک تراکنش انجام می‌شود.
- attempts نقش fencing token نسل Job را دارد؛ heartbeat و نهایی‌سازی فقط برای Job، وضعیت و attempt فعلی مجازند.
- heartbeat با Session مستقل تقریباً هر یک‌سوم lease آن را تمدید می‌کند. شکست heartbeat یا از دست رفتن مالکیت، Worker را از ثبت اثر جانبی بازمی‌دارد.
- شبکه و استخراج بیرون از تراکنش نوشتن انجام می‌شوند. هنگام ذخیره، ابتدا ردیف Job با FOR UPDATE قفل و مالکیت/lease دوباره بررسی می‌شود؛ Article، aliasها و وضعیت نهایی Job در همان تراکنش commit می‌شوند.
- Job منقضی‌شده با attempts باقی‌مانده قابل reclaim است. Reaper، Job منقضی‌شده‌ای را که تمام تلاش‌ها را مصرف کرده به وضعیت نهایی failed منتقل می‌کند.
- retry پیش‌فرض سه تلاش با backoff نمایی ۳۰ ثانیه و سقف یک ساعت دارد. خطاها فقط با نام کلاس ذخیره می‌شوند؛ متن exception، URL و محتوای response ذخیره نمی‌شوند.
- timeout هر دریافت حداکثر ۱۵ ثانیه و timeout کل Job به‌طور پیش‌فرض ۳۰۰ ثانیه است. timeout درخواست از زمان باقی‌ماندهٔ Job بیشتر نمی‌شود.

تنظیمات Worker از طریق متغیرهای METAL_AI_WORKER_* در .env قابل تغییرند: فاصلهٔ schedule، حداکثر تلاش‌ها، lease، timeout کلی Job و backoff. در این مرحله Worker دائمی، API مدیریت منابع، Robots.txt و rate limiting per-host پیاده‌سازی نشده‌اند.

## Review و WordPress Draft

بازبینی انسانی و مبنای حقوقی انتشار مستقل از استخراج هستند. تأیید بدون مبنای حقوقی معتبر مجاز نیست. excerpt_only تا زمانی که مسیر تأیید و انتشار excerpt پیاده‌سازی نشود، مانع انتشار متن کامل است.

Publisher فقط WordPress Draft ایجاد می‌کند. وضعیت Article، رویدادهای Audit Review و وضعیت WordPressPublication مستقل‌اند. ایجاد Draft به معنی public publish نیست و در این مرحله مسیر خودکار انتشار عمومی وجود ندارد.

حذف Source دارای Article یا Job با FK از نوع RESTRICT مسدود است. حذف Article دارای سابقهٔ Review یا Publication نیز مسدود است تا سابقهٔ حقوقی/عملیاتی از بین نرود. Aliasها دادهٔ وابسته‌اند و در صورت حذف مجاز Article می‌توانند cascade شوند؛ Articleهای دارای سوابق مهم در مسیر عادی حذف نمی‌شوند.

## محدودیت‌های باقی‌مانده

- Robots.txt و rate limiting per-host هنوز اضافه نشده‌اند.
- API یا پنل مدیریت Sourceها، دسته‌ها و زمان‌بندی‌ها وجود ندارد.
- موتور AI، تشخیص ارتباط موضوعی، استخراج entity و خلاصه‌سازی فارسی هنوز پیاده‌سازی نشده‌اند.
- سیاست مجوز تصویر و انتخاب تصویر مجاز کامل نشده است.
- سامانهٔ مانیتورینگ، Backup/Restore و استقرار production هنوز آماده نیستند.

## آزمون و CI

CI شامل lint/format، PostgreSQL Migration upgrade/downgrade/re-upgrade، alembic check، تست‌های واحد، تست‌های یکپارچگی PostgreSQL و WordPress/MySQL acceptance واقعی به‌همراه PHP lint است. تست‌های PostgreSQL برای SKIP LOCKED و enqueue رقابتی فقط در CI با TEST_DATABASE_URL اجرا می‌شوند.

موفقیت این تست‌ها فقط رفتارهای پوشش‌داده‌شده را تأیید می‌کند و معادل تست end-to-end کل سامانه در محیط production نیست.
