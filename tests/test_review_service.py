"""آزمون گردش تصمیم بازبینی و ثبت تاریخچه."""

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.db.base import Base
from metal_intelligence.models import Article, ArticleReviewEvent, Reviewer, Source
from metal_intelligence.services.reviews import (
    ArticleAlreadyReviewedError,
    ArticleNotReviewableError,
    UnknownReviewerError,
    VerifiedReviewerIdentity,
    decide_article_review,
)


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def create_article_and_reviewer(session_factory):
    with session_factory() as session:
        source = Source(name="Mining News", url="https://example.com/feed")
        reviewer = Reviewer(
            identity_provider="https://identity.example.test",
            subject="user-123",
            display_name="Reviewer One",
        )
        session.add_all([source, reviewer])
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url="https://example.com/story",
            url="https://example.com/story",
            title="Copper outlook",
            extracted_text="A paragraph.",
            status="extracted",
        )
        session.add(article)
        session.commit()
        return article.id, reviewer.id


def test_verified_reviewer_approval_updates_article_and_audit(session_factory):
    article_id, reviewer_id = create_article_and_reviewer(session_factory)

    result = decide_article_review(
        session_factory,
        article_id=article_id,
        identity=VerifiedReviewerIdentity(
            issuer="https://identity.example.test", subject="user-123"
        ),
        decision="approved",
        note="Source and summary checked.",
    )

    assert result.article_id == article_id
    assert result.reviewer_id == reviewer_id
    assert result.decision == "approved"

    with session_factory() as session:
        article = session.get(Article, article_id)
        event_row = session.scalar(select(ArticleReviewEvent))
        assert article.review_status == "approved"
        assert article.reviewed_by == reviewer_id
        assert article.reviewed_at is not None
        assert article.review_note == "Source and summary checked."
        assert event_row is not None
        assert event_row.previous_status == "pending"
        assert event_row.decision == "approved"
        assert event_row.reviewer_id == reviewer_id


def test_unregistered_or_inactive_identity_cannot_review(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)

    with pytest.raises(UnknownReviewerError):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://untrusted.example.test", subject="attacker"
            ),
            decision="approved",
        )

    with session_factory() as session:
        assert session.get(Article, article_id).review_status == "pending"
        assert session.scalars(select(ArticleReviewEvent)).all() == []


def test_rejection_requires_a_reason(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)

    with pytest.raises(ValueError, match="requires a review note"):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-123"
            ),
            decision="rejected",
        )


def test_articles_without_extracted_text_cannot_be_reviewed(session_factory):
    with session_factory() as session:
        source = Source(name="Empty source", url="https://example.com/empty-feed")
        reviewer = Reviewer(
            identity_provider="https://identity.example.test",
            subject="user-empty",
            display_name="Reviewer",
        )
        session.add_all([source, reviewer])
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url="https://example.com/empty-story",
            url="https://example.com/empty-story",
            extracted_text="  \n\n ",
            status="extracted",
        )
        session.add(article)
        session.commit()
        article_id = article.id

    with pytest.raises(ArticleNotReviewableError, match="without extracted text"):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-empty"
            ),
            decision="approved",
        )

    with session_factory() as session:
        assert session.get(Article, article_id).review_status == "pending"
        assert session.scalars(select(ArticleReviewEvent)).all() == []


def test_review_decision_is_final_and_cannot_be_overwritten(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)
    identity = VerifiedReviewerIdentity(issuer="https://identity.example.test", subject="user-123")
    decide_article_review(
        session_factory, article_id=article_id, identity=identity, decision="approved"
    )

    with pytest.raises(ArticleAlreadyReviewedError):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=identity,
            decision="rejected",
            note="Changed my mind.",
        )

    with session_factory() as session:
        assert len(session.scalars(select(ArticleReviewEvent)).all()) == 1
