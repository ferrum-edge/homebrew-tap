#!/usr/bin/env python3
"""Resolve the latest stable upstream release of each product into a lock file.

For every product in manifests/products.json this script:

1. Lists the repository's GitHub releases and keeps only published,
   non-prerelease releases whose tag matches the product's tag pattern.
2. Picks the highest X.Y.Z version (not GitHub's "latest" flag, which a
   later release of a different product in the same repository can move).
3. Resolves the tag to its commit.
4. Validates every expected artifact: it must exist, GitHub's server-side
   asset digest must be present, and it must equal the digest the release
   itself publishes (a `.sha256` sidecar or a SHA256SUMS manifest).
5. Checks release evidence (Anvil's release-evidence.json) and records
   whether GitHub artifact attestations exist for each binary.
   For a Linux platform marked `glibc_floor`, it downloads the artifact and
   records the newest glibc version its executables require.
6. Refuses version regressions. A newest version equal to the locked one is
   reported as unchanged without resolving it again; `--verify` and `--relock`
   re-resolve the locked release and refuse it if its tag or asset digests
   changed after the tap recorded them.
7. Writes manifests/releases/<formula>.json deterministically.

It never executes anything it downloads.

Exit codes: 0 success (with or without changes), 1 validation failure,
2 usage error, 3 `--check` found an available update.
"""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tap_common import (  # noqa: E402
    PLATFORMS,
    PRODUCT_ERRORS,
    Fetcher,
    SyncError,
    dump_json,
    failure_message,
    glibc_floor,
    kept_download,
    load_lock,
    load_products,
    parse_json,
    parse_version,
    require_sha256,
    write_lock,
)

API = "https://api.github.com"
# Bounds the release listing; a list that is longer is refused, not cut short.
MAX_RELEASE_PAGES = 100


# --------------------------------------------------------------------------
# Release discovery
# --------------------------------------------------------------------------


