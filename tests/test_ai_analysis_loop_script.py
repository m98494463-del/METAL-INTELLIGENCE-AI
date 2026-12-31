from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run-ai-analysis-loop.sh"
SHELL = shutil.which("sh")


def _run(overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if SHELL is None:
        pytest.skip("POSIX shell is required for AI-loop script tests.")
    environment = os.environ.copy()
    for name in (
        "METAL_AI_AI_PROVIDER",
        "METAL_AI_AI_MODEL",
        "METAL_AI_AI_API_KEY",
        "METAL_AI_AI_INPUT_PRICE_PER_MILLION_USD",
        "METAL_AI_AI_OUTPUT_PRICE_PER_MILLION_USD",
        "METAL_AI_AI_PER_RUN_SPEND_LIMIT_USD",
        "METAL_AI_AI_ROLLING_SPEND_LIMIT_USD",
    ):
        environment.pop(name, None)
    environment.update(overrides)
    return subprocess.run(
        [SHELL, str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )


def test_ai_loop_rejects_non_integer_interval() -> None:
    result = _run({"METAL_AI_AI_LOOP_INTERVAL_SECONDS": "later"})
    assert result.returncode == 64
    assert "METAL_AI_AI_LOOP_INTERVAL_SECONDS" in result.stderr


def test_ai_loop_rejects_out_of_range_batch_limit() -> None:
    result = _run({"METAL_AI_AI_MAX_ARTICLES_PER_CYCLE": "1001"})
    assert result.returncode == 64
    assert "METAL_AI_AI_MAX_ARTICLES_PER_CYCLE" in result.stderr


def test_ai_loop_fails_closed_when_provider_is_mock() -> None:
    result = _run({"METAL_AI_AI_PROVIDER": "mock"})
    assert result.returncode == 78
    assert "disabled" in result.stderr
