# withings-mcp - agent guide

`CLAUDE.md` symlinks to this file. It orients AI agents and contributors working *in* the code, and deliberately does not repeat the user-facing docs:

- **What it is, install, auth, tools, config, CLI, usage** -> [README.md](README.md)
- **Dev environment, running tests, pre-commit hook, PR & security process** -> [CONTRIBUTING.md](CONTRIBUTING.md)

**This is a public open-source repository and health data is sensitive PII.** Read the Data Safety Rules before committing.

## Data Safety Rules

Before committing ANY change, verify:

- **No real health measurements** in code, tests, commits, or docs - no real weights, sleep data, heart rates, blood pressure readings, SpO2 values, or body composition figures
- **No personal identifiers** - no real names, Withings user IDs, device IDs, MAC addresses, or dates of birth
- **No credentials** - no OAuth tokens, client secrets, API keys, or session data
- **Test fixtures**: always import from `tests/fixtures.py` factory functions - never hardcode values that could resemble real health data
- **Error messages and logs**: status codes and operation names only - never measurement values or API response bodies
- **`config/` and `*.db` are gitignored for a reason** - never override this
- **Before committing**: run `git diff --cached` and verify nothing resembles real user data

The `scripts/check-no-data.sh` pre-commit hook refuses `*.db` files with their journals and copies, `*.bak` and `*.backup` files, anything under the top-level `config/` except `.gitkeep` and paths ending in `.example` or containing `.example.`, any added, changed or renamed file over 100KB except the root `uv.lock`, and any path containing a newline. Install it per [CONTRIBUTING.md](CONTRIBUTING.md#install-the-pre-commit-hook). CI runs it too, in the `data-guard` job of `.github/workflows/ci.yml`, over each commit a pull request adds and over the whole history on every push to `main`, so a file a later commit removes still fails. A push checks the whole history so that a commit no run checked, such as one marked `[skip ci]`, is still caught, and so a refused file that ever lands on `main` fails every push until it is removed from history. The job runs after the push: on `main` it only reports what is already public, so the local hook is the only guard before publication. On a pull request it fails the check, which blocks a merge only if branch protection requires that check. It runs the branch's own copy of the script and the workflow, so a change to either is reviewed by hand. **The script matches paths and sizes and never reads contents**, so a secret in code passes, and so does a credential file outside `config/` or named like an example. None of the rules above is fully enforced by it; check them yourself.

## Architecture

- **Entry point**: `src/withings_mcp/cli.py` - routes `auth`/`sync`/`doctor` subcommands or starts the MCP stdio server. **Keep it inside the package.** An entry point of `main:main` needs `src/main.py`, which installs as a top-level `main` module in site-packages. Any other package doing the same overwrites it, and `withings-mcp` then starts that package's program instead
- **MCP server**: `mcp_instance.py` creates the shared `MCPServer("withings-mcp")` instance
- **Auth**: `auth.py` - OAuth sign-in, the credential files and token refresh. See [auth.md](docs/agents/auth.md)
- **API**: `api.py` - POST wrapper that handles Withings' status-in-body errors, typed exceptions
- **DB**: `db.py` - SQLite schema, insert/query helpers
- **Tools**: `tools/` - domain-grouped modules
- **Helpers**: `helpers.py` - the auth gate, date parsing, value decoding and formatting, and the `MEASURE_TYPES` and `WORKOUT_CATEGORIES` constants. See [tools.md](docs/agents/tools.md)
- **Config**: `config.py` - the paths, decided once at import, and the planner for moving a previous install's files; env vars `WITHINGS_MCP_CONFIG_DIR`, `WITHINGS_MCP_DB_PATH`. See [Where the files live](docs/agents/data-location.md)
- **Migrate**: `migrate.py` - carries out that plan at the start of the server, `auth` and `sync`
- **Doctor**: `doctor.py` - the `doctor` subcommand, whose checks only read and make no API call. See [doctor.md](docs/agents/doctor.md)

## Before changing anything

The rest of the guide is in `docs/agents/`, by area. It is mostly invariants that a change can undo, with the test that pins each one where there is one.

**Read in full every file the table lists for what you are changing.** The rest of this page applies to every change. Module paths in the first column are under `src/withings_mcp/`. A module with more than one row takes each row that covers the change. A test file takes the rows of the modules it exercises; if unsure, read the guide files that cite it by name.

| Before changing | Read |
|---|---|
| `auth.py` | [auth.md](docs/agents/auth.md), [data-location.md](docs/agents/data-location.md), [data-move.md](docs/agents/data-move.md), [tools.md](docs/agents/tools.md) |
| `api.py` | [auth.md](docs/agents/auth.md), [tools.md](docs/agents/tools.md), [sync.md](docs/agents/sync.md) |
| `config.py`: the paths, `make_private_dir` and the planner | [data-location.md](docs/agents/data-location.md), [data-move-plan.md](docs/agents/data-move-plan.md), [data-merge.md](docs/agents/data-merge.md), [data-move.md](docs/agents/data-move.md), [doctor.md](docs/agents/doctor.md) |
| `config.py`: `is_token`, `token_expiry`, the OAuth constants and the API addresses | [auth.md](docs/agents/auth.md) |
| `migrate.py` | [data-location.md](docs/agents/data-location.md), [data-move-plan.md](docs/agents/data-move-plan.md), [data-merge.md](docs/agents/data-merge.md), [data-move.md](docs/agents/data-move.md), [sync.md](docs/agents/sync.md), [doctor.md](docs/agents/doctor.md) |
| `doctor.py` | [doctor.md](docs/agents/doctor.md), [auth.md](docs/agents/auth.md), [sync.md](docs/agents/sync.md), [data-location.md](docs/agents/data-location.md), [data-move-plan.md](docs/agents/data-move-plan.md), [data-merge.md](docs/agents/data-merge.md) |
| `errors.py`, `mcp_instance.py` | [tools.md](docs/agents/tools.md) |
| `helpers.py` | [tools.md](docs/agents/tools.md), [database.md](docs/agents/database.md), [data-location.md](docs/agents/data-location.md) |
| `cli.py` | [sync.md](docs/agents/sync.md), [data-move.md](docs/agents/data-move.md) |
| `db.py` | [database.md](docs/agents/database.md), [sync.md](docs/agents/sync.md), [tools.md](docs/agents/tools.md), [data-location.md](docs/agents/data-location.md), [data-move-plan.md](docs/agents/data-move-plan.md), [data-merge.md](docs/agents/data-merge.md), [data-move.md](docs/agents/data-move.md) |
| A table, column or key in `SCHEMA`: also | [doctor.md](docs/agents/doctor.md) |
| `tools/sync_tools.py` | [sync.md](docs/agents/sync.md), [database.md](docs/agents/database.md), [tools.md](docs/agents/tools.md), [auth.md](docs/agents/auth.md) |
| `tools/activity_tools.py`, `tools/analysis_tools.py`, `tools/body_tools.py`, `tools/device_tools.py`, `tools/heart_tools.py`, `tools/sleep_tools.py` | [tools.md](docs/agents/tools.md) |
| What `README.md` or `CHANGELOG.md` says on configuration, where files live or upgrading | [data-location.md](docs/agents/data-location.md), [data-move-plan.md](docs/agents/data-move-plan.md), [data-merge.md](docs/agents/data-merge.md), [data-move.md](docs/agents/data-move.md) |
| What `README.md` or `CHANGELOG.md` says on sign-in or tokens | [auth.md](docs/agents/auth.md) |
| What `README.md` or `CHANGELOG.md` says on the tools or syncing | [tools.md](docs/agents/tools.md), [sync.md](docs/agents/sync.md), [database.md](docs/agents/database.md) |
| What `README.md` or `CHANGELOG.md` says on `doctor` | [doctor.md](docs/agents/doctor.md) |
| The `mcp` version in `pyproject.toml` or `uv.lock` | [tools.md](docs/agents/tools.md) |

## Key patterns

- All logging to stderr (stdout reserved for JSON-RPC); error messages carry status codes only, never health values
- **Every datetime conversion names a zone.** The Withings API speaks epoch seconds and this server stores ISO dates, so a naive `fromtimestamp` or `combine` silently reads the machine's zone and moves a date by a day. Two are deliberate exceptions. `doctor.py:_timestamp_or_none` prints a token expiry for whoever is reading the terminal. `sync_tools.py:_local_day` turns a sync-log time, which is UTC, into the machine's own day, because it is compared with `date.today()`. Compared by its UTC date, west of UTC an evening sync counts for the next day too, and a sync later that evening asks for a range that ends before it starts (`TestTheDailySyncCountsTheMachinesOwnDays` in `tests/test_sync.py`). Source-reading tests in `tests/test_query_tools.py` require the zone everywhere else and exempt those two by function name, so moving one fails the test rather than widening the exemption. They exist because the behavioural guard - running the suite under a forced western zone - needs `time.tzset`, which Windows does not have

## Seams the suite does not cross

Nothing in the suite fails if these break, so check them by execution when they change.

- **The pre-commit guard.** `scripts/check-no-data.sh` is not run by any test. CI's `data-guard` job runs the branch's own copy, so a change that weakens the script is judged by the weakened copy. No test runs that job either. To check a change to the script, work in a throwaway clone: stage one probe per class it should refuse, plus one it should pass, using `git add -f` for gitignored paths, and compare the script's exit code with what you expect. To check a change to the job, run its `run:` block in throwaway repositories built for each case it must pass or fail.
- **The move from a real installed wheel.** The suite imports a copy of the package from a fake installed tree, never a built wheel. Before a release that touches the paths, build the wheel and install it into a throwaway venv with `HOME` in a temp directory. Plant old files at that venv's real old location, start the server, and check the paths and the move.

## Running tests

See [CONTRIBUTING.md](CONTRIBUTING.md#run-the-test-suite), which carries the command and the per-platform interpreter paths. Keep it the only copy.

Tests use fictional data from `tests/fixtures.py`. `tests/conftest.py` points `HOME`, the Windows home variables, `XDG_*` and both path variables into a temp directory before the package is imported. It stops the session if the package under test is installed or comes from another tree, because in a checkout the old location ([Where the files live](docs/agents/data-location.md)) is the repository itself. Its autouse `tripwire` fails any test in which the mover or `make_private_dir` touches a path outside the temp directories. A call it has not classified fails too, so a mover that starts using a new primitive has to be classified first. `tests/test_harness.py` pins the redirect and the tripwire, call by call, and `test_the_tripwire_stops_a_move_that_leaves_the_temp_dir` in `tests/test_migrate.py` pins it on a real move. **Never set the layout in-process**: copy the package into a fake tree with `tests/layouts.py` and import it in a child.
