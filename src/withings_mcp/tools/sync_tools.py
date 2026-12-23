"""Sync tool: fetch data from Withings API and store in local SQLite cache."""

import logging
from datetime import date, datetime, timedelta, timezone

import anyio

from .. import api, db
from ..config import (
    WITHINGS_MEASURE_URL,
    WITHINGS_MEASURE_V2_URL,
    WITHINGS_SLEEP_V2_URL,
)
from ..errors import InvalidDateError
from ..helpers import (
    MEASURE_TYPES,
    format_response,
    parse_value,
    require_auth,
    resolve_measure_type,
    resolve_workout_category,
)
from ..mcp_instance import mcp

logger = logging.getLogger(__name__)

# All cacheable measure type IDs
_BODY_MEASTYPES = ",".join(str(k) for k in MEASURE_TYPES.keys())

# Withings selects by the day a thing was measured, and a device can upload it
# days later, so a sync asks again for the days before the last one.
_OVERLAP = timedelta(days=14)
_FIRST_SYNC = timedelta(days=30)


def _local_day(synced_at: str) -> date:
    """The day a sync-log time fell on by this machine's clock, as `date.today()` counts."""
    return datetime.fromisoformat(synced_at).astimezone().date()


def _days_before(today: date, days: int) -> date:
    try:
        if days > 0:
            return today - timedelta(days=days)
    except OverflowError:
        pass
    raise InvalidDateError(
        f"days={days} cannot be synced. Use a count of at least 1 that stays within the calendar."
    )


def run_sync(types: list[str], days: int | None = None) -> dict:
    """Sync one or more data types from the Withings API to the local cache.

    Args:
        types: List of data types to sync. Valid values: "body", "sleep",
            "activity", "workouts".
        days: Days of history to fetch (default: 30) on a type's first sync.
            Later syncs start 14 days before the last successful one, or
            `days` back where that is given and earlier.

    Returns a dict mapping each data type to its sync result.
    """
    today = date.today()
    asked = None if days is None else _days_before(today, days)
    conn = db.get_db()
    try:
        return _run_sync(conn, types, today, asked)
    finally:
        # Closed in a finally so an exception the handlers below do not classify
        # cannot leak the connection.
        conn.close()


def _run_sync(conn, types: list[str], today: date, asked: date | None) -> dict:
    results = {}

    for dtype in types:
        try:
            last = db.get_last_sync(conn, dtype)
            backfill = db.get_backfill(conn, dtype)
            starts = [min(today, _local_day(t)) - _OVERLAP for t in (last, backfill) if t]
            if asked or not last:
                starts.append(asked or today - _FIRST_SYNC)
            start_date = min(starts)

            end_date = today
            start_ymd = start_date.isoformat()
            end_ymd = end_date.isoformat()
            start_ts = int(
                datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc).timestamp()
            )
            end_ts = int(
                datetime.combine(
                    end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
                ).timestamp()
            )

            if dtype == "body":
                count = _sync_body(conn, start_ts, end_ts)
            elif dtype == "sleep":
                count = _sync_sleep(conn, start_ymd, end_ymd)
            elif dtype == "activity":
                count = _sync_activity(conn, start_ymd, end_ymd)
            elif dtype == "workouts":
                count = _sync_workouts(conn, start_ymd, end_ymd)
            else:
                results[dtype] = {"status": "error", "message": f"Unknown type: {dtype}"}
                continue

            db.clear_backfill(conn, dtype, start_ymd)
            db.log_sync(conn, dtype, "ok", count)
            results[dtype] = {
                "status": "ok",
                "records": count,
                "range": f"{start_ymd} to {end_ymd}",
            }

        except api.WithingsRateLimitError:
            db.log_sync(conn, dtype, "partial", notes="rate limited")
            results[dtype] = {
                "status": "rate_limited",
                "message": "Rate limited by Withings. Retry in 60 seconds.",
            }
        except api.WithingsAuthError as e:
            db.log_sync(conn, dtype, "auth_error", notes=str(e))
            results[dtype] = {"status": "auth_error", "message": str(e)}
        except api.WithingsAPIError as e:
            db.log_sync(conn, dtype, "error", notes=str(e))
            results[dtype] = {"status": "error", "message": str(e)}

    return results


def auto_sync_if_stale(data_type: str) -> dict:
    """Trigger an incremental sync if the cache for data_type is not current.

    Checks whether the last successful sync for data_type was before today, or
    a backfill mark is waiting. If so, runs run_sync([data_type]) to bring the
    cache up to date. Never raises: the cache still answers when a sync fails,
    and the returned fields, empty otherwise, go in that answer to say so.
    """
    last_good = ""
    try:
        conn = db.get_db()
        try:
            last = db.get_last_sync(conn, data_type)
            backfill = db.get_backfill(conn, data_type)
        finally:
            conn.close()

        if last and _local_day(last) >= date.today() and not backfill:
            return {}
        last_good = (
            f" Last successful sync: {datetime.fromisoformat(last):%Y-%m-%d %H:%M} UTC."
            if last
            else " No successful sync is recorded."
        )
        result = run_sync([data_type])[data_type]
        if result["status"] == "ok":
            return {}
        reason = result["message"]
    except Exception as e:
        # The type only: the text could name a path.
        reason = f"It stopped on an unexpected error ({type(e).__name__})."
    return {
        "sync_warning": "This answer comes from the cache, and the sync just before it "
        f"failed.{last_good} {reason}"
    }


