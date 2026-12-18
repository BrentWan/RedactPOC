"""Read-only SharePoint connector (Microsoft Graph, app-only, Sites.Selected).

Reads the Redaction Rules list and reference lists. Fails closed: any error
raises SharePointError and nothing is written anywhere.
The client secret is read from an environment variable, or an explicitly
configured managed identity is used.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from http_retry import open_with_429_retry

GRAPH = "https://graph.microsoft.com/v1.0"
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sharepoint-settings.json")


class SharePointError(Exception):
    pass


def _request(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        opener = lambda: urllib.request.urlopen(req, timeout=30)
        with (open_with_429_retry(opener) if data is None else opener()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SharePointError(f"HTTP {exc.code} for {url.split('?')[0]}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SharePointError(f"Network error: {exc}") from None


def load_env_file(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    """Load KEY=VALUE lines from .env without overriding variables already set."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_settings(path=SETTINGS_FILE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _managed_identity_token():
    try:
        from azure.core.exceptions import AzureError
        from azure.identity import ManagedIdentityCredential
    except ImportError as error:
        raise SharePointError("Managed identity requires the azure-identity package") from error
    try:
        credential = ManagedIdentityCredential()
        try:
            access_token = credential.get_token("https://graph.microsoft.com/.default")
        finally:
            credential.close()
    except AzureError as error:
        raise SharePointError("Managed identity could not acquire a Microsoft Graph token") from error
    token = access_token.token
    if not isinstance(token, str) or not token:
        raise SharePointError("Managed identity returned an invalid Microsoft Graph token")
    return token


def get_token(auth):
    method = auth.get("method", "client_secret")
    if method == "managed_identity":
        return _managed_identity_token()
    if method != "client_secret":
        raise SharePointError("Unsupported authentication method")
    secret = os.environ.get(auth["client_secret_env_var"])
    if not secret:
        raise SharePointError(f"Environment variable {auth['client_secret_env_var']} is not set")
    body = urllib.parse.urlencode({
        "client_id": auth["client_id"],
        "client_secret": secret,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }).encode("ascii")
    url = f"https://login.microsoftonline.com/{auth['tenant_id']}/oauth2/v2.0/token"
    return _request(url, data=body)["access_token"]


class Reader:
    def __init__(self, settings):
        self.settings = settings
        self._headers = {"Authorization": f"Bearer {get_token(settings['auth'])}"}
        self.site_id = self._resolve_site(settings["site_url"])

    def _get(self, path):
        url = path if path.startswith("http") else GRAPH + path
        return _request(url, headers=self._headers)

    def _resolve_site(self, site_url):
        parsed = urllib.parse.urlparse(site_url)
        return self._get(f"/sites/{parsed.netloc}:{parsed.path}")["id"]

    def _list_by_url(self, list_url):
        """Match on the list's web URL so changing the URL in settings is enough."""
        wanted = urllib.parse.unquote(list_url).rstrip("/").lower()
        for lst in self._get(f"/sites/{self.site_id}/lists?$select=id,displayName,webUrl")["value"]:
            if urllib.parse.unquote(lst["webUrl"]).rstrip("/").lower() == wanted:
                return lst
        raise SharePointError(f"List not found for URL: {list_url}")

    def read_list(self, key):
        """Return rows as {display name: value}, verifying every configured column exists."""
        section = self.settings[key]
        lst = self._list_by_url(section["list_url"])
        columns = self._get(f"/sites/{self.site_id}/lists/{lst['id']}/columns")["value"]
        internal = {c["displayName"]: c["name"] for c in columns}
        missing = [n for n in section["column_display_names"].values() if n not in internal]
        if missing:
            raise SharePointError(f"{key}: columns not found: {missing}")
        rows = []
        url = f"/sites/{self.site_id}/lists/{lst['id']}/items?$expand=fields&$top=200"
        while url:
            page = self._get(url)
            for item in page["value"]:
                fields = item["fields"]
                rows.append({name: fields.get(internal[name]) for name in section["column_display_names"].values()})
            url = page.get("@odata.nextLink")
        return rows


def main():
    try:
        load_env_file()
        reader = Reader(load_settings())
        rules = reader.read_list("redaction_rules")
    except (SharePointError, KeyError, OSError) as exc:
        print(f"FAILED (closed): {exc}")
        return 1
    print(f"Connected. Redaction Rules rows: {len(rules)}")
    for rule in sorted(rules, key=lambda r: (r.get("Priority") is None, r.get("Priority"))):
        print(f"  {rule.get('Priority')}: {rule.get('Rule Name')} (active={rule.get('Active')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
