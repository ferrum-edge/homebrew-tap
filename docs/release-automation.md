# Release automation

## Release sync (`.github/workflows/sync-releases.yml`)

Runs daily (09:23 UTC), on demand, and on a `repository_dispatch` of type `ferrum-release`
(`client_payload.formula` optional). For each product, in parallel:

1. **Resolve** (read-only token): `sync-releases.py --product X` finds the highest stable release,
   validates it (see [architecture](architecture.md#verification-chain-for-one-artifact)),
   refuses regressions and moved tags, writes the lock and renders the formula.
   `verify-artifacts.py` then downloads and hashes the new artifacts. The job uploads a patch that
   may touch only `manifests/releases/X.json` and `Formula/X.rb`.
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
| Verify upstream artifacts | `sync-releases.py --verify` re-resolves exactly the locked releases (read-only; newer upstream releases are ignored) and fails if a tag, digest, file or evidence moved; `verify-artifacts.py` downloads and hashes every locked artifact and published bottle, and verifies attestations where present |
| Install matrix | macOS 15 ARM64, macOS 15 Intel (formulae that support it), Ubuntu 24.04 x86_64 and ARM64: fresh install with test dependencies, `brew linkage --test`, `brew test`; for Ferrum Edge and Anvil CLI, user data (an edited `ferrum.conf`; an encrypted Anvil profile with request history) seeded and reopened across uninstall and reinstall; a strict `brew upgrade` from the base revision when the formula changed (version and linked keg checked, data reopened); uninstall. Results and timings in the job summary. |
| Install matrix result | One stable check that passes only if every install job the change selected passed (or none were selected). Require this one, not the individual matrix jobs. |

Pull requests run the install matrix for changed formulae only (all formulae when scripts, tests or
CI change). `main` and the weekly scheduled run cover everything.

## Bottles (`.github/workflows/bottle-build.yml`)

Manually dispatched per formula, normally after a source-built formula's version bump merges:

1. **Build** on the oldest available runner image per supported platform (`macos-15`,
   `macos-15-intel` for formulae that support Intel Macs, `ubuntu-24.04`, `ubuntu-24.04-arm`): install dependencies including test dependencies,
   `brew install --build-bottle`, `brew test`,
   `brew bottle --json --root-url=…/releases/download/<formula>-<version>`.
2. **Pour** each bottle on a fresh runner, run `brew linkage --test` and `brew test`, and record
   signature and Gatekeeper findings for the desktop app.
3. **Publish** (write token, never executes bottles): create release `<formula>-<version>` as a
   **draft**, upload each bottle under the download name from `brew bottle --json` (`filename`, not
   the local `--` name), download the draft's assets back and compare every digest, then publish the
   release and check that Homebrew's public URLs serve the same bytes. Only then record digests with
   `record-bottles.py`, regenerate the formula and open a pull request, whose CI installs from the
   hosted bottles. An already published release is never modified; a leftover draft from a failed
   run is emptied and refilled.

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
