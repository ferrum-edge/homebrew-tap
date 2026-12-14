"""Shared helpers for the Ferrum Edge Homebrew tap scripts.

Standard library only, so every script runs on a stock GitHub runner or a
developer machine without installing anything. Network access goes through
``Fetcher`` so tests can substitute recorded fixtures.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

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


# What a per-product loop reports instead of stopping. Fetcher lets HTTP 404
# and 410 through as HTTPError so optional lookups (json_or_none) can treat a
# missing resource as absent; anywhere else they mean a required resource is
# missing, which fails that product only.
PRODUCT_ERRORS = (SyncError, urllib.error.HTTPError)


def failure_message(err: Exception) -> str:
    """One line for a PRODUCT_ERRORS failure; an HTTPError names its URL."""
    if isinstance(err, urllib.error.HTTPError):
        err.close()
        return f"{err.url}: HTTP {err.code} {err.reason}"
    return str(err)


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

    def _open(self, url: str, accept: str | None = None):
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
                response = urllib.request.build_opener(_AllowlistRedirect()).open(request, timeout=60)
                return response
            except urllib.error.HTTPError as err:
                if err.code in (404, 410):
                    raise
                last = err
            except (urllib.error.URLError, TimeoutError) as err:
                last = err
            time.sleep(2**attempt)
        raise SyncError(f"could not fetch {url}: {last}")

    def json(self, url: str) -> Any:
        with self._open(url, accept="application/vnd.github+json") as response:
            body = response.read(MAX_JSON_BYTES + 1)
        if len(body) > MAX_JSON_BYTES:
            raise SyncError(f"response too large: {url}")
        return json.loads(body)

    def json_or_none(self, url: str) -> Any:
        try:
            return self.json(url)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise SyncError(f"{url}: HTTP {err.code}") from err

    def text(self, url: str) -> str:
        with self._open(url, accept="application/octet-stream") as response:
            body = response.read(MAX_TEXT_BYTES + 1)
        if len(body) > MAX_TEXT_BYTES:
            raise SyncError(f"checksum or evidence file too large: {url}")
        return body.decode("utf-8")

    def sha256(self, url: str) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with self._open(url, accept="application/octet-stream") as response:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size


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
