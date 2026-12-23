# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- `withings-mcp doctor` stays fast on a cache with a long sync history. It slowed down with every sync. What it reports is unchanged.
- A sign-in Withings refuses with status 100, 101, 102 or 200 now asks for `withings-mcp auth`. It was reported as a network fault or a bare status, which gave you nothing to act on.
- When Withings answers a token refresh with any other error, the message names its status. It told you to check your connection.
- `withings_trends` returns `null` for a sleep duration nothing recorded. It said `0m`, which reads as no sleep.
- `withings_trends` with `compare` counts zeros in its averages. A day with no steps was left out, so the average came back too high.
- `withings_get_heart` and `withings_get_devices` say that their times are in UTC. They gave a time with no zone, which could be read as your local time.
- `withings_get_heart` reads each recording's `signal_id` from where Withings documents it. It could come back as `null`.
- A workout whose type you change in the Withings app no longer appears twice.
- When a client connects, the server now tells it which version it is.
- `withings_get_sleep(detail=True)` fetches each day on its own. Withings' documentation says a longer request may be answered for its first 24 hours only, so nights could be missing from the reply.
- `withings_get_sleep(detail=True)` covers 7 days at most, counting the end date. A longer range keeps its newest 7 days. The limit is this server's own.
- Data your watch or scale uploads late now reaches the cache. Each sync asked only for the days since the last one, so a day uploaded after it was never fetched. A day that was still running could also keep a partial step count. Each sync now starts 14 days before the last successful one.
- An answer from the cache says when the automatic sync before it failed. It gives the reason and the time of the last successful sync. Old data came back with no sign that syncing had stopped, and "No ... found" could mean the same. It suggests `withings-mcp auth` only when your sign-in was refused.
- You can now fetch older history at any time. `withings_sync` with `days`, or `withings-mcp sync --days N`, was ignored after the first sync. Run it once to fill gaps that earlier releases left, for example `withings-mcp sync --days 365`.
- `days` below 1 is refused. It fetched nothing, counted as a successful first sync, and so used up the only sync that reached back.
- A slow sync no longer blocks the others. It locked the cache while it waited for more pages from Withings, so another sync at the same time could fail with "database is locked".
- The daily automatic sync follows your computer's own days. West of UTC, a sync in the evening counted for the next day too, so that day's sync was skipped.

## [0.12.1] - 2026-12-06

### Fixed

- After upgrading to 0.12.0, a new cache could start before your old one moved. The old cache was then left behind. The next start now merges it into the new one. The next sync then fetches the days missing from both. The old cache comes from one environment only. A cache in another uv environment is not merged. Nor is a cache that 0.12.0 already recorded as dealt with.
- `withings-mcp doctor` names an old cache the server cannot merge. It says why and what to do. It no longer suggests deleting either cache.
- `withings-mcp doctor` reports a failure when a start tried to bring the old cache across and could not. It also fails when it cannot look for a previous install's files.

## [0.12.0] - 2026-12-05

### Fixed

- `withings_get_body` gives each reading its time as `measured_at`, in UTC, with a `metrics` filter and with `live=True` too. Readings come back in time order. Two blood-pressure readings on one day came back with the same date and nothing to tell them apart.

### Changed

- After upgrading, quit every MCP client, then start them again, before you run `auth` or `sync` by hand.
- An installed package keeps your sign-in in `~/.config/withings-mcp`. It keeps its cache in `~/.local/share/withings-mcp`. These paths apply on Linux, macOS and Windows. A source checkout keeps its files in the checkout, as before.
- If the previous install's environment still exists, the first start moves your sign-in and cache to these folders. If something stops the move, the next start tries again. `withings-mcp doctor` shows what is still to move.
- Do you run two accounts from separate installs? Before upgrading, set each install's `WITHINGS_MCP_CONFIG_DIR` and `WITHINGS_MCP_DB_PATH`. Use the paths `withings-mcp doctor` shows. Otherwise both servers serve one account's health data.
- To go back to an earlier release, first set those two variables to full paths, not `~`. The database one takes the file itself, ending in `withings.db`.
- Keep `~/.config/withings-mcp` out of dotfile repositories and cloud sync. It holds the app's client secret.
- Uninstalling no longer removes the sign-in or the cache. To remove them, delete the two folders.
- A database path whose folder does not exist is now created.
- New folders for the sign-in and the cache are open to you alone on Linux and macOS.
- `withings-mcp doctor` says which default each path uses. It also lists anything a previous install left that the next start will move.
- Run through uvx, `withings-mcp auth` suggests registering the server as `uvx withings-mcp`.

