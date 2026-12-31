"""Fetcher retries against a real loopback HTTP server.

Run with: python3 -I -m unittest discover -s tests -v
Each test serves a scripted sequence of connections on 127.0.0.1: a dropped
connection, a reset, a truncated body or a healthy answer. Only the URL
allowlist (which refuses plain http and loopback) and the back-off sleep are
replaced; the sockets, urllib and http.client are real. No network access.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import tap_common  # noqa: E402

spec = importlib.util.spec_from_file_location("verify_artifacts", ROOT / "scripts" / "verify-artifacts.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

BODY = b'{"ok": true}'


def response(status: str, body: bytes, length: int | None = None) -> bytes:
    length = len(body) if length is None else length
    head = f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n"
    return head.encode() + body


class Server:
    """Answer one connection per scripted behaviour, then stop listening.

    ok: a complete response. drop: close without answering. reset: abort the
    connection with a TCP reset. short: announce more bytes than are sent.
    chunked-unterminated: send the body as one chunk, then close without the
    final empty chunk.
    http-404 / http-503: that status with a small body. redirect: send the
    client to a host off the allowlist.
    """

    def __init__(self, behaviours: list[str], body: bytes = BODY) -> None:
        self.behaviours = behaviours
        self.body = body
        self.seen: list[str] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}/x"

    def _run(self) -> None:
        with self.listener:
            for behaviour in self.behaviours:
                conn, _ = self.listener.accept()
                with conn:
                    conn.recv(65536)
                    self.seen.append(behaviour)
                    if behaviour == "ok":
                        conn.sendall(response("200 OK", self.body))
                    elif behaviour == "short":
                        conn.sendall(response("200 OK", self.body[: len(self.body) // 2], length=len(self.body)))
                    elif behaviour == "reset":
                        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    elif behaviour == "chunked-unterminated":
                        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                        conn.sendall(head + b"%x\r\n" % len(self.body) + self.body + b"\r\n")
                    elif behaviour == "redirect":
                        conn.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://example.com/x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    elif behaviour.startswith("http-"):
                        code = behaviour[len("http-"):]
                        conn.sendall(response(f"{code} Status", b"{}"))

    def connections(self) -> int:
        return len(self.seen)


class FetcherRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        for target in ("check_url", "time.sleep"):
            patcher = mock.patch(f"tap_common.{target}", lambda *args: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        # A proxy from the environment or the system settings would take the loopback requests off this machine.
        patcher = mock.patch("urllib.request.getproxies", dict)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fetcher = tap_common.Fetcher(token="", retries=3)

    def serve(self, *behaviours: str, body: bytes = BODY) -> Server:
        server = Server(list(behaviours), body)
        self.addCleanup(server.thread.join, 5)
        return server

    def test_healthy_server_answers_on_the_first_connection(self):
        server = self.serve("ok")
        self.assertEqual(self.fetcher.json(server.url), {"ok": True})
        self.assertEqual(server.connections(), 1)

    def test_connection_closed_before_the_status_line_is_retried(self):
        # http.client raises RemoteDisconnected here, which urllib does not wrap in URLError.
        server = self.serve("drop", "ok")
        self.assertEqual(self.fetcher.json(server.url), {"ok": True})
        self.assertEqual(server.connections(), 2)

    def test_connection_reset_is_retried(self):
        server = self.serve("reset", "ok")
        self.assertEqual(self.fetcher.json(server.url), {"ok": True})
        self.assertEqual(server.connections(), 2)

    def test_truncated_json_body_is_retried(self):
        server = self.serve("short", "ok")
        self.assertEqual(self.fetcher.json(server.url), {"ok": True})
        self.assertEqual(server.connections(), 2)

    def test_truncated_text_body_is_retried(self):
        server = self.serve("short", "ok", body=b"abc123  ferrum-edge.tar.gz\n")
        self.assertEqual(self.fetcher.text(server.url), "abc123  ferrum-edge.tar.gz\n")
        self.assertEqual(server.connections(), 2)

    def test_a_complete_body_that_is_not_text_or_json_is_a_sync_error(self):
        for fetch, body, message in (
            (self.fetcher.json, b"<html>busy</html>", "not valid JSON"),
            (self.fetcher.json, b'{"a": "\xff"}', "not valid JSON"),
            (self.fetcher.text, b"\xff\xfe", "not UTF-8 text"),
            (self.fetcher.json_or_none, b"null", "unexpected null response"),
        ):
            with self.subTest(body=body):
                server = self.serve("ok", body=body)
                with self.assertRaisesRegex(tap_common.SyncError, f"^{server.url}: {message}"):
                    fetch(server.url)
                self.assertEqual(server.connections(), 1)

    def test_truncated_download_is_hashed_again_from_the_start(self):
        payload = bytes(range(256)) * 4096
        server = self.serve("short", "ok", body=payload)
        self.assertEqual(self.fetcher.sha256(server.url), (hashlib.sha256(payload).hexdigest(), len(payload)))
        self.assertEqual(server.connections(), 2)

    def test_a_redirect_off_the_allowlist_is_refused_whether_hashed_or_saved(self):
        def only_loopback(url):
            if not url.startswith("http://127.0.0.1:"):
                raise tap_common.SyncError(f"refusing to fetch from a non-allowlisted location: {url}")

        with tempfile.TemporaryDirectory() as tmp, mock.patch("tap_common.check_url", only_loopback):
            dest = Path(tmp) / "artifact"
            for fetch in (self.fetcher.sha256, lambda url: verify.download(self.fetcher, url, dest), lambda url: self.fetcher.download(url, dest)):
                server = self.serve("redirect")
                with self.assertRaisesRegex(tap_common.SyncError, "non-allowlisted location: https://example.com/x"):
                    fetch(server.url)
                self.assertEqual(server.connections(), 1)
            self.assertFalse(dest.exists())

    def test_verify_artifacts_download_rewrites_the_file_on_a_retry(self):
        payload = bytes(range(256)) * 4096
        server = self.serve("short", "drop", "ok", body=payload)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "artifact"
            digest, size = verify.download(self.fetcher, server.url, dest)
            self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual((digest, size), (hashlib.sha256(payload).hexdigest(), len(payload)))
        self.assertEqual(server.connections(), 3)

    def test_fetcher_download_rewrites_the_file_on_a_retry(self):
        # sync-releases saves artifacts through Fetcher.download (glibc floor check).
        payload = bytes(range(256)) * 4096
        server = self.serve("short", "drop", "ok", body=payload)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "artifact"
            digest, size = self.fetcher.download(server.url, dest)
            self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual((digest, size), (hashlib.sha256(payload).hexdigest(), len(payload)))
        self.assertEqual(server.connections(), 3)

    def test_fetcher_download_refuses_an_oversized_artifact_without_retrying(self):
        payload = b"x" * 64
        server = self.serve("ok", body=payload)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tap_common, "MAX_ARTIFACT_BYTES", 16):
            with self.assertRaises(tap_common.SyncError) as caught:
                self.fetcher.download(server.url, Path(tmp) / "artifact")
        self.assertIn("artifact too large", str(caught.exception))
        self.assertEqual(server.connections(), 1)

    def test_failure_on_every_attempt_is_a_sync_error_not_a_traceback(self):
        server = self.serve("drop", "reset", "short")
        with self.assertRaises(tap_common.SyncError) as caught:
            self.fetcher.json(server.url)
        self.assertIn("could not fetch", str(caught.exception))
        self.assertIn("connection closed after 6 of 12 bytes", str(caught.exception))
        self.assertEqual(server.connections(), 3)

    def test_server_errors_are_still_retried(self):
        server = self.serve("http-503", "ok")
        self.assertEqual(self.fetcher.json(server.url), {"ok": True})
        self.assertEqual(server.connections(), 2)

    def test_not_found_still_propagates_without_a_retry(self):
        server = self.serve("http-404")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.fetcher.json(server.url)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(server.connections(), 1)

        server = self.serve("http-404")
        self.assertIsNone(self.fetcher.json_or_none(server.url))
        self.assertEqual(server.connections(), 1)

    def test_only_not_found_reads_as_an_absent_optional_resource(self):
        # sync-releases asks json_or_none whether an attestation exists: an outage must fail the
        # product, not record "no attestation".
        for behaviours, message in ((("http-503",) * 3, "could not fetch"), (("http-410",), "HTTP 410")):
            with self.subTest(behaviours=behaviours):
                server = self.serve(*behaviours)
                with self.assertRaisesRegex(tap_common.SyncError, message):
                    self.fetcher.json_or_none(server.url)
                self.assertEqual(server.connections(), len(behaviours))

    def test_size_cap_is_not_retried(self):
        server = self.serve("ok", body=b"x" * 64)
        with mock.patch("tap_common.MAX_TEXT_BYTES", 16):
            with self.assertRaisesRegex(tap_common.SyncError, "too large"):
                self.fetcher.text(server.url)
        self.assertEqual(server.connections(), 1)

    def test_size_cap_wins_over_a_broken_stream_just_past_it(self):
        # One byte over a cap larger than a single read, then the stream breaks.
        # The cap must be reported, not retried as a dropped connection.
        cap = (1 << 20) + 5
        server = self.serve("chunked-unterminated", body=b"x" * (cap + 1))
        with mock.patch("tap_common.MAX_TEXT_BYTES", cap):
            with self.assertRaisesRegex(tap_common.SyncError, "too large"):
                self.fetcher.text(server.url)
        self.assertEqual(server.connections(), 1)


class FakeHTTPS(urllib.request.HTTPSHandler):
    """Answers https requests from `redirects` (URL to Location) or with an empty 200."""

    def __init__(self, redirects: dict[str, str]) -> None:
        super().__init__()
        self.redirects = redirects
        self.requests: list[tuple[str, str | None]] = []
        self.answers: list[urllib.response.addinfourl] = []

    def https_open(self, req):
        self.requests.append((req.full_url, req.get_header("Authorization")))
        headers = Message()
        location = self.redirects.get(req.full_url)
        if location:
            headers["Location"] = location
        answer = urllib.response.addinfourl(io.BytesIO(b"{}"), headers, req.full_url, 302 if location else 200)
        answer.msg = "Found" if location else "OK"
        self.answers.append(answer)
        return answer


class NoHTTP(urllib.request.HTTPHandler):
    """Fails the test, before any connection, when a plain http request gets past the allowlist."""

    def http_open(self, req):
        raise AssertionError(f"plain http request: {req.full_url}")


class TokenAndAllowlistTests(unittest.TestCase):
    """The real allowlist and redirect handler; the connections are replaced, and no proxy is looked up."""

    def fetch(self, url: str, redirects: dict[str, str] | None = None) -> list[tuple[str, str | None]]:
        """Fetch url with a token; return each (URL, Authorization header) that was sent."""
        self.https = FakeHTTPS(redirects or {})
        build = urllib.request.build_opener
        offline = (urllib.request.ProxyHandler({}), NoHTTP(), self.https)
        try:
            with mock.patch.object(tap_common.urllib.request, "build_opener", lambda *handlers: build(*handlers, *offline)):
                tap_common.Fetcher(token="test-token", retries=1).sha256(url)
        finally:
            for answer in self.https.answers:
                answer.close()
        return self.https.requests

    def test_the_token_is_sent_to_the_github_api_only(self):
        api = "https://api.github.com/repos/x/y/releases"
        self.assertEqual(self.fetch(api), [(api, "Bearer test-token")])
        for url in ("https://github.com/x/y/releases/download/v1/a", "https://pypi.org/pypi/x/json", "https://registry.npmjs.org/x"):
            with self.subTest(url=url):
                self.assertEqual(self.fetch(url), [(url, None)])

    def test_the_token_does_not_follow_a_redirect(self):
        api, target = "https://api.github.com/repos/x/y/tarball/v1", "https://codeload.github.com/x/y/legacy.tar.gz/v1"
        self.assertEqual(self.fetch(api, {api: target}), [(api, "Bearer test-token"), (target, None)])

    def test_a_later_redirect_off_the_allowlist_is_never_requested(self):
        first, second = "https://github.com/x/y/releases/download/v1/a", "https://objects.githubusercontent.com/a"
        for target in ("https://evil.example/a", "http://github.com/a", "https://github.com.evil.example/a"):
            with self.subTest(target=target):
                with self.assertRaisesRegex(tap_common.SyncError, "non-allowlisted location"):
                    self.fetch(first, {first: second, second: target})
                self.assertEqual([url for url, _ in self.https.requests], [first, second])

    def test_urls_that_only_resemble_an_allowed_host_are_refused(self):
        for url in (
            "http://github.com/a",
            "https://github.com.evil.example/a",
            "https://github.com@evil.example/a",
            "https://evil.example/github.com/a",
            "https://evil-github.com/a",
            "file:///etc/hosts",
            "//github.com/a",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(tap_common.SyncError, "non-allowlisted location"):
                    self.fetch(url)
                self.assertEqual(self.https.requests, [])


if __name__ == "__main__":
    unittest.main()
