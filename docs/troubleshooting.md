# Troubleshooting

**`Error: Refusing to load ... tap is not trusted`**
Install with the fully qualified name (`brew install ferrum-edge/tap/<formula>`), or trust it:
`brew trust --formula ferrum-edge/tap/<formula>`. See [Tap trust](../README.md#tap-trust).

**`Error: Your Command Line Tools (CLT) does not support macOS N`**
Homebrew refuses to install formulae that have no bottle for your system until the Command Line
Tools match your macOS. Update them in System Settings → Software Update, or reinstall them
(`sudo rm -rf /Library/Developer/CommandLineTools && sudo xcode-select --install`). This also
affects the binary-backed formulae, because Homebrew treats a formula without a bottle as a source
install.

**`anvil X needs glibc N or newer, and this system has glibc M`**
The Anvil CLI Linux binary is built upstream against a recent glibc and Homebrew runs it on your
system's glibc. Use a distribution with that glibc or newer (for 1.1.0: Ubuntu 24.04, Debian 13,
Fedora 39, RHEL 10), or run Anvil from its [release archive](https://github.com/ferrum-edge/ferrum-anvil/releases)
on such a host. The check stops the install before anything is linked.

**`ferrum-anvil-cli` conflicts with `foundry`**
Both install an `anvil` command. Uninstall one, or run the other by full path.

**Ferrum Edge does not start: address already in use**
Ports 8000 and 9000 are taken. Override them for one run, for example
`FERRUM_PROXY_HTTP_PORT=18000 FERRUM_ADMIN_HTTP_PORT=19000 ferrum-edge run --settings …`, or edit
`$(brew --prefix)/etc/ferrum-edge/ferrum.conf`.

**`brew services` shows `error`**
Read `$(brew --prefix)/var/log/ferrum-edge.log`. Validate the configuration with
`ferrum-edge validate --settings "$(brew --prefix)/etc/ferrum-edge/ferrum.conf"`.

**My edited `ferrum.conf` was not updated after an upgrade**
By design. Homebrew keeps your file and writes the new template as `ferrum.conf.default`; compare
them with `diff`.

**`ferrum-anvil-desktop` build fails**
It needs about 4 GB of free disk space and network access to the npm registry and crates.io during
the build. Re-run with `brew install --verbose --debug ferrum-edge/tap/ferrum-anvil-desktop` and
check the log under `~/Library/Logs/Homebrew/ferrum-anvil-desktop/`.

**`gitforgeops validate` cannot find the validator**
GitForgeOps runs `ferrum-edge` from `PATH`, or the binary that `FERRUM_EDGE_BINARY_PATH` names. It
does not compare that binary with a checksum list before running it, so verify it yourself:

1. Find the version your repository pins: `validator.version` in `release/baseline.json`.
2. If `ferrum-edge version` from `brew install ferrum-edge/tap/ferrum-edge` is that version, use it;
   Homebrew checked its SHA-256. This tap installs only the newest release, which can be newer than
   the pin.
3. Otherwise download the asset for your platform (`ferrum-edge-macos-aarch64`,
   `ferrum-edge-macos-x86_64`, `ferrum-edge-linux-aarch64` or `ferrum-edge-linux-x86_64`) and check
   it against the `.sha256` file published beside it. Set your pinned version and platform in the
   first line, and run this in your repository; nothing after a failed step runs:
   ```bash
   version=v1.2.0 asset=ferrum-edge-macos-aarch64
   base="https://github.com/ferrum-edge/ferrum-edge/releases/download/$version"
   dir="$(mktemp -d)" &&
     (cd "$dir" && curl -fLO "$base/$asset" && curl -fLO "$base/$asset.sha256" &&
       shasum -a 256 -c "$asset.sha256" && chmod +x "$asset") &&
     FERRUM_EDGE_BINARY_PATH="$dir/$asset" gitforgeops validate
   ```

**`gitforgeops doctor` warns that the validator is not an allowlisted digest**
`.github/ferrum-edge-checksums.txt` is the allowlist for CI. Its entries are all for the Linux x86_64
binary, and `.github/scripts/install-ferrum-edge.sh`, which the GitForgeOps workflows use, refuses to
install any other build. Local commands do not enforce it: `doctor` reports a mismatch as a warning,
because local results may differ from CI's. On macOS and Linux ARM64 the warning is expected, since
the list cannot contain your platform's binary; the check against the published `.sha256` file above
applies instead. On Linux x86_64 it means that you are not running the build CI runs.

**Uninstall left files behind**
Configuration in `$(brew --prefix)/etc/ferrum-edge`, logs in `$(brew --prefix)/var/log`, and Anvil
profiles in your application-data directory are kept on purpose. Delete them manually if you want them
gone.
