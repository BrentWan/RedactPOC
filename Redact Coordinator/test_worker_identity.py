import base64
import json
import unittest
from unittest import mock

from worker_identity import (
    RsaJwkVerifier, WorkerAuthenticationError, WorkerAuthPolicy, bearer_token, validate_worker_token)

TENANT = "00000000-0000-0000-0000-000000000001"
WORKER_APP = "00000000-0000-0000-0000-000000000003"
WORKER_OID = "00000000-0000-0000-0000-000000000004"
OTHER = "00000000-0000-0000-0000-000000000005"
ISSUER = f"https://login.example.invalid/{TENANT}/v2.0"
AUDIENCE = "api://fictional-coordinator"
NOW = 1_800_000_000


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeKey:
    """Accepts only signatures equal to b'good:' + signing input."""

    def verify(self, algorithm, signing_input, signature):
        return signature == b"good:" + signing_input


def make_token(claims=None, header=None, remove=(), sign=True):
    body = {"iss": ISSUER, "aud": AUDIENCE, "tid": TENANT, "appid": WORKER_APP, "oid": WORKER_OID,
            "sub": WORKER_OID, "iat": NOW - 10, "nbf": NOW - 10, "exp": NOW + 600}
    body.update(claims or {})
    for name in remove:
        body.pop(name, None)
    head = {"alg": "RS256", "kid": "key1"}
    head.update(header or {})
    signing = f"{b64(json.dumps(head).encode())}.{b64(json.dumps(body).encode())}"
    return f"{signing}.{b64(b'good:' + signing.encode() if sign else b'bad')}"


KEYS = {"key1": FakeKey()}.get


def policy(**overrides):
    values = {"issuer": ISSUER, "audience": AUDIENCE, "tenant_id": TENANT,
              "allowed_workers": [(WORKER_APP, WORKER_OID)]}
    values.update(overrides)
    return WorkerAuthPolicy.create(**values)


