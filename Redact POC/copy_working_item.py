"""Copy a development working item across libraries without deleting the source."""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from reset_poc import ResetError, quote
from sharepoint_reader import GRAPH


_folder_lock = threading.Lock()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CopyApi:
    def __init__(self, graph, site_url):
        self.graph = graph
        site = urllib.parse.urlsplit(site_url)
        if site.scheme != "https" or not site.hostname:
            raise ResetError("Invalid SharePoint site URL")
        self.host = site.hostname.casefold()
        self.opener = urllib.request.build_opener(_NoRedirect())

    def start(self, source_drive, source_id, destination_drive, destination_parent, name):
        path = f"/drives/{quote(source_drive)}/items/{quote(source_id)}/copy"
        body = {"parentReference": {"driveId": destination_drive, "id": destination_parent},
                "name": name}
        request = urllib.request.Request(
            GRAPH + path, data=json.dumps(body).encode("utf-8"),
            headers={**self.graph.headers, "Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(request, timeout=60) as response:
                location = response.headers.get("Location")
                if response.status != 202:
                    raise ResetError("Copy request did not return HTTP 202; reconcile the destination")
        except urllib.error.HTTPError as error:
            raise ResetError(f"Copy request failed with HTTP {error.code}; reconcile before retrying") from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ResetError("Copy request failed or timed out; reconcile before retrying") from error
        parsed = urllib.parse.urlsplit(location or "")
        try:
            port = parsed.port
        except ValueError as error:
            raise ResetError("Copy returned an invalid monitor URL; reconcile the destination") from error
        if (parsed.scheme != "https" or parsed.hostname is None
                or parsed.hostname.casefold() != self.host or parsed.username or parsed.password
                or port not in (None, 443) or parsed.fragment):
            raise ResetError("Copy returned an untrusted monitor URL; reconcile the destination")
        return location

    def wait(self, location, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with self.opener.open(location, timeout=30) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as error:
                raise ResetError(f"Copy monitor returned HTTP {error.code}; reconcile the destination") from error
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                raise ResetError("Copy monitor failed; reconcile the destination") from error
            if not isinstance(data, dict):
                raise ResetError("Copy monitor returned invalid data; reconcile the destination")
            status = data.get("status")
            if status == "completed":
                resource_id = data.get("resourceId")
                if not isinstance(resource_id, str) or not resource_id:
                    raise ResetError("Copy completed without a destination ID; reconcile the destination")
                return resource_id
            if status not in {"notStarted", "inProgress", "updating"}:
                raise ResetError(f"Copy did not complete successfully ({status}); reconcile the destination")
            time.sleep(2)
        raise ResetError("Copy is still pending; reconcile the destination before retrying")


def _item(graph, drive, item_id):
    path = (f"/drives/{quote(drive)}/items/{quote(item_id)}"
            "?$select=id,name,eTag,size,file,parentReference")
    item = graph.request(path)
    if (item.get("id") != item_id or not isinstance(item.get("eTag"), str)
            or not isinstance(item.get("size"), int) or not isinstance(item.get("file"), dict)):
        raise ResetError("A copy item has incomplete file metadata")
    return item


def _quick_xor(item):
    hashes = item["file"].get("hashes")
    return hashes.get("quickXorHash") if isinstance(hashes, dict) else None


def ensure_folder_path(graph, drive, folders):
    with _folder_lock:
        return _ensure_folder_path(graph, drive, folders)


def _ensure_folder_path(graph, drive, folders):
    root = graph.request(f"/drives/{quote(drive)}/root?$select=id")
    parent = root.get("id")
    if not isinstance(parent, str) or not parent:
        raise ResetError("Working library root has no identifier")
    for name in folders:
        if (not isinstance(name, str) or not name or name in {".", ".."}
                or "/" in name or "\\" in name):
            raise ResetError("A source folder name cannot be safely reproduced")
        base = f"/drives/{quote(drive)}/items/{quote(parent)}"
        children = graph.pages(base + "/children?$select=id,name,folder,remoteItem&$top=200")
        matches = [child for child in children
                   if isinstance(child.get("name"), str) and child["name"].casefold() == name.casefold()]
        if len(matches) > 1:
            raise ResetError("A destination folder name is ambiguous")
        if matches:
            folder = matches[0]
            if "folder" not in folder or folder.get("remoteItem") is not None:
                raise ResetError("A destination folder name conflicts with a file or shortcut")
        else:
            folder = graph.request(base + "/children", method="POST",
                                   body={"name": name, "folder": {},
                                         "@microsoft.graph.conflictBehavior": "fail"})
            if folder.get("name") != name or "folder" not in folder:
                raise ResetError("The destination folder could not be verified")
        parent = folder.get("id")
        if not isinstance(parent, str) or not parent:
            raise ResetError("A destination folder has no identifier")
    return parent


def copy_item(graph, api, source_drive, source_id, source_etag,
              destination_drive, destination_parent, name):
    if source_drive == destination_drive:
        raise ResetError("Cross-library copy requires distinct source and destination drives")
    source = _item(graph, source_drive, source_id)
    if source["eTag"] != source_etag:
        raise ResetError("The source changed before copying")
    if source.get("name") != name:
        raise ResetError("A working copy must preserve the source filename")
    source_hash = _quick_xor(source)
    if not isinstance(source_hash, str) or not source_hash:
        raise ResetError("The source file hash is unavailable; copy cannot be verified")
    location = api.start(source_drive, source_id, destination_drive, destination_parent, name)
    destination_id = api.wait(location)
    destination = _item(graph, destination_drive, destination_id)
    parent = destination.get("parentReference")
    if not isinstance(parent, dict):
        raise ResetError(f"Copy destination {destination_id} has no parent; reconcile it")
    if (destination.get("name") != name or parent.get("driveId") != destination_drive
            or parent.get("id") != destination_parent or destination["size"] != source["size"]
            or _quick_xor(destination) != source_hash):
        raise ResetError(f"Copy verification failed for destination {destination_id}; reconcile it")
    if _item(graph, source_drive, source_id)["eTag"] != source_etag:
        raise ResetError(f"The source changed during copy; reconcile destination {destination_id}")
    return destination_id
