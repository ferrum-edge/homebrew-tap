# macOS security and Anvil Desktop distribution

## What Homebrew does and does not give you

| Property | Provided by this tap | How |
|---|---|---|
| The artifact is the exact upstream release | Yes | Pinned version, tag-scoped URL, SHA-256 cross-checked against the release's own checksum file, verified by Homebrew at install |
| Tampering after publication is detected | Yes | CI re-resolves releases (`--verify`) and re-hashes every artifact weekly and on every change |
| Apple knows and vouches for the publisher | **No** | That needs an Apple Developer ID certificate and notarization (Apple Developer Program, US$99/year), which Ferrum Edge LLC does not have |
| Gatekeeper approves the app if it is quarantined | **No** | `spctl --assess` rejects every Ferrum binary: they carry ad-hoc signatures only |

Trust in a Homebrew install rests on Homebrew's tap trust, GitHub's release hosting and the SHA-256
chain above. It is not operating-system publisher trust, and nothing here claims notarization.

## Why Homebrew-installed binaries launch without a Gatekeeper prompt

Gatekeeper evaluates a program when it carries the `com.apple.quarantine` extended attribute, which
browsers and other quarantine-aware apps add to downloads. Homebrew applies quarantine only to Cask
downloads. It does not apply it to formula downloads, bottles, or anything a formula builds; in
Homebrew 7.0.19 the quarantine code lives entirely in `Library/Homebrew/cask/`. That is Homebrew's
behavior for every formula from every tap, including homebrew/core.

This tap never removes quarantine attributes, never calls `xattr -d`, `spctl --master-disable` or
`--no-quarantine`, never asks for `sudo`, and never changes Gatekeeper, SIP or trust settings.

## Anvil Desktop feasibility

### Approach A: build from source on the user's Mac (implemented)

`brew install ferrum-edge/tap/ferrum-anvil-desktop` downloads the `anvil-vX.Y.Z` source archive
(SHA-256 pinned), installs Homebrew's `node` and `rust`, runs `npm ci` against the release's
`package-lock.json` (with `--ignore-scripts`), builds the production frontend and the release Tauri
`.app` with the release's `Cargo.lock` (`--locked`), applies a local ad-hoc signature, verifies it,
and installs `Ferrum Anvil.app` into the formula's prefix with a `ferrum-anvil-desktop` launcher.
The Tauri command-line tool is not the release's own: the formula pins version 2.12.6 (two npm
packages, SHA-256 each), because 2.13 stops when Homebrew's build sandbox refuses its file watch on
`Cargo.toml`. Go back to the release's version once a Tauri release builds in the sandbox again.

Measured on this tap's reference machine (Apple Silicon, 18 cores, macOS 27.2.1) with the formula's
exact build steps, run outside Homebrew because that machine's Command Line Tools were too old for
Homebrew to install anything (see Troubleshooting):

| Measurement | Result |
|---|---|
| `npm ci` (warm npm cache) | 3 s |
| `tauri build --bundles app --ci -- --locked` | 158 s |
| Peak build disk use | 3.2 GB Rust `target/` + 303 MB `node_modules` (temporary; Homebrew deletes the build directory) |
| Installed app | 79 MB, native `arm64` |
| Build-time dependencies | `node`, `rust` (plus their dependencies); none at run time |
| Signature as built by Tauri | linker-signed binary only; the bundle seal did **not** verify (`code has no resources but signature indicates they must be present`) |
| Signature after the formula's ad-hoc signing | `Signature=adhoc`, `TeamIdentifier=not set`; `codesign --verify --strict`: valid on disk, satisfies its Designated Requirement |
| Quarantine attribute | none |
| `spctl --assess --type execute` | rejected (expected: no Developer ID) |
| First launch through LaunchServices (`open`) | no Gatekeeper prompt; main window "Ferrum Anvil" after 1.0 s; app logged `ui_ready` at 734 ms |

Clean-machine numbers (cold caches, GitHub-hosted Apple Silicon macOS runners) are in the CI and
bottle workflow job summaries.

The formula requires Apple Silicon. Homebrew has published no Intel macOS bottles since moving Intel
macOS to Tier 3 in September 2026, so on an Intel Mac Node, Rust and LLVM would build from source
before the app, which takes hours and is untested. Intel Mac users keep the upstream x86_64 DMG.

### Approach B: precompiled bottles (implemented, owner-triggered)

`.github/workflows/bottle-build.yml` builds bottles with `brew install --build-bottle` and
`brew bottle`, pours each one on a fresh runner, runs `brew linkage --test` and `brew test` (which
re-verifies the bundle's code signature after pouring), records signature, quarantine and `spctl`
findings, and publishes the bottles on this repository's releases through a reviewed pull request.

| Question | Finding |
|---|---|
| Apple Silicon and Intel | ARM64 bottles from `macos-15` runners pour on macOS 15 and newer. No Intel bottles: building one would first build Homebrew's Node, Rust and LLVM from source (Tier 3) |
| Prefix relocation | The app bundle holds no Homebrew prefix paths, so `brew bottle` marks it relocatable; the pour job confirms it on a runner that never built it |
| Bundle and resource integrity | `codesign --verify --strict` runs in `brew test` after pouring; any changed file fails it |
| Quarantine and Gatekeeper | Same as Approach A: no quarantine attribute, so no prompt, while `spctl` still rejects. A bottle is not a Developer ID signature |
| Upgrade and uninstall | Ordinary `brew upgrade` / `brew uninstall` of the keg; CI exercises both |
| Data retention | Profiles live in `~/Library/Application Support/Ferrum Anvil` (the same directory the DMG build and the CLI use), outside the keg: kept across upgrades, uninstalls and switches between the DMG and Homebrew builds |

### Approach C: Homebrew Cask of the existing DMG (not used)

Homebrew quarantines cask downloads, so a cask of the current unsigned DMG hits the same
Gatekeeper block as a browser download. Homebrew has deprecated the `--no-quarantine` option that
used to sidestep this, and is phasing casks that fail Gatekeeper checks out of its official repository. Revisit this only after the owner obtains a Developer ID and the release workflow
publishes notarized DMGs ([ferrum-anvil#2](https://github.com/ferrum-edge/ferrum-anvil/issues/2));
at that point a conventional cask becomes the better macOS channel.

## Update ownership

The formula passes Tauri a configuration override that compiles in an empty updater public key,
whatever key a future upstream tree carries, and `brew test` checks the built executable for it.
Without a key the app cannot verify, and therefore never installs, an update: its update check falls
back to pointing at the release page, and Homebrew alone replaces the keg. The formula also sets
`ANVIL_INSTALL_CHANNEL=homebrew` at build time so that an upstream change can make the app say
"managed by Homebrew, run `brew upgrade`" instead.
Independently installed GitHub release builds keep their existing in-app updater.

## Owner-only actions that would add native trust

- Apple Developer Program membership, Developer ID Application certificate and notarization
  credentials (ferrum-anvil#2). Not purchased; requires owner authorization.
