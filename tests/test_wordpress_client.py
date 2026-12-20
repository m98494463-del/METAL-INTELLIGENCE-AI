"""آزمون WordPress REST client بدون اتصال شبکه."""

import json
import uuid
from io import BytesIO
from urllib.error import HTTPError

import pytest

from metal_intelligence.wordpress.client import (
    WordPressClient,
    WordPressConfigurationError,
    WordPressHTTPError,
    WordPressProtocolError,
    WordPressRedirectError,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()
        self.closed = False

    def read(self, _limit):
        return self.payload

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        return self.response


def make_client(opener):
    return WordPressClient(
        base_url="https://cms.example.test/site/",
        username="api-user",
        application_password="abcd efgh ijkl mnop",
        timeout=7,
        opener=opener,
    )


def test_create_draft_posts_only_operation_id_title_and_content():
    operation_id = uuid.uuid4()
    opener = FakeOpener(
        response=FakeResponse(
            {
                "id": 91,
                "status": "draft",
                "link": "https://cms.example.test/?p=91",
                "operation_id": str(operation_id),
            }
        )
    )
    client = make_client(opener)

    result = client.create_draft(
        operation_id=operation_id,
        title="Copper outlook",
        content="<p>Safe text</p>",
    )

    assert result.post_id == 91
    assert result.status == "draft"
    assert opener.request.full_url == (
        "https://cms.example.test/site/wp-json/metal-intelligence/v1/drafts"
    )
    assert opener.request.get_method() == "POST"
    payload = json.loads(opener.request.data.decode())
    assert payload == {
        "operation_id": str(operation_id),
        "title": "Copper outlook",
        "content": "<p>Safe text</p>",
    }
    assert "status" not in payload
    assert opener.request.get_header("Authorization").startswith("Basic ")
    assert opener.timeout == 7


def test_client_rejects_non_https_or_credentials_in_base_url():
    with pytest.raises(WordPressConfigurationError):
        WordPressClient(
            base_url="http://cms.example.test",
            username="user",
            application_password="password",
        )
    with pytest.raises(WordPressConfigurationError):
        WordPressClient(
            base_url="https://user:pass@cms.example.test",
            username="user",
            application_password="password",
        )


def test_client_does_not_follow_redirects():
    error = HTTPError(
        "https://cms.example.test/wp-json/route",
        302,
        "Found",
        {},
        BytesIO(b""),
    )
    client = make_client(FakeOpener(error=error))

    with pytest.raises(WordPressRedirectError):
        client.create_draft(operation_id=uuid.uuid4(), title="Title", content="<p>Body</p>")


@pytest.mark.parametrize("status_code", [401, 403, 429, 500, 503])
def test_http_errors_are_returned_without_response_body_or_credentials(status_code):
    error = HTTPError(
        "https://cms.example.test/route", status_code, "Error", {}, BytesIO(b"secret")
    )
    client = make_client(FakeOpener(error=error))

    with pytest.raises(WordPressHTTPError) as caught:
        client.create_draft(operation_id=uuid.uuid4(), title="Title", content="<p>Body</p>")

    assert caught.value.status_code == status_code
    assert "secret" not in str(caught.value)


def test_client_requires_server_to_confirm_draft_and_operation_id():
    operation_id = uuid.uuid4()
    client = make_client(
        FakeOpener(
            response=FakeResponse({"id": 1, "status": "publish", "operation_id": str(operation_id)})
        )
    )

    with pytest.raises(WordPressProtocolError):
        client.create_draft(operation_id=operation_id, title="Title", content="<p>Body</p>")


def test_insecure_loopback_base_url_requires_explicit_flag():
    # بدون flag، http حتی برای loopback هم رد می‌شود.
    with pytest.raises(WordPressConfigurationError):
        WordPressClient(
            base_url="http://localhost:8090",
            username="api-user",
            application_password="abcd efgh",
            opener=FakeOpener(),
        )
    # با flag، فقط http loopback پذیرفته می‌شود و scheme حفظ می‌شود.
    client = WordPressClient(
        base_url="http://127.0.0.1:8090",
        username="api-user",
        application_password="abcd efgh",
        allow_insecure_loopback=True,
        opener=FakeOpener(),
    )
    assert client.base_url == "http://127.0.0.1:8090"


def test_insecure_flag_never_accepts_non_loopback_or_dns_http():
    for url in ("http://cms.example.test", "http://localhost:8090"):
        with pytest.raises(WordPressConfigurationError):
            WordPressClient(
                base_url=url,
                username="api-user",
                application_password="abcd efgh",
                allow_insecure_loopback=True,
                opener=FakeOpener(),
            )


def test_insecure_loopback_accepts_only_loopback_http_links():
    operation_id = uuid.uuid4()
    opener = FakeOpener(
        response=FakeResponse(
            {
                "operation_id": str(operation_id),
                "id": 123,
                "status": "draft",
                "link": "http://127.0.0.1:8090/?p=123",
            }
        )
    )
    client = WordPressClient(
        base_url="http://127.0.0.1:8090",
        username="api-user",
        application_password="abcd efgh",
        allow_insecure_loopback=True,
        opener=opener,
    )
    draft = client.create_draft(operation_id=operation_id, title="t", content="c")
    assert draft.url == "http://127.0.0.1:8090/?p=123"

    # نام DNS حتی اگر به loopback resolve شود، مجاز نیست.
    dns_link_client = WordPressClient(
        base_url="http://127.0.0.1:8090",
        username="api-user",
        application_password="abcd efgh",
        allow_insecure_loopback=True,
        opener=FakeOpener(
            response=FakeResponse(
                {
                    "operation_id": str(operation_id),
                    "id": 125,
                    "status": "draft",
                    "link": "http://localhost:8090/?p=125",
                }
            )
        ),
    )
    with pytest.raises(WordPressProtocolError):
        dns_link_client.create_draft(operation_id=operation_id, title="t", content="c")

    # در حالت امن، لینک http حتی برای loopback هم رد می‌شود.
    secure_client = WordPressClient(
        base_url="https://cms.example.test",
        username="api-user",
        application_password="abcd efgh",
        opener=FakeOpener(
            response=FakeResponse(
                {
                    "operation_id": str(operation_id),
                    "id": 124,
                    "status": "draft",
                    "link": "http://127.0.0.1:8090/?p=124",
                }
            )
        ),
    )
    with pytest.raises(WordPressProtocolError):
        secure_client.create_draft(operation_id=operation_id, title="t", content="c")


@pytest.mark.parametrize(
    "link",
    [
        "https://attacker.example/post/91",
        "https://cms.example.test.attacker.example/post/91",
        "https://cms.example.test:444/post/91",
        "https://user@cms.example.test/post/91",
        "http://cms.example.test/post/91",
    ],
)
def test_client_rejects_cross_origin_or_downgraded_response_links(link):
    operation_id = uuid.uuid4()
    client = make_client(
        FakeOpener(
            response=FakeResponse(
                {
                    "id": 91,
                    "status": "draft",
                    "link": link,
                    "operation_id": str(operation_id),
                }
            )
        )
    )

    with pytest.raises(WordPressProtocolError):
        client.create_draft(operation_id=operation_id, title="Title", content="<p>Body</p>")


def test_client_accepts_https_link_on_configured_origin_and_port():
    operation_id = uuid.uuid4()
    client = WordPressClient(
        base_url="https://cms.example.test:8443/site",
        username="api-user",
        application_password="abcd efgh",
        opener=FakeOpener(
            response=FakeResponse(
                {
                    "id": 92,
                    "status": "draft",
                    "link": "https://cms.example.test:8443/custom-permalink?post=92",
                    "operation_id": str(operation_id),
                }
            )
        ),
    )

    result = client.create_draft(operation_id=operation_id, title="Title", content="<p>Body</p>")

    assert result.url == "https://cms.example.test:8443/custom-permalink?post=92"
