#!/usr/bin/env bash
# Fresh install, linkage, test, data retention, upgrade (from the base revision
# when the formula changed) and uninstall of one formula from this checkout's tap.
# Usage: tests/lifecycle.sh <formula> [<base-git-ref>]
# Writes a Markdown benchmark row to $GITHUB_STEP_SUMMARY when it is set.
set -euo pipefail
formula="$1"
base="${2:-}"
tap="ferrum-edge/tap"
repo="$(brew --repo "$tap")"
qualified="$tap/$formula"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"
work="$(mktemp -d)"
edge_conf="$(brew --prefix)/etc/ferrum-edge/ferrum.conf"
marker="lifecycle-retention-marker-$$"
passphrase="lifecycle passphrase $$"

cleanup() {
  git -C "$repo" checkout -q HEAD -- "Formula/$formula.rb"
  # Leave a developer's own Edge configuration exactly as it was.
  if [[ -f "$work/ferrum.conf.orig" ]]; then cp "$work/ferrum.conf.orig" "$edge_conf"; fi
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then rm -f "$desktop_data"/lifecycle-*.txt; fi
  rm -rf "$work"
}
trap cleanup EXIT

# Fully qualified installs trust only the named formula; also trust the tap's
# formulae it needs for `brew test` (e.g. GitForgeOps validates with Edge).
brew trust --formula "$qualified" >/dev/null
while read -r dep; do
  brew trust --formula "$dep" >/dev/null
done < <(brew deps --include-test --full-name "$qualified" | grep "^$tap/" || true)

# Formulae from this tap that a test uses when present. They are never
# declared as dependencies, because Homebrew would then refuse a fully
# qualified install until the user also trusted the second formula.
companion=""
if [[ "$formula" == "ferrum-gitforgeops" ]]; then companion="$tap/ferrum-edge"; fi
if [[ -n "$companion" ]]; then brew install "$companion"; fi

# Version as Homebrew names the keg (version plus _revision).
pkg_version() {
  brew info --json=v2 "$qualified" | python3 -I -c '
import json, sys
f = json.load(sys.stdin)["formulae"][0]
r = f["revision"]
print(f["versions"]["stable"] + ("_%d" % r if r else ""))'
}
linked_version() {
  brew info --json=v2 "$qualified" | python3 -I -c '
import json, sys
print(json.load(sys.stdin)["formulae"][0].get("linked_keg") or "")'
}

# --- Data that users create must survive upgrades, reinstalls and uninstalls ---
# Anvil Desktop keeps profiles in the user's Application Support directory,
# outside the keg. Only touched on CI runners, never on a developer's Mac.
desktop_data="$HOME/Library/Application Support/Ferrum Anvil"
has_data() {
  [[ "$formula" == "ferrum-edge" || "$formula" == "ferrum-anvil-cli" ]] ||
    [[ "$formula" == "ferrum-anvil-desktop" && "${GITHUB_ACTIONS:-}" == "true" ]]
}

seed_data() {  # $1: label for this round
  case "$formula" in
    ferrum-edge)
      [[ -f "$work/ferrum.conf.orig" ]] || cp "$edge_conf" "$work/ferrum.conf.orig"
      echo "# $marker-$1" >> "$edge_conf"
      ;;
    ferrum-anvil-cli)
      local data="$work/anvil-$1" port
      printf '%s\n' "$passphrase" | anvil --data-dir "$data" profile create keep --passphrase-stdin
      # One-shot loopback mock endpoint; the request lands in encrypted history.
      python3 -I - >"$work/port" <<'PY' &
