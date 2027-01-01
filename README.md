<p align="center">
  <img src="docs/ferrum_homebrew_tap.png" alt="Ferrum Homebrew Tap" width="400" />
</p>

<h1 align="center">Ferrum Homebrew Tap</h1>

<p align="center"><b>Install. Upgrade. Forge ahead.</b></p>

<p align="center">
  <a href="https://github.com/ferrum-edge/homebrew-tap/actions/workflows/ci.yml"><img src="https://github.com/ferrum-edge/homebrew-tap/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" /></a>
  <a href="https://github.com/ferrum-edge/homebrew-tap/actions/workflows/sync-releases.yml"><img src="https://github.com/ferrum-edge/homebrew-tap/actions/workflows/sync-releases.yml/badge.svg?branch=main" alt="Sync releases" /></a>
  <a href="https://github.com/ferrum-edge/homebrew-tap/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-blue" alt="License" /></a>
  <a href="#supported-platforms"><img src="https://img.shields.io/badge/platforms-macOS%20%7C%20Linux-lightgrey?logo=homebrew" alt="Platforms: macOS and Linux" /></a>
  <img src="https://img.shields.io/badge/Homebrew-6%2B-orange?logo=homebrew" alt="Homebrew 6 or later" />
  <a href="#integrity-is-not-operating-system-signing"><img src="https://img.shields.io/badge/artifacts-SHA--256%20pinned-brightgreen" alt="Every artifact pinned to an exact release and SHA-256 digest" /></a>
</p>

<p align="center">
  <a href="https://ferrumedge.com/homebrew">Website</a> &middot;
  <a href="#supported-platforms">Supported platforms</a> &middot;
  <a href="#tap-trust">Tap trust</a> &middot;
  <a href="docs/architecture.md">Architecture</a>
</p>

The official Homebrew tap for [Ferrum Edge LLC](https://ferrumedge.com) products. Install, upgrade
and remove them with standard [Homebrew](https://brew.sh) commands on macOS (Apple Silicon and
Intel) and Linux.

```bash
# API gateway
brew install ferrum-edge/tap/ferrum-edge

# Anvil CLI (headless API testing)
brew install ferrum-edge/tap/ferrum-anvil-cli

# Migration utility (Kong, NGINX, Traefik, Envoy, Istio, Tyk -> Ferrum Edge)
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
| `ferrum-anvil-cli` | `anvil` | yes | yes | yes, glibc 2.38 or newer | no upstream build | Upstream release archive, SHA-256 verified |
| `ferrum-migration` | `ferrum-migrate` | yes | yes | yes | yes | PyPI sdist in a private Python 3.13 virtualenv |
| `ferrum-gitforgeops` | `gitforgeops` | yes | no (see below) | yes | yes | Built from the tagged source (bottles when published) |
| `ferrum-anvil-desktop` | `ferrum-anvil-desktop` | yes | no (see below) | n/a | n/a | Built from the tagged source on your Mac (bottles when published) |

Apple Silicon Macs get native ARM64 builds; Rosetta is never required.

**Linux glibc.** CI installs and tests the Linux rows on Ubuntu 24.04. Anvil CLI's Linux binary is
built upstream against glibc 2.38 and Homebrew runs it on the system glibc, so it needs a
distribution with glibc 2.38 or newer, such as Ubuntu 24.04, Debian 13, Fedora 39 or RHEL 10. On
older ones (Ubuntu 22.04, Debian 12, RHEL 9, Amazon Linux 2023) the install stops with a message
naming both versions instead of linking an `anvil` that cannot start. The formula reads the minimum
from each release's binary, so the check follows upstream if it moves.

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

Every artifact this tap installs is pinned to an exact release and a SHA-256 digest that Homebrew
checks at install time. Before a formula is published, upstream release binaries and the Migration
source distribution are cross-checked against the upstream release's own checksum files. GitHub
source archives (GitForgeOps, Anvil Desktop) have no upstream checksum file: the tap hashes the
archive itself and confirms the tag still points to the recorded commit, and CI re-checks both. That
protects against tampering in transit and against swapped release assets or moved tags.

It is not Apple Developer ID signing or notarization, nor Windows Authenticode. Ferrum Edge LLC does
not currently hold an Apple Developer ID. Binaries carry ad-hoc signatures only. See
[docs/macos-security.md](docs/macos-security.md).

## Licensing

This tap and the products it distributes are licensed under the
[PolyForm Noncommercial License 1.0.0](LICENSE). Commercial use requires a separate commercial
license from Ferrum Edge LLC ([LICENSE-COMMERCIAL.md](LICENSE-COMMERCIAL.md)). Ferrum Anvil is the
exception: releases after 1.7.0 are licensed under the
[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0). Each formula installs its
product's license files and states the license in its caveats. Installing through Homebrew
changes nothing about these terms.

## Documentation

- [Architecture](docs/architecture.md): how releases become formulae
- [Release automation](docs/release-automation.md): sync, CI and bottles
- [Adding a product](docs/adding-a-product.md)
- [macOS security and Anvil Desktop](docs/macos-security.md)
- [Troubleshooting](docs/troubleshooting.md)

## Related projects

Each formula installs an upstream release from its own repository:

- [Ferrum Edge](https://github.com/ferrum-edge/ferrum-edge) (`ferrum-edge`): the gateway
- [Ferrum Anvil](https://github.com/ferrum-edge/ferrum-anvil) (`ferrum-anvil-cli`, `ferrum-anvil-desktop`): the API client
- [Ferrum Migration](https://github.com/ferrum-edge/ferrum-migration) (`ferrum-migration`): the configuration converter
- [Ferrum Edge GitForgeOps](https://github.com/ferrum-edge/ferrum-edge-git-forge-ops) (`ferrum-gitforgeops`): gateway configuration by pull request

To deploy the server-side products (Edge, Foundry, Nexus) onto Docker Compose, Kubernetes or Linux
VMs instead, see [Ferrum Bastion](https://github.com/ferrum-edge/ferrum-bastion).

## Security

Report security issues privately as described in [SECURITY.md](SECURITY.md). Vulnerabilities in a
product itself go to that product's repository.
