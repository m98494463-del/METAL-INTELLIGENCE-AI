from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.ai import (
    AiAnalysisResult,
    AiProviderError,
    ArticleContext,
    MockAiProvider,
    RelationDecision,
    validate_analysis_result,
)
from metal_intelligence.db.base import Base
from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import (
    Article,
    ArticleAnalysis,
    ArticleRelation,
    Source,
    WordPressPublication,
)
from metal_intelligence.services.ai_analysis import (
    AiAnalysisError,
    analyze_article,
    analyze_articles,
)
from metal_intelligence.worker import run_once


def _factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _add_article(factory, url: str, title: str, text: str) -> Article:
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
        session.add(article)
        session.commit()
        return article


def _result(target=None, *, summary: str = "structured summary"):
    relations = ()
    if target is not None:
        relations = (
            RelationDecision(
                target_id=target,
                relation_type="related",
                confidence=0.75,
                reason="test-relation",
            ),
        )
    return AiAnalysisResult(
        summary=summary,
        translated_title="عنوان ترجمه‌شده",
        translated_text="متن ترجمه‌شده",
        extracted_data={"facts": [{"name": "metal", "value": "copper"}]},
        relations=relations,
    )


class _StubProvider:
    name = "stub"
    model = "stub-v1"

    def __init__(self, result, *, fail_ids=None, error=None):
        self.result = result
        self.fail_ids = set(fail_ids or ())
        self.error = error
        self.calls = 0

    def analyze(self, article, candidates):
        self.calls += 1
        if self.error is not None or article.article_id in self.fail_ids:
            raise self.error or RuntimeError("private-provider-payload")
        return self.result


def test_mock_analysis_persists_outputs_relations_and_is_idempotent():
    engine, factory = _factory()
    try:
        first = _add_article(
            factory,
            "https://news.example/copper-1",
            "Copper news",
            "Copper demand increased in markets",
        )
        second = _add_article(
            factory,
            "https://news.example/copper-2",
            "Copper production",
            "Copper production recovered",
        )
        provider = MockAiProvider()
        calls = 0
        original_analyze = provider.analyze

        def counted_analyze(article, candidates):
            nonlocal calls
            calls += 1
            return original_analyze(article, candidates)

        provider.analyze = counted_analyze
        analysis = analyze_article(factory, first.id, provider)

        assert analysis.summary == "[mock] Copper demand increased in markets"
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
            assert session.scalars(select(WordPressPublication)).all() == []

        again = analyze_article(factory, first.id, provider)
        assert again.input_hash == analysis.input_hash
        assert calls == 1
    finally:
        engine.dispose()


def test_candidate_change_invalidates_hash_and_replaces_relations():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "Copper demand increased")
        second = _add_article(factory, "https://news.example/b", "B", "Copper production recovered")
        provider = MockAiProvider()
        analyze_article(factory, first.id, provider)
        with factory() as session:
            assert len(session.scalars(select(ArticleRelation)).all()) == 1
            article = session.get(Article, second.id)
            article.extracted_text = "Unrelated aluminum inventory"
            session.commit()

        analyze_article(factory, first.id, provider)
        with factory() as session:
            assert session.scalars(select(ArticleRelation)).all() == []
    finally:
        engine.dispose()


def test_new_candidate_invalidates_previous_analysis():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "First text")
        _add_article(factory, "https://news.example/b", "B", "Second text")
        provider = _StubProvider(_result())
        original = analyze_article(factory, first.id, provider)
        _add_article(factory, "https://news.example/c", "C", "Third text")

        updated = analyze_article(factory, first.id, provider)

        assert provider.calls == 2
        assert updated.input_hash != original.input_hash
    finally:
        engine.dispose()


def test_relation_provenance_preserves_neighbor_decisions():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "Copper demand increased")
        second = _add_article(factory, "https://news.example/b", "B", "Copper production recovered")
        provider = MockAiProvider()
        analyze_article(factory, first.id, provider)
        analyze_article(factory, second.id, provider)
        with factory() as session:
            relations = session.scalars(select(ArticleRelation)).all()
            assert len(relations) == 2
            assert {relation.source_article_id for relation in relations} == {
                first.id,
                second.id,
            }

        with factory() as session:
            article = session.get(Article, first.id)
            article.extracted_text = "Unrelated aluminum inventory"
            session.commit()
        analyze_article(factory, first.id, provider)
        with factory() as session:
            remaining = session.scalars(select(ArticleRelation)).all()
            assert len(remaining) == 1
            assert remaining[0].source_article_id == second.id
    finally:
        engine.dispose()


