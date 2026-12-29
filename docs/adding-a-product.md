# Adding a product

Add a product only when it ships something people run on a workstation or server outside a
container, and when upstream builds it for at least one platform this tap's CI covers. Do not add
empty or placeholder formulae.

1. **Check upstream.** Inspect the latest stable release: asset names per platform, a checksum file
   (`<asset>.sha256` or `SHA256SUMS`), license files, runtime dependencies (`otool -L`, `ldd`) and
   a command that proves the build works without network services.
2. **Describe it** in `manifests/products.json`. Every product needs `repository` and `tag_pattern`, a
   regular expression that matches the whole tag of a stable release and captures `X.Y.Z` in a group
   named `version`: `"^v(?P<version>\\d+\\.\\d+\\.\\d+)$"`. Set `"bottles": true` if the bottle
   workflow will build the formula; without it, that workflow fails in its last job, after every
   bottle has been built and tested. Pick a kind:
   - `github-binary`: `platforms` maps `macos_arm64`, `macos_x86_64`, `linux_arm64`,
     `linux_x86_64` to `asset` (may use `{version}`) and `checksum` (`sidecar` or `manifest`).
     Optional `files` (paths fetched at the tag's commit), `release_evidence`, `attestations`
     (`optional` or `required`). `release_evidence` needs `asset`, the name of the
     release's evidence file, which must be in the `anvil-release-evidence` format. Every platform
     then also needs `evidence_target`, the name of its target in that file; the sync refuses the
     product if one is missing. Set `"glibc_floor": true` on a Linux platform whose executables
     link the system glibc: the sync then downloads that artifact, reads the newest `GLIBC_x.y`
     version its ELF files require (weak references excepted) and records it in the lock as
     `requirements.<platform>.glibc`, for the template to render into a check that refuses older
     hosts (see `scripts/templates/ferrum-anvil-cli.rb.tmpl`).
   - `github-source`: tag archive, compiled by the formula. Optional `npm_resources` pin npm packages
     the build needs by version and SHA-256. Optional `release_evidence` needs `asset`, as above,
     and a non-empty `targets` list: the targets in that file whose release check must have passed.
   - `pypi-sdist`: `pypi_project`, `release_checksum`, and pinned `python_resources`.
3. **Write the template** `scripts/templates/<formula>.rb.tmpl`. Start with
   `# {{generated_notice}}`. Put `{{resource_blocks}}` where locked resources belong. If the product
   sets `"bottles": true`, put `{{bottle_block}}` on its own line after `livecheck`, with no blank
   line around it; the generator refuses a lock with bottles if the template lacks it.
   Reference locked values as `{{artifacts.macos_arm64.url}}`,
   `{{source.sha256}}` and so on. Include license files, caveats stating the license, and a
   `test do` block that runs the product for real (version, a representative command, a failure
   case). Declare actual runtime dependencies only.
4. **Resolve and render:**
   ```bash
   GITHUB_TOKEN=$(gh auth token) python3 -I scripts/sync-releases.py --product <formula>
   python3 -I scripts/generate-formulae.py --product <formula>
   python3 -I scripts/verify-artifacts.py --product <formula>
   scripts/validate-formulae.sh <formula>
   ```
5. **Add the formula to CI** exclusions in `.github/workflows/ci.yml` for platforms upstream does not
   build, to the bottle workflow's choices if it compiles, and to the README platform table. The
   bottle workflow builds on all four runners by default. A formula that does not support all of
   them needs its own entry in the `case` of the `plan` job in `.github/workflows/bottle-build.yml`.
6. Open a pull request. CI installs, tests, upgrades and uninstalls it on every supported runner.
