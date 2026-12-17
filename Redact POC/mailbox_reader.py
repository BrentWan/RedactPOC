"""Read-only reader for the shared mailbox (Microsoft Graph, app-only, Mail.Read).

This module targets the configured mailbox in code; effective app permissions
may be broader. It only lists messages and downloads raw MIME; it never changes anything.
Run:  python mailbox_reader.py [count]   (prints metadata only)
"""
import sys
import urllib.error
import urllib.parse
import urllib.request

from email_reader import is_truncated, parse_eml_bytes
from sharepoint_reader import GRAPH, SharePointError, _request, get_token, load_env_file, load_settings


class MailboxReader:
    def __init__(self, settings):
        self.mailbox = settings["email"]["shared_mailbox"]
        self.max_depth = settings["email"]["max_embedded_depth"]
        self._headers = {"Authorization": f"Bearer {get_token(settings['auth'])}"}
        self._base = f"{GRAPH}/users/{urllib.parse.quote(self.mailbox)}"
        self.folder_id = self._resolve_folder(settings["email"]["mail_folder_path"])

    def _resolve_folder(self, path):
        """Walk 'Inbox/Redact Emails' one level at a time; error if any part is missing."""
        parts = [p.strip() for p in path.split("/") if p.strip()]
        if not parts:
            raise SharePointError("mail_folder_path is empty")
        folder_id = None
        for index, name in enumerate(parts):
            if index == 0:
                well_known = name.lower()
                if well_known == "inbox":
                    folder_id = _request(f"{self._base}/mailFolders/inbox?$select=id", headers=self._headers)["id"]
                    continue
                url = f"{self._base}/mailFolders?$select=id,displayName&$top=100"
            else:
                url = f"{self._base}/mailFolders/{folder_id}/childFolders?$select=id,displayName&$top=100"
            found = [f for f in _request(url, headers=self._headers)["value"]
                     if f["displayName"].lower() == name.lower()]
            if len(found) != 1:
                raise SharePointError(f"Mail folder not found (or ambiguous): {path}")
            folder_id = found[0]["id"]
        return folder_id

    def list_messages(self, limit=25):
        """Yield message metadata from the configured folder only, newest first."""
        url = (f"{self._base}/mailFolders/{self.folder_id}/messages?$select=id,subject,receivedDateTime,hasAttachments"
               f"&$orderby=receivedDateTime desc&$top={min(limit, 50)}")
        seen = 0
        while url and seen < limit:
            page = _request(url.replace(" ", "%20"), headers=self._headers)
            for item in page["value"]:
                if seen >= limit:
                    return
                seen += 1
                yield item
            url = page.get("@odata.nextLink")

    def fetch_mime(self, message_id):
        url = f"{self._base}/messages/{urllib.parse.quote(message_id, safe='')}/$value"
        req = urllib.request.Request(url, headers=self._headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise SharePointError(f"HTTP {exc.code} fetching message") from None
        except (urllib.error.URLError, TimeoutError) as exc:
            raise SharePointError(f"Network error: {exc}") from None

    def read_message(self, message_id):
        return parse_eml_bytes(self.fetch_mime(message_id), self.max_depth)


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    try:
        load_env_file()
        reader = MailboxReader(load_settings())
        count = 0
        for item in reader.list_messages(limit):
            mail = reader.read_message(item["id"])
            count += 1
            print(f"  {item['receivedDateTime']} | attachments={len(mail['attachments'])} "
                  f"| embedded emails={len(mail['embedded'])} | truncated={is_truncated(mail)}")
    except (SharePointError, KeyError, OSError) as exc:
        print(f"FAILED (closed): {exc}")
        return 1
    print(f"Read {count} message(s) from {reader.mailbox}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