def test_missing_owned_relation_is_restored_on_retry():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "Copper demand increased")
        _add_article(factory, "https://news.example/b", "B", "Copper production recovered")
        provider = MockAiProvider()
        calls = 0
        original_analyze = provider.analyze

        def counted_analyze(article, candidates):
            nonlocal calls
            calls += 1
            return original_analyze(article, candidates)

        provider.analyze = counted_analyze
        analyze_article(factory, first.id, provider)
        with factory() as session:
            session.execute(delete(ArticleRelation))
            session.commit()

        analyze_article(factory, first.id, provider)

        assert calls == 2
        with factory() as session:
            relations = session.scalars(select(ArticleRelation)).all()
            assert len(relations) == 1
            assert relations[0].source_article_id == first.id
    finally:
        engine.dispose()


def test_provider_failure_preserves_previous_analysis_and_hides_payload():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Original article text")
        provider = _StubProvider(_result())
        original = analyze_article(factory, article.id, provider)
        with factory() as session:
            stored = session.get(Article, article.id)
            stored.extracted_text = "Changed article text"
            session.commit()
        provider.error = RuntimeError("secret-provider-payload")

        with pytest.raises(AiAnalysisError) as error:
            analyze_article(factory, article.id, provider)
        assert "secret-provider-payload" not in str(error.value)
        with factory() as session:
            current = session.get(ArticleAnalysis, article.id)
            assert current.input_hash == original.input_hash
            assert current.summary == original.summary
    finally:
        engine.dispose()


def test_invalid_relation_target_is_rejected_before_persistence():
    engine, factory = _factory()
    try:
        article = _add_article(factory, "https://news.example/a", "A", "Article text")
        context = ArticleContext(article.id, article.title, article.extracted_text, article.url)
        result = _result(target=article.id)
        with pytest.raises(AiProviderError):
            validate_analysis_result(result, context, [context])
        provider = _StubProvider(result)
        with pytest.raises(AiAnalysisError):
            analyze_article(factory, article.id, provider)
        with factory() as session:
            assert session.get(ArticleAnalysis, article.id) is None
    finally:
        engine.dispose()


def test_batch_continues_after_one_provider_failure():
    engine, factory = _factory()
    try:
        first = _add_article(factory, "https://news.example/a", "A", "First text")
        _add_article(factory, "https://news.example/b", "B", "Second text")
        provider = _StubProvider(_result(), fail_ids={first.id})

        summary = analyze_articles(factory, provider)

        assert summary.analyzed == 1
        assert summary.failed == 1
        assert summary.errors == ("RuntimeError",)
        assert "private-provider-payload" not in str(summary.errors)
        with factory() as session:
            assert len(session.scalars(select(ArticleAnalysis)).all()) == 1
    finally:
        engine.dispose()


def test_standard_worker_article_can_be_analyzed_without_review_change():
    engine, factory = _factory()
    try:
        with factory() as session:
            source = Source(name="HTML", url="https://html.example/article")
            session.add(source)
            session.commit()
            source_id = source.id

        def fetch(url, **_kwargs):
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=(
                    b"<html><head><title>Copper HTML</title></head>"
                    b"<body><p>Copper demand increased from the page.</p></body></html>"
                ),
            )

        summary = run_once(factory, fetch=fetch, source_ids=[source_id])
        assert summary.extracted == 1
        with factory() as session:
            article = session.scalar(select(Article))
            article_id = article.id
        analysis = analyze_article(factory, article_id, MockAiProvider())
        assert analysis.article_id == article_id
        with factory() as session:
            assert session.get(Article, article_id).review_status == "pending"
    finally:
        engine.dispose()


def test_provider_contract_rejects_malformed_relations_and_non_json_data():
    article = ArticleContext(uuid4(), "Title", "Article text", "https://news.example/a")
    candidate = ArticleContext(uuid4(), "Other", "Other text", "https://news.example/b")
    malformed_relations = AiAnalysisResult(
        summary="summary",
        translated_title=None,
        translated_text=None,
        extracted_data={},
        relations=None,
    )
    with pytest.raises(AiProviderError):
        validate_analysis_result(malformed_relations, article, [candidate])

    non_json = AiAnalysisResult(
        summary="summary",
        translated_title=None,
        translated_text=None,
        extracted_data={"not_json": float("nan")},
    )
    with pytest.raises(AiProviderError):
        validate_analysis_result(non_json, article, [candidate])


def test_batch_limit_and_provider_identity_are_validated():
    engine, factory = _factory()
    try:
        for invalid_limit in (0, -1, 1001, True):
            with pytest.raises(ValueError):
                analyze_articles(factory, MockAiProvider(), limit=invalid_limit)

        article = _add_article(factory, "https://news.example/a", "A", "Article text")

        class InvalidProvider:
            name = "invalid\nprovider"
            model = "mock-v1"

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
    assert scripts.get_heads() == ["20261220_0006"]
    revision = scripts.get_revision("20261220_0006")
    assert revision is not None
    assert revision.down_revision == "20261219_0005"
