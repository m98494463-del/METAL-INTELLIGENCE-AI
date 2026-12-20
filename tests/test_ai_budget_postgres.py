"""Parallel PostgreSQL tests for distributed external-AI spend controls."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import sessionmaker

from metal_intelligence.models import (
    AiProviderControl,
    AiUsageEvent,
    Article,
    Source,
)
from metal_intelligence.services.ai_budget import (
    AiBudgetError,
    AiBudgetPolicy,
    reserve_ai_usage,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL budget tests",
)


def _factory():
    engine = create_engine(
        os.environ["TEST_DATABASE_URL"],
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=10,
    )
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.mark.parametrize(
    ("rate_limit", "concurrency_limit", "per_run_limit", "expected_error"),
    [
        (1, 20, 10.0, "rate limit"),
        (100, 1, 10.0, "concurrency limit"),
        (100, 20, 0.006, "per-run spend ceiling"),
    ],
)
def test_parallel_reservations_cannot_cross_distributed_budget_limits(
    rate_limit, concurrency_limit, per_run_limit, expected_error
):
    engine, factory = _factory()
    provider = f"openai-budget-test-{uuid4().hex[:12]}"
    source_id = None
    article_id = None
    reservations = []
    run_id = uuid4()
    policy = AiBudgetPolicy(
        max_input_tokens=256,
        max_output_tokens=256,
        max_requests_per_minute=rate_limit,
        max_concurrent_requests=concurrency_limit,
        per_run_spend_limit_usd=per_run_limit,
        rolling_spend_limit_usd=100.0,
        rolling_window_days=30,
        input_price_per_million_usd=10.0,
        output_price_per_million_usd=10.0,
        lease_seconds=120,
    )
    try:
        with factory() as session:
            source = Source(
                name="Parallel AI budget test",
                url=f"https://example.test/source/{uuid4()}",
            )
            session.add(source)
            session.flush()
            article = Article(
                source_id=source.id,
                requested_url=f"https://example.test/article/{uuid4()}",
                url=f"https://example.test/article/{uuid4()}",
                title="Budget concurrency test",
                extracted_text="A bounded test article.",
                status="extracted",
            )
            session.add_all(
                [
                    article,
                    AiProviderControl(provider_name=provider),
                ]
            )
            session.commit()
            source_id = source.id
            article_id = article.id

        def reserve(_index):
            try:
                result = reserve_ai_usage(
                    factory,
                    run_id=run_id,
                    article_id=article_id,
                    provider=provider,
                    model="test-model",
                    request_count=1,
                    policy=policy,
                )
                return ("reserved", result)
            except AiBudgetError as exc:
                return ("blocked", str(exc))

        with ThreadPoolExecutor(max_workers=8) as executor:
            outcomes = list(executor.map(reserve, range(8)))

        reservations = [value for state, value in outcomes if state == "reserved"]
        blocked = [value for state, value in outcomes if state == "blocked"]
        assert len(reservations) == 1
        assert len(blocked) == 7
        assert all(expected_error in message for message in blocked)

    finally:
        with factory() as session:
            session.execute(delete(AiUsageEvent).where(AiUsageEvent.provider == provider))
            session.execute(
                delete(AiProviderControl).where(AiProviderControl.provider_name == provider)
            )
            if article_id is not None:
                session.execute(delete(Article).where(Article.id == article_id))
            if source_id is not None:
                session.execute(delete(Source).where(Source.id == source_id))
            session.commit()
        engine.dispose()



def test_two_sequential_provider_calls_consume_one_concurrency_slot():
    engine, factory = _factory()
    provider = f"openai-budget-sequential-{uuid4().hex[:12]}"
    source_id = None
    article_id = None
    policy = AiBudgetPolicy(
        max_input_tokens=256,
        max_output_tokens=256,
        max_requests_per_minute=100,
        max_concurrent_requests=1,
        per_run_spend_limit_usd=10.0,
        rolling_spend_limit_usd=100.0,
        rolling_window_days=30,
        input_price_per_million_usd=10.0,
        output_price_per_million_usd=10.0,
        lease_seconds=120,
    )
    try:
        with factory() as session:
            source = Source(
                name="Sequential AI budget test",
                url=f"https://example.test/source/{uuid4()}",
            )
            session.add(source)
            session.flush()
            article = Article(
                source_id=source.id,
                requested_url=f"https://example.test/article/{uuid4()}",
                url=f"https://example.test/article/{uuid4()}",
                title="Sequential concurrency test",
                extracted_text="A bounded test article.",
                status="extracted",
            )
            session.add_all(
                [article, AiProviderControl(provider_name=provider)]
            )
            session.commit()
            source_id = source.id
            article_id = article.id

        first = reserve_ai_usage(
            factory,
            run_id=uuid4(),
            article_id=article_id,
            provider=provider,
            model="test-model",
            request_count=2,
            policy=policy,
        )
        assert first.request_count == 2

        with pytest.raises(AiBudgetError, match="concurrency limit"):
            reserve_ai_usage(
                factory,
                run_id=uuid4(),
                article_id=article_id,
                provider=provider,
                model="test-model",
                request_count=2,
                policy=policy,
            )
    finally:
        with factory() as session:
            session.execute(delete(AiUsageEvent).where(AiUsageEvent.provider == provider))
            session.execute(
                delete(AiProviderControl).where(AiProviderControl.provider_name == provider)
            )
            if article_id is not None:
                session.execute(delete(Article).where(Article.id == article_id))
            if source_id is not None:
                session.execute(delete(Source).where(Source.id == source_id))
            session.commit()
        engine.dispose()
