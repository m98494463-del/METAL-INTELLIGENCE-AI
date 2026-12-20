"""WordPress REST client محدود به ایجاد Draft از طریق افزونهٔ idempotency."""

from __future__ import annotations

import base64
import ipaddress
import json
import ssl
import uuid
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


class WordPressError(Exception):
    """خطای پایهٔ ارتباط با WordPress."""


class WordPressConfigurationError(WordPressError):
    """تنظیمات WordPress ناامن یا ناقص است."""


class WordPressRedirectError(WordPressError):
    """Redirect پذیرفته نمی‌شود تا اعتبارنامه به مقصد دیگری نرود."""


class WordPressTransportError(WordPressError):
    """نتیجهٔ درخواست به علت خطای انتقال نامشخص است."""


class WordPressProtocolError(WordPressError):
    """پاسخ WordPress معتبر یا مطابق قرارداد Draft نیست."""


class WordPressHTTPError(WordPressError):
    """WordPress پاسخ HTTP ناموفق داده است."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"WordPress returned HTTP {status_code}.")


@dataclass(frozen=True)
class WordPressDraft:
    post_id: int
    status: str
    url: str | None


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


# فقط IP عددی loopback پذیرفته می‌شود؛ نام‌هایی مثل localhost به DNS واگذار نمی‌شوند.
def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname or "%" in hostname:
        return False
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def normalize_wordpress_base_url(value: str, *, allow_insecure_loopback: bool = False) -> str:
    """آدرس نصب WordPress را به‌صورت HTTPS و بدون userinfo/query قبول می‌کند.

    استثنای صریح: با ``allow_insecure_loopback=True`` آدرس ``http://`` تنها
    برای میزبان‌های loopback (localhost/127.0.0.1/::1) پذیرفته می‌شود؛ این
    حالت فقط برای آزمون پذیرش محلی است و هرگز برای تولید نیست.
    """
    if not isinstance(value, str) or not value.strip():
        raise WordPressConfigurationError("WordPress base URL is required.")
    try:
        parts = urlsplit(value.strip())
        hostname = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise WordPressConfigurationError("WordPress base URL is invalid.") from exc
    scheme = parts.scheme.lower()
    insecure_loopback = allow_insecure_loopback and scheme == "http" and _is_loopback_host(hostname)
    if (
        (scheme != "https" and not insecure_loopback)
        or not parts.netloc
        or not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise WordPressConfigurationError(
            "WordPress base URL must be an HTTPS URL without credentials."
        )
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, parts.netloc, path, "", ""))


class WordPressClient:
    """کلاینتی که تنها عملیات مجاز آن ساخت Draft با operation_id ثابت است."""

    _MAX_RESPONSE_BYTES = 1_000_000

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        application_password: str,
        timeout: float = 15.0,
        allow_insecure_loopback: bool = False,
        opener=None,  # injectable transport for deterministic tests
    ) -> None:
        self.base_url = normalize_wordpress_base_url(
            base_url, allow_insecure_loopback=allow_insecure_loopback
        )
        # در حالت loopback ناامن، لینک http:// پست نیز فقط برای میزبان loopback پذیرفته می‌شود.
        self._allow_insecure_links = self.base_url.startswith("http://")
        if (
            not isinstance(username, str)
            or not username
            or ":" in username
            or any(ord(c) < 32 for c in username)
        ):
            raise WordPressConfigurationError("WordPress username is invalid.")
        if (
            not isinstance(application_password, str)
            or not application_password
            or any(ord(c) in {10, 13} for c in application_password)
        ):
            raise WordPressConfigurationError("WordPress Application Password is invalid.")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= 120
        ):
            raise WordPressConfigurationError(
                "WordPress timeout must be between 0 and 120 seconds."
            )
        self.timeout = float(timeout)
        credential = f"{username}:{application_password}".encode()
        self._authorization = "Basic " + base64.b64encode(credential).decode("ascii")
        self._opener = opener or build_opener(
            _RejectRedirects(), HTTPSHandler(context=ssl.create_default_context())
        )
        self._endpoint = f"{self.base_url}/wp-json/metal-intelligence/v1/drafts"

    @classmethod
    def from_settings(cls, settings=None) -> WordPressClient:  # noqa: ANN001
        from metal_intelligence.config import get_settings

        effective = settings or get_settings()
        if not (
            effective.wordpress_base_url
            and effective.wordpress_username
            and effective.wordpress_application_password
        ):
            raise WordPressConfigurationError("WordPress settings are not configured.")
        return cls(
            base_url=effective.wordpress_base_url,
            username=effective.wordpress_username,
            application_password=effective.wordpress_application_password.get_secret_value(),
            timeout=effective.wordpress_timeout_seconds,
            allow_insecure_loopback=effective.wordpress_allow_insecure_loopback,
        )

    def create_draft(
        self,
        *,
        operation_id: uuid.UUID,
        title: str,
        content: str,
    ) -> WordPressDraft:
        """Draft ایجاد می‌کند؛ status ورودی ندارد و سمت سرور نیز hard-code شده است."""
        if not isinstance(operation_id, uuid.UUID):
            raise ValueError("operation_id must be a UUID.")
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            raise ValueError("title must contain 1-500 characters.")
        if not isinstance(content, str) or not content.strip() or len(content) > 2_000_000:
            raise ValueError("content must contain 1-2000000 characters.")

        body = json.dumps(
            {"operation_id": str(operation_id), "title": title, "content": content},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        request = Request(
            self._endpoint,
            data=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": self._authorization,
            },
            method="POST",
        )

        try:
            response = self._opener.open(request, timeout=self.timeout)
            try:
                payload_bytes = response.read(self._MAX_RESPONSE_BYTES + 1)
            finally:
                response.close()
        except HTTPError as exc:
            exc.close()
            if 300 <= exc.code < 400:
                raise WordPressRedirectError("WordPress redirect was rejected.") from None
            raise WordPressHTTPError(exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise WordPressTransportError("WordPress request outcome is unknown.") from None

        if len(payload_bytes) > self._MAX_RESPONSE_BYTES:
            raise WordPressProtocolError("WordPress response exceeded the size limit.")
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise WordPressProtocolError("WordPress response was not valid JSON.") from None
        if not isinstance(payload, dict):
            raise WordPressProtocolError("WordPress response must be a JSON object.")

        post_id = payload.get("id")
        status = payload.get("status")
        link = payload.get("link")
        if payload.get("operation_id") != str(operation_id):
            raise WordPressProtocolError("WordPress response operation ID did not match.")
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0:
            raise WordPressProtocolError("WordPress response did not contain a valid post ID.")
        if status != "draft":
            raise WordPressProtocolError("WordPress did not confirm Draft status.")
        if link is not None and (
            not isinstance(link, str) or len(link) > 2048 or not self._link_is_acceptable(link)
        ):
            raise WordPressProtocolError("WordPress returned an invalid post URL.")
        return WordPressDraft(post_id=post_id, status=status, url=link)

    def _link_is_acceptable(self, link: str) -> bool:
        """لینک برگشتی باید به همان origin تنظیم‌شدهٔ WordPress تعلق داشته باشد."""
        try:
            base = urlsplit(self.base_url)
            candidate = urlsplit(link)
            base_port = base.port or (443 if base.scheme == "https" else 80)
            candidate_port = candidate.port or (
                443 if candidate.scheme == "https" else 80
            )
        except ValueError:
            return False

        if (
            candidate.scheme.lower() != base.scheme.lower()
            or not candidate.hostname
            or candidate.username is not None
            or candidate.password is not None
            or candidate.hostname.casefold() != (base.hostname or "").casefold()
            or candidate_port != base_port
        ):
            return False

        if candidate.scheme.lower() == "https":
            return True
        return (
            self._allow_insecure_links
            and candidate.scheme.lower() == "http"
            and _is_loopback_host(candidate.hostname)
        )
