"""End-to-end tests for check-no-regression.py, the CI gate against version downgrades.

Run with: python3 -I -m unittest discover -s tests -v
Each test copies the script into a scratch Git repository, commits base locks,
edits the working tree and runs the script as CI does. No network access.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class NoRegressionTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo)
        (self.repo / "scripts").mkdir()
        for name in ("check-no-regression.py", "tap_common.py"):
            shutil.copy(ROOT / "scripts" / name, self.repo / "scripts" / name)
        self.locks = self.repo / "manifests" / "releases"
        self.locks.mkdir(parents=True)
        # Keep the developer's Git configuration (signing, hooks) and any outer repository out of it.
        self.env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")

    def lock(self, formula: str, version: str) -> None:
        (self.locks / f"{formula}.json").write_text(json.dumps({"formula": formula, "version": version}))

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        subprocess.run(["git", "-C", str(self.repo), *identity, *args], env=self.env, check=True, capture_output=True)

    def commit_base(self, **versions: str) -> None:
        for formula, version in versions.items():
            self.lock(formula, version)
        self.git("init", "--quiet")
        self.git("add", "manifests")
        self.git("commit", "--quiet", "-m", "base")

    def check(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(self.repo / "scripts" / "check-no-regression.py"), *(args or ("HEAD",))],
            env=self.env, capture_output=True, text=True, timeout=60,
        )

    def test_a_downgrade_is_refused_by_numeric_order(self):
        # As strings "1.9.0" sorts after "1.10.0", so a text comparison would let this through.
        self.commit_base(edge="1.10.0", other="2.0.0")
        self.lock("edge", "1.9.0")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("edge: 1.10.0 -> 1.9.0 is a downgrade", result.stderr)
        self.assertIn("other: 2.0.0 -> 2.0.0", result.stdout, "the other locks are still compared")

    def test_upgrades_equal_versions_and_new_products_pass(self):
        self.commit_base(edge="1.9.0", other="2.0.0")
        self.lock("edge", "1.10.0")
        self.lock("added", "0.1.0")
        result = self.check()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("edge: 1.9.0 -> 1.10.0", result.stdout)

    def test_deleting_a_lock_is_refused(self):
        self.commit_base(edge="1.2.0", other="2.0.0")
        (self.locks / "edge.json").unlink()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("edge: lock deleted (was 1.2.0)", result.stderr)

    def test_a_version_that_is_not_stable_semver_is_refused(self):
        self.commit_base(edge="1.2.0")
        for version in ("1.3.0-rc.1", "v1.3.0", "1.3", ""):
            with self.subTest(version=version):
                self.lock("edge", version)
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("edge: not a stable X.Y.Z version", result.stderr)

    def test_an_unresolvable_base_never_passes(self):
        self.commit_base(edge="1.2.0")
        self.assertNotEqual(self.check("0" * 40).returncode, 0)
        self.assertEqual(self.check("HEAD", "extra").returncode, 2)


if __name__ == "__main__":
    unittest.main()
