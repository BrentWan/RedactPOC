import json
import unittest
from unittest import mock

from admission_settings import load_admission_settings
from test_admission_hardening import APP, HOST, ISSUER, OID, ROLE, TENANT, Fetcher, jwks
from test_worker_identity import NOW, FakeKey, make_token

SETTINGS = {"tenant_id": TENANT, "issuer": ISSUER, "audience": "api://fictional-coordinator",
            "required_role": ROLE, "key_hosts": [HOST],
            "allowed_workers": [{"application_id": APP, "object_id": OID}]}


def token(**extra):
    return make_token({"jti": "jti-1", "roles": [ROLE], "iss": ISSUER, "tid": TENANT, "appid": APP,
                       "oid": OID, "sub": OID, **extra})


class SettingsWithFakeKeys:
    """Real validated settings, but with a fake signature verifier so no RSA keys are needed."""

    def __init__(self, settings):
        self._settings, self.jwks_url = settings, settings.jwks_url

    def build(self, **kwargs):
        return self._settings.build(key_factory=lambda jwk: FakeKey(), **kwargs)


class AdmissionRouteWiringTests(unittest.TestCase):
    def setUp(self):
        try:
            import azure.functions as func
            import function_app
        except ImportError:
            self.skipTest("azure-functions is not installed")
        self.function_app, self.func = function_app, func
        self.fetcher = Fetcher(jwks("key1"))
        self.fetchers_built = []
        self.addCleanup(self.function_app._loaded.update, done=False, configuration=None)
        self.function_app._loaded.update(done=False, configuration=None)

    def call(self, env, headers, loader=None):
        def make_fetcher(hosts):
            self.fetchers_built.append(hosts)
            return self.fetcher

        def real_loader(environ=None):
            settings = load_admission_settings(env)
            return None if settings is None else SettingsWithFakeKeys(settings)

        request = self.func.HttpRequest(method="POST", url="/api/admissions", headers=headers, body=b"{}")
        with mock.patch.object(self.function_app, "load_admission_settings", loader or real_loader), \
                mock.patch.object(self.function_app, "make_https_fetcher", make_fetcher), \
                mock.patch.object(self.function_app.time, "time", return_value=NOW):
            return self.function_app.admissions(request).status_code

    def bearer(self, **extra):
        return {"authorization": "Bearer " + token(**extra)}

    def test_absent_settings_keep_route_disabled(self):
        self.assertEqual(self.call({}, self.bearer()), 503)
        self.assertEqual(self.fetchers_built, [])

    def test_invalid_partial_or_failing_settings_keep_route_disabled(self):
        bad_envs = ({"ADMISSION_AUTHENTICATION_JSON": json.dumps({**SETTINGS, "audience": "<REPLACE_ME>"})},
                    {"ADMISSION_AUTHENTICATION_JSON": "{not json"},
                    {"ADMISSION_TENANT_ID": TENANT})
        for env in bad_envs:
            with self.subTest(env=env):
                self.function_app._loaded.update(done=False, configuration=None)
                self.assertEqual(self.call(env, self.bearer()), 503)
        self.function_app._loaded.update(done=False, configuration=None)

        def exploding(environ=None):
            raise RuntimeError("fictional loader failure")

        self.assertEqual(self.call({}, self.bearer(), loader=exploding), 503)
        self.assertEqual(self.fetchers_built, [])

    def test_valid_settings_authenticate_but_admission_stays_unavailable(self):
        env = {"ADMISSION_AUTHENTICATION_JSON": json.dumps(SETTINGS)}
        self.assertEqual(self.call(env, {}), 401)
        self.assertEqual(self.call(env, {"x-ms-client-principal": "fictional"}), 401)
        self.assertEqual(self.call(env, self.bearer(roles=[])), 401)
        self.assertEqual(self.call(env, {"authorization": "Bearer " + make_token(sign=False)}), 401)
        self.assertEqual(self.call(env, self.bearer()), 503)  # valid, admission storage not connected
        self.assertEqual(self.call(env, self.bearer()), 401)  # replay
        self.assertEqual(self.fetchers_built, [(HOST,)])  # fetcher is pinned to the issuer host only

    def test_unreachable_key_endpoint_rejects(self):
        self.fetcher = Fetcher(OSError("fictional outage"))
        env = {"ADMISSION_AUTHENTICATION_JSON": json.dumps(SETTINGS)}
        self.assertEqual(self.call(env, self.bearer(jti="j-outage")), 401)


if __name__ == "__main__":
    unittest.main()
