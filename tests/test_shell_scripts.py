"""Argument checks for the shell entry points, run under every Bash on PATH.

Run with: python3 -I -m unittest discover -s tests -v
`brew`, `ruby` and `docker` are replaced by recorders, so nothing is installed,
audited or pulled. macOS ships Bash 3.2 as /bin/bash; with `set -u` it treats
"${empty[@]}" as an unbound variable, which Bash 4.4+ accepts (issue #10).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAP = "ferrum-edge/tap"
ALL_FORMULAE = sorted(p.stem for p in (ROOT / "Formula").glob("*.rb"))

RECORDER = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["RECORD"], "a") as fh:
    fh.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
"""


def bashes() -> list[str]:
    """Every distinct Bash available here: /bin/bash (3.2 on macOS) and the one on PATH."""
    found = []
    for candidate in ("/bin/bash", shutil.which("bash")):
        if candidate and os.access(candidate, os.X_OK):
            real = os.path.realpath(candidate)
            if real not in {os.path.realpath(b) for b in found}:
                found.append(candidate)
    return found


class ShellScriptArguments(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        stubs = self.tmp / "bin"
        stubs.mkdir()
        for name in ("brew", "ruby", "docker"):
            stub = stubs / name
            stub.write_text(RECORDER)
            stub.chmod(0o755)
        self.record = self.tmp / "record.jsonl"
        # brew is a recorder here, so the formula guard tests that load formulae with it are skipped.
        self.env = dict(os.environ, PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}", RECORD=str(self.record), TAP_BREW_TESTS="skip")
        self.assertTrue(bashes(), "no bash found")

    def run_script(self, bash: str, script: str, *args: str, cwd: Path = ROOT) -> list[list[str]]:
        self.record.write_text("")
        proc = subprocess.run(
            # PWD as a shell that entered cwd by that name leaves it: Bash keeps it as the logical path.
            [bash, script, *args], cwd=cwd, env=dict(self.env, PWD=str(cwd)), capture_output=True, text=True, timeout=120
        )
        self.assertEqual(proc.returncode, 0, f"{bash} {script} {args}: {proc.stderr}")
        calls = [json.loads(line) for line in self.record.read_text().splitlines()]
        for call in calls:
            self.assertNotIn("", call, f"{bash}: empty argument in {call}")
        return calls

    def test_validate_formulae_runs_style_audit_and_readall(self):
        cases = [
            ((), ALL_FORMULAE, ["--strict"]),
            (("ferrum-edge",), ["ferrum-edge"], ["--strict"]),
            (("--online",), ALL_FORMULAE, ["--strict", "--online"]),
            (("--online", "ferrum-edge"), ["ferrum-edge"], ["--strict", "--online"]),
        ]
        for bash in bashes():
            for args, formulae, audit_flags in cases:
                with self.subTest(bash=bash, args=args):
                    calls = self.run_script(bash, "scripts/validate-formulae.sh", *args)
                    qualified = [f"{TAP}/{f}" for f in formulae]
                    self.assertEqual([c for c in calls if c[0] == "ruby"], [["ruby", "-c", f"Formula/{f}.rb"] for f in formulae])
                    self.assertEqual(
                        [c for c in calls if c[0] == "brew"],
                        [
                            ["brew", "style", "--formula", *qualified],
                            ["brew", "audit", *audit_flags, "--formula", *qualified],
                            ["brew", "readall", "--aliases", "--os=all", "--arch=all", TAP],
                        ],
                    )

    def test_docker_linux_invokes_docker_once(self):
        mount = f"{ROOT}:/tap:ro"
        cases = [
            (("ferrum-edge",), [], "ferrum-edge"),
            (("ferrum-edge", "ferrum-migration"), [], "ferrum-edge ferrum-migration"),
            (("--platform", "linux/amd64", "ferrum-edge"), ["--platform", "linux/amd64"], "ferrum-edge"),
            (("--platform", "linux/amd64", "ferrum-edge", "ferrum-migration"), ["--platform", "linux/amd64"], "ferrum-edge ferrum-migration"),
        ]
        for bash in bashes():
            for args, platform, formulae in cases:
                with self.subTest(bash=bash, args=args):
                    calls = self.run_script(bash, "tests/docker-linux.sh", *args)
                    self.assertEqual(len(calls), 1, calls)
                    expected = ["docker", "run", "--rm", *platform, "-v", mount, "-e", f"FORMULAE={formulae}",
                                "homebrew/brew:latest", "bash", "-euo", "pipefail", "-c"]
                    self.assertEqual(calls[0][: len(expected)], expected)
                    self.assertEqual(len(calls[0]), len(expected) + 1)
                    self.assertIn("brew install --include-test", calls[0][-1])

    def test_docker_linux_mounts_the_physical_checkout_when_opened_through_a_symlink(self):
        link = self.tmp / "tap"
        link.symlink_to(ROOT, target_is_directory=True)
        for bash in bashes():
            for cwd, script in ((link, "tests/docker-linux.sh"), (self.tmp, str(link / "tests" / "docker-linux.sh"))):
                with self.subTest(bash=bash, script=script):
                    calls = self.run_script(bash, script, "ferrum-edge", cwd=cwd)
                    self.assertEqual(len(calls), 1, calls)
                    self.assertEqual(calls[0][calls[0].index("-v") + 1], f"{ROOT}:/tap:ro")


if __name__ == "__main__":
    unittest.main()
