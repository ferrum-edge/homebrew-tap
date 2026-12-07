# AGENTS.md - Ferrum Edge Homebrew tap

Homebrew tap for Ferrum Edge LLC products. Read `README.md` and `docs/architecture.md` first.

## Rules

- `Formula/*.rb` is generated. Edit `scripts/templates/*.rb.tmpl` or the lock through
  `scripts/sync-releases.py` / `scripts/record-bottles.py`, then run
  `python3 -I scripts/generate-formulae.py`. Never hand-edit a formula or a file in
  `manifests/releases/`.
- Never point a formula at a mutable URL (`/latest/`, a branch, `main`). Every artifact needs an exact
  tag and a SHA-256.
- Never rename upstream archives as bottles. Bottles come only from `brew bottle` in
  `.github/workflows/bottle-build.yml`.
- Do not add a formula, platform or claim that CI has not installed and tested.
- Do not remove quarantine attributes, disable Gatekeeper or SIP, or describe ad-hoc signatures as
  notarization.
- Do not give write credentials to a job that executes downloaded artifacts.
- Pin GitHub Actions to full commit SHAs.
- Keep product license terms (PolyForm Noncommercial 1.0.0 with commercial licensing) intact in
  formulae and caveats.

## Commands

```bash
python3 -I -m unittest discover -s tests -v       # offline unit tests
python3 -I scripts/generate-formulae.py --check   # generated output is current
scripts/validate-formulae.sh                      # ruby -c, brew style, audit, readall
GITHUB_TOKEN=$(gh auth token) python3 -I scripts/sync-releases.py --verify
GITHUB_TOKEN=$(gh auth token) python3 -I scripts/sync-releases.py --relock --product X  # after changing what locks record
python3 -I scripts/verify-artifacts.py
tests/docker-linux.sh ferrum-edge                 # Linux lifecycle in Docker
```
