# استقرار کانتینری METAL INTELLIGENCE AI

مخزن یک CLI/Worker عملیاتی دارد و وب‌اپلیکیشن یا API عمومی ندارد. بستهٔ زیر برای اجرای self-hosted با Docker Compose است: PostgreSQL 16، بررسی UTF8، Migration، Worker زمان‌بندی‌شده و اجرای غیر root. هیچ پورتی از PostgreSQL روی میزبان منتشر نمی‌شود.

## پیش‌نیازها

- Linux با Docker Engine و Docker Compose v2.33.1 یا جدیدتر (برای انتخاب صریح gateway شبکهٔ egress).
- ذخیره‌سازی پایدار برای PostgreSQL و backup خارج از میزبان.
- دسترسی HTTPS خروجی به منابع خبری و در صورت پیکربندی، WordPress، IdP و AI provider.
- سیاست firewall خروجی برای مسدودکردن شبکه‌های خصوصی، link-local و سرویس‌های metadata. فیلتر SSRF برنامه جایگزین firewall نیست.

## ۱. ساخت فایل‌های محیطی

از ریشهٔ مخزن اجرا کنید:

```bash
cp .env.production.example .env.production
cp .env.application.example .env.application
DB_PASSWORD="$(openssl rand -hex 32)"
sed -i "s/CHANGE_ME_DB_PASSWORD/$DB_PASSWORD/g" .env.production
chmod 600 .env.production .env.application
```

پسورد دیتابیس به‌صورت hex تولید می‌شود تا در DSN نیاز به URL-encoding نداشته باشد. مقدار POSTGRES_PASSWORD و رمز داخل METAL_AI_DATABASE_URL باید یکسان بمانند. فایل‌های واقعی محیط در Git ignore هستند.

تنظیمات Worker را در .env.application بازبینی کنید. حالت پیش‌فرض AI برابر mock است و هیچ درخواست خارجی ارسال نمی‌کند. فعال‌کردن Provider خارجی نیازمند مجوز حقوقی/داده، قیمت جاری مدل، بودجهٔ هر اجرا، بودجهٔ rolling و سقف سخت هزینه در پنل Provider است.

برای WordPress هر سه مقدار URL، username و application password باید با هم تنظیم شوند و URL تولید باید HTTPS باشد. برای بازبینی تولیدی، OIDC issuer و audience را با IdP مورد اعتماد تکمیل کنید. توکن کوتاه‌عمر بازبین را هرگز در فایل محیطی ذخیره نکنید.

## ۲. اعتبارسنجی و راه‌اندازی

ابتدا Compose را اعتبارسنجی کنید:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml config --quiet
```

سپس دیتابیس، migration و worker را بالا بیاورید:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml up -d --build
docker compose --env-file .env.production -f docker-compose.production.yml ps
docker compose --env-file .env.production -f docker-compose.production.yml logs --tail=100 migrate worker
```

سرویس migrate تا آماده‌شدن PostgreSQL صبر می‌کند، db-check را اجرا می‌کند، Migrationها را تا head بالا می‌آورد و alembic check را انجام می‌دهد. Worker فقط پس از موفقیت Migration شروع می‌شود. در هر چرخه فرمان worker اجرا و سپس به‌اندازهٔ METAL_AI_WORKER_LOOP_INTERVAL_SECONDS مکث می‌کند. ثبت Source در هر schedule slot یکتا است؛ فاصلهٔ slot با METAL_AI_WORKER_POLL_INTERVAL_MINUTES کنترل می‌شود.

اگر Migration شکست خورد، Worker شروع نمی‌شود. برای اجرای دستی migration:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml run --rm --no-deps migrate
```

## ۳. افزودن Source و عملیات CLI

تمام فرمان‌های اپراتوری را در کانتینر Worker اجرا کنید:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml exec worker \\
  python -m metal_intelligence source-add --name "Mining News" --url "https://example.com/feed.xml" --kind feed
```

فرمان تحلیل AI از ingestion جداست؛ برای زمان‌بندی آن، سرویس اختیاری `ai-analyzer` در بخش بعد را فعال کنید. این سرویس فقط با Provider خارجی و تنظیم کامل هزینه اجرا می‌شود و گیت حقوقی/بازبینی انسانی را دور نمی‌زند:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml exec worker \\
  python -m metal_intelligence ai-analyze --limit 10
