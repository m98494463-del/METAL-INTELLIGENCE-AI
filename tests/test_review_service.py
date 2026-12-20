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
    register_reviewer,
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
        legal_basis="licensed",
        allow_operator_identity=True,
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
            legal_basis="licensed",
            allow_operator_identity=True,
        )

    with session_factory() as session:
        assert session.get(Article, article_id).review_status == "pending"
        assert session.scalars(select(ArticleReviewEvent)).all() == []



def test_inactive_reviewer_cannot_review(session_factory):
    article_id, reviewer_id = create_article_and_reviewer(session_factory)
    with session_factory() as session:
        reviewer = session.get(Reviewer, reviewer_id)
        reviewer.is_active = False
        session.commit()

    with pytest.raises(UnknownReviewerError):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-123"
            ),
            decision="approved",
            legal_basis="licensed",
            allow_operator_identity=True,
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
            allow_operator_identity=True,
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
            legal_basis="licensed",
            allow_operator_identity=True,
        )

    with session_factory() as session:
        assert session.get(Article, article_id).review_status == "pending"
        assert session.scalars(select(ArticleReviewEvent)).all() == []


def test_review_decision_is_final_and_cannot_be_overwritten(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)
    identity = VerifiedReviewerIdentity(issuer="https://identity.example.test", subject="user-123")
    decide_article_review(
        session_factory,
        article_id=article_id,
        identity=identity,
        decision="approved",
        legal_basis="licensed",
        allow_operator_identity=True,
    )

    with pytest.raises(ArticleAlreadyReviewedError):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=identity,
            decision="rejected",
            note="Changed my mind.",
            allow_operator_identity=True,
        )

    with session_factory() as session:
        assert len(session.scalars(select(ArticleReviewEvent)).all()) == 1


def test_approval_requires_a_legal_basis(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)

    with pytest.raises(ValueError, match="requires a legal basis"):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-123"
            ),
            decision="approved",
            allow_operator_identity=True,
        )

    with session_factory() as session:
        assert session.get(Article, article_id).review_status == "pending"


def test_approval_rejects_unknown_legal_basis(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)

    with pytest.raises(ValueError, match="legal basis must be one of"):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-123"
            ),
            decision="approved",
            legal_basis="because_i_said_so",
            allow_operator_identity=True,
        )


def test_approval_records_legal_basis_in_article_and_audit(session_factory):
    article_id, reviewer_id = create_article_and_reviewer(session_factory)

    result = decide_article_review(
        session_factory,
        article_id=article_id,
        identity=VerifiedReviewerIdentity(
            issuer="https://identity.example.test", subject="user-123"
        ),
        decision="approved",
        legal_basis="fair_use",
        allow_operator_identity=True,
    )

    assert result.legal_basis == "fair_use"
    with session_factory() as session:
        article = session.get(Article, article_id)
        event_row = session.scalars(select(ArticleReviewEvent)).one()
        assert article.legal_basis == "fair_use"
        assert event_row.legal_basis == "fair_use"
        assert event_row.reviewer_id == reviewer_id


def test_rejection_never_stores_a_legal_basis(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)

    result = decide_article_review(
        session_factory,
        article_id=article_id,
        identity=VerifiedReviewerIdentity(
            issuer="https://identity.example.test", subject="user-123"
        ),
        decision="rejected",
        note="Unauthorized reproduction.",
        legal_basis="licensed",
        allow_operator_identity=True,
    )

    assert result.legal_basis is None
    with session_factory() as session:
        article = session.get(Article, article_id)
        event_row = session.scalars(select(ArticleReviewEvent)).one()
        assert article.review_status == "rejected"
        assert article.legal_basis is None
        assert event_row.legal_basis is None


def test_register_reviewer_creates_active_reviewer(session_factory):
    reviewer = register_reviewer(
        session_factory,
        issuer="https://identity.example.test",
        subject="user-new",
        display_name="New Reviewer",
    )

    assert reviewer.is_active is True
    with session_factory() as session:
        stored = session.scalars(select(Reviewer)).one()
        assert stored.id == reviewer.id
        assert stored.display_name == "New Reviewer"


def test_register_reviewer_is_idempotent_per_identity(session_factory):
    first = register_reviewer(
        session_factory,
        issuer="https://identity.example.test",
        subject="user-new",
        display_name="Initial Name",
    )
    second = register_reviewer(
        session_factory,
        issuer="https://identity.example.test",
        subject="user-new",
        display_name="Updated Name",
    )

    assert first.id == second.id
    with session_factory() as session:
        stored = session.scalars(select(Reviewer)).all()
        assert [reviewer.id for reviewer in stored] == [second.id]
        assert stored[0].display_name == "Updated Name"


def test_register_reviewer_validates_input(session_factory):
    with pytest.raises(ValueError):
        register_reviewer(session_factory, issuer=" ", subject="user-1", display_name="X")
    with pytest.raises(ValueError):
        register_reviewer(
            session_factory, issuer="https://id.test", subject="user-1", display_name="  "
        )
    with pytest.raises(ValueError):
        register_reviewer(session_factory, issuer="i" * 256, subject="user-1", display_name="X")


def test_deleting_article_with_review_history_is_restricted(session_factory):
    # سابقهٔ ممیزی ممیزی‌پذیر است و نباید با حذف مقاله پاک شود؛
    # حذف مقالهٔ دارای رویداد بازبینی در سطح دیتابیس رد می‌شود.
    article_id, _ = create_article_and_reviewer(session_factory)
    decide_article_review(
        session_factory,
        article_id=article_id,
        identity=VerifiedReviewerIdentity(
            issuer="https://identity.example.test", subject="user-123"
        ),
        decision="rejected",
        note="Not publishable.",
        legal_basis=None,
        allow_operator_identity=True,
    )

    with session_factory() as session:
        article = session.get(Article, article_id)
        session.delete(article)
        with pytest.raises(Exception) as excinfo:
            session.commit()
        # SQLite نام constraint را در پیام نمی‌آورد؛ PostgreSQL نام
        # fk_article_review_events_article_id_articles را گزارش می‌کند.
        assert "FOREIGN KEY constraint failed" in str(excinfo.value)
        session.rollback()

    with session_factory() as session:
        events = session.scalars(
            select(ArticleReviewEvent).where(ArticleReviewEvent.article_id == article_id)
        ).all()
        # رویداد ممیزی حفظ شده است.
        assert len(events) == 1



def test_unverified_identity_is_rejected_without_explicit_operator_mode(session_factory):
    article_id, _ = create_article_and_reviewer(session_factory)
    with pytest.raises(UnknownReviewerError, match="cryptographically verified"):
        decide_article_review(
            session_factory,
            article_id=article_id,
            identity=VerifiedReviewerIdentity(
                issuer="https://identity.example.test", subject="user-123"
            ),
            decision="approved",
            legal_basis="licensed",
        )



def test_verified_identity_cannot_be_asserted_by_raw_boolean():
    with pytest.raises(TypeError):
        VerifiedReviewerIdentity(
            issuer="https://identity.example.test",
            subject="attacker",
            verified=True,
        )
