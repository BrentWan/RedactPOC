"""Offline validation of signed Entra-style access tokens for worker admission.

Only a verified signature plus issuer, audience, tenant, lifetime, application
and object-identity checks produce an identity. Raw headers, worker IDs and
unverified claims are never trusted. Key retrieval is injected; nothing here
performs network access, and the admission route remains disabled by default.
"""

import base64
import binascii
import json
import re
import uuid
from dataclasses import dataclass, field

MAX_TOKEN_BYTES = 16 * 1024
MAX_CLOCK_SKEW_SECONDS = 120
MAX_LIFETIME_SECONDS = 24 * 60 * 60
ALLOWED_ALGORITHMS = ("RS256",)
TOKEN_ID_CLAIMS = ("jti", "uti")
_KID = re.compile(r"^[A-Za-z0-9_\-.]{1,128}$")


class WorkerAuthenticationError(Exception):
    """Authentication failed; the message never includes token contents."""


@dataclass(frozen=True)
class AuthenticatedWorker:
    application_id: str
    object_id: str
    tenant_id: str
    expires_at: int
    token_id: str = None
    claims: dict = field(default=None, compare=False, repr=False)  # claims of a verified token only


def _guid(value, label):
    if not isinstance(value, str):
        raise ValueError(f"A canonical nonzero {label} is required")
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise ValueError(f"A canonical nonzero {label} is required") from error
    if not parsed.int or str(parsed) != value:
        raise ValueError(f"A canonical nonzero {label} is required")
    return value


@dataclass(frozen=True)
class WorkerAuthPolicy:
    issuer: str
    audience: str
    tenant_id: str
    allowed_workers: frozenset  # of (application_id, object_id) pairs
    required_role: str = None
    # Entra v2 application tokens carry "uti" (unique token identifier), not "jti".
    token_id_claim: str = "jti"

    @classmethod
    def create(cls, *, issuer, audience, tenant_id, allowed_workers, required_role=None,
               token_id_claim="jti"):
        if token_id_claim not in TOKEN_ID_CLAIMS:
            raise ValueError("The token identifier claim must be jti or uti")
        if not isinstance(issuer, str) or not issuer.startswith("https://") or issuer != issuer.strip():
            raise ValueError("An explicit https issuer is required")
        _guid(tenant_id, "tenant identity")
        if tenant_id not in issuer.split("/")[3:]:
            raise ValueError("The issuer must be scoped to the tenant")
        if not isinstance(audience, str) or not audience:
            raise ValueError("An explicit audience is required")
        if isinstance(allowed_workers, (str, bytes)) or not allowed_workers:
            raise ValueError("At least one allowed worker is required")
        pairs = set()
        for entry in allowed_workers:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise ValueError("Allowed workers must be (application id, object id) pairs")
            pairs.add((_guid(entry[0], "application identity"), _guid(entry[1], "object identity")))
        if required_role is not None and (not isinstance(required_role, str) or not required_role):
            raise ValueError("The required role must be a non-empty string")
        return cls(issuer, audience, tenant_id, frozenset(pairs), required_role, token_id_claim)


def _b64(segment):
    if not isinstance(segment, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", segment):
        raise WorkerAuthenticationError("Malformed token")
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError) as error:
        raise WorkerAuthenticationError("Malformed token") from error


def _json_object(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    def reject(_):
        raise ValueError("constant")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise WorkerAuthenticationError("Malformed token") from error
    if not isinstance(value, dict):
        raise WorkerAuthenticationError("Malformed token")
    return value


def _number(claims, name):
    value = claims.get(name)
    if type(value) not in (int, float) or isinstance(value, bool) or value != value or value in (
            float("inf"), float("-inf")):
        raise WorkerAuthenticationError("Invalid token")
    return value


def bearer_token(authorization_header):
    """Extract a bearer token from an Authorization header value; no validation."""
    if not isinstance(authorization_header, str):
        raise WorkerAuthenticationError("Authentication required")
    parts = authorization_header.split(" ")
    if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1]:
        raise WorkerAuthenticationError("Authentication required")
    return parts[1]


