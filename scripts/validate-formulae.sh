#!/usr/bin/env bash
# Static checks for every formula in the tap: Ruby syntax, Homebrew style,
# Homebrew audit (strict, online where available) and generator determinism.
# Usage: scripts/validate-formulae.sh [--online] [formula...]
set -euo pipefail
cd "$(dirname "$0")/.."

# Keep arrays that "${x[@]}" expands non-empty: Bash 3.2 (macOS /bin/bash) treats an empty
# one as unbound under `set -u`.
audit_args=(--strict)
if [[ "${1:-}" == "--online" ]]; then audit_args+=(--online); shift; fi
formulae=("$@")
if [[ ${#formulae[@]} -eq 0 ]]; then
  for f in Formula/*.rb; do formulae+=("$(basename "$f" .rb)"); done
fi

echo "== Ruby syntax"
for f in "${formulae[@]}"; do ruby -c "Formula/$f.rb" >/dev/null; done

echo "== Generated formulae match locks and templates"
python3 -I scripts/generate-formulae.py --check

tap="ferrum-edge/tap"
qualified=()
for f in "${formulae[@]}"; do qualified+=("$tap/$f"); done

echo "== brew style"
brew style --formula "${qualified[@]}"

echo "== brew audit"
brew audit "${audit_args[@]}" --formula "${qualified[@]}"

echo "== brew readall"
brew readall --aliases --os=all --arch=all "$tap"

echo "== Formula guards under Homebrew's loader"
TAP_BREW_TESTS="${TAP_BREW_TESTS:-require}" python3 -I -m unittest discover -s tests -k FormulaGuardBehaviour -v
