"""آزمون قرارداد مدل Source."""

import uuid

import pytest
from sqlalchemy import create_engine, select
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
        url="https://example.com/feed.xml",
        config={"topics": ["mining", "metals"]},
    )
    session.add(source)
    session.commit()

    stored = session.scalar(select(Source).where(Source.url == source.url))
    assert stored is not None
    assert isinstance(stored.id, uuid.UUID)
    assert stored.enabled is True
    assert stored.config == {"topics": ["mining", "metals"]}
    assert stored.created_at is not None
    assert stored.updated_at is not None


def test_source_url_must_be_unique(session):
    session.add_all(
        [
            Source(name="Source A", url="https://example.com/feed.xml"),
            Source(name="Source B", url="https://example.com/feed.xml"),
        ]
    )

    with pytest.raises(IntegrityError):
        session.commit()
