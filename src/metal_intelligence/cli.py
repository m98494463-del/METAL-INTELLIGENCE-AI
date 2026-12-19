"""فرمان‌های برنامه: سلامت سیستم، Worker و نقطه‌های ورود گردش بازبینی/انتشار.

ثبت بازبین و تصمیم بازبینی عملیات اپراتور سیستم‌اند؛ این فرمان‌ها جانشین
احراز هویت کاربر نهایی نیستند. هویت بازبین باید از claims تأییدشدهٔ
ارائه‌دهندهٔ هویت گرفته شود و مسئولیت صحت آن با اپراتور اجراکننده است.
اعتبارنامه‌های WordPress فقط از متغیرهای محیطی خوانده می‌شوند و هرگز
در خروجی چاپ نمی‌شوند.
"""

import argparse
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
        help="enqueue و پردازش Jobهای پایدار RSS/Atom و HTML",
    )
    queue_worker_parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        help="سقف تعداد Jobهای پردازش‌شده در این چرخه",
    )

    worker_parser = subparsers.add_parser("worker-once", help="اجرای legacy بدون صف پایدار")
    worker_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="سقف تعداد منابع پردازش‌شده در این دور",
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
        "--issuer", required=True, help="issuer هویت بازبین (اعتماد اپراتوری)"
    )
    review_parser.add_argument(
        "--subject", required=True, help="subject هویت بازبین (اعتماد اپراتوری)"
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

    publish_parser = subparsers.add_parser(
        "publish-draft", help="ایجاد WordPress Draft برای مقالهٔ تأییدشده"
    )
    publish_parser.add_argument("--article-id", required=True, dest="article_id")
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
    for outcome in summary.outcomes:
        if not outcome.ok:
            # URL منبع ممکن است query حاوی token داشته باشد؛ آن را در stdout/stderr چاپ نکن.
            print(f"  FAILED source_id={outcome.source_id} error={outcome.error}", file=sys.stderr)
    return 0


def _cmd_worker(max_jobs: int | None) -> int:
    """یک چرخه از صف PostgreSQL را با حدود پیکربندی‌شده اجرا می‌کند."""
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
        # رشتهٔ URL/DSN یا متن response در خروجی ثبت نمی‌شود.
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
    return 1 if result.failed else 0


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
    issuer: str,
    subject: str,
    decision: str,
    note: str | None,
    legal_basis: str | None,
) -> int:
    from metal_intelligence.services.reviews import (
        ReviewError,
        VerifiedReviewerIdentity,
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
        engine = create_database_engine()
        result = decide_article_review(
            create_session_factory(engine),
            article_id=parsed_article_id,
            identity=VerifiedReviewerIdentity(issuer=issuer, subject=subject),
            decision="approved" if decision == "approve" else "rejected",
            note=note,
            legal_basis=legal_basis,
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
        )
    if args.command == "publish-draft":
        return _cmd_publish_draft(args.article_id)
    return 2
