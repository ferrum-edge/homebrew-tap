#!/usr/bin/env bash
# Install, test, upgrade-check and uninstall tap formulae inside the official
# Homebrew Linux image. Usage: tests/docker-linux.sh [--platform linux/amd64] formula...
# The tap is mounted read-only and tapped from a local clone; nothing is pushed.
set -euo pipefail
# Non-empty array: Bash 3.2 (macOS /bin/bash) treats an empty "${x[@]}" as unbound under `set -u`.
run_args=(run --rm)
if [[ "${1:-}" == "--platform" ]]; then run_args+=(--platform "$2"); shift 2; fi
# Physical path, so the mount is the same however the checkout was reached (issue #41).
repo="$(cd "$(dirname "$0")/.." && pwd -P)"
docker "${run_args[@]}" -v "$repo:/tap:ro" -e FORMULAE="$*" homebrew/brew:latest bash -euo pipefail -c '
  export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1 HOMEBREW_NO_ENV_HINTS=1
  git config --global --add safe.directory "*"
  brew update --quiet >/dev/null 2>&1 || brew update
  echo "== $(brew --version | head -1) on $(uname -m)"
  git clone -q /tap /tmp/tap-src
  brew tap ferrum-edge/tap /tmp/tap-src
  for f in $FORMULAE; do
    echo "== install $f"
    start=$(date +%s)
    if [[ "$f" == "ferrum-gitforgeops" ]]; then brew install ferrum-edge/tap/ferrum-edge; fi
    brew install --include-test "ferrum-edge/tap/$f"
    echo "== installed $f in $(( $(date +%s) - start ))s"
    brew linkage --test "ferrum-edge/tap/$f" || brew linkage "ferrum-edge/tap/$f"
    echo "== test $f"
    brew test --verbose "ferrum-edge/tap/$f"
    brew info "ferrum-edge/tap/$f" | head -3
    brew outdated "ferrum-edge/tap/$f" && echo "== $f not outdated"
    echo "== uninstall $f"
    brew uninstall "ferrum-edge/tap/$f"
    test -z "$(brew list --formula | grep -x "$f" || true)"
    echo "== $f OK"
  done
'
