import base64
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
