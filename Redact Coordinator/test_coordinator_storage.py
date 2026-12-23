import json
import time
import unittest
from unittest.mock import patch

from azure.core.credentials import AccessToken
from azure.core.exceptions import HttpResponseError
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.data.tables import TableClient
from azure.identity import CredentialUnavailableError

from coordinator_storage import admission_table


IDENTITY = "00000000-0000-0000-0000-000000000001"


class FakeCredential:
    def __init__(self):
        self.scopes = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def get_token(self, *scopes, **kwargs):
        self.scopes.append(scopes)
        return AccessToken("fictional-token", int(time.time()) + 3600)


class FakeResponse(HttpResponse):
    def __init__(self, request, status_code):
        super().__init__(request, None)
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json"}
        if status_code != 200:
            self.headers["x-ms-error-code"] = "AuthorizationPermissionMismatch"

    def body(self):
        if self.status_code == 200:
            return json.dumps({"PartitionKey": "fictional", "RowKey": "gate"}).encode("utf-8")
        return b'{"odata.error":{"code":"AuthorizationPermissionMismatch","message":{"value":"denied"}}}'


class FakeTransport(HttpTransport):
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.requests = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def open(self):
        pass

    def close(self):
        self.closed = True

    def send(self, request, **kwargs):
        self.requests.append(request)
        return FakeResponse(request, self.status_code)


class CoordinatorStorageTests(unittest.TestCase):
    def test_sdk_uses_managed_identity_and_cloud_specific_scope(self):
        clouds = (
            ("global", "core.windows.net", "https://storage.azure.com/.default"),
            ("us-government", "core.usgovcloudapi.net", "https://storage.azure.us/.default"),
            ("china", "core.chinacloudapi.cn", "https://storage.azure.cn/.default"),
        )
        for cloud, suffix, scope in clouds:
            for identity in (None, IDENTITY):
                with self.subTest(cloud=cloud, identity=identity):
                    credential = FakeCredential()
                    transport = FakeTransport()
                    with patch("coordinator_storage.ManagedIdentityCredential", return_value=credential) as create_identity:
                        with patch("coordinator_storage.TableClient",
                                   side_effect=lambda **kwargs: TableClient(transport=transport, **kwargs)):
                            with admission_table(cloud=cloud, account_name="fictional123", table_name="Admission",
                                                 identity_client_id=identity) as table:
                                entity = table.get_entity("fictional", "gate")
                    create_identity.assert_called_once_with(client_id=identity)
                    self.assertEqual(entity["RowKey"], "gate")
                    self.assertEqual(credential.scopes, [(scope,)])
                    self.assertEqual(len(transport.requests), 1)
                    request = transport.requests[0]
                    self.assertTrue(request.url.startswith(f"https://fictional123.table.{suffix}/Admission("))
                    self.assertEqual(request.headers["Authorization"], "Bearer fictional-token")
                    self.assertTrue(credential.closed)
                    self.assertTrue(transport.closed)

    def test_invalid_configuration_is_rejected_before_credentials_are_created(self):
        valid = {"cloud": "global", "account_name": "fictional123", "table_name": "Admission",
                 "identity_client_id": None}
        invalid = (
            {"cloud": "unknown"}, {"cloud": None},
            {"account_name": "https://example.com"}, {"account_name": "UPPER"},
            {"account_name": "ab"}, {"account_name": "a" * 25},
            {"table_name": "ab"}, {"table_name": "a" * 64}, {"table_name": "table_name"},
            {"table_name": "Tables"}, {"table_name": "1table"},
            {"identity_client_id": ""}, {"identity_client_id": "00000000-0000-0000-0000-000000000000"},
            {"identity_client_id": "00000000-0000-0000-0000-00000000000A"},
        )
        with patch("coordinator_storage.ManagedIdentityCredential") as create_identity:
            for change in invalid:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    with admission_table(**{**valid, **change}):
                        self.fail("Invalid configuration was accepted")
            create_identity.assert_not_called()

    def test_service_authorization_error_propagates_and_resources_close(self):
        credential = FakeCredential()
        transport = FakeTransport(status_code=403)
        with patch("coordinator_storage.ManagedIdentityCredential", return_value=credential):
            with patch("coordinator_storage.TableClient",
                       side_effect=lambda **kwargs: TableClient(transport=transport, **kwargs)):
                with self.assertRaises(HttpResponseError) as error:
                    with admission_table(cloud="global", account_name="fictional123", table_name="Admission",
                                         identity_client_id=IDENTITY) as table:
                        table.get_entity("fictional", "gate")
        self.assertEqual(error.exception.status_code, 403)
        self.assertTrue(credential.closed)
        self.assertTrue(transport.closed)

    def test_credential_is_closed_if_client_construction_fails(self):
        credential = FakeCredential()
        with patch("coordinator_storage.ManagedIdentityCredential", return_value=credential):
            with patch("coordinator_storage.TableClient", side_effect=ValueError("client failure")):
                with self.assertRaisesRegex(ValueError, "client failure"):
                    with admission_table(cloud="global", account_name="fictional123", table_name="Admission",
                                         identity_client_id=IDENTITY):
                        self.fail("Client construction should fail")
        self.assertTrue(credential.closed)

    def test_identity_failure_propagates_without_sending_a_table_request(self):
        credential = FakeCredential()
        transport = FakeTransport()
        with patch.object(credential, "get_token", side_effect=CredentialUnavailableError("unavailable")):
            with patch("coordinator_storage.ManagedIdentityCredential", return_value=credential):
                with patch("coordinator_storage.TableClient",
                           side_effect=lambda **kwargs: TableClient(transport=transport, **kwargs)):
                    with self.assertRaises(CredentialUnavailableError):
                        with admission_table(cloud="global", account_name="fictional123", table_name="Admission",
                                             identity_client_id=None) as table:
                            table.get_entity("fictional", "gate")
        self.assertEqual(transport.requests, [])
        self.assertTrue(credential.closed)
        self.assertTrue(transport.closed)


if __name__ == "__main__":
    unittest.main()
