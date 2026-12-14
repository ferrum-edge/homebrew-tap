#!/usr/bin/env python3
"""Download every artifact a release lock names and verify it byte for byte.

The sync step trusts GitHub's server-side asset digest after checking it
against the checksum the release publishes. This step closes the remaining
gap: it downloads the bytes and hashes them itself, verifies GitHub artifact
attestations with `gh attestation verify` wherever the lock records one, and
checks source archives, license files and Python resources the same way.

It never executes what it downloads, so it is safe to run in any job.
Exit 0 when everything matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tap_common import PLATFORMS, Fetcher, SyncError, load_lock, load_products  # noqa: E402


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


def download(fetcher: Fetcher, url: str, dest: Path) -> tuple[str, int]:
    def consume(body) -> tuple[str, int]:
        # Each attempt starts the file and the digest again.
        digest = hashlib.sha256()
        with dest.open("wb") as out:
            while chunk := body.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest(), body.size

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--product", action="append", help="formula to verify (repeatable; default: all)")
    parser.add_argument("--platform", action="append", choices=PLATFORMS, help="limit binary artifacts to these platforms")
    args = parser.parse_args(argv)

    products = load_products()
    platforms = set(args.platform or PLATFORMS)
    fetcher = Fetcher()
    failed = False
    for formula in args.product or sorted(products):
        lock = load_lock(formula)
        if lock is None:
            print(f"{formula}: no lock, skipped")
            continue
        for label, item in entries(lock, platforms):
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "artifact"
                    digest, size = download(fetcher, item["url"], path)
                    if digest != item["sha256"]:
                        raise SyncError(f"downloaded digest {digest} != locked {item['sha256']}")
                    if "size" in item and size != item["size"]:
                        raise SyncError(f"downloaded {size} bytes, lock says {item['size']}")
                    if item.get("attested"):
                        verify_attestation(
                            path, lock["repository"], lock["tag"], lock["commit"], products[formula].get("attestation_signer_workflow")
                        )
                print(f"{formula} {label}: OK {digest}" + (" (attestation verified)" if item.get("attested") else ""))
            except SyncError as err:
                failed = True
                print(f"{formula} {label}: FAILED: {err}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
