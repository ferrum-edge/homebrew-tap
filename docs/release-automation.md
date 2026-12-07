# Release automation

## Release sync (`.github/workflows/sync-releases.yml`)

Runs every six hours, on demand, and on a `repository_dispatch` of type `ferrum-release`
(`client_payload.formula` optional). For each product, in parallel:

1. **Resolve** (read-only token): `sync-releases.py --product X` finds the highest stable release,
   validates it (see [architecture](architecture.md#verification-chain-for-one-artifact)),
   refuses regressions and moved tags, writes the lock and renders the formula.
   `verify-artifacts.py` then downloads and hashes the new artifacts. The job uploads a patch that
   may touch only `manifests/releases/X.json` and `Formula/X.rb`.
2. **Pull request** (write token, never executes downloads): applies the patch on branch
   `sync/X-<version>`. If that branch already exists, it does nothing, so reruns never duplicate a
   pull request. It closes older open `sync/X-*` pull requests as superseded.

Products never share files, so concurrent releases of different products produce independent
pull requests. A per-product concurrency group serializes writers for the same product.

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
| Static checks | unit tests (selection, checksum rejection, regression, moved tags, URL pinning, rendering, bottles), generator determinism, `ruby -c`, `brew style`, `brew audit --strict --online`, `brew readall` |
| Verify upstream artifacts | `sync-releases.py --verify` and `verify-artifacts.py` (every artifact downloaded and hashed; attestations verified where present) |
| Install matrix | macOS 15 ARM64, macOS 15 Intel, Ubuntu 24.04 x86_64 and ARM64: fresh install, `brew linkage --test`, `brew test`, upgrade from the base revision when the formula changed, uninstall. Results and timings in the job summary. |

Pull requests run the install matrix for changed formulae only (all formulae when scripts, tests or
CI change). `main` and the weekly scheduled run cover everything.

## Bottles (`.github/workflows/bottle-build.yml`)

Manually dispatched per formula, normally after a source-built formula's version bump merges:

1. **Build** on the oldest runner image per platform: `brew install --build-bottle`, `brew test`,
   `brew bottle --json --root-url=…/releases/download/<formula>-<version>`.
2. **Pour** each bottle on a fresh runner, run `brew linkage --test` and `brew test`, and record
   signature and Gatekeeper findings for the desktop app.
3. **Publish** (write token, never executes bottles): upload the bottle files to release
   `<formula>-<version>` of this repository, record digests with `record-bottles.py`, regenerate the
   formula and open a pull request.

A version bump drops stale bottle metadata automatically (the generator refuses bottles whose version
differs from the lock), so users build from source until new bottles are merged.

## Repository protections (owner settings)

- Branch protection on `main`: pull request required, one code-owner review, required checks
  *Static checks* and *Verify upstream artifacts* plus the install jobs, no force pushes, no bypass.
- Release immutability enabled for the repository, so published bottle assets cannot be replaced.
- Actions restricted to the pinned actions in use; default workflow token read-only.

## Cost

All of this uses public-repository GitHub Actions minutes and GitHub Releases storage, which are free.
No paid service is used.
