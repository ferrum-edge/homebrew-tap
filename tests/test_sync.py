"""Offline tests for release synchronization and formula generation.

Run with: python3 -I -m unittest discover -s tests -v
A fake fetcher serves recorded-shape GitHub and PyPI responses, so these
tests never touch the network.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest import mock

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
verify_artifacts = load_script("verify-artifacts")

API = "https://api.github.com"
COMMIT = "a" * 40


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeFetcher:
    """Serves canned responses by URL; raises SyncError for unknown URLs."""

    keep_dir = None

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

    def fetch(self, url, accept, consume):
        return consume(io.BytesIO(self._get(url)))

    def download(self, url, dest):
        data = self._get(url)
        Path(dest).write_bytes(data)
        return sha(data), len(data)


def make_elf(needs, *, elf_class=2, big_endian=False):
    """Build a minimal ELF file whose .gnu.version_r lists `needs`.

    `needs` is a list of (library, [(version name, vna_flags), ...]).
    """
    end = ">" if big_endian else "<"
    strings = bytearray(b"\0")

    def add(text):
        offset = len(strings)
        strings.extend(text.encode() + b"\0")
        return offset

    verneed = bytearray()
    for index, (library, versions) in enumerate(needs):
        last = index == len(needs) - 1
        verneed += struct.pack(end + "HHIII", 1, len(versions), add(library), 16, 0 if last else 16 + 16 * len(versions))
        for number, (name, flags) in enumerate(versions):
            verneed += struct.pack(end + "IHHII", 0, flags, 2 + number, add(name), 0 if number == len(versions) - 1 else 16)
    shstrtab = b"\0.dynstr\0.gnu.version_r\0.shstrtab\0"
    ehsize, section_format = (64, end + "IIQQQQIIQQ") if elf_class == 2 else (52, end + "IIIIIIIIII")
    dynstr_at = ehsize
    verneed_at = dynstr_at + len(strings)
    shstrtab_at = verneed_at + len(verneed)
    shoff = shstrtab_at + len(shstrtab)
    sections = [
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (1, 3, 0, 0, dynstr_at, len(strings), 0, 0, 1, 0),
        (9, tap_common.SHT_GNU_VERNEED, 0, 0, verneed_at, len(verneed), 1, len(needs), 4, 0),
        (24, 3, 0, 0, shstrtab_at, len(shstrtab), 0, 0, 1, 0),
    ]
    shentsize = struct.calcsize(section_format)
    ident = b"\x7fELF" + bytes([elf_class, 2 if big_endian else 1, 1]) + bytes(9)
    if elf_class == 2:
        header = struct.pack(end + "HHIQQQIHHHHHH", 2, 62, 1, 0, 0, shoff, 0, ehsize, 0, 0, shentsize, len(sections), 3)
    else:
        header = struct.pack(end + "HHIIIIIHHHHHH", 2, 3, 1, 0, 0, shoff, 0, ehsize, 0, 0, shentsize, len(sections), 3)
    body = ident + header + bytes(strings) + bytes(verneed) + shstrtab
    return body + b"".join(struct.pack(section_format, *fields) for fields in sections)


ANVIL_LIKE_NEEDS = [
    ("libgcc_s.so.1", [("GCC_4.2.0", 0)]),
    ("libc.so.6", [("GLIBC_2.2.5", 0), ("GLIBC_2.34", 0), ("GLIBC_2.38", 0), ("GLIBC_2.39", tap_common.VER_FLG_WEAK)]),
]


def edge_release(version="1.2.0", tag=None, *, prerelease=False, draft=False, digests=None, sidecars=None, drop=(), bodies=None):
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
        body = (bodies or {}).get(name, f"{name}-{version}".encode())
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
        # Cleanups, not tearDown: they also run when a subclass's setUp fails later on.
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(tap_common, "LOCK_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.products = tap_common.load_products()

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

    def test_npm_resources_are_locked_with_their_pinned_digest(self):
        tag, archive, package = "anvil-v1.2.0", b"source archive", b"npm package"
        product = {
            "kind": "github-source",
            "repository": "ferrum-edge/ferrum-anvil",
            "npm_resources": [{"name": "tool", "npm_package": "@scope/tool", "version": "2.1.0", "sha256": sha(package)}],
        }
        url = "https://registry.npmjs.org/@scope/tool/-/tool-2.1.0.tgz"
        routes = {
            f"https://github.com/{product['repository']}/archive/refs/tags/{tag}.tar.gz": archive,
            f"{API}/repos/{product['repository']}/git/ref/tags/{tag}": {"object": {"type": "commit", "sha": COMMIT}},
            url: package,
        }
        resolved = sync.resolve_github_source(FakeFetcher(routes), product, {"tag_name": tag}, "1.2.0", COMMIT)
        self.assertEqual(
            resolved["resources"], [{"name": "tool", "version": "2.1.0", "url": url, "sha256": sha(package), "size": len(package)}]
        )
        routes[url] = b"other bytes"
        with self.assertRaisesRegex(tap_common.SyncError, "npm @scope/tool 2.1.0: downloaded digest"):
            sync.resolve_github_source(FakeFetcher(routes), product, {"tag_name": tag}, "1.2.0", COMMIT)

    def edge_with_evidence(self):
        """Ferrum Edge as if its release published evidence for all four platforms."""
        product = copy.deepcopy(self.products["ferrum-edge"])
        product["release_evidence"] = {"asset": "release-evidence.json", "format": "anvil-release-evidence"}
        release, routes = edge_release("1.2.0")
        targets = []
        for platform, spec in product["platforms"].items():
            spec["evidence_target"] = f"target-{platform}"
            asset = sync.find_asset({**release, "_repository": product["repository"]}, spec["asset"])
            listed = {"name": asset["name"], "sha256": sync.api_digest(asset), "size": asset["size"]}
            targets.append({"target": spec["evidence_target"], "release_check": {"result": "pass"}, "artifacts": [listed]})
        evidence = json.dumps({
            "format": "anvil-release-evidence",
            "release": {"tag": "v1.2.0", "version": "1.2.0"},
            "source": {"repository": product["repository"], "commit": COMMIT},
            "targets": targets,
        })
        url = f"https://github.com/{product['repository']}/releases/download/v1.2.0/release-evidence.json"
        release["assets"].append({"name": "release-evidence.json", "size": len(evidence), "browser_download_url": url})
        routes[url] = evidence
        self.products["ferrum-edge"] = product
        return product, edge_routes([(release, routes)])

    def test_binary_release_evidence_is_checked_for_every_platform(self):
        product, routes = self.edge_with_evidence()
        self.run_sync(routes)
        checked = tap_common.load_lock("ferrum-edge")["evidence"]["targets"]
        self.assertEqual(sorted(checked), sorted(f"target-{platform}" for platform in product["platforms"]))

    def test_binary_release_evidence_needs_a_target_on_every_platform(self):
        product, routes = self.edge_with_evidence()
        del product["platforms"]["linux_arm64"]["evidence_target"]
        with self.assertRaisesRegex(tap_common.SyncError, "evidence_target on every platform; missing for linux_arm64$"):
            self.run_sync(routes)
        for spec in product["platforms"].values():
            spec.pop("evidence_target", None)
        with self.assertRaisesRegex(
            tap_common.SyncError, "missing for linux_arm64, linux_x86_64, macos_arm64, macos_x86_64$"
        ):
            self.run_sync(routes)
        self.assertIsNone(tap_common.load_lock("ferrum-edge"))

    def test_source_release_evidence_needs_targets(self):
        tag, repository = "anvil-v1.2.0", "ferrum-edge/ferrum-anvil"
        url = f"https://github.com/{repository}/releases/download/{tag}/release-evidence.json"
        evidence = {
            "format": "anvil-release-evidence",
            "release": {"tag": tag, "version": "1.2.0"},
            "source": {"repository": repository, "commit": COMMIT},
            "targets": [{"target": "aarch64-apple-darwin", "release_check": {"result": "pass"}}],
        }
        routes = {
            f"https://github.com/{repository}/archive/refs/tags/{tag}.tar.gz": b"source archive",
            f"{API}/repos/{repository}/git/ref/tags/{tag}": {"object": {"type": "commit", "sha": COMMIT}},
            url: json.dumps(evidence),
        }
        release = {"tag_name": tag, "_repository": repository, "assets": [{"name": "release-evidence.json", "browser_download_url": url}]}

        def resolve(release_evidence):
            product = {"kind": "github-source", "repository": repository, "release_evidence": {"asset": "release-evidence.json", **release_evidence}}
            return sync.resolve_github_source(FakeFetcher(routes), product, release, "1.2.0", COMMIT)

        self.assertEqual(list(resolve({"targets": ["aarch64-apple-darwin"]})["evidence"]["targets"]), ["aarch64-apple-darwin"])
        for release_evidence in ({}, {"targets": []}):
            with self.subTest(release_evidence=release_evidence):
                with self.assertRaisesRegex(tap_common.SyncError, "names no target to check"):
                    resolve(release_evidence)

    def test_relock_records_a_new_field_and_verify_requires_it(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        product = self.products["ferrum-edge"]
        lock = tap_common.load_lock("ferrum-edge")
        expected = lock.pop("artifacts")
        tap_common.write_lock("ferrum-edge", lock)
        routes = edge_routes([edge_release("1.2.0")])
        with self.assertRaisesRegex(tap_common.SyncError, "upstream artifacts changed"):
            sync.sync_product(FakeFetcher(routes), "ferrum-edge", product, verify=True, write=False)
        result = sync.sync_product(FakeFetcher(routes), "ferrum-edge", product, verify=False, write=True, relock=True)
        self.assertEqual(result["status"], "relocked")
        self.assertEqual(tap_common.load_lock("ferrum-edge")["artifacts"], expected)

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

    def test_rejects_an_asset_that_is_listed_twice_or_still_uploading(self):
        name = "ferrum-edge-linux-x86_64"
        for label, change, message in (
            ("duplicate", lambda assets, asset: assets.append(dict(asset)), "expected exactly one asset named .* found 2"),
            ("partial upload", lambda assets, asset: asset.update(state="starter"), "asset upload is not complete"),
        ):
            for target in (name, name + ".sha256"):
                with self.subTest(case=label, asset=target):
                    release, routes = edge_release("1.2.0")
                    change(release["assets"], next(a for a in release["assets"] if a["name"] == target))
                    with self.assertRaisesRegex(tap_common.SyncError, message):
                        self.run_sync(edge_routes([(release, routes)]))
                    self.assertIsNone(tap_common.load_lock("ferrum-edge"))

    def test_rejects_an_asset_url_of_another_repository_or_tag(self):
        # The host is allowlisted, and the digests agree, but the formula would download from elsewhere.
        name = "ferrum-edge-linux-x86_64"
        for location in ("someone-else/ferrum-edge/releases/download/v1.2.0", "ferrum-edge/ferrum-edge/releases/download/v1.1.0",
                         "ferrum-edge/ferrum-edge/releases/latest/download"):
            with self.subTest(location=location):
                release, routes = edge_release("1.2.0")
                asset = next(a for a in release["assets"] if a["name"] == name)
                asset["browser_download_url"] = f"https://github.com/{location}/{name}"
                with self.assertRaisesRegex(tap_common.SyncError, "non-allowlisted download URL"):
                    self.run_sync(edge_routes([(release, routes)]))
                self.assertIsNone(tap_common.load_lock("ferrum-edge"))

    def test_required_attestations_refuse_a_release_without_them(self):
        product = copy.deepcopy(self.products["ferrum-edge"])
        product["attestations"] = "required"
        self.products["ferrum-edge"] = product
        release, extra = edge_release("1.2.0")
        routes = edge_routes([(release, extra)])
        digests = [asset["digest"] for asset in release["assets"] if not asset["name"].endswith(".sha256")]
        for digest in digests:
            routes[f"{API}/repos/ferrum-edge/ferrum-edge/attestations/{digest}?per_page=1"] = {"attestations": [{}]}
        last = f"{API}/repos/ferrum-edge/ferrum-edge/attestations/{digests[-1]}?per_page=1"
        for label, answer in (("no record", None), ("empty list", {"attestations": []})):
            with self.subTest(case=label), self.assertRaisesRegex(tap_common.SyncError, "no GitHub artifact attestation"):
                self.run_sync({**{url: value for url, value in routes.items() if url != last}, **({last: answer} if answer else {})})
            self.assertIsNone(tap_common.load_lock("ferrum-edge"))
        self.run_sync(routes)
        self.assertEqual({a["attested"] for a in tap_common.load_lock("ferrum-edge")["artifacts"].values()}, {True})

    def test_the_newest_release_is_found_past_the_first_page(self):
        # Another product's tags can fill a page of the shared release list.
        routes = edge_routes([edge_release("1.2.0")])
        base = f"{API}/repos/ferrum-edge/ferrum-edge/releases?per_page=100&page="
        routes[base + "2"] = routes[base + "1"]
        routes[base + "1"] = [{"tag_name": f"anvil-v1.0.{n}"} for n in range(100)]
        self.run_sync(routes)
        self.assertEqual(tap_common.load_lock("ferrum-edge")["version"], "1.2.0")
        routes[base + "1"] = {"message": "API rate limit exceeded"}
        with self.assertRaisesRegex(tap_common.SyncError, "unexpected releases response"):
            self.run_sync(routes)

    def with_bottle(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        lock = tap_common.load_lock("ferrum-edge")
        lock["bottle"] = {
            "version": "1.2.0",
            "root_url": "https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-edge-1.2.0",
            "rebuild": 0,
            "files": {"arm64_tahoe": {"cellar": "any_skip_relocation", "filename": "ferrum-edge-1.2.0.arm64_tahoe.bottle.tar.gz", "sha256": "1" * 64}},
        }
        tap_common.write_lock("ferrum-edge", lock)
        return lock["bottle"]

    def test_a_version_bump_drops_the_bottles_of_the_old_version(self):
        self.with_bottle()
        result, _ = self.run_sync(edge_routes([edge_release("1.3.0"), edge_release("1.2.0")]))
        self.assertEqual((result["status"], result["from"], result["to"]), ("updated", "1.2.0", "1.3.0"))
        lock = tap_common.load_lock("ferrum-edge")
        self.assertEqual(lock["version"], "1.3.0")
        self.assertNotIn("bottle", lock)

    def test_relock_keeps_the_recorded_bottles(self):
        bottle = self.with_bottle()
        lock = tap_common.load_lock("ferrum-edge")
        lock["release"]["published_at"] = "stale"
        tap_common.write_lock("ferrum-edge", lock)
        fetcher = FakeFetcher(edge_routes([edge_release("1.2.0")]))
        result = sync.sync_product(fetcher, "ferrum-edge", self.products["ferrum-edge"], verify=False, write=True, relock=True)
        self.assertEqual(result["status"], "relocked")
        relocked = tap_common.load_lock("ferrum-edge")
        self.assertEqual(relocked["release"]["published_at"], "2026-12-01T00:00:00Z", "the lock was rewritten")
        self.assertEqual(relocked["bottle"], bottle)

    def test_check_reports_an_update_without_writing_and_a_failure_outranks_it(self):
        self.run_sync(edge_routes([edge_release("1.2.0")]))
        before = tap_common.lock_path("ferrum-edge").read_text()
        routes = edge_routes([edge_release("1.3.0")])
        products = {"broken": {**self.products["ferrum-edge"], "repository": "ferrum-edge/broken"}, "ferrum-edge": self.products["ferrum-edge"]}
        for argv, expected in ((["--product", "ferrum-edge"], 3), ([], 1)):
            out = io.StringIO()
            with self.subTest(argv=argv), mock.patch.object(sync, "load_products", lambda: products), \
                    mock.patch.object(sync, "Fetcher", lambda: FakeFetcher(routes)), contextlib.redirect_stdout(out):
                self.assertEqual(sync.main(["--check", *argv]), expected)
                self.assertIn("ferrum-edge: updated 1.2.0 -> 1.3.0", out.getvalue())
                self.assertEqual("broken: error" in out.getvalue(), expected == 1)
            self.assertEqual(tap_common.lock_path("ferrum-edge").read_text(), before)


class TagCommitTests(unittest.TestCase):
    REPO = "ferrum-edge/ferrum-edge"

    def resolve(self, *objects):
        """tag_commit over a ref that points at objects[0]; each tag object points at the next."""
        routes = {f"{API}/repos/{self.REPO}/git/ref/tags/v1.2.0": {"object": objects[0]}}
        for current, following in zip(objects, objects[1:]):
            routes[f"{API}/repos/{self.REPO}/git/tags/{current['sha']}"] = {"object": following}
        return sync.tag_commit(FakeFetcher(routes), self.REPO, "v1.2.0")

    def test_an_annotated_tag_resolves_to_its_commit_not_to_the_tag_object(self):
        commit = {"type": "commit", "sha": COMMIT}
        self.assertEqual(self.resolve({"type": "tag", "sha": "b" * 40}, commit), COMMIT)
        self.assertEqual(self.resolve({"type": "tag", "sha": "b" * 40}, {"type": "tag", "sha": "c" * 40}, commit), COMMIT)

    def test_a_tag_without_a_valid_commit_is_refused(self):
        loop = {"type": "tag", "sha": "b" * 40}
        for label, objects, message in (
            ("tree", ({"type": "tree", "sha": COMMIT},), "tag points at a tree"),
            ("annotated blob", (loop, {"type": "blob", "sha": COMMIT}), "tag points at a blob"),
            ("tag of itself", (loop, loop), "tag chain too deep"),
            ("short id", ({"type": "commit", "sha": "a" * 7},), "invalid commit id"),
            ("path in the id", ({"type": "commit", "sha": "../" + "a" * 37},), "invalid commit id"),
        ):
            with self.subTest(case=label), self.assertRaisesRegex(tap_common.SyncError, message):
                self.resolve(*objects)


class PypiSdistTests(TempLockDir):
    """ferrum-migration: PyPI, the GitHub release asset and its SHA256SUMS must name the same bytes."""

    REPO = "ferrum-edge/ferrum-migration"
    NAME = "ferrum_migration-1.2.0.tar.gz"
    DIGEST = "1" * 64

    def sdist(self, name, digest, **fields):
        return {"packagetype": "sdist", "filename": name, "url": f"https://files.pythonhosted.org/{name}",
                "digests": {"sha256": digest}, "size": 10, "yanked": False, **fields}

    def setUp(self):
        super().setUp()
        base = f"https://github.com/{self.REPO}/releases/download/v1.2.0"
        self.asset = {"name": self.NAME, "digest": f"sha256:{self.DIGEST}", "browser_download_url": f"{base}/{self.NAME}"}
        sums = {"name": "SHA256SUMS", "browser_download_url": f"{base}/SHA256SUMS"}
        self.release = {"id": 1, "tag_name": "v1.2.0", "html_url": "https://github.com/x", "assets": [self.asset, sums]}
        self.sums = sums["browser_download_url"]
        self.migration = "https://pypi.org/pypi/ferrum-migration/1.2.0/json"
        self.routes = {
            f"{API}/repos/{self.REPO}/releases?per_page=100&page=1": [self.release],
            f"{API}/repos/{self.REPO}/git/ref/tags/v1.2.0": {"object": {"type": "commit", "sha": COMMIT}},
            self.sums: f"{self.DIGEST}  {self.NAME}\n",
            # A wheel beside the sdist must not be picked.
            self.migration: {"urls": [{"packagetype": "bdist_wheel"}, self.sdist(self.NAME, self.DIGEST)]},
        }
        for res in self.products["ferrum-migration"]["python_resources"]:
            url = f"https://pypi.org/pypi/{res['pypi_project']}/{res['version']}/json"
            self.routes[url] = {"urls": [self.sdist(f"{res['name']}.tar.gz", "2" * 64)]}
            self.resource = url

    def refuse(self, message):
        with self.assertRaisesRegex(tap_common.SyncError, message):
            self.run_sync(self.routes, product="ferrum-migration")
        self.assertIsNone(tap_common.load_lock("ferrum-migration"))

    def test_an_sdist_that_all_three_sources_agree_on_is_locked(self):
        self.run_sync(self.routes, product="ferrum-migration")
        lock = tap_common.load_lock("ferrum-migration")
        self.assertEqual((lock["source"]["filename"], lock["source"]["sha256"]), (self.NAME, self.DIGEST))
        self.assertIs(lock["source"]["github_release_match"], True)
        self.assertEqual([r["name"] for r in lock["resources"]], ["pyyaml", "setuptools"])

    def test_pypi_bytes_that_differ_from_the_github_asset_are_refused(self):
        self.asset["digest"] = f"sha256:{'9' * 64}"
        self.refuse("PyPI and GitHub release digests differ")

    def test_pypi_bytes_that_differ_from_the_published_manifest_are_refused(self):
        self.routes[self.sums] = f"{'9' * 64}  {self.NAME}\n"
        self.refuse("SHA256SUMS does not match PyPI")

    def test_an_sdist_missing_from_the_github_release_is_refused(self):
        self.release["assets"].remove(self.asset)
        self.refuse("expected exactly one asset named")

    def test_yanked_missing_or_ambiguous_sdists_are_refused(self):
        for url, label in ((self.migration, "product"), (self.resource, "resource")):
            good = self.routes[url]
            sdist = good["urls"][-1]
            for urls, message in (
                ([{**sdist, "yanked": True}], "sdist is yanked"),
                ([{"packagetype": "bdist_wheel"}], "expected one sdist, found 0"),
                ([sdist, sdist], "expected one sdist, found 2"),
                ([{**sdist, "digests": {"sha256": "abc"}}], "not a SHA-256"),
            ):
                with self.subTest(package=label, message=message):
                    self.routes[url] = {"urls": urls}
                    self.refuse(message)
            self.routes[url] = good


class GlibcFloorTests(TempLockDir):
    def write(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_floor_is_the_newest_non_weak_glibc_version(self):
        # The weak GLIBC_2.39 need does not stop the loader, so it does not count.
        self.assertEqual(tap_common.glibc_floor(self.write("anvil", make_elf(ANVIL_LIKE_NEEDS))), "2.38")

    def test_versions_compare_numerically_across_libraries(self):
        needs = [("libc.so.6", [("GLIBC_2.9", 0), ("GLIBC_2.17", 0)]), ("libm.so.6", [("GLIBC_2.29", 0)])]
        self.assertEqual(tap_common.glibc_floor(self.write("bin", make_elf(needs))), "2.29")
        self.assertEqual(tap_common.glibc_floor(self.write("bin32", make_elf(needs, elf_class=1, big_endian=True))), "2.29")

    def test_every_elf_file_in_a_tar_archive_counts(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in (
                ("anvil-cli-9.9.9/LICENSE", b"license text"),
                ("anvil-cli-9.9.9/anvil", make_elf(ANVIL_LIKE_NEEDS)),
                ("anvil-cli-9.9.9/helper", make_elf([("libc.so.6", [("GLIBC_2.41", 0)])])),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("anvil-cli-9.9.9/link")
            link.type = tarfile.SYMTYPE
            link.linkname = "anvil"
            archive.addfile(link)
        self.assertEqual(tap_common.glibc_floor(self.write("cli.tar.gz", buffer.getvalue())), "2.41")

    def test_an_archive_cut_off_after_its_last_member_is_refused(self):
        elf = make_elf(ANVIL_LIKE_NEEDS)
        for compression in ("gz", "xz", "bz2"):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode=f"w:{compression}") as archive:
                info = tarfile.TarInfo("anvil")
                info.size = len(elf)
                archive.addfile(info, io.BytesIO(elf))
            whole = buffer.getvalue()
            with self.subTest(compression):
                self.assertEqual(tap_common.glibc_floor(self.write(f"whole.tar.{compression}", whole)), "2.38")
                with self.assertRaisesRegex(tap_common.SyncError, "damaged archive"):
                    tap_common.glibc_floor(self.write(f"cut.tar.{compression}", whole[:-1]))

    def test_loader_abi_markers_count_and_unknown_glibc_names_are_refused(self):
        relr = [("libc.so.6", [("GLIBC_2.34", 0), ("GLIBC_ABI_DT_RELR", 0)]), ("libstdc++.so.6", [("GLIBCXX_3.4.32", 0)])]
        self.assertEqual(tap_common.glibc_floor(self.write("relr", make_elf(relr))), "2.36")
        weak = [("libc.so.6", [("GLIBC_2.34", 0), ("GLIBC_ABI_SOMETHING_NEW", tap_common.VER_FLG_WEAK)])]
        self.assertEqual(tap_common.glibc_floor(self.write("weak", make_elf(weak))), "2.34")
        for name in ("GLIBC_ABI_SOMETHING_NEW", "GLIBC_PRIVATE"):
            with self.subTest(name=name), self.assertRaisesRegex(tap_common.SyncError, f"unknown glibc version requirement {name}"):
                tap_common.glibc_floor(self.write(name, make_elf([("libc.so.6", [("GLIBC_2.34", 0), (name, 0)])])))

    def test_no_glibc_need_returns_none(self):
        self.assertIsNone(tap_common.glibc_floor(self.write("static", make_elf([("libgcc_s.so.1", [("GCC_3.0", 0)])]))))

    def test_malformed_input_is_a_sync_error(self):
        elf = make_elf(ANVIL_LIKE_NEEDS)
        for name, data in (("truncated", elf[: len(elf) - 20]), ("short", elf[:8]), ("text", b"not an executable")):
            with self.subTest(name=name), self.assertRaises(tap_common.SyncError):
                tap_common.glibc_floor(self.write(name, data))

    def floor_product(self):
        product = copy.deepcopy(self.products["ferrum-edge"])
        product["platforms"]["linux_x86_64"]["glibc_floor"] = True
        self.products["ferrum-edge"] = product
        return product

    def test_sync_records_the_floor_of_the_release_binary(self):
        self.floor_product()
        routes = edge_routes([edge_release("1.2.0", bodies={"ferrum-edge-linux-x86_64": make_elf(ANVIL_LIKE_NEEDS)})])
        self.run_sync(routes)
        lock = tap_common.load_lock("ferrum-edge")
        self.assertEqual(lock["requirements"], {"linux_x86_64": {"glibc": "2.38"}})
        # Only the marked platform is downloaded.
        result, fetcher = self.run_sync(routes, verify=True)
        self.assertEqual(result["status"], "verified")
        self.assertNotIn("https://github.com/ferrum-edge/ferrum-edge/releases/download/v1.2.0/ferrum-edge-linux-aarch64", fetcher.requested)

    def test_verify_and_relock_check_the_recorded_floor(self):
        self.floor_product()
        routes = edge_routes([edge_release("1.2.0", bodies={"ferrum-edge-linux-x86_64": make_elf(ANVIL_LIKE_NEEDS)})])
        self.run_sync(routes)
        lock = tap_common.load_lock("ferrum-edge")
        lock["requirements"]["linux_x86_64"]["glibc"] = "2.17"
        tap_common.write_lock("ferrum-edge", lock)
        with self.assertRaisesRegex(tap_common.SyncError, "requirements changed after the tap locked it"):
            self.run_sync(routes, verify=True)
        result = sync.sync_product(FakeFetcher(routes), "ferrum-edge", self.products["ferrum-edge"], verify=False, write=True, relock=True)
        self.assertEqual(result["status"], "relocked")
        self.assertEqual(tap_common.load_lock("ferrum-edge")["requirements"]["linux_x86_64"]["glibc"], "2.38")

    def test_sync_refuses_a_marked_artifact_without_a_glibc_need(self):
        self.floor_product()
        routes = edge_routes([edge_release("1.2.0", bodies={"ferrum-edge-linux-x86_64": make_elf([])})])
        with self.assertRaisesRegex(tap_common.SyncError, "no versioned glibc requirement"):
            self.run_sync(routes)
        self.assertIsNone(tap_common.load_lock("ferrum-edge"))

    def test_sync_reads_the_floor_only_from_the_admitted_bytes(self):
        self.floor_product()
        release, routes = edge_release("1.2.0", bodies={"ferrum-edge-linux-x86_64": make_elf(ANVIL_LIKE_NEEDS)})
        routes[f"https://github.com/ferrum-edge/ferrum-edge/releases/download/v1.2.0/ferrum-edge-linux-x86_64"] = make_elf([("libc.so.6", [("GLIBC_2.17", 0)])])
        with self.assertRaisesRegex(tap_common.SyncError, "downloaded bytes differ"):
            self.run_sync(edge_routes([(release, routes)]))

    def test_glibc_floor_only_on_linux_platforms(self):
        product = self.floor_product()
        product["platforms"]["macos_arm64"]["glibc_floor"] = True
        with self.assertRaisesRegex(tap_common.SyncError, "only meaningful for Linux"):
            self.run_sync(edge_routes([edge_release("1.2.0", bodies={"ferrum-edge-linux-x86_64": make_elf(ANVIL_LIKE_NEEDS)})]))


class CombinedVerificationTests(TempLockDir):
    """#40: `--verify --keep-downloads` and `--reuse-downloads` share one transfer of the glibc-checked artifact."""

    ASSET = "ferrum-edge-linux-x86_64"
    URL = f"https://github.com/ferrum-edge/ferrum-edge/releases/download/v1.2.0/{ASSET}"
    ELF = make_elf(ANVIL_LIKE_NEEDS)

    def setUp(self):
        super().setUp()
        product = copy.deepcopy(self.products["ferrum-edge"])
        product["platforms"]["linux_x86_64"]["glibc_floor"] = True
        self.keep = self.tmp / "kept"
        self.attested: list[bytes] = []
        for module, name, value in (
            (sync, "load_products", lambda: {"ferrum-edge": product}),
            (verify_artifacts, "load_products", lambda: {"ferrum-edge": product}),
            (verify_artifacts, "verify_attestation", lambda path, *args: self.attested.append(path.read_bytes())),
        ):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.routes = edge_routes([edge_release("1.2.0", bodies={self.ASSET: self.ELF})])
        self.assertEqual(self.run_cli(sync)[0], 0)

    def run_cli(self, module, *argv):
        fetcher = FakeFetcher(self.routes)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(module, "Fetcher", lambda: fetcher), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        return code, out.getvalue() + err.getvalue(), fetcher.requested.count(self.URL)

    def verify_releases(self):
        return self.run_cli(sync, "--verify", "--keep-downloads", str(self.keep))

    def verify_bytes(self):
        return self.run_cli(verify_artifacts, "--reuse-downloads", str(self.keep))

    def kept(self):
        return [path.read_bytes() for path in self.keep.iterdir()]

    def edit_lock(self, change):
        lock = tap_common.load_lock("ferrum-edge")
        change(lock)
        tap_common.write_lock("ferrum-edge", lock)

    def test_the_linux_artifact_is_transferred_once(self):
        code, output, transfers = self.verify_releases()
        self.assertEqual((code, transfers), (0, 1), output)
        self.assertEqual(self.kept(), [self.ELF], "only the inspected artifact is kept")
        code, output, transfers = self.verify_bytes()
        self.assertEqual((code, transfers), (0, 0), output)
        self.assertIn(f"linux_x86_64 {self.ASSET}: OK {sha(self.ELF)}", output)
        self.assertEqual(output.count(": OK "), len(list(verify_artifacts.entries(tap_common.load_lock("ferrum-edge"), set(tap_common.PLATFORMS)))))

    def test_each_command_alone_downloads_for_itself(self):
        self.assertEqual(self.run_cli(sync, "--verify")[::2], (0, 1))
        self.assertEqual(self.run_cli(verify_artifacts)[::2], (0, 1))
        self.assertFalse(self.keep.exists())
        # Nothing was kept: the directory changes nothing.
        self.keep.mkdir()
        self.assertEqual(self.verify_bytes()[::2], (0, 1))

    def test_a_kept_file_that_changed_fails_without_a_second_download(self):
        self.verify_releases()
        path, = self.keep.iterdir()
        for label, data, message in (
            ("changed", b"X" + self.ELF[1:], "downloaded digest"),
            ("truncated", self.ELF[:-1], "downloaded digest"),
            ("empty", b"", "downloaded digest"),
            ("longer", self.ELF + b"X", "artifact is larger than"),
        ):
            with self.subTest(case=label):
                path.write_bytes(data)
                code, output, transfers = self.verify_bytes()
                self.assertEqual((code, transfers), (1, 0), output)
                self.assertIn(f"{self.ASSET}: FAILED: {message}", output)

    def test_a_kept_file_must_have_the_locked_size(self):
        self.verify_releases()
        self.edit_lock(lambda lock: lock["artifacts"]["linux_x86_64"].update(size=len(self.ELF) + 1))
        code, output, _ = self.verify_bytes()
        self.assertEqual(code, 1)
        self.assertIn(f"lock says {len(self.ELF) + 1}", output)

    def test_an_artifact_that_differs_from_the_release_is_not_kept(self):
        self.verify_releases()
        self.routes[self.URL] = self.ELF[:-1]
        code, output, _ = self.verify_releases()
        self.assertEqual(code, 1)
        self.assertIn("downloaded bytes differ", output)
        self.assertEqual(self.kept(), [], "the file kept by the earlier run is gone too")

    def test_release_metadata_and_the_floor_are_still_checked(self):
        for label, change in (
            ("requirements", lambda lock: lock["requirements"]["linux_x86_64"].update(glibc="2.17")),
            ("artifacts", lambda lock: lock["artifacts"]["linux_x86_64"].update(sha256="0" * 64)),
            ("commit", lambda lock: lock.update(commit="b" * 40)),
        ):
            with self.subTest(field=label):
                good = tap_common.load_lock("ferrum-edge")
                self.edit_lock(change)
                code, output, _ = self.verify_releases()
                self.assertEqual(code, 1)
                self.assertIn(f"upstream {label} changed after the tap locked it", output)
                tap_common.write_lock("ferrum-edge", good)

    def test_a_required_attestation_checks_the_kept_bytes(self):
        self.verify_releases()
        self.edit_lock(lambda lock: lock["artifacts"]["linux_x86_64"].update(attested=True))
        code, output, transfers = self.verify_bytes()
        self.assertEqual((code, transfers), (0, 0), output)
        self.assertEqual(self.attested, [self.ELF])
        self.assertIn("(attestation verified)", output)
        path, = self.keep.iterdir()
        path.write_bytes(b"other")
        self.assertEqual(self.verify_bytes()[0], 1)
        self.assertEqual(self.attested, [self.ELF], "unverified bytes never reach the attestation check")

    def test_the_attestation_covers_a_private_copy_even_if_the_kept_file_is_replaced(self):
        self.verify_releases()
        self.edit_lock(lambda lock: lock["artifacts"]["linux_x86_64"].update(attested=True))
        kept, = self.keep.iterdir()

        def replace_then_attest(path, *args):
            kept.write_bytes(b"replaced")
            self.assertNotEqual(path.resolve().parent, self.keep.resolve())
            self.attested.append(path.read_bytes())

        with mock.patch.object(verify_artifacts, "verify_attestation", replace_then_attest):
            code, output, _ = self.verify_bytes()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.attested, [self.ELF])

    def test_a_kept_entry_that_is_not_a_readable_regular_file_fails_alone(self):
        self.verify_releases()
        path, = self.keep.iterdir()
        good = self.tmp / "good"
        good.write_bytes(self.ELF)
        others = len(list(verify_artifacts.entries(tap_common.load_lock("ferrum-edge"), set(tap_common.PLATFORMS)))) - 1
        cases = {
            "directory": path.mkdir,
            "fifo": lambda: os.mkfifo(path),
            "symlink": lambda: path.symlink_to(good),
        }
        if os.geteuid() != 0:
            cases["unreadable"] = lambda: (path.write_bytes(self.ELF), path.chmod(0))
        for label, create in cases.items():
            with self.subTest(case=label):
                path.unlink(missing_ok=True)
                create()
                code, output, transfers = self.verify_bytes()
                self.assertEqual((code, transfers), (1, 0), output)
                self.assertRegex(output, f"{self.ASSET}: FAILED: .*kept download")
                self.assertEqual(output.count(": OK "), others, "the other artifacts are still checked")
                if label == "directory":
                    code, output, _ = self.verify_releases()
                    self.assertEqual(code, 1)
                    self.assertIn("cannot store the download", output)
                    path.rmdir()

    def test_a_download_that_cannot_be_kept_fails_that_product_only(self):
        # "second" has no glibc floor, so nothing of it is downloaded to be kept.
        products = {"ferrum-edge": sync.load_products()["ferrum-edge"], "second": self.products["ferrum-edge"]}
        summary = self.tmp / "summary.json"
        self.keep.mkdir()

        def check():
            summary.unlink(missing_ok=True)
            code, output, _ = self.run_cli(sync, "--verify", "--keep-downloads", str(self.keep), "--summary", str(summary))
            self.assertEqual(code, 1, output)
            first, second = json.loads(summary.read_text())
            self.assertEqual((first["formula"], first["status"]), ("ferrum-edge", "error"))
            self.assertIn(f"{self.ASSET}: cannot store the download", first["error"])
            self.assertEqual((second["formula"], second["status"]), ("second", "verified"))
            self.assertEqual(self.kept(), [])

        with mock.patch.object(sync, "load_products", lambda: products):
            self.assertEqual(self.run_cli(sync)[0], 0)
            with self.subTest(case="replace fails"), mock.patch.object(Path, "replace", side_effect=OSError("disk error")):
                check()
            if os.geteuid() != 0:
                with self.subTest(case="unwritable directory"):
                    self.keep.chmod(0o500)
                    try:
                        check()
                    finally:
                        self.keep.chmod(0o700)

    def test_misused_options_are_usage_errors(self):
        for module, argv in ((sync, ["--keep-downloads", str(self.keep)]), (verify_artifacts, ["--reuse-downloads", str(self.keep)])):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as caught:
                self.run_cli(module, *argv)
            self.assertEqual(caught.exception.code, 2)


