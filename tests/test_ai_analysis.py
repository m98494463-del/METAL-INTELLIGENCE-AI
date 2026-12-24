from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from oidc_test_helpers import verified_reviewer_identity
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.ai import (
    AiAnalysisResult,
    AiProviderError,
    AiTokenUsage,
    ArticleContext,
    MockAiProvider,
    RelationContext,
    RelationDecision,
    RelationResults,
    validate_analysis_result,
    validate_relation_decisions,
)
from metal_intelligence.db.base import Base
from metal_intelligence.models import (
    AiUsageEvent,
    Article,
    ArticleAnalysis,
    ArticleExcerptApprovalEvent,
    ArticleRelation,
    Reviewer,
    Source,
)
from metal_intelligence.services.ai_analysis import (
    AiAnalysisError,
    _input_hash,
    _validate_excerpt_derived_output,
    analyze_article,
    analyze_articles,
)
from metal_intelligence.services.ai_budget import (
    AiBudgetError,
    AiBudgetPolicy,
    mark_ai_usage_uncertain,
    reserve_ai_usage,
    settle_ai_usage,
)
from metal_intelligence.services.reviews import (
    approve_article_excerpt,
)


def _factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _budget_policy(**overrides):
    values = {
        "max_input_tokens": 1000,
        "max_output_tokens": 1000,
        "max_requests_per_minute": 30,
        "max_concurrent_requests": 4,
        "per_run_spend_limit_usd": 0.10,
        "rolling_spend_limit_usd": 1.00,
        "rolling_window_days": 30,
        "input_price_per_million_usd": 0.15,
        "output_price_per_million_usd": 0.60,
        "lease_seconds": 120,
        "require_postgresql": False,
    }
    values.update(overrides)
    return AiBudgetPolicy(**values)


def _add_article(
    factory,
    url: str,
    title: str,
    text: str,
    *,
    created_at: datetime | None = None,
    article_id: UUID | None = None,
) -> Article:
    with factory() as session:
        source = Source(name=title, url=f"{url}/source")
        session.add(source)
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url=url,
            url=url,
            title=title,
            extracted_text=text,
            status="extracted",
        )
        if article_id is not None:
            article.id = article_id
        if created_at is not None:
            article.created_at = created_at
        session.add(article)
        session.commit()
        return article


class _CountingProvider:
    name = "test-provider"
    model = "test-model-v1"
    sends_data_externally = False

    def __init__(self, *, on_analyze=None, fail=False, relation_target=None):
        self.on_analyze = on_analyze
        self.fail = fail
        self.relation_target = relation_target
        self.analysis_calls = 0
        self.relation_calls = 0
        self.last_article = None
        self.last_relation_article = None
        self.last_candidates = ()

    def analyze(self, article):
        self.analysis_calls += 1
        self.last_article = article
        if self.on_analyze is not None:
            callback, self.on_analyze = self.on_analyze, None
            callback()
        if self.fail:
            raise RuntimeError("private-provider-payload")
        excerpt_only = article.rights_scope == "excerpt_only"
        return AiAnalysisResult(
            summary=article.text if excerpt_only else "bounded summary",
            translated_title=None if excerpt_only else "translated title",
            translated_text=article.text if excerpt_only else "translated text",
            extracted_data={} if excerpt_only else {"metal": "copper"},
            usage=AiTokenUsage(input_tokens=200, output_tokens=100),
        )

    def find_relations(self, article, candidates):
        self.relation_calls += 1
        self.last_relation_article = article
        self.last_candidates = tuple(candidates)
        usage = AiTokenUsage(input_tokens=100, output_tokens=50) if candidates else None
        if self.relation_target is None:
            return RelationResults((), usage=usage)
        reason = "test-relation"
        if article.rights_scope == "excerpt_only" or any(
            candidate.rights_scope == "excerpt_only"
            for candidate in candidates
            if candidate.article_id == self.relation_target
        ):
            reason = None
        return RelationResults(
            (
                RelationDecision(
                    target_id=self.relation_target,
                    relation_type="related",
                    confidence=0.75,
                    reason=reason,
                ),
            ),
            usage=usage,
        )


def test_analysis_and_relations_are_separate_and_idempotent():
    engine, factory = _factory()
    try:
        first = _add_article(
            factory,
            "https://news.example/copper-1",
            "Copper news",
            "Copper demand increased in markets.",
        )
        second = _add_article(
            factory,
            "https://news.example/copper-2",
            "Copper production",
            "Copper production recovered in markets.",
        )
        provider = MockAiProvider()
        counted_analysis = 0
        counted_relations = 0
        original_analyze = provider.analyze
        original_relations = provider.find_relations

        def analyze(article):
            nonlocal counted_analysis
            counted_analysis += 1
            return original_analyze(article)

        def find_relations(article, candidates):
            nonlocal counted_relations
            counted_relations += 1
            return original_relations(article, candidates)

        provider.analyze = analyze
        provider.find_relations = find_relations

        analysis = analyze_article(factory, first.id, provider)
        assert analysis.summary == "[mock] Copper demand increased in markets."
        assert analysis.translated_title.startswith("[mock-fa]")
        assert analysis.extracted_data["mock"] is True
        assert analysis.completed_at is not None
        with factory() as session:
            relations = session.scalars(select(ArticleRelation)).all()
            assert len(relations) == 1
            assert {relations[0].article_id, relations[0].related_article_id} == {
                first.id,
                second.id,
            }
            assert session.get(Article, first.id).review_status == "pending"

        again = analyze_article(factory, first.id, provider)
        assert again.input_hash == analysis.input_hash
        assert counted_analysis == 1
        assert counted_relations == 1
    finally:
        engine.dispose()


def test_new_candidate_during_analysis_does_not_invalidate_paid_work():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Original article.")
        inserted = []

        def insert_new_article():
            inserted.append(
                _add_article(factory, "https://news.example/new", "New", "New candidate text.")
            )

        provider = _CountingProvider(on_analyze=insert_new_article)
        analysis = analyze_article(factory, article.id, provider)

        assert analysis.article_id == article.id
        assert len(inserted) == 1
        assert provider.analysis_calls == 1
        assert provider.relation_calls == 1
        # The newly arriving candidate is considered on future new-article
        # analyses, but does not force the existing article through the provider.
        analyze_article(factory, article.id, provider)
        assert provider.analysis_calls == 1
        assert provider.relation_calls == 1
    finally:
        engine.dispose()