### Packaging

- The repository no longer carries a Dockerfile. No image was ever published from it. Install from PyPI (`pip install withings-mcp` / `uvx withings-mcp`).

## [0.11.0] - 2026-11-06

### Changed

- Tool results are sent as text only. Each also carried the same JSON again as escaped structured content, which some clients, Claude Code among them, show the model in place of the text. That copy is longer than the text by its `{"result": ...}` wrapper and by one character for every quotation mark and backslash. Tools no longer declare an output schema, so a client that read `structuredContent` must read the text content instead.

## [0.10.2] - 2026-11-05

### Fixed

- An empty answer from `withings_get_body`, `withings_get_sleep`, `withings_get_activity` or `withings_get_workouts` called with `live=True` offers no live call. Its "Try live=True" hint sent the model to repeat the call it had just made. An empty answer from the cache still offers one.
- A query that fails while reading the cache closes its database connection there and then, rather than leaving it open until the error is cleaned up. This covers `withings_trends`, the four cached query tools and the check that decides whether to sync first.

## [0.10.1] - 2026-11-05

### Changed

- Tool results are compact JSON rather than indented. Indentation made a result's size grow with the square of its nesting, so a deeply nested reply from Withings could become megabytes. Only whitespace changes.

## [0.10.0] - 2026-11-04

### Fixed

- A date range whose start is after its end is refused, naming both dates. It got an empty answer, which reads as no data. An end date given without a start no longer reaches that refusal: the start now counts back from the end date or today, whichever is earlier, so `end_date="2020-01"` alone covers the tool's default span before the end of January 2020, where it got an empty answer.
- A date of the right shape that does not exist, such as `2026-13` or `2026-02-30`, or a count of days reaching past year 1, is refused with the accepted formats. It ended in "Error executing tool" with no reason given, and so did a full date followed by a newline, and an end date of `9999-12-31` in `withings_get_heart`, `withings_get_sleep(detail=True)` and `withings_get_body(live=True)`. That end date is now refused in every date tool. A month or a day count followed by a newline was read as if the newline were not there, and is refused too.
- `withings_trends` checks its dates before syncing, as the other tools do, and its description no longer offers `12m`, which was never accepted.
- `withings_trends`' `compare` refuses a period that names no dates, saying which one, before it syncs. A month of 13 or a count of days reaching past year 1 ended in "Error executing tool". `last_0d` was answered over a range ending before it started, and a period with trailing characters, such as `last_30dx`, was read as if they were not there.

### Changed

- A `compare` that cannot be parsed is refused as an error, like any other bad date, rather than returned as an `error` field inside a normal reply.

### Packaging

- The container image is built on Python 3.15 instead of 3.14. Python 3.15 joins the CI matrix and the supported-version classifiers. `requires-python` is unchanged at `>=3.13`.

## [0.9.0] - 2026-11-02

### Fixed

