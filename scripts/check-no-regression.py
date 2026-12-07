#!/usr/bin/env python3
"""Fail if a change would move any formula to a lower version than the base.

Usage: check-no-regression.py <base-git-ref>
Compares every manifests/releases/<formula>.json in the working tree with the
same file at the base revision. Downgrades, and deleting a lock, are refused;
new products and upgrades pass.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tap_common import LOCK_DIR, SyncError, parse_version  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def base_locks(base: str) -> dict[str, dict]:
    names = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "--name-only", f"{base}:manifests/releases"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    locks = {}
    for name in names:
        if name.endswith(".json"):
            text = subprocess.run(
                ["git", "-C", str(ROOT), "show", f"{base}:manifests/releases/{name}"],
                capture_output=True, text=True, check=True,
            ).stdout
            locks[name[:-5]] = json.loads(text)
    return locks


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    failed = False
    for formula, old in sorted(base_locks(argv[0]).items()):
        path = LOCK_DIR / f"{formula}.json"
        if not path.exists():
            print(f"{formula}: lock deleted (was {old['version']})", file=sys.stderr)
            failed = True
            continue
        new = json.loads(path.read_text())
        try:
            if parse_version(new["version"]) < parse_version(old["version"]):
                print(f"{formula}: {old['version']} -> {new['version']} is a downgrade", file=sys.stderr)
                failed = True
            else:
                print(f"{formula}: {old['version']} -> {new['version']}")
        except SyncError as err:
            print(f"{formula}: {err}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