def test_only_change_to_the_analyzed_article_invalidates_its_hash():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Original article.")
        provider = _CountingProvider(
            on_analyze=lambda: _change_article(factory, article.id, "Changed article text.")
        )
        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, article.id, provider)
        assert error.value.error_type == "ArticleChangedDuringAnalysis"
        with factory() as session:
            assert session.get(ArticleAnalysis, article.id) is None
    finally:
        engine.dispose()


def _change_article(factory, article_id, text):
    with factory() as session:
        article = session.get(Article, article_id)
        article.extracted_text = text
        session.commit()


def test_relation_candidates_are_bounded_and_never_include_full_text():
    engine, factory = _factory()
    try:
        source_text = "Source sentence. " + ("source private full body " * 3_000)
        article = _add_article(factory, "https://news.example/source", "Source", source_text)
        for index in range(25):
            full_text = f"candidate-{index} opening sentence. " + (
                f"FULL_BODY_SENTINEL_{index} " * 200
            )
            _add_article(
                factory,
                f"https://news.example/candidate-{index}",
                f"Candidate {index}",
                full_text,
            )

        provider = _CountingProvider()
        analyze_article(factory, article.id, provider)

        assert provider.last_article is not None
        assert len(provider.last_article.text) <= 32_000
        assert provider.last_relation_article is not None
        assert len(provider.last_relation_article.excerpt) <= 1_200
        assert len(provider.last_candidates) <= 15
        assert all(len(candidate.excerpt) <= 500 for candidate in provider.last_candidates)
        long_candidate_body = "candidate opening sentence. " + ("FULL_BODY_SENTINEL " * 200)
        assert all(
            len(candidate.excerpt) < len(long_candidate_body)
            for candidate in provider.last_candidates
        )
        assert (
            sum(
                len(candidate.title or "") + len(candidate.excerpt)
                for candidate in provider.last_candidates
            )
            <= 10_000
        )
    finally:
        engine.dispose()


def test_change_to_candidate_does_not_recompute_previous_analysis():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "Copper demand increased.")
        _add_article(factory, "https://news.example/b", "B", "Copper production recovered.")
        provider = _CountingProvider()
        original = analyze_article(factory, first.id, provider)

        with factory() as session:
            candidate = session.scalar(select(Article).where(Article.title == "B"))
            candidate.extracted_text = "Unrelated aluminum inventory."
            session.commit()

        again = analyze_article(factory, first.id, provider)
        assert again.input_hash == original.input_hash
        assert provider.analysis_calls == 1
        assert provider.relation_calls == 1
    finally:
        engine.dispose()


def test_batch_limit_counts_only_missing_or_stale_analyses():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "First text.")
        _add_article(factory, "https://news.example/b", "B", "Second text.")
        _add_article(factory, "https://news.example/c", "C", "Third text.")
        provider = _CountingProvider()
        analyze_article(factory, first.id, provider)

        provider.analysis_calls = 0
        provider.relation_calls = 0
        summary = analyze_articles(factory, provider, limit=2)

        assert summary.analyzed == 2
        assert summary.failed == 0
        assert provider.analysis_calls == 2
        assert provider.relation_calls == 2
        with factory() as session:
            assert len(session.scalars(select(ArticleAnalysis)).all()) == 3
    finally:
        engine.dispose()


def test_batch_reselects_article_when_owned_relations_are_missing():
    engine, factory = _factory()
    try:
        first = _add_article(
            factory,
            "https://news.example/copper-1",
            "Copper news",
            "Copper demand increased in markets.",
        )
        second = _add_article(
            factory,
            "https://news.example/copper-2",
            "Copper production",
            "Copper production recovered in markets.",
        )
        # Batch orders by created_at and then UUID. Make the intended article
        # deterministic instead of depending on randomly generated UUID order.
        with factory() as session:
            session.get(Article, first.id).created_at = datetime(2026, 1, 1, tzinfo=UTC)
            session.get(Article, second.id).created_at = datetime(2026, 1, 2, tzinfo=UTC)
            session.commit()

        provider = _CountingProvider(relation_target=second.id)
        analyze_article(factory, first.id, provider)

        with factory() as session:
            stored = session.get(ArticleAnalysis, first.id)
            assert stored is not None
            assert stored.relation_count == 1
            session.execute(
                delete(ArticleRelation).where(ArticleRelation.source_article_id == first.id)
            )
            session.commit()

        provider.analysis_calls = 0
        provider.relation_calls = 0
        summary = analyze_articles(factory, provider, limit=1)

        assert summary.analyzed == 1
        assert summary.failed == 0
        assert provider.analysis_calls == 1
        assert provider.relation_calls == 1
        with factory() as session:
            stored = session.get(ArticleAnalysis, first.id)
            assert stored is not None
            assert stored.relation_count == 1
            assert (
                session.scalar(
                    select(ArticleRelation.id).where(ArticleRelation.source_article_id == first.id)
                )
                is not None
            )
    finally:
        engine.dispose()