class WorkerIdentityTests(unittest.TestCase):
    def assertRejected(self, token, **overrides):
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(token, policy(**overrides), KEYS, NOW)

    def test_valid_token_yields_verified_identity_only(self):
        worker = validate_worker_token(make_token(), policy(), KEYS, NOW)
        self.assertEqual((worker.application_id, worker.object_id, worker.tenant_id),
                         (WORKER_APP, WORKER_OID, TENANT))
        # v2 azp and a single-element audience list are accepted.
        token = make_token({"azp": WORKER_APP, "aud": [AUDIENCE]}, remove=("appid",))
        self.assertEqual(validate_worker_token(token, policy(), KEYS, NOW).application_id, WORKER_APP)

    def test_signature_and_header_failures_are_rejected(self):
        self.assertRejected(make_token(sign=False))
        self.assertRejected(make_token(header={"kid": "unknown"}))
        self.assertRejected(make_token(header={"alg": "none"}))
        self.assertRejected(make_token(header={"alg": "HS256"}))
        self.assertRejected(make_token(header={"jku": "https://invalid.example"}))
        self.assertRejected(make_token(header={"kid": "../key"}))
        # A claim tampered after signing invalidates the signature.
        head, _, sig = make_token().split(".")
        forged = b64(json.dumps({"iss": ISSUER, "aud": AUDIENCE, "tid": TENANT, "appid": OTHER,
                                 "oid": OTHER, "sub": OTHER, "iat": NOW, "exp": NOW + 60}).encode())
        self.assertRejected(f"{head}.{forged}.{sig}")

    def test_key_set_errors_fail_closed(self):
        def failing(_):
            raise RuntimeError("fictional outage")
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(make_token(), policy(), failing, NOW)

    def test_claim_binding_is_enforced(self):
        for claims in ({"iss": "https://other.invalid/x"}, {"aud": "api://other"}, {"aud": [AUDIENCE, "x"]},
                       {"tid": OTHER}, {"appid": OTHER}, {"oid": OTHER}, {"scp": "access"}):
            with self.subTest(claims=claims):
                self.assertRejected(make_token(claims))
        for name in ("iss", "aud", "tid", "oid", "exp", "iat", "sub"):
            with self.subTest(missing=name):
                self.assertRejected(make_token(remove=(name,)))
        self.assertRejected(make_token({"azp": OTHER}))  # appid/azp disagree
        self.assertRejected(make_token(remove=("appid",)))

    def test_app_and_object_must_match_the_same_allowlist_entry(self):
        both = policy(allowed_workers=[(WORKER_APP, OTHER), (OTHER, WORKER_OID)])
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(make_token(), both, KEYS, NOW)

    def test_lifetime_checks(self):
        self.assertRejected(make_token({"exp": NOW}))
        self.assertRejected(make_token({"exp": NOW - 1}))
        self.assertRejected(make_token({"nbf": NOW + 500}))
        self.assertRejected(make_token({"iat": NOW + 500}))
        self.assertRejected(make_token({"exp": NOW + 10 * 24 * 3600}))
        self.assertRejected(make_token({"exp": "soon"}))
        self.assertRejected(make_token({"exp": True}))
        validate_worker_token(make_token({"nbf": NOW + 60}), policy(), KEYS, NOW)  # within skew

    def test_required_role(self):
        required = policy(required_role="Fictional.Admit")
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(make_token(), required, KEYS, NOW)
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(make_token({"roles": ["Other"]}), required, KEYS, NOW)
        validate_worker_token(make_token({"roles": ["Fictional.Admit"]}), required, KEYS, NOW)

    def test_malformed_tokens_and_headers(self):
        for token in (None, "", "a.b", "a.b.c.d", "!!.!!.!!", "x" * 20000, 7):
            with self.subTest(token=str(token)[:10]):
                self.assertRejected(token)
        duplicate = f'{b64(b"{}")}.{b64(b"{}")}'
        self.assertRejected(duplicate + ".")
        for value in (None, "", "Basic abc", "Bearer", "Bearer a b", "bearer"):
            with self.subTest(value=value), self.assertRaises(WorkerAuthenticationError):
                bearer_token(value)
        self.assertEqual(bearer_token("Bearer abc.def.ghi"), "abc.def.ghi")

    def test_policy_requires_explicit_valid_configuration(self):
        for overrides in ({"tenant_id": "bad"}, {"issuer": "http://x/" + TENANT}, {"issuer": ISSUER.replace(TENANT, OTHER)},
                          {"audience": ""}, {"allowed_workers": []}, {"allowed_workers": [(WORKER_APP,)]},
                          {"allowed_workers": [(WORKER_APP, "00000000-0000-0000-0000-000000000000")]},
                          {"allowed_workers": "fictional"}, {"required_role": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                policy(**overrides)
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(make_token(), None, KEYS, NOW)

    def test_rsa_jwk_verifier_with_generated_fictional_key(self):
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding, rsa
        except ImportError:
            self.skipTest("cryptography is not installed")
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = private.public_key().public_numbers()

        def jwk(n):
            return b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))
        verifier = RsaJwkVerifier({"kty": "RSA", "n": jwk(numbers.n), "e": jwk(numbers.e)})
        unsigned = make_token(sign=False).rsplit(".", 1)[0]
        signature = private.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
        token = f"{unsigned}.{b64(signature)}"
        keys = {"key1": verifier}.get
        self.assertEqual(validate_worker_token(token, policy(), keys, NOW).object_id, WORKER_OID)
        with self.assertRaises(WorkerAuthenticationError):
            validate_worker_token(f"{unsigned}.{b64(signature[::-1])}", policy(), keys, NOW)
        with self.assertRaises(ValueError):
            RsaJwkVerifier({"kty": "oct"})


class AdmissionRouteTests(unittest.TestCase):
    def setUp(self):
        try:
            import function_app
            import azure.functions as func
        except ImportError:
            self.skipTest("azure-functions is not installed")
        self.function_app, self.func = function_app, func

    def call(self, headers):
        request = self.func.HttpRequest(method="POST", url="/api/admissions", headers=headers, body=b"{}")
        return self.function_app.admissions(request).status_code

    def test_route_fails_closed_unless_authentication_is_configured(self):
        valid = {"authorization": "Bearer " + make_token({"jti": "route-1"})}
        self.assertEqual(self.call(valid), 503)
        from replay_guard import ReplayGuard
        configured = {"policy": policy(), "key_set": KEYS, "replay_guard": ReplayGuard(lambda: NOW)}
        with mock.patch.object(self.function_app, "ADMISSION_AUTHENTICATION", configured), \
                mock.patch.object(self.function_app.time, "time", return_value=NOW):
            self.assertEqual(self.call({}), 401)
            self.assertEqual(self.call({"x-ms-client-principal": "fictional", "x-worker-id": "w1"}), 401)
            self.assertEqual(self.call({"authorization": "Bearer " + make_token(sign=False)}), 401)
            self.assertEqual(self.call(valid), 503)  # authenticated, but admission is not connected
            self.assertEqual(self.call(valid), 401)  # replayed
        with mock.patch.object(self.function_app, "ADMISSION_AUTHENTICATION", {"policy": None}):
            self.assertEqual(self.call(valid), 401)


if __name__ == "__main__":
    unittest.main()
