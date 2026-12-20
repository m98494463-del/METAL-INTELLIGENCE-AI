"""فرمان‌های برنامه: سلامت سیستم، Worker و نقطه‌های ورود گردش بازبینی/انتشار.

ثبت بازبین و تصمیم بازبینی عملیات اپراتور سیستم‌اند؛ این فرمان‌ها جانشین
احراز هویت کاربر نهایی نیستند. هویت بازبین باید از claims تأییدشدهٔ
ارائه‌دهندهٔ هویت گرفته شود و مسئولیت صحت آن با اپراتور اجراکننده است.
اعتبارنامه‌های WordPress فقط از متغیرهای محیطی خوانده می‌شوند و هرگز
در خروجی چاپ نمی‌شوند.
"""

import argparse
import os
import sys
import uuid

from sqlalchemy import text

from metal_intelligence.config import get_settings
from metal_intelligence.db.session import create_database_engine, create_session_factory
from metal_intelligence.worker import run_once


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="metal-intelligence")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("db-check", help="بررسی اتصال PostgreSQL و UTF8 بودن server_encoding")

    queue_worker_parser = subparsers.add_parser(
        "worker",
        help="enqueue و پردازش Jobهای پایدار منابع page و feed",
    )
    queue_worker_parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        help="سقف تعداد Jobهای پردازش‌شده در این چرخه",
    )

    worker_parser = subparsers.add_parser("worker-once", help="یک دور پردازش منابع فعال")
    worker_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="سقف تعداد منابع پردازش‌شده در این دور",
    )

    source_parser = subparsers.add_parser(
        "source-add", help="ثبت منبع صفحه یا منبع feed (RSS/Atom)"
    )
    source_parser.add_argument("--name", required=True, help="نام نمایشی منبع")
    source_parser.add_argument("--url", required=True, help="URL صفحه یا feed (فقط HTTP/HTTPS)")
    source_parser.add_argument(
        "--kind",
        choices=["page", "feed"],
        default="page",
        help="نوع منبع: page (پیش‌فرض) یا feed",
    )
    source_parser.add_argument(
        "--disabled",
        action="store_true",
        help="ثبت منبع در وضعیت غیرفعال",
    )

    reviewer_parser = subparsers.add_parser(
        "reviewer-register", help="ثبت یا فعال‌سازی مجدد یک بازبین"
    )
    reviewer_parser.add_argument("--issuer", required=True, help="issuer تأییدشدهٔ هویت")
    reviewer_parser.add_argument("--subject", required=True, help="subject تأییدشدهٔ هویت")
    reviewer_parser.add_argument(
        "--display-name", required=True, dest="display_name", help="نام نمایشی بازبین"
    )

    review_parser = subparsers.add_parser(
        "review",
        help="ثبت تصمیم نهایی بازبینی یک مقاله (گردش‌کار اپراتوری با اعتماد به محیط CLI)",
    )
    review_parser.add_argument("--article-id", required=True, dest="article_id")
    # این دو مقدار امضا یا از IdP اعتبارسنجی نمی‌شوند؛ درستی آن‌ها بر عهدهٔ
    # اپراتور اجراکنندهٔ CLI است و تصمیم به نام آن هویت ثبت می‌شود.
    review_parser.add_argument(
        "--issuer", default=None, help="issuer فقط برای CLI اپراتوری غیرتولیدی"
    )
    review_parser.add_argument(
        "--subject", default=None, help="subject فقط برای CLI اپراتوری غیرتولیدی"
    )
    review_parser.add_argument(
        "--token-env",
        default="METAL_AI_OIDC_ID_TOKEN",
        help="نام متغیر محیطی حاوی OIDC ID token",
    )
    review_parser.add_argument(
        "--decision",
        required=True,
        choices=["approve", "reject"],
        help="approve یا reject",
    )
    review_parser.add_argument("--note", default=None, help="توضیح بازبین (برای رد اجباری است)")
    review_parser.add_argument(
        "--legal-basis",
        dest="legal_basis",
        default=None,
        choices=["licensed", "permission", "fair_use", "public_domain", "excerpt_only"],
        help="مبنای حقوقی انتشار (برای تأیید اجباری است)",
    )

    excerpt_parser = subparsers.add_parser(
        "excerpt-approve", help="تأیید گزیدهٔ دقیق مقالهٔ excerpt_only با هویت OIDC"
    )
    excerpt_parser.add_argument("--article-id", required=True, dest="article_id")
    excerpt_parser.add_argument("--start-offset", required=True, type=int, dest="start_offset")
    excerpt_parser.add_argument("--end-offset", required=True, type=int, dest="end_offset")
    excerpt_parser.add_argument(
        "--token-env", default="METAL_AI_OIDC_ID_TOKEN",
        help="نام متغیر محیطی حاوی OIDC ID token",
    )

    publish_parser = subparsers.add_parser(
        "publish-draft", help="ایجاد WordPress Draft برای مقالهٔ تأییدشده"
    )
    publish_parser.add_argument("--article-id", required=True, dest="article_id")

    ai_parser = subparsers.add_parser(
        "ai-analyze", help="تحلیل derived-data مقاله با provider mock یا provider سازگار"
    )
    ai_parser.add_argument("--article-id", dest="article_id", default=None)
    ai_parser.add_argument("--limit", type=int, default=None)
    ai_parser.add_argument("--provider", choices=["mock", "openai-compatible"], default=None)
    ai_parser.add_argument("--model", default=None)
    return parser


