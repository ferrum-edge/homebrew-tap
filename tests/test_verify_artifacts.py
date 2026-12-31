"""Offline tests for which products verify-artifacts.py checks.

Run with: python3 -I -m unittest discover -s tests -v
Locks live in a scratch directory, and downloads and attestation checks are
replaced, so nothing touches the network.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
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
        def fake_download(fetcher, url, *args):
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


class FakeResponse(io.BytesIO):
    """An HTTP response of `body` that breaks off after `sent` bytes."""

    def __init__(self, body: bytes, sent: int | None = None) -> None:
        super().__init__(body[:sent])
        self.headers = {"Content-Length": str(len(body))}


class ArtifactBytesTests(unittest.TestCase):
    """#36: only an attestation check needs the artifact on disk."""

    BODY = b"artifact bytes" * 1000
    URL = "https://github.com/ferrum-edge/ferrum-edge/releases/download/v9.9.9/ferrum-edge-linux-x86_64"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.temp_dirs = 0
        self.attested: list[bytes] = []
        self.opened: list[str] = []

        real_temp_dir = tempfile.TemporaryDirectory

        def temp_dir(*args, **kwargs):
            self.temp_dirs += 1
            return real_temp_dir(*args, **kwargs)

        for target, name, value in (
            (tap_common, "LOCK_DIR", self.tmp),
            (tap_common.time, "sleep", lambda seconds: None),
            (verify.tempfile, "TemporaryDirectory", temp_dir),
            (verify, "verify_attestation", self.record_attestation),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record_attestation(self, path, *args):
        self.attested.append(path.read_bytes())

    def run_cli(self, responses, *argv, attested=False, files=None, **fields):
        """Verify a one-artifact lock (plus `files`, checked after it) against the scripted responses, through the real Fetcher."""
        item = {"asset": "ferrum-edge-linux-x86_64", "url": self.URL, "sha256": hashlib.sha256(self.BODY).hexdigest(),
                "size": len(self.BODY), "attested": attested, **fields}
        lock = {"repository": "ferrum-edge/ferrum-edge", "tag": "v9.9.9", "commit": "a" * 40, "artifacts": {"linux_x86_64": item}, "files": files or {}}
        (self.tmp / "ferrum-edge.json").write_text(json.dumps(lock))
        queue = list(responses)

        class Opener:
            def open(_, request, timeout=None):
                self.opened.append(request.full_url)
                return queue.pop(0)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(tap_common.urllib.request, "build_opener", lambda *handlers: Opener()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = verify.main(["--product", "ferrum-edge", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_a_digest_only_artifact_is_hashed_without_a_file(self):
        code, out, err = self.run_cli([FakeResponse(self.BODY)])
        self.assertEqual(code, 0, err)
        self.assertIn(f"OK {hashlib.sha256(self.BODY).hexdigest()}\n", out)
        self.assertEqual((self.temp_dirs, self.attested), (0, []))

    def test_a_retried_transfer_is_hashed_from_the_start_without_a_file(self):
        code, _, err = self.run_cli([FakeResponse(self.BODY, sent=100), FakeResponse(self.BODY)])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(self.temp_dirs, 0)

    def test_an_attested_artifact_hands_the_hashed_bytes_to_the_attestation_check(self):
        code, out, err = self.run_cli([FakeResponse(self.BODY, sent=100), FakeResponse(self.BODY)], attested=True)
        self.assertEqual(code, 0, err)
        self.assertIn("(attestation verified)", out)
        self.assertEqual((self.temp_dirs, self.attested), (1, [self.BODY]))

    def test_an_oversized_stream_is_dropped_one_byte_past_the_locked_size(self):
        body = FakeResponse(self.BODY)
        position = []
        body.close = lambda: position.append(body.tell())
        code, _, err = self.run_cli([body], size=10)
        self.assertEqual(code, 1)
        self.assertIn("larger than the 10 bytes", err)
        self.assertEqual((position, len(self.opened)), ([11], 1), "read no further, and not retried")

    def test_a_malformed_locked_size_fails_that_item_only(self):
        good = {"url": self.URL + ".good", "sha256": hashlib.sha256(self.BODY).hexdigest(), "size": len(self.BODY)}
        for size in (None, str(len(self.BODY)), -2, True):
            for attested in (False, True):
                with self.subTest(size=size, attested=attested):
                    self.opened.clear()
                    code, out, err = self.run_cli([FakeResponse(self.BODY)], attested=attested, files={"license": good}, size=size)
                    self.assertEqual(code, 1)
                    self.assertEqual(self.opened, [good["url"]], "nothing is read without a valid limit")
                    self.assertIn("file license: OK", out)
                    self.assertIn(f"FAILED: the locked size must be a non-negative integer, not {size!r}", err)

    def test_wrong_bytes_fail_with_or_without_an_attestation(self):
        changed = b"X" + self.BODY[1:]
        for attested in (False, True):
            for label, responses, fields, message in (
                ("changed", [FakeResponse(changed)], {}, "downloaded digest"),
                ("size", [FakeResponse(self.BODY)], {"size": len(self.BODY) + 1}, "lock says"),
                ("oversized", [FakeResponse(self.BODY)], {"size": len(self.BODY) - 1}, "artifact is larger than"),
                ("truncated", [FakeResponse(self.BODY, sent=100) for _ in range(3)], {}, "connection closed after 100 of"),
            ):
                with self.subTest(case=label, attested=attested):
                    code, out, err = self.run_cli(responses, attested=attested, **fields)
                    self.assertEqual(code, 1)
                    self.assertIn(message, err)
                    self.assertNotIn("OK", out)
                    self.assertEqual(self.attested, [], "nothing unverified reaches the attestation check")


GH_STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$GH_RECORD"
if [ "$GH_EXIT" != 0 ]; then echo "no matching attestation" >&2; fi
exit "$GH_EXIT"
"""


class AttestationCommandTests(unittest.TestCase):
    """verify_attestation itself, against a stub `gh` that records its arguments."""

    REPOSITORY, TAG, COMMIT = "ferrum-edge/ferrum-edge", "v9.9.9", "a" * 40

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.record = self.tmp / "record"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def install_gh(self):
        gh = self.bin / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)

    def verify(self, *extra, exit_code=0):
        env = {"PATH": str(self.bin), "GH_RECORD": str(self.record), "GH_EXIT": str(exit_code)}
        with mock.patch.dict(os.environ, env):
            verify.verify_attestation(self.tmp / "artifact", self.REPOSITORY, self.TAG, self.COMMIT, *extra)
        return self.record.read_text().splitlines()

    def test_the_attestation_is_bound_to_the_repository_tag_and_commit(self):
        self.install_gh()
        command = ["attestation", "verify", str(self.tmp / "artifact"), "--repo", self.REPOSITORY,
                   "--source-ref", "refs/tags/v9.9.9", "--source-digest", self.COMMIT]
        self.assertEqual(self.verify(), command)
        workflow = "ferrum-edge/ferrum-edge/.github/workflows/release.yml"
        self.assertEqual(self.verify(workflow), [*command, "--signer-workflow", workflow])

    def test_a_refused_attestation_is_an_error_with_the_reason(self):
        self.install_gh()
        with self.assertRaisesRegex(tap_common.SyncError, "attestation verification failed: no matching attestation"):
            self.verify(exit_code=1)

    def test_a_missing_gh_is_an_error_not_a_skip(self):
        with self.assertRaisesRegex(tap_common.SyncError, "gh CLI is required"):
            self.verify()

    def test_the_cli_fails_an_artifact_whose_attestation_is_refused(self):
        self.install_gh()
        body = b"artifact bytes"
        item = {"asset": "edge", "url": "https://github.com/a", "sha256": hashlib.sha256(body).hexdigest(), "size": len(body), "attested": True}
        lock = {"repository": self.REPOSITORY, "tag": self.TAG, "commit": self.COMMIT, "artifacts": {"linux_x86_64": item}}
        (self.tmp / "ferrum-edge.json").write_text(json.dumps(lock))
        for exit_code, expected in ((0, 0), (1, 1)):
            out, err = io.StringIO(), io.StringIO()
            env = {"PATH": str(self.bin), "GH_RECORD": str(self.record), "GH_EXIT": str(exit_code)}
            with self.subTest(gh=exit_code), mock.patch.dict(os.environ, env), \
                    mock.patch.object(tap_common, "LOCK_DIR", self.tmp), \
                    mock.patch.object(tap_common.Fetcher, "fetch", lambda _, url, accept, consume: consume(io.BytesIO(body))), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(verify.main(["--product", "ferrum-edge"]), expected)
                self.assertEqual("(attestation verified)" in out.getvalue(), expected == 0)
                self.assertEqual("FAILED: attestation verification failed" in err.getvalue(), expected == 1)


if __name__ == "__main__":
    unittest.main()
