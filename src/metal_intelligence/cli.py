"""فرمان‌های پایه برای بررسی سلامت پیکربندی و دیتابیس."""

import argparse
import sys

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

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
                connection.execute(text("SELECT 1"))
            print("اتصال پایگاه داده: موفق")
            return 0
        except (SQLAlchemyError, ValueError) as exc:
            # فقط نوع خطا چاپ می‌شود؛ DSN ممکن است حاوی اطلاعات محرمانه باشد.
            print(
                f"اتصال پایگاه داده ناموفق بود ({type(exc).__name__}).",
                file=sys.stderr,
            )
            return 1
        finally:
            if engine is not None:
                engine.dispose()

    return 2