def test_batch_reselects_article_when_its_own_hash_is_stale():
    engine, factory = _factory()
    try:
        first = _add_article(
            factory,
            "https://news.example/a",
            "A",
            "First text.",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        second = _add_article(
            factory,
            "https://news.example/b",
            "B",
            "Second text.",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        provider = _CountingProvider()
        analyze_article(factory, first.id, provider)
        _change_article(factory, first.id, "Updated first text.")

        provider.analysis_calls = 0
        provider.relation_calls = 0
        summary = analyze_articles(factory, provider, limit=1)

        assert summary.analyzed == 1
        assert summary.failed == 0
        assert provider.analysis_calls == 1
        assert provider.last_article is not None
        assert provider.last_article.article_id == first.id
        with factory() as session:
            stored = session.get(ArticleAnalysis, first.id)
            current = session.get(Article, first.id)
            assert stored is not None
            assert current is not None
            assert stored.input_hash == _input_hash(current, provider)
            assert stored.summary == "bounded summary"
            assert session.get(ArticleAnalysis, second.id) is None
    finally:
        engine.dispose()


def test_batch_limit_one_selects_oldest_missing_article():
    engine, factory = _factory()
    try:
        older = _add_article(
            factory,
            "https://news.example/older",
            "Older",
            "Older text.",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        newer = _add_article(
            factory,
            "https://news.example/newer",
            "Newer",
            "Newer text.",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        provider = _CountingProvider()

        summary = analyze_articles(factory, provider, limit=1)

        assert summary.analyzed == 1
        assert summary.failed == 0
        assert provider.analysis_calls == 1
        assert provider.last_article is not None
        assert provider.last_article.article_id == older.id
        with factory() as session:
            assert session.get(ArticleAnalysis, older.id) is not None
            assert session.get(ArticleAnalysis, newer.id) is None
    finally:
        engine.dispose()


def test_invalid_relation_target_is_rejected_before_persistence():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Article text.")
        provider = _CountingProvider(relation_target=article.id)
        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, article.id, provider)
        assert error.value.error_type == "InvalidRelationTarget"
        with factory() as session:
            assert session.get(ArticleAnalysis, article.id) is None
    finally:
        engine.dispose()


def test_provider_failure_hides_payload_and_preserves_no_partial_analysis():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Article text.")
        provider = _CountingProvider(fail=True)
        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, article.id, provider)
        assert "private-provider-payload" not in str(error.value)
        assert error.value.error_type == "RuntimeError"
        with factory() as session:
            assert session.get(ArticleAnalysis, article.id) is None
    finally:
        engine.dispose()


def test_batch_continues_after_one_provider_failure():
    engine, factory = _factory()
    try:
        _add_article(factory, "https://news.example/a", "A", "First text.")
        _add_article(factory, "https://news.example/b", "B", "Second text.")
        provider = _CountingProvider(fail=True)
        summary = analyze_articles(factory, provider)
        assert summary.analyzed == 0
        assert summary.failed == 2
        assert summary.errors == ("RuntimeError", "RuntimeError")
        assert "private-provider-payload" not in str(summary.errors)
    finally:
        engine.dispose()


def test_provider_contract_rejects_non_json_data_and_invalid_relations():
    article = ArticleContext(uuid4(), "Title", "Article text", "https://news.example/a")
    candidate = RelationContext(uuid4(), "Other", "Opening excerpt.")
    invalid = AiAnalysisResult(
        summary="summary",
        translated_title=None,
        translated_text=None,
        extracted_data={"not_json": float("nan")},
    )
    with pytest.raises(AiProviderError):
        validate_analysis_result(invalid)

    relation = RelationDecision(
        target_id=article.article_id,
        relation_type="related",
        confidence=0.5,
    )
    with pytest.raises(AiProviderError):
        validate_relation_decisions(
            (relation,),
            article=RelationContext(article.article_id, article.title, article.text),
            candidates=(candidate,),
        )


def test_batch_limit_and_provider_identity_are_validated():
    engine, factory = _factory()
    try:
        for invalid_limit in (0, -1, 1001, True):
            with pytest.raises(ValueError):
                analyze_articles(factory, _CountingProvider(), limit=invalid_limit)

        article = _add_article(factory, "https://news.example/a", "A", "Article text.")

        class InvalidProvider(_CountingProvider):
            name = "invalid\nprovider"

        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, article.id, InvalidProvider())
        assert error.value.error_type == "InvalidProviderIdentity"
    finally:
        engine.dispose()


def test_ai_migration_is_single_child_of_queue_revision():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).parents[1]
    config = Config()
    config.set_main_option("script_location", str(root / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261220_0009"]
    revision = scripts.get_revision("20261220_0009")
    assert revision is not None
    assert revision.down_revision == "20261220_0008"


def _approve_article(factory, article_id, legal_basis, subject=None):
    from datetime import UTC, datetime

    with factory() as session:
        reviewer = Reviewer(
            identity_provider="https://identity.example.test/realms/metals",
            subject=subject or f"reviewer-{uuid4()}",
            display_name="External AI reviewer",
        )
        session.add(reviewer)
        session.flush()
        article = session.get(Article, article_id)
        article.review_status = "approved"
        article.reviewed_by = reviewer.id
        article.reviewed_at = datetime.now(UTC)
        article.legal_basis = legal_basis
        session.commit()


def _approve_excerpt_for_test(factory, monkeypatch, article, original, excerpt, subject):
    _approve_article(factory, article.id, "excerpt_only", subject=subject)
    start = original.index(excerpt)
    identity = verified_reviewer_identity(
        monkeypatch, subject=subject, audience="metal-intelligence-test"
    )
    return approve_article_excerpt(
        factory,
        article_id=article.id,
        identity=identity,
        excerpt=excerpt,
        source_start=start,
        source_end=start + len(excerpt),
    )


def test_external_provider_requires_human_approval_and_full_text_legal_basis():
    engine, factory = _factory()
    try:
        pending = _add_article(
            factory,
            "https://news.example/pending",
            "Copper pending",
            "Copper demand is rising.",
        )
        provider = _CountingProvider()
        provider.sends_data_externally = True

        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, pending.id, provider)
        assert error.value.error_type == "ArticleNotApprovedForExternalAI"
        assert provider.analysis_calls == 0
        assert provider.relation_calls == 0

        excerpt_only = _add_article(
            factory,
            "https://news.example/excerpt",
            "Copper excerpt",
            "Copper supply is constrained.",
        )
        _approve_article(factory, excerpt_only.id, "excerpt_only")
        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, excerpt_only.id, provider)
        assert error.value.error_type == "ApprovedExcerptMissingOrStale"
        assert provider.analysis_calls == 0
    finally:
        engine.dispose()


