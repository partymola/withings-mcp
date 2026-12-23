# withings-mcp

<!-- mcp-name: io.github.partymola/withings-mcp -->

[![CI](https://github.com/partymola/withings-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/partymola/withings-mcp/actions/workflows/ci.yml)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Python 3.13+](https://img.shields.io/badge/python-3.13+-blue.svg)](https://www.python.org/downloads/)
[![PyPI](https://img.shields.io/pypi/v/withings-mcp)](https://pypi.org/project/withings-mcp/)
[![Glama MCP Server](https://glama.ai/mcp/servers/partymola/withings-mcp/badges/score.svg)](https://glama.ai/mcp/servers/partymola/withings-mcp)

MCP server for the [Withings Health API](https://developer.withings.com/) with OAuth, local SQLite cache, and trend analysis.

**What makes this different from other Withings MCP servers:**
- Local SQLite cache for fast offline queries and historical trend analysis
- Incremental sync - fetches from 14 days before the last sync, so late uploads from a device are not missed
- Broad Withings coverage: 17 body-composition metrics plus sleep, daily activity, workouts, and ECG/AFib
- Automatic OAuth token refresh (access tokens: 3h, refresh tokens: 1 year)
- Zero dependencies beyond `mcp` (HTTP via stdlib)
- Python 3.13+ (tested in CI on 3.13, 3.14 and 3.15 on Linux and Windows, and on 3.15 on Intel macOS)

## Tools

| Tool | Description | Data source |
|------|-------------|-------------|
| `withings_sync` | Sync data from Withings API to local cache | Live API -> SQLite |
| `withings_get_body` | Body composition (weight, fat%, muscle, bone, BP, SpO2) | Local cache (auto-syncs if stale) |
| `withings_get_sleep` | Sleep summaries, or detailed phase time-series with `detail=True` | Cache (summary) / live (detail) |
| `withings_get_activity` | Daily steps, distance, calories, active time | Local cache (auto-syncs if stale) |
| `withings_get_workouts` | Workout sessions with type, duration, HR | Local cache (auto-syncs if stale) |
| `withings_get_heart` | ECG recordings and AFib detection | Live API (always) |
| `withings_get_devices` | Connected devices with battery status | Live API (always) |
| `withings_trends` | Period averages, weekly/monthly/quarterly trends, comparisons | Local cache (auto-syncs if stale) |

The cache-backed query tools auto-sync when their data is stale, and accept `live=True` to bypass the cache and fetch straight from the Withings API. If that sync fails, they answer from the cache with a `sync_warning` saying why and when the last successful sync was. `withings_get_heart` and `withings_get_devices` are always live. `withings_get_sleep(detail=True)` returns minute-by-minute sleep phases (live, up to 7 days per call, fetched one day at a time).

Withings lists ECG, AFib and automatic SpO2 readings under its Advanced Biomarkers plan only. Its data page marks some sleep and body metrics the same way, such as sleep score and visceral fat. An app on the free plan may not receive them ([Available Health Data](https://developer.withings.com/developer-guide/v3/data-api/all-available-health-data/)).

## Prerequisites

- Python 3.13+ (tested in CI on 3.13, 3.14 and 3.15 on Linux and Windows, and on 3.15 on Intel macOS)
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A Withings developer account and registered application
- A Withings account created before 12 October 2026, or an active Withings+ membership. Accounts created since then need it to share data with apps on Withings' free API plan. An app you register yourself is on that plan ([Withings API plans](https://developer.withings.com/developer-guide/v3/withings-solutions/withings-api-plans/)).

## Installation

```bash
pip install withings-mcp
```

Or run it without installing with `uvx withings-mcp`. For development from a clone:

```bash
git clone https://github.com/partymola/withings-mcp.git
cd withings-mcp
uv venv --python 3.13 .venv
uv pip install -e .
```

## Setup

### 1. Register a Withings app

1. Go to https://developer.withings.com/dashboard
2. Create a new application
3. Set the callback URL to `http://localhost:8585`
4. Note your Client ID and Client Secret

### 2. Authenticate

```bash
.venv/bin/withings-mcp auth
```

This opens your browser for Withings authorization. After approving, tokens are saved locally (see [Configuration](#configuration) for where).

### 3. Register with Claude Code

```bash
claude mcp add -s user withings -- /path/to/withings-mcp/.venv/bin/withings-mcp
```

### 4. First sync

In Claude Code, say: "Sync my Withings data"

This runs `withings_sync` to populate the local cache. Later syncs fetch new data and check the last 14 days again.

If anything does not work - no data where you expect it, a sync that stops happening - run `withings-mcp doctor`. It reports the paths and credentials actually in use and what needs fixing, without making an API call.

You can also sync from the command line without an MCP client:

```bash
.venv/bin/withings-mcp sync                      # all data types (30 days on a first sync)
.venv/bin/withings-mcp sync --types body,sleep   # a subset
.venv/bin/withings-mcp sync --days 90            # deeper history, at any time
```

## CLI

```
withings-mcp              Start the MCP server (stdio transport)
withings-mcp auth         Interactive OAuth setup (opens the browser)
withings-mcp sync         Sync data to the local cache (--types, --days)
withings-mcp doctor       Check the setup and report what needs fixing
withings-mcp --version    Print the installed package version
```

## Configuration

| Environment Variable | Default when installed | Default in a source checkout | Description |
|---------------------|------------------------|------------------------------|-------------|
| `WITHINGS_MCP_CONFIG_DIR` | `~/.config/withings-mcp` | `config/` in the checkout | Directory for the app's client secret and your tokens |
| `WITHINGS_MCP_DB_PATH` | `~/.local/share/withings-mcp/withings.db` | `withings.db` in the checkout | SQLite database path |

An installed package (pip, pipx, `uv tool`, uvx) uses the same two paths on Linux, macOS and Windows. On Windows `~` is your user folder. A package installed with `pip install --target` or `--home` counts as a source checkout. `XDG_CONFIG_HOME` and `XDG_DATA_HOME` are not read. Set the two variables to keep the files anywhere else, as full paths. An empty `WITHINGS_MCP_CONFIG_DIR` means the working directory. An empty `WITHINGS_MCP_DB_PATH` is not a usable database path.

`~/.config/withings-mcp` holds your tokens and the app's client secret. Keep it out of dotfile repositories and cloud sync.

Older releases kept these files inside the Python environment. If that environment still exists after upgrading, the first start of the server, `auth` or `sync` moves the sign-in and the cache. Each one moves on its own. `withings-mcp doctor` shows which paths are in use and any move still to come.

A cache may already exist at the new path, as release 0.12.0 could start one before the old cache moved. Then the next start merges the old cache into it. Readings only the old cache holds are added, and the next sync fetches the days missing from both. The old cache comes from one environment only. A cache in another uv environment is neither merged nor listed. Nor is a cache that 0.12.0 already recorded as dealt with. If the old cache cannot be merged, `withings-mcp doctor` names it, says why, and says what to do.

Each path is checked at every start. A path falls back when the home folder cannot take it. On Linux and macOS it also falls back when its folder exists and you cannot write to it. That start keeps the path inside the Python environment instead, and logs a line saying so. Under uvx that is the new version's environment in the uv cache, which a cache clean deletes.

Where the filesystem can lock files, one start moves them at a time. Another start at the same moment, such as a second MCP client, leaves them to it.

Uninstalling no longer removes the sign-in or the cache. To remove them, delete the two folders above.

## Example Prompts

- "Sync my Withings data"
- "Show my weight for the last 3 months"
- "How has my sleep changed this year?"
- "Compare my body composition this month vs last month"
- "What workouts did I do in March?"
- "What Withings devices do I have connected?"
- "Show my sleep trends quarterly"

## Development

```bash
# Install with dev dependencies
uv pip install -e . && uv pip install pytest

# Run tests (fictional data only, in temporary folders)
.venv/bin/python -m pytest tests/ -v      # .venv\Scripts\python on Windows
```

## Security

- **Read-only**: No tools modify data on Withings servers
- **Local storage**: Health data stays in your local SQLite database
- **Token storage**: OAuth tokens are stored in the config directory above. On POSIX the files are created 0600 and a new folder holding them 0700; Windows ignores the mode and governs access by ACLs. In a source checkout the directory is `config/`, which is gitignored
- **Error messages**: Never contain health data values - only status codes
- **Pre-commit hook**: An optional hook (`scripts/check-no-data.sh`) blocks database files, files under `config/` and large files from commits. It does not read file contents. Install it with the one-liner in [CONTRIBUTING.md](https://github.com/partymola/withings-mcp/blob/main/CONTRIBUTING.md)

## Contributing

See [CONTRIBUTING.md](https://github.com/partymola/withings-mcp/blob/main/CONTRIBUTING.md) for development setup, the test workflow, and the pre-commit hook. Changes are tracked in [CHANGELOG.md](https://github.com/partymola/withings-mcp/blob/main/CHANGELOG.md).

## License

GPL-3.0-or-later
