"""آزمون پذیرش افزونهٔ WordPress روی نصب واقعی (WordPress + MySQL).

این ماژول فقط وقتی اجرا می‌شود که متغیرهای محیطی آزمون پذیرش تنظیم شده باشند؛
در سایر اجراها (تست‌های معمول و CI اصلی) skip می‌شود.

متغیرهای محیطی:
- METAL_AI_ACCEPTANCE_BASE_URL        مثال: http://localhost:8090 (اجباری برای اجرا)
- METAL_AI_ACCEPTANCE_USERNAME        نام کاربر WordPress (پیش‌فرض: metal-ai)
- METAL_AI_ACCEPTANCE_APPLICATION_PASSWORD  Application Password ساخته‌شده (اجباری برای اجرا)
- METAL_AI_ACCEPTANCE_WPCLI           فرمان wp-cli برای سناریوهای سمت سرور
                                      (اختیاری؛ بدون آن سناریوهای 409 و شمارش پست skip می‌شوند)
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, build_opener

import pytest

from metal_intelligence.wordpress.client import (
    WordPressClient,
    WordPressHTTPError,
)

BASE_URL = os.environ.get("METAL_AI_ACCEPTANCE_BASE_URL", "")
USERNAME = os.environ.get("METAL_AI_ACCEPTANCE_USERNAME", "metal-ai")
APPLICATION_PASSWORD = os.environ.get("METAL_AI_ACCEPTANCE_APPLICATION_PASSWORD", "")
WPCLI_COMMAND = os.environ.get("METAL_AI_ACCEPTANCE_WPCLI", "")

pytestmark = pytest.mark.skipif(
    not BASE_URL or not APPLICATION_PASSWORD,
    reason="آزمون پذیرش فقط با METAL_AI_ACCEPTANCE_BASE_URL و APPLICATION_PASSWORD اجرا می‌شود",
)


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


def test_creates_real_draft(client: WordPressClient):
    draft = client.create_draft(
        operation_id=uuid.uuid4(),
        title="Acceptance: single draft",
        content="<p>Acceptance test paragraph.</p>",
    )

    assert draft.post_id > 0
    assert draft.status == "draft"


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