def test_external_provider_candidates_must_be_approved_and_legally_cleared():
    engine, factory = _factory()
    try:
        primary = _add_article(
            factory, "https://news.example/primary", "Copper primary", "Copper demand rose."
        )
        approved_candidate = _add_article(
            factory,
            "https://news.example/approved",
            "Copper approved",
            "Copper mining output rose.",
        )
        pending_candidate = _add_article(
            factory,
            "https://news.example/pending",
            "Copper pending",
            "Copper demand changed.",
        )
        excerpt_candidate = _add_article(
            factory,
            "https://news.example/excerpt",
            "Copper excerpt",
            "Copper supply changed.",
        )

        _approve_article(factory, primary.id, "licensed")
        _approve_article(factory, approved_candidate.id, "permission")
        _approve_article(factory, excerpt_candidate.id, "excerpt_only")

        provider = _CountingProvider()
        provider.sends_data_externally = True
        analyze_article(factory, primary.id, provider, budget_policy=_budget_policy())

        candidate_ids = {candidate.article_id for candidate in provider.last_candidates}
        assert candidate_ids == {approved_candidate.id}
        assert pending_candidate.id not in candidate_ids
        assert excerpt_candidate.id not in candidate_ids
    finally:
        engine.dispose()


def test_relation_candidates_are_ranked_by_keyword_overlap_not_recency_alone():
    engine, factory = _factory()
    try:
        primary = _add_article(
            factory,
            "https://news.example/primary",
            "Copper production",
            "Copper mining output increased.",
        )
        relevant = _add_article(
            factory,
            "https://news.example/relevant",
            "Copper supply",
            "Copper supply expanded at major mines.",
        )
        _add_article(
            factory,
            "https://news.example/unrelated",
            "Nickel market",
            "Nickel inventory moved higher.",
        )

        provider = _CountingProvider()
        analyze_article(factory, primary.id, provider)

        assert [candidate.article_id for candidate in provider.last_candidates] == [relevant.id]
    finally:
        engine.dispose()


def test_excerpt_only_external_ai_receives_only_reviewed_range_and_publishes_no_full_text(
    monkeypatch,
):
    engine, factory = _factory()
    try:
        original = (
            "PRIVATE_LEAD_NOT_APPROVED. "
            "APPROVED_EXCERPT_START Copper supply is tightening at smelters. "
            "Copper treatment charges continue to fall. "
            "PRIVATE_TAIL_NOT_APPROVED."
        )
        article = _add_article(
            factory,
            "https://news.example/excerpt-rights",
            "PRIVATE ORIGINAL TITLE",
            original,
        )
        _approve_article(factory, article.id, "excerpt_only", subject="reviewer-excerpt")
        start = original.index("APPROVED_EXCERPT_START")
        end = original.index("PRIVATE_TAIL_NOT_APPROVED")
        excerpt = original[start:end].strip()
        # The approved range is exact source text; offsets exclude the boundary whitespace.
        source_start = original.index(excerpt)
        source_end = source_start + len(excerpt)
        identity = verified_reviewer_identity(
            monkeypatch, subject="reviewer-excerpt", audience="metal-intelligence-test"
        )
        approval = approve_article_excerpt(
            factory,
            article_id=article.id,
            identity=identity,
            excerpt=excerpt,
            source_start=source_start,
            source_end=source_end,
        )
        assert approval.source_start == source_start

        provider = _CountingProvider()
        provider.sends_data_externally = True
        analyze_article(
            factory, article.id, provider, budget_policy=_budget_policy(), run_id=uuid4()
        )

        assert provider.last_article.text == excerpt
        assert provider.last_article.rights_scope == "excerpt_only"
        assert provider.last_article.title is None
        assert "PRIVATE_LEAD_NOT_APPROVED" not in provider.last_article.text
        assert "PRIVATE_TAIL_NOT_APPROVED" not in provider.last_article.text
        assert len(provider.last_article.text) <= len(excerpt)
        assert provider.last_relation_article.title is None
        with factory() as session:
            stored = session.get(Article, article.id)
            assert stored.approved_excerpt == excerpt
            assert stored.excerpt_source_hash is not None
            assert session.get(ArticleAnalysis, article.id) is not None
            excerpt_events = session.scalars(
                select(ArticleExcerptApprovalEvent).where(
                    ArticleExcerptApprovalEvent.article_id == article.id
                )
            ).all()
            assert len(excerpt_events) == 1
            assert excerpt_events[0].approved_excerpt == excerpt
            assert excerpt_events[0].reviewer_id == stored.excerpt_reviewed_by
    finally:
        engine.dispose()


def test_ai_budget_ledger_settles_actual_usage_and_preserves_redacted_telemetry():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/budget",
            "Budget",
            "Copper markets.",
        )
        policy = _budget_policy()
        run_id = uuid4()
        reservation = reserve_ai_usage(
            factory,
            run_id=run_id,
            article_id=article.id,
            provider="openai-compatible",
            model="test-model",
            request_count=1,
            policy=policy,
        )
        actual = settle_ai_usage(
            factory,
            reservation=reservation,
            input_tokens=400,
            output_tokens=200,
            policy=policy,
        )
        assert actual > 0
        with factory() as session:
            event = session.get(AiUsageEvent, reservation.event_id)
            assert event.status == "completed"
            assert event.input_tokens == 400
            assert event.output_tokens == 200
            assert event.actual_cost_microusd == actual
            assert event.article_id == article.id
            assert event.run_id == run_id
            assert not hasattr(event, "prompt")
            assert not hasattr(event, "article_text")
    finally:
        engine.dispose()


def test_ai_budget_reservations_enforce_rate_and_concurrency_limits():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/budget-limits",
            "Budget limits",
            "Copper markets.",
        )
        run_id = uuid4()
        policy = _budget_policy(max_requests_per_minute=30, max_concurrent_requests=1)
        first = reserve_ai_usage(
            factory,
            run_id=run_id,
            article_id=article.id,
            provider="openai-compatible",
            model="test-model",
            request_count=1,
            policy=policy,
        )
        with pytest.raises(AiBudgetError, match="concurrency limit"):
            reserve_ai_usage(
                factory,
                run_id=run_id,
                article_id=article.id,
                provider="openai-compatible",
                model="test-model",
                request_count=1,
                policy=policy,
            )
        mark_ai_usage_uncertain(factory, reservation=first, error_code="simulated_timeout")
        with factory() as session:
            event = session.get(AiUsageEvent, first.event_id)
            assert event.status == "uncertain"
            assert event.error_code == "simulated_timeout"
            assert event.actual_cost_microusd is None
            assert event.reserved_cost_microusd > 0
    finally:
        engine.dispose()


