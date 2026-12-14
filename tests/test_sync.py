"""Offline tests for release synchronization and formula generation.

Run with: python3 -I -m unittest discover -s tests -v
A fake fetcher serves recorded-shape GitHub and PyPI responses, so these
tests never touch the network.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import tap_common  # noqa: E402


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load_script("sync-releases")
generate = load_script("generate-formulae")
record = load_script("record-bottles")

API = "https://api.github.com"
COMMIT = "a" * 40


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeFetcher:
    """Serves canned responses by URL; raises SyncError for unknown URLs."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.requested: list[str] = []

    def _get(self, url):
        self.requested.append(url)
        tap_common.check_url(url)
        if url not in self.routes:
            raise tap_common.SyncError(f"unexpected fetch {url}")
        return self.routes[url]

    def json(self, url):
        return copy.deepcopy(self._get(url))

    def json_or_none(self, url):
        self.requested.append(url)
        tap_common.check_url(url)
        return copy.deepcopy(self.routes.get(url)) if url in self.routes else None

    def text(self, url):
        value = self._get(url)
        return value.decode() if isinstance(value, bytes) else value

    def sha256(self, url):
        data = self._get(url)
        return sha(data), len(data)


def edge_release(version="1.2.0", tag=None, *, prerelease=False, draft=False, digests=None, sidecars=None, drop=()):
    tag = tag or f"v{version}"
    assets, routes = [], {}
    names = {
        "macos_arm64": "ferrum-edge-macos-aarch64",
        "macos_x86_64": "ferrum-edge-macos-x86_64",
        "linux_arm64": "ferrum-edge-linux-aarch64",
        "linux_x86_64": "ferrum-edge-linux-x86_64",
    }
    for platform, name in names.items():
        if name in drop:
            continue
        body = f"{name}-{version}".encode()
        digest = (digests or {}).get(name, sha(body))
        url = f"https://github.com/ferrum-edge/ferrum-edge/releases/download/{tag}/{name}"
        assets.append({"name": name, "size": len(body), "digest": f"sha256:{digest}" if digest else None, "browser_download_url": url, "state": "uploaded"})
        routes[url] = body
        sidecar = (sidecars or {}).get(name, f"{sha(body)}  {name}\n")
        if sidecar is not None:
            surl = url + ".sha256"
            assets.append({"name": name + ".sha256", "size": len(sidecar), "digest": f"sha256:{sha(sidecar.encode())}", "browser_download_url": surl, "state": "uploaded"})
            routes[surl] = sidecar
    release = {"id": 7, "tag_name": tag, "html_url": f"https://github.com/ferrum-edge/ferrum-edge/releases/tag/{tag}", "published_at": "2026-12-01T00:00:00Z", "draft": draft, "prerelease": prerelease, "assets": assets}
    return release, routes


def edge_routes(releases_and_routes, commit=COMMIT):
    routes = {}
    releases = []
    for release, extra in releases_and_routes:
        releases.append(release)
        routes.update(extra)
        routes[f"{API}/repos/ferrum-edge/ferrum-edge/git/ref/tags/{release['tag_name']}"] = {"object": {"type": "commit", "sha": commit}}
        routes[f"{API}/repos/ferrum-edge/ferrum-edge/releases/tags/{release['tag_name']}"] = release
    routes[f"{API}/repos/ferrum-edge/ferrum-edge/releases?per_page=100&page=1"] = releases
    for path in ("LICENSE", "LICENSE-COMMERCIAL.md"):
        routes[f"https://raw.githubusercontent.com/ferrum-edge/ferrum-edge/{commit}/{path}"] = f"license text {path}".encode()
    return routes


class TempLockDir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._saved = (tap_common.LOCK_DIR,)
        tap_common.LOCK_DIR = self.tmp
        self.products = tap_common.load_products()

    def tearDown(self):
        (tap_common.LOCK_DIR,) = self._saved
        shutil.rmtree(self.tmp)

    def run_sync(self, routes, *, verify=False, product="ferrum-edge"):
        fetcher = FakeFetcher(routes)
        return sync.sync_product(fetcher, product, self.products[product], verify=verify, write=True), fetcher


