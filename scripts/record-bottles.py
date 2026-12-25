#!/usr/bin/env python3
"""Record bottles built by `brew bottle --json` in a formula's release lock.

The bottle-build workflow builds bottles with Homebrew's own tooling
(`brew install --build-bottle` then `brew bottle --json`), uploads them to a
GitHub release of this tap, and runs this script with the JSON files. The
script copies the bottle digests and cellar values into
manifests/releases/<formula>.json; scripts/generate-formulae.py then renders
the `bottle do` block. Keeping bottle data in the lock means a regenerated
formula never loses it, and a version bump drops stale bottles automatically.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tap_common import SHA256_RE, SyncError, load_lock, load_products, write_lock  # noqa: E402


def collect(paths: list[Path], formula: str, version: str) -> tuple[dict, int]:
    files: dict[str, dict] = {}
    rebuild = None
    for path in paths:
        data = json.loads(path.read_text())
        for full_name, info in data.items():
            if full_name.rsplit("/", 1)[-1] != formula:
                raise SyncError(f"{path} describes {full_name}, not {formula}")
            if info["formula"]["pkg_version"] != version:
                raise SyncError(f"{path} is for {info['formula']['pkg_version']}, lock is {version}")
            bottle = info["bottle"]
            declared = bottle.get("rebuild", 0)
            if type(declared) is not int or declared < 0:
                raise SyncError(f"{path}: rebuild must be a non-negative integer, not {declared!r}")
            rebuild = declared if rebuild is None else rebuild
            if declared != rebuild:
                raise SyncError("bottles disagree on rebuild number")
            for tag, tag_info in bottle["tags"].items():
                digest = tag_info["sha256"]
                if not SHA256_RE.match(digest):
                    raise SyncError(f"{path}: bad digest for {tag}")
                cellar = bottle.get("cellar") if tag_info.get("cellar") is None else tag_info["cellar"]
                # `filename` is the name Homebrew requests from root_url;
                # `local_filename` (with `--`) is only the name on disk. Homebrew
                # derives it from the formula's `rebuild`, so any other suffix
                # would publish a file that no install ever asks for.
                remote = tag_info.get("filename") or ""
                expected = f"{formula}-{version}.{tag}.bottle{f'.{declared}' if declared else ''}.tar.gz"
                if remote != expected:
                    raise SyncError(f"{path}: missing or unexpected download filename {remote!r} for {tag}, expected {expected!r}")
                files[tag] = {"cellar": str(cellar), "sha256": digest, "filename": remote}
    if not files:
        raise SyncError("no bottles found")
    return files, rebuild or 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("formula")
    parser.add_argument("--root-url", required=True, help="https URL of the release that hosts the bottle files")
    parser.add_argument("json", nargs="+", type=Path, help="files written by `brew bottle --json`")
    args = parser.parse_args(argv)
    if not args.root_url.startswith("https://github.com/ferrum-edge/homebrew-tap/releases/download/"):
        parser.error("bottles must be hosted on this tap's GitHub releases")
    products = load_products()
    if not products.get(args.formula, {}).get("bottles"):
        parser.error(f"{args.formula} does not render bottles (set \"bottles\": true in manifests/products.json)")
    lock = load_lock(args.formula)
    if lock is None:
        parser.error(f"no lock for {args.formula}")
    try:
        files, rebuild = collect(args.json, args.formula, lock["version"])
    except SyncError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    previous = lock.get("bottle") if lock.get("bottle", {}).get("version") == lock["version"] else None
    merged = dict(previous["files"]) if previous and previous.get("rebuild", 0) == rebuild and previous["root_url"] == args.root_url else {}
    merged.update(files)
    lock["bottle"] = {"version": lock["version"], "root_url": args.root_url, "rebuild": rebuild, "files": merged}
    changed = write_lock(args.formula, lock)
    print(f"{args.formula}: {'recorded' if changed else 'unchanged'} bottles for {', '.join(sorted(merged))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