def test_ai_budget_fails_closed_when_maximum_reservation_exceeds_run_ceiling():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/budget-ceiling",
            "Budget ceiling",
            "Copper markets.",
        )
        policy = _budget_policy(per_run_spend_limit_usd=0.00001)
        with pytest.raises(AiBudgetError, match="per-run spend ceiling"):
            reserve_ai_usage(
                factory,
                run_id=uuid4(),
                article_id=article.id,
                provider="openai-compatible",
                model="test-model",
                request_count=1,
                policy=policy,
            )
        with factory() as session:
            assert session.scalars(select(AiUsageEvent)).all() == []
    finally:
        engine.dispose()


def test_ai_budget_reservations_enforce_distributed_requests_per_minute_limit():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/budget-rate",
            "Budget rate",
            "Copper markets.",
        )
        policy = _budget_policy(max_requests_per_minute=1, max_concurrent_requests=4)
        reserve_ai_usage(
            factory,
            run_id=uuid4(),
            article_id=article.id,
            provider="openai-compatible",
            model="test-model",
            request_count=1,
            policy=policy,
        )
        with pytest.raises(AiBudgetError, match="rate limit"):
            reserve_ai_usage(
                factory,
                run_id=uuid4(),
                article_id=article.id,
                provider="openai-compatible",
                model="test-model",
                request_count=1,
                policy=policy,
            )
    finally:
        engine.dispose()


def test_excerpt_only_output_accepts_only_approved_source_text():
    excerpt = "APPROVED_COPPER_DEMAND COPPER_SUPPLY"
    result = AiAnalysisResult(
        summary="APPROVED_COPPER",
        translated_title=None,
        translated_text=excerpt,
        extracted_data={},
    )

    _validate_excerpt_derived_output(result, excerpt)


@pytest.mark.parametrize(
    "result",
    [
        AiAnalysisResult(
            summary="UNAPPROVED_INJECTION",
            translated_title=None,
            translated_text=None,
            extracted_data={},
        ),
        AiAnalysisResult(
            summary=None,
            translated_title=None,
            translated_text="UNAPPROVED_INJECTION",
            extracted_data={},
        ),
        AiAnalysisResult(
            summary=None,
            translated_title=None,
            translated_text=None,
            extracted_data={"fact": "UNAPPROVED_INJECTION"},
        ),
        AiAnalysisResult(
            summary=None,
            translated_title=None,
            translated_text=None,
            extracted_data={"copper": "COPPER_DEMAND"},
        ),
    ],
)
def test_excerpt_only_output_rejects_unapproved_text(result):
    with pytest.raises(AiAnalysisError) as error:
        _validate_excerpt_derived_output(result, "APPROVED_COPPER_DEMAND")

    assert error.value.error_type == "ExcerptOnlyOutputExpandedBeyondApprovedText"


def test_stored_unapproved_excerpt_analysis_is_rebuilt(monkeypatch):
    engine, factory = _factory()
    try:
        original = "PRIVATE. APPROVED_PASSAGE Copper demand. PRIVATE."
        article = _add_article(factory, "https://news.example/stored-excerpt", "Excerpt", original)
        excerpt = "APPROVED_PASSAGE Copper demand"
        _approve_excerpt_for_test(
            factory, monkeypatch, article, original, excerpt, "stored-excerpt-reviewer"
        )
        provider = _CountingProvider()
        with factory() as session:
            stored_article = session.get(Article, article.id)
            session.add(
                ArticleAnalysis(
                    article_id=article.id,
                    provider=provider.name,
                    model=provider.model,
                    input_hash=_input_hash(stored_article, provider),
                    relation_count=0,
                    status="completed",
                    summary="UNAPPROVED_INJECTION",
                    translated_title=None,
                    translated_text=None,
                    extracted_data={},
                )
            )
            session.commit()

        summary = analyze_articles(factory, provider)

        assert summary.analyzed == 1
        assert summary.failed == 0
        assert provider.analysis_calls == 1
        with factory() as session:
            stored = session.get(ArticleAnalysis, article.id)
            assert stored is not None
            assert stored.summary == excerpt
            assert "UNAPPROVED_INJECTION" not in (stored.summary or "")
    finally:
        engine.dispose()


def test_stored_unapproved_relation_reason_is_rebuilt(monkeypatch):
    engine, factory = _factory()
    try:
        source = _add_article(
            factory,
            "https://news.example/stored-source",
            "Source",
            "Copper demand increased.",
        )
        _approve_article(factory, source.id, "licensed")
        candidate_original = "PRIVATE. APPROVED_CANDIDATE Copper supply. PRIVATE."
        candidate = _add_article(
            factory,
            "https://news.example/stored-candidate",
            "Candidate",
            candidate_original,
        )
        excerpt = "APPROVED_CANDIDATE Copper supply"
        _approve_excerpt_for_test(
            factory,
            monkeypatch,
            candidate,
            candidate_original,
            excerpt,
            "stored-candidate-reviewer",
        )
        provider = _CountingProvider(relation_target=candidate.id)
        with factory() as session:
            stored_source = session.get(Article, source.id)
            left, right = sorted((source.id, candidate.id), key=str)
            session.add(
                ArticleAnalysis(
                    article_id=source.id,
                    provider=provider.name,
                    model=provider.model,
                    input_hash=_input_hash(stored_source, provider),
                    relation_count=1,
                    status="completed",
                    summary="bounded summary",
                    translated_title="translated title",
                    translated_text="translated text",
                    extracted_data={"metal": "copper"},
                )
            )
            session.add(
                ArticleRelation(
                    article_id=left,
                    related_article_id=right,
                    source_article_id=source.id,
                    relation_type="related",
                    confidence=0.75,
                    reason="UNAPPROVED_INJECTION",
                )
            )
            session.commit()

        analyze_article(factory, source.id, provider)

        assert provider.analysis_calls == 1
        with factory() as session:
            relations = session.scalars(
                select(ArticleRelation).where(ArticleRelation.source_article_id == source.id)
            ).all()
            assert len(relations) == 1
            assert relations[0].reason is None
    finally:
        engine.dispose()


