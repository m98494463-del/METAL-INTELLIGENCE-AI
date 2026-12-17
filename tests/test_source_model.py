"""آزمون قرارداد مدل Source."""

import uuid

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.db.base import Base
from metal_intelligence.models import Source


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session
    engine.dispose()


def test_source_persists_configuration_and_defaults(session):
    source = Source(
        name="Mining News",
        url=" HTTPS://Example.COM:443/feed.xml#latest ",
        config={"topics": ["mining", "metals"]},
    )
    session.add(source)
    session.commit()

    stored = session.scalar(select(Source).where(Source.url == source.url))
    assert stored is not None
    assert isinstance(stored.id, uuid.UUID)
    assert stored.enabled is True
    assert stored.url == "https://example.com/feed.xml"
    assert stored.config == {"topics": ["mining", "metals"]}
    assert stored.created_at is not None
    assert stored.updated_at is not None


def test_source_url_must_be_unique_after_normalization(session):
    session.add_all(
        [
            Source(name="Source A", url="https://Example.com:443/feed.xml"),
            Source(name="Source B", url="https://example.COM/feed.xml#section"),
        ]
    )

    with pytest.raises(IntegrityError):
        session.commit()


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/feed.xml",
        "https:///missing-host",
        "https://user:password@example.com/feed.xml",
    ],
)
def test_source_rejects_non_http_or_malformed_urls(session, url):
    with pytest.raises(ValueError):
        Source(name="Invalid", url=url)


def test_database_check_constraint_rejects_non_http_scheme(session):
    with pytest.raises(IntegrityError):
        session.execute(
            insert(Source.__table__).values(
                id=uuid.uuid4(),
                name="Invalid",
                url="file:///etc/passwd",
                enabled=True,
                config={},
            )
        )
        session.commit()
