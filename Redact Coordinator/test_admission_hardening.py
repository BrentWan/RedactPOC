import json
import logging
import unittest

from admission_identity import authenticate_admission_request
from admission_settings import AdmissionSettingsError, load_admission_settings
from replay_guard import ReplayGuard
from signing_keys import CachingJwksProvider, SigningKeyError, derive_jwks_url
from test_worker_identity import NOW, FakeKey, make_token
from worker_identity import WorkerAuthPolicy, WorkerAuthenticationError

TENANT = "3f2a9c1e-7b44-4d0a-9e15-6c8d2f1b0a73"
APP = "9e8d7c6b-5a49-4b38-8c27-1d0e9f8a7b65"
OID = "a1b2c3d4-1111-4222-8333-444455556666"
HOST = "login.example.invalid"
ISSUER = f"https://{HOST}/{TENANT}/v2.0"
URL = f"https://{HOST}/{TENANT}/discovery/v2.0/keys"
ROLE = "Worker.Admit"


def jwks(*kids):
    return json.dumps({"keys": [{"kty": "RSA", "use": "sig", "kid": k, "n": "AQAB", "e": "AQAB"}
                                for k in kids]}).encode()


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class Fetcher:
    def __init__(self, *bodies):
        self.bodies, self.urls = list(bodies), []

    def __call__(self, url):
        self.urls.append(url)
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        if isinstance(body, Exception):
            raise body
        return body


def provider(fetcher, clock, **kwargs):
    return CachingJwksProvider(url=URL, fetcher=fetcher, clock=clock, key_factory=lambda jwk: FakeKey(),
                               **kwargs)


class SigningKeyTests(unittest.TestCase):
    def test_endpoint_is_derived_from_pinned_issuer_over_https_only(self):
        self.assertEqual(derive_jwks_url(ISSUER, TENANT, [HOST]), URL)
        for issuer in (f"http://{HOST}/{TENANT}/v2.0", f"https://other.invalid/{TENANT}/v2.0",
                       f"https://{HOST}:8443/{TENANT}/v2.0", f"https://u@{HOST}/{TENANT}/v2.0",
                       f"https://{HOST}/{TENANT}/v2.0?x=1", f"https://{HOST}/other/v2.0"):
            with self.subTest(issuer=issuer), self.assertRaises(SigningKeyError):
                derive_jwks_url(issuer, TENANT, [HOST])
        with self.assertRaises(SigningKeyError):
            CachingJwksProvider(url="http://x.invalid/k", fetcher=Fetcher(b""), clock=Clock())

    def test_cache_hits_and_expires_after_ttl(self):
        clock, fetcher = Clock(), Fetcher(jwks("k1"))
        keys = provider(fetcher, clock, ttl_seconds=600)
        self.assertIsNotNone(keys("k1"))
        self.assertIsNotNone(keys("k1"))
        self.assertEqual(fetcher.urls, [URL])
        clock.now += 601
        self.assertIsNotNone(keys("k1"))
        self.assertEqual(len(fetcher.urls), 2)

    def test_unknown_kid_refresh_is_rate_limited(self):
        clock, fetcher = Clock(), Fetcher(jwks("k1"), jwks("k1", "k2"))
        keys = provider(fetcher, clock, min_refresh_interval_seconds=60)
        self.assertIsNotNone(keys("k1"))
        self.assertIsNone(keys("k2"))  # inside the interval: no refetch
        self.assertEqual(len(fetcher.urls), 1)
        clock.now += 61
        self.assertIsNotNone(keys("k2"))
        for _ in range(5):
            self.assertIsNone(keys("unknown"))
        self.assertEqual(len(fetcher.urls), 2)

    def test_failures_fail_closed_and_stale_keys_are_not_served(self):
        clock = Clock()
        for body in (RuntimeError("down"), b"", b"not json", b'{"keys": []}', jwks("a", "a"),
                     b"x" * (300 * 1024), json.dumps({"keys": [{"kty": "oct", "kid": "k1"}]}).encode()):
            with self.subTest(body=str(body)[:20]):
                self.assertIsNone(provider(Fetcher(body), clock)("k1"))
        fetcher = Fetcher(jwks("k1"), RuntimeError("down"))
        keys = provider(fetcher, clock, ttl_seconds=600, min_refresh_interval_seconds=60)
        self.assertIsNotNone(keys("k1"))
        clock.now += 601
        self.assertIsNone(keys("k1"))
        self.assertIsNone(provider(Fetcher(jwks("k1")), clock)("../bad"))


def admission_config(clock, fetcher=None, **extra):
    settings = load_admission_settings({"ADMISSION_AUTHENTICATION_JSON": json.dumps({
        "tenant_id": TENANT, "issuer": ISSUER, "audience": "api://fictional-coordinator",
        "required_role": ROLE, "key_hosts": [HOST],
        "allowed_workers": [{"application_id": APP, "object_id": OID}], **extra})})
    return settings.build(fetcher=fetcher or Fetcher(jwks("key1")), clock=clock,
                          key_factory=lambda jwk: FakeKey())