- A running server now picks up the tokens written by `withings-mcp auth` without a restart. It read the client file once and kept using that copy, and re-read the token file only after Withings rejected a token.
- A token refresh no longer saves over a grant that `withings-mcp auth` saved before the refresh finished. The newer grant wins while its access token is still valid.
- A refused refresh is no longer reported as needing `withings-mcp auth` when the token file holds a different refresh token by then. This happens when `auth` completes during a refresh, or another server sharing the file refreshed first and saved in time. The server uses the new token if it is still valid. Otherwise it reports a network error, and the next request refreshes from the file.
- Tool calls in one server no longer refresh the token at the same time. Withings replaces the refresh token on every refresh, so two refreshes at once spent the same one.
- On Windows, saving a token waits briefly for another process to let go of the token file. Windows refuses to replace a file another process has open, and every server sharing the file opens it on each request, so `withings-mcp auth` could fail after spending its authorisation code.
- A symlinked token file is saved where the link points, rather than replacing the link with a regular file, and `withings-mcp doctor` checks that directory. Each save is also synced to disk before it replaces the old file.
- `withings-mcp auth` reports a credential file it cannot save by the kind of error, instead of a traceback naming paths on your machine.
- A refreshed token whose save fails is still kept by the running server, and the save is now retried on each request. A stored token whose access token is blank is refreshed rather than sent.
- A token refresh that reports success without a usable access token is no longer reported as needing `withings-mcp auth`. It says nothing about your credentials, so it is now a network error. A refresh token that came with it is saved, so the next request refreshes from it. If none came, the token file is left alone. A blank or malformed replacement refresh token beside a good access token counts as omitted. The one in the file stays.
- A token answer with an unusable `expires_in` no longer loses the tokens. Unusable means not a number, zero, negative or beyond float range. The tokens are saved and used. Every request then refreshes for as long as the answers stay like that. An `expires_in` beyond float range no longer stores a token that never expires. A token file holding an expiry beyond float range is refreshed too.
- `withings-mcp auth` no longer overwrites your saved tokens and reports success when the answer holds neither token. It reports the failure and leaves the file alone. It also no longer ends in a traceback when the answer has no access token or an unusable `expires_in`. The authorisation code is spent by then, so the tokens are saved. A sign-in with no refresh token and an unusable `expires_in` gets the three hours Withings issues. Otherwise the next request would ask you to run `withings-mcp auth` again.
- A token has to be a non-blank string of printable ASCII. RFC 6749 allows those characters. Refusing an all-blank token is this package's own addition. A stored access token that breaks the rule is refreshed rather than sent. A stored refresh token that breaks it is never sent, and the request asks for `withings-mcp auth`. `withings-mcp auth` applies the same check to an existing client file. A file that fails it goes to the setup prompts.
- `withings-mcp doctor` no longer advises `withings-mcp auth` when the next request refreshes anyway. That covers a token file with a refresh token and no access token. It also covers an expiry that is absent, not a number or beyond float range. An access token that cannot be used is no longer called valid. One case keeps the advice: a usable access token whose expiry is too far ahead to be a date. No refresh runs for it.
- A refresh that starts from a malformed access token no longer saves over a grant `withings-mcp auth` saved meanwhile. The stored expiry could be later than the new grant's, which hid it.
- A response or credential file nested too deeply to parse now counts as unreadable, like any other. It ended in an uncaught error from `withings-mcp auth` and from data requests.
- The token file no longer stores `userid`. It came from the reply unchecked, and nothing read it. `withings-mcp auth` no longer prints it either. A malformed value could end in a traceback after the authorisation code was spent. It could also put control characters on your terminal.
- A token refresh no longer writes a response status to the log unless it is an integer. A refusal code sent as a float, such as `401.0`, is still logged. A list or object status is reported as unrecognised, not as a `TypeError`.

### Changed

- `mcp` 2.3.0, up from 2.1.1.

## [0.8.0] - 2026-09-06

### Fixed

- `withings_get_body` refuses a `metrics` name it cannot report, instead of stripping every value out of the reply. A typo returned one entry per measurement group carrying nothing but a date, which reads as measurements that happened and hold nothing rather than as a filter that could not be used. The refusal names the value it could not use and every metric name it accepts. Three of those (`height_m`, `body_temperature_c`, `pulse_wave_velocity`) have no column in the cache, so they are answered live only.
- A measurement group that recorded none of the metrics you asked for is left out, rather than returned as a bare date.
- `withings_get_workouts` refuses a `category` matching none of the workout types Withings reports, instead of answering with no workouts at all, which reads as a period you did not train in. The refusal names the categories your own cache holds, since those are the ones you can act on, and the tool's description lists every category for the times you want one you have not recorded yet.

