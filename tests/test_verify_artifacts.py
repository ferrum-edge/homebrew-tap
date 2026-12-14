"""Offline tests for which products verify-artifacts.py checks.

Run with: python3 -I -m unittest discover -s tests -v
Locks live in a scratch directory, and downloads and attestation checks are
replaced, so nothing touches the network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import tap_common  # noqa: E402

spec = importlib.util.spec_from_file_location("verify_artifacts", ROOT / "scripts" / "verify-artifacts.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class ProductSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(tap_common, "LOCK_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.downloads: list[str] = []

    def add_lock(self, formula: str, lock: dict | None = None) -> dict:
        lock = lock or json.loads((ROOT / "manifests" / "releases" / f"{formula}.json").read_text())
        (self.tmp / f"{formula}.json").write_text(json.dumps(lock))
        return lock

    def run_cli(self, *argv: str):
        def fake_download(fetcher, url, dest):
            # Report exactly the bytes the lock expects, so every entry passes.
            self.downloads.append(url)
            item = next(i for _, i in self.items if i["url"] == url)
            return item["sha256"], item.get("size", 0)

        self.items = [
            entry
            for formula in tap_common.load_products()
            if (lock := tap_common.load_lock(formula))
            for entry in verify.entries(lock, set(tap_common.PLATFORMS))
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(verify, "download", fake_download), \
                mock.patch.object(verify, "verify_attestation", lambda *args: None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = verify.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

    def test_a_misspelt_product_is_a_usage_error_before_any_download(self):
        self.add_lock("ferrum-edge")
        code, _, err = self.run_cli("--product", "ferrum-edeg")
        self.assertEqual(code, 2)
        self.assertIn("unknown product(s): ferrum-edeg", err)
        self.assertEqual(self.downloads, [])

    def test_a_misspelt_name_in_a_list_stops_the_whole_run(self):
        self.add_lock("ferrum-edge")
        code, _, err = self.run_cli("--product", "ferrum-edge", "--product", "ferrum-edeg")
        self.assertEqual(code, 2)
        self.assertIn("ferrum-edeg", err)
        self.assertEqual(self.downloads, [])

    def test_a_requested_product_without_a_lock_fails(self):
        code, out, err = self.run_cli("--product", "ferrum-edge")
        self.assertEqual(code, 1)
        self.assertIn("ferrum-edge: FAILED: no release lock", err)
        self.assertNotIn("skipped", out)
        self.assertEqual(self.downloads, [])

    def test_a_mixed_list_checks_what_it_can_and_still_fails(self):
        lock = self.add_lock("ferrum-migration")
        code, out, err = self.run_cli("--product", "ferrum-migration", "--product", "ferrum-edge")
        self.assertEqual(code, 1)
        self.assertIn("ferrum-edge: FAILED: no release lock", err)
        expected = [item["url"] for _, item in verify.entries(lock, set(tap_common.PLATFORMS))]
        self.assertTrue(expected)
        self.assertEqual(self.downloads, expected, "every Migration entry was still verified")
        self.assertEqual(out.count("ferrum-migration "), len(expected))

    def test_a_requested_product_with_nothing_for_the_platforms_fails(self):
        self.add_lock("ferrum-edge", {"artifacts": {"macos_arm64": {"asset": "a", "url": "https://github.com/a", "sha256": "0" * 64}}})
        code, _, err = self.run_cli("--product", "ferrum-edge", "--platform", "linux_x86_64")
        self.assertEqual(code, 1)
        self.assertIn("ferrum-edge: FAILED: the lock lists nothing to verify", err)
        self.assertEqual(self.downloads, [])

    def test_requested_products_all_verified_succeed(self):
        lock = self.add_lock("ferrum-migration")
        code, _, err = self.run_cli("--product", "ferrum-migration", "--product", "ferrum-migration")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.downloads), len(list(verify.entries(lock, set(tap_common.PLATFORMS)))), "a repeated name is checked once")

    def test_without_product_a_missing_lock_is_still_skipped(self):
        # Bulk runs keep their policy: a catalog entry with no lock yet is skipped.
        self.add_lock("ferrum-migration")
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn("ferrum-edge: no lock, skipped", out)
        self.assertTrue(self.downloads)


if __name__ == "__main__":
    unittest.main()