import http.server
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.handle_request()
PY
      local server=$!
      until [[ -s "$work/port" ]]; do sleep 0.2; done
      port="$(cat "$work/port")"
      printf '%s\n' "$passphrase" | anvil --data-dir "$data" send --passphrase-stdin --url "http://127.0.0.1:$port/$marker-$1"
      wait "$server"
      rm -f "$work/port"
      # A workspace with a saved request.
      printf '%s\n' "$passphrase" | anvil --data-dir "$data" workspace create keep --passphrase-stdin
      printf '%s\n' "$passphrase" | anvil --data-dir "$data" add keep saved --passphrase-stdin --url "http://127.0.0.1:9/$marker-$1-saved"
      ;;
    ferrum-anvil-desktop)
      mkdir -p "$desktop_data"
      echo "$marker-$1" > "$desktop_data/lifecycle-$1.txt"
      ;;
  esac
}

data_present() {  # $1: label; files only, no binary needed
  case "$formula" in
    ferrum-edge) grep -qx "# $marker-$1" "$edge_conf" ;;
    ferrum-anvil-cli) [[ -n "$(find "$work/anvil-$1" -type f -print -quit)" ]] ;;
    ferrum-anvil-desktop) grep -qx "$marker-$1" "$desktop_data/lifecycle-$1.txt" ;;
  esac
}

data_readable() {  # $1: label; reopened with the currently installed binary
  data_present "$1"
  case "$formula" in
    ferrum-edge)
      # The kept configuration still loads; a newer template sits beside it.
      ferrum-edge validate --settings "$edge_conf" >/dev/null
      ;;
    ferrum-anvil-cli)
      local out
      out="$(printf '%s\n' "$passphrase" | anvil --data-dir "$work/anvil-$1" history --passphrase-stdin)"
      grep -q "$marker-$1" <<<"$out"
      out="$(anvil --data-dir "$work/anvil-$1" doctor)"
      grep -q "profiles: 1" <<<"$out"
      out="$(printf '%s\n' "$passphrase" | anvil --data-dir "$work/anvil-$1" workspace tree keep --passphrase-stdin)"
      grep -q "$marker-$1-saved" <<<"$out"
      ;;
  esac
}

echo "::group::fresh install $formula"
start=$(date +%s)
brew install --include-test "$qualified"
elapsed=$(( $(date +%s) - start ))
echo "::endgroup::"
echo "::group::linkage and test"
brew linkage --test "$qualified"
brew test --verbose "$qualified" 2>&1 | tee "$work/test.log"
if [[ "$formula" == "ferrum-gitforgeops" ]] && (( $(grep -c "gitforgeops validate" "$work/test.log") < 3 )); then
  echo "the GitForgeOps test skipped the real Ferrum Edge validator" >&2; exit 1
fi
echo "::endgroup::"

cellar="$(brew --cellar "$formula")"
size="$(du -sh "$cellar" | cut -f1)"
deps="$(brew deps --installed "$qualified" | tr '\n' ' ')"
version="$(brew list --versions "$formula")"
# A published bottle Homebrew would use on this platform (its own tag, or an older macOS it accepts)
# must pour. A cellar the bottle DSL cannot match (a string "any_skip_relocation" instead of the
# symbol, #17) makes Homebrew build from source instead, which would otherwise pass every step here.
# Match tags only, as `tag?` does: Homebrew's `bottled?` also checks the cellar and would hide that.
has_bottle="$(brew ruby -e 'print Formulary.factory(ARGV.fetch(0)).stable.bottle_specification.tag?(Utils::Bottles.tag)' "$qualified" | tail -n 1)"
bottled="$(brew info --json=v2 "$qualified" | HAS_BOTTLE="$has_bottle" python3 -I -c '
import json, os, sys
formula = json.load(sys.stdin)["formulae"][0]
poured = bool(formula["installed"][0].get("poured_from_bottle"))
if os.environ["HAS_BOTTLE"] == "true" and not poured:
    sys.exit("%s has a bottle for this platform but was built from source" % formula["full_name"])
print("bottle" if poured else "built here")')"