### Changed

- `metrics=""` and `category=""` are refused rather than read as no filter at all. Both previously returned everything, which answers a narrower question than the one asked.

## [0.7.0] - 2026-09-02

### Fixed

- `withings_trends` reads the aggregation period it was asked for. Any value other than `weekly` or `quarterly` fell through to monthly, so a period the tool did not recognise returned twelve months of correct figures labelled with whatever was sent. `"aggregation": "not-a-period"` sat beside a full year of real data. Nothing was empty and nothing failed, which made it worse than an error: the numbers were right and the label describing them was not.

### Changed

- `data_type` and `period` accept only their listed values, and those values are declared in the tool's schema rather than checked inside it. A caller sending anything else now gets a validation error naming the accepted values, where an unrecognised `data_type` previously returned `{"error": ...}` after the tool had already run a sync for it. The `data_type` values a caller is offered are exactly the ones the tool can answer, because the schema is built from the dispatch it reads.

## [0.6.0] - 2026-08-31

### Changed

- `mcp` 2.1.1, up from 2.0.0. That release keeps a `ToolError`'s text and replaces every other exception's with `Error executing tool <name>`, which on its own would have left a tool answering a date it cannot parse, or an expired token, with nothing but that line. The errors this package raises as its own types now travel as `ToolError`, so a caller still gets the text that says what to do. Anything unplanned keeps the new behaviour and stays in the server's log, which is where the absolute path in a failure to read the token file or the cache belongs.
- `WithingsAuthError`, `WithingsRateLimitError`, `WithingsAPIError`, `TokenRefused` and `RefreshNetworkError` now share a `WithingsError` base. That base and `InvalidDateError` live in the new `withings_mcp.errors`. Each class keeps the base it had, so `except ValueError` and `except RuntimeError` still catch what they caught.

## [0.5.0] - 2026-08-21

### Fixed

- On Windows, `withings-mcp doctor` reports a busy OAuth callback port instead of calling it free. The check binds the port to see whether anything holds it, and it asked for address reuse so that a socket left closing by the previous `withings-mcp auth` would not read as a conflict. Windows reads that request as permission to bind over a listener that asked for reuse itself - which the callback server did until this release - so a port still held by an earlier `withings-mcp auth` read as free. It is now asked for only where it means what it is for, which on Windows trades that for a port reading as busy for a while after authorising.
- `withings-mcp auth` reports a busy callback port instead of ending in a traceback, and binds it before opening the browser rather than after, so a run that cannot receive the callback does not send you to an authorisation page first.

### Packaging

- The package declares `Operating System :: OS Independent`, and CI runs the suite on Linux, macOS and Windows. It had only ever been tested on Linux while declaring nothing about platform support.

### Security

- On Windows, `withings-mcp auth` no longer lets another process take over the port the authorisation code arrives on. The callback listener inherited `allow_reuse_address` from `http.server`, which on POSIX only waives the wait after a previous run. Windows reads it as consent to be displaced, so another process could bind over the live listener and receive the callback - and the code it carries is enough to obtain the tokens. The listener no longer asks to share the address, which is what closes it, and asks for exclusive use as well. The cost is Windows-only: after a run the port stays held until the previous connection has finished closing, normally a couple of minutes, and `auth` has to be retried until it has. Nothing changes on Linux or macOS.

## [0.4.0] - 2026-08-09

### Added

