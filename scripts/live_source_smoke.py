"""Live dry-run of three public mining sources; deliberately has no DB or WordPress access."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from metal_intelligence.extraction import extract_html
from metal_intelligence.feeds import parse_feed
from metal_intelligence.fetching import FetchResponse, fetch_url

FETCH_TIMEOUT_SECONDS = 15
MAX_FEED_ARTICLE_ATTEMPTS = 2

SOURCES = (
    {
        "name": "MINING.COM RSS (English)",
        "kind": "rss",
        "url": "https://www.mining.com/feed/",
    },
    {
        "name": "GlobeNewswire Basic Materials Atom (English)",
        "kind": "atom",
        "url": (
            "https://www.globenewswire.com/AtomFeed/industry/1000-Basic%20Materials/"
            "feedTitle/GlobeNewswire%20-%20Industry%20News%20on%20Basic%20Materials"
        ),
    },
    {
        "name": "PoolNews direct article (Persian)",
        "kind": "html",
        "url": "https://poollnews.ir/523701/",
    },
)


class SmokeSourceError(RuntimeError):
    """A public source failed its live smoke test."""


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _fetch(url: str) -> tuple[FetchResponse, int]:
    started = time.perf_counter()
    response = fetch_url(url, timeout=FETCH_TIMEOUT_SECONDS)
    return response, _elapsed_ms(started)


def _extract_sample(url: str) -> tuple[dict[str, Any], str | None]:
    record: dict[str, Any] = {
        "sample_url": url,
        "sample_fetch_ms": None,
        "sample_http_status": None,
        "extracted_characters": 0,
        "content_sha256": None,
    }
    try:
        response, fetch_ms = _fetch(url)
        record["sample_fetch_ms"] = fetch_ms
        record["sample_http_status"] = response.status_code
        extracted = extract_html(response)
        record["extracted_characters"] = len(extracted.text)
        record["content_sha256"] = extracted.content_hash
        return record, None
    except Exception as exc:  # noqa: BLE001 - only the exception class is retained.
        return record, type(exc).__name__[:100]


def run_source(source: dict[str, str]) -> dict[str, Any]:
    total_started = time.perf_counter()
    report: dict[str, Any] = {
        "source": source["name"],
        "kind": source["kind"],
        "url": source["url"],
        "success": False,
        "source_fetch_ms": None,
        "http_status": None,
        "feed_version": None,
        "feed_entries": None,
        "feed_parse_ms": None,
        "sample_articles_attempted": 0,
        "sample_article": None,
        "article_errors": [],
        "last_error_type": None,
        "total_ms": None,
    }

    try:
        response, source_fetch_ms = _fetch(source["url"])
        report["source_fetch_ms"] = source_fetch_ms
        report["http_status"] = response.status_code

        if source["kind"] == "html":
            sample, error_type = _extract_response(response)
            report["sample_article"] = sample
            report["sample_articles_attempted"] = 1
            if error_type is not None:
                raise SmokeSourceError(error_type)
            report["success"] = True
            return report

        parse_started = time.perf_counter()
        feed = parse_feed(response.body, response.final_url)
        report["feed_parse_ms"] = _elapsed_ms(parse_started)
        report["feed_version"] = feed.version
        report["feed_entries"] = len(feed.entries)
        if not feed.entries:
            raise SmokeSourceError("FeedHasNoValidEntries")

        for entry in feed.entries[:MAX_FEED_ARTICLE_ATTEMPTS]:
            sample, error_type = _extract_sample(entry.url)
            report["sample_articles_attempted"] += 1
            if error_type is None:
                report["sample_article"] = sample
                report["success"] = True
                break
            report["article_errors"].append(error_type)

        if not report["success"]:
            raise SmokeSourceError(
                report["article_errors"][-1] if report["article_errors"] else "ArticleExtractionFailed"
            )
    except Exception as exc:  # noqa: BLE001 - do not write exception messages or response bodies.
        report["last_error_type"] = type(exc).__name__[:100]
        if isinstance(exc, SmokeSourceError) and str(exc) in {
            "FeedHasNoValidEntries",
            "ArticleExtractionFailed",
        }:
            report["last_error_type"] = str(exc)
    finally:
        report["total_ms"] = _elapsed_ms(total_started)

    return report


def _extract_response(response: FetchResponse) -> tuple[dict[str, Any], str | None]:
    record: dict[str, Any] = {
        "sample_url": response.requested_url,
        "sample_fetch_ms": None,
        "sample_http_status": response.status_code,
        "extracted_characters": 0,
        "content_sha256": None,
    }
    try:
        extracted = extract_html(response)
        record["extracted_characters"] = len(extracted.text)
        record["content_sha256"] = extracted.content_hash
        return record, None
    except Exception as exc:  # noqa: BLE001 - only the exception class is retained.
        return record, type(exc).__name__[:100]


def run_smoke(output_path: Path | None) -> int:
    report = {
        "created_at": datetime.now(UTC).isoformat(),
        "mode": "dry-run",
        "database_writes": False,
        "wordpress_requests": False,
        "stored_article_text": False,
        "sources": [run_source(source) for source in SOURCES],
    }
    report["summary"] = {
        "total": len(report["sources"]),
        "succeeded": sum(bool(item["success"]) for item in report["sources"]),
        "failed": sum(not bool(item["success"]) for item in report["sources"]),
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered + "\n", encoding="utf-8")

    return 0 if report["summary"]["failed"] == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Live, read-only smoke tests for public mining sources.")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts/live-source-smoke.json"),
        help="Path for the metadata-only JSON report.",
    )
    args = parser.parse_args()
    return run_smoke(args.output)


if __name__ == "__main__":
    sys.exit(main())
