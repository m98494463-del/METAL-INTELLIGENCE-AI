"""فرمان‌های پایه برای بررسی سلامت پیکربندی، دیتابیس و اجرای Worker."""

import argparse
import sys

from sqlalchemy import text

from metal_intelligence.db.session import create_database_engine, create_session_factory
from metal_intelligence.worker import run_once


def main() -> int:
    """اجرای فرمان‌های پایه برنامه."""
    parser = argparse.ArgumentParser(prog="metal-intelligence")
    parser.add_argument(
        "command",
        choices=["db-check", "worker-once"],
        help="db-check: بررسی اتصال PostgreSQL | worker-once: یک دور پردازش منابع",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="سقف تعداد منابع پردازش‌شده در یک دور worker-once",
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
            # خروجی ASCII است تا روی terminalهای دارای encoding محدود هم نشکنند.
            print(
                f"Database check failed ({type(exc).__name__}).",
                file=sys.stderr,
            )
            return 1
        finally:
            if engine is not None:
                engine.dispose()

    if args.command == "worker-once":
        engine = None
        try:
            engine = create_database_engine()
            summary = run_once(create_session_factory(engine), limit=args.limit)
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
                print(f"  FAILED {outcome.source_url} ({outcome.error})", file=sys.stderr)
        return 0

    return 2