- `withings-mcp doctor` checks a setup and reports what needs fixing. It resolves and prints the config and database paths actually in use and where each came from, validates the credential files by shape, and reads the database read-only for schema drift, corruption and how current the cache is. It reports failures recorded in the sync log, which is otherwise the only trace that syncing stopped while queries carried on serving an ageing cache. It also flags what would break `withings-mcp auth` before you run it: the callback port already in use, and a host with no display, which gets the SSH tunnel to authorise over.

  The command makes no API call, so it costs no rate-limit quota and cannot disturb a token another host is using. It does not create the database or change its contents, so a wrong `WITHINGS_MCP_DB_PATH` still reports as missing rather than being silently created empty. No credential value appears in the output. Exit status is non-zero when a check fails; warnings alone exit zero.

### Fixed

- `withings-mcp auth` no longer dies on a hand-edited client file, and no longer hangs on one. A file holding an unrelated key, or a `client_id` that is not a string, raised a `TypeError` or `KeyError` instead of falling through to the setup prompts. A file whose values are present strings but empty got further still - it opened the browser, then sat on the callback for two minutes before reporting "timed out or denied". All three now reach the prompts.
- An authentication failure during sync is now recorded in `sync_log` with status `auth_error`. Rate-limit and API errors were already logged and this one was not, so it passed through the sync run and left nothing behind: queries carried on serving the cache with no record of why it had stopped growing. The resume cursor is unaffected, since it only advances on a successful sync.
- Every way of failing to obtain an access token is now classified, and reaches callers as one of two outcomes rather than escaping. Only a refusal is an authentication failure: HTTP 400 or 401, a response-body status naming a credential fault, a response carrying no token, or a credential file that is missing, unreadable or not a JSON object. Everything else is a network error - an unreachable server, a read timeout, a reset connection, a truncated or non-HTTP response, a body that will not decode or is of the wrong shape, a 403, a rate limit, a 5xx, and any other non-zero body status. Previously the commonest way syncing dies - a revoked refresh token - left no `sync_log` row at all, because the failure escaped the sync loop entirely.

  The classification is made where the token is obtained, with a catch-all at that boundary, so an unanticipated failure is a network error by construction rather than by listing exception types. The distinction is the point: an authentication failure tells the user to re-authorise, which rewrites a token file other hosts may share, so an unrecognised condition is better under-diagnosed than answered by rotating everyone's token. A bug in the refresh path therefore reports as a network failure - still recorded, still visible, but not acted on destructively. `withings-mcp auth` classifies its own code exchange the same way, instead of letting a failed read escape into the callback handler.
- A data request that gets an unreadable answer is reported rather than escaping. A proxy or captive portal replying to an API call with HTML, with a JSON envelope that is not an object, or with an inner body that is present but not an object, raised past the sync loop: no `sync_log` row was written and `doctor` reported a clean log while the cache aged. An inner body that is absent or null is still an empty result, not an error.
- The local page shown during browser sign-in escapes what it displays. One of the messages it shows is built from a parameter in the callback URL, so a crafted value was rendered as markup rather than as text. Reaching it requires the per-run token that the callback also carries, which Withings itself and anything in the redirect chain has.
- No part of a response is repeated back in an error message. A failure carried the status field straight from the response body into the message, which is stored in the sync log and returned to the caller, so anything an intermediary put there was kept and handed on. Only a recognisable status code is quoted now. The interactive sign-in did the same in two places, where the message reaches the terminal and the local browser page, and a transport failure there reported the underlying error's own text - a filesystem path, for a certificate problem.
- Installing this package no longer puts a module called `main` in the Python environment, where it could overwrite, or be overwritten by, any other package that does the same. Installed alongside another MCP server built the same way, whichever was installed second won, and the `withings-mcp` command silently started the other server. The command name and everything a user types are unchanged.
- The token file is replaced in one step rather than truncated and rewritten, so a reader gets either the old file or the new one and never half of either. On POSIX it is also created at owner-only permissions rather than chmodded after the fact, so the refresh token is never briefly in a world-readable file; Windows ignores the mode and governs access by ACLs. Nothing is left behind if the write fails.

