"""آزمون یکپارچگی طرح‌واره روی PostgreSQL در CI."""

import os

import pytest
from sqlalchemy import create_engine, inspect


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_sources_table_exists_after_migration():
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    try:
        inspector = inspect(engine)
        assert "sources" in inspector.get_table_names()
        columns = {column["name"] for column in inspector.get_columns("sources")}
        assert {
            "id",
            "name",
            "url",
            "enabled",
            "config",
            "created_at",
            "updated_at",
        } <= columns
        assert "alembic_version" in inspector.get_table_names()
    finally:
        engine.dispose()
