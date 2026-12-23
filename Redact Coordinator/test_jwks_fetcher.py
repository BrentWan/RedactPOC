import http.server
import ssl
import threading
import unittest
import urllib.error
import urllib.request

from jwks_fetcher import JwksFetchError, _SameHostRedirects, make_https_fetcher
from signing_keys import CachingJwksProvider

URL = "https://keys.example.invalid/tenant/discovery/v2.0/keys"
BODY = b'{"keys": [{"kty": "RSA", "kid": "k1", "n": "AQAB", "e": "AQAB"}]}'


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        mode = self.server.mode
        if mode == "slow":
            self.server.release.wait(5)
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://other.example.invalid/keys")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = {"big": b"x" * 5000, "empty": b""}.get(mode, BODY)
        self.send_response(500 if mode == "error" else 200)
        if mode != "chunked":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class _Response:
    def __init__(self, inner, url):
        self._inner, self._url = inner, url
        self.status, self.headers = inner.status, inner.headers

    def geturl(self):
        return self._url

    def read(self, size=-1):
        return self._inner.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._inner.close()


class LoopbackOpener:
    """Sends the https request to a local plain-http fake; no external network is used."""

    def __init__(self, port):
        self.port, self.opened = port, []
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def open(self, request, timeout):
        self.opened.append((request.full_url, timeout, dict(request.header_items())))
        local = urllib.request.Request(f"http://127.0.0.1:{self.port}/keys", headers=dict(request.header_items()))
        return _Response(self._opener.open(local, timeout=timeout), request.full_url)


class FetcherTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.requests, self.server.mode = [], "ok"
        self.server.release = threading.Event()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)
        self.opener = LoopbackOpener(self.server.server_address[1])

    def fetcher(self, **kwargs):
        kwargs.setdefault("opener", self.opener)
        return make_https_fetcher(("keys.example.invalid",), **kwargs)

    def test_fetches_body_with_timeout_and_no_credentials(self):
        self.assertEqual(self.fetcher(timeout_seconds=3)(URL), BODY)
        _, timeout, headers = self.opener.opened[0]
        self.assertEqual(timeout, 3)
        self.assertFalse({"Authorization", "Cookie", "Proxy-authorization"} & set(headers))
        self.assertFalse({"authorization", "cookie"} & {k.lower() for k in self.server.requests[0][1]})

    def test_rejects_non_https_wrong_host_and_credentialed_urls_without_connecting(self):
        fetch = self.fetcher()
        for url in ("http://keys.example.invalid/k", "https://evil.example.invalid/k",
                    "https://user:pw@keys.example.invalid/k", "https://keys.example.invalid:bad/k",
                    "ftp://keys.example.invalid/k", "https://keys.example.invalid/k#frag", ""):
            with self.subTest(url=url), self.assertRaises(JwksFetchError):
                fetch(url)
        self.assertEqual(self.opener.opened, [])

    def test_error_status_oversize_and_empty_responses_fail(self):
        for mode in ("error", "big", "empty"):
            self.server.mode = mode
            with self.subTest(mode=mode), self.assertRaises(JwksFetchError):
                self.fetcher(max_bytes=1000)(URL)

    def test_oversize_without_content_length_is_capped(self):
        self.server.mode = "chunked"
        with self.assertRaises(JwksFetchError):
            self.fetcher(max_bytes=20)(URL)

    def test_slow_endpoint_times_out(self):
        self.server.mode = "slow"
        with self.assertRaises(JwksFetchError):
            self.fetcher(timeout_seconds=0.3)(URL)

    def test_response_from_another_location_is_rejected(self):
        class Elsewhere(LoopbackOpener):
            def open(self, request, timeout):
                response = super().open(request, timeout)
                response._url = "https://other.example.invalid/keys"
                return response

        with self.assertRaises(JwksFetchError):
            self.fetcher(opener=Elsewhere(self.server.server_address[1]))(URL)

    def test_invalid_limits_are_rejected(self):
        for kwargs in ({"timeout_seconds": 0}, {"timeout_seconds": 600}, {"max_bytes": 0}, {"max_bytes": 10**9}):
            with self.subTest(kwargs=kwargs), self.assertRaises(JwksFetchError):
                self.fetcher(**kwargs)
        with self.assertRaises(JwksFetchError):
            make_https_fetcher((), opener=self.opener)

    def test_unverified_tls_context_is_refused(self):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with self.assertRaises(JwksFetchError):
            make_https_fetcher(("keys.example.invalid",), context=context)

    def test_default_opener_verifies_certificates_and_has_no_credential_or_proxy_handlers(self):
        fetch = make_https_fetcher(("keys.example.invalid",))
        opener = fetch.__closure__ and next(c.cell_contents for c in fetch.__closure__
                                            if isinstance(c.cell_contents, urllib.request.OpenerDirector))
        kinds = {type(h).__name__ for h in opener.handlers}
        self.assertTrue(kinds <= {"HTTPSHandler", "_SameHostRedirects", "HTTPDefaultErrorHandler",
                                  "HTTPErrorProcessor"}, kinds)
        https = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler))
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https._context.check_hostname)

    def test_works_as_provider_fetcher(self):
        provider = CachingJwksProvider(url=URL, fetcher=self.fetcher(), clock=lambda: 1000,
                                       key_factory=lambda jwk: object())
        self.assertIsNotNone(provider("k1"))
        self.server.mode = "error"
        self.assertIsNone(CachingJwksProvider(url=URL, fetcher=self.fetcher(), clock=lambda: 1000,
                                              key_factory=lambda jwk: object())("k1"))


class RedirectPolicyTests(unittest.TestCase):
    def redirect(self, target, code=302, source=URL):
        handler = _SameHostRedirects()
        request = urllib.request.Request(source, headers={"Authorization": "Bearer fictional"})
        return handler.redirect_request(request, None, code, "Found", {}, target)

    def test_same_host_https_redirect_is_allowed_without_headers(self):
        new = self.redirect("https://keys.example.invalid/other")
        self.assertEqual(new.full_url, "https://keys.example.invalid/other")
        self.assertNotIn("Authorization", dict(new.header_items()))

    def test_cross_host_downgrade_and_odd_redirects_are_refused(self):
        for target in ("https://other.example.invalid/k", "http://keys.example.invalid/k",
                       "https://user:pw@keys.example.invalid/k", "file:///x"):
            with self.subTest(target=target), self.assertRaises(urllib.error.HTTPError):
                self.redirect(target)
        with self.assertRaises(urllib.error.HTTPError):
            self.redirect("https://keys.example.invalid/k", code=300)


if __name__ == "__main__":
    unittest.main()
