import os
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from sharepoint_reader import Reader, SharePointError, _managed_identity_token, get_token


class AuthenticationTests(unittest.TestCase):
    def test_existing_client_secret_authentication_remains_default(self):
        auth = {"client_secret_env_var": "TEST_GRAPH_SECRET",
                "client_id": "client", "tenant_id": "tenant"}
        with patch.dict(os.environ, {"TEST_GRAPH_SECRET": "test-secret"}), \
             patch("sharepoint_reader._request", return_value={"access_token": "token"}) as request:
            self.assertEqual(get_token(auth), "token")
        self.assertIn(b"grant_type=client_credentials", request.call_args.kwargs["data"])

    def test_managed_identity_is_explicit_and_never_falls_back_to_secret(self):
        with patch("sharepoint_reader._managed_identity_token",
                   side_effect=SharePointError("identity unavailable")), \
             patch("sharepoint_reader._request") as request:
            with self.assertRaisesRegex(SharePointError, "identity unavailable"):
                get_token({"method": "managed_identity"})
        request.assert_not_called()
        with self.assertRaisesRegex(SharePointError, "Unsupported"):
            get_token({"method": "unexpected"})

    def test_managed_identity_uses_graph_scope_and_closes_credential(self):
        credential = Mock()
        credential.get_token.return_value = SimpleNamespace(token="managed-token")
        identity = ModuleType("azure.identity")
        identity.ManagedIdentityCredential = Mock(return_value=credential)
        exceptions = ModuleType("azure.core.exceptions")
        exceptions.AzureError = type("AzureError", (Exception,), {})
        modules = {"azure": ModuleType("azure"), "azure.identity": identity,
                   "azure.core": ModuleType("azure.core"), "azure.core.exceptions": exceptions}
        with patch.dict(sys.modules, modules):
            self.assertEqual(_managed_identity_token(), "managed-token")
            credential.get_token.assert_called_once_with("https://graph.microsoft.com/.default")
            credential.close.assert_called_once()
            credential.get_token.side_effect = exceptions.AzureError("sensitive diagnostic")
            with self.assertRaisesRegex(SharePointError, "could not acquire") as caught:
                _managed_identity_token()
            self.assertNotIn("sensitive diagnostic", str(caught.exception))
            self.assertEqual(credential.close.call_count, 2)


class RuleColumnTests(unittest.TestCase):
    def test_reads_review_condition_by_display_name_and_requires_the_column(self):
        reader = Reader.__new__(Reader)
        reader.settings = {"redaction_rules": {"list_url": "https://example.invalid/rules",
                           "column_display_names": {"review_condition": "Review Condition"}}}
        reader.site_id = "site"
        reader._list_by_url = Mock(return_value={"id": "list"})
        reader._get = Mock(side_effect=[
            {"value": [{"displayName": "Review Condition", "name": "Review_x0020_Condition"}]},
            {"value": [{"fields": {"Review_x0020_Condition": "Current or former resident associated"}}]},
        ])
        self.assertEqual(reader.read_list("redaction_rules"),
                         [{"Review Condition": "Current or former resident associated"}])
        reader._get = Mock(return_value={"value": []})
        with self.assertRaisesRegex(SharePointError, "Review Condition"):
            reader.read_list("redaction_rules")


if __name__ == "__main__":
    unittest.main()