# Sleep summary fields to request
_SLEEP_DATA_FIELDS = (
    "total_sleep_time,deepsleepduration,lightsleepduration,remsleepduration,"
    "wakeupduration,wakeupcount,hr_average,hr_min,hr_max,rr_average,rr_min,"
    "rr_max,sleep_score,snoring,apnea_hypopnea_index"
)

# Activity fields to request
_ACTIVITY_DATA_FIELDS = (
    "steps,distance,calories,totalcalories,soft,moderate,intense,"
    "hr_average,hr_min,hr_max,hr_zone_0,hr_zone_1,hr_zone_2,hr_zone_3"
)

# Workout fields to request
_WORKOUT_DATA_FIELDS = "calories,distance,steps,hr_average,hr_min,hr_max"


def _sync_body(conn, start_ts: int, end_ts: int) -> int:
    """Sync body composition measurements. Returns count of records added."""
    rows = []
    offset = 0

    while True:
        body = api.post(
            WITHINGS_MEASURE_URL,
            {
                "action": "getmeas",
                "meastypes": _BODY_MEASTYPES,
                "category": 1,
                "startdate": start_ts,
                "enddate": end_ts,
                "offset": offset,
            },
        )

        for grp in body.get("measuregrps", []):
            ts = grp.get("date", 0)
            measured_at = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
            ds = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

            # Parse all measures in this group
            values = {}
            for m in grp.get("measures", []):
                name = resolve_measure_type(m.get("type", 0))
                if not name.startswith("type_"):
                    values[name] = round(parse_value(m), 3)

            row = {
                "date": ds,
                "measured_at": measured_at,
                "grpid": grp.get("grpid"),
                "weight_kg": values.get("weight_kg"),
                "fat_pct": values.get("fat_pct"),
                "fat_mass_kg": values.get("fat_mass_kg"),
                "lean_mass_kg": values.get("lean_mass_kg"),
                "muscle_mass_kg": values.get("muscle_mass_kg"),
                "hydration_kg": values.get("hydration_kg"),
                "bone_mass_kg": values.get("bone_mass_kg"),
                "heart_rate": values.get("heart_rate"),
                "systolic_bp": values.get("systolic_bp"),
                "diastolic_bp": values.get("diastolic_bp"),
                "spo2_pct": values.get("spo2_pct"),
                "temperature_c": values.get("temperature_c") or values.get("body_temperature_c"),
                "visceral_fat_index": values.get("visceral_fat_index"),
                "basal_metabolic_rate": values.get("basal_metabolic_rate"),
            }
            rows.append(row)

        if body.get("more", 0) in (1, True):
            offset = body.get("offset", 0)
        else:
            break

    for row in rows:
        db.save_body_measurement(conn, row)
    conn.commit()
    return len(rows)


def _sync_sleep(conn, start_ymd: str, end_ymd: str) -> int:
    """Sync sleep summaries. Returns count of records added."""
    rows = []
    offset = 0

    while True:
        body = api.post(
            WITHINGS_SLEEP_V2_URL,
            {
                "action": "getsummary",
                "startdateymd": start_ymd,
                "enddateymd": end_ymd,
                "data_fields": _SLEEP_DATA_FIELDS,
                "offset": offset,
            },
        )

        for entry in body.get("series", []):
            data = entry.get("data", {})
            start_ts = entry.get("startdate")
            end_ts = entry.get("enddate")
            startdate = (
                datetime.fromtimestamp(start_ts, tz=timezone.utc).isoformat() if start_ts else None
            )
            enddate = (
                datetime.fromtimestamp(end_ts, tz=timezone.utc).isoformat() if end_ts else None
            )

            row = {
                "date": entry.get("date", ""),
                "startdate": startdate,
                "enddate": enddate,
                "total_sleep_sec": data.get("total_sleep_time"),
                "deep_sleep_sec": data.get("deepsleepduration"),
                "light_sleep_sec": data.get("lightsleepduration"),
                "rem_sleep_sec": data.get("remsleepduration"),
                "awake_sec": data.get("wakeupduration"),
                "wakeup_count": data.get("wakeupcount"),
                "hr_average": data.get("hr_average"),
                "hr_min": data.get("hr_min"),
                "hr_max": data.get("hr_max"),
                "rr_average": data.get("rr_average"),
                "rr_min": data.get("rr_min"),
                "rr_max": data.get("rr_max"),
                "sleep_score": data.get("sleep_score"),
                "snoring_sec": data.get("snoring"),
                "apnea_hypopnea_index": data.get("apnea_hypopnea_index"),
                "device_model": str(entry.get("model", "")),
            }
            rows.append(row)

        if body.get("more", False):
            offset = body.get("offset", 0)
        else:
            break

    # Two sleeps can share a key. Saving both would lose what the last one keeps.
    for row in {(r["date"], r["device_model"]): r for r in rows}.values():
        db.save_sleep_summary(conn, row)
    conn.commit()
    return len(rows)


