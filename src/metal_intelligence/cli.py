"""فرمان‌های CLI برای سلامت دیتابیس و اجرای یک نوبت Worker."""

import argparse
import sys

from sqlalchemy import text

from metal_intelligence.config import get_settings
from metal_intelligence.db.session import create_database_engine, create_session_factory


def main() -> int:
    """اجرای فرمان‌های پایه برنامه."""
    parser = argparse.ArgumentParser(prog="metal-intelligence")
    parser.add_argument(
        "command",
        choices=["db-check", "worker"],
        help="db-check: بررسی PostgreSQL؛ worker: enqueue و پردازش یک نوبت منابع",
    )
    args = parser.parse_args()

    if args.command == "db-check":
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
            # خروجی ASCII است تا روی terminalهای دارای encoding محدود هم نشکند.
            print(
                f"Database check failed ({type(exc).__name__}).",
                file=sys.stderr,
            )
            return 1
        finally:
            if engine is not None:
                engine.dispose()

    if args.command == "worker":
        engine = None
        try:
            from metal_intelligence.worker import run_worker_cycle

            engine = create_database_engine()
            factory = create_session_factory(engine)
            settings = get_settings()
            result = run_worker_cycle(
                factory,
                poll_interval_minutes=settings.worker_poll_interval_minutes,
                max_attempts=settings.worker_max_attempts,
                lease_seconds=settings.worker_job_lease_seconds,
                job_timeout_seconds=settings.worker_job_timeout_seconds,
                retry_base_seconds=settings.worker_retry_base_seconds,
                retry_max_seconds=settings.worker_retry_max_seconds,
            )
            print(
                "Worker cycle: "
                f"enqueued={result.enqueued} "
                f"succeeded={result.succeeded} "
                f"retried={result.retried} "
                f"failed={result.failed}"
            )
            return 0 if result.failed == 0 else 1
        except Exception as exc:
            print(f"Worker failed ({type(exc).__name__}).", file=sys.stderr)
            return 1
        finally:
            if engine is not None:
                engine.dispose()

    return 2