def test_excerpt_output_policy_version_invalidates_only_excerpt_hashes(monkeypatch):
    excerpt_article = Article(
        id=uuid4(),
        title="Excerpt",
        legal_basis="excerpt_only",
        excerpt_source_hash="hash",
        url="https://news.example/excerpt-policy",
    )
    full_article = Article(
        id=uuid4(),
        title="Full",
        legal_basis="licensed",
        url="https://news.example/full-policy",
    )
    monkeypatch.setattr(
        "metal_intelligence.services.ai_analysis._authorized_article_text",
        lambda article: "approved" if article.legal_basis == "excerpt_only" else "full",
    )
    monkeypatch.setattr(
        "metal_intelligence.services.ai_analysis._EXCERPT_OUTPUT_POLICY_VERSION",
        "verbatim-v1",
    )
    provider = MockAiProvider()
    excerpt_hash = _input_hash(excerpt_article, provider)
    full_hash = _input_hash(full_article, provider)

    monkeypatch.setattr(
        "metal_intelligence.services.ai_analysis._EXCERPT_OUTPUT_POLICY_VERSION",
        "verbatim-v2",
    )

    assert _input_hash(excerpt_article, provider) != excerpt_hash
    assert _input_hash(full_article, provider) == full_hash


def test_mock_provider_obeys_excerpt_only_scope(monkeypatch):
    engine, factory = _factory()
    try:
        original = "PRIVATE_PREFIX. APPROVED_PASSAGE Copper demand is increasing. PRIVATE_SUFFIX."
        article = _add_article(
            factory,
            "https://news.example/mock-excerpt",
            "Original article title",
            original,
        )
        _approve_article(factory, article.id, "excerpt_only", subject="mock-reviewer")
        excerpt = "APPROVED_PASSAGE Copper demand is increasing."
        start = original.index(excerpt)
        identity = verified_reviewer_identity(
            monkeypatch, subject="mock-reviewer", audience="metal-intelligence-test"
        )
        approve_article_excerpt(
            factory,
            article_id=article.id,
            identity=identity,
            excerpt=excerpt,
            source_start=start,
            source_end=start + len(excerpt),
        )

        analysis = analyze_article(factory, article.id, MockAiProvider())

        assert analysis.summary == excerpt
        assert analysis.translated_title is None
        assert analysis.translated_text == excerpt
        assert analysis.extracted_data == {}
    finally:
        engine.dispose()


def test_external_relation_candidates_keep_excerpt_rights_and_hide_original_title(monkeypatch):
    engine, factory = _factory()
    try:
        primary = _add_article(
            factory,
            "https://news.example/primary-excerpt-candidate",
            "Copper primary",
            "Copper supply and demand are changing across markets.",
        )
        candidate_text = (
            "PRIVATE_LEAD. APPROVED_CANDIDATE_EXCERPT Copper smelter output declined. PRIVATE_TAIL."
        )
        candidate = _add_article(
            factory,
            "https://news.example/candidate-excerpt",
            "PRIVATE ORIGINAL CANDIDATE TITLE",
            candidate_text,
        )
        _approve_article(factory, primary.id, "licensed")
        _approve_article(
            factory, candidate.id, "excerpt_only", subject="candidate-excerpt-reviewer"
        )
        excerpt = "APPROVED_CANDIDATE_EXCERPT Copper smelter output declined."
        start = candidate_text.index(excerpt)
        identity = verified_reviewer_identity(
            monkeypatch,
            subject="candidate-excerpt-reviewer",
            audience="metal-intelligence-test",
        )
        approve_article_excerpt(
            factory,
            article_id=candidate.id,
            identity=identity,
            excerpt=excerpt,
            source_start=start,
            source_end=start + len(excerpt),
        )

        provider = _CountingProvider()
        provider.sends_data_externally = True
        analyze_article(
            factory,
            primary.id,
            provider,
            budget_policy=_budget_policy(),
            run_id=uuid4(),
        )

        matching = [item for item in provider.last_candidates if item.article_id == candidate.id]
        assert len(matching) == 1
        assert matching[0].rights_scope == "excerpt_only"
        assert matching[0].title is None
        assert matching[0].excerpt == excerpt
        assert "PRIVATE_LEAD" not in matching[0].excerpt
        assert "PRIVATE_TAIL" not in matching[0].excerpt
        assert "PRIVATE ORIGINAL CANDIDATE TITLE" not in repr(provider.last_candidates)
    finally:
        engine.dispose()


def test_external_ai_budget_fails_closed_on_sqlite_by_default():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/sqlite-budget-disabled",
            "SQLite budget must be disabled",
            "Copper markets.",
        )
        policy = _budget_policy(require_postgresql=True)
        with pytest.raises(AiBudgetError, match="PostgreSQL is required"):
            reserve_ai_usage(
                factory,
                run_id=uuid4(),
                article_id=article.id,
                provider="openai-compatible",
                model="test-model",
                request_count=1,
                policy=policy,
            )
        with factory() as session:
            assert session.scalars(select(AiUsageEvent)).all() == []
    finally:
        engine.dispose()


