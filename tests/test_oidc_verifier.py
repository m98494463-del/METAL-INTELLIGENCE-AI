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
    "a7fb3f6d7ac7ea433d6ae881db292951161ec3a240183479d9da5bd2bfa6ce90"
    "f2163503941e1e46a4793cc678c6035fd48f3b050e29bd231332f152fb31bef9"
    "ea8d23a3fca06a07e52b7caa7d116ab2259ca067c51b83e0114be2487c634d24"
    "a3ffcf8a626a9bf766df881be11ac74ba9b23c81322b6b6d5e8ba7c5dcf8dd41"
    "e51d0fa0df33dd28ba019a9241fcbe45745b28b6057730b43cd0d6c29cc85fb"
    "1acff04482ac841056d0433116db72bb3b8cff8761e675678fb43e6f0aa15191"
    "edafa69675a0cdf31217556f27ab6b423fc4dca6b6be22d01794c0890ada71f"
    "612c50282a9452859c41522e283632a70f32d618e18cf43c96ebc3827ffefddb05",
    16,
)
_TEST_RSA_D = int(
    "12af21ff71e4319cd8047fa70df2f69b03cc59333f50d1e969bf5d6e440df034"
    "f4105f462e1fe97b2f092326ea4110180523074c0926c05859e6d52bc72fe1c"
    "f9774aa6daf884232ed9d1829386f0b0094a966b81416fae49dd7e46bee95f6"
    "fb27d8a8c37a2de47a30b195489091b37029885f2d79a095badd04c89cfbf69"
    "c596d560707f57ff88cc0cc4b4a0ff21754be2b5f64a3f215ed309752956845"
    "1bacf675adb96167430ac4f5d4b1b88ecae123a63be004fabfb1cc183e472c551"
    "78ff6a8c18d95fdae8f4d01eaebd0164f356a79265ffc34f0c00b3788293d2ab1"
    "f5b73b663b0ef5a7df1369921f9e8d14ddfdbed979213575d9123f5cf1b0329a31",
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
    encoded = b"\\x00\\x01" + (b"\\xff" * padding_length) + b"\\x00" + digest_info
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


