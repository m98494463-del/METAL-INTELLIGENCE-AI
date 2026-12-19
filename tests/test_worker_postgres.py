"""PostgreSQL concurrency tests for worker article idempotency."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, ArticleUrlAlias, Source
from metal_intelligence.worker import run_once

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL concurrency tests",
)

_HTML = (
    b"<html><head><title>Concurrent copper article</title></head>"
    b"<body><p>One final article must be persisted.</p></body></html>"
)


@pytest.mark.parametrize("worker_count", [2, 4])
def test_concurrent_workers_persist_one_article_and_report_losers_as_skipped(
    worker_count: int,
) -> None:
    """Concurrent workers fetching the same Source must converge on one Article."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    source_url = f"https://example.com/concurrent-worker/{uuid4()}"
    final_url = f"{source_url}/canonical"
    source_id = None

    try:
        with factory() as session:
            source = Source(name="Concurrent worker source", url=source_url)
            session.add(source)
            session.commit()
            source_id = source.id

        # Every worker reaches fetch only after its initial duplicate lookups.
        # The barrier therefore forces the check-then-insert race deterministically.
        fetch_barrier = Barrier(worker_count)

        def concurrent_fetch(url: str) -> FetchResponse:
            assert url == source_url
            fetch_barrier.wait(timeout=20)
            return FetchResponse(
                requested_url=url,
                final_url=final_url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=_HTML,
            )

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            summaries = list(
                executor.map(
                    lambda _index: run_once(factory, fetch=concurrent_fetch),
                    range(worker_count),
                )
            )

        assert sum(summary.extracted for summary in summaries) == 1
        assert sum(summary.skipped for summary in summaries) == worker_count - 1
        assert sum(summary.failed for summary in summaries) == 0
        assert sum(summary.processed for summary in summaries) == 1

        with factory() as session:
            articles = session.scalars(
                select(Article).where(Article.source_id == source_id)
            ).all()
            assert len(articles) == 1
            article = articles[0]
            assert article.url == final_url

            aliases = session.scalars(
                select(ArticleUrlAlias).where(
                    ArticleUrlAlias.requested_url == source_url
                )
            ).all()
            assert len(aliases) == 1
            assert aliases[0].article_id == article.id

        outcome_ids = {
            outcome.article_id
            for summary in summaries
            for outcome in summary.outcomes
        }
        assert outcome_ids == {articles[0].id}
        assert all(
            outcome.ok
            for summary in summaries
            for outcome in summary.outcomes
        )
    finally:
        if source_id is not None:
            with factory() as session:
                article_ids = select(Article.id).where(Article.source_id == source_id)
                session.execute(
                    delete(ArticleUrlAlias).where(ArticleUrlAlias.article_id.in_(article_ids))
                )
                session.execute(delete(Article).where(Article.source_id == source_id))
                session.execute(delete(Source).where(Source.id == source_id))
                session.commit()
        engine.dispose()
