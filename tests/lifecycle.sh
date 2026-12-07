#!/usr/bin/env bash
# Fresh install, linkage, test, upgrade (from the base revision when the
# formula changed) and uninstall of one formula from this checkout's tap.
# Usage: tests/lifecycle.sh <formula> [<base-git-ref>]
# Writes a Markdown benchmark row to $GITHUB_STEP_SUMMARY when it is set.
set -euo pipefail
formula="$1"
base="${2:-}"
tap="ferrum-edge/tap"
repo="$(brew --repo "$tap")"
qualified="$tap/$formula"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

restore() { git -C "$repo" checkout -q HEAD -- "Formula/$formula.rb"; }
trap restore EXIT

brew trust --formula "$qualified" >/dev/null 2>&1 || true

upgraded="n/a"
if [[ -n "$base" ]] && git -C "$repo" cat-file -e "$base:Formula/$formula.rb" 2>/dev/null \
   && ! git -C "$repo" diff --quiet "$base" HEAD -- "Formula/$formula.rb"; then
  echo "::group::install $formula from $base"
  git -C "$repo" checkout -q "$base" -- "Formula/$formula.rb"
  brew install "$qualified"
  old="$(brew list --versions "$formula")"
  restore
  echo "::endgroup::"
  echo "::group::upgrade $formula"
  brew outdated "$qualified" || true
  brew upgrade "$qualified" || brew reinstall "$qualified"
  upgraded="$old -> $(brew list --versions "$formula")"
  echo "::endgroup::"
else
  echo "::group::fresh install $formula"
  start=$(date +%s)
  brew install "$qualified"
  elapsed=$(( $(date +%s) - start ))
  echo "::endgroup::"
fi

echo "::group::linkage and test"
brew linkage --test "$qualified"
brew test --verbose "$qualified"
echo "::endgroup::"

cellar="$(brew --cellar "$formula")"
size="$(du -sh "$cellar" | cut -f1)"
deps="$(brew deps --installed "$qualified" | tr '\n' ' ')"
version="$(brew list --versions "$formula")"
bottled="$(brew info --json=v2 "$qualified" | python3 -c 'import json,sys; d=json.load(sys.stdin)["formulae"][0]; print("bottle" if d["installed"][0].get("poured_from_bottle") else "built here")')"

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

echo "::group::uninstall $formula"
brew uninstall "$qualified"
if brew list --versions "$formula" >/dev/null; then echo "still installed" >&2; exit 1; fi
echo "::endgroup::"

echo "| $formula | $(uname -s) $(uname -m) | $version | $bottled | ${elapsed:-n/a}s | $size | $upgraded | $deps |" >> "$summary"
