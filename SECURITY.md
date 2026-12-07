# Security Policy

This repository distributes Ferrum Edge products through Homebrew. It contains formula definitions,
release-ingestion scripts and CI workflows; product source code lives in each product's repository.

## Reporting a vulnerability

Do not report security issues in public issues, discussions or pull requests. Email
**contact@ferrumedge.com** with a subject starting with `[SECURITY]`.

Report here, in particular:

- a formula that installs an artifact other than the upstream release it names;
- a way to make the release sync accept a draft, prerelease, regressed, retagged or tampered release;
- a workflow that exposes write credentials to downloaded code or to untrusted pull requests.

Vulnerabilities in a product itself go to that product's repository security policy.

## Supply-chain controls

- Every formula pins an exact version and SHA-256 digest. Mutable `latest` URLs are never used.
- Release ingestion cross-checks GitHub's server-side digest with the release's own checksum file,
  pins download URLs to the release tag, refuses regressions and detects moved tags.
- CI independently downloads and hashes every artifact and verifies GitHub attestations where they
  exist.
- Jobs that execute downloaded code hold read-only credentials; jobs that hold write credentials
  never execute downloaded code.
- GitHub Actions are pinned to full commit SHAs and updated through reviewed Dependabot pull requests.
- All changes reach `main` through reviewed pull requests with required checks.

Homebrew integrity checks are not operating-system code signing. See
[docs/macos-security.md](docs/macos-security.md).
