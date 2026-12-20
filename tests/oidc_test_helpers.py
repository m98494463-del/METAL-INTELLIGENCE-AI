"""Test helper that obtains claims through the same OIDC verifier used at runtime."""

from __future__ import annotations

import base64
import json
import time

from metal_intelligence.security import oidc
from metal_intelligence.security.oidc import OIDCVerifier
from metal_intelligence.services.reviews import VerifiedReviewerIdentity


def verified_reviewer_identity(monkeypatch, *, subject: str, audience: str):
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
                    "n": base64.urlsafe_b64encode(b"n" * 256).decode().rstrip("="),
                    "e": base64.urlsafe_b64encode(b"\\x01\\x00\\x01").decode().rstrip("="),
                }
            ]
        }

    monkeypatch.setattr(oidc, "_fetch_json", fake_fetch)
    monkeypatch.setattr(oidc, "_verify_rs256", lambda *_args: True)
    now = int(time.time())
    header = {"alg": "RS256", "kid": "test-key"}
    claims = {
        "iss": issuer,
        "sub": subject,
        "aud": audience,
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
        "roles": ["reviewer"],
    }

    def enc(value):
        return (
            base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
            .decode()
            .rstrip("=")
        )

    token = f"{enc(header)}.{enc(claims)}.{enc('signature')}"
    verifier = OIDCVerifier(issuer=issuer, audience=audience)
    return VerifiedReviewerIdentity.from_verified_claims(verifier.verify(token))
