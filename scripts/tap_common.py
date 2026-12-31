"""Shared helpers for the Ferrum Edge Homebrew tap scripts.

Standard library only, so every script runs on a stock GitHub runner or a
developer machine without installing anything. Network access goes through
``Fetcher`` so tests can substitute recorded fixtures.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import lzma
import os
import re
import struct
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Callable, TypeVar

ROOT = Path(__file__).resolve().parent.parent
PRODUCTS_PATH = ROOT / "manifests" / "products.json"
LOCK_DIR = ROOT / "manifests" / "releases"
FORMULA_DIR = ROOT / "Formula"
TEMPLATE_DIR = ROOT / "scripts" / "templates"

# \Z, not $: $ also matches before a trailing newline.
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
# No leading zeros (SemVer 2.0.0 section 2): 01.2.3 would be locked as 1.2.3, which its tag does not name.
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z", re.ASCII)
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
    "registry.npmjs.org",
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
    """One line for a PRODUCT_ERRORS failure; an HTTPError names its URL.

    The text may quote upstream data. Characters that a UTF-8 stream cannot
    hold (lone surrogates, which JSON can spell) are escaped, so reporting one
    product's failure never stops the next product.
    """
    if isinstance(err, urllib.error.HTTPError):
        err.close()
        return f"{err.url}: HTTP {err.code} {err.reason}"
    return str(err).encode("utf-8", "backslashreplace").decode("utf-8")


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not a JSON number")


def parse_json(data: str | bytes, what: str) -> Any:
    """Parse JSON from outside the tap; anything that is not JSON fails that product only."""
    try:
        # json.loads would also accept UTF-16, UTF-32, NaN and Infinity.
        text = data.decode("utf-8") if isinstance(data, bytes) else data
        return json.loads(text, parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as err:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise SyncError(f"{what}: not valid JSON: {err}") from err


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

    # Where sync-releases.py --verify --keep-downloads leaves admitted artifacts.
    keep_dir: Path | None = None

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
        return parse_json(body, url)

    def json_or_none(self, url: str) -> Any:
        try:
            data = self.json(url)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise SyncError(f"{url}: HTTP {err.code}") from err
        if data is None:  # a literal null is an answer, not a missing resource
            raise SyncError(f"{url}: unexpected null response")
        return data

    def text(self, url: str) -> str:
        body = self.fetch(url, "application/octet-stream", lambda b: b.read_all(MAX_TEXT_BYTES, f"checksum or evidence file too large: {url}"))
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError as err:
            raise SyncError(f"{url}: not UTF-8 text: {err}") from err

    def sha256(self, url: str) -> tuple[str, int]:
        def consume(body: Body) -> tuple[str, int]:
            digest = hashlib.sha256()
            while chunk := body.read(1 << 20):
                digest.update(chunk)
            return digest.hexdigest(), body.size

        return self.fetch(url, "application/octet-stream", consume)

    def download(self, url: str, dest: Path) -> tuple[str, int]:
        """Save the body to dest and return its SHA-256 and size.

        Each attempt rewrites dest and restarts the digest, so a retried
        transfer never leaves bytes from an earlier, broken attempt.
        """

        def consume(body: Body) -> tuple[str, int]:
            digest = hashlib.sha256()
            with dest.open("wb") as out:
                # Never ask for more than one byte past the cap.
                while chunk := body.read(min(1 << 20, MAX_ARTIFACT_BYTES + 1 - body.size)):
                    if body.size > MAX_ARTIFACT_BYTES:
                        raise SyncError(f"artifact too large: {url}")
                    digest.update(chunk)
                    out.write(chunk)
            return digest.hexdigest(), body.size

        return self.fetch(url, "application/octet-stream", consume)


def kept_download(directory: Path, url: str) -> Path:
    """Where a download of url is kept in directory, so another script can find it.

    The name says only which URL the bytes came from. Whoever reads the file
    must hash it and compare it with the lock, as for a new download.
    """
    return directory / hashlib.sha256(url.encode()).hexdigest()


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


# --------------------------------------------------------------------------
# glibc floor of a Linux executable
# --------------------------------------------------------------------------

ELF_MAGIC = b"\x7fELF"
SHT_GNU_VERNEED = 0x6FFFFFFE
VER_FLG_WEAK = 0x2
GLIBC_VERSION_RE = re.compile(r"^GLIBC_(\d+(?:\.\d+)+)\Z")
# Version names glibc uses for loader ABI markers rather than symbol sets, with
# the release that introduced each. Any other GLIBC_* name is refused, so a new
# marker cannot slip under the floor unnoticed.
GLIBC_ABI_MARKERS = {"GLIBC_ABI_DT_RELR": (2, 36)}
GLIBC_FLOOR_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?\Z")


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
            # tarfile stops at the end-of-archive marker. Read on to the end of the
            # file, so that a compressed stream that was cut off there is refused.
            try:
                while archive.fileobj.read(1 << 20):
                    pass
            except (OSError, EOFError, lzma.LZMAError, zlib.error) as err:
                raise SyncError(f"{path.name}: damaged archive ({err})") from err
    else:
        raise SyncError(f"{path.name}: neither an ELF executable nor a tar archive")
    if not found:
        return None
    return ".".join(str(part) for part in max(found))
