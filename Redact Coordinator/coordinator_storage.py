"""Managed-identity Table client for the unconnected coordinator."""

import re
import uuid
from contextlib import contextmanager

from azure.data.tables import TableClient
from azure.identity import ManagedIdentityCredential


_CLOUDS = {
    "global": ("core.windows.net", "https://storage.azure.com"),
    "us-government": ("core.usgovcloudapi.net", "https://storage.azure.us"),
    "china": ("core.chinacloudapi.cn", "https://storage.azure.cn"),
}


def validate_storage_names(account_name, table_name):
    if not isinstance(account_name, str) or re.fullmatch(r"[a-z0-9]{3,24}", account_name) is None:
        raise ValueError("A valid Azure storage account name is required")
    if (not isinstance(table_name, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,62}", table_name) is None
            or table_name.casefold() == "tables"):
        raise ValueError("A valid Azure Table name is required")


@contextmanager
def admission_table(*, cloud, account_name, table_name, identity_client_id):
    if not isinstance(cloud, str) or cloud not in _CLOUDS:
        raise ValueError("An explicit supported Azure cloud is required")
    validate_storage_names(account_name, table_name)
    if identity_client_id is not None:
        if not isinstance(identity_client_id, str):
            raise ValueError("A canonical managed identity client ID is required")
        try:
            identity = uuid.UUID(identity_client_id)
        except ValueError as error:
            raise ValueError("A canonical managed identity client ID is required") from error
        if not identity.int or str(identity) != identity_client_id:
            raise ValueError("A canonical managed identity client ID is required")
    suffix, audience = _CLOUDS[cloud]
    endpoint = f"https://{account_name}.table.{suffix}"
    with ManagedIdentityCredential(client_id=identity_client_id) as credential:
        with TableClient(endpoint=endpoint, table_name=table_name, credential=credential,
                         audience=audience) as table:
            yield table
