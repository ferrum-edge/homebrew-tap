# Architecture

```text
upstream GitHub releases / PyPI
        │  (stable tags only: no drafts, no prereleases)
        ▼
scripts/sync-releases.py ──► manifests/releases/<formula>.json   (the lock)
        │                         ▲
        │                         │ scripts/record-bottles.py (bottle digests)
        ▼                         │
scripts/generate-formulae.py ◄────┘
        │  + scripts/templates/<formula>.rb.tmpl
        ▼
Formula/<formula>.rb  ──►  brew install ferrum-edge/tap/<formula>
```

## Files

| Path | Role |
|---|---|
| `manifests/products.json` | Which repositories, tag patterns, assets and checksum sources each formula uses. Edited by hand. |
| `manifests/releases/<formula>.json` | The lock: exact version, tag, tag commit, artifact URLs, SHA-256 digests, sizes, evidence, the minimum glibc of Linux executables and bottles. Written only by scripts. |
| `scripts/templates/<formula>.rb.tmpl` | The formula's Ruby, with `{{placeholders}}` for locked values. Edited by hand. |
| `Formula/<formula>.rb` | Rendered output. Never edited by hand; CI fails if it differs from a fresh rendering. |

## Distribution mechanisms

| Kind | Formulae | What the user downloads |
|---|---|---|
| `github-binary` | `ferrum-edge`, `ferrum-anvil-cli` | The upstream release's own platform binary or archive. Nothing compiles. |
| `pypi-sdist` | `ferrum-migration` | The PyPI sdist plus pinned dependency sdists, installed into a formula-private virtualenv. |
| `github-source` | `ferrum-gitforgeops`, `ferrum-anvil-desktop` | The tag's source archive, compiled on the machine (or a bottle built by this tap's CI). |

Binary-backed formulae are not bottles: they download upstream's artifact directly. Bottles are
separate, built by `.github/workflows/bottle-build.yml` with `brew install --build-bottle` and
`brew bottle`, hosted on this repository's releases and referenced by a `bottle do` block that the
generator renders from the lock. Existing upstream archives are never renamed into bottles.

## Verification chain for one artifact

1. The release is published, not a draft or prerelease, and its tag matches the product's pattern.
2. The tag resolves to a commit, recorded in the lock. For source archives (which GitHub serves by
   tag), the tag is resolved again after hashing, so the digest belongs to that commit.
3. The download URL is exactly `https://github.com/<repo>/releases/download/<tag>/<asset>`.
4. GitHub's server-side SHA-256 digest for the asset equals the digest in the release's own
   checksum file (`<asset>.sha256` or `SHA256SUMS`). For PyPI, the PyPI digest equals the GitHub
   release's `SHA256SUMS` entry for the same sdist.
5. Anvil's `release-evidence.json` names the same tag and commit and a passing release check for
   every target the formula ships, and, for Anvil CLI, lists each admitted archive with the same
   name, size and SHA-256.
6. GitHub artifact attestations are recorded where they exist and verified with
   `gh attestation verify` on the very bytes that were hashed, constrained to the release tag, the
   locked commit and, if the product names one (`attestation_signer_workflow`), its release
   workflow. No Ferrum release publishes attestations for binaries yet.
7. CI runs two checks on every lock. `sync-releases.py --verify` re-resolves exactly the locked
   releases, read-only, to detect moved tags or replaced assets. It compares release binaries by
   GitHub's metadata and the published checksums; the only ones it downloads are the Linux binaries
   marked `glibc_floor`. It also hashes source archives, license files and npm packages.
   `verify-artifacts.py` hashes the bytes of every locked item against the lock. On its own it
   downloads all of them. CI passes `--keep-downloads DIR` to the first command and
   `--reuse-downloads DIR` to the second, which then reads the `glibc_floor` binaries from `DIR` and
   downloads the rest. A pull request may not lower any formula's version
   (`scripts/check-no-regression.py`).

When the tap's own checks change what a lock records (for example new evidence fields or the
minimum glibc that `glibc_floor` reads from a Linux executable),
`sync-releases.py --relock --product X` re-resolves the locked release, refuses if its tag, commit
or any recorded digest moved, and rewrites only the derived metadata and fields that the lock did not
have yet. Locks are never edited by hand.
8. Homebrew checks the same SHA-256 at install time.

## What runs where

| Job | Credentials | Executes downloaded code |
|---|---|---|
| CI static, verify-artifacts | read-only token | no |
| CI install matrix | read-only | yes (that is the test) |
| Sync resolve | read-only | no |
| Sync pull-request | contents, PR and actions write (starts CI) | no (applies a patch) |
| Bottle build and pour | read-only | yes |
| Bottle publish | contents, PR and actions write (starts CI) | no (uploads files) |
