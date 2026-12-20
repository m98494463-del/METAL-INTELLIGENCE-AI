import base64
import hashlib
import json
import time

import pytest

from metal_intelligence.security import oidc
from metal_intelligence.security.oidc import (
    OIDCVerificationError,
    OIDCVerifier,
)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _token(claims, header=None):
    header = header or {"alg": "RS256", "kid": "test-key"}
    first = _b64(json.dumps(header, separators=(",", ":")).encode())
    second = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{first}.{second}.{_b64(b'signature')}"


# Deterministic RSA key used only to exercise the verifier's real PKCS#1 v1.5 path.
# Never reuse this test key for any non-test signing operation.
_TEST_RSA_N = int(
    "abece4a312d8e1cb083def656527f5017add29ff60eed151d520c7aec121f482"
    "fa0f291ead97e51f9687c24a7fefb3a080fbe417d65ead94176a8b02344d3a8d"
    "f6502df0596a7f5b0b60757adbab0f1b4a9794c7be5edae635a92fe992d35328"
    "204d53a1dbac173c46e1b435e8370abd71eed5349a20589ba4954bb7ebf1a8b2"
    "31f0d5bf68737e23086e180bab7a3c476cdf347637bda46283cd8a15e5475aef"
    "00b181326a84e3401943b93662ee0d07777401efbf07927fb171d372e5d6fd9a"
    "d7428a9c802b777178733d060f4350ddd29444cd5d28d142c1d5959f80dc08cc"
    "bc4acff936abe26b57a1230df69978c2ed7042437cc2de5387f50adb2f8ededf",
    16,
)
_TEST_RSA_D = int(
    "16ed36ca2653c4bc82035c5ecda007f4a411452df89bb04f34d833b8b2a99805"
    "355a7b35cb997365047a6326f32ba06d19763dc30e03bf2afdfa67c229fe587e"
    "20e82d501d646dca52d890a20b142326150ae4bcc43ebafb3311b64174227936"
    "e323dcb0bb6e16052440a9fafc5606b91fade541a802033ef232349038c717a3"
    "3f7f7ee6068fbadbd5bcf2429603f8ac32960f9a08b5cea9e4ec34b7f45a6bd8"
    "b0258f6560a59aea79a9467423f5baeeff4d087a4f566ec896032fa27d903987"
    "5c2dc59ff48b21e8eb6721371183d091f4403095d5092ce43358f65c5f5e1eb1"
    "71038696b80e621449628dcc26f509ec541079931ce1ecff3b88af0cd6390935",
    16,
)


def _signed_test_token(claims):
    header = _b64(json.dumps({"alg": "RS256", "kid": "test-key"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    digest_info = (
        bytes.fromhex("3031300d060960864801650304020105000420")
        + hashlib.sha256(signing_input).digest()
    )
    size = (_TEST_RSA_N.bit_length() + 7) // 8
    padding_length = size - len(digest_info) - 3
    encoded = bytes([0, 1]) + (bytes([255]) * padding_length) + bytes([0]) + digest_info
    signature = pow(int.from_bytes(encoded, "big"), _TEST_RSA_D, _TEST_RSA_N).to_bytes(size, "big")
    return f"{header}.{payload}.{_b64(signature)}"


def _verifier(monkeypatch, *, role="reviewer"):
    issuer = "https://identity.example.test/realms/metals"

    def fake_fetch(url, _timeout, _maximum):
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": issuer, "jwks_uri": "https://identity.example.test/jwks"}
        return {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "test-key",
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64(b"n" * 256),
                    "e": _b64(b"\x01\x00\x01"),
                }
            ]
        }

    monkeypatch.setattr(oidc, "_fetch_json", fake_fetch)
    monkeypatch.setattr(oidc, "_verify_rs256", lambda *_args: True)
    return OIDCVerifier(
        issuer=issuer,
        audience="metal-intelligence-cli",
        required_role=role,
    )


def _claims(**overrides):
    now = int(time.time())
    values = {
        "iss": "https://identity.example.test/realms/metals",
        "sub": "reviewer-123",
        "aud": "metal-intelligence-cli",
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
        "roles": ["reviewer"],
    }
    values.update(overrides)
    return values


def test_oidc_accepts_signed_rs256_claims_from_configured_issuer(monkeypatch):
    verifier = _verifier(monkeypatch)
    claims = verifier.verify(_token(_claims()))
    assert claims.issuer == "https://identity.example.test/realms/metals"
    assert claims.subject == "reviewer-123"
    assert claims.audience == "metal-intelligence-cli"
    assert claims.roles == ("reviewer",)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"iss": "https://attacker.example"}, "IssuerMismatch"),
        ({"aud": "another-client"}, "AudienceMismatch"),
        ({"exp": int(time.time()) - 100}, "Expired"),
        ({"nbf": int(time.time()) + 600}, "NotYetValid"),
        ({"roles": ["viewer"]}, "ReviewerRoleRequired"),
        ({"sub": ""}, "Subject"),
    ],
)
def test_oidc_rejects_invalid_claims(monkeypatch, changes, message):
    verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCVerificationError, match=message):
        verifier.verify(_token(_claims(**changes)))


