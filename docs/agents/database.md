# Database schema

Part of the agent guide: [AGENTS.md](../../AGENTS.md) says when to read this file. [sync.md](sync.md) says which days a sync reads again.

SQLite at `withings.db` (gitignored in a checkout). Tables:

- `body_measurements` - grpid-keyed body comp (weight, fat, muscle, bone, BP, SpO2)
- `sleep_summaries` - nightly sleep data (durations, HR, RR, score, snoring)
- `activities` - daily activity (steps, distance, calories, HR zones)
- `workouts` - individual sessions (type, duration, HR, calories)
- `sync_log` - sync history with timestamps and record counts

Rules for the rows a sync writes:

- **A body, sleep or activity row read again keeps each stored value the new answer lacks**, while a value sent as zero replaces it. Withings can stop sending a value for days it sent it for, as when a plan lapses, and a re-read would erase it. So a value Withings withdraws on purpose, such as a reading corrected away, stays in the cache too: the answer does not tell the two apart. A night and a nap can share a sleep row's key, so there only a row with the same start keeps values, and a sync saves only the last sleep of each key. Pinned by `TestAValueWithingsNoLongerSends` in `tests/test_sync.py`
- **A workout sync first deletes the cached workouts that start when one in the answer does**, in the transaction that saves the answer. The cache does not store the id Withings gives a workout, and the key is its start and category, so one whose type was changed would be stored again beside the old copy at each re-read. Every delete comes before any save, so two workouts that start together are both kept. Pinned by `TestAWorkoutReadAgain` in `tests/test_sync.py`
