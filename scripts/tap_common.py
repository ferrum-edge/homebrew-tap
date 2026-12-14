"""Shared helpers for the Ferrum Edge Homebrew tap scripts.

Standard library only, so every script runs on a stock GitHub runner or a
developer machine without installing anything. Network access goes through
``Fetcher`` so tests can substitute recorded fixtures.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, TypeVar

ROOT = Path(__file__).resolve().parent.parent
PRODUCTS_PATH = ROOT / "manifests" / "products.json"
LOCK_DIR = ROOT / "manifests" / "releases"
FORMULA_DIR = ROOT / "Formula"
TEMPLATE_DIR = ROOT / "scripts" / "templates"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
PLATFORMS = ("macos_arm64", "macos_x86_64", "linux_arm64", "linux_x86_64")

# Hosts the scripts may download from. Anything else is refused, so a
# compromised release body or manifest cannot redirect ingestion elsewhere.
ALLOWED_HOSTS = {
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "pypi.org",
    "files.pythonhosted.org",
}

USER_AGENT = "ferrum-edge-homebrew-tap-sync/1"
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024


class SyncError(Exception):
    """A release failed validation; nothing should be written for it."""


def parse_version(text: str) -> tuple[int, int, int]:
    match = SEMVER_RE.match(text)
    if not match:
        raise SyncError(f"not a stable X.Y.Z version: {text!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def require_sha256(value: str, what: str) -> str:
    value = value.strip().lower()
    if not SHA256_RE.match(value):
        raise SyncError(f"{what}: not a SHA-256 hex digest: {value!r}")
    return value


def check_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise SyncError(f"refusing to fetch from a non-allowlisted location: {url}")


class Fetcher:
    """HTTPS access with an allowlist, size caps, retries and optional token.

    The GitHub token is sent only to api.github.com. Downloads follow
    redirects, and every hop must stay on the allowlist.
    """

    def __init__(self, token: str | None = None, retries: int = 3) -> None:
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self.retries = retries

    def fetch(self, url: str, accept: str | None, consume: Callable[["Body"], T]) -> T:
        """Open url and return consume(body), retrying transport failures.

        The body is read inside the retry, so a connection that is reset or
        closed before the status line, or part way through the body, is retried
        like a timeout. HTTP 404 and 410 propagate as HTTPError (json_or_none
        relies on it); other HTTP errors are retried. A SyncError raised by
        consume (a size cap, say) is not retried. Once the attempts run out the
        last failure is raised as a SyncError, which every caller handles.
        """
        check_url(url)
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        if self.token and urllib.parse.urlparse(url).hostname == "api.github.com":
            headers["Authorization"] = f"Bearer {self.token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.build_opener(_AllowlistRedirect()).open(request, timeout=60) as response:
                    return consume(Body(response))
            except urllib.error.HTTPError as err:
                if err.code in (404, 410):
                    raise
                err.close()
                last = err
            except (OSError, http.client.HTTPException) as err:
                # URLError and TimeoutError are OSErrors, and so are the
                # connection resets and RemoteDisconnected that getresponse()
                # raises without wrapping them in URLError.
                last = err
            time.sleep(2**attempt)
        raise SyncError(f"could not fetch {url}: {last}")

    def json(self, url: str) -> Any:
        body = self.fetch(url, "application/vnd.github+json", lambda b: b.read_all(MAX_JSON_BYTES, f"response too large: {url}"))
        return json.loads(body)

    def json_or_none(self, url: str) -> Any:
        try:
            return self.json(url)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise SyncError(f"{url}: HTTP {err.code}") from err

    def text(self, url: str) -> str:
        body = self.fetch(url, "application/octet-stream", lambda b: b.read_all(MAX_TEXT_BYTES, f"checksum or evidence file too large: {url}"))
        return body.decode("utf-8")

    def sha256(self, url: str) -> tuple[str, int]:
        def consume(body: Body) -> tuple[str, int]:
            digest = hashlib.sha256()
            while chunk := body.read(1 << 20):
                digest.update(chunk)
            return digest.hexdigest(), body.size

        return self.fetch(url, "application/octet-stream", consume)


T = TypeVar("T")


class Body:
    """A response body that notices when the connection ends too early.

    HTTPResponse.read(n) returns short data, without raising, when the server
    closes the connection before the Content-Length it announced. Reaching the
    end of the stream short of that length raises ConnectionError here, so
    Fetcher.fetch retries it instead of handing on a truncated body.
    """

    def __init__(self, response: Any) -> None:
        self._response = response
        self.size = 0
        length = (response.headers.get("Content-Length") or "").strip()
        self.length = int(length) if length.isdigit() else None

    def read(self, amount: int) -> bytes:
        chunk = self._response.read(amount)
        self.size += len(chunk)
        if not chunk and self.length is not None and self.size < self.length:
            raise ConnectionError(f"connection closed after {self.size} of {self.length} bytes")
        return chunk

    def read_all(self, limit: int, too_large: str) -> bytes:
        """Read to the end; raise SyncError(too_large) past limit bytes."""
        parts = []
        # Never ask for more than one byte past the cap, so an oversized body
        # is refused as soon as that byte arrives, even if the stream breaks
        # right after it.
        while chunk := self.read(min(1 << 20, limit + 1 - self.size)):
            parts.append(chunk)
            if self.size > limit:
                raise SyncError(too_large)
        return b"".join(parts)


class _AllowlistRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 - stdlib signature
        check_url(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            # Never forward the API token to a redirect target.
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def load_products() -> dict[str, dict[str, Any]]:
    data = json.loads(PRODUCTS_PATH.read_text())
    if data.get("schema_version") != 1:
        raise SyncError("manifests/products.json: unsupported schema_version")
    return data["products"]


def lock_path(formula: str) -> Path:
    return LOCK_DIR / f"{formula}.json"


def load_lock(formula: str) -> dict[str, Any] | None:
    path = lock_path(formula)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def write_lock(formula: str, data: dict[str, Any]) -> bool:
    """Write the lock file; return True when its content changed."""
    path = lock_path(formula)
    text = dump_json(data)
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return True
