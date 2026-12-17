"""فرمان‌های پایه برای بررسی سلامت پیکربندی و دیتابیس."""

import argparse
import sys

from sqlalchemy import text

from metal_intelligence.db.session import create_database_engine


def main() -> int:
    """اجرای فرمان‌های پایه برنامه."""
    parser = argparse.ArgumentParser(prog="metal-intelligence")
    parser.add_argument(
        "command",
        choices=["db-check"],
        help="db-check: بررسی اتصال PostgreSQL",
    )
    args = parser.parse_args()

    if args.command == "db-check":
        engine = None
        try:
            engine = create_database_engine()
            with engine.connect() as connection:
                server_encoding = connection.execute(
                    text("SHOW server_encoding")
                ).scalar_one()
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

    return 2
