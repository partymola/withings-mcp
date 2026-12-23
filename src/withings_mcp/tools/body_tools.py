"""Body composition query tool."""

import logging
from datetime import datetime, timedelta, timezone

import anyio

from .. import api, db
from ..config import WITHINGS_MEASURE_URL
from ..errors import UnknownFilterValue
from ..helpers import (
    MEASURE_TYPES,
    empty_answer,
    format_response,
    parse_date,
    parse_value,
    require_auth,
    resolve_measure_type,
)
from ..mcp_instance import mcp
from .sync_tools import auto_sync_if_stale

logger = logging.getLogger(__name__)

_BODY_MEASTYPES = ",".join(str(k) for k in MEASURE_TYPES.keys())
_KNOWN_METRICS = frozenset(MEASURE_TYPES.values())


def _fetch_live(start_date, end_date):
    """Fetch body measurements directly from the API."""
    start_ts = int(
        datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc).timestamp()
    )
    end_ts = int(
        datetime.combine(
            end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
        ).timestamp()
    )
    results = []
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
            moment = datetime.fromtimestamp(grp.get("date", 0), tz=timezone.utc)
            entry = {"date": moment.strftime("%Y-%m-%d"), "measured_at": moment.isoformat()}
            for m in grp.get("measures", []):
                name = resolve_measure_type(m.get("type", 0))
                if not name.startswith("type_"):
                    entry[name] = round(parse_value(m), 3)
            results.append(entry)

        if body.get("more", 0) in (1, True):
            offset = body.get("offset", 0)
        else:
            break

    return sorted(results, key=lambda e: e["measured_at"])


@mcp.tool(structured_output=False)
@require_auth
async def withings_get_body(
    start_date: str | None = None,
    end_date: str | None = None,
    metrics: str | None = None,
    live: bool = False,
) -> str:
    """Get body composition measurements (weight, fat, muscle, etc.).

    Returns measurements from the local cache by default. Use live=True
    to fetch directly from Withings API. Run withings_sync first to
    populate the cache.

    Args:
        start_date: Start date as "YYYY-MM-DD", "YYYY-MM", or "30d" for
            relative days. Default: 30 days back from the end date or
            today, whichever is earlier.
        end_date: End date as "YYYY-MM-DD", "YYYY-MM" (its last day), or
            "Nd". Default: today.
        metrics: Comma-separated metric filter, e.g. "weight_kg,fat_pct".
            Default: all available metrics. Names match exactly and are
            case-sensitive; one that is not on this list is refused, naming
            them.
            Options: weight_kg, height_m, lean_mass_kg, fat_pct,
            fat_mass_kg, muscle_mass_kg, hydration_kg, bone_mass_kg,
            heart_rate, systolic_bp, diastolic_bp, spo2_pct, temperature_c,
            body_temperature_c, pulse_wave_velocity, visceral_fat_index,
            basal_metabolic_rate.

        live: If true, fetch from Withings API instead of cache.

    Returns one entry per measurement group in time order (with `metrics`,
    only the groups holding one of them), each with its UTC `date` and
    `measured_at` (ISO 8601, UTC), so readings on one day can be told
    apart. Convert `measured_at` to the user's zone before naming a time
    of day.
    Not for sleep or activity data -- use withings_get_sleep or
    withings_get_activity instead.
    """
    start, end = parse_date(start_date, end_date, default_days=30)

    wanted = None
    if metrics is not None:
        # Withings defines the measure types and this package names them, so
        # the accepted values are a list rather than whatever a cache holds.
        wanted = [m.strip() for m in metrics.split(",") if m.strip()]
        unknown = [m for m in wanted if m not in _KNOWN_METRICS]
        if unknown or not wanted:
            raise UnknownFilterValue(
                f"No body metric named {', '.join(unknown) or metrics!r}. "
                f"Metrics: {', '.join(sorted(_KNOWN_METRICS))}."
            )

    sync_state = {}
    if live:
        entries = await anyio.to_thread.run_sync(lambda: _fetch_live(start, end))
    else:
        sync_state = await anyio.to_thread.run_sync(lambda: auto_sync_if_stale("body"))

        def _query():
            conn = db.get_db()
            try:
                return db.query_body(conn, start.isoformat(), end.isoformat())
            finally:
                conn.close()

        entries = await anyio.to_thread.run_sync(_query)

    if wanted:
        # By value and not by key: a cached row is SELECT *, so every metric
        # column is present as a key and a group holding no weight still
        # carries one. Keys are dropped as well as groups, or a filtered
        # reply from the cache would carry nulls the live path never emits.
        keep = set(wanted)
        when = {"date", "measured_at"}
        entries = [
            {k: v for k, v in e.items() if k in when or (k in keep and v is not None)}
            for e in entries
        ]
        entries = [e for e in entries if set(e) - when]

    if not entries:
        return empty_answer("body measurements", live, sync_state)

    return format_response({**sync_state, "measurements": entries, "count": len(entries)})