class SyncTests(TempLockDir):
    def test_picks_highest_stable_and_skips_drafts_prereleases_and_foreign_tags(self):
        routes = edge_routes([
            edge_release("1.3.0", prerelease=True),
            edge_release("1.4.0", draft=True),
            edge_release("1.2.0"),
            edge_release("1.10.0", tag="anvil-v1.10.0"),
            edge_release("1.1.9"),
        ])
        result, _ = self.run_sync(routes)
        self.assertEqual(result["status"], "updated")
        lock = tap_common.load_lock("ferrum-edge")
        self.assertEqual(lock["version"], "1.2.0")
        self.assertEqual(lock["tag"], "v1.2.0")
        self.assertEqual(set(lock["artifacts"]), set(tap_common.PLATFORMS))
        self.assertEqual(lock["files"]["license"]["url"], f"https://raw.githubusercontent.com/ferrum-edge/ferrum-edge/{COMMIT}/LICENSE")

    def test_semver_ordering_is_numeric(self):
        routes = edge_routes([edge_release("1.9.0"), edge_release("1.10.0")])
        self.run_sync(routes)
        self.assertEqual(tap_common.load_lock("ferrum-edge")["version"], "1.10.0")

    def test_rejects_checksum_mismatch(self):
        routes = edge_routes([edge_release(sidecars={"ferrum-edge-linux-x86_64": f"{'0' * 64}  ferrum-edge-linux-x86_64\n"})])
        with self.assertRaisesRegex(tap_common.SyncError, "does not match published checksum"):
            self.run_sync(routes)
        self.assertIsNone(tap_common.load_lock("ferrum-edge"))

    def test_rejects_missing_checksum_file(self):
        routes = edge_routes([edge_release(sidecars={"ferrum-edge-macos-aarch64": None})])
        with self.assertRaisesRegex(tap_common.SyncError, "ferrum-edge-macos-aarch64.sha256"):
            self.run_sync(routes)

    def test_rejects_missing_github_digest(self):
        routes = edge_routes([edge_release(digests={"ferrum-edge-macos-x86_64": ""})])
        with self.assertRaisesRegex(tap_common.SyncError, "no SHA-256 digest"):
            self.run_sync(routes)

    def test_rejects_malformed_sidecar(self):
        routes = edge_routes([edge_release(sidecars={"ferrum-edge-linux-aarch64": "not-a-digest  ferrum-edge-linux-aarch64\n"})])
        with self.assertRaisesRegex(tap_common.SyncError, "not a SHA-256"):
            self.run_sync(routes)

    def test_rejects_sidecar_for_other_file(self):
        body = b"ferrum-edge-linux-aarch64-1.2.0"
        routes = edge_routes([edge_release(sidecars={"ferrum-edge-linux-aarch64": f"{sha(body)}  something-else\n"})])
        with self.assertRaisesRegex(tap_common.SyncError, "names 'something-else'"):
            self.run_sync(routes)

    def test_rejects_missing_platform_asset(self):
        routes = edge_routes([edge_release(drop=("ferrum-edge-linux-aarch64",))])
        with self.assertRaisesRegex(tap_common.SyncError, "ferrum-edge-linux-aarch64"):
            self.run_sync(routes)

    def test_refuses_version_regression(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        with self.assertRaisesRegex(tap_common.SyncError, "Refusing to regress"):
            self.run_sync(edge_routes([edge_release("1.1.0")]))
        self.assertEqual(tap_common.load_lock("ferrum-edge")["version"], "1.2.0")

    def test_unchanged_version_is_a_noop_without_downloads(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        result, fetcher = self.run_sync(edge_routes([edge_release("1.2.0")]))
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(len(fetcher.requested), 1)  # only the release list

    def test_verify_detects_moved_tag(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        with self.assertRaisesRegex(tap_common.SyncError, "changed after the tap locked it"):
            self.run_sync(edge_routes([edge_release("1.2.0")], commit="b" * 40), verify=True)

    def test_verify_detects_replaced_asset(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        release, routes = edge_release("1.2.0")
        replaced = b"tampered"
        name = "ferrum-edge-macos-aarch64"
        for asset in release["assets"]:
            if asset["name"] == name:
                asset["digest"] = f"sha256:{sha(replaced)}"
            if asset["name"] == name + ".sha256":
                routes[asset["browser_download_url"]] = f"{sha(replaced)}  {name}\n"
        with self.assertRaisesRegex(tap_common.SyncError, "changed after the tap locked it"):
            self.run_sync(edge_routes([(release, routes)]), verify=True)

    def test_verify_checks_the_locked_release_not_a_newer_one(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        before = tap_common.lock_path("ferrum-edge").read_text()
        newer = edge_routes([edge_release("1.3.0"), edge_release("1.2.0")])
        result, fetcher = self.run_sync(newer, verify=True)
        self.assertEqual(result["status"], "verified")
        self.assertIn(f"{API}/repos/ferrum-edge/ferrum-edge/releases/tags/v1.2.0", fetcher.requested)
        self.assertFalse(any("v1.3.0" in url for url in fetcher.requested))
        self.assertEqual(before, tap_common.lock_path("ferrum-edge").read_text())

    def test_verify_fails_when_locked_release_is_gone(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        routes = edge_routes([edge_release("1.3.0")])
        with self.assertRaisesRegex(tap_common.SyncError, "no longer exists"):
            self.run_sync(routes, verify=True)

    def test_verify_fails_when_locked_release_becomes_prerelease(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        routes = edge_routes([edge_release("1.2.0", prerelease=True)])
        with self.assertRaisesRegex(tap_common.SyncError, "no longer a stable release"):
            self.run_sync(routes, verify=True)

    def test_relock_refreshes_derived_metadata_only(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        lock = tap_common.load_lock("ferrum-edge")
        lock["release"]["published_at"] = "stale"
        tap_common.write_lock("ferrum-edge", lock)
        fetcher = FakeFetcher(edge_routes([edge_release("1.3.0"), edge_release("1.2.0")]))
        result = sync.sync_product(fetcher, "ferrum-edge", self.products["ferrum-edge"], verify=False, write=True, relock=True)
        self.assertEqual(result["status"], "relocked")
        relocked = tap_common.load_lock("ferrum-edge")
        self.assertEqual(relocked["version"], "1.2.0")
        self.assertEqual(relocked["release"]["published_at"], "2026-12-01T00:00:00Z")

    def test_relock_refuses_moved_tag(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        before = tap_common.lock_path("ferrum-edge").read_text()
        fetcher = FakeFetcher(edge_routes([edge_release("1.2.0")], commit="b" * 40))
        with self.assertRaisesRegex(tap_common.SyncError, "changed after the tap locked it"):
            sync.sync_product(fetcher, "ferrum-edge", self.products["ferrum-edge"], verify=False, write=True, relock=True)
        self.assertEqual(before, tap_common.lock_path("ferrum-edge").read_text())

    def test_source_archive_refused_if_tag_moves_while_hashing(self):
        product = self.products["ferrum-gitforgeops"]
        repo = product["repository"]
        tag, archive = "v1.0.1", b"source archive"
        url = f"https://github.com/{repo}/archive/refs/tags/{tag}.tar.gz"
        ref = f"{API}/repos/{repo}/git/ref/tags/{tag}"

        class MovingTag(FakeFetcher):
            def sha256(self, u):
                result = super().sha256(u)
                self.routes[ref] = {"object": {"type": "commit", "sha": "b" * 40}}
                return result

        fetcher = MovingTag({url: archive, ref: {"object": {"type": "commit", "sha": COMMIT}}})
        with self.assertRaisesRegex(tap_common.SyncError, "tag moved while the source archive"):
            sync.resolve_github_source(fetcher, product, {"tag_name": tag}, "1.0.1", COMMIT)
        steady = FakeFetcher({url: archive, ref: {"object": {"type": "commit", "sha": COMMIT}}})
        self.assertEqual(sync.resolve_github_source(steady, product, {"tag_name": tag}, "1.0.1", COMMIT)["source"]["sha256"], sha(archive))

    def test_lock_output_is_deterministic(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        first = tap_common.lock_path("ferrum-edge").read_text()
        tap_common.lock_path("ferrum-edge").unlink()
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        self.assertEqual(first, tap_common.lock_path("ferrum-edge").read_text())

    def test_disallowed_host_is_refused(self):
        release, routes = edge_release("1.2.0")
        release["assets"][0]["browser_download_url"] = "https://evil.example.com/x"
        with self.assertRaisesRegex(tap_common.SyncError, "non-allowlisted"):
            self.run_sync(edge_routes([(release, routes)]))


class ManifestTests(unittest.TestCase):
    def test_parse_manifest_conflicting_entries(self):
        text = f"{'1' * 64}  a.tar.gz\n{'2' * 64}  ./a.tar.gz\n"
        with self.assertRaisesRegex(tap_common.SyncError, "conflicting"):
            sync.parse_manifest(text, "a.tar.gz", "SHA256SUMS")

    def test_parse_manifest_missing_entry(self):
        with self.assertRaisesRegex(tap_common.SyncError, "no entry"):
            sync.parse_manifest(f"{'1' * 64}  b.tar.gz\n", "a.tar.gz", "SHA256SUMS")

    def test_anvil_evidence_must_match_tag_commit(self):
        evidence = {
            "format": "anvil-release-evidence",
            "release": {"tag": "anvil-v1.0.0", "version": "1.0.0"},
            "source": {"repository": "ferrum-edge/ferrum-anvil", "commit": "c" * 40},
            "targets": [{"target": "aarch64-apple-darwin", "release_check": {"result": "pass"}}],
        }
        kwargs = dict(repository="ferrum-edge/ferrum-anvil", tag="anvil-v1.0.0", version="1.0.0", targets=["aarch64-apple-darwin"])
        sync.check_anvil_evidence(evidence, commit="c" * 40, **kwargs)
        with self.assertRaisesRegex(tap_common.SyncError, "was built from"):
            sync.check_anvil_evidence(evidence, commit="d" * 40, **kwargs)
        evidence["targets"][0]["release_check"]["result"] = "fail"
        with self.assertRaisesRegex(tap_common.SyncError, "release check is 'fail'"):
            sync.check_anvil_evidence(evidence, commit="c" * 40, **kwargs)

    def test_anvil_evidence_must_name_the_admitted_bytes(self):
        name = "anvil-cli-1.0.0-aarch64-apple-darwin.tar.gz"
        evidence = {
            "format": "anvil-release-evidence",
            "release": {"tag": "anvil-v1.0.0", "version": "1.0.0"},
            "source": {"repository": "ferrum-edge/ferrum-anvil", "commit": "c" * 40},
            "targets": [{
                "target": "aarch64-apple-darwin",
                "release_check": {"result": "pass"},
                "artifacts": [{"name": name, "sha256": "1" * 64, "size": 10}],
            }],
        }
        kwargs = dict(repository="ferrum-edge/ferrum-anvil", tag="anvil-v1.0.0", version="1.0.0", commit="c" * 40, targets=["aarch64-apple-darwin"])
        sync.check_anvil_evidence(evidence, artifacts={"aarch64-apple-darwin": {name: ("1" * 64, 10)}}, **kwargs)
        with self.assertRaisesRegex(tap_common.SyncError, "digest or size differs"):
            sync.check_anvil_evidence(evidence, artifacts={"aarch64-apple-darwin": {name: ("2" * 64, 10)}}, **kwargs)
        with self.assertRaisesRegex(tap_common.SyncError, "digest or size differs"):
            sync.check_anvil_evidence(evidence, artifacts={"aarch64-apple-darwin": {name: ("1" * 64, 11)}}, **kwargs)
        with self.assertRaisesRegex(tap_common.SyncError, "does not list"):
            sync.check_anvil_evidence(evidence, artifacts={"aarch64-apple-darwin": {"other.tar.gz": ("1" * 64, 10)}}, **kwargs)
        with self.assertRaisesRegex(tap_common.SyncError, "no target x86_64-apple-darwin"):
            sync.check_anvil_evidence(evidence, **{**kwargs, "targets": ["aarch64-apple-darwin", "x86_64-apple-darwin"]})

    def test_desktop_requires_both_mac_evidence_targets(self):
        products = tap_common.load_products()
        self.assertEqual(
            sorted(products["ferrum-anvil-desktop"]["release_evidence"]["targets"]),
            ["aarch64-apple-darwin", "x86_64-apple-darwin"],
        )


class GenerateTests(unittest.TestCase):
    def lock(self, formula):
        return json.loads((ROOT / "manifests" / "releases" / f"{formula}.json").read_text())

    def test_committed_formulae_match_generator(self):
        for path in sorted((ROOT / "manifests" / "releases").glob("*.json")):
            formula = path.stem
            with self.subTest(formula=formula):
                self.assertEqual(generate.render(formula, self.lock(formula)), (ROOT / "Formula" / f"{formula}.rb").read_text())

    def test_render_rejects_bad_checksum(self):
        lock = self.lock("ferrum-edge")
        lock["artifacts"]["macos_arm64"]["sha256"] = "deadbeef"
        with self.assertRaisesRegex(tap_common.SyncError, "not a SHA-256"):
            generate.render("ferrum-edge", lock)

    def test_render_rejects_missing_platform(self):
        lock = self.lock("ferrum-edge")
        del lock["artifacts"]["linux_arm64"]
        with self.assertRaisesRegex(tap_common.SyncError, "linux_arm64"):
            generate.render("ferrum-edge", lock)

    def test_render_rejects_ruby_injection(self):
        lock = self.lock("ferrum-edge")
        lock["artifacts"]["macos_arm64"]["url"] = 'https://github.com/x"; system "id'
        with self.assertRaisesRegex(tap_common.SyncError, "unsafe"):
            generate.render("ferrum-edge", lock)

    def test_architecture_blocks_map_to_matching_assets(self):
        text = generate.render("ferrum-edge", self.lock("ferrum-edge"))
        mac = text.split("on_macos do", 1)[1].split("on_linux do", 1)[0]
        linux = text.split("on_linux do", 1)[1].split("livecheck", 1)[0] if "livecheck" in text.split("on_linux do", 1)[1] else text.split("on_linux do", 1)[1]
        self.assertIn("macos-aarch64", mac.split("on_intel do")[0])
        self.assertIn("macos-x86_64", mac.split("on_intel do")[1])
        self.assertIn("linux-aarch64", linux.split("on_intel do")[0])
        self.assertIn("linux-x86_64", linux.split("on_intel do")[1].split("end", 1)[0])

    def test_version_consistency(self):
        for formula in ("ferrum-edge", "ferrum-anvil-cli"):
            lock = self.lock(formula)
            for platform, artifact in lock["artifacts"].items():
                with self.subTest(formula=formula, platform=platform):
                    self.assertIn(f"/{lock['tag']}/", artifact["url"])
                    if formula == "ferrum-anvil-cli":
                        self.assertIn(lock["version"], artifact["asset"])
        for formula in ("ferrum-gitforgeops", "ferrum-anvil-desktop"):
            lock = self.lock(formula)
            self.assertTrue(lock["source"]["url"].endswith(f"/{lock['tag']}.tar.gz"))
        lock = self.lock("ferrum-migration")
        self.assertIn(f"-{lock['version']}.tar.gz", lock["source"]["url"])

    def test_bottle_block_rendering_and_stale_bottles(self):
        lock = self.lock("ferrum-gitforgeops")
        lock["bottle"] = {
            "version": lock["version"],
            "root_url": "https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-gitforgeops-1.0.1",
            "rebuild": 0,
            "files": {
                # The values `brew bottle --json` writes: plain strings, no leading colon.
                "x86_64_linux": {"cellar": "any_skip_relocation", "sha256": "1" * 64},
                "arm64_tahoe": {"cellar": "any_skip_relocation", "sha256": "2" * 64},
                "tahoe": {"cellar": "any_skip_relocation", "sha256": "3" * 64},
            },
        }
        text = generate.render("ferrum-gitforgeops", lock)
        block = text.split("bottle do", 1)[1].split("  end", 1)[0]
        order = [line.split(",")[1].split(":")[0].strip() for line in block.splitlines() if "sha256" in line]
        self.assertEqual(order, ["arm64_tahoe", "tahoe", "x86_64_linux"])
        lock["bottle"]["version"] = "0.9.0"
        with self.assertRaisesRegex(tap_common.SyncError, "bottle metadata is for"):
            generate.render("ferrum-gitforgeops", lock)

    def test_relocatable_cellars_render_as_symbols_and_paths_as_strings(self):
        # A string cellar is a literal Cellar path to Homebrew: `cellar: "any_skip_relocation"`
        # never matches, so every install would build from source instead of pouring (#17).
        lock = self.lock("ferrum-gitforgeops")
        root = "https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-gitforgeops-1.0.1"
        cases = {
            "any_skip_relocation": "cellar: :any_skip_relocation,",
            "any": "cellar: :any,",
            ":any_skip_relocation": "cellar: :any_skip_relocation,",  # older lock spelling
            "/home/linuxbrew/.linuxbrew/Cellar": 'cellar: "/home/linuxbrew/.linuxbrew/Cellar",',
        }
        for cellar, expected in cases.items():
            lock["bottle"] = {"version": lock["version"], "root_url": root, "rebuild": 0,
                              "files": {"arm64_tahoe": {"cellar": cellar, "sha256": "2" * 64}}}
            with self.subTest(cellar=cellar):
                line = next(l for l in generate.render("ferrum-gitforgeops", lock).splitlines() if "arm64_tahoe:" in l)
                self.assertIn(expected, line)
        for bad in (":nope", "any_skip_relocation\"", 'Cellar"; system "id', "relative/Cellar"):
            lock["bottle"]["files"]["arm64_tahoe"]["cellar"] = bad
            with self.subTest(cellar=bad), self.assertRaisesRegex(tap_common.SyncError, "unsupported bottle cellar"):
                generate.render("ferrum-gitforgeops", lock)

    def test_mixed_cellars_keep_tags_and_digests_in_columns(self):
        lock = self.lock("ferrum-gitforgeops")
        lock["bottle"] = {
            "version": lock["version"],
            "root_url": f"https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-gitforgeops-{lock['version']}",
            "rebuild": 0,
            "files": {
                "arm64_tahoe": {"cellar": "any_skip_relocation", "sha256": "2" * 64},
                "x86_64_linux": {"cellar": "any", "sha256": "1" * 64},
                "arm64_linux": {"cellar": "/home/linuxbrew/.linuxbrew/Cellar", "sha256": "3" * 64},
            },
        }
        text = generate.render("ferrum-gitforgeops", lock)
        lines = [line for line in text.splitlines() if line.startswith("    sha256 cellar:")]
        self.assertEqual(len(lines), 3)
        tag_columns = {line.index(tag + ":") for line, tag in zip(lines, ("arm64_tahoe", "arm64_linux", "x86_64_linux"))}
        digest_columns = {line.index('"' + digit * 64) for line, digit in zip(lines, "231")}
        self.assertEqual(len(tag_columns), 1, lines)
        self.assertEqual(len(digest_columns), 1, lines)
        self.assertTrue(all(line.startswith("    sha256 cellar: ") for line in lines))

    def test_recorded_brew_bottle_json_renders_a_pourable_cellar(self):
        # End to end over the publish job's two steps, with the JSON shape of `brew bottle --json`
        # (Homebrew 7: "cellar" => bottle_cellar.to_s at the bottle level, none per tag).
        lock = self.lock("ferrum-gitforgeops")
        version = lock["version"]
        root = f"https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-gitforgeops-{version}"
        tmp = Path(tempfile.mkdtemp())
        try:
            data = {"ferrum-edge/tap/ferrum-gitforgeops": {
                "formula": {"name": "ferrum-gitforgeops", "pkg_version": version},
                "bottle": {"root_url": root,
                           "cellar": "any_skip_relocation", "rebuild": 1, "date": "2026-12-14T00:00:00Z",
                           "tags": {"arm64_linux": {"filename": f"ferrum-gitforgeops-{version}.arm64_linux.bottle.1.tar.gz",
                                                    "local_filename": f"ferrum-gitforgeops--{version}.arm64_linux.bottle.1.tar.gz",
                                                    "sha256": "5" * 64}}}}}
            path = tmp / "bottle.json"
            path.write_text(json.dumps(data))
            files, rebuild = record.collect([path], "ferrum-gitforgeops", version)
            lock["bottle"] = {"version": version, "root_url": root, "rebuild": rebuild, "files": files}
            text = generate.render("ferrum-gitforgeops", lock)
            self.assertIn(f'    sha256 cellar: :any_skip_relocation, arm64_linux: "{"5" * 64}"', text)
            self.assertNotIn('cellar: "any', text)
        finally:
            shutil.rmtree(tmp)


class RecordBottleTests(unittest.TestCase):
    def test_collect_rejects_other_formula_and_version(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            data = {"ferrum-edge/tap/ferrum-gitforgeops": {"formula": {"pkg_version": "1.0.1"}, "bottle": {"rebuild": 0, "cellar": "any_skip_relocation", "tags": {"arm64_tahoe": {"sha256": "4" * 64, "filename": "ferrum-gitforgeops-1.0.1.arm64_tahoe.bottle.tar.gz"}}}}}
            path = tmp / "b.json"
            path.write_text(json.dumps(data))
            files, rebuild = record.collect([path], "ferrum-gitforgeops", "1.0.1")
            self.assertEqual(files["arm64_tahoe"]["cellar"], "any_skip_relocation")
            with self.assertRaisesRegex(tap_common.SyncError, "lock is 2.0.0"):
                record.collect([path], "ferrum-gitforgeops", "2.0.0")
            with self.assertRaisesRegex(tap_common.SyncError, "not ferrum-edge"):
                record.collect([path], "ferrum-edge", "1.0.1")
            for bad in ("../../x.bottle.tar.gz", "ferrum-gitforgeops--1.0.1.arm64_tahoe.bottle.tar.gz", "other-1.0.1.arm64_tahoe.bottle.tar.gz"):
                data["ferrum-edge/tap/ferrum-gitforgeops"]["bottle"]["tags"]["arm64_tahoe"]["filename"] = bad
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(tap_common.SyncError, "unexpected download filename"):
                    record.collect([path], "ferrum-gitforgeops", "1.0.1")
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
