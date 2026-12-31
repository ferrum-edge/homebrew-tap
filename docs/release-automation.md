# Release automation

## Release sync (`.github/workflows/sync-releases.yml`)

Runs daily (09:23 UTC), on demand, and on a `repository_dispatch` of type `ferrum-release`
(`client_payload.formula` optional). For each product, in parallel:

1. **Resolve** (read-only token): `sync-releases.py --product X` lists the stable releases and
   compares the highest version with the lock. It reads the whole release list; if the list fills
   100 pages, or a matching tag is not a canonical `X.Y.Z` version (`v01.2.3`), the job fails.
   - Lower than the lock: it refuses the regression and the job fails.
   - Equal to the lock: it reports `unchanged` and stops. It does not look at the locked release
     again, so this run does not notice a moved tag or a replaced asset. The CI job *Verify upstream
     artifacts* does ([below](#ci-githubworkflowsciyml)).
   - Higher, or no lock yet: it validates the new release (see
     [architecture](architecture.md#verification-chain-for-one-artifact)), writes the lock and renders
     the formula. `verify-artifacts.py` then downloads and hashes the new artifacts. The job uploads a
     patch that may touch only `manifests/releases/X.json` and `Formula/X.rb`.
2. **Pull request** (write token, never executes downloads). Runs for every product whose resolver
   succeeded, even when another product's resolver failed. It checks out the *current* `main`, then:
   - skips the release if `main` already has that version or newer, or if an open `sync/X-*` pull
     request proposes a newer version;
   - takes only the validated lock from the patch and renders `Formula/X.rb` with `main`'s
     current templates;
   - on branch `sync/X-<version>`: creates and pushes it, or, if an earlier run already pushed it
     with identical content, finishes what that run left undone (opens the missing pull request, or
     dispatches CI if no CI run exists). A pull request that was closed or merged is never reopened;
   - closes only strictly older open `sync/X-*` pull requests as superseded.

Products never share files, so concurrent releases of different products produce independent
pull requests. A per-product concurrency group serializes writers for the same product, and the
version checks above run inside it, so an older run that finishes late cannot replace a newer one.

### Credentials

- Preferred: a GitHub App installed only on this repository with *Contents: write* and
  *Pull requests: write*. Set repository variable `TAP_SYNC_APP_ID` and secret
  `TAP_SYNC_APP_PRIVATE_KEY`. Pull requests it opens trigger CI normally.
- Fallback when the App is not configured: the workflow's own `GITHUB_TOKEN`. Pushes made with it do
  not trigger workflows, so the job dispatches `ci.yml` on the branch; the resulting checks attach to
  the pull request's head commit. The repository setting *Allow GitHub Actions to create pull
  requests* must be on.

No personal access token is used anywhere, and no credential appears in a formula.

### Optional upstream notification

An upstream release workflow can notify the tap after publishing, using a token that can only
dispatch to this repository:

```bash
gh api repos/ferrum-edge/homebrew-tap/dispatches \
  -f event_type=ferrum-release -F client_payload[formula]=ferrum-edge
```

The scheduled run makes this optional.

## CI (`.github/workflows/ci.yml`)

| Job | Checks |
|---|---|
| Static checks | unit tests (selection, checksum rejection, regression, moved tags, URL pinning, evidence binding, rendering, bottles), generator determinism, no version lower than the base on pull requests, `ruby -c`, `brew style`, `brew audit --strict --online`, `brew readall` |
| Verify upstream artifacts | `sync-releases.py --verify` re-resolves exactly the locked releases (read-only; newer upstream releases are ignored) and fails if a tag, digest, file or evidence moved; of the release binaries it downloads only the Linux ones marked `glibc_floor`, and keeps them (`--keep-downloads`). `verify-artifacts.py --reuse-downloads` then hashes every locked artifact and published bottle against the lock, reading those kept files and downloading everything else (without the option it downloads everything), and verifies attestations where present |
| Install matrix | macOS 15 ARM64, macOS 15 Intel (formulae that support it), Ubuntu 24.04 x86_64 and ARM64: fresh install with test dependencies, `brew linkage --test`, `brew test`; for Ferrum Edge and Anvil CLI, user data (an edited `ferrum.conf`; an encrypted Anvil profile with request history) seeded and reopened across uninstall and reinstall; an upgrade check when the formula differs from the base revision ([what it covers](#what-the-upgrade-check-covers)); uninstall. Results and timings in the job summary. |
| Install matrix result | One stable check that passes only if every install job the change selected passed (or none were selected). Require this one, not the individual matrix jobs. |

Pull requests run the install matrix for changed formulae only (all formulae when scripts, tests or
CI change). `main` and the weekly scheduled run cover everything.

### What the upgrade check covers

The base is the pull request's base commit, or the previous commit (`HEAD~1`) on other runs. A green
install job does not by itself mean that an upgrade ran. The *Upgrade* column of the job summary says
what happened:

| Upgrade column | What ran |
|---|---|
| `<old> -> <new>` | The base formula was installed, `brew outdated` reported it, and `brew upgrade` succeeded. There is no reinstall fallback. |
| `reinstall <version> (formula changed, same version)` | The package version did not change, so users see no upgrade. `brew reinstall` ran instead. |
| `untested: base does not install here` | The base formula does not install on this runner. The job shows an *Upgrade untested* warning and still passes. |
| `n/a` | The formula is unchanged from the base, or the base does not have it. |

After an upgrade or a reinstall, the job checks the linked keg's version, reopens seeded data (for
the formulae that have it) and runs `brew test` again.

## Bottles (`.github/workflows/bottle-build.yml`)

Manually dispatched per formula, normally after a source-built formula's version bump merges:

1. **Build** on the oldest available runner image per supported platform (`macos-15`,
   `macos-15-intel` for formulae that support Intel Macs, `ubuntu-24.04`, `ubuntu-24.04-arm`): install dependencies including test dependencies,
   `brew install --build-bottle`, `brew test`,
   `brew bottle --json --root-url=…/releases/download/<formula>-<version>`.
2. **Pour** each bottle on a fresh runner, run `brew linkage --test` and `brew test`, and record
   signature and Gatekeeper findings for the desktop app.
3. **Publish** (write token, never executes bottles), in this order:
   - Locally, before anything is published: `record-bottles.py` checks the formula, version, rebuild
     number and download names in the `brew bottle --json` files and records the digests in the lock,
     `generate-formulae.py` renders the formula, and each bottle file is hashed against its JSON.
     The download name (`filename`, not the local `--` name) must be the one Homebrew derives from
     the rebuild number: `.bottle.tar.gz` for rebuild 0, `.bottle.N.tar.gz` for rebuild N. An
     inconsistency stops the job here.
   - Create release `<formula>-<version>` as a **draft**, upload the bottles under their download
     names, download the draft's assets back and compare every digest.
   - Publish the release and check that Homebrew's public URLs serve the same bytes.
   - Only then push the lock and formula from the first step and open a pull request, whose CI
     installs from the hosted bottles.

   A published release is never modified. If it already holds exactly these bottles, the job carries
   on to the pull request; if it holds others, the job fails. A leftover draft from a failed run is
   emptied and refilled.

`brew bottle --json` records relocatable cellars as plain strings (`"any_skip_relocation"`). The
generator renders them as the symbols the bottle DSL needs (`cellar: :any_skip_relocation`), as
`brew bottle --merge` does: a string there is a literal Cellar path, and Homebrew would build from
source instead of pouring. `tests/lifecycle.sh` fails when a formula has a bottle for the runner's
platform and the install did not pour it.

A version bump drops stale bottle metadata automatically (the generator refuses bottles whose version
differs from the lock), so users build from source until new bottles are merged.

## Repository protections (owner settings)

- Branch protection on `main`: pull request required, one code-owner review, required checks
  *Static checks*, *Verify upstream artifacts* and *Install matrix result*, no force pushes, no
  bypass.
- Release immutability enabled for the repository, so published bottle assets cannot be replaced.
- Actions restricted to the pinned actions in use; default workflow token read-only.

## Cost

All of this uses public-repository GitHub Actions minutes and GitHub Releases storage, which are free.
No paid service is used.