class SettingsTests(unittest.TestCase):
    def valid(self, **overrides):
        values = {"tenant_id": TENANT, "issuer": ISSUER, "audience": "api://fictional-coordinator",
                  "required_role": ROLE, "key_hosts": [HOST],
                  "allowed_workers": [{"application_id": APP, "object_id": OID}]}
        values.update(overrides)
        return {"ADMISSION_AUTHENTICATION_JSON": json.dumps(values)}

    def test_valid_json_and_env_variables_load(self):
        settings = load_admission_settings(self.valid())
        self.assertEqual(settings.jwks_url, URL)
        self.assertEqual(settings.policy.required_role, ROLE)
        env = load_admission_settings({
            "ADMISSION_TENANT_ID": TENANT, "ADMISSION_ISSUER": ISSUER, "ADMISSION_AUDIENCE": "api://x-fictional",
            "ADMISSION_REQUIRED_ROLE": ROLE, "ADMISSION_ALLOWED_WORKERS": f"{APP}:{OID}",
            "ADMISSION_KEY_HOSTS": HOST, "ADMISSION_KEY_CACHE_TTL_SECONDS": "300"})
        self.assertEqual(env.key_cache_ttl_seconds, 300)
        self.assertIsNone(load_admission_settings({}))  # unset means disabled

    def test_missing_placeholder_and_unsafe_values_are_rejected(self):
        other = "00000000-0000-0000-0000-000000000009"
        bad = [{"tenant_id": "<tenant-id>"}, {"audience": "<REPLACE_ME>"}, {"audience": "*"},
               {"required_role": ""}, {"required_role": "CHANGEME"}, {"issuer": f"http://{HOST}/{TENANT}/v2.0"},
               {"issuer": f"https://evil.invalid/{TENANT}/v2.0"}, {"allowed_workers": []},
               {"allowed_workers": [{"application_id": APP, "object_id": other}]},
               {"allowed_workers": [{"application_id": APP}]},
               {"allowed_workers": [{"application_id": APP, "object_id": OID}] * 2},
               {"key_cache_ttl_seconds": 5}, {"key_refresh_interval_seconds": True},
               {"replay_max_entries": 0}, {"surprise": 1}, {"tenant_id": TENANT.upper()}]
        for overrides in bad:
            with self.subTest(overrides=overrides), self.assertRaises(AdmissionSettingsError):
                load_admission_settings(self.valid(**overrides))
        for env in ({"ADMISSION_AUTHENTICATION_JSON": "{not json"}, {"ADMISSION_AUTHENTICATION_JSON": "[]"},
                    {"ADMISSION_AUTHENTICATION_JSON": " "}, {"ADMISSION_TENANT_ID": TENANT},
                    {"ADMISSION_TENANT_ID": TENANT, "ADMISSION_KEY_CACHE_TTL_SECONDS": "x"}):
            with self.subTest(env=env), self.assertRaises(AdmissionSettingsError):
                load_admission_settings(env)

    def test_error_messages_never_echo_values(self):
        with self.assertRaises(AdmissionSettingsError) as caught:
            load_admission_settings(self.valid(audience="<secret-looking-value>"))
        self.assertNotIn("secret-looking", str(caught.exception))

    def test_function_app_admission_stays_disabled_by_default(self):
        with open("function_app.py", encoding="utf-8") as source:
            self.assertIn("ADMISSION_AUTHENTICATION = None", source.read())


class ReplayAndLoggingTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.records = []
        self.logger = logging.getLogger("test.admission")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        handler = logging.Handler()
        handler.emit = lambda record: self.records.append(record.getMessage())
        self.logger.handlers[:] = [handler]

    def claims(self, **extra):
        return make_token({"jti": "jti-1", "roles": [ROLE], "iss": ISSUER, "tid": TENANT, "appid": APP,
                           "oid": OID, "sub": OID, **extra})

    def authenticate(self, token, config):
        return authenticate_admission_request(f"Bearer {token}", config, self.clock, self.logger)

    def test_valid_token_is_accepted_once_then_replay_rejected(self):
        config = admission_config(self.clock)
        token = self.claims()
        worker = self.authenticate(token, config)
        self.assertEqual((worker.application_id, worker.object_id), (APP, OID))
        self.assertEqual(worker.claims["roles"], [ROLE])
        with self.assertRaisesRegex(WorkerAuthenticationError, "Authentication failed"):
            self.authenticate(token, config)
        self.assertEqual(json.loads(self.records[-1])["reason"], "replay")
        self.authenticate(self.claims(jti="jti-2"), config)

    def test_token_without_jti_and_bad_tokens_are_rejected_and_not_logged(self):
        config = admission_config(self.clock)
        no_jti = make_token({"roles": [ROLE], "iss": ISSUER, "tid": TENANT, "appid": APP, "oid": OID})
        bad_sig = make_token({"jti": "j9", "roles": [ROLE], "iss": ISSUER, "tid": TENANT, "appid": APP,
                              "oid": OID}, sign=False)
        for token in (no_jti, bad_sig, "garbage"):
            with self.assertRaises(WorkerAuthenticationError):
                self.authenticate(token, config)
        with self.assertRaises(WorkerAuthenticationError):
            authenticate_admission_request(None, config, self.clock, self.logger)
        joined = "\n".join(self.records)
        for token in (no_jti, bad_sig, "garbage"):
            self.assertNotIn(token, joined)
            self.assertNotIn(token.split(".")[-1], joined)
        for line in self.records:
            self.assertLessEqual(set(json.loads(line)), {"event", "outcome", "reason", "application_id",
                                                       "object_id"})

    def test_guard_expires_entries_and_fails_closed_when_full(self):
        guard = ReplayGuard(self.clock, max_entries=1)
        config = admission_config(self.clock)
        first = self.authenticate(self.claims(), config)
        guard.check_and_record(first)
        second = self.authenticate(self.claims(jti="jti-2"), config)
        with self.assertRaises(WorkerAuthenticationError):
            guard.check_and_record(second)
        self.clock.now = first.expires_at + 1000
        guard.check_and_record(second)

    def test_configured_uti_claim_is_the_replay_key_and_missing_claim_fails_closed(self):
        config = admission_config(self.clock, token_id_claim="uti")
        token = self.claims(jti=None, uti="uti-1")
        self.assertEqual(self.authenticate(token, config).token_id, "uti-1")
        with self.assertRaisesRegex(WorkerAuthenticationError, "Authentication failed"):
            self.authenticate(token, config)
        self.assertEqual(json.loads(self.records[-1])["reason"], "replay")
        self.authenticate(self.claims(jti=None, uti="uti-2"), config)
        for token in (self.claims(jti="jti-9"), self.claims(jti="jti-9", uti=5)):  # jti is ignored under uti
            with self.assertRaises(WorkerAuthenticationError):
                self.authenticate(token, config)
        with self.assertRaises(WorkerAuthenticationError):  # default config still needs jti
            self.authenticate(self.claims(jti=None, uti="uti-3"), admission_config(self.clock))

    def test_token_id_claim_setting_is_restricted_to_jti_or_uti(self):
        env = {"ADMISSION_TENANT_ID": TENANT, "ADMISSION_ISSUER": ISSUER, "ADMISSION_AUDIENCE": "api://x-fictional",
               "ADMISSION_REQUIRED_ROLE": ROLE, "ADMISSION_ALLOWED_WORKERS": f"{APP}:{OID}",
               "ADMISSION_KEY_HOSTS": HOST}
        self.assertEqual(load_admission_settings({**env, "ADMISSION_TOKEN_ID_CLAIM": "uti"}).policy.token_id_claim,
                         "uti")
        self.assertEqual(load_admission_settings(env).policy.token_id_claim, "jti")
        for value in ("sub", "", "UTI"):
            with self.subTest(value=value), self.assertRaises(AdmissionSettingsError):
                load_admission_settings({**env, "ADMISSION_TOKEN_ID_CLAIM": value})

    def test_policy_token_id_claim_is_validated(self):
        self.assertEqual(WorkerAuthPolicy.create(**self.policy_args()).token_id_claim, "jti")
        self.assertEqual(WorkerAuthPolicy.create(**self.policy_args(), token_id_claim="uti").token_id_claim, "uti")
        for claim in ("sub", "", None, "JTI"):
            with self.subTest(claim=claim), self.assertRaises(ValueError):
                WorkerAuthPolicy.create(**self.policy_args(), token_id_claim=claim)

    def policy_args(self):
        return {"issuer": ISSUER, "audience": "api://fictional-coordinator", "tenant_id": TENANT,
                "allowed_workers": [(APP, OID)]}

    def test_unexpected_internal_errors_fail_closed(self):
        config = admission_config(self.clock)
        config["replay_guard"] = object()
        with self.assertRaisesRegex(WorkerAuthenticationError, "Authentication failed"):
            self.authenticate(self.claims(), config)
        self.assertEqual(json.loads(self.records[-1])["reason"], "internal_error")
        with self.assertRaises(WorkerAuthenticationError):
            self.authenticate(self.claims(), {})

    def test_unreachable_key_endpoint_rejects(self):
        config = admission_config(self.clock, Fetcher(RuntimeError("down")))
        with self.assertRaises(WorkerAuthenticationError):
            self.authenticate(self.claims(), config)


if __name__ == "__main__":
    unittest.main()
