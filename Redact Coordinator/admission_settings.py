"""Validated loader for the ADMISSION_AUTHENTICATION configuration.

Builds the policy, signing-key provider and replay guard from environment
values or JSON, rejecting missing, placeholder and unsafe settings. Nothing
here enables the admission route; function_app.py stays disabled until
configuration is deliberately wired after independent validation.
"""

import json
import os
import re
import uuid

from replay_guard import ReplayGuard
from signing_keys import DEFAULT_ALLOWED_HOSTS, CachingJwksProvider, SigningKeyError, derive_jwks_url
from worker_identity import WorkerAuthPolicy

JSON_VARIABLE = "ADMISSION_AUTHENTICATION_JSON"
MAX_JSON_BYTES = 32 * 1024
MAX_WORKERS = 100
_KEYS = {"tenant_id", "issuer", "audience", "allowed_workers", "required_role", "key_hosts",
         "key_cache_ttl_seconds", "key_refresh_interval_seconds", "replay_max_entries", "token_id_claim"}
_PLACEHOLDER = re.compile(r"[<>{}\[\]$%]|changeme|replace|placeholder|todo|your[_\-]|xxxx|tbd|\bnone\b|\bnull\b",
                          re.IGNORECASE)


class AdmissionSettingsError(Exception):
    """Invalid configuration; messages name the setting, never its value."""


def _text(settings, name):
    value = settings.get(name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise AdmissionSettingsError(f"{name} is required")
    if _PLACEHOLDER.search(value) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise AdmissionSettingsError(f"{name} looks like a placeholder or is unsafe")
    return value


def _integer(settings, name, default, low, high):
    value = settings.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise AdmissionSettingsError(f"{name} must be an integer from {low} to {high}")
    return value


def _workers(value):
    if isinstance(value, str):
        pieces = [p for p in value.split(",")]
        value = []
        for piece in pieces:
            pair = piece.strip().split(":")
            if len(pair) != 2:
                raise AdmissionSettingsError("allowed_workers entries must be application:object")
            value.append({"application_id": pair[0], "object_id": pair[1]})
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_WORKERS:
        raise AdmissionSettingsError(f"allowed_workers needs 1 to {MAX_WORKERS} entries")
    pairs = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"application_id", "object_id"}:
            raise AdmissionSettingsError("allowed_workers entries must name application_id and object_id")
        pairs.append((entry["application_id"], entry["object_id"]))
    if len(set(pairs)) != len(pairs):
        raise AdmissionSettingsError("allowed_workers contains duplicates")
    return pairs


class AdmissionAuthenticationSettings:
    def __init__(self, policy, jwks_url, key_cache_ttl_seconds, key_refresh_interval_seconds,
                 replay_max_entries):
        self.policy = policy
        self.jwks_url = jwks_url
        self.key_cache_ttl_seconds = key_cache_ttl_seconds
        self.key_refresh_interval_seconds = key_refresh_interval_seconds
        self.replay_max_entries = replay_max_entries

    def build(self, *, fetcher, clock, logger=None, key_factory=None):
        """Return the ADMISSION_AUTHENTICATION dict; fetcher and clock are injected."""
        extra = {} if key_factory is None else {"key_factory": key_factory}
        return {"policy": self.policy,
                "key_set": CachingJwksProvider(
                    url=self.jwks_url, fetcher=fetcher, clock=clock, ttl_seconds=self.key_cache_ttl_seconds,
                    min_refresh_interval_seconds=self.key_refresh_interval_seconds, logger=logger, **extra),
                "replay_guard": ReplayGuard(clock, self.replay_max_entries)}


def parse_admission_settings(settings):
    if not isinstance(settings, dict):
        raise AdmissionSettingsError("Admission settings must be an object")
    unknown = set(settings) - _KEYS
    if unknown:
        raise AdmissionSettingsError("Unknown admission setting")
    tenant, issuer = _text(settings, "tenant_id"), _text(settings, "issuer")
    audience, role = _text(settings, "audience"), _text(settings, "required_role")
    if audience == "*" or audience.startswith("http://") or any(c.isspace() for c in audience + role):
        raise AdmissionSettingsError("audience or required_role is unsafe")
    hosts = settings.get("key_hosts", list(DEFAULT_ALLOWED_HOSTS))
    if not isinstance(hosts, list) or not hosts:
        raise AdmissionSettingsError("key_hosts must be a non-empty list")
    ttl = _integer(settings, "key_cache_ttl_seconds", 3600, 60, 24 * 3600)
    interval = _integer(settings, "key_refresh_interval_seconds", 60, 10, 3600)
    replay = _integer(settings, "replay_max_entries", 10_000, 1, 1_000_000)
    try:
        url = derive_jwks_url(issuer, tenant, hosts)
        policy = WorkerAuthPolicy.create(issuer=issuer, audience=audience, tenant_id=tenant,
                                         allowed_workers=_workers(settings.get("allowed_workers")),
                                         required_role=role,
                                         token_id_claim=settings.get("token_id_claim", "jti"))
    except (SigningKeyError, ValueError) as error:
        raise AdmissionSettingsError("Admission identity settings are invalid") from error
    for guid in (policy.tenant_id, *(v for pair in policy.allowed_workers for v in pair)):
        if uuid.UUID(guid).int < 16:  # all-but-trivial identifiers are placeholders
            raise AdmissionSettingsError("An identity setting looks like a placeholder")
    return AdmissionAuthenticationSettings(policy, url, ttl, interval, replay)


def load_admission_settings(environ=None):
    """Load from ADMISSION_AUTHENTICATION_JSON, or ADMISSION_* variables; absent means disabled."""
    environ = os.environ if environ is None else environ
    raw = environ.get(JSON_VARIABLE)
    if raw is not None:
        if not isinstance(raw, str) or not raw.strip() or len(raw.encode("utf-8")) > MAX_JSON_BYTES:
            raise AdmissionSettingsError("The admission settings JSON is missing or too large")
        try:
            settings = json.loads(raw)
        except ValueError as error:
            raise AdmissionSettingsError("The admission settings JSON is invalid") from error
        return parse_admission_settings(settings)
    names = {"ADMISSION_TENANT_ID": "tenant_id", "ADMISSION_ISSUER": "issuer",
             "ADMISSION_AUDIENCE": "audience", "ADMISSION_REQUIRED_ROLE": "required_role",
             "ADMISSION_ALLOWED_WORKERS": "allowed_workers", "ADMISSION_KEY_HOSTS": "key_hosts",
             "ADMISSION_TOKEN_ID_CLAIM": "token_id_claim"}
    settings = {name: environ[var] for var, name in names.items() if var in environ}
    if not settings:
        return None
    if "key_hosts" in settings:
        settings["key_hosts"] = [h.strip() for h in settings["key_hosts"].split(",")]
    for var, name in (("ADMISSION_KEY_CACHE_TTL_SECONDS", "key_cache_ttl_seconds"),
                      ("ADMISSION_KEY_REFRESH_INTERVAL_SECONDS", "key_refresh_interval_seconds"),
                      ("ADMISSION_REPLAY_MAX_ENTRIES", "replay_max_entries")):
        if var in environ:
            if not re.fullmatch(r"[0-9]{1,8}", environ[var]):
                raise AdmissionSettingsError(f"{name} must be an integer")
            settings[name] = int(environ[var])
    return parse_admission_settings(settings)