def validate_worker_token(token, policy, key_set, now):
    """Return an AuthenticatedWorker or raise WorkerAuthenticationError.

    key_set: callable kid -> object with verify(algorithm, signing_input, signature) -> bool,
    or None when unknown. now: injected epoch seconds.
    """
    if not isinstance(policy, WorkerAuthPolicy):
        raise WorkerAuthenticationError("Authentication is not configured")
    if not isinstance(token, str) or not token or len(token.encode("utf-8", "ignore")) > MAX_TOKEN_BYTES:
        raise WorkerAuthenticationError("Malformed token")
    segments = token.split(".")
    if len(segments) != 3:
        raise WorkerAuthenticationError("Malformed token")
    header = _json_object(_b64(segments[0]))
    claims = _json_object(_b64(segments[1]))
    signature = _b64(segments[2])

    algorithm = header.get("alg")
    key_id = header.get("kid")
    if algorithm not in ALLOWED_ALGORITHMS or "crit" in header or "jku" in header or "x5u" in header \
            or "jwk" in header:
        raise WorkerAuthenticationError("Invalid token")
    if not isinstance(key_id, str) or not _KID.match(key_id):
        raise WorkerAuthenticationError("Invalid token")
    try:
        key = key_set(key_id)
        verified = key is not None and key.verify(algorithm, f"{segments[0]}.{segments[1]}".encode("ascii"),
                                                  signature) is True
    except Exception as error:
        raise WorkerAuthenticationError("Invalid token") from error
    if not verified:
        raise WorkerAuthenticationError("Invalid token")

    # Claims are consulted only after the signature has verified.
    if claims.get("iss") != policy.issuer or claims.get("tid") != policy.tenant_id:
        raise WorkerAuthenticationError("Invalid token")
    audience = claims.get("aud")
    if audience != policy.audience and not (isinstance(audience, list) and policy.audience in audience
                                            and len(audience) == 1):
        raise WorkerAuthenticationError("Invalid token")
    if type(now) not in (int, float):
        raise WorkerAuthenticationError("Invalid token")
    expires = _number(claims, "exp")
    issued = _number(claims, "iat")
    not_before = _number(claims, "nbf") if "nbf" in claims else issued
    if now >= expires:
        raise WorkerAuthenticationError("Token expired")
    if now < not_before - MAX_CLOCK_SKEW_SECONDS or now < issued - MAX_CLOCK_SKEW_SECONDS:
        raise WorkerAuthenticationError("Invalid token")
    if expires <= issued or expires - issued > MAX_LIFETIME_SECONDS:
        raise WorkerAuthenticationError("Invalid token")

    # v1 tokens use appid; v2 tokens use azp. If both exist they must agree.
    applications = {claims[name] for name in ("appid", "azp") if name in claims}
    if len(applications) != 1:
        raise WorkerAuthenticationError("Invalid token")
    application_id = applications.pop()
    object_id = claims.get("oid")
    if not isinstance(application_id, str) or not isinstance(object_id, str):
        raise WorkerAuthenticationError("Invalid token")
    if (application_id, object_id) not in policy.allowed_workers:
        raise WorkerAuthenticationError("Worker is not permitted")
    # Delegated (user) tokens carry scp; require an application token.
    if "scp" in claims or claims.get("sub") is None:
        raise WorkerAuthenticationError("Invalid token")
    if policy.required_role is not None:
        roles = claims.get("roles")
        if not isinstance(roles, list) or policy.required_role not in roles:
            raise WorkerAuthenticationError("Worker is not permitted")
    # A missing identifier is allowed here but the replay guard rejects it (fail closed).
    token_id = claims.get(policy.token_id_claim)
    if token_id is not None and (not isinstance(token_id, str) or not _KID.match(token_id)):
        raise WorkerAuthenticationError("Invalid token")
    return AuthenticatedWorker(application_id, object_id, policy.tenant_id, int(expires), token_id,
                               dict(claims))


class RsaJwkVerifier:
    """RS256 verification from a JWK using the optional cryptography package."""

    def __init__(self, jwk):
        if not isinstance(jwk, dict) or jwk.get("kty") != "RSA" or jwk.get("use", "sig") != "sig":
            raise ValueError("A signing RSA JWK is required")
        from cryptography.hazmat.primitives.asymmetric import rsa
        numbers = rsa.RSAPublicNumbers(int.from_bytes(_b64(jwk["e"]), "big"), int.from_bytes(_b64(jwk["n"]), "big"))
        self._key = numbers.public_key()
        if self._key.key_size < 2048:
            raise ValueError("RSA keys must be at least 2048 bits")

    def verify(self, algorithm, signing_input, signature):
        if algorithm != "RS256":
            return False
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        try:
            self._key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            return False
        return True
