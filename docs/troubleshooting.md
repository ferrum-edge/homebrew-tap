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
Install the Ferrum Edge release your repository pins, then put it on `PATH` or set
`FERRUM_EDGE_BINARY_PATH`. GitForgeOps accepts only validator builds listed in
`.github/ferrum-edge-checksums.txt`.

**Uninstall left files behind**
Configuration in `$(brew --prefix)/etc/ferrum-edge`, logs in `$(brew --prefix)/var/log`, and Anvil
profiles in your application-data directory are kept on purpose. Delete them manually if you want them
gone.
