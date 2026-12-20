import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from metal_intelligence.ai.openai_compatible import OpenAICompatibleProvider
from metal_intelligence.ai.provider import (
    AiProviderError,
    ArticleContext,
    RelationContext,
)


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


def _provider():
    return OpenAICompatibleProvider(
        api_key="test-secret",
        model="test-model",
    )


def test_analyze_sends_bounded_article_and_parses_structured_result(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["authorization"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data)
        return _Response(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "خلاصه",
                                    "translated_title": "عنوان",
                                    "translated_text": "متن",
                                    "extracted_data": {"commodity": "copper"},
                                }
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    article = ArticleContext(uuid4(), "Copper", "article body", "https://example.test/a")
    result = _provider().analyze(article)

    assert result.summary == "خلاصه"
    assert result.extracted_data == {"commodity": "copper"}
    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["authorization"] == "Bearer test-secret"
    assert captured["timeout"] == 45.0
    assert "article body" in captured["body"]["messages"][1]["content"]


def test_find_relations_returns_contract_decisions(monkeypatch):
    target = uuid4()

    def fake_urlopen(_request, timeout):
        return _Response(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relations": [
                                        {
                                            "target_id": str(target),
                                            "relation_type": "related",
                                            "confidence": 0.8,
                                            "reason": "shared topic",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    source = RelationContext(uuid4(), "Source", "excerpt")
    candidates = [RelationContext(target, "Target", "candidate excerpt")]
    decisions = _provider().find_relations(source, candidates)

    assert len(decisions) == 1
    assert decisions[0].target_id == target
    assert decisions[0].confidence == 0.8


def test_provider_rejects_non_https_endpoint_and_bad_timeout():
    with pytest.raises(ValueError, match="HTTPS"):
        OpenAICompatibleProvider(
            api_key="secret",
            base_url="http://api.example.test/v1",
            model="model",
        )
    with pytest.raises(ValueError, match="timeout"):
        OpenAICompatibleProvider(
            api_key="secret",
            model="model",
            timeout_seconds=0,
        )


def test_provider_errors_never_expose_response_body_or_api_key(monkeypatch):
    import urllib.error

    def fake_urlopen(_request, timeout):
        raise urllib.error.HTTPError(
            "https://api.example.test",
            401,
            "unauthorized",
            {},
            None,
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(AiProviderError, match="ProviderHTTP401") as error:
        _provider().analyze(ArticleContext(uuid4(), None, "secret text", "https://x.test"))
    assert "test-secret" not in str(error.value)
    assert "secret text" not in str(error.value)


def test_empty_relation_candidates_do_not_call_provider(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("network call should not occur")

    monkeypatch.setattr("urllib.request.urlopen", fail)
    assert _provider().find_relations(
        RelationContext(uuid4(), None, ""),
        [],
    ) == ()