def _sync_activity(conn, start_ymd: str, end_ymd: str) -> int:
    """Sync daily activity summaries. Returns count of records added."""
    rows = []
    offset = 0

    while True:
        body = api.post(
            WITHINGS_MEASURE_V2_URL,
            {
                "action": "getactivity",
                "startdateymd": start_ymd,
                "enddateymd": end_ymd,
                "data_fields": _ACTIVITY_DATA_FIELDS,
                "offset": offset,
            },
        )

        activities = body.get("activities", [])
        # Single-day quirk: might return an object instead of array
        if isinstance(activities, dict):
            activities = [activities]

        for entry in activities:
            row = {
                "date": entry.get("date", ""),
                "steps": entry.get("steps"),
                "distance_m": entry.get("distance"),
                "active_calories": entry.get("calories"),
                "total_calories": entry.get("totalcalories"),
                "soft_sec": entry.get("soft"),
                "moderate_sec": entry.get("moderate"),
                "intense_sec": entry.get("intense"),
                "hr_average": entry.get("hr_average"),
                "hr_min": entry.get("hr_min"),
                "hr_max": entry.get("hr_max"),
                "hr_zone_0_sec": entry.get("hr_zone_0"),
                "hr_zone_1_sec": entry.get("hr_zone_1"),
                "hr_zone_2_sec": entry.get("hr_zone_2"),
                "hr_zone_3_sec": entry.get("hr_zone_3"),
            }
            rows.append(row)

        if body.get("more", False):
            offset = body.get("offset", 0)
        else:
            break

    for row in rows:
        db.save_activity(conn, row)
    conn.commit()
    return len(rows)


def _sync_workouts(conn, start_ymd: str, end_ymd: str) -> int:
    """Sync workout sessions. Returns count of records added."""
    rows = []
    offset = 0

    while True:
        body = api.post(
            WITHINGS_MEASURE_V2_URL,
            {
                "action": "getworkouts",
                "startdateymd": start_ymd,
                "enddateymd": end_ymd,
                "data_fields": _WORKOUT_DATA_FIELDS,
                "offset": offset,
            },
        )

        for entry in body.get("series", []):
            data = entry.get("data", {})
            start_ts = entry.get("startdate", 0)
            end_ts = entry.get("enddate", 0)
            cat = entry.get("category", 36)

            startdate = datetime.fromtimestamp(start_ts, tz=timezone.utc).isoformat()
            enddate = datetime.fromtimestamp(end_ts, tz=timezone.utc).isoformat()
            ds = datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%Y-%m-%d")

            row = {
                "date": ds,
                "startdate": startdate,
                "enddate": enddate,
                "category": cat,
                "category_name": resolve_workout_category(cat),
                "duration_sec": end_ts - start_ts if end_ts and start_ts else None,
                "calories": data.get("calories"),
                "distance_m": data.get("distance"),
                "steps": data.get("steps"),
                "hr_average": data.get("hr_average"),
                "hr_min": data.get("hr_min"),
                "hr_max": data.get("hr_max"),
            }
            rows.append(row)

        if body.get("more", False):
            offset = body.get("offset", 0)
        else:
            break

    # All of them before any save, or two that start together lose one.
    for row in rows:
        db.delete_workouts_starting(conn, row["startdate"])
    for row in rows:
        db.save_workout(conn, row)
    conn.commit()
    return len(rows)


@mcp.tool(structured_output=False)
@require_auth
async def withings_sync(
    data_types: str = "all",
    days: int | None = None,
) -> str:
    """Sync Withings health data to the local cache.

    Fetches data from the Withings API and stores it in SQLite for fast
    offline queries. Run this before using other withings_get_* tools.

    Syncs incrementally: starts 14 days before the last sync, so data a
    device uploads up to two weeks late is still cached.
    First sync fetches 30 days of history. Pass days to reach further
    back, on that sync or any later one.

    Args:
        data_types: What to sync. Options: "all", "body", "sleep",
            "activity", "workouts". Comma-separated for multiple,
            e.g. "body,sleep". Default: "all".
        days: Days of history to fetch, at least 1, e.g. 365 for a year.
            Once a type has synced, a count reaching no further back than
            the usual start changes nothing. Default: 30 on a first sync,
            the usual start on later ones.

    Returns summary of records synced per data type.
    Not for querying data - use withings_get_body, withings_get_sleep,
    withings_get_activity, or withings_get_workouts instead.
    """
    types = [t.strip() for t in data_types.split(",")]
    if "all" in types:
        types = ["body", "sleep", "activity", "workouts"]

    results = await anyio.to_thread.run_sync(lambda: run_sync(types, days))
    return format_response(results)
