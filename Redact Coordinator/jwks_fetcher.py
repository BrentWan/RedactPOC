"""Stdlib-only https fetcher for the signing-key endpoint (the injected `fetcher(url) -> bytes`).

https only, allow-listed hosts, certificate and host-name verification, no
credentials, no proxies, bounded time and size. Redirects are followed only
to the same host over https (a few hops at most). Every failure raises
JwksFetchError; the caller (CachingJwksProvider) treats that as "no key".
"""

import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_BYTES = 256 * 1024
MAX_REDIRECTS = 2


class JwksFetchError(Exception):
    pass


def _https_host(url):
    try:
        parsed = urlsplit(url)
        host, _ = parsed.hostname, parsed.port
    except (ValueError, AttributeError):
        return None
    if (parsed.scheme != "https" or not host or parsed.username is not None
            or parsed.password is not None or parsed.fragment):
        return None
    return host.lower()


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin, target = _https_host(req.full_url), _https_host(newurl)
        if code not in (301, 302, 303, 307, 308) or origin is None or target != origin:
            raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)
        return urllib.request.Request(newurl, headers={"Accept": "application/json"}, method="GET")


def _build(context):
    # No proxy, basic/digest/cookie or other credential handlers are installed.
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPSHandler(context=context), _SameHostRedirects(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def make_https_fetcher(allowed_hosts, *, timeout_seconds=DEFAULT_TIMEOUT_SECONDS, max_bytes=DEFAULT_MAX_BYTES,
                       opener=None, context=None):
    """Return fetcher(url) -> bytes. `opener`/`context` are injectable for tests only."""
    hosts = frozenset(h.lower() for h in allowed_hosts if isinstance(h, str) and h)
    if not hosts or not 0 < timeout_seconds <= 30 or not 0 < max_bytes <= 1024 * 1024:
        raise JwksFetchError("Fetcher limits or allowed hosts are invalid")
    if opener is None:
        context = context or ssl.create_default_context()
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise JwksFetchError("Certificate verification must stay enabled")
        opener = _build(context)

    def fetch(url):
        host = _https_host(url)
        if host is None or host not in hosts:
            raise JwksFetchError("The key endpoint must be https on an allowed host")
        request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with opener.open(request, timeout=timeout_seconds) as response:
                if getattr(response, "status", None) != 200:
                    raise JwksFetchError("Unexpected key endpoint status")
                if _https_host(response.geturl()) != host:
                    raise JwksFetchError("The key response came from another location")
                declared = response.headers.get("Content-Length")
                if declared is not None and (not declared.isdigit() or int(declared) > max_bytes):
                    raise JwksFetchError("The key response is too large")
                body = response.read(max_bytes + 1)
        except JwksFetchError:
            raise
        except Exception as error:
            raise JwksFetchError("The key endpoint could not be read") from error
        if not body or len(body) > max_bytes:
            raise JwksFetchError("The key response is empty or too large")
        return body

    return fetch
