#!/usr/bin/env python3
"""Download every artifact a release lock names and verify it byte for byte.

The sync step trusts GitHub's server-side asset digest after checking it
against the checksum the release publishes. This step closes the remaining
gap: it downloads the bytes and hashes them itself, verifies GitHub artifact
attestations with `gh attestation verify` wherever the lock records one, and
checks source archives, license files and Python resources the same way.

It never executes what it downloads, so it is safe to run in any job.
Exit 0 when everything matches, 1 otherwise. Every --product name must be in
the catalog (exit 2 before any download otherwise), and each named product
must have a lock with something to verify for the selected platforms. Without
--product, a catalog entry that has no lock yet is skipped.

With --reuse-downloads DIR, an artifact that `sync-releases.py --verify
--keep-downloads DIR` has just downloaded is read from DIR instead of being
downloaded again. It is hashed here and compared with the lock like any other;
a kept file that does not match fails, with no second download.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tap_common import (  # noqa: E402
    MAX_ARTIFACT_BYTES,
    PLATFORMS,
    PRODUCT_ERRORS,
    Fetcher,
    SyncError,
    failure_message,
    kept_download,
    load_lock,
    load_products,
)


def entries(lock: dict, platforms: set[str]):
    for platform, artifact in sorted(lock.get("artifacts", {}).items()):
        if platform in platforms:
            yield f"{platform} {artifact['asset']}", artifact
    for key, item in sorted(lock.get("files", {}).items()):
        yield f"file {key}", item
    if "source" in lock:
        yield "source", lock["source"]
    for res in lock.get("resources", []):
        yield f"resource {res['name']}", res
    bottle = lock.get("bottle")
    if bottle:
        for tag, item in sorted(bottle["files"].items()):
            yield f"bottle {tag}", {"url": f"{bottle['root_url']}/{item['filename']}", "sha256": item["sha256"]}


def open_kept(path: Path) -> BinaryIO | None:
    """Open a kept download, or return None if there is none.

    Only a regular file is accepted: O_NOFOLLOW refuses a symlink, and
    O_NONBLOCK keeps a FIFO from blocking the open.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise SyncError(f"kept download is not a regular file: {path}")
    return os.fdopen(fd, "rb")


def download(
    fetcher: Fetcher, url: str, dest: Path | None = None, limit: int = MAX_ARTIFACT_BYTES, reuse_dir: Path | None = None
) -> tuple[str, int]:
    """Return the SHA-256 and size of the bytes at url, saving them to dest if given.

    The bytes come from the file kept for url in reuse_dir, if there is one,
    and from the network otherwise. Reading stops one byte past limit.
    """

    def consume(body) -> tuple[str, int]:
        # Each attempt starts the file and the digest again.
        digest, size = hashlib.sha256(), 0
        with dest.open("wb") if dest else contextlib.nullcontext() as out:
            while chunk := body.read(min(1 << 20, limit + 1 - size)):
                size += len(chunk)
                if size > limit:
                    raise SyncError(f"artifact is larger than the {limit} bytes allowed")
                digest.update(chunk)
                if out:
                    out.write(chunk)
        return digest.hexdigest(), size

    if reuse_dir:
        try:
            kept = open_kept(kept_download(reuse_dir, url))
            if kept:
                with kept:
                    return consume(kept)
        except OSError as err:
            raise SyncError(f"cannot read the kept download: {err}") from err
    return fetcher.fetch(url, "application/octet-stream", consume)


def verify_attestation(path: Path, repository: str, tag: str, commit: str, signer_workflow: str | None = None) -> None:
    """Verify the attestation of the exact bytes that were hashed, and require
    that it was produced for this repository, at this release tag and commit,
    and (when the product names one) by its release workflow."""
    if not shutil.which("gh"):
        raise SyncError("gh CLI is required to verify attestations")
    command = ["gh", "attestation", "verify", str(path), "--repo", repository, "--source-ref", f"refs/tags/{tag}", "--source-digest", commit]
    if signer_workflow:
        command += ["--signer-workflow", signer_workflow]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SyncError(f"attestation verification failed: {result.stderr.strip()}")


def check_bytes(item: dict, digest: str, size: int) -> None:
    if digest != item["sha256"]:
        raise SyncError(f"downloaded digest {digest} != locked {item['sha256']}")
    if "size" in item and size != item["size"]:
        raise SyncError(f"downloaded {size} bytes, lock says {item['size']}")


def verify_item(fetcher: Fetcher, item: dict, attest: Callable[[Path], None], reuse_dir: Path | None = None) -> None:
    """Check one locked item; attest(path) runs on the hashed file if the lock records an attestation."""
    limit = item.get("size", MAX_ARTIFACT_BYTES)
    if type(limit) is not int or limit < 0:
        raise SyncError(f"the locked size must be a non-negative integer, not {limit!r}")
    if not item.get("attested"):
        # Only the digest and size matter: hash the stream, keep no copy.
        check_bytes(item, *download(fetcher, item["url"], None, limit, reuse_dir))
        return
    with tempfile.TemporaryDirectory() as tmp:
        # A private copy, so the attestation covers the very bytes that were hashed.
        path = Path(tmp) / "artifact"
        check_bytes(item, *download(fetcher, item["url"], path, limit, reuse_dir))
        attest(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--product", action="append", help="formula to verify (repeatable; default: all)")
    parser.add_argument("--platform", action="append", choices=PLATFORMS, help="limit binary artifacts to these platforms")
    parser.add_argument(
        "--reuse-downloads", type=Path, metavar="DIR", help="read artifacts kept by sync-releases.py --verify --keep-downloads DIR from there"
    )
    args = parser.parse_args(argv)

    products = load_products()
    # Names given with --product must exist, and each must end up checked;
    # without --product, a catalog entry that has no lock yet is skipped.
    requested = list(dict.fromkeys(args.product or []))
    unknown = [name for name in requested if name not in products]
    if unknown:
        parser.error(f"unknown product(s): {', '.join(unknown)}")
    if args.reuse_downloads and not args.reuse_downloads.is_dir():
        parser.error(f"--reuse-downloads: not a directory: {args.reuse_downloads}")
    platforms = set(args.platform or PLATFORMS)
    fetcher = Fetcher()
    failed = False
    for formula in requested or sorted(products):
        lock = load_lock(formula)
        if lock is None:
            if requested:
                failed = True
                print(f"{formula}: FAILED: no release lock; run scripts/sync-releases.py --product {formula} first", file=sys.stderr)
            else:
                print(f"{formula}: no lock, skipped")
            continue
        selected = list(entries(lock, platforms))
        if not selected and requested:
            failed = True
            print(f"{formula}: FAILED: the lock lists nothing to verify for the selected platforms", file=sys.stderr)

        def attest(path: Path) -> None:
            verify_attestation(path, lock["repository"], lock["tag"], lock["commit"], products[formula].get("attestation_signer_workflow"))

        for label, item in selected:
            try:
                verify_item(fetcher, item, attest, args.reuse_downloads)
                print(f"{formula} {label}: OK {item['sha256']}" + (" (attestation verified)" if item.get("attested") else ""))
            except PRODUCT_ERRORS as err:
                failed = True
                print(f"{formula} {label}: FAILED: {failure_message(err)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