class PatternTests(unittest.TestCase):
    def test_a_trailing_newline_is_not_part_of_a_valid_value(self):
        for pattern, value in (
            (tap_common.SHA256_RE, "a" * 64),
            (tap_common.SEMVER_RE, "1.2.3"),
            (tap_common.GLIBC_VERSION_RE, "GLIBC_2.34"),
            (tap_common.GLIBC_FLOOR_RE, "2.34"),
            (generate.CELLAR_PATH, "/opt/homebrew/Cellar"),
            (generate.BOTTLE_TAG, "arm64_tahoe"),
            (generate.BOTTLE_TAG, "x86_64_linux"),
        ):
            with self.subTest(value=value):
                self.assertTrue(pattern.match(value))
                self.assertFalse(pattern.match(value + "\n"))


class UpstreamShapeTests(unittest.TestCase):
    def test_only_a_missing_resource_or_an_empty_list_means_no_attestation(self):
        url = f"{API}/repos/o/r/attestations/sha256:{'a' * 64}?per_page=1"
        for routes, expected in (({}, False), ({url: {"attestations": []}}, False), ({url: {"attestations": [{}]}}, True)):
            self.assertIs(sync.attestation_present(FakeFetcher(routes), "o/r", "a" * 64), expected)
        for answer in ([], {}, "", {"attestations": False}, {"attestations": None}, {"attestations": {"a": 1}}):
            with self.subTest(answer=answer), self.assertRaisesRegex(tap_common.SyncError, "unexpected attestations response"):
                sync.attestation_present(FakeFetcher({url: answer}), "o/r", "a" * 64)

    def test_a_release_tag_must_match_the_whole_pattern_in_ascii(self):
        pattern = tap_common.load_products()["ferrum-edge"]["tag_pattern"]
        url = f"{API}/repos/o/r/releases?per_page=100&page=1"
        tags = ["v1.2.3", "v1.2.4\n", "v\uff12.3.4"]
        found = sync.stable_releases(FakeFetcher({url: [{"tag_name": tag} for tag in tags]}), "o/r", pattern)
        self.assertEqual([release["tag_name"] for _, release in found], ["v1.2.3"])

    def list_releases(self, pages):
        """A call of stable_releases over `pages`, each padded to a full page except the last, and its fetcher."""
        padding = [{"tag_name": "other-product"}] * 100
        fetcher = FakeFetcher({
            f"{API}/repos/o/r/releases?per_page=100&page={number}": (page + padding)[:100] if number < len(pages) else page
            for number, page in enumerate(pages, 1)
        })
        pattern = tap_common.load_products()["ferrum-edge"]["tag_pattern"]
        return (lambda: sync.stable_releases(fetcher, "o/r", pattern)), fetcher

    def test_the_highest_version_wins_on_whatever_page_it_is_listed(self):
        find, _ = self.list_releases([[{"tag_name": "v1.2.0"}], [], [{"tag_name": "v1.2.5"}], [], [], [{"tag_name": "v1.3.0"}], [{"tag_name": "v1.1.0"}]])
        self.assertEqual([release["tag_name"] for _, release in find()], ["v1.3.0", "v1.2.5", "v1.2.0", "v1.1.0"])

    def test_a_release_list_that_cannot_be_read_to_its_end_is_refused(self):
        with mock.patch.object(sync, "MAX_RELEASE_PAGES", 3):
            find, _ = self.list_releases([[{"tag_name": "v1.2.0"}], [], [{"tag_name": "v1.1.0"}]])
            self.assertEqual(len(find()), 2, "a list that ends on the last page is complete")
            find, fetcher = self.list_releases([[{"tag_name": "v1.2.0"}], [], [], [{"tag_name": "v1.3.0"}]])
            with self.assertRaisesRegex(tap_common.SyncError, "o/r: more releases than the 3 pages"):
                find()
            self.assertEqual(len(fetcher.requested), 3)

    def test_a_tag_with_leading_zeros_is_refused_not_locked_under_another_version(self):
        for tag in ("v01.2.3", "v1.02.3", "v1.2.03", "v1.2.00"):
            find, _ = self.list_releases([[{"tag_name": "v1.2.0"}, {"tag_name": tag}]])
            with self.subTest(tag=tag), self.assertRaisesRegex(tap_common.SyncError, f"not a stable X.Y.Z version: '{tag[1:]}'"):
                find()
        find, _ = self.list_releases([[{"tag_name": "v0.10.0"}, {"tag_name": "v0.0.0"}, {"tag_name": "v10.20.30"}]])
        self.assertEqual([version for version, _ in find()], [(10, 20, 30), (0, 10, 0), (0, 0, 0)])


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

    def test_anvil_evidence_of_another_release_is_refused(self):
        evidence = {
            "format": "anvil-release-evidence",
            "release": {"tag": "anvil-v1.0.0", "version": "1.0.0"},
            "source": {"repository": "ferrum-edge/ferrum-anvil", "commit": "c" * 40},
            "targets": [{"target": "aarch64-apple-darwin", "release_check": {"result": "pass"}}],
        }
        kwargs = dict(repository="ferrum-edge/ferrum-anvil", tag="anvil-v1.0.0", version="1.0.0", commit="c" * 40, targets=["aarch64-apple-darwin"])
        for change, message in (
            ({"format": "something-else"}, "unexpected format"),
            ({"release": {"tag": "anvil-v0.9.0", "version": "1.0.0"}}, "describes anvil-v0.9.0, not anvil-v1.0.0"),
            ({"release": {"tag": "anvil-v1.0.0", "version": "0.9.0"}}, "release-evidence.json describes"),
            ({"source": {"repository": "someone-else/ferrum-anvil", "commit": "c" * 40}}, "different repository"),
            ({"targets": [{"target": "aarch64-apple-darwin"}]}, "release check is None"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(tap_common.SyncError, message):
                sync.check_anvil_evidence({**evidence, **change}, **kwargs)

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

    def test_evidence_for_another_tag_or_version_names_both_values(self):
        kwargs = dict(repository="o/r", tag="v1.0.0", version="1.0.0", commit=COMMIT, targets=["t"])
        for tag, version, message in (
            ("v0.9.0", "1.0.0", r"describes v0\.9\.0, not v1\.0\.0$"),
            ("v1.0.0", "0.9.0", r"describes version 0\.9\.0, not 1\.0\.0$"),
            ("v1.0.0", None, r"describes version None, not 1\.0\.0$"),
        ):
            evidence = {"format": "anvil-release-evidence", "release": {"tag": tag, "version": version}}
            with self.subTest(tag=tag, version=version), self.assertRaisesRegex(tap_common.SyncError, message):
                sync.check_anvil_evidence(evidence, **kwargs)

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

    def test_anvil_formulae_state_the_license_of_the_release_they_install(self):
        for formula in generate.ANVIL_FORMULAE:
            for version, apache in (("1.6.0", False), ("1.7.0", False), ("1.7.1", True), ("1.8.0", True), ("2.0.0", True)):
                with self.subTest(formula=formula, version=version):
                    lock = self.lock(formula)
                    lock["version"] = version
                    lock.pop("bottle", None)
                    text = generate.render(formula, lock)
                    self.assertEqual('license "Apache-2.0"' in text, apache)
                    self.assertEqual("licensed under the Apache License 2.0." in text, apache)
                    self.assertEqual('prefix.install "LICENSE"\n' in text, apache)
                    self.assertEqual("PolyForm" in text, not apache)
                    self.assertEqual("LICENSE-COMMERCIAL.md" in text, not apache)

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

    def test_anvil_cli_refuses_hosts_below_the_recorded_glibc_floor(self):
        lock = self.lock("ferrum-anvil-cli")
        floor = lock["requirements"]["linux_x86_64"]["glibc"]
        text = generate.render("ferrum-anvil-cli", lock)
        self.assertIn(f'glibc < Version.new("{floor}")', text)
        self.assertIn(f'reason "The bottle needs glibc {floor} or newer."', text)
        # Pin the guard itself: an always-true satisfy or a disabled install check must fail here.
        self.assertIn("    satisfy { !OS.linux? || !self.class.glibc_too_old? }\n", text)
        self.assertIn(f'    glibc.null? || glibc < Version.new("{floor}")\n', text)
        install = text.split("\n  def install\n", 1)[1].split("\n  end\n", 1)[0]
        self.assertTrue(install.startswith("    if OS.linux? && self.class.glibc_too_old?\n"), install)
        self.assertLess(install.index("odie"), install.index('bin.install "anvil"'))
        major, minor = floor.split(".")[:2]
        higher = f"{major}.{int(minor) + 1}"
        lock["requirements"]["linux_x86_64"]["glibc"] = higher
        raised = generate.render("ferrum-anvil-cli", lock)
        self.assertIn(f'Version.new("{higher}")', raised)
        self.assertIn(f"needs glibc {higher} or newer", raised)
        self.assertNotIn(f'Version.new("{floor}")', raised)
        self.assertNotIn(f"needs glibc {floor} or newer", raised)
        for bad, message in (('2.38") || system("id', "unsafe|not a glibc"), ("2.x", "not a glibc version")):
            lock["requirements"]["linux_x86_64"]["glibc"] = bad
            with self.subTest(value=bad), self.assertRaisesRegex(tap_common.SyncError, message):
                generate.render("ferrum-anvil-cli", lock)
        del lock["requirements"]
        with self.assertRaisesRegex(tap_common.SyncError, "requirements.linux_x86_64.glibc"):
            generate.render("ferrum-anvil-cli", lock)

    def test_templates_use_only_glibc_floors_that_sync_records(self):
        products = tap_common.load_products()
        for formula, product in products.items():
            template = (ROOT / "scripts" / "templates" / f"{formula}.rb.tmpl").read_text()
            used = set(re.findall(r"\{\{requirements\.([a-z0-9_]+)\.glibc\}\}", template))
            marked = {platform for platform, spec in product.get("platforms", {}).items() if spec.get("glibc_floor")}
            with self.subTest(formula=formula):
                self.assertEqual(used, marked)
                self.assertTrue(all(platform.startswith("linux_") for platform in marked))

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


class GenerateCommandTests(TempLockDir):
    """generate-formulae.py as CI (`--check`) and the sync workflow run it, on a scratch Formula directory."""

    def setUp(self):
        super().setUp()
        self.formulae = self.tmp / "Formula"
        patcher = mock.patch.object(generate, "FORMULA_DIR", self.formulae)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lock = json.loads((ROOT / "manifests" / "releases" / "ferrum-edge.json").read_text())
        tap_common.write_lock("ferrum-edge", self.lock)
        self.path = self.formulae / "ferrum-edge.rb"
        self.assertEqual(self.run_cli()[0], 0)
        self.rendered = self.path.read_text()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = generate.main(["--product", "ferrum-edge", *argv])
        return code, err.getvalue()

    def test_check_fails_on_a_hand_edited_or_missing_formula_and_leaves_it_alone(self):
        self.assertEqual(self.run_cli("--check"), (0, ""))
        edited = self.rendered.replace(self.lock["artifacts"]["linux_x86_64"]["sha256"], "0" * 64)
        self.assertNotEqual(edited, self.rendered)
        self.path.write_text(edited)
        code, err = self.run_cli("--check")
        self.assertEqual(code, 1)
        self.assertIn(f'-      sha256 "{"0" * 64}"', err)
        self.assertEqual(self.path.read_text(), edited)
        self.path.unlink()
        self.assertEqual(self.run_cli("--check")[0], 1)
        self.assertFalse(self.path.exists())

    def test_a_lock_that_cannot_be_rendered_keeps_the_committed_formula(self):
        for label, change in (
            ("another formula's lock", {"formula": "ferrum-migration"}),
            ("prerelease", {"version": "9.9.9-rc.1"}),
            ("stale bottles", {"bottle": {"version": "0.0.1"}}),
            ("unrendered resources", {"resources": [{"name": "x", "url": "https://github.com/x", "sha256": "1" * 64}]}),
        ):
            with self.subTest(case=label):
                tap_common.write_lock("ferrum-edge", {**self.lock, **change})
                code, err = self.run_cli()
                self.assertEqual(code, 1)
                self.assertIn("ferrum-edge: error: ", err)
                self.assertEqual(self.path.read_text(), self.rendered)


GUARD_PROBE = r"""
require "json"
require "tmpdir"
require "os/linux/glibc"
path = ARGV.fetch(0)
formula = Formulary.from_contents("ferrum-anvil-cli", Pathname(path), File.read(path))
formula.define_singleton_method(:odie) { |message| raise "odie: #{message}" }
# Keep `install` away from the real Cellar: it runs in a scratch build directory that holds
# the files the archive ships, and installs into a scratch prefix.
build = Pathname(Dir.mktmpdir)
%w[anvil LICENSE LICENSE-COMMERCIAL.md THIRD_PARTY_LICENSES.md].each { |name| (build/name).write("stub") }
Dir.chdir(build)
real_linux = OS.method(:linux?)
results = { "macos_pour" => formula.pour_bottle? }
OS.define_singleton_method(:linux?) { true }
[["old", Version.new("2.17")], ["floor", Version.new(ARGV.fetch(1))], ["newer", Version.new("9.99")],
 ["unknown", Version::NULL]].each do |label, glibc|
  OS::Linux::Glibc.instance_variable_set(:@system_version, glibc)
  scratch = Pathname(Dir.mktmpdir)
  formula.define_singleton_method(:prefix) { |*| scratch }
  %w[anvil LICENSE LICENSE-COMMERCIAL.md THIRD_PARTY_LICENSES.md].each { |name| (build/name).write("stub") }
  install = begin
    formula.install
    (scratch/"bin/anvil").file? ? "ran" : "error: anvil was not installed"
  rescue => e
    e.message.start_with?("odie: ") ? e.message : "error: #{e.class}: #{e.message}"
  end
  results[label] = { "pour" => formula.pour_bottle?, "install" => install }
end
OS.define_singleton_method(:linux?, real_linux)
puts JSON.generate(results)
"""


def brew_tests_enabled() -> bool:
    # TAP_BREW_TESTS=require (scripts/validate-formulae.sh, so CI's Homebrew job cannot skip
    # these), skip (tests that replace brew with a recorder), or unset: run when brew exists.
    mode = __import__("os").environ.get("TAP_BREW_TESTS", "")
    return mode == "require" or (mode != "skip" and shutil.which("brew") is not None)


@unittest.skipUnless(brew_tests_enabled(), "needs Homebrew to load the formula")
class FormulaGuardBehaviourTests(unittest.TestCase):
    """Loads Formula/ferrum-anvil-cli.rb with Homebrew's own loader and runs the guard."""

    def test_old_and_unknown_glibc_are_refused_and_newer_is_accepted(self):
        import os
        import subprocess

        floor = json.loads((ROOT / "manifests" / "releases" / "ferrum-anvil-cli.json").read_text())["requirements"]["linux_x86_64"]["glibc"]
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.rb"
            probe.write_text(GUARD_PROBE)
            env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ENV_HINTS="1")
            out = subprocess.run(
                ["brew", "ruby", str(probe), str(ROOT / "Formula" / "ferrum-anvil-cli.rb"), floor],
                capture_output=True, text=True, check=True, env=env, cwd=tmp, timeout=300,
            ).stdout
        results = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(results["macos_pour"] or sys.platform != "darwin")
        for label in ("old", "unknown"):
            with self.subTest(glibc=label):
                self.assertFalse(results[label]["pour"])
                self.assertRegex(results[label]["install"], rf"^odie: anvil \S+ needs glibc {re.escape(floor)} or newer")
        self.assertIn("this system has glibc 2.17", results["old"]["install"])
        self.assertIn("could not be determined", results["unknown"]["install"])
        for label in ("floor", "newer"):
            with self.subTest(glibc=label):
                self.assertTrue(results[label]["pour"])
                self.assertEqual(results[label]["install"], "ran")


class DesktopCaveatTests(unittest.TestCase):
    """#12: the Finder shortcut commands in the Anvil Desktop caveat work in a fresh home."""

    def caveat_commands(self) -> list[str]:
        text = (ROOT / "Formula" / "ferrum-anvil-desktop.rb").read_text()
        intro = "create a link once"
        self.assertIn(intro, text)
        # The prose ends with a colon; the indented commands follow, up to a blank line.
        block = text.split(intro, 1)[1].split("\n\n", 1)[0].splitlines()
        start = next(i for i, line in enumerate(block) if line.rstrip().endswith(":")) + 1
        commands = [line.strip() for line in block[start:] if line.strip()]
        self.assertTrue(commands)
        return commands

    def run_caveat(self, home: Path, opt: Path) -> subprocess.CompletedProcess:
        script = "\n".join(cmd.replace("#{opt_prefix}", str(opt)) for cmd in self.caveat_commands())
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        return subprocess.run(["/bin/sh", "-eu", "-c", script], env=env, capture_output=True, text=True, check=False)

    def test_link_is_created_in_a_home_without_applications_and_rerunning_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, opt = Path(tmp) / "home with space", Path(tmp) / "opt" / "ferrum-anvil-desktop"
            home.mkdir()
            (opt / "Ferrum Anvil.app").mkdir(parents=True)
            link = home / "Applications" / "Ferrum Anvil.app"
            for attempt in ("first", "second"):
                result = self.run_caveat(home, opt)
                self.assertEqual(result.returncode, 0, f"{attempt} run: {result.stderr}")
                self.assertTrue(link.is_symlink(), f"{attempt} run")
                self.assertEqual(os.readlink(link), str(opt / "Ferrum Anvil.app"))
            self.assertEqual(sorted(p.name for p in link.parent.iterdir()), ["Ferrum Anvil.app"])
            self.assertEqual(list((opt / "Ferrum Anvil.app").iterdir()), [], "no link was created inside the app")

    def test_a_stale_link_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, opt = Path(tmp) / "home", Path(tmp) / "opt"
            (home / "Applications").mkdir(parents=True)
            (opt / "Ferrum Anvil.app").mkdir(parents=True)
            old = Path(tmp) / "old" / "Ferrum Anvil.app"
            old.mkdir(parents=True)
            link = home / "Applications" / "Ferrum Anvil.app"
            link.symlink_to(old)
            result = self.run_caveat(home, opt)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.readlink(link), str(opt / "Ferrum Anvil.app"))
            self.assertEqual(list(old.iterdir()), [], "no link was created inside the old app")

    def test_an_app_bundle_already_in_applications_is_left_alone(self):
        # A copy dragged in from the DMG must not gain a link inside it.
        with tempfile.TemporaryDirectory() as tmp:
            home, opt = Path(tmp) / "home", Path(tmp) / "opt"
            bundle = home / "Applications" / "Ferrum Anvil.app"
            (bundle / "Contents").mkdir(parents=True)
            (opt / "Ferrum Anvil.app").mkdir(parents=True)
            self.run_caveat(home, opt)
            self.assertFalse(bundle.is_symlink())
            self.assertEqual(sorted(p.name for p in bundle.iterdir()), ["Contents"])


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

    def collect_one(self, rebuild, suffix):
        """collect() over one arm64_linux bottle named with `suffix` after ".bottle"."""
        name = "ferrum-gitforgeops"
        entry = {"filename": f"{name}-1.2.0.arm64_linux.bottle{suffix}.tar.gz", "sha256": "4" * 64}
        data = {name: {"formula": {"pkg_version": "1.2.0"},
                       "bottle": {"rebuild": rebuild, "cellar": "any_skip_relocation", "tags": {"arm64_linux": entry}}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bottle.json"
            path.write_text(json.dumps(data))
            return record.collect([path], name, "1.2.0")

    def test_collect_requires_the_filename_homebrew_derives_from_the_rebuild(self):
        # #37: Homebrew requests ".bottle.tar.gz" for rebuild 0 and ".bottle.N.tar.gz" above it.
        for rebuild, suffix in ((0, ""), (1, ".1"), (12, ".12")):
            with self.subTest(rebuild=rebuild, suffix=suffix):
                files, recorded = self.collect_one(rebuild, suffix)
                self.assertEqual(recorded, rebuild)
                self.assertEqual(files["arm64_linux"]["filename"], f"ferrum-gitforgeops-1.2.0.arm64_linux.bottle{suffix}.tar.gz")
        for rebuild, suffix in ((1, ""), (0, ".1"), (0, ".0"), (1, ".2"), (1, ".01"), (12, ".1")):
            with self.subTest(rebuild=rebuild, suffix=suffix), \
                    self.assertRaisesRegex(tap_common.SyncError, "unexpected download filename"):
                self.collect_one(rebuild, suffix)

    def test_collect_refuses_a_rebuild_that_is_not_a_non_negative_integer(self):
        for rebuild, suffix in ((-1, ".-1"), ("1", ".1"), (1.0, ".1"), (True, ".1"), (None, "")):
            with self.subTest(rebuild=rebuild), self.assertRaisesRegex(tap_common.SyncError, "non-negative integer"):
                self.collect_one(rebuild, suffix)


class RecordCommandTests(TempLockDir):
    """record-bottles.py as the publish job runs it, on a scratch lock."""

    NAME = "ferrum-gitforgeops"
    ROOT_URL = "https://github.com/ferrum-edge/homebrew-tap/releases/download/ferrum-gitforgeops-1.2.0"

    def setUp(self):
        super().setUp()
        tap_common.write_lock(self.NAME, {"formula": self.NAME, "version": "1.2.0"})

    def bottle(self, tag, digit, *, rebuild=0):
        suffix = f".{rebuild}" if rebuild else ""
        entry = {"filename": f"{self.NAME}-1.2.0.{tag}.bottle{suffix}.tar.gz", "sha256": digit * 64}
        path = self.tmp / f"{tag}.bottle-json"
        path.write_text(json.dumps({self.NAME: {"formula": {"pkg_version": "1.2.0"}, "bottle": {"rebuild": rebuild, "cellar": "any", "tags": {tag: entry}}}}))
        return path

    def run_cli(self, *paths, root_url=ROOT_URL, formula=NAME):
        """Return the exit code and the recorded {tag: first digit of its digest}; keep stderr in self.err."""
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                code = record.main([formula, "--root-url", root_url, *map(str, paths)])
            except SystemExit as exit_:
                code = exit_.code
        self.err = err.getvalue()
        files = tap_common.load_lock(self.NAME).get("bottle", {}).get("files", {})
        return code, {tag: entry["sha256"][0] for tag, entry in files.items()}

    def test_bottles_of_one_release_accumulate(self):
        self.assertEqual(self.run_cli(self.bottle("arm64_tahoe", "1")), (0, {"arm64_tahoe": "1"}))
        self.assertEqual(self.run_cli(self.bottle("x86_64_linux", "2")), (0, {"arm64_tahoe": "1", "x86_64_linux": "2"}))

    def test_bottles_of_another_rebuild_release_or_version_are_not_carried_over(self):
        # They share one root_url and rebuild in the formula, so a kept entry would name a file that does not exist.
        for label, change, options, rebuild in (
            ("rebuild", {}, {}, 1),
            ("root URL", {}, {"root_url": self.ROOT_URL + "-2"}, 0),
            ("version", {"version": "1.1.0"}, {}, 0),
        ):
            with self.subTest(case=label):
                tap_common.write_lock(self.NAME, {"formula": self.NAME, "version": "1.2.0"})
                self.run_cli(self.bottle("arm64_tahoe", "1"))
                lock = tap_common.load_lock(self.NAME)
                lock["bottle"].update(change)
                tap_common.write_lock(self.NAME, lock)
                self.assertEqual(self.run_cli(self.bottle("x86_64_linux", "2", rebuild=rebuild), **options), (0, {"x86_64_linux": "2"}))
                self.assertEqual(tap_common.load_lock(self.NAME)["bottle"]["rebuild"], rebuild)

    def test_refused_bottles_leave_the_lock_unchanged(self):
        before = tap_common.lock_path(self.NAME).read_text()
        good = self.bottle("arm64_tahoe", "1")
        for label, paths, options, code, message in (
            ("another host", (good,), {"root_url": "https://evil.example/ferrum-edge/homebrew-tap/releases/download/x"}, 2, "must be hosted on this tap"),
            ("another repository", (good,), {"root_url": "https://github.com/someone-else/homebrew-tap/releases/download/x"}, 2, "must be hosted on this tap"),
            ("unknown formula", (good,), {"formula": "ferrum-nope"}, 2, "ferrum-nope does not render bottles"),
            ("mixed rebuilds", (good, self.bottle("x86_64_linux", "2", rebuild=1)), {}, 1, "bottles disagree on rebuild number"),
            ("bad digest", (self.bottle("sequoia", "z"),), {}, 1, "bad digest for sequoia"),
        ):
            with self.subTest(case=label):
                self.assertEqual(self.run_cli(*paths, **options), (code, {}))
                self.assertIn(message, self.err)
                self.assertEqual(tap_common.lock_path(self.NAME).read_text(), before)


class OfflineOpener:
    """Stands in for urllib's opener so the real Fetcher runs offline.

    routes maps a URL prefix to a JSON-able body or an HTTP status code;
    anything unrouted is a test error.
    """

    def __init__(self, routes: dict):
        self.routes = routes
        self.requested: list[str] = []

    def open(self, request, timeout=None):
        url = request.full_url
        self.requested.append(url)
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(url, answer, {404: "Not Found", 410: "Gone"}[answer], {}, io.BytesIO(b""))
                body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                # Like a real response: Fetcher reads Content-Length from its headers.
                return urllib.response.addinfourl(
                    io.BytesIO(body), {"Content-Length": str(len(body))}, url, 200
                )
        raise AssertionError(f"unrouted fetch {url}")


class BatchFailureTests(unittest.TestCase):
    """#14: a required resource that answers 404 or 410 fails that product only."""

    def run_cli(self, main, argv, routes):
        opener = OfflineOpener(routes)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(urllib.request, "build_opener", return_value=opener), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue(), opener.requested

    def test_missing_pypi_release_fails_one_product_and_the_batch_finishes(self):
        migration = tap_common.load_lock("ferrum-migration")
        edge = tap_common.load_lock("ferrum-edge")
        newer = f"v{int(migration['version'].split('.')[0]) + 1}.0.0"
        for status in (404, 410):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                summary = Path(tmp) / "summary.json"
                routes = {
                    # A GitHub release whose package is not on PyPI yet.
                    f"{API}/repos/{migration['repository']}/releases?": [{"tag_name": newer, "id": 1, "html_url": "https://github.com/x"}],
                    f"{API}/repos/{migration['repository']}/git/ref/tags/": {"object": {"type": "commit", "sha": COMMIT}},
                    "https://pypi.org/pypi/": status,
                    f"{API}/repos/{edge['repository']}/releases?": [{"tag_name": edge["tag"]}],
                }
                code, out, _, requested = self.run_cli(
                    sync.main,
                    ["--check", "--product", "ferrum-migration", "--product", "ferrum-edge", "--summary", str(summary)],
                    routes,
                )
                self.assertEqual(code, 1)
                self.assertTrue(any(url.startswith(f"{API}/repos/{edge['repository']}/") for url in requested), "Edge was still checked")
                results = {r["formula"]: r for r in json.loads(summary.read_text())}
                self.assertEqual(set(results), {"ferrum-migration", "ferrum-edge"})
                self.assertEqual(results["ferrum-migration"]["status"], "error")
                self.assertRegex(results["ferrum-migration"]["error"], rf"^https://pypi\.org/pypi/\S+: HTTP {status} ")
                self.assertEqual(results["ferrum-edge"]["status"], "unchanged")
                self.assertIn("ferrum-migration: error (https://pypi.org/pypi/", out)

    def test_a_malformed_tag_fails_one_product_and_the_batch_finishes(self):
        migration = tap_common.load_lock("ferrum-migration")
        edge = tap_common.load_lock("ferrum-edge")
        newer = f"v{int(migration['version'].split('.')[0]) + 1}.0.0"
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.json"
            routes = {
                f"{API}/repos/{migration['repository']}/releases?": [{"tag_name": newer, "id": 1, "html_url": "https://github.com/x"}],
                # An annotated tag whose object id cannot be part of a URL.
                f"{API}/repos/{migration['repository']}/git/ref/tags/": {"object": {"type": "tag", "sha": "\u2603"}},
                f"{API}/repos/{edge['repository']}/releases?": [{"tag_name": edge["tag"]}],
            }
            code, _, _, _ = self.run_cli(
                sync.main,
                ["--check", "--product", "ferrum-migration", "--product", "ferrum-edge", "--summary", str(summary)],
                routes,
            )
            self.assertEqual(code, 1)
            results = {r["formula"]: r["status"] for r in json.loads(summary.read_text())}
            self.assertEqual(results, {"ferrum-migration": "error", "ferrum-edge": "unchanged"})

    def test_malformed_release_data_fails_one_product_and_the_batch_finishes(self):
        migration = tap_common.load_lock("ferrum-migration")
        edge = tap_common.load_lock("ferrum-edge")
        newer = f"v{int(migration['version'].split('.')[0]) + 1}.0.0"
        for name, answer, error in (
            ("not JSON", b"<html>busy</html>", r"^https://pypi\.org/pypi/\S+: not valid JSON: "),
            ("not UTF-8", b'{"info": "\xff"}', r"^https://pypi\.org/pypi/\S+: not valid JSON: "),
            ("UTF-16", '{"urls": []}'.encode("utf-16"), r"^https://pypi\.org/pypi/\S+: not valid JSON: "),
            ("NaN", b'{"urls": NaN}', r"^https://pypi\.org/pypi/\S+: not valid JSON: NaN"),
            ("nested too deeply", b"[" * 200_000, r"^https://pypi\.org/pypi/\S+: not valid JSON: "),
            ("a list, not an object", [], r"^unexpected failure: AttributeError: "),
            ("a null URL", {"urls": [{"packagetype": "sdist", "filename": "f", "url": None, "size": 1}]}, r"^PyPI \S+ \S+: sdist url is None"),
            ("a size in quotes", {"urls": [{"packagetype": "sdist", "filename": "f", "url": "u", "size": "1"}]}, r"^PyPI \S+ \S+: sdist size is '1'"),
            ("a negative size", {"urls": [{"packagetype": "sdist", "filename": "f", "url": "u", "size": -1}]}, r"^PyPI \S+ \S+: sdist size is -1"),
            ("an sdist without its digest", {"urls": [{"packagetype": "sdist", "filename": "f", "url": "u", "size": 1}]}, r"^unexpected failure: KeyError: 'digests'"),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                summary = Path(tmp) / "summary.json"
                routes = {
                    f"{API}/repos/{migration['repository']}/releases?": [{"tag_name": newer, "id": 1, "html_url": "https://github.com/x"}],
                    f"{API}/repos/{migration['repository']}/git/ref/tags/": {"object": {"type": "commit", "sha": COMMIT}},
                    "https://pypi.org/pypi/": answer,
                    f"{API}/repos/{edge['repository']}/releases?": [{"tag_name": edge["tag"]}],
                }
                code, _, _, _ = self.run_cli(
                    sync.main,
                    ["--check", "--product", "ferrum-migration", "--product", "ferrum-edge", "--summary", str(summary)],
                    routes,
                )
                self.assertEqual(code, 1)
                results = {r["formula"]: r for r in json.loads(summary.read_text())}
                self.assertEqual(results["ferrum-migration"]["status"], "error")
                self.assertRegex(results["ferrum-migration"]["error"], error)
                self.assertEqual(results["ferrum-edge"]["status"], "unchanged")

    def test_a_failure_that_quotes_unprintable_upstream_data_is_reported(self):
        # JSON can spell a lone surrogate, which no UTF-8 stream can print.
        message = tap_common.failure_message(tap_common.SyncError("describes \ud800, not v1"))
        self.assertEqual(message, "describes \\ud800, not v1")
        # Every failure of the batch goes through it, also unexpected shapes.
        products = {"first": {}, "second": {}}
        # That includes a corrupt archive or a tag that is not ASCII, which raise what they like.
        for err in (tap_common.SyncError("bad \ud800"), KeyError("\ud800"), ValueError("x"), EOFError(), tarfile.ReadError("x")):
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with self.subTest(err=type(err).__name__), mock.patch.object(sync, "load_products", lambda: products), \
                    mock.patch.object(sync, "sync_product", side_effect=[err, {"formula": "second", "status": "unchanged"}]), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sync.main([]), 1)
                out.flush()
                self.assertIn(b"second: unchanged", out.buffer.getvalue())

    def test_release_evidence_that_is_not_json_is_a_sync_error(self):
        product = tap_common.load_products()["ferrum-anvil-cli"]
        name = product["release_evidence"]["asset"]
        url = f"https://github.com/{product['repository']}/releases/download/v1/{name}"
        release = {"tag_name": "v1", "_repository": product["repository"], "assets": [{"name": name, "browser_download_url": url}]}
        with self.assertRaisesRegex(tap_common.SyncError, f"^{url}: not valid JSON"):
            sync.load_evidence(FakeFetcher({url: b"<html>busy</html>"}), product, release, "1.0.0", COMMIT, ["any"])

    def test_missing_artifact_fails_that_entry_and_verification_continues(self):
        lock = tap_common.load_lock("ferrum-migration")
        entries = [label for label, _ in verify_artifacts.entries(lock, set(tap_common.PLATFORMS))]
        self.assertGreater(len(entries), 1)
        for status in (404, 410):
            with self.subTest(status=status):
                code, _, err, requested = self.run_cli(
                    verify_artifacts.main, ["--product", "ferrum-migration"], {"https://": status}
                )
                self.assertEqual(code, 1)
                self.assertEqual(len(requested), len(entries), "every entry was tried")
                for label in entries:
                    self.assertRegex(err, rf"ferrum-migration {re.escape(label)}: FAILED: https://\S+: HTTP {status} ")


if __name__ == "__main__":
    unittest.main()