```

خروجی mock ترجمه یا تحلیل واقعی نیست؛ فقط مسیر نرم‌افزار را آزمایش می‌کند. برای review یا excerpt approval، توکن ID کوتاه‌عمر را از IdP بگیرید و فقط به همان اجرای CLI تزریق کنید؛ از ثبت توکن در history یا آرگومان command خودداری کنید. WordPress فقط Draft می‌سازد و مسیر انتشار خودکار عمومی وجود ندارد.

## ۴. تحلیل زمان‌بندی‌شدهٔ AI (اختیاری)

تحلیل خودکار از ingestion جداست تا هیچ مقاله‌ای پیش از بازبینی انسانی و کنترل حقوق محتوا به Provider خارجی فرستاده نشود. سرویس AI فقط با profile مستقل فعال می‌شود و در حالت پیش‌فرض Compose اجرا نمی‌شود.

پیش از فعال‌سازی، `METAL_AI_AI_PROVIDER=openai-compatible`، نام مدل، API key، قیمت ورودی/خروجی و سقف هزینهٔ هر چرخه و rolling را در Secret Manager یا فایل `.env.application` تنظیم کنید. اگر Provider برابر `mock` باشد یا تنظیم مالی ناقص باشد، سرویس fail-closed می‌شود و اجرا را آغاز نمی‌کند.

برای فعال‌کردن سرویس:

```bash
docker compose --profile ai --env-file .env.production -f docker-compose.production.yml up -d --build
```

سرویس هر بار حداکثر `METAL_AI_AI_MAX_ARTICLES_PER_CYCLE` مقالهٔ فاقد تحلیل معتبر یا دارای تحلیل stale را بررسی می‌کند. Provider خارجی در لایهٔ برنامه فقط مقاله‌های تأییدشده با مبنای حقوقی مجاز را می‌پذیرد؛ برای `excerpt_only` فقط گزیدهٔ دقیق تأییدشده ارسال می‌شود. هیچ وضعیت بازبینی یا WordPress را تغییر نمی‌دهد و هیچ انتشار عمومی ایجاد نمی‌کند.

برای مشاهدهٔ log:

```bash
docker compose --profile ai --env-file .env.production -f docker-compose.production.yml logs -f ai-analyzer
```

سرویس AI را می‌توان مستقل متوقف کرد، بدون آنکه دریافت خبر متوقف شود:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml stop ai-analyzer
```

## ۵. پایش، backup و توقف

```bash
docker compose --env-file .env.production -f docker-compose.production.yml logs -f worker
docker compose --env-file .env.production -f docker-compose.production.yml ps
docker compose --env-file .env.production -f docker-compose.production.yml stop worker
docker compose --env-file .env.production -f docker-compose.production.yml start worker
```

خروجی چرخهٔ Worker شامل شمارنده‌های enqueue/succeeded/retried/failed/lease_lost است. برای هشدار عملیاتی، logها را به سامانهٔ مانیتورینگ میزبان ارسال کنید.

Backup سازگار با PostgreSQL:

```bash
mkdir -p backups
docker compose --env-file .env.production -f docker-compose.production.yml exec -T db \\
  sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "backups/metal-intelligence-$(date -u +%Y%m%dT%H%M%SZ).sql"
```

Backup حساس است؛ دسترسی و نگهداری آن را محدود کنید و بازیابی را دوره‌ای در محیط جداگانه آزمایش کنید. برای توقف کامل از down استفاده کنید؛ از down -v استفاده نکنید، چون volume دیتابیس را حذف می‌کند.

## مرز استقرار

این بسته مسیر اجرای self-hosted را فراهم می‌کند؛ اما production واقعی فقط پس از provision میزبان، تنظیم DNS/firewall، backup خارج از میزبان، WordPress واقعی، IdP، Secretها، سیاست حقوق محتوا و آزمون smoke در مقصد قابل اعلام است. این مخزن وب‌سرور ندارد و نباید port عمومی برای آن باز شود.
