import unittest

from enterprise_workload_policy import EnterpriseWorkloadPolicy, EnterpriseWorkloadPolicyError


TENANT = "00000000-0000-0000-0000-000000000001"
PRINCIPAL = "00000000-0000-0000-0000-000000000002"
CLIENT = "00000000-0000-0000-0000-000000000003"
AUDIENCE = "00000000-0000-0000-0000-000000000004"
ISSUER = "https://login.example.invalid/fictional/v2.0"
ROLE = "Worker.Admit"


class EnterpriseWorkloadPolicyTests(unittest.TestCase):
    def setUp(self):
        self.settings = {"tenant_id": TENANT, "principal_id": PRINCIPAL, "client_id": CLIENT,
                         "audience": AUDIENCE, "issuer": ISSUER, "role": ROLE}
        self.policy = EnterpriseWorkloadPolicy(**self.settings)
        self.claims = {"tid": TENANT, "oid": PRINCIPAL, "azp": CLIENT, "aud": AUDIENCE,
                       "iss": ISSUER, "ver": "2.0", "idtyp": "app", "roles": [ROLE]}

    def test_allowed_workload_claims_pass_policy(self):
        self.assertIsNone(self.policy.check_authenticated_claims(self.claims))
        self.assertIsNone(self.policy.check_authenticated_claims(
            {**self.claims, "roles": ["Other", ROLE], "extra": "fictional"}))

    def test_missing_or_mismatched_identity_claims_are_rejected(self):
        for claim in ("tid", "oid", "azp", "aud", "iss", "ver", "idtyp", "roles"):
            with self.subTest(claim=claim):
                missing = dict(self.claims)
                del missing[claim]
                with self.assertRaises(EnterpriseWorkloadPolicyError):
                    self.policy.check_authenticated_claims(missing)
                with self.assertRaises(EnterpriseWorkloadPolicyError):
                    self.policy.check_authenticated_claims({**self.claims, claim: "fictional-wrong"})

    def test_other_valid_workload_and_api_identifiers_are_rejected(self):
        mismatches = {"tid": PRINCIPAL, "oid": CLIENT, "azp": PRINCIPAL, "aud": CLIENT,
                      "iss": "https://another.example.invalid/fictional/v2.0",
                      "ver": "1.0", "idtyp": "app+user", "roles": ["Other"]}
        for claim, value in mismatches.items():
            with self.subTest(claim=claim), self.assertRaises(EnterpriseWorkloadPolicyError):
                self.policy.check_authenticated_claims({**self.claims, claim: value})

    def test_delegated_or_malformed_claims_are_rejected(self):
        cases = (None, [], {**self.claims, "scp": ""}, {**self.claims, "idtyp": "app+user"},
                 {**self.claims, "roles": []}, {**self.claims, "roles": [ROLE, None]},
                 {**self.claims, "roles": "Worker.Admit"})
        for claims in cases:
            with self.subTest(claims=claims), self.assertRaises(EnterpriseWorkloadPolicyError):
                self.policy.check_authenticated_claims(claims)

    def test_invalid_configuration_fails_without_defaults(self):
        for key in ("tenant_id", "principal_id", "client_id", "audience"):
            for value in (None, "", "00000000-0000-0000-0000-000000000000",
                          "00000000-0000-0000-0000-00000000000A"):
                with self.subTest(key=key, value=value), self.assertRaises(EnterpriseWorkloadPolicyError):
                    EnterpriseWorkloadPolicy(**{**self.settings, key: value})
        for key, value in (("issuer", "http://example.invalid"), ("issuer", "https://user@example.invalid"),
                           ("issuer", "https://example.invalid/?query=yes"), ("role", ""),
                           ("role", " Worker.Admit ")):
            with self.subTest(key=key, value=value), self.assertRaises(EnterpriseWorkloadPolicyError):
                EnterpriseWorkloadPolicy(**{**self.settings, key: value})

    def test_rejection_does_not_repeat_claim_contents(self):
        with self.assertRaises(EnterpriseWorkloadPolicyError) as raised:
            self.policy.check_authenticated_claims({**self.claims, "oid": "fictional-sensitive"})
        self.assertNotIn("fictional-sensitive", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
