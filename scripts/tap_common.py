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
import struct
import tarfile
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
MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024
MAX_ELF_BYTES = 512 * 1024 * 1024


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

    def download(self, url: str, dest: Path) -> tuple[str, int]:
        """Save the body to dest and return its SHA-256 and size."""
        digest = hashlib.sha256()
        size = 0
        with self._open(url, accept="application/octet-stream") as response, dest.open("wb") as out:
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > MAX_ARTIFACT_BYTES:
                    raise SyncError(f"artifact too large: {url}")
                digest.update(chunk)
                out.write(chunk)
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


# --------------------------------------------------------------------------
# glibc floor of a Linux executable
# --------------------------------------------------------------------------

ELF_MAGIC = b"\x7fELF"
SHT_GNU_VERNEED = 0x6FFFFFFE
VER_FLG_WEAK = 0x2
GLIBC_VERSION_RE = re.compile(r"^GLIBC_(\d+(?:\.\d+)+)$")
# Version names glibc uses for loader ABI markers rather than symbol sets, with
# the release that introduced each. Any other GLIBC_* name is refused, so a new
# marker cannot slip under the floor unnoticed.
GLIBC_ABI_MARKERS = {"GLIBC_ABI_DT_RELR": (2, 36)}
GLIBC_FLOOR_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def _elf_glibc_versions(data: bytes, what: str) -> set[tuple[int, ...]]:
    """Return the GLIBC_x.y versions an ELF file requires (its .gnu.version_r).

    Weak references are left out: the dynamic loader starts a program whose
    weak version needs are missing (it only leaves those symbols unbound), so
    they do not raise the floor. Reads the file as data; nothing is executed.
    """
    try:
        elf_class, encoding = data[4], data[5]
        end = {1: "<", 2: ">"}.get(encoding)
        if end is None:
            raise SyncError(f"{what}: unknown ELF data encoding {encoding}")
        if elf_class == 2:
            shoff, = struct.unpack_from(end + "Q", data, 0x28)
            shentsize, shnum = struct.unpack_from(end + "HH", data, 0x3A)
            header = end + "IIQQQQIIQQ"
        elif elf_class == 1:
            shoff, = struct.unpack_from(end + "I", data, 0x20)
            shentsize, shnum = struct.unpack_from(end + "HH", data, 0x2E)
            header = end + "IIIIIIIIII"
        else:
            raise SyncError(f"{what}: unknown ELF class {elf_class}")
        if shoff == 0:
            raise SyncError(f"{what}: ELF file has no section headers")
        if shentsize < struct.calcsize(header):
            raise SyncError(f"{what}: ELF section header entries are too small")

        def section(index: int) -> tuple[int, int, int, int, int]:
            fields = struct.unpack_from(header, data, shoff + index * shentsize)
            # sh_type, sh_offset, sh_size, sh_link, sh_info
            return fields[1], fields[4], fields[5], fields[6], fields[7]

        if shnum == 0:
            # More sections than fit in e_shnum: the count is in section 0.
            shnum = section(0)[2]
        if shoff + shnum * shentsize > len(data):
            raise SyncError(f"{what}: ELF section headers run past the end of the file")

        found: set[tuple[int, ...]] = set()
        for index in range(shnum):
            sh_type, offset, size, link, info = section(index)
            if sh_type != SHT_GNU_VERNEED:
                continue
            if link >= shnum or offset + size > len(data):
                raise SyncError(f"{what}: malformed .gnu.version_r section")
            _, str_offset, str_size, _, _ = section(link)
            if str_offset + str_size > len(data):
                raise SyncError(f"{what}: malformed dynamic string table")
            strings = data[str_offset : str_offset + str_size]
            entry = offset
            for _ in range(info):
                _, aux_count, _, aux_offset, next_entry = struct.unpack_from(end + "HHIII", data, entry)
                aux = entry + aux_offset
                for _ in range(aux_count):
                    _, flags, _, name, next_aux = struct.unpack_from(end + "IHHII", data, aux)
                    stop = strings.find(b"\0", name)
                    if name >= len(strings) or stop < 0:
                        raise SyncError(f"{what}: version name outside the dynamic string table")
                    version = strings[name:stop].decode("ascii", "replace")
                    if version.startswith("GLIBC_") and not flags & VER_FLG_WEAK:
                        match = GLIBC_VERSION_RE.match(version)
                        if match:
                            found.add(tuple(int(part) for part in match.group(1).split(".")))
                        elif version in GLIBC_ABI_MARKERS:
                            found.add(GLIBC_ABI_MARKERS[version])
                        else:
                            raise SyncError(f"{what}: unknown glibc version requirement {version}")
                    if next_aux == 0:
                        break
                    aux += next_aux
                if next_entry == 0:
                    break
                entry += next_entry
        return found
    except (struct.error, IndexError) as err:
        raise SyncError(f"{what}: malformed ELF file ({err})") from err


def glibc_floor(path: Path) -> str | None:
    """Return the newest glibc version that a Linux artifact requires.

    The artifact is either an ELF executable or a tar archive; for an archive
    every ELF file in it counts. Returns None when nothing in it requires a
    versioned glibc symbol (for example a static or musl build).
    """
    found: set[tuple[int, ...]] = set()
    with path.open("rb") as handle:
        magic = handle.read(4)
    if magic == ELF_MAGIC:
        if path.stat().st_size > MAX_ELF_BYTES:
            raise SyncError(f"{path.name}: ELF file too large to inspect")
        found |= _elf_glibc_versions(path.read_bytes(), path.name)
    elif tarfile.is_tarfile(path):
        with tarfile.open(path, "r:*") as archive:
            for member in archive:
                if not member.isreg():
                    continue
                if member.size > MAX_ELF_BYTES:
                    raise SyncError(f"{path.name}: {member.name} too large to inspect")
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                with handle:
                    data = handle.read()
                if data[:4] == ELF_MAGIC:
                    found |= _elf_glibc_versions(data, f"{path.name}:{member.name}")
    else:
        raise SyncError(f"{path.name}: neither an ELF executable nor a tar archive")
    if not found:
        return None
    return ".".join(str(part) for part in max(found))