def test_sequential_analysis_calls_consume_one_concurrency_slot():
    engine, factory = _factory()
    try:
        article = _add_article(
            factory,
            "https://news.example/budget-sequential",
            "Sequential analysis",
            "Copper markets.",
        )
        policy = _budget_policy(
            max_requests_per_minute=30,
            max_concurrent_requests=1,
        )
        reservation = reserve_ai_usage(
            factory,
            run_id=uuid4(),
            article_id=article.id,
            provider="openai-compatible",
            model="test-model",
            request_count=2,
            policy=policy,
        )
        assert reservation.request_count == 2

        with pytest.raises(AiBudgetError, match="concurrency limit"):
            reserve_ai_usage(
                factory,
                run_id=uuid4(),
                article_id=article.id,
                provider="openai-compatible",
                model="test-model",
                request_count=1,
                policy=policy,
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("stored_summary", "hash_mode", "stored_relation_count", "should_return"),
    [
        ("APPROVED_PASSAGE Copper demand", "current", 0, True),
        ("approved_passage Copper demand", "current", 0, False),
        ("APPROVED_PASSAGE Copper demand", "stale", 0, False),
        ("APPROVED_PASSAGE Copper demand", "current", 1, False),
    ],
)
def test_integrity_error_fallback_revalidates_concurrent_excerpt_analysis(
    monkeypatch,
    tmp_path,
    stored_summary,
    hash_mode,
    stored_relation_count,
    should_return,
):
    """Return a concurrent winner only when hash, count, and excerpt policy pass."""
    from sqlalchemy.orm import Session

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'integrity-race.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    injected = False
    original_flush = Session.flush
    try:
        original = "PRIVATE. APPROVED_PASSAGE Copper demand. PRIVATE."
        article = _add_article(
            factory,
            "https://news.example/integrity-race",
            "Integrity race",
            original,
        )
        excerpt = "APPROVED_PASSAGE Copper demand"
        _approve_excerpt_for_test(
            factory,
            monkeypatch,
            article,
            original,
            excerpt,
            "integrity-race-reviewer",
        )
        provider = MockAiProvider()
        with factory() as session:
            approved_article = session.get(Article, article.id)
            current_hash = _input_hash(approved_article, provider)

        winner = ArticleAnalysis(
            article_id=article.id,
            provider=provider.name,
            model=provider.model,
            input_hash=current_hash if hash_mode == "current" else "0" * 64,
            relation_count=stored_relation_count,
            status="completed",
            summary=stored_summary,
            translated_title=None,
            translated_text=excerpt,
            extracted_data={},
        )

        def force_concurrent_winner(session, *args, **kwargs):
            nonlocal injected
            pending = next(
                (
                    item
                    for item in session.new
                    if isinstance(item, ArticleAnalysis) and item.article_id == article.id
                ),
                None,
            )
            if not injected and pending is not None:
                injected = True
                # Release the losing transaction's SQLite write lock, then commit
                # a competing winner from another Session. Re-adding the losing
                # object makes the subsequent flush hit the real primary-key
                # constraint, rather than fabricating an IntegrityError.
                session.rollback()
                with factory() as concurrent_session:
                    concurrent_session.add(winner)
                    concurrent_session.commit()
                session.add(pending)
            return original_flush(session, *args, **kwargs)

        monkeypatch.setattr(Session, "flush", force_concurrent_winner)

        if should_return:
            result = analyze_article(factory, article.id, provider)
            assert result.summary == stored_summary
        else:
            with pytest.raises(AiAnalysisError) as error:
                analyze_article(factory, article.id, provider)
            assert error.value.error_type == "AnalysisConflict"
            with factory() as session:
                persisted = session.get(ArticleAnalysis, article.id)
                assert persisted is not None
                assert persisted.summary == stored_summary

        assert injected is True
    finally:
        monkeypatch.setattr(Session, "flush", original_flush)
        engine.dispose()


def test_excerpt_matching_requires_exact_case_sensitive_contiguous_verbatim():
    from metal_intelligence.services.ai_analysis import _is_approved_excerpt_text

    excerpt = "COPPER demand  increased; supply recovered."
    assert _is_approved_excerpt_text(None, excerpt)
    assert _is_approved_excerpt_text("", excerpt)
    assert _is_approved_excerpt_text("COPPER demand", excerpt)
    assert _is_approved_excerpt_text("demand  increased", excerpt)
    assert not _is_approved_excerpt_text("copper demand", excerpt)
    assert not _is_approved_excerpt_text("COPPER demand increased", excerpt)
    assert not _is_approved_excerpt_text("COPPER supply", excerpt)


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL excerpt-race tests",
)
@pytest.mark.parametrize(
    ("stored_summary", "hash_mode", "stored_relation_count", "should_return"),
    [
        ("APPROVED_PASSAGE Copper demand", "current", 0, True),
        ("approved_passage Copper demand", "current", 0, False),
        ("APPROVED_PASSAGE Copper demand", "stale", 0, False),
        ("APPROVED_PASSAGE Copper demand", "current", 1, False),
    ],
)
def test_postgres_integrity_error_fallback_revalidates_30_a_b_races(
    monkeypatch,
    stored_summary,
    hash_mode,
    stored_relation_count,
    should_return,
):
    """Run 30 real PostgreSQL PK-conflict races for each valid/negative-control case."""
    from sqlalchemy.orm import Session

    engine = create_engine(
        os.environ["TEST_DATABASE_URL"],
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
    )
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    original_flush = Session.flush
    original = "PRIVATE. APPROVED_PASSAGE Copper demand. PRIVATE."
    excerpt = "APPROVED_PASSAGE Copper demand"
    subject = f"postgres-excerpt-race-{uuid4().hex}"
    article = _add_article(
        factory,
        f"https://news.example/postgres-integrity-race/{uuid4()}",
        "PostgreSQL integrity race",
        original,
    )

    # This fixture writes immutable reviewer/audit events. Keep its source
    # disabled and retain those append-only audit rows in the disposable CI DB.
    with factory() as session:
        source = session.get(Source, article.source_id)
        assert source is not None
        source.enabled = False
        session.commit()

    _approve_excerpt_for_test(
        factory,
        monkeypatch,
        article,
        original,
        excerpt,
        subject,
    )
    provider = MockAiProvider()
    with factory() as session:
        approved_article = session.get(Article, article.id)
        assert approved_article is not None
        current_hash = _input_hash(approved_article, provider)

    current_article_id = article.id
    current_winner = None
    injected = False

    def force_concurrent_winner(session, *args, **kwargs):
        nonlocal injected
        pending = next(
            (
                item
                for item in session.new
                if isinstance(item, ArticleAnalysis) and item.article_id == current_article_id
            ),
            None,
        )
        if not injected and pending is not None:
            injected = True
            # Release the losing transaction and its row lock, then commit a winner
            # from a second Session. Re-flushing the loser triggers a real PK conflict.
            session.rollback()
            assert current_winner is not None
            with factory() as concurrent_session:
                concurrent_session.add(current_winner)
                concurrent_session.commit()
            session.add(pending)
        return original_flush(session, *args, **kwargs)

    monkeypatch.setattr(Session, "flush", force_concurrent_winner)
    try:
        for _iteration in range(30):
            # Reuse the same isolated article: the audit event is immutable, while
            # the derived analysis row is rebuildable and may be removed per round.
            with factory() as session:
                rel = delete(ArticleRelation).where(ArticleRelation.source_article_id == article.id)
                analyses = delete(ArticleAnalysis).where(ArticleAnalysis.article_id == article.id)
                session.execute(rel)
                session.execute(analyses)
                session.commit()

            current_winner = ArticleAnalysis(
                article_id=article.id,
                provider=provider.name,
                model=provider.model,
                input_hash=(current_hash if hash_mode == "current" else "0" * 64),
                relation_count=stored_relation_count,
                status="completed",
                summary=stored_summary,
                translated_title=None,
                translated_text=excerpt,
                extracted_data={},
            )
            injected = False

            if should_return:
                result = analyze_article(factory, article.id, provider)
                assert result.summary == stored_summary
            else:
                with pytest.raises(AiAnalysisError) as error:
                    analyze_article(factory, article.id, provider)
                assert error.value.error_type == "AnalysisConflict"
                with factory() as session:
                    persisted = session.get(ArticleAnalysis, article.id)
                    assert persisted is not None
                    assert persisted.summary == stored_summary

            assert injected is True
    finally:
        monkeypatch.setattr(Session, "flush", original_flush)
        with factory() as session:
            rel = delete(ArticleRelation).where(ArticleRelation.source_article_id == article.id)
            analyses = delete(ArticleAnalysis).where(ArticleAnalysis.article_id == article.id)
            session.execute(rel)
            session.execute(analyses)
            session.commit()
        engine.dispose()

