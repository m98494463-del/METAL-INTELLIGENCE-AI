"""آزمون مجوز و idempotency سرویس ایجاد WordPress Draft."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.db.base import Base
from metal_intelligence.models import Article, Reviewer, Source, WordPressPublication
from metal_intelligence.security.oidc import VerifiedOIDCClaims
from metal_intelligence.services.reviews import (
    VerifiedReviewerIdentity,
    approve_article_excerpt,
)
from metal_intelligence.wordpress.client import (
    WordPressDraft,
    WordPressHTTPError,
    WordPressTransportError,
)
from metal_intelligence.wordpress.publisher import (
    ArticleNotApprovedError,
    ExcerptPublicationBlockedError,
    InvalidPublicationRequestError,
    create_wordpress_draft,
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


def create_article(session_factory, review_status="approved", legal_basis=None):
    if legal_basis is None:
        legal_basis = "licensed" if review_status == "approved" else None
    with session_factory() as session:
        source = Source(name="Mining News", url="https://example.com/feed")
        reviewer = Reviewer(
            identity_provider="https://identity.example.test",
            subject="reviewer-1",
            display_name="Reviewer",
        )
        session.add_all([source, reviewer])
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url="https://example.com/story",
            url="https://example.com/story",
            title="Copper <script>alert(1)</script>",
            extracted_text="Paragraph <script>alert(1)</script>.\n\nSecond paragraph.",
            status="extracted",
            review_status=review_status,
            legal_basis=legal_basis,
            reviewed_by=reviewer.id if review_status != "pending" else None,
            reviewed_at=None if review_status == "pending" else datetime.now(UTC),
            review_note="Rejected by reviewer." if review_status == "rejected" else None,
        )
        session.add(article)
        session.commit()
        return article.id


class SuccessfulClient:
    def __init__(self):
        self.calls = []

    def create_draft(self, *, operation_id, title, content):
        self.calls.append((operation_id, title, content))
        return WordPressDraft(808, "draft", "https://cms.example.test/?p=808")


class UncertainThenSuccessClient:
    def __init__(self):
        self.operation_ids = []

    def create_draft(self, *, operation_id, title, content):
        self.operation_ids.append(operation_id)
        if len(self.operation_ids) == 1:
            raise WordPressTransportError("simulated lost response")
        return WordPressDraft(809, "draft", "https://cms.example.test/?p=809")


@pytest.mark.parametrize("review_status", ["pending", "rejected"])
def test_unapproved_or_rejected_article_is_never_sent(session_factory, review_status):
    article_id = create_article(session_factory, review_status=review_status)
    client = SuccessfulClient()

    with pytest.raises(ArticleNotApprovedError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert client.calls == []
    with session_factory() as session:
        assert session.scalars(select(WordPressPublication)).all() == []


def test_approved_article_creates_one_draft_and_retry_is_noop(session_factory):
    article_id = create_article(session_factory)
    client = SuccessfulClient()

    first = create_wordpress_draft(session_factory, article_id=article_id, client=client)
    second = create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert first.status == "created"
    assert second.wordpress_post_id == 808
    assert len(client.calls) == 1
    assert "Paragraph &lt;script&gt;alert(1)&lt;/script&gt;." in client.calls[0][2]
    assert "<script>" not in client.calls[0][2]
    with session_factory() as session:
        publication = session.scalar(select(WordPressPublication))
        assert publication.status == "created"
        assert publication.attempt_count == 1
        article = session.get(Article, article_id)
        assert article.status == "extracted"


def test_uncertain_retry_reuses_same_operation_id(session_factory):
    article_id = create_article(session_factory)
    client = UncertainThenSuccessClient()

    with pytest.raises(WordPressTransportError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)

    with session_factory() as session:
        publication = session.scalar(select(WordPressPublication))
        assert publication.status == "uncertain"
        assert publication.operation_id == client.operation_ids[0]
        assert publication.attempt_count == 1

    result = create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert result.wordpress_post_id == 809
    assert client.operation_ids[0] == client.operation_ids[1]
    with session_factory() as session:
        publication = session.scalar(select(WordPressPublication))
        assert publication.status == "created"
        assert publication.attempt_count == 2


def test_oversized_content_fails_without_creating_operation_record(session_factory):
    article_id = create_article(session_factory)
    with session_factory() as session:
        article = session.get(Article, article_id)
        # پس از escape (&amp;) از سقف ۲ میلیون نویسهٔ endpoint می‌گذرد.
        article.extracted_text = "&" * 1_500_000
        session.commit()
    client = SuccessfulClient()

    with pytest.raises(InvalidPublicationRequestError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert client.calls == []
    with session_factory() as session:
        # رکورد عملیات ساخته نمی‌شود تا در حلقهٔ creating گیر نکند.
        assert session.scalars(select(WordPressPublication)).all() == []


def test_url_fallback_title_is_truncated_to_endpoint_limit(session_factory):
    long_url = "https://example.com/" + "p" * 1000
    with session_factory() as session:
        source = Source(name="Mining News", url="https://example.com/feed")
        reviewer = Reviewer(
            identity_provider="https://identity.example.test",
            subject="reviewer-url",
            display_name="Reviewer",
        )
        session.add_all([source, reviewer])
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url=long_url,
            url=long_url,
            title=None,
            extracted_text="A paragraph.",
            status="extracted",
            review_status="approved",
            legal_basis="licensed",
            reviewed_by=reviewer.id,
            reviewed_at=datetime.now(UTC),
        )
        session.add(article)
        session.commit()
        article_id = article.id
    client = SuccessfulClient()

    create_wordpress_draft(session_factory, article_id=article_id, client=client)

    title = client.calls[0][1]
    assert 0 < len(title) <= 500


class ConflictClient:
    """افزونه در هر اجرا 409 می‌دهد: پستِ متصل به operation_id دیگر Draft نیست."""

    def __init__(self):
        self.operation_ids = []

    def create_draft(self, *, operation_id, title, content):
        self.operation_ids.append(operation_id)
        raise WordPressHTTPError(409)


def test_excerpt_only_publication_is_blocked(session_factory):
    # تا پیاده‌سازی گردش‌کار «گزیدهٔ تأییدشده»، انتشار متن کامل با این مبنا
    # مسدود است؛ بدون درخواست HTTP و بدون ساخت رکورد عملیات.
    article_id = create_article(session_factory, legal_basis="excerpt_only")
    client = SuccessfulClient()

    with pytest.raises(ExcerptPublicationBlockedError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert client.calls == []
    with session_factory() as session:
        assert session.scalars(select(WordPressPublication)).all() == []


def test_conflict_409_is_terminal_conflict_not_uncertain(session_factory):
    article_id = create_article(session_factory)
    client = ConflictClient()

    with pytest.raises(WordPressHTTPError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)

    with session_factory() as session:
        publication = session.scalar(select(WordPressPublication))
        # 409 در این قرارداد تعارض مشخص و تکرارپذیر است، نه نامشخص‌بودن نتیجه.
        assert publication.status == "conflict"
        assert publication.last_error == "http_409"

    # retry با همان operation_id مجاز است؛ تا رفع تعارض در سمت WordPress
    # دوباره 409 می‌گیرد و در وضعیت conflict می‌ماند.
    with pytest.raises(WordPressHTTPError):
        create_wordpress_draft(session_factory, article_id=article_id, client=client)
    assert client.operation_ids[0] == client.operation_ids[1]
    with session_factory() as session:
        publication = session.scalar(select(WordPressPublication))
        assert publication.status == "conflict"
        assert publication.attempt_count == 2



def test_excerpt_only_publication_sends_only_current_approved_source_range(session_factory):
    article_id = create_article(session_factory, legal_basis="excerpt_only")
    source_excerpt = "Paragraph <script>alert(1)</script>."
    identity = VerifiedReviewerIdentity.from_verified_claims(
        VerifiedOIDCClaims(
            issuer="https://identity.example.test",
            subject="reviewer-1",
            audience="wordpress-tests",
            roles=("reviewer",),
        )
    )
    approve_article_excerpt(
        session_factory,
        article_id=article_id,
        identity=identity,
        excerpt=source_excerpt,
        source_start=0,
        source_end=len(source_excerpt),
    )
    client = SuccessfulClient()

    result = create_wordpress_draft(session_factory, article_id=article_id, client=client)

    assert result.status == "created"
    content = client.calls[0][2]
    assert "Paragraph &lt;script&gt;alert(1)&lt;/script&gt;." in content
    assert "Second paragraph." not in content
    assert "<script>" not in content
    assert "Approved excerpt" == client.calls[0][1]