def test_oidc_checks_nonce_and_authorized_party(monkeypatch):
    verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCVerificationError, match="NonceMismatch"):
        verifier.verify(_token(_claims(nonce="wrong")), expected_nonce="expected")
    with pytest.raises(OIDCVerificationError, match="AuthorizedPartyMismatch"):
        verifier.verify(_token(_claims(aud=["metal-intelligence-cli", "other"], azp="other")))


def test_oidc_rejects_algorithm_confusion_before_network_fetch(monkeypatch):
    def fail(*_args):
        raise AssertionError("untrusted algorithm must be rejected before key lookup")

    monkeypatch.setattr(oidc, "_fetch_json", fail)
    verifier = OIDCVerifier(
        issuer="https://identity.example.test",
        audience="metal-intelligence-cli",
    )
    with pytest.raises(OIDCVerificationError, match="UnsupportedTokenAlgorithm"):
        verifier.verify(_token(_claims(), header={"alg": "none", "kid": "test-key"}))


def test_oidc_rejects_short_rsa_keys_and_malformed_base64url():
    tiny = {"kty": "RSA", "n": _b64(b"\x01\x02"), "e": _b64(b"\x03")}
    assert oidc._verify_rs256(b"payload", b"signature", tiny) is False
    with pytest.raises(OIDCVerificationError, match="InvalidToken"):
        oidc._b64url("bad+base64")


def test_oidc_rejects_jwks_uri_outside_the_issuer_origin(monkeypatch):
    issuer = "https://identity.example.test"

    def fake_fetch(url, _timeout, _maximum):
        assert url == issuer + "/.well-known/openid-configuration"
        return {
            "issuer": issuer,
            "jwks_uri": "https://attacker.example/jwks",
        }

    monkeypatch.setattr(oidc, "_fetch_json", fake_fetch)
    verifier = OIDCVerifier(issuer=issuer, audience="metal-intelligence-cli")
    with pytest.raises(OIDCVerificationError, match="JWKSOriginMismatch"):
        verifier._load_keys()


def test_oidc_rejects_non_finite_numeric_date_claims(monkeypatch):
    verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCVerificationError, match="TokenExpired"):
        verifier.verify(_token(_claims(exp=float("inf"))))
    with pytest.raises(OIDCVerificationError, match="IssuedAt"):
        verifier.verify(_token(_claims(iat=float("nan"))))


def test_verified_claims_cannot_be_forged_with_public_dataclass_constructor():
    from metal_intelligence.security.oidc import VerifiedOIDCClaims
    from metal_intelligence.services.reviews import VerifiedReviewerIdentity

    fabricated = VerifiedOIDCClaims(
        issuer="https://identity.example.test",
        subject="attacker",
        audience="metal-intelligence-cli",
        roles=("reviewer",),
    )
    assert fabricated.is_verified is False
    with pytest.raises(ValueError, match="verified OIDC claims"):
        VerifiedReviewerIdentity.from_verified_claims(fabricated)


def test_oidc_rejects_duplicate_claim_keys(monkeypatch):
    verifier = _verifier(monkeypatch)
    first = _b64(
        b'{"iss":"https://identity.example.test/realms/metals","iss":"https://attacker.example"}'
    )
    second = _b64(json.dumps(_claims(), separators=(",", ":")).encode())
    with pytest.raises(OIDCVerificationError, match="DuplicateJSONKey"):
        verifier.verify(f"{first}.{second}.{_b64(b'signature')}")


def test_oidc_rejects_mismatched_authorized_party_even_with_single_audience(monkeypatch):
    verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCVerificationError, match="AuthorizedPartyMismatch"):
        verifier.verify(_token(_claims(azp="another-client")))


def test_oidc_verifies_real_rs256_signature_and_rejects_tampering(monkeypatch):
    issuer = "https://identity.example.test/realms/metals"

    def fake_fetch(url, _timeout, _maximum):
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": issuer, "jwks_uri": "https://identity.example.test/jwks"}
        return {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "test-key",
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64(_TEST_RSA_N.to_bytes(256, "big")),
                    "e": _b64((65537).to_bytes(3, "big")),
                }
            ]
        }

    monkeypatch.setattr(oidc, "_fetch_json", fake_fetch)
    verifier = OIDCVerifier(issuer=issuer, audience="metal-intelligence-cli")
    claims = _claims()
    verified = verifier.verify(_signed_test_token(claims))
    assert verified.is_verified is True
    assert verified.subject == "reviewer-123"

    original_header, _payload, original_signature = _signed_test_token(claims).split(".")
    tampered_payload = _b64(
        json.dumps(dict(claims, sub="attacker"), separators=(",", ":")).encode()
    )
    tampered_token = f"{original_header}.{tampered_payload}.{original_signature}"
    with pytest.raises(OIDCVerificationError, match="InvalidTokenSignature"):
        verifier.verify(tampered_token)
