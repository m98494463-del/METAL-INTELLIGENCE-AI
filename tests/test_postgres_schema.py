"""آزمون یکپارچگی طرح‌واره و نوشتن داده روی PostgreSQL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.models import Source


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_sources_table_and_postgres_persistence():
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/{uuid4()}.xml"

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

        with Session(engine) as session:
            source = Source(
                name="PostgreSQL integration source",
                url=source_url,
                config={"topics": ["mining", "metals"]},
            )
            session.add(source)
            session.commit()

            saved = session.scalar(select(Source).where(Source.url == source_url))
            assert saved is not None
            assert saved.id == source.id
            assert saved.enabled is True
            assert saved.config == {"topics": ["mining", "metals"]}

            session.add(Source(name="Duplicate URL", url=source_url))
            with pytest.raises(IntegrityError):
                session.commit()

            session.rollback()
            session.delete(source)
            session.commit()
    finally:
        engine.dispose()