def stable_releases(fetcher: Fetcher, repository: str, tag_pattern: str) -> list[tuple[tuple[int, int, int], dict]]:
    pattern = re.compile(tag_pattern, re.ASCII)
    found = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        batch = fetcher.json(f"{API}/repos/{repository}/releases?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise SyncError(f"{repository}: unexpected releases response")
        for release in batch:
            if release.get("draft") or release.get("prerelease"):
                continue
            match = pattern.fullmatch(release.get("tag_name", ""))
            if not match:
                continue
            release["_repository"] = repository
            found.append((parse_version(match.group("version")), release))
        if len(batch) < 100:
            break
    else:
        # The highest version may be on a page that was not read.
        raise SyncError(f"{repository}: more releases than the {MAX_RELEASE_PAGES} pages that are read")
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def tag_commit(fetcher: Fetcher, repository: str, tag: str) -> str:
    ref = fetcher.json(f"{API}/repos/{repository}/git/ref/tags/{tag}")
    obj = ref["object"]
    # Annotated tags point at a tag object; follow to the commit.
    for _ in range(5):
        if obj["type"] == "commit":
            return require_sha256_or_sha1(obj["sha"], f"{repository}@{tag}")
        if obj["type"] != "tag":
            raise SyncError(f"{repository}@{tag}: tag points at a {obj['type']}")
        obj = fetcher.json(f"{API}/repos/{repository}/git/tags/{obj['sha']}")["object"]
    raise SyncError(f"{repository}@{tag}: tag chain too deep")


def require_sha256_or_sha1(value: str, what: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise SyncError(f"{what}: invalid commit id {value!r}")
    return value


# --------------------------------------------------------------------------
# Checksum sources
# --------------------------------------------------------------------------


def parse_sidecar(text: str, asset: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise SyncError(f"{asset}.sha256: expected exactly one line, found {len(lines)}")
    parts = lines[0].split()
    if len(parts) != 2:
        raise SyncError(f"{asset}.sha256: malformed line")
    digest, name = parts
    if name.lstrip("*").rsplit("/", 1)[-1] != asset:
        raise SyncError(f"{asset}.sha256: names {name!r}, not {asset!r}")
    return require_sha256(digest, f"{asset}.sha256")


def parse_manifest(text: str, asset: str, manifest_name: str) -> str:
    matches = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, name = parts
        if name.lstrip("*").rsplit("/", 1)[-1] == asset:
            matches.add(require_sha256(digest, f"{manifest_name}:{asset}"))
    if not matches:
        raise SyncError(f"{manifest_name} has no entry for {asset}")
    if len(matches) > 1:
        raise SyncError(f"{manifest_name} lists conflicting digests for {asset}")
    return matches.pop()


def api_digest(asset: dict) -> str:
    digest = asset.get("digest")
    if not digest or not digest.startswith("sha256:"):
        raise SyncError(f"{asset.get('name')}: GitHub reports no SHA-256 digest for this asset")
    return require_sha256(digest.split(":", 1)[1], f"{asset['name']} (GitHub digest)")


def find_asset(release: dict, name: str) -> dict:
    hits = [a for a in release.get("assets", []) if a.get("name") == name]
    if len(hits) != 1:
        raise SyncError(f"{release['tag_name']}: expected exactly one asset named {name!r}, found {len(hits)}")
    asset = hits[0]
    if asset.get("state", "uploaded") != "uploaded":
        raise SyncError(f"{name}: asset upload is not complete")
    # The formula downloads from this URL, so it must be the canonical,
    # tag-scoped release download location and nothing else.
    expected = f"https://github.com/{release['_repository']}/releases/download/{release['tag_name']}/{name}"
    if asset.get("browser_download_url") != expected:
        raise SyncError(f"{name}: non-allowlisted download URL {asset.get('browser_download_url')!r}, expected {expected}")
    return asset


def published_digest(fetcher: Fetcher, release: dict, asset_name: str, checksum: dict, cache: dict) -> str:
    source = find_asset(release, checksum["asset"])
    url = source["browser_download_url"]
    if url not in cache:
        cache[url] = fetcher.text(url)
    if checksum["type"] == "sidecar":
        return parse_sidecar(cache[url], asset_name)
    if checksum["type"] == "manifest":
        return parse_manifest(cache[url], asset_name, checksum["asset"])
    raise SyncError(f"unknown checksum type {checksum['type']!r}")


def attestation_present(fetcher: Fetcher, repository: str, digest: str) -> bool:
    """Whether GitHub holds an attestation for digest.

    Only a 404 or an empty list means that there is none. Any other answer is
    refused: read as "none", it would leave the artifact unattested in the lock
    and later checks would skip it.
    """
    data = fetcher.json_or_none(f"{API}/repos/{repository}/attestations/sha256:{digest}?per_page=1")
    if data is None:
        return False
    if not isinstance(data, dict) or not isinstance(data.get("attestations"), list):
        raise SyncError(f"{repository}: unexpected attestations response for sha256:{digest}")
    return bool(data["attestations"])


# --------------------------------------------------------------------------
# Release evidence
# --------------------------------------------------------------------------


def check_anvil_evidence(
    evidence: dict, *, repository: str, tag: str, version: str, commit: str, targets: list[str], artifacts: dict | None = None
) -> dict:
    if evidence.get("format") != "anvil-release-evidence":
        raise SyncError("release-evidence.json: unexpected format")
    release = evidence.get("release", {})
    source = evidence.get("source", {})
    if release.get("tag") != tag:
        raise SyncError(f"release-evidence.json describes {release.get('tag')}, not {tag}")
    if release.get("version") != version:
        raise SyncError(f"release-evidence.json describes version {release.get('version')}, not {version}")
    if source.get("repository") != repository:
        raise SyncError("release-evidence.json names a different repository")
    if source.get("commit") != commit:
        raise SyncError(f"release-evidence.json was built from {source.get('commit')}, but {tag} is {commit}")
    # Without a target nothing below is compared, and the lock would still say
    # that the evidence was checked.
    if not targets:
        raise SyncError("release_evidence names no target to check")
    by_target = {t.get("target"): t for t in evidence.get("targets", [])}
    checked = {}
    for target in targets:
        entry = by_target.get(target)
        if not entry:
            raise SyncError(f"release-evidence.json has no target {target}")
        result = entry.get("release_check", {}).get("result")
        if result != "pass":
            raise SyncError(f"release-evidence.json: {target} release check is {result!r}")
        checked[target] = {"release_check": result, "platform_signed": bool(entry.get("signed"))}
        # The evidence must name the very bytes the tap admits.
        for name, (digest, size) in (artifacts or {}).get(target, {}).items():
            listed = [a for a in entry.get("artifacts", []) if a.get("name") == name]
            if len(listed) != 1:
                raise SyncError(f"release-evidence.json: {target} does not list {name}")
            if listed[0].get("sha256") != digest or listed[0].get("size") != size:
                raise SyncError(f"release-evidence.json: {name} digest or size differs from the release asset")
    return {
        "asset": "release-evidence.json",
        "build_run": evidence.get("build", {}).get("run_url"),
        "targets": checked,
    }


# --------------------------------------------------------------------------
# Product kinds
# --------------------------------------------------------------------------


def resolve_github_binary(fetcher: Fetcher, product: dict, release: dict, version: str, commit: str) -> dict:
    repository = product["repository"]
    if "release_evidence" in product:
        # The evidence is compared only for the targets the platforms name.
        missing = [platform for platform, spec in product["platforms"].items() if not spec.get("evidence_target")]
        if missing:
            raise SyncError(f"release_evidence needs an evidence_target on every platform; missing for {', '.join(sorted(missing))}")
    cache: dict[str, str] = {}
    artifacts = {}
    for platform, spec in product["platforms"].items():
        if platform not in PLATFORMS:
            raise SyncError(f"unknown platform {platform}")
        name = spec["asset"].format(version=version)
        asset = find_asset(release, name)
        server = api_digest(asset)
        published = published_digest(fetcher, release, name, spec["checksum"], cache)
        if server != published:
            raise SyncError(f"{name}: GitHub digest {server} does not match published checksum {published}")
        attested = attestation_present(fetcher, repository, server)
        if product.get("attestations") == "required" and not attested:
            raise SyncError(f"{name}: no GitHub artifact attestation, and this product requires one")
        if type(asset["size"]) is not int or asset["size"] < 0:
            raise SyncError(f"{name}: GitHub reports the size as {asset['size']!r}")
        artifacts[platform] = {
            "asset": name,
            "url": asset["browser_download_url"],
            "sha256": server,
            "size": asset["size"],
            "checksum_source": spec["checksum"]["asset"],
            "attested": attested,
        }
    result: dict[str, Any] = {"artifacts": artifacts}
    requirements = {}
    for platform, spec in sorted(product["platforms"].items()):
        if spec.get("glibc_floor"):
            requirements[platform] = {"glibc": read_glibc_floor(fetcher, platform, artifacts[platform])}
    if requirements:
        result["requirements"] = requirements
    files = {}
    for key, path in sorted(product.get("files", {}).items()):
        url = f"https://raw.githubusercontent.com/{repository}/{commit}/{path}"
        digest, size = fetcher.sha256(url)
        files[key] = {"path": path, "url": url, "sha256": digest, "size": size}
    if files:
        result["files"] = files
    if "release_evidence" in product:
        bound: dict[str, dict] = {}
        for platform, spec in product["platforms"].items():
            art = artifacts[platform]
            bound.setdefault(spec["evidence_target"], {})[art["asset"]] = (art["sha256"], art["size"])
        result["evidence"] = load_evidence(fetcher, product, release, version, commit, sorted(bound), bound)
    return result


def read_glibc_floor(fetcher: Fetcher, platform: str, artifact: dict) -> str:
    """Download a Linux artifact and read the newest glibc its executables need.

    Homebrew installs a prebuilt executable unchanged, so it runs only where the
    host's glibc is at least this new; the formula renders the value into a
    check that refuses older hosts. Reading it from the release bytes keeps the
    check right when upstream moves its build host to a newer distribution.
    """
    if not platform.startswith("linux_"):
        raise SyncError(f"glibc_floor is only meaningful for Linux platforms, not {platform}")
    kept = kept_download(fetcher.keep_dir, artifact["url"]) if fetcher.keep_dir else None
    try:
        if kept:
            kept.unlink(missing_ok=True)  # never leave an earlier run's file behind a failure
        with tempfile.TemporaryDirectory(dir=fetcher.keep_dir) as tmp:
            path = Path(tmp) / artifact["asset"]
            digest, size = fetcher.download(artifact["url"], path)
            if digest != artifact["sha256"] or size != artifact["size"]:
                raise SyncError(f"{artifact['asset']}: downloaded bytes differ from the release asset")
            floor = glibc_floor(path)
            if floor is None:
                raise SyncError(f"{artifact['asset']}: no versioned glibc requirement found; remove glibc_floor for {platform}")
            if kept:
                path.replace(kept)
    except PRODUCT_ERRORS:
        raise  # HTTPError is an OSError too, and is reported with its URL
    except OSError as err:
        raise SyncError(f"{artifact['asset']}: cannot store the download: {err}") from err
    return floor


def load_evidence(
    fetcher: Fetcher, product: dict, release: dict, version: str, commit: str, targets: list[str], artifacts: dict | None = None
) -> dict:
    asset = find_asset(release, product["release_evidence"]["asset"])
    evidence = parse_json(fetcher.text(asset["browser_download_url"]), asset["browser_download_url"])
    return check_anvil_evidence(
        evidence,
        repository=product["repository"],
        tag=release["tag_name"],
        version=version,
        commit=commit,
        targets=targets,
        artifacts=artifacts,
    )


def resolve_github_source(fetcher: Fetcher, product: dict, release: dict, version: str, commit: str) -> dict:
    tag = release["tag_name"]
    url = f"https://github.com/{product['repository']}/archive/refs/tags/{tag}.tar.gz"
    digest, size = fetcher.sha256(url)
    # The archive is addressed by tag: make sure the tag did not move while it
    # was being hashed, so the digest belongs to the recorded commit. (`--verify`
    # re-checks both later; Homebrew enforces the digest at install.)
    if tag_commit(fetcher, product["repository"], tag) != commit:
        raise SyncError(f"{product['repository']}@{tag}: tag moved while the source archive was being hashed")
    result: dict[str, Any] = {"source": {"url": url, "sha256": digest, "size": size}}
    if "npm_resources" in product:
        result["resources"] = [npm_resource(fetcher, res) for res in product["npm_resources"]]
    if "release_evidence" in product:
        # Source builds still require that upstream's own release checks
        # passed for the targets the formula builds.
        targets = product["release_evidence"].get("targets", [])
        result["evidence"] = load_evidence(fetcher, product, release, version, commit, targets)
    return result


def npm_resource(fetcher: Fetcher, res: dict) -> dict:
    """Lock an npm package the formula downloads as a resource.

    npm publishes no SHA-256, so the catalog pins the digest next to the
    version, and the bytes the registry serves must match it.
    """
    package, version = res["npm_package"], res["version"]
    url = f"https://registry.npmjs.org/{package}/-/{package.rsplit('/', 1)[-1]}-{version}.tgz"
    pinned = require_sha256(res["sha256"], f"npm {package} {version}")
    digest, size = fetcher.sha256(url)
    if digest != pinned:
        raise SyncError(f"npm {package} {version}: downloaded digest {digest} != pinned {pinned}")
    return {"name": res["name"], "version": version, "url": url, "sha256": digest, "size": size}


def pypi_sdist(fetcher: Fetcher, project: str, version: str) -> dict:
    data = fetcher.json(f"https://pypi.org/pypi/{project}/{version}/json")
    sdists = [u for u in data.get("urls", []) if u.get("packagetype") == "sdist"]
    if len(sdists) != 1:
        raise SyncError(f"PyPI {project} {version}: expected one sdist, found {len(sdists)}")
    sdist = sdists[0]
    if sdist.get("yanked"):
        raise SyncError(f"PyPI {project} {version}: sdist is yanked")
    for field, kind in (("filename", str), ("url", str), ("size", int)):
        if type(sdist[field]) is not kind or (kind is int and sdist[field] < 0):
            raise SyncError(f"PyPI {project} {version}: sdist {field} is {sdist[field]!r}")
    return {
        "filename": sdist["filename"],
        "url": sdist["url"],
        "sha256": require_sha256(sdist["digests"]["sha256"], f"PyPI {project} {version}"),
        "size": sdist["size"],
    }


def resolve_pypi_sdist(fetcher: Fetcher, product: dict, release: dict, version: str, commit: str) -> dict:
    sdist = pypi_sdist(fetcher, product["pypi_project"], version)
    checksum = product.get("release_checksum")
    if checksum:
        # The same sdist must be on the GitHub release with the same digest:
        # PyPI and GitHub are independent publication channels.
        asset = find_asset(release, sdist["filename"])
        if api_digest(asset) != sdist["sha256"]:
            raise SyncError(f"{sdist['filename']}: PyPI and GitHub release digests differ")
        published = published_digest(fetcher, release, sdist["filename"], checksum, {})
        if published != sdist["sha256"]:
            raise SyncError(f"{sdist['filename']}: {checksum['asset']} does not match PyPI")
        sdist["github_release_match"] = True
    resources = []
    for res in product.get("python_resources", []):
        entry = pypi_sdist(fetcher, res["pypi_project"], res["version"])
        resources.append({"name": res["name"], "version": res["version"], **entry})
    return {"source": sdist, "resources": resources}


RESOLVERS = {
    "github-binary": resolve_github_binary,
    "github-source": resolve_github_source,
    "pypi-sdist": resolve_pypi_sdist,
}


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


def resolve(fetcher: Fetcher, formula: str, product: dict, release: dict, version: str) -> dict:
    commit = tag_commit(fetcher, product["repository"], release["tag_name"])
    lock = {
        "formula": formula,
        "kind": product["kind"],
        "repository": product["repository"],
        "version": version,
        "tag": release["tag_name"],
        "commit": commit,
        "release": {"id": release["id"], "url": release["html_url"], "published_at": release.get("published_at")},
    }
    lock.update(RESOLVERS[product["kind"]](fetcher, product, release, version, commit))
    return lock


IMMUTABLE_FIELDS = ("tag", "commit", "artifacts", "source", "files", "resources")
# Derived from the immutable fields by the tap's own checks: `--verify` requires
# them to match, `--relock` rewrites them when those checks change.
DERIVED_FIELDS = ("evidence", "requirements")


def verify_locked(fetcher: Fetcher, formula: str, product: dict, *, relock: bool = False) -> dict:
    """Re-resolve exactly the locked release and fail if anything about it moved.

    Read-only: never writes the lock, and ignores newer upstream releases, so a
    pending upstream update cannot mask a problem with what users install today.

    With relock=True, the immutable fields (tag, commit, artifact and file
    digests) that the lock has must still match, and the lock is rewritten with
    freshly derived metadata such as release evidence and the glibc floor, and
    with fields it did not record before. Used when the tap's own checks change.
    """
    current = load_lock(formula)
    if current is None:
        raise SyncError(f"{formula}: no lock to verify")
    repository = product["repository"]
    release = fetcher.json_or_none(f"{API}/repos/{repository}/releases/tags/{current['tag']}")
    if not release:
        raise SyncError(f"{formula}: locked release {current['tag']} no longer exists")
    if release.get("draft") or release.get("prerelease"):
        raise SyncError(f"{formula}: locked release {current['tag']} is no longer a stable release")
    match = re.fullmatch(product["tag_pattern"], release.get("tag_name", ""), re.ASCII)
    if not match or match.group("version") != current["version"]:
        raise SyncError(f"{formula}: locked tag {current['tag']} does not match version {current['version']}")
    release["_repository"] = repository
    resolved = resolve(fetcher, formula, product, release, current["version"])
    for field in IMMUTABLE_FIELDS + (() if relock else DERIVED_FIELDS):
        if relock and field not in current:
            continue
        if current.get(field) != resolved.get(field):
            raise SyncError(f"{formula} {current['version']}: upstream {field} changed after the tap locked it")
    status = {"formula": formula, "from": current["version"], "to": current["version"], "status": "verified"}
    if relock:
        if "bottle" in current:
            resolved["bottle"] = current["bottle"]
        status["status"] = "unchanged" if resolved == current else "relocked"
        status["lock"] = resolved
    return status


def sync_product(fetcher: Fetcher, formula: str, product: dict, *, verify: bool, write: bool, relock: bool = False) -> dict:
    if verify:
        return verify_locked(fetcher, formula, product)
    if relock:
        status = verify_locked(fetcher, formula, product, relock=True)
        if write and status["status"] == "relocked":
            write_lock(formula, status["lock"])
        return status
    current = load_lock(formula)
    releases = stable_releases(fetcher, product["repository"], product["tag_pattern"])
    if not releases:
        raise SyncError(f"{formula}: no stable release matches {product['tag_pattern']}")
    newest, release = releases[0]
    newest_text = ".".join(map(str, newest))
    status = {"formula": formula, "from": current["version"] if current else None, "to": newest_text}

    if current:
        locked = parse_version(current["version"])
        if newest < locked:
            raise SyncError(
                f"{formula}: newest stable upstream release is {newest_text}, older than the tap's {current['version']}. "
                "Refusing to regress; investigate a deleted or retagged release."
            )
        if newest == locked:
            status["status"] = "unchanged"
            return status

    resolved = resolve(fetcher, formula, product, release, newest_text)
    status["status"] = "updated"
    if write:
        write_lock(formula, resolved)
    status["lock"] = resolved
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--product", action="append", help="formula name to sync (repeatable; default: all)")
    parser.add_argument("--verify", action="store_true", help="re-resolve exactly the locked releases (read-only) and fail if anything moved")
    parser.add_argument("--check", action="store_true", help="report available updates without writing; exit 3 if any")
    parser.add_argument(
        "--relock",
        action="store_true",
        help="re-resolve the locked releases; if tag, commit and digests are unchanged, rewrite derived metadata (e.g. evidence)",
    )
    parser.add_argument(
        "--keep-downloads",
        type=Path,
        metavar="DIR",
        help="with --verify: keep the artifacts it had to download in DIR, for verify-artifacts.py --reuse-downloads DIR",
    )
    parser.add_argument("--summary", type=Path, help="write a JSON summary of results here")
    args = parser.parse_args(argv)
    if sum((args.verify, args.check, args.relock)) > 1:
        parser.error("--verify, --check and --relock are mutually exclusive")
    if args.keep_downloads and not args.verify:
        parser.error("--keep-downloads needs --verify")

    products = load_products()
    selected = args.product or sorted(products)
    unknown = [name for name in selected if name not in products]
    if unknown:
        parser.error(f"unknown product(s): {', '.join(unknown)}")

    fetcher = Fetcher()
    if args.keep_downloads:
        args.keep_downloads.mkdir(parents=True, exist_ok=True)
        fetcher.keep_dir = args.keep_downloads
    results, failed = [], False
    for formula in selected:
        try:
            result = sync_product(
                fetcher, formula, products[formula], verify=args.verify, write=not (args.check or args.verify), relock=args.relock
            )
        except PRODUCT_ERRORS as err:
            failed = True
            result = {"formula": formula, "status": "error", "error": failure_message(err)}
        except Exception as err:
            # Upstream data can be wrong in more ways than the checks name: JSON
            # of another shape, a corrupt archive, a tag that is no URL. Whatever
            # it is, only this product fails; the traceback shows where.
            traceback.print_exc()
            failed = True
            result = {"formula": formula, "status": "error", "error": failure_message(SyncError(f"unexpected failure: {type(err).__name__}: {err}"))}
        result.pop("lock", None)
        results.append(result)
        print(f"{formula}: {result['status']}" + (f" {result.get('from')} -> {result.get('to')}" if result["status"] == "updated" else "") + (f" ({result['error']})" if "error" in result else ""))

    if args.summary:
        args.summary.write_text(dump_json(results))
    if failed:
        return 1
    if args.check and any(r["status"] == "updated" for r in results):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