def _cmd_db_check() -> int:
    engine = None
    try:
        engine = create_database_engine()
        with engine.connect() as connection:
            server_encoding = connection.execute(text("SHOW server_encoding")).scalar_one()
            if str(server_encoding).upper() != "UTF8":
                print(
                    "Database check failed: PostgreSQL server_encoding must be UTF8.",
                    file=sys.stderr,
                )
                return 1
            connection.execute(text("SELECT 1"))
        print("Database connection: OK (UTF8)")
        return 0
    except Exception as exc:
        # جزئیات exception ممکن است DSN یا داده نامعتبر را افشا کند.
        # خروجی ASCII است تا روی terminalهای دارای encoding محدود هم نشکنند.
        print(
            f"Database check failed ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()


def _safe_error_class_name(value: str | None) -> str:
    """فقط نام کلاس خطای تولیدشده توسط Worker را برای خروجی می‌پذیرد.

    SourceOutcome داخلی ممکن است در آزمون یا caller مقدار متن آزاد داشته باشد؛
    چاپ مستقیم آن می‌تواند متن خام Exception را افشا کند.
    """
    if (
        isinstance(value, str)
        and value.isidentifier()
        and value[:1].isupper()
        and value.endswith("Error")
    ):
        return value
    return "ProcessingError"


def _cmd_worker_once(limit: int | None) -> int:
    engine = None
    try:
        engine = create_database_engine()
        summary = run_once(create_session_factory(engine), limit=limit)
    except Exception as exc:
        print(
            f"Worker run failed ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(
        "Worker run finished: "
        f"{summary.extracted} extracted, "
        f"{summary.skipped} skipped, "
        f"{summary.failed} failed."
    )
    if summary.feeds_polled:
        print(
            f"  feeds polled: {summary.feeds_polled}, new feed entries: {summary.feed_entries_new}"
        )
    for outcome in summary.outcomes:
        if not outcome.ok:
            # URL منبع ممکن است token/query حساس داشته باشد؛ فقط شناسهٔ منبع و
            # نام کلاس خطای sanitized در خروجی اپراتوری نوشته می‌شود.
            print(
                f"  FAILED source_id={outcome.source_id} "
                f"error={_safe_error_class_name(outcome.error)}",
                file=sys.stderr,
            )
    return 0


def _cmd_worker(max_jobs: int | None) -> int:
    """یک چرخهٔ صف پایدار را با حدود پیکربندی‌شده اجرا می‌کند."""
    from metal_intelligence.worker_queue import run_worker_cycle

    engine = None
    try:
        settings = get_settings()
        engine = create_database_engine(settings)
        result = run_worker_cycle(
            create_session_factory(engine),
            poll_interval_minutes=settings.worker_poll_interval_minutes,
            max_attempts=settings.worker_max_attempts,
            lease_seconds=settings.worker_job_lease_seconds,
            job_timeout_seconds=settings.worker_job_timeout_seconds,
            retry_base_seconds=settings.worker_retry_base_seconds,
            retry_max_seconds=settings.worker_retry_max_seconds,
            max_jobs=max_jobs,
        )
    except Exception as exc:
        # DSN، URL منبع و متن exception هرگز در خروجی اپراتوری نوشته نمی‌شوند.
        print(f"Worker cycle failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(
        "Worker cycle: "
        f"enqueued={result.enqueued} "
        f"succeeded={result.succeeded} "
        f"retried={result.retried} "
        f"failed={result.failed} "
        f"lease_lost={result.lease_lost}"
    )
    return 1 if result.failed or result.lease_lost else 0


def _resolve_reviewer_identity(token_env: str, issuer: str | None = None, subject: str | None = None):
    """Prefer a cryptographically verified OIDC token; allow explicit operator CLI only off-prod."""
    from metal_intelligence.services.reviews import VerifiedReviewerIdentity

    settings = get_settings()
    token = os.environ.get(token_env, "").strip()
    if token:
        if settings.oidc_issuer is None or settings.oidc_audience is None:
            raise ValueError("OIDC issuer and audience are not configured")
        from metal_intelligence.security.oidc import OIDCVerifier

        verifier = OIDCVerifier(
            issuer=settings.oidc_issuer,
            audience=settings.oidc_audience,
            required_role=settings.oidc_required_role,
            roles_claim=settings.oidc_roles_claim,
            timeout_seconds=settings.oidc_timeout_seconds,
            clock_skew_seconds=settings.oidc_clock_skew_seconds,
            cache_seconds=settings.oidc_jwks_cache_seconds,
        )
        claims = verifier.verify(token)
        return VerifiedReviewerIdentity.from_verified_claims(claims), False
    if settings.environment == "production":
        raise ValueError("Production reviews require a verified OIDC ID token")
    if not issuer or not subject:
        raise ValueError("Supply an OIDC token or explicit operator issuer and subject")
    return VerifiedReviewerIdentity(issuer=issuer, subject=subject), True


def _cmd_excerpt_approve(
    article_id: str,
    start_offset: int,
    end_offset: int,
    token_env: str,
) -> int:
    from sqlalchemy import select

    from metal_intelligence.models import Article
    from metal_intelligence.services.reviews import approve_article_excerpt

    try:
        parsed_article_id = uuid.UUID(article_id)
        identity, allow_operator = _resolve_reviewer_identity(token_env)
        if allow_operator:
            raise ValueError("Excerpt approval is available only with a verified OIDC token")
    except Exception as exc:
        print(f"Excerpt approval failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    engine = None
    try:
        engine = create_database_engine()
        factory = create_session_factory(engine)
        with factory() as session:
            article = session.scalar(select(Article).where(Article.id == parsed_article_id))
            if article is None:
                raise ValueError("Article was not found")
            source_text = article.extracted_text or ""
            if start_offset < 0 or end_offset <= start_offset or end_offset > len(source_text):
                raise ValueError("Excerpt offsets are outside the source text")
            excerpt = source_text[start_offset:end_offset]
        result = approve_article_excerpt(
            factory,
            article_id=parsed_article_id,
            identity=identity,
            excerpt=excerpt,
            source_start=start_offset,
            source_end=end_offset,
        )
    except Exception as exc:
        print(f"Excerpt approval failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    print(
        "Approved excerpt stored: "
        f"article_id={result.article_id} "
        f"source_offsets={result.source_start}:{result.source_end}"
    )
    return 0


def _cmd_ai_analyze(
    article_id: str | None,
    limit: int | None,
    provider_name: str | None,
    model: str | None,
) -> int:
    from metal_intelligence.ai import MockAiProvider, OpenAICompatibleProvider
    from metal_intelligence.services.ai_analysis import analyze_article, analyze_articles

    engine = None
    try:
        if article_id is not None and limit is not None:
            raise ValueError("--limit cannot be used with --article-id")
        settings = get_settings()
        selected_provider = provider_name or settings.ai_provider
        selected_model = model or settings.ai_model
        if selected_provider == "mock":
            provider = MockAiProvider(model=selected_model)
        elif selected_provider == "openai-compatible":
            if settings.ai_api_key is None:
                raise ValueError("AI API credentials are not configured")
            provider = OpenAICompatibleProvider(
                api_key=settings.ai_api_key.get_secret_value(),
                base_url=settings.ai_base_url,
                model=selected_model,
                timeout_seconds=settings.ai_timeout_seconds,
                max_output_tokens=settings.ai_max_output_tokens,
                max_input_tokens=settings.ai_max_input_tokens,
            )
        else:
            raise ValueError("Unsupported AI provider")
        engine = create_database_engine(settings)
        factory = create_session_factory(engine)
        budget_policy = None
        if selected_provider == "openai-compatible":
            from metal_intelligence.services.ai_budget import AiBudgetPolicy

            budget_policy = AiBudgetPolicy(
                max_input_tokens=settings.ai_max_input_tokens,
                max_output_tokens=settings.ai_max_output_tokens,
                max_requests_per_minute=settings.ai_max_requests_per_minute,
                max_concurrent_requests=settings.ai_max_concurrent_requests,
                per_run_spend_limit_usd=settings.ai_per_run_spend_limit_usd,
                rolling_spend_limit_usd=settings.ai_rolling_spend_limit_usd,
                rolling_window_days=settings.ai_rolling_window_days,
                input_price_per_million_usd=settings.ai_input_price_per_million_usd,
                output_price_per_million_usd=settings.ai_output_price_per_million_usd,
                lease_seconds=int(settings.ai_timeout_seconds * 2 + 30),
            )
        if article_id is not None:
            parsed_id = uuid.UUID(article_id)
            analysis = analyze_article(
                factory, parsed_id, provider, budget_policy=budget_policy, run_id=uuid.uuid4()
            )
            print(
                "AI analysis stored: "
                f"article_id={analysis.article_id} "
                f"provider={analysis.provider} model={analysis.model}"
            )
            return 0
        summary = analyze_articles(
            factory, provider, limit=limit, budget_policy=budget_policy, run_id=uuid.uuid4()
        )
    except Exception as exc:
        # Do not print provider payloads, article text, DSN, or raw exceptions.
        print(f"AI analysis failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(f"AI analysis finished: analyzed={summary.analyzed} failed={summary.failed}.")
    return 1 if summary.failed else 0


def _cmd_source_add(name: str, url: str, kind: str, disabled: bool) -> int:
    from sqlalchemy import select

    from metal_intelligence.models import SOURCE_KIND_FEED, SOURCE_KIND_PAGE, Source
    from metal_intelligence.urls import normalize_source_url

    if kind not in (SOURCE_KIND_PAGE, SOURCE_KIND_FEED):
        print(f"Source add failed: unknown kind {kind!r}.", file=sys.stderr)
        return 1

    normalized_name = name.strip()
    if not normalized_name:
        print("Source add failed: --name is required.", file=sys.stderr)
        return 1

    # نرمال‌سازی پیش از جست‌وجوی تکراری: دو رشتهٔ متفاوت (مثل تفاوت fragment)
    # می‌توانند به یک URL canonical برسند و باید همان یک منبع دیده شوند.
    try:
        normalized_url = normalize_source_url(url)
    except ValueError as exc:
        # پیام‌های اعتبارسنجی URL امن‌اند و برای اپراتور مفیدند.
        print(f"Source add failed: {exc}", file=sys.stderr)
        return 1

    engine = None
    try:
        engine = create_database_engine()
        session = create_session_factory(engine)()
        try:
            existing = session.scalar(select(Source).where(Source.url == normalized_url))
            if existing is not None:
                # پیام شامل خود URL نیست تا توکن احتمالی query لو نرود.
                print(
                    "Source add failed: a source with this URL already exists "
                    f"(source_id={existing.id}, kind={existing.kind}).",
                    file=sys.stderr,
                )
                return 1
            source = Source(
                name=normalized_name,
                url=normalized_url,
                kind=kind,
                enabled=not disabled,
            )
            session.add(source)
            session.commit()
            source_id = source.id
        finally:
            session.close()
    except Exception as exc:
        print(f"Source add failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(f"Source registered: source_id={source_id} kind={kind} enabled={not disabled}")
    return 0


def _cmd_reviewer_register(issuer: str, subject: str, display_name: str) -> int:
    from metal_intelligence.services.reviews import register_reviewer

    engine = None
    try:
        engine = create_database_engine()
        reviewer = register_reviewer(
            create_session_factory(engine),
            issuer=issuer,
            subject=subject,
            display_name=display_name,
        )
    except Exception as exc:
        print(f"Reviewer registration failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(f"Reviewer registered: {reviewer.id}")
    return 0


def _cmd_review(
    article_id: str,
    issuer: str | None,
    subject: str | None,
    decision: str,
    note: str | None,
    legal_basis: str | None,
    token_env: str = "METAL_AI_OIDC_ID_TOKEN",
) -> int:
    from metal_intelligence.services.reviews import (
        ReviewError,
        decide_article_review,
    )

    try:
        parsed_article_id = uuid.UUID(article_id)
    except ValueError:
        print("Review failed: --article-id must be a UUID.", file=sys.stderr)
        return 1
    if note is not None and note.strip() == "":
        note = None

    engine = None
    try:
        settings = get_settings()
        identity, allow_operator = _resolve_reviewer_identity(
            token_env, issuer=issuer, subject=subject
        )
        engine = create_database_engine(settings)
        result = decide_article_review(
            create_session_factory(engine),
            article_id=parsed_article_id,
            identity=identity,
            decision="approved" if decision == "approve" else "rejected",
            note=note,
            legal_basis=legal_basis,
            allow_operator_identity=allow_operator,
        )
    except ReviewError as exc:
        print(f"Review failed: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        # خطاهای اعتبارسنجی ورودی پیام امنی دارند و برای اپراتور مفیدند.
        print(f"Review failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Review failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(f"Review recorded: decision={result.decision} article_id={result.article_id}")
    return 0


def _cmd_publish_draft(article_id: str) -> int:
    from metal_intelligence.wordpress.client import WordPressClient
    from metal_intelligence.wordpress.publisher import (
        ExcerptPublicationBlockedError,
        create_wordpress_draft,
    )

    try:
        parsed_article_id = uuid.UUID(article_id)
    except ValueError:
        print("Publish failed: --article-id must be a UUID.", file=sys.stderr)
        return 1

    try:
        client = WordPressClient.from_settings()
    except Exception as exc:
        # پیام خطا ممکن است به پیکربندی اشاره کند اما هرگز شامل اعتبارنامه نیست.
        print(
            f"Publish failed: WordPress is not configured ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1

    engine = None
    try:
        engine = create_database_engine()
        result = create_wordpress_draft(
            create_session_factory(engine),
            article_id=parsed_article_id,
            client=client,
        )
    except ExcerptPublicationBlockedError:
        print(
            "Publish failed: legal basis 'excerpt_only' blocks full-text publication "
            "until an approved-excerpt workflow exists.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"Publish failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()

    print(
        "WordPress draft created: "
        f"post_id={result.wordpress_post_id} "
        f"url={result.wordpress_url or '(unknown)'}"
    )
    return 0


def main() -> int:
    """اجرای فرمان‌های برنامه."""
    args = _build_parser().parse_args()

    if args.command == "db-check":
        return _cmd_db_check()
    if args.command == "worker":
        return _cmd_worker(args.max_jobs)
    if args.command == "worker-once":
        return _cmd_worker_once(args.limit)
    if args.command == "source-add":
        return _cmd_source_add(args.name, args.url, args.kind, args.disabled)
    if args.command == "reviewer-register":
        return _cmd_reviewer_register(args.issuer, args.subject, args.display_name)
    if args.command == "review":
        return _cmd_review(
            args.article_id,
            args.issuer,
            args.subject,
            args.decision,
            args.note,
            args.legal_basis,
            args.token_env,
        )
    if args.command == "excerpt-approve":
        return _cmd_excerpt_approve(
            args.article_id, args.start_offset, args.end_offset, args.token_env
        )
    if args.command == "publish-draft":
        return _cmd_publish_draft(args.article_id)
    if args.command == "ai-analyze":
        return _cmd_ai_analyze(args.article_id, args.limit, args.provider, args.model)
    return 2
