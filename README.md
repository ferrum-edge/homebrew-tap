# Ferrum Edge Homebrew Tap

Install, upgrade and remove [Ferrum Edge](https://ferrumedge.com) products with standard
[Homebrew](https://brew.sh) commands on macOS (Apple Silicon and Intel) and Linux.

```bash
# API gateway
brew install ferrum-edge/tap/ferrum-edge

# Anvil CLI (headless API testing)
brew install ferrum-edge/tap/ferrum-anvil-cli

# Migration utility (Kong, NGINX, Traefik, Envoy, Istio -> Ferrum Edge)
brew install ferrum-edge/tap/ferrum-migration

# GitForgeOps CLI (built from the tagged source on your machine)
brew install ferrum-edge/tap/ferrum-gitforgeops

# Anvil Desktop for macOS (built from the tagged source on your Mac)
brew install ferrum-edge/tap/ferrum-anvil-desktop
```

Always use the fully qualified name (`ferrum-edge/tap/<formula>`) the first time. See
[Tap trust](#tap-trust).

## Supported platforms

Only platforms that upstream builds and this tap's CI installs and tests are listed.

| Formula | Command | macOS Apple Silicon | macOS Intel | Linux x86_64 | Linux ARM64 | How it installs |
|---|---|:-:|:-:|:-:|:-:|---|
| `ferrum-edge` | `ferrum-edge` | yes | yes | yes | yes | Upstream release binary, SHA-256 verified |
| `ferrum-anvil-cli` | `anvil` | yes | yes | yes | no upstream build | Upstream release archive, SHA-256 verified |
| `ferrum-migration` | `ferrum-migrate` | yes | yes | yes | yes | PyPI sdist in a private Python 3.13 virtualenv |
| `ferrum-gitforgeops` | `gitforgeops` | yes | no (see below) | yes | yes | Built from the tagged source (bottles when published) |
| `ferrum-anvil-desktop` | `ferrum-anvil-desktop` | yes | no (see below) | n/a | n/a | Built from the tagged source on your Mac (bottles when published) |

Apple Silicon Macs get native ARM64 builds; Rosetta is never required.

**Intel Macs.** Homebrew moved Intel macOS to its
[Tier 3](https://docs.brew.sh/Support-Tiers#tier-3) in September 2026 and no longer publishes Intel
macOS bottles of anything, so every dependency builds from source. Ferrum Edge and Anvil CLI are
single prebuilt binaries and are unaffected. Migration builds Homebrew's Python first, which adds
roughly 20 minutes to the first install. GitForgeOps and Anvil Desktop would first build Rust, LLVM
and Node from source, which takes hours, so the formulae require Apple Silicon. On an Intel Mac, use the
upstream [Anvil Desktop x86_64 DMG](https://github.com/ferrum-edge/ferrum-anvil/releases) or the
[GitForgeOps container image](https://ferrumedge.com/gitops.html).

Linux-only Ferrum Edge capabilities (eBPF capture, the CNI plugin, the node agent, kTLS) are not
available on macOS. Install those through the
[Linux binaries, container images or Helm charts](https://ferrumedge.com/download.html).

## Everyday commands

```bash
brew update                                   # fetch new formula versions
brew outdated                                 # what has a newer release
brew upgrade                                  # upgrade everything, or name a formula
brew info ferrum-edge/tap/ferrum-edge         # version, caveats, install location
brew uninstall ferrum-edge                    # remove the package
brew untap ferrum-edge/tap                    # remove the tap itself
```

Homebrew owns upgrades for anything installed from this tap. Do not mix in the self-updater of a
separately downloaded copy; for Anvil Desktop, the Homebrew build tells you to run `brew upgrade`.

## Tap trust

Homebrew 6 and later load formulae from third-party taps only when you trust them. Installing with the
fully qualified name trusts just that formula:

```bash
brew install ferrum-edge/tap/ferrum-edge
```

To use short names (`brew install ferrum-edge`) or trust the whole tap:

```bash
brew tap ferrum-edge/tap
brew trust --formula ferrum-edge/tap/ferrum-edge   # one formula
brew trust ferrum-edge/tap                         # every current and future formula in this tap
```

`brew uninstall ferrum-edge/tap/<formula>` also removes that formula's trust unless you trusted the
whole tap; installing it again by its fully qualified name trusts it again.

You never need to disable trust enforcement. See [Homebrew's Tap Trust page](https://docs.brew.sh/Tap-Trust).

## Ferrum Edge gateway

Nothing starts automatically and no privileged port is used. The formula installs a loopback-only
development configuration in `$(brew --prefix)/etc/ferrum-edge/`:

| Setting | Value |
|---|---|
| Mode | `file` (resources from `resources.yaml`) |
| Proxy | `127.0.0.1:8000`, plaintext; HTTPS listener off |
| Admin API | `127.0.0.1:9000`, plaintext, read-only in file mode; HTTPS listener off |

```bash
# Foreground
ferrum-edge run --settings "$(brew --prefix)/etc/ferrum-edge/ferrum.conf"

# Background service (launchd on macOS, systemd --user on Linux)
brew services start ferrum-edge
brew services info ferrum-edge
tail -f "$(brew --prefix)/var/log/ferrum-edge.log"
brew services stop ferrum-edge
```

Environment variables override `ferrum.conf`. Your edits to the files in `etc/ferrum-edge` survive
upgrades and uninstalls; a newer template is written beside them as `*.default`. The service runs in
`$(brew --prefix)/var/lib/ferrum-edge`, where relative paths such as the admin audit fallback land.

## Integrity is not operating-system signing

Every artifact this tap installs is pinned to an exact release and verified against a SHA-256 digest
that was cross-checked against the upstream release's own checksum files before the formula was
published. That protects against tampering in transit and against swapped release assets.

It is not Apple Developer ID signing or notarization, nor Windows Authenticode. Ferrum Edge LLC does
not currently hold an Apple Developer ID. Binaries carry ad-hoc signatures only. See
[docs/macos-security.md](docs/macos-security.md).

## Licensing

Ferrum Edge products are licensed under the
[PolyForm Noncommercial License 1.0.0](LICENSE). Commercial use requires a separate commercial
license from Ferrum Edge LLC ([LICENSE-COMMERCIAL.md](LICENSE-COMMERCIAL.md)). Each formula installs
the product's license files and shows this notice in its caveats. Installing through Homebrew
changes nothing about these terms.

## Documentation

- [Architecture](docs/architecture.md): how releases become formulae
- [Release automation](docs/release-automation.md): sync, CI and bottles
- [Adding a product](docs/adding-a-product.md)
- [macOS security and Anvil Desktop](docs/macos-security.md)
- [Troubleshooting](docs/troubleshooting.md)

Report security issues privately as described in [SECURITY.md](SECURITY.md).
