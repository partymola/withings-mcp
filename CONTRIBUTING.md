# Contributing to withings-mcp

Thanks for your interest in contributing. This is a community MCP server for the Withings Health API.

## Getting started

### Prerequisites

- Python 3.13+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A Withings developer account and registered application ([dashboard](https://developer.withings.com/dashboard))

### Set up the dev environment

```bash
git clone https://github.com/partymola/withings-mcp
cd withings-mcp
uv venv --python 3.13 .venv
uv pip install -e ".[dev]"
```

### Install the pre-commit hook

The repo ships with `scripts/check-no-data.sh`, which blocks commits that stage database or backup files, files under `config/` other than `.gitkeep` and examples, or large files:

```bash
ln -sf ../../scripts/check-no-data.sh .git/hooks/pre-commit
```

Please install it before your first commit. It does not read file contents, so it cannot catch a secret pasted into code.

CI runs the same script over each commit a pull request adds, once it is pushed. A commit that adds or changes a refused file fails the check even if a later commit removes, shrinks or moves the file. By then the file is public on GitHub, and rewriting the branch does not take it back: the old commit stays reachable by its SHA and in forks. So:

1. If the file held a credential, revoke or rotate it first.
2. Remove the file from every commit that adds or changes it, for example with `git rebase -i`. Mark each such commit `edit`. At each stop, run `git rm --cached <file>`, move the file out of the repository folder so a later commit that touches it cannot stop the rebase, then run `git commit --amend` and `git rebase --continue`. If the branch has merge commits, ask the maintainer first: `git rebase -i` drops them by default.
3. Force-push the branch.
4. If real data went up, tell the maintainer privately, as described under [Security](#security).

If a refused file really belongs in the repo, say so in the pull request.

### Run the test suite

```bash
.venv/bin/python -m pytest tests/ -v      # .venv\Scripts\python on Windows
```

CI runs this on Linux, macOS and Windows. Tests are fully offline - no real API calls, no real tokens. Fixtures use fictional data and round numbers; never paste real health measurements into tests.

### Run lint checks

```bash
.venv/bin/python -m ruff check src tests
.venv/bin/python -m ruff format --check src tests
```

## Making changes

- **Open an issue first** for non-trivial changes (new tools, schema migrations, new measurement types, breaking changes). Small fixes (typos, bug fixes, docs) can go straight to a PR.
- Keep PRs small and focused.
- Add or update tests for any behaviour change.
- This server is intentionally read-only - PRs that add write tools will not be accepted.
- Run `ruff check src tests` and `ruff format --check src tests` before opening a PR.
- Run `pytest tests/ -v` before opening a PR.

## Releases (maintainers)

1. Bump `version` in `pyproject.toml`, run `uv lock` so the tracked lockfile records the new version, and turn the `[Unreleased]` CHANGELOG heading into `## [X.Y.Z] - YYYY-MM-DD`, adding the compare link at the foot of the file.
2. Push to `main` and wait for CI to pass on that commit.
3. Tag it `vX.Y.Z` and push the tag by name.
4. Create the GitHub Release.

Step 4 is what publishes: `publish.yml` runs on `release: published`, not on the tag push, so the tag on its own ships nothing. It builds the distribution, checks the sdist for secret-shaped files, uploads to PyPI via Trusted Publishing, then registers the release in the MCP registry.

**Do not hand-edit `server.json`'s `version` or `packages[0].version`.** The workflow rewrites both from the tag before publishing, so the values committed to the repo are deliberately left behind and are not a bug. To see what actually published, query the registry rather than reading the file:

```bash
curl -s "https://registry.modelcontextprotocol.io/v0/servers?search=io.github.partymola/withings-mcp"
```

The registry step can fail on its first attempts while PyPI's description catches up; it retries, and a failure there means the PyPI upload still succeeded. `--version` reads the installed package metadata, so it follows `pyproject.toml`.

## Pull requests

- Branch off `main`.
- Reference any related issue.
- Maintainer aims to reply within ~7 days. Feel free to bump if you don't hear back.

## Reporting issues

Helpful details to include:

- Python version (`python --version`)
- MCP client (Claude Desktop, Claude Code, other)
- Withings device model if relevant
- Steps to reproduce
- Relevant log output, with any tokens, user IDs, or measurement values redacted

## Security

Please do not open a public issue for credential, OAuth-flow, or token-leak issues. Use [GitHub's private vulnerability reporting](https://github.com/partymola/withings-mcp/security/advisories/new) instead.

## License

By contributing, you agree that your contributions are licensed under GPL-3.0-or-later, the project's license.
