"""Signing-key retrieval and caching for worker token validation.

The key endpoint is derived from the pinned, tenant-scoped issuer and must be
https on an allow-listed host. The HTTP fetcher is injected (this module never
opens a connection itself). Every failure yields no key, so validation fails
closed. Cached keys are never used past their TTL.
"""

import json
import re
import threading
from urllib.parse import urlsplit

from worker_identity import RsaJwkVerifier

DEFAULT_ALLOWED_HOSTS = ("login.microsoftonline.com",)
MAX_RESPONSE_BYTES = 256 * 1024
MAX_KEYS = 32
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$")
_KID = re.compile(r"^[A-Za-z0-9_\-.]{1,128}$")


class SigningKeyError(Exception):
    pass


def derive_jwks_url(issuer, tenant_id, allowed_hosts=DEFAULT_ALLOWED_HOSTS):
    """Return the pinned https key endpoint for an Entra-style v2.0 issuer."""
    hosts = tuple(allowed_hosts)
    if not hosts or any(not isinstance(h, str) or not _HOST.match(h) for h in hosts):
        raise SigningKeyError("Allowed key hosts must be bare lowercase host names")
    try:
        parsed = urlsplit(issuer)
        host, port = parsed.hostname, parsed.port
    except (ValueError, AttributeError) as error:
        raise SigningKeyError("The issuer is not a valid https URL") from error
    if (parsed.scheme != "https" or host not in hosts or port is not None or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path != f"/{tenant_id}/v2.0"):
        raise SigningKeyError("The issuer must be https://<allowed host>/<tenant>/v2.0")
    return f"https://{host}/{tenant_id}/discovery/v2.0/keys"


class CachingJwksProvider:
    """kid -> verifier lookup backed by a TTL cache and a rate-limited refresh.

    fetcher(url) -> bytes (or raises); clock() -> epoch seconds;
    key_factory(jwk) -> object with verify(algorithm, signing_input, signature).
    """

    def __init__(self, *, url, fetcher, clock, ttl_seconds=3600, min_refresh_interval_seconds=60,
                 key_factory=RsaJwkVerifier, logger=None):
        if not isinstance(url, str) or not url.startswith("https://"):
            raise SigningKeyError("An https key endpoint is required")
        if not callable(fetcher) or not callable(clock) or not callable(key_factory):
            raise SigningKeyError("fetcher, clock and key_factory must be callable")
        if not 60 <= ttl_seconds <= 24 * 3600 or not 10 <= min_refresh_interval_seconds <= 3600:
            raise SigningKeyError("Cache TTL or refresh interval is outside the safe range")
        self._url, self._fetcher, self._clock, self._factory = url, fetcher, clock, key_factory
        self._ttl, self._interval, self._logger = ttl_seconds, min_refresh_interval_seconds, logger
        self._keys = {}
        self._loaded_at = None
        self._last_attempt = None
        self._lock = threading.Lock()

    def _note(self, event):
        if self._logger is not None:
            self._logger.warning("signing_keys event=%s", event)

    def __call__(self, kid):
        if not isinstance(kid, str) or not _KID.match(kid):
            return None
        try:
            with self._lock:
                now = self._clock()
                fresh = self._loaded_at is not None and 0 <= now - self._loaded_at < self._ttl
                if not fresh:
                    self._keys = {}
                    self._refresh(now)
                elif kid not in self._keys:
                    self._refresh(now)
                return self._keys.get(kid)
        except Exception:
            self._note("lookup_failed")
            return None

    def _refresh(self, now):
        # Failed attempts count too, so a bad endpoint or a stream of unknown kids
        # cannot trigger unbounded fetches.
        if self._last_attempt is not None and 0 <= now - self._last_attempt < self._interval:
            self._note("refresh_rate_limited")
            return
        self._last_attempt = now
        try:
            keys = self._parse(self._fetcher(self._url))
        except Exception:
            self._note("refresh_failed")
            return
        self._keys, self._loaded_at = keys, now

    def _parse(self, body):
        if not isinstance(body, (bytes, bytearray)) or not body or len(body) > MAX_RESPONSE_BYTES:
            raise SigningKeyError("Unusable key response")
        document = json.loads(bytes(body).decode("utf-8"))
        entries = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(entries, list) or not entries or len(entries) > MAX_KEYS:
            raise SigningKeyError("Unusable key response")
        keys = {}
        for jwk in entries:
            kid = jwk.get("kid") if isinstance(jwk, dict) else None
            if not isinstance(kid, str) or not _KID.match(kid) or kid in keys:
                raise SigningKeyError("Unusable key response")
            if jwk.get("kty") != "RSA" or jwk.get("use", "sig") != "sig" or jwk.get("alg", "RS256") != "RS256":
                continue
            try:
                keys[kid] = self._factory(jwk)
            except Exception:
                continue
        if not keys:
            raise SigningKeyError("No usable signing keys")
        return keys
