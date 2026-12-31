from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run-worker-loop.sh"


def _run_with_invalid_setting(name: str, value: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment[name] = value
    return subprocess.run(
        ["sh", str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )


def test_worker_loop_rejects_non_integer_interval() -> None:
    result = _run_with_invalid_setting("METAL_AI_WORKER_LOOP_INTERVAL_SECONDS", "ten")
    assert result.returncode == 64
    assert "METAL_AI_WORKER_LOOP_INTERVAL_SECONDS" in result.stderr


def test_worker_loop_rejects_too_short_interval() -> None:
    result = _run_with_invalid_setting("METAL_AI_WORKER_LOOP_INTERVAL_SECONDS", "1")
    assert result.returncode == 64


def test_worker_loop_rejects_out_of_range_max_jobs() -> None:
    result = _run_with_invalid_setting("METAL_AI_WORKER_MAX_JOBS", "10001")
    assert result.returncode == 64
    assert "METAL_AI_WORKER_MAX_JOBS" in result.stderr