if [[ "$formula" == "ferrum-anvil-desktop" && "$(uname)" == "Darwin" ]]; then
  app="$(brew --prefix "$formula")/Ferrum Anvil.app"
  echo "::group::Gatekeeper and signature findings"
  codesign -dv "$app" 2>&1 | grep -E "Signature|TeamIdentifier|Identifier" || true
  codesign --verify --strict --verbose=2 "$app"
  echo "quarantine: $(xattr -p com.apple.quarantine "$app" 2>/dev/null || echo none)"
  spctl --assess --type execute -vv "$app" 2>&1 || true
  echo "::endgroup::"
  {
    echo "#### Anvil Desktop on $(sw_vers -productVersion) $(uname -m)"
    echo '```'
    codesign -dv "$app" 2>&1 | grep -E "Signature|TeamIdentifier" || true
    echo "quarantine attribute: $(xattr -p com.apple.quarantine "$app" 2>/dev/null || echo none)"
    spctl --assess --type execute -vv "$app" 2>&1 || true
    echo '```'
  } >> "$summary"
fi

retained="n/a"
if has_data; then
  seed_data fresh
  data_readable fresh
fi

echo "::group::uninstall $formula"
brew uninstall "$qualified"
if brew list --versions "$formula" >/dev/null; then echo "still installed" >&2; exit 1; fi
echo "::endgroup::"

if has_data; then
  echo "::group::data retention across uninstall and reinstall"
  data_present fresh
  brew install "$qualified"
  data_readable fresh
  brew uninstall "$qualified"
  retained="yes"
  echo "::endgroup::"
fi

upgraded="n/a"
if [[ -n "$base" ]] && git -C "$repo" cat-file -e "$base:Formula/$formula.rb" 2>/dev/null \
   && ! git -C "$repo" diff --quiet "$base" HEAD -- "Formula/$formula.rb"; then
  echo "::group::upgrade $formula from $base"
  git -C "$repo" checkout -q "$base" -- "Formula/$formula.rb"
  # The fully qualified install re-trusts the formula: `brew uninstall` above
  # revoked its per-formula trust, as Homebrew does unless the tap is trusted.
  if ! brew install --include-test "$qualified"; then
    # Nobody can have the base installed on this platform, so there is no
    # upgrade path to test. Say so loudly; the new formula was fully tested
    # above. (A change that fixes a broken formula lands here.)
    git -C "$repo" checkout -q HEAD -- "Formula/$formula.rb"
    echo "::warning title=Upgrade untested::$formula from $base does not install on $(uname -s) $(uname -m); upgrade from it was not tested"
    upgraded="untested: base does not install here"
    echo "::endgroup::"
  fi
fi
if [[ "$upgraded" == "n/a" && -n "$base" ]] && git -C "$repo" cat-file -e "$base:Formula/$formula.rb" 2>/dev/null \
   && ! git -C "$repo" diff --quiet "$base" HEAD -- "Formula/$formula.rb"; then
  old="$(pkg_version)"
  if has_data; then seed_data upgrade; fi
  git -C "$repo" checkout -q HEAD -- "Formula/$formula.rb"
  new="$(pkg_version)"
  if [[ "$old" != "$new" ]]; then
    outdated="$(brew outdated "$qualified" || true)"
    grep -q "$formula" <<<"$outdated" || { echo "brew outdated does not report $formula $old" >&2; exit 1; }
    # A failed upgrade fails the job; there is no reinstall fallback.
    brew upgrade "$qualified"
    upgraded="$old -> $new"
  else
    # Same version, changed formula (e.g. its test): users see no upgrade.
    brew reinstall "$qualified"
    upgraded="reinstall $new (formula changed, same version)"
  fi
  [[ "$(linked_version)" == "$new" ]] || { echo "linked keg is $(linked_version), expected $new" >&2; exit 1; }
  if has_data; then data_readable upgrade; fi
  brew test "$qualified"
  brew uninstall "$qualified"
  echo "::endgroup::"
fi

echo "| $formula | $(uname -s) $(uname -m) | $version | $bottled | ${elapsed:-n/a}s | $size | $upgraded | $retained | $deps |" >> "$summary"
