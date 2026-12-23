"""Sleep data query tool."""

import logging
from datetime import datetime, timedelta, timezone

import anyio

from .. import api, db
from ..config import WITHINGS_SLEEP_V2_URL
from ..helpers import (
    empty_answer,
    format_duration,
    format_response,
    parse_date,
    require_auth,
    resolve_sleep_state,
)
from ..mcp_instance import mcp
from .sync_tools import auto_sync_if_stale

logger = logging.getLogger(__name__)

_SUMMARY_FIELDS = (
    "total_sleep_time,deepsleepduration,lightsleepduration,remsleepduration,"
    "wakeupduration,wakeupcount,hr_average,hr_min,hr_max,rr_average,rr_min,"
    "rr_max,sleep_score,snoring,apnea_hypopnea_index"
)


def _fetch_summary_live(start_date, end_date):
    """Fetch sleep summaries directly from the API."""
    results = []
    offset = 0

    while True:
        body = api.post(
            WITHINGS_SLEEP_V2_URL,
            {
                "action": "getsummary",
                "startdateymd": start_date.isoformat(),
                "enddateymd": end_date.isoformat(),
                "data_fields": _SUMMARY_FIELDS,
                "offset": offset,
            },
        )

        for entry in body.get("series", []):
            data = entry.get("data", {})
            results.append(
                {
                    "date": entry.get("date", ""),
                    "total_sleep": format_duration(data.get("total_sleep_time")),
                    "deep_sleep": format_duration(data.get("deepsleepduration")),
                    "light_sleep": format_duration(data.get("lightsleepduration")),
                    "rem_sleep": format_duration(data.get("remsleepduration")),
                    "awake": format_duration(data.get("wakeupduration")),
                    "wakeup_count": data.get("wakeupcount"),
                    "hr_average": data.get("hr_average"),
                    "hr_min": data.get("hr_min"),
                    "hr_max": data.get("hr_max"),
                    "rr_average": data.get("rr_average"),
                    "sleep_score": data.get("sleep_score"),
                    "snoring": format_duration(data.get("snoring")),
                }
            )

        if body.get("more", False):
            offset = body.get("offset", 0)
        else:
            break

    return results


def _fetch_detail_live(start_date, end_date):
    """Fetch detailed sleep phases from the API, one request per day.

    Withings' reference says a range over 24 hours is answered for its first 24
    hours only, and also that one call can span 7 days.
    """
    entries = {}
    for day in range((end_date - start_date).days + 1):
        midnight = datetime.combine(
            start_date + timedelta(days=day), datetime.min.time(), tzinfo=timezone.utc
        )
        body = api.post(
            WITHINGS_SLEEP_V2_URL,
            {
                "action": "get",
                "startdate": int(midnight.timestamp()),
                "enddate": int((midnight + timedelta(days=1)).timestamp()),
                "data_fields": "hr,rr,snoring",
            },
        )
        # A phase at midnight can come back for both days, each with its own samples.
        for entry in body.get("series", []):
            phase = tuple(entry.get(k) for k in ("startdate", "enddate", "state", "model_id"))
            kept = entries.setdefault(phase, dict(entry))
            for samples in ("hr", "rr"):
                if isinstance(entry.get(samples), dict):
                    kept[samples] = {**(kept.get(samples) or {}), **entry[samples]}

    phases = []
    for entry in entries.values():
        phases.append(
            {
                "start": datetime.fromtimestamp(entry["startdate"], tz=timezone.utc).isoformat(),
                "end": datetime.fromtimestamp(entry["enddate"], tz=timezone.utc).isoformat(),
                "state": resolve_sleep_state(entry.get("state", 5)),
                "hr": entry.get("hr"),
                "rr": entry.get("rr"),
            }
        )

    return phases


@mcp.tool(structured_output=False)
@require_auth
async def withings_get_sleep(
    start_date: str | None = None,
    end_date: str | None = None,
    detail: bool = False,
    live: bool = False,
) -> str:
    """Get sleep data (summaries or detailed phases).

    Summary mode (default): nightly totals with duration, sleep score,
    HR, respiratory rate, and snoring. From local cache unless live=True.

    Detail mode (detail=True): minute-by-minute sleep phases (awake,
    light, deep, REM) with HR and respiratory rate. Always fetched live.
    Maximum 7 days; a longer range keeps its newest 7 days.

    Args:
        start_date: Start date as "YYYY-MM-DD", "YYYY-MM", or "7d".
            Default: 7 days (detail) or 30 days (summary) back from the end
            date or today, whichever is earlier.
        end_date: End date as "YYYY-MM-DD", "YYYY-MM" (its last day), or
            "Nd". Default: today.
        detail: If true, return minute-by-minute sleep phases instead
            of nightly summaries. Always live, max 7 days.
        live: If true, fetch summaries from API instead of cache.
            Ignored when detail=True (always live).

    Returns nightly sleep data sorted by date.
    Not for body composition -- use withings_get_body instead.
    """
    default_days = 7 if detail else 30
    start, end = parse_date(start_date, end_date, default_days=default_days)

    if detail:
        # Each day is a request. Both ends count, so this keeps the newest 7.
        if (end - start).days > 6:
            start = end - timedelta(days=6)

        phases = await anyio.to_thread.run_sync(lambda: _fetch_detail_live(start, end))
        if not phases:
            return format_response(
                {
                    "message": "No detailed sleep data found for this period.",
                }
            )
        return format_response({"phases": phases, "count": len(phases)})

    sync_state = {}
    if live:
        entries = await anyio.to_thread.run_sync(lambda: _fetch_summary_live(start, end))
    else:
        sync_state = await anyio.to_thread.run_sync(lambda: auto_sync_if_stale("sleep"))

        def _query():
            conn = db.get_db()
            try:
                rows = db.query_sleep(conn, start.isoformat(), end.isoformat())
            finally:
                conn.close()
            # Format durations for display
            for r in rows:
                r["total_sleep"] = format_duration(r.get("total_sleep_sec"))
                r["deep_sleep"] = format_duration(r.get("deep_sleep_sec"))
                r["light_sleep"] = format_duration(r.get("light_sleep_sec"))
                r["rem_sleep"] = format_duration(r.get("rem_sleep_sec"))
                r["awake"] = format_duration(r.get("awake_sec"))
                r["snoring"] = format_duration(r.get("snoring_sec"))
            return rows

        entries = await anyio.to_thread.run_sync(_query)

    if not entries:
        return empty_answer("sleep data", live, sync_state)

    return format_response({**sync_state, "nights": entries, "count": len(entries)})
