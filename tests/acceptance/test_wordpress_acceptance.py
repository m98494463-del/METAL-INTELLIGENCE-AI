"""آزمون پذیرش WordPress و guard مستقل برای ایمن‌سازی مقصد آزمون.

سناریوهای یکپارچه فقط با متغیرهای محیطی آزمون اجرا می‌شوند؛ آزمون‌های guard
همیشه اجرا می‌شوند تا URL ناامن هرگز به WordPress خارجی یا عملیاتی نرسد.

متغیرهای محیطی:
- METAL_AI_ACCEPTANCE_BASE_URL        مثال: http://127.0.0.1:8090 (اجباری برای اجرا)
- METAL_AI_ACCEPTANCE_USERNAME        نام کاربر WordPress (پیش‌فرض: metal-ai)
- METAL_AI_ACCEPTANCE_APPLICATION_PASSWORD  Application Password ساخته‌شده (اجباری برای اجرا)
- METAL_AI_ACCEPTANCE_WPCLI           فرمان wp-cli برای سناریوهای سمت سرور
                                      (اختیاری؛ بدون آن سناریوهای 409 و شمارش پست skip می‌شوند)
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

import pytest

from metal_intelligence.wordpress.client import (
    WordPressClient,
    WordPressHTTPError,
)


def _validate_acceptance_base_url(value: str) -> str:
    """فقط HTTP روی IP عددی loopback و پورت صریح را برای آزمون می‌پذیرد."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Acceptance URL must be a non-empty, whitespace-free URL.")
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        port = parts.port
        address = ipaddress.ip_address(hostname or "")
    except ValueError as exc:
        raise ValueError(
            "Acceptance URL must use a numeric loopback IP and explicit port."
        ) from exc

    if (
        parts.scheme.lower() != "http"
        or not address.is_loopback
        or port is None
        or port == 0
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or "%" in (hostname or "")
    ):
        raise ValueError(
            "Acceptance tests are restricted to http://<numeric-loopback-IP>:<port> only."
        )

    expected_netloc = (
        f"[{address.compressed}]:{port}" if address.version == 6 else f"{address.compressed}:{port}"
    )
    if parts.netloc != expected_netloc:
        raise ValueError("Acceptance URL host/port must use canonical numeric loopback syntax.")
    return f"http://{expected_netloc}"


_RAW_BASE_URL = os.environ.get("METAL_AI_ACCEPTANCE_BASE_URL", "")
try:
    BASE_URL = _validate_acceptance_base_url(_RAW_BASE_URL) if _RAW_BASE_URL else ""
except ValueError as exc:
    raise pytest.UsageError(
        "Unsafe METAL_AI_ACCEPTANCE_BASE_URL: acceptance tests only permit an explicit "
        "HTTP URL on a numeric loopback IP (127.0.0.0/8 or ::1), with no credentials, "
        "path, query or fragment."
    ) from exc

USERNAME = os.environ.get("METAL_AI_ACCEPTANCE_USERNAME", "metal-ai")
APPLICATION_PASSWORD = os.environ.get("METAL_AI_ACCEPTANCE_APPLICATION_PASSWORD", "")
WPCLI_COMMAND = os.environ.get("METAL_AI_ACCEPTANCE_WPCLI", "")

requires_acceptance = pytest.mark.skipif(
    not BASE_URL or not APPLICATION_PASSWORD,
    reason="Acceptance tests require METAL_AI_ACCEPTANCE_BASE_URL and APPLICATION_PASSWORD",
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:8090", "http://127.0.0.1:8090"),
        ("http://127.23.4.5:8090/", "http://127.23.4.5:8090"),
        ("http://[::1]:8090", "http://[::1]:8090"),
    ],
)
def test_acceptance_url_allows_only_numeric_loopback_http(value, expected):
    assert _validate_acceptance_base_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:8090",
        "http://localhost:8090",
        "http://wordpress.example.com:8090",
        "https://wordpress.example.com",
        "http://127.0.0.1",
        "http://127.0.0.1:8090/path",
        "http://127.0.0.1:8090/?query=1",
        "http://user:password@127.0.0.1:8090",
        "http://[2001:db8::1]:8090",
    ],
)
def test_acceptance_url_rejects_non_local_or_ambiguous_targets(value):
    with pytest.raises(ValueError):
        _validate_acceptance_base_url(value)


