# Contributing

Changes reach `main` only through pull requests that pass CI and receive code-owner review.

- **Never edit `Formula/*.rb` by hand.** Change `scripts/templates/<formula>.rb.tmpl` or the lock via
  the scripts, then run `python3 -I scripts/generate-formulae.py`. CI rejects formulae that differ
  from their rendering.
- **Version bumps** come from the release sync workflow. To bump manually, run
  `GITHUB_TOKEN=$(gh auth token) python3 -I scripts/sync-releases.py --product <formula>`.
- **Before opening a pull request:**
  ```bash
  python3 -I -m unittest discover -s tests -v
  python3 -I scripts/generate-formulae.py --check
  scripts/validate-formulae.sh
  brew install --verbose ferrum-edge/tap/<formula> && brew test ferrum-edge/tap/<formula>
  ```
  `tests/docker-linux.sh <formula>` runs the install, test and uninstall cycle in the official
  Homebrew Linux image.
- Scripts use the Python standard library only.
- Pin any new GitHub Action to a full commit SHA with a version comment.
- See [docs/adding-a-product.md](docs/adding-a-product.md) before adding a formula.

By contributing you agree that your contribution is licensed under this repository's license terms.
