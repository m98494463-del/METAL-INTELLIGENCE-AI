"""Strict OIDC ID-token verification for reviewer identity.

Only RS256 signatures from keys discovered through the configured HTTPS issuer
are accepted. No unverified JWT claim is ever returned to the review service.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit


class OIDCVerificationError(ValueError):
    """Safe authentication failure; details never include token material."""


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise OIDCVerificationError("DuplicateJSONKey")
        result[key] = value
    return result


_VERIFIED_CLAIMS_MARKER = object()


@dataclass(frozen=True, slots=True)
class VerifiedOIDCClaims:
    issuer: str
    subject: str
    audience: str
    roles: tuple[str, ...]
    _verification_marker: object | None = field(default=None, repr=False, compare=False)

    @property
    def is_verified(self) -> bool:
        return self._verification_marker is _VERIFIED_CLAIMS_MARKER


def _b64url(value: str, *, maximum: int = 16_384) -> bytes:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > maximum
        or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None
    ):
        raise OIDCVerificationError("InvalidToken")
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (ValueError, base64.binascii.Error):
        raise OIDCVerificationError("InvalidToken") from None


def _json_segment(value: str) -> dict[str, Any]:
    try:
        decoded = json.loads(_b64url(value), object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OIDCVerificationError("InvalidToken") from None
    if not isinstance(decoded, dict):
        raise OIDCVerificationError("InvalidToken")
    return decoded


def _https_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise OIDCVerificationError("InvalidOIDCConfiguration") from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise OIDCVerificationError("InvalidOIDCConfiguration")
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent OIDC metadata or JWKS requests from following redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_json(url: str, timeout: float, maximum: int) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            if response.geturl().split(":", 1)[0].lower() != "https":
                raise OIDCVerificationError("OIDCTransportRejected")
            raw = response.read(maximum + 1)
    except OIDCVerificationError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        raise OIDCVerificationError("OIDCProviderUnavailable") from None
    if len(raw) > maximum:
        raise OIDCVerificationError("OIDCResponseTooLarge")
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OIDCVerificationError("InvalidOIDCResponse") from None
    if not isinstance(payload, dict):
        raise OIDCVerificationError("InvalidOIDCResponse")
    return payload


def _int_claim(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _verify_rs256(signing_input: bytes, signature: bytes, jwk: dict[str, Any]) -> bool:
    if jwk.get("kty") != "RSA" or jwk.get("use", "sig") != "sig":
        return False
    if jwk.get("alg", "RS256") != "RS256":
        return False
    try:
        modulus = int.from_bytes(_b64url(jwk["n"], maximum=8192), "big")
        exponent = int.from_bytes(_b64url(jwk["e"], maximum=32), "big")
    except (KeyError, TypeError, ValueError):
        return False
    if modulus.bit_length() < 2048 or exponent < 3 or exponent % 2 == 0:
        return False
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    signature_int = int.from_bytes(signature, "big")
    if signature_int >= modulus:
        return False
    decoded = pow(signature_int, exponent, modulus).to_bytes(size, "big")
    digest_info = (
        bytes.fromhex("3031300d060960864801650304020105000420")
        + hashlib.sha256(signing_input).digest()
    )
    padding_length = size - len(digest_info) - 3
    if padding_length < 8:
        return False
    expected = b"\x00\x01" + (b"\xff" * padding_length) + b"\x00" + digest_info
    return hmac.compare_digest(decoded, expected)


class OIDCVerifier:
    """OIDC verifier pinned to one configured issuer and audience."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        required_role: str = "reviewer",
        roles_claim: str = "roles",
        timeout_seconds: float = 5.0,
        clock_skew_seconds: int = 60,
        cache_seconds: int = 300,
    ) -> None:
        self.issuer = _https_url(issuer)
        if not audience or len(audience) > 255:
            raise ValueError("OIDC audience is required")
        if not required_role or len(required_role) > 100:
            raise ValueError("OIDC reviewer role is required")
        if not roles_claim or len(roles_claim) > 100:
            raise ValueError("OIDC roles claim is invalid")
        if not 1 <= timeout_seconds <= 30 or not 0 <= clock_skew_seconds <= 300:
            raise ValueError("OIDC time bounds are invalid")
        self.audience = audience
        self.required_role = required_role
        self.roles_claim = roles_claim
        self.timeout_seconds = timeout_seconds
        self.clock_skew_seconds = clock_skew_seconds
        self.cache_seconds = max(30, min(cache_seconds, 3600))
        self._lock = threading.Lock()
        self._cached_until = 0.0
        self._jwks_uri: str | None = None
        self._keys: dict[str, dict[str, Any]] = {}

    def _load_keys(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        with self._lock:
            if not force and self._keys and time.monotonic() < self._cached_until:
                return self._keys
            metadata = _fetch_json(
                self.issuer.rstrip("/") + "/.well-known/openid-configuration",
                self.timeout_seconds,
                64_000,
            )
            if metadata.get("issuer") != self.issuer:
                raise OIDCVerificationError("OIDCIssuerMismatch")
            jwks_uri = metadata.get("jwks_uri")
            if not isinstance(jwks_uri, str):
                raise OIDCVerificationError("InvalidOIDCMetadata")
            jwks_uri = _https_url(jwks_uri)
            issuer_parts = urlsplit(self.issuer)
            jwks_parts = urlsplit(jwks_uri)
            issuer_port = issuer_parts.port or 443
            jwks_port = jwks_parts.port or 443
            if (
                issuer_parts.hostname is None
                or jwks_parts.hostname is None
                or issuer_parts.hostname.lower() != jwks_parts.hostname.lower()
                or issuer_port != jwks_port
            ):
                raise OIDCVerificationError("OIDCJWKSOriginMismatch")
            jwks = _fetch_json(jwks_uri, self.timeout_seconds, 256_000)
            rows = jwks.get("keys")
            if not isinstance(rows, list) or not rows or len(rows) > 100:
                raise OIDCVerificationError("InvalidJWKS")
            keys: dict[str, dict[str, Any]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                kid = row.get("kid")
                if (
                    isinstance(kid, str)
                    and kid
                    and len(kid) <= 256
                    and row.get("kty") == "RSA"
                    and row.get("use", "sig") == "sig"
                    and row.get("alg", "RS256") == "RS256"
                ):
                    if kid in keys:
                        raise OIDCVerificationError("DuplicateJWKSKeyId")
                    keys[kid] = row
            if not keys:
                raise OIDCVerificationError("NoSupportedSigningKeys")
            self._jwks_uri = jwks_uri
            self._keys = keys
            self._cached_until = time.monotonic() + self.cache_seconds
            return keys

    def verify(self, token: str, *, expected_nonce: str | None = None) -> VerifiedOIDCClaims:
        if not isinstance(token, str) or len(token) > 16_384:
            raise OIDCVerificationError("InvalidToken")
        pieces = token.split(".")
        if len(pieces) != 3:
            raise OIDCVerificationError("InvalidToken")
        header = _json_segment(pieces[0])
        claims = _json_segment(pieces[1])
        if header.get("alg") != "RS256" or any(
            name in header for name in ("crit", "jku", "x5u", "jwk", "x5c")
        ):
            raise OIDCVerificationError("UnsupportedTokenAlgorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid or len(kid) > 256:
            raise OIDCVerificationError("UnknownSigningKey")
        keys = self._load_keys()
        jwk = keys.get(kid)
        if jwk is None:
            keys = self._load_keys(force=True)
            jwk = keys.get(kid)
        if jwk is None:
            raise OIDCVerificationError("UnknownSigningKey")
        signature = _b64url(pieces[2], maximum=8192)
        signing_input = (pieces[0] + "." + pieces[1]).encode("ascii")
        if not _verify_rs256(signing_input, signature, jwk):
            raise OIDCVerificationError("InvalidTokenSignature")

        now = time.time()
        skew = self.clock_skew_seconds
        exp = _int_claim(claims.get("exp"))
        iat = _int_claim(claims.get("iat"))
        nbf = _int_claim(claims.get("nbf", 0))
        if exp is None or exp <= now - skew:
            raise OIDCVerificationError("TokenExpired")
        if iat is None or iat > now + skew or iat < now - 86_400:
            raise OIDCVerificationError("InvalidTokenIssuedAt")
        if nbf is None or nbf > now + skew:
            raise OIDCVerificationError("TokenNotYetValid")
        if exp - iat > 86_400:
            raise OIDCVerificationError("TokenLifetimeTooLong")
        if claims.get("iss") != self.issuer:
            raise OIDCVerificationError("TokenIssuerMismatch")
        aud = claims.get("aud")
        audiences = [aud] if isinstance(aud, str) else aud
        if (
            not isinstance(audiences, list)
            or self.audience not in audiences
            or any(not isinstance(item, str) for item in audiences)
        ):
            raise OIDCVerificationError("TokenAudienceMismatch")
        authorized_party = claims.get("azp")
        if authorized_party is not None and authorized_party != self.audience:
            raise OIDCVerificationError("AuthorizedPartyMismatch")
        if len(audiences) > 1 and authorized_party != self.audience:
            raise OIDCVerificationError("AuthorizedPartyMismatch")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
            raise OIDCVerificationError("InvalidTokenSubject")
        if expected_nonce is not None and claims.get("nonce") != expected_nonce:
            raise OIDCVerificationError("TokenNonceMismatch")
        raw_roles = claims.get(self.roles_claim)
        roles = [raw_roles] if isinstance(raw_roles, str) else raw_roles
        if (
            not isinstance(roles, list)
            or any(not isinstance(role, str) for role in roles)
            or self.required_role not in roles
        ):
            raise OIDCVerificationError("ReviewerRoleRequired")
        return VerifiedOIDCClaims(
            issuer=self.issuer,
            subject=subject,
            audience=self.audience,
            roles=tuple(roles),
            _verification_marker=_VERIFIED_CLAIMS_MARKER,
        )