### Packaging

- The container image is built on Python 3.14 instead of 3.13, and 3.14 joins the supported-version classifiers. `requires-python` is unchanged at `>=3.13`: the package still supports both, and only the published image moves. Installing from PyPI is unaffected - that uses whichever Python the user already has.
- Dependency updates are automated. Every dependency, the base image and the CI actions are pinned to exact versions, so nothing changes without a deliberate bump; Dependabot now proposes those bumps rather than leaving the pins to rot.

## [0.3.0] - 2026-08-03

### Changed

- Ported to the `mcp` 2.x server API. 2.0.0 renamed `mcp.server.fastmcp` to `mcp.server.mcpserver` and the `FastMCP` class to `MCPServer`, with no compatibility alias. The tool contract is unchanged: every tool keeps its name, description, and input and output schemas.
- Every dependency is pinned to an exact version instead of a lower bound: `mcp` 2.0.0, and for development `pytest` 9.1.1 and `ruff` 0.16.1.

### Fixed

- A fresh install no longer breaks on import. The `mcp` spec was `>=1.6.0` with no upper bound, so once 2.0.0 was published the resolver picked it and the server failed to start.

### Packaging

- The build toolchain is pinned alongside the dependencies: `setuptools` to an exact version, the `python:3.13-slim` base image by digest, and every GitHub Action to a full commit SHA rather than a moving major tag. A floating tag can change what a build produces with nobody deciding, which is the same failure the dependency pins address.

## [0.2.2] - 2026-07-11

### Packaging

- Listed in the official MCP registry (`io.github.partymola/withings-mcp`); the release workflow now publishes to the registry alongside PyPI.

## [0.2.1] - 2026-07-11

### Packaging

- Published to PyPI (`pip install withings-mcp` / `uvx withings-mcp`) via GitHub Actions Trusted Publishing.

## [0.2.0] - 2026-06-09

### Added

- `withings-mcp sync` CLI subcommand (with `--types` and `--days` flags) for parity with fitbit-mcp; previously a sync could only be triggered through an MCP client. `--types all` expands to `body,sleep,activity,workouts`, and each data type gets a summary line (status, record count, date range).
- `withings-mcp --version` prints the installed package version.
- Continuous integration now runs the test suite on Python 3.14 in addition to 3.13.

## [0.1.0] - 2026-04-26

### Added

- Initial release.
- OAuth 2.0 authentication against the Withings Health API with automatic token refresh (3-hour access tokens, 1-year refresh tokens).
- Local SQLite cache for body measurements, sleep summaries, activity, and workouts, with auto-sync on stale data.
- Incremental sync that only fetches new data since the last successful sync per data type.
- MCP tools: `withings_sync`, `withings_get_body`, `withings_get_sleep`, `withings_get_activity`, `withings_get_workouts`, `withings_get_heart`, `withings_get_devices`, `withings_trends`.
- Trend analysis with weekly / monthly / quarterly aggregation and period-over-period comparisons.
- ECG and AFib detection support via `withings_get_heart` (live, not cached).
- Pre-commit hook (`scripts/check-no-data.sh`) blocking commit of databases, tokens, and other secrets.

[Unreleased]: https://github.com/partymola/withings-mcp/compare/v0.12.1...HEAD
[0.12.1]: https://github.com/partymola/withings-mcp/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/partymola/withings-mcp/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/partymola/withings-mcp/compare/v0.10.2...v0.11.0
[0.10.2]: https://github.com/partymola/withings-mcp/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/partymola/withings-mcp/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/partymola/withings-mcp/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/partymola/withings-mcp/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/partymola/withings-mcp/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/partymola/withings-mcp/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/partymola/withings-mcp/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/partymola/withings-mcp/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/partymola/withings-mcp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/partymola/withings-mcp/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/partymola/withings-mcp/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/partymola/withings-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/partymola/withings-mcp/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/partymola/withings-mcp/releases/tag/v0.1.0