@pytest.fixture
def client() -> WordPressClient:
    return WordPressClient(
        base_url=BASE_URL,
        username=USERNAME,
        application_password=APPLICATION_PASSWORD,
        timeout=30.0,
        allow_insecure_loopback=True,
    )


def _wpcli_ok(*args: str) -> tuple[bool, str, str]:
    """فرمان wp-cli بدون raise؛ خروجی: (موفقیت، stdout، stderr)."""
    result = subprocess.run(
        WPCLI_COMMAND.split() + [f"--url={BASE_URL}"] + list(args),
        capture_output=True,
        text=True,
    )
    return result.returncode == 0, result.stdout.strip(), result.stderr.strip()


def _wpcli(*args: str) -> str:
    """یک فرمان wp-cli روی کانتینر WordPress اجرا می‌کند."""
    if not WPCLI_COMMAND:
        pytest.skip("METAL_AI_ACCEPTANCE_WPCLI تنظیم نشده است")
    ok, stdout, stderr = _wpcli_ok(*args)
    if not ok:
        raise AssertionError(
            f"wp-cli failed: {args} | stdout: {stdout[:1500]} | stderr: {stderr[:1500]}"
        )
    return stdout


@requires_acceptance
def test_creates_real_draft(client: WordPressClient):
    draft = client.create_draft(
        operation_id=uuid.uuid4(),
        title="Acceptance: single draft",
        content="<p>Acceptance test paragraph.</p>",
    )

    assert draft.post_id > 0
    assert draft.status == "draft"


@requires_acceptance
def test_wp_insert_post_lifecycle_hooks_run_outside_plugin_transaction(client: WordPressClient):
    draft = client.create_draft(
        operation_id=uuid.uuid4(),
        title="Acceptance: lifecycle hooks outside transaction",
        content="<p>Hook transaction probe.</p>",
    )

    observed = _wpcli(
        "post",
        "meta",
        "get",
        str(draft.post_id),
        "_metal_intelligence_test_hook_in_transaction",
    )
    assert observed == "0"


@requires_acceptance
def test_retry_with_same_operation_id_returns_same_post(client: WordPressClient):
    operation_id = uuid.uuid4()

    first = client.create_draft(
        operation_id=operation_id,
        title="Acceptance: idempotent retry",
        content="<p>First attempt.</p>",
    )
    second = client.create_draft(
        operation_id=operation_id,
        title="Acceptance: idempotent retry",
        content="<p>Second attempt (must be ignored).</p>",
    )

    # retry نباید پست تازه بسازد؛ همان پست قبلی باید برگردد.
    assert second.post_id == first.post_id
    assert second.status == "draft"