@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL A/B ordering tests",
)
def test_postgres_batch_reselect_order_negative_control_vs_fixed_created_at_30_runs():
    """Compare equal-timestamp UUID ordering with explicit chronological ordering 30 times."""
    engine = create_engine(
        os.environ["TEST_DATABASE_URL"],
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
    )
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    first_id = UUID(int=(1 << 127) + 1)
    second_id = UUID(int=1)
    url_prefix = f"https://news.example/postgres-order-ab/{uuid4()}"
    first = _add_article(
        factory,
        f"{url_prefix}/first",
        "PostgreSQL batch order first",
        "Copper demand increased in markets.",
        article_id=first_id,
    )
    second = _add_article(
        factory,
        f"{url_prefix}/second",
        "PostgreSQL batch order second",
        "Copper production recovered in markets.",
        article_id=second_id,
    )
    provider = _CountingProvider(relation_target=second.id)

    # These are isolated analysis fixtures, not ingestion sources for worker tests.
    with factory() as session:
        first_source = session.get(Source, first.source_id)
        second_source = session.get(Source, second.source_id)
        assert first_source is not None
        assert second_source is not None
        first_source.enabled = False
        second_source.enabled = False
        session.commit()

    def clear_derived_rows() -> None:
        with factory() as session:
            session.execute(
                delete(ArticleRelation).where(
                    ArticleRelation.source_article_id.in_((first.id, second.id))
                )
            )
            session.execute(
                delete(ArticleAnalysis).where(
                    ArticleAnalysis.article_id.in_((first.id, second.id))
                )
            )
            session.commit()

    try:
        for _iteration in range(30):
            # A: negative control. Equal timestamps force the UUID tie-breaker;
            # second_id is deliberately smaller, so the batch selects second.
            clear_derived_rows()
            equal_time = datetime(1970, 1, 1, tzinfo=UTC)
            with factory() as session:
                session.get(Article, first.id).created_at = equal_time
                session.get(Article, second.id).created_at = equal_time
                session.commit()

            provider.relation_target = second.id
            analyze_article(factory, first.id, provider)
            with factory() as session:
                session.execute(
                    delete(ArticleRelation).where(
                        ArticleRelation.source_article_id == first.id
                    )
                )
                session.commit()

            provider.relation_target = None
            provider.last_article = None
            negative_control = analyze_articles(factory, provider, limit=1)
            assert negative_control.analyzed == 1
            assert negative_control.failed == 0
            assert provider.last_article is not None
            assert provider.last_article.article_id == second.id

            # B: treatment. Explicit timestamps override UUID order and make the
            # intended stale article first, so batch reselects first every time.
            clear_derived_rows()
            with factory() as session:
                session.get(Article, first.id).created_at = datetime(
                    1969, 12, 31, tzinfo=UTC
                )
                session.get(Article, second.id).created_at = datetime(
                    1970, 1, 1, tzinfo=UTC
                )
                session.commit()

            provider.relation_target = second.id
            analyze_article(factory, first.id, provider)
            with factory() as session:
                session.execute(
                    delete(ArticleRelation).where(
                        ArticleRelation.source_article_id == first.id
                    )
                )
                session.commit()

            provider.relation_target = None
            provider.last_article = None
            treatment = analyze_articles(factory, provider, limit=1)
            assert treatment.analyzed == 1
            assert treatment.failed == 0
            assert provider.last_article is not None
            assert provider.last_article.article_id == first.id
    finally:
        clear_derived_rows()
        with factory() as session:
            session.execute(delete(Article).where(Article.id.in_((first.id, second.id))))
            session.execute(
                delete(Source).where(Source.id.in_((first.source_id, second.source_id)))
            )
            session.commit()
        engine.dispose()

