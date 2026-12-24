"""آزمون Worker پردازش منابع با دریافت شبیه‌سازی‌شده."""

import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.db.base import Base
from metal_intelligence.fetching.http import FetchError
from metal_intelligence.models import Article, ArticleUrlAlias, Source
from metal_intelligence.worker import run_once


@dataclass(frozen=True)
class FakeFetchResponse:
    requested_url: str
    final_url: str
    headers: dict[str, str]
    body: bytes


HTML_PAGE = (
    b"<html><head><title>Copper 2026</title>"
    b"<meta property='article:published_time' content='2026-12-01T08:00:00Z'>"
    b"</head><body><p>Copper demand increased.</p></body></html>"
)


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        yield factory
    finally:
        engine.dispose()


def _add_source(session: Session, url: str, *, enabled: bool = True) -> Source:
    source = Source(name=f"Source {url}", url=url, enabled=enabled)
    session.add(source)
    session.commit()
    return source


def test_worker_extracts_and_persists_articles(session_factory):
    with session_factory() as session:
        source = _add_source(session, "https://example.com/copper-news")

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return FakeFetchResponse(
            final_url="https://example.com/copper-news/final",
            requested_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 1
    assert summary.failed == 0
    assert summary.processed == 1
    assert calls == ["https://example.com/copper-news"]

    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article is not None
        assert article.url == "https://example.com/copper-news/final"
        assert article.title == "Copper 2026"
        assert article.status == "extracted"
        assert "Copper demand increased." in article.extracted_text
        assert article.published_at is not None
        assert article.source_id == source.id
        assert summary.outcomes[0].article_id == article.id


def test_worker_is_idempotent_across_reruns(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/copper-news")

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return FakeFetchResponse(
            final_url="https://example.com/copper-news/final",
            requested_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    first = run_once(session_factory, fetch=fake_fetch)
    second = run_once(session_factory, fetch=fake_fetch)

    assert first.extracted == 1
    assert second.extracted == 0
    assert second.skipped == 1
    assert second.processed == 0
    # مقاله با URL نهایی ذخیره شده است؛ اجرای دوم نباید HTTP بگیرد.
    assert calls == ["https://example.com/copper-news"]

    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article is not None
        assert article.requested_url == "https://example.com/copper-news"
        assert article.url == "https://example.com/copper-news/final"
        assert len(session.scalars(select(Article)).all()) == 1


def test_worker_skips_refetch_for_redirecting_source_url(session_factory):
    # منبعی که URL آن به مقاله‌ای با URL نهایی متفاوت redirect می‌شود.
    with session_factory() as session:
        _add_source(session, "https://example.com/short-link")

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return FakeFetchResponse(
            final_url="https://example.com/real-article",
            requested_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    run_once(session_factory, fetch=fake_fetch)
    summary = run_once(session_factory, fetch=fake_fetch)

    # فقط یک درخواست HTTP در کل دو اجرا؛ URL اولیهٔ منبع در requested_url نگه داشته می‌شود.
    assert calls == ["https://example.com/short-link"]
    assert summary.extracted == 0
    assert summary.skipped == 1


def test_worker_skips_disabled_sources(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/disabled", enabled=False)

    def unexpected_fetch(url, **kwargs):
        raise AssertionError("Disabled sources must not be fetched.")

    summary = run_once(session_factory, fetch=unexpected_fetch)

    assert summary.processed == 0
    assert summary.skipped == 0
    assert summary.outcomes == ()


def test_worker_does_not_persist_transient_fetch_failures(session_factory):
    with session_factory() as session:
        source = _add_source(session, "https://example.com/broken")

    def failing_fetch(url, **kwargs):
        raise FetchError("Connection refused.")

    summary = run_once(session_factory, fetch=failing_fetch)

    assert summary.extracted == 0
    assert summary.failed == 1
    assert summary.outcomes[0].error == "FetchError"
    assert summary.outcomes[0].source_id == source.id

    # خطای گذرا ذخیره نمی‌شود تا اجرای بعدی دوباره تلاش کند.
    with session_factory() as session:
        assert session.scalars(select(Article)).all() == []

    summary_again = run_once(session_factory, fetch=failing_fetch)
    assert summary_again.failed == 1


def test_worker_rejects_invalid_encoding_without_persisting_article(session_factory):
    with session_factory() as session:
        source = _add_source(session, "https://example.com/bad-encoding")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            final_url=url,
            requested_url=url,
            headers={"content-type": "text/html"},
            body="<html><body><p>سلام</p></body></html>".encode("cp1256"),
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 0
    assert summary.failed == 1
    assert summary.outcomes[0].source_id == source.id
    assert summary.outcomes[0].error == "EncodingError"
    with session_factory() as session:
        assert session.scalars(select(Article)).all() == []


def test_worker_deduplicates_sources_redirecting_to_same_article(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/feed-a")
        _add_source(session, "https://example.com/feed-b")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            final_url="https://example.com/shared-article",
            requested_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    calls: list[str] = []

    def counting_fetch(url, **kwargs):
        calls.append(url)
        return fake_fetch(url, **kwargs)

    first = run_once(session_factory, fetch=counting_fetch)
    second = run_once(session_factory, fetch=counting_fetch)

    # اجرای اول: هر دو منبع دریافت می‌شوند اما تنها یک مقاله ساخته می‌شود.
    assert first.extracted == 1
    assert first.skipped == 1
    assert sorted(calls) == ["https://example.com/feed-a", "https://example.com/feed-b"]

    # اجرای دوم: هر دو منبع بدون هیچ درخواست HTTP رد می‌شوند.
    assert second.extracted == 0
    assert second.failed == 0
    assert second.skipped == 2
    assert second.processed == 0
    # ترتیب پردازش منابع به created_at/id وابسته است؛ فقط مجموعهٔ فراخوانی‌ها مهم است.
    assert sorted(calls) == ["https://example.com/feed-a", "https://example.com/feed-b"]

    with session_factory() as session:
        assert len(session.scalars(select(Article)).all()) == 1
        aliases = session.scalars(select(ArticleUrlAlias)).all()
        assert sorted(alias.requested_url for alias in aliases) == [
            "https://example.com/feed-a",
            "https://example.com/feed-b",
        ]


def test_worker_finds_article_through_alias_only(session_factory):
    # مقاله‌ای که نه url و نه requested_url آن با URL منبع مطابقت دارد؛
    # تنها مسیر شناسایی، جدول article_url_aliases است.
    with session_factory() as session:
        source = _add_source(session, "https://example.com/feed-a")
        article = Article(
            source_id=source.id,
            requested_url="https://example.com/unrelated-origin",
            url="https://example.com/real-article",
            extracted_text="Body.",
            status="extracted",
        )
        session.add(article)
        session.flush()
        session.add(
            ArticleUrlAlias(
                article_id=article.id,
                requested_url="https://example.com/feed-a",
            )
        )
        session.commit()
        article_id = article.id

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return FakeFetchResponse(
            final_url="https://example.com/real-article",
            requested_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    # شناسایی از طریق alias بدون هیچ درخواست HTTP انجام شده است.
    assert calls == []
    assert summary.extracted == 0
    assert summary.skipped == 1
    assert summary.outcomes[0].article_id == article_id
    assert summary.outcomes[0].source_id == source.id


def test_worker_limit_restricts_processed_sources(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/a")
        _add_source(session, "https://example.com/b")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    summary = run_once(session_factory, fetch=fake_fetch, limit=1)

    assert summary.processed == 1
    assert summary.extracted == 1

    with session_factory() as session:
        assert len(session.scalars(select(Article)).all()) == 1


def test_worker_rejects_invalid_limit(session_factory):
    with pytest.raises(ValueError):
        run_once(session_factory, limit=-1)
    with pytest.raises(ValueError):
        run_once(session_factory, limit=True)


def test_worker_uses_real_fetch_url_by_default():
    import inspect

    from metal_intelligence.fetching import fetch_url as real_fetch_url
    from metal_intelligence.worker import run_once as real_run_once

    signature = inspect.signature(real_run_once)
    assert signature.parameters["fetch"].default is real_fetch_url


def test_worker_summary_ids_are_uuids(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/ids")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert isinstance(summary.outcomes[0].source_id, uuid.UUID)


def test_worker_does_not_persist_empty_extraction_and_retries(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/js-page")

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        # صفحهٔ JS-رندر: هیچ پاراگرافی استخراج نمی‌شود.
        return FakeFetchResponse(
            requested_url=url,
            final_url="https://example.com/js-page",
            headers={"content-type": "text/html; charset=utf-8"},
            body=b"<html><body><div>loading</div></body></html>",
        )

    first = run_once(session_factory, fetch=fake_fetch)
    second = run_once(session_factory, fetch=fake_fetch)

    # صفحهٔ خالی ذخیره نمی‌شود و خطای گذرا ثبت می‌شود.
    assert first.extracted == 0
    assert first.failed == 1
    assert first.outcomes[0].error == "EmptyArticleError"

    with session_factory() as session:
        assert session.scalars(select(Article)).all() == []

    # خطای گذراست؛ اجرای بعدی دوباره تلاش می‌کند.
    assert second.failed == 1
    assert len(calls) == 2


def test_worker_rejects_non_html_response(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/report.pdf")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "application/pdf"},
            body=b"%PDF-1.7 binary",
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 0
    assert summary.failed == 1
    assert summary.outcomes[0].error == "UnsupportedResponseMediaTypeError"

    with session_factory() as session:
        assert session.scalars(select(Article)).all() == []


def test_worker_isolates_database_errors_per_source():
    from sqlalchemy import create_engine
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session, sessionmaker

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    commit_state = {"count": 0}

    class FlakySession(Session):
        def commit(self):
            # دو commit اول مال ساخت منابع است؛ سومی اولین منبع پردازش‌شده است.
            commit_state["count"] += 1
            if commit_state["count"] == 3:
                self.rollback()
                raise IntegrityError("INSERT INTO articles", {}, Exception("database exploded"))
            return super().commit()

    factory = sessionmaker(
        bind=engine,
        class_=FlakySession,
        autoflush=False,
        expire_on_commit=False,
    )

    with factory() as session:
        _add_source(session, "https://example.com/broken-db")
        _add_source(session, "https://example.com/healthy")

    summary = run_once(
        factory,
        fetch=lambda url, **kw: FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        ),
    )

    # خطای دیتابیس فقط منبع اول را شکسته و اجرا برای منبع دوم ادامه یافته است.
    failed = [outcome for outcome in summary.outcomes if not outcome.ok]
    succeeded = [outcome for outcome in summary.outcomes if outcome.ok]
    assert summary.failed == 1
    assert summary.extracted == 1
    assert failed[0].error == "IntegrityError"
    assert succeeded[0].source_url != failed[0].source_url

    with factory() as session:
        articles = session.scalars(select(Article)).all()
        assert len(articles) == 1
        assert articles[0].url != failed[0].source_url

    engine.dispose()


def test_worker_truncates_overlong_title_instead_of_failing(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/long-title")

    long_title = "T" * 600

    def fake_fetch(url, **kwargs):
        body = (
            f"<html><head><title>{long_title}</title></head>"
            "<body><p>Text.</p></body></html>".encode()
        )
        return FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=body,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 1
    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article is not None
        assert len(article.title) == 500


def test_worker_survives_total_database_outage_between_sources():
    """پس از rollback، حتی refresh اشیای ORM هم ممکن نیست باشد.

    خطای دیتابیس در منبع اول همهٔ اشیای ORM بارگذاری‌شده را منقضی می‌کند؛
    اگر حلقه روی خودِ اشیا بچرخد، دسترسی به ویژگی‌ها در منبع بعدی refresh
    می‌زند و خارج از try اجرا را می‌شکند. این تست دیتابیس را پس از خطای
    اول کاملاً از دسترس خارج می‌کند تا اجرا باید بدون آن ادامه یابد.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session, sessionmaker

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    commit_state = {"count": 0}

    def _raise_outage():
        return OperationalError("SELECT sources", {}, Exception("connection lost"))

    class OutageSession(Session):
        def commit(self):
            # دو commit اول مال ساخت منابع است؛ سومی اولین منبع پردازش‌شده است.
            commit_state["count"] += 1
            if commit_state["count"] >= 3:
                self.rollback()
                raise _raise_outage()
            return super().commit()

        def scalar(self, statement, *args, **kwargs):
            if commit_state["count"] >= 3:
                raise _raise_outage()
            return super().scalar(statement, *args, **kwargs)

        def scalars(self, statement, *args, **kwargs):
            if commit_state["count"] >= 3:
                raise _raise_outage()
            return super().scalars(statement, *args, **kwargs)

        def execute(self, statement, *args, **kwargs):
            if commit_state["count"] >= 3:
                raise _raise_outage()
            return super().execute(statement, *args, **kwargs)

    factory = sessionmaker(
        bind=engine,
        class_=OutageSession,
        autoflush=False,
        expire_on_commit=False,
    )

    with factory() as session:
        _add_source(session, "https://example.com/outage-1")
        _add_source(session, "https://example.com/outage-2")

    summary = run_once(
        factory,
        fetch=lambda url, **kw: FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=HTML_PAGE,
        ),
    )

    # اجرا نباید با خطا تمام شود؛ هر دو منبع به‌صورت مستقل failed شده‌اند.
    assert summary.failed == 2
    assert summary.extracted == 0
    assert all(outcome.error == "OperationalError" for outcome in summary.outcomes)

    engine.dispose()


def test_worker_rejects_missing_content_type_before_html_extraction(session_factory):
    with session_factory() as session:
        _add_source(session, "https://example.com/no-content-type")

    def fake_fetch(url, **kwargs):
        return FakeFetchResponse(
            requested_url=url,
            final_url=url,
            headers={},
            body=HTML_PAGE,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 0
    assert summary.failed == 1
    assert summary.outcomes[0].error == "UnsupportedResponseMediaTypeError"
    with session_factory() as session:
        assert session.scalars(select(Article)).all() == []