@requires_acceptance
def test_concurrent_same_operation_creates_single_post(client: WordPressClient):
    operation_id = uuid.uuid4()

    seen_errors: list[str] = []

    def _create(_: int) -> int:
        for _attempt in range(5):
            try:
                draft = client.create_draft(
                    operation_id=operation_id,
                    title="Acceptance: concurrent single post",
                    content="<p>Concurrent attempt.</p>",
                )
                return draft.post_id
            except WordPressHTTPError as exc:
                seen_errors.append(f"HTTP {exc.status_code}")
                # طبق قرارداد افزونه، 500 گذراست و با همان operation_id تکرار می‌شود.
                if exc.status_code != 500:
                    raise AssertionError(
                        f"unexpected HTTP {exc.status_code} under concurrency; seen: {seen_errors}"
                    ) from exc
        raise AssertionError("too many uncertain retries")

    with ThreadPoolExecutor(max_workers=6) as executor:
        post_ids = list(executor.map(_create, range(6)))

    # همهٔ درخواست‌های هم‌زمان باید به همان یک پست برسند.
    assert len(set(post_ids)) == 1, f"seen errors: {seen_errors}"
    # فقط خطاهای گذرای 500 ممکن بوده؛ 409 قطعی در هم‌زمانی یعنی باگ افزونه.
    assert all(code == "HTTP 500" for code in seen_errors), f"seen errors: {seen_errors}"
    # شمارش مستقل سمت سرور: دقیقاً یک پست باید این operation_id را در متا داشته باشد.
    # (کلاینت mysql در ایمیج wp-cli در دسترس نیست؛ متا تک‌تک پست‌ها بررسی می‌شود.)
    target = str(next(iter(set(post_ids))))
    all_ids = _wpcli(
        "post",
        "list",
        "--post_type=post",
        "--post_status=draft,publish,pending,private,future",
        "--format=ids",
    ).split()
    matched = []
    for post_id in all_ids:
        ok, meta, _stderr = _wpcli_ok(
            "post", "meta", "get", post_id, "_metal_intelligence_operation_id"
        )
        if ok and meta == str(operation_id):
            matched.append(post_id)
    assert matched == [target], (
        f"posts mapped to operation: {matched}; expected [{target}]; all post ids: {all_ids}"
    )


@requires_acceptance
def test_modified_post_returns_deterministic_409(client: WordPressClient):
    operation_id = uuid.uuid4()
    draft = client.create_draft(
        operation_id=operation_id,
        title="Acceptance: conflict scenario",
        content="<p>Will be changed to publish.</p>",
    )

    _wpcli("post", "update", str(draft.post_id), "--post_status=publish")

    # retry با همان operation_id باید تعارض مشخص 409 بدهد، نه پست تازه.
    with pytest.raises(WordPressHTTPError) as excinfo:
        client.create_draft(
            operation_id=operation_id,
            title="Acceptance: conflict scenario",
            content="<p>Retry after status change.</p>",
        )
    assert excinfo.value.status_code == 409

    # بازگرداندن به draft و retry دوباره باید همان پست را برگرداند.
    _wpcli("post", "update", str(draft.post_id), "--post_status=draft")
    recovered = client.create_draft(
        operation_id=operation_id,
        title="Acceptance: conflict scenario",
        content="<p>Retry after recovery.</p>",
    )
    assert recovered.post_id == draft.post_id


@requires_acceptance
def test_malformed_operation_id_is_rejected_with_400():
    endpoint = f"{BASE_URL.rstrip('/')}/wp-json/metal-intelligence/v1/drafts"
    credential = base64.b64encode(f"{USERNAME}:{APPLICATION_PASSWORD}".encode()).decode()
    request = Request(
        endpoint,
        data=json.dumps({"operation_id": "not-a-uuid", "title": "t", "content": "c"}).encode(),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Basic {credential}",
        },
        method="POST",
    )
    with pytest.raises(HTTPError) as excinfo:
        build_opener().open(request, timeout=30)
    assert excinfo.value.code == 400


@requires_acceptance
def test_draft_response_contract_is_fulfilled(client: WordPressClient):
    # قرارداد افزونه: پاسخ باید operation_id، id، status=draft و لینک داشته باشد.
    operation_id = uuid.uuid4()
    draft = client.create_draft(
        operation_id=operation_id,
        title="Acceptance: response contract",
        content="<p>Contract paragraph.</p>",
    )
    # اگر create_draft بدون WordPressProtocolError برگشته باشد، قرارداد رعایت شده است.
    # بررسی مستقل وضعیت سمت سرور با wp-cli (در صورت وجود).
    status = _wpcli("post", "get", str(draft.post_id), "--field=post_status")
    assert status == "draft"
