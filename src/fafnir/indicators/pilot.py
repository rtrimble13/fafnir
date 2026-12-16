"""The pilot review's evidence (milestone EI-8, rtrimble13/fafnir#343).

The owner's pilot review gate (the master roadmap's "Gates") decides the full core
load from the six pilot series: their vintage counts against ALFRED, the lag rules
and bounds set, the DQ results, dorq's shadow results, the rows, size and time
measured against the sizing report (doc/plans/indicators-sizing.md, "What the
pilot measures"), and a sample of as-of reads checked by hand against ALFRED.
``fafnir indicators pilot-review`` gathers all of it from the warehouse, in one
read-only transaction, so the operator can post it to the issue. It decides
nothing: lines that start "!!" are what the owner must see explained.

What it reads, per series and in total:

* **registry**: the series' latest lifecycle record, its lag rule and bounds;
* **vintages**: the distinct ``realtime_start`` periods stored, against the
  ``vintage_dates`` of the series' latest landed full-vintage document
  (``dismal.fred.vintages`` read with ``--vintages all``): ALFRED's own list as of
  that load, so no network call is made. Only the stored periods up to that
  list's last date are compared, so a nightly load after the backfill is not a
  difference. The inventory's ``vintages_measured`` (Phase 0, 2026-12-05) is set
  beside it;
* **size**: rows and bytes in ``core.indicator_vintage`` and
  ``landing.economic_payload``, per series (``pg_column_size``) and per table
  (``pg_total_relation_size``), the landing bytes per realtime period, and a
  linear scale-up to the core tier's 27 fetched series, labelled an estimate;
* **time**: each backfill run (``ops.ingestion_run``, endpoint
  ``indicators-backfill``) that named the series;
* **DQ**: the open ``indicator_*`` flags of the series, and dorq's newest shadow
  run beside them (it gates nothing: ADR 0013);
* **hand checks**: three as-of reads per series, chosen by a fixed rule, each with
  the value fafnir serves (``mart.fn_indicator_transform``, the read
  ``duk macro`` makes) and where a person checks it in ALFRED.

df, free and dismal's installed size are shell facts the operator records beside
it (doc/operations.md); they are not the warehouse's.
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any, Optional, Sequence

from fafnir.db.connection import Database
from fafnir.ingest.indicators import BACKFILL_ENDPOINT
from fafnir.ingest.indicators import RUN_SOURCE as BACKFILL_SOURCE
from fafnir.sources.dismal import FRED_VINTAGES as VINTAGES_CONTRACT
from fafnir.sources.fred import REALTIME_MIN

#: The pilot's six series (the roadmap's EI-8, step 1). T10Y3M stands in for BAA10Y,
#: which the owner dropped on its licence reading on 2026-12-09 (ADR 0034, amendment):
#: T10Y3M is derived, so the pilot fetches the other five and computes it.
PILOT_SERIES = ("PAYEMS", "GDPC1", "ICSA", "INDPRO", "UMCSENT", "T10Y3M")
#: The sizing report's core tier: 27 fetched series (doc/plans/indicators-sizing.md,
#: "Estimate: vintage storage"), 28 until the owner dropped BAA10Y on 2026-12-09.
CORE_FETCHED_SERIES = 27
#: The sizing report's estimates for the core tier, which the pilot measures:
#: about 0.3 million vintage rows and 0.06 GB of table and indexes, 0.03 GB of
#: landed JSON, about 103 bytes of JSON per realtime period as received.
SIZING_ESTIMATE = {
    "vintage_rows": 300_000,
    "vintage_table_bytes": 60_000_000,
    "landing_bytes": 30_000_000,
    "landing_bytes_per_period_received": 103,
}
#: The percentiles of a series' realtime periods that the hand checks sample.
SAMPLE_PERCENTILES = (25, 50, 75)
#: The tables measured.
VINTAGE_TABLE = "core.indicator_vintage"
LANDING_TABLE = "landing.economic_payload"
#: At most this many dates are named in a difference.
LIST_LIMIT = 6

SCALING_RULE = (
    f"ESTIMATE: each table's measured rows and bytes x {CORE_FETCHED_SERIES} / the "
    "number of series it holds (linear in the series count; the core tier's "
    f"{CORE_FETCHED_SERIES} fetched series, doc/plans/indicators-sizing.md)"
)
SAMPLE_RULE = (
    "the 25th, 50th and 75th percentile of the series' distinct realtime_start "
    "dates (nearest rank: the ceil(p x n / 100)-th, ascending); for each vintage "
    "date V, the latest observation that vintage stored, read as of V + 1 day, "
    "strict (fafnir uses a value on dates after it became known, never on it)"
)


def _seconds(delta: dt.timedelta) -> Decimal:
    """A duration as exact decimal seconds (never a float)."""
    whole = Decimal(delta.days * 86400 + delta.seconds)
    return (whole + Decimal(delta.microseconds) / Decimal(1_000_000)).quantize(
        Decimal("0.001")
    )


def _ratio(num: int, den: int, places: str = "0.1") -> Optional[Decimal]:
    if not den:
        return None
    return (Decimal(num) / Decimal(den)).quantize(Decimal(places), ROUND_HALF_EVEN)


def _scaled(measured: int, held: int) -> Optional[int]:
    """``measured`` x ``CORE_FETCHED_SERIES`` / ``held``, to the nearest whole unit."""
    if not held:
        return None
    return int(
        (Decimal(measured) * CORE_FETCHED_SERIES / Decimal(held)).quantize(
            Decimal(1), ROUND_HALF_EVEN
        )
    )


def tables_ready(db: Database) -> Optional[str]:
    """None when the warehouse has what the review reads; else what it lacks."""
    row = db.fetchone("""
        SELECT to_regclass('core.indicator_vintage') IS NOT NULL
               AND to_regclass('landing.economic_payload') IS NOT NULL AS tables,
               to_regprocedure('mart.fn_indicator_transform(text[], date, boolean, '
                               'text, text, text, date, date)') IS NOT NULL AS reads
        """)
    if not row["tables"]:
        return "no indicator tables: migration 0057 is not applied"
    if not row["reads"]:
        return "no indicator reads: migration 0058 is not applied"
    return None


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
def registry(db: Database, codes: Sequence[str]) -> dict[str, dict]:
    """Each registered series of ``codes``: its identity, lag rule, bounds and
    latest lifecycle record."""
    rows = db.fetchall(
        """
        SELECT s.indicator_id, s.code, s.source, s.source_code, s.tier,
               s.frequency, s.lag_rule_days, s.bound_low, s.bound_high,
               r.source_release_id AS release, l.state, l.effective_from
          FROM core.indicator_series s
          LEFT JOIN core.indicator_release r USING (release_id)
          LEFT JOIN LATERAL (
                SELECT x.state, x.effective_from::text AS effective_from
                  FROM core.indicator_lifecycle x
                 WHERE x.indicator_id = s.indicator_id
                 ORDER BY x.effective_from DESC LIMIT 1) l ON true
         WHERE s.code = ANY(%s)
        """,
        (list(codes),),
    )
    out = {}
    for r in rows:
        out[r["code"]] = {
            "indicator_id": r["indicator_id"],
            "source": r["source"],
            "source_code": r["source_code"],
            "tier": r["tier"],
            "frequency": r["frequency"],
            "release": r["release"],
            "state": r["state"],
            # As text: a series' first record holds from '-infinity', which is
            # not a date Python holds.
            "state_from": r["effective_from"],
            "lag_rule_days": r["lag_rule_days"],
            "bound_low": r["bound_low"],
            "bound_high": r["bound_high"],
        }
    return out


def _registry_problems(code: str, reg: Optional[dict]) -> list[str]:
    if reg is None:
        return [f"{code} is not registered: nothing was loaded for it"]
    out = []
    if reg["state"] != "active":
        out.append(
            f"{code}: its latest lifecycle record is {reg['state'] or 'missing'}"
            + (f" from {reg['state_from']}" if reg["state"] else "")
        )
    if reg["source"] != "derived" and reg["lag_rule_days"] is None:
        out.append(f"{code} has no lag rule (lag_rule_days)")
    if reg["bound_low"] is None:
        out.append(f"{code} has no bounds")
    return out


# ---------------------------------------------------------------------------
# vintages
# ---------------------------------------------------------------------------
def stored_periods(db: Database, indicator_id: int) -> list[dt.date]:
    """The distinct realtime_start dates stored for a series, ascending."""
    return [
        r["realtime_start"]
        for r in db.fetchall(
            """
            SELECT DISTINCT realtime_start FROM core.indicator_vintage
             WHERE indicator_id = %s AND derivation_version IS NULL
             ORDER BY realtime_start
            """,
            (indicator_id,),
        )
    ]


def full_document(db: Database, indicator_id: int) -> Optional[dict]:
    """The series' latest landed full-vintage document: its id, run, when it
    landed and its ``vintage_dates`` (ALFRED's list as of that load)."""
    return db.fetchone(
        """
        SELECT landing_id, ingestion_run_id, landed_at,
               ARRAY(SELECT d::date
                       FROM jsonb_array_elements_text(payload->'vintage_dates') d
                      ORDER BY 1) AS vintage_dates
          FROM landing.economic_payload
         WHERE indicator_id = %s AND contract = %s
           AND jsonb_typeof(payload->'vintage_dates') = 'array'
           AND (payload->'request'->>'realtime_start')::date <= %s
         ORDER BY landed_at DESC, landing_id DESC
         LIMIT 1
        """,
        (indicator_id, VINTAGES_CONTRACT, REALTIME_MIN),
    )


def _dates(items: list[dt.date]) -> str:
    shown = ", ".join(d.isoformat() for d in items[:LIST_LIMIT])
    more = len(items) - LIST_LIMIT
    return shown + (f" and {more} more" if more > 0 else "")


def vintages(
    db: Database,
    code: str,
    reg: dict,
    periods: Sequence[dt.date],
    measured: Optional[int],
) -> tuple[dict, list[str]]:
    """The vintage count against ALFRED's (``periods``: the series' stored
    realtime periods, ascending), and the problems it shows."""
    out: dict[str, Any] = {
        "code": code,
        "stored": len(periods),
        "first": periods[0] if periods else None,
        "last": periods[-1] if periods else None,
        "vintages_measured": measured,
        "document": None,
        "alfred": None,
        "stored_to_document": None,
        "difference": None,
        "missing": [],
        "extra": [],
    }
    if reg["source"] != "fred":
        out["compared"] = (
            "no: a derived series stores no vintages"
            if reg["source"] == "derived"
            else f"no: {reg['source']} publishes no vintages to compare with"
        )
        return out, []
    doc = full_document(db, reg["indicator_id"])
    if doc is None:
        out["compared"] = "no: no full-vintage document is landed"
        return out, [
            f"{code}: no full-vintage document is landed, so nothing to compare"
        ]
    alfred = list(doc["vintage_dates"])
    upto = alfred[-1] if alfred else None
    held = [d for d in periods if upto is not None and d <= upto]
    missing = sorted(set(alfred) - set(held))
    extra = sorted(set(held) - set(alfred))
    out.update(
        compared="yes",
        document={
            "landing_id": doc["landing_id"],
            "ingestion_run_id": doc["ingestion_run_id"],
            "landed_at": doc["landed_at"],
            "last_vintage_date": upto,
        },
        alfred=len(alfred),
        stored_to_document=len(held),
        difference=len(held) - len(alfred),
        missing=missing,
        extra=extra,
    )
    problems = []
    if len(held) != len(alfred) or missing or extra:
        said = (
            f"{code}: {len(held)} realtime period(s) stored to {upto}, ALFRED lists "
            f"{len(alfred)} (difference {len(held) - len(alfred):+d})"
        )
        if missing:
            said += f"; not stored: {_dates(missing)}"
        if extra:
            said += f"; not ALFRED's: {_dates(extra)}"
        problems.append(said)
    return out, problems


# ---------------------------------------------------------------------------
# size
# ---------------------------------------------------------------------------
def series_size(db: Database, indicator_id: int) -> dict:
    """One series' rows and bytes in the vintage and landing tables."""
    v = db.fetchone(
        """
        SELECT count(*) AS rows, coalesce(sum(pg_column_size(v.*)), 0) AS bytes
          FROM core.indicator_vintage v
         WHERE v.indicator_id = %s
        """,
        (indicator_id,),
    )
    landing = db.fetchone(
        """
        SELECT count(*) AS documents,
               coalesce(sum(pg_column_size(payload)), 0) AS stored_bytes,
               coalesce(sum(bytes), 0) AS received_bytes,
               coalesce(sum(pg_column_size(payload))
                        FILTER (WHERE contract = %s), 0) AS vintage_stored_bytes,
               coalesce(sum(bytes) FILTER (WHERE contract = %s), 0)
                   AS vintage_received_bytes,
               coalesce(sum(CASE WHEN contract = %s
                                  AND jsonb_typeof(payload->'observations') = 'array'
                                 THEN jsonb_array_length(payload->'observations')
                            END), 0) AS periods
          FROM landing.economic_payload
         WHERE indicator_id = %s
        """,
        (VINTAGES_CONTRACT, VINTAGES_CONTRACT, VINTAGES_CONTRACT, indicator_id),
    )
    periods = int(landing["periods"])
    vstored = int(landing["vintage_stored_bytes"])
    vreceived = int(landing["vintage_received_bytes"])
    return {
        "vintage_rows": int(v["rows"]),
        "vintage_bytes": int(v["bytes"]),
        "landing_documents": int(landing["documents"]),
        "landing_stored_bytes": int(landing["stored_bytes"]),
        "landing_received_bytes": int(landing["received_bytes"]),
        "landing_vintage_stored_bytes": vstored,
        "landing_vintage_received_bytes": vreceived,
        "landing_periods": periods,
        "landing_stored_bytes_per_period": _ratio(vstored, periods),
        "landing_received_bytes_per_period": _ratio(vreceived, periods),
    }


def table_size(db: Database, table: str) -> dict:
    """A whole table: rows, the series it holds, and ``pg_total_relation_size``
    (heap, TOAST and indexes), with the linear scale-up to the core tier."""
    row = db.fetchone(f"""
        SELECT count(*) AS rows, count(DISTINCT indicator_id) AS series,
               pg_total_relation_size('{table}') AS bytes
          FROM {table}
        """)
    rows, held, size = int(row["rows"]), int(row["series"]), int(row["bytes"])
    return {
        "table": table,
        "rows": rows,
        "series": held,
        "total_relation_bytes": size,
        "estimate_core_rows": _scaled(rows, held),
        "estimate_core_bytes": _scaled(size, held),
    }


# ---------------------------------------------------------------------------
# time
# ---------------------------------------------------------------------------
def backfill_runs(db: Database, code: str) -> list[dict]:
    """The backfill runs that named ``code``, oldest first."""
    return db.fetchall(
        """
        SELECT ingestion_run_id, status, started_at, finished_at, rows_inserted,
               rows_quarantined, params
          FROM ops.ingestion_run
         WHERE source = %s AND endpoint = %s AND params->'series' ? %s
         ORDER BY started_at, ingestion_run_id
        """,
        (BACKFILL_SOURCE, BACKFILL_ENDPOINT, code),
    )


def series_spans(db: Database, run: dict) -> dict[str, Optional[Decimal]]:
    """Each series' share of a run's wall time, read from the stamps: a series
    is one transaction, and its landed documents carry that transaction's start
    (``landed_at``), so a series runs from its stamp to the next series' (or the
    run's end). A series that landed nothing has no stamp, and its time falls in
    the series before it."""
    stamps = db.fetchall(
        """
        SELECT s.code, min(l.landed_at) AS began
          FROM landing.economic_payload l
          JOIN core.indicator_series s USING (indicator_id)
         WHERE l.ingestion_run_id = %s
         GROUP BY s.code
         ORDER BY began, s.code COLLATE "C"
        """,
        (run["ingestion_run_id"],),
    )
    out: dict[str, Optional[Decimal]] = {}
    for i, s in enumerate(stamps):
        end = stamps[i + 1]["began"] if i + 1 < len(stamps) else run["finished_at"]
        out[s["code"]] = None if end is None else _seconds(end - s["began"])
    return out


def times(db: Database, code: str) -> tuple[list[dict], list[str]]:
    out, problems = [], []
    for run in backfill_runs(db, code):
        params = run["params"] or {}
        result = next(
            (r for r in params.get("results") or [] if r.get("code") == code), None
        )
        wall = (
            _seconds(run["finished_at"] - run["started_at"])
            if run["finished_at"]
            else None
        )
        out.append(
            {
                "run_id": run["ingestion_run_id"],
                "status": run["status"],
                "started_at": run["started_at"],
                "finished_at": run["finished_at"],
                "run_seconds": wall,
                "run_series": len(params.get("series") or []),
                "run_rows_inserted": run["rows_inserted"],
                "run_rows_quarantined": run["rows_quarantined"],
                "series_seconds": series_spans(db, run).get(code),
                "series_new": None if result is None else result.get("new"),
                "series_rejected": None if result is None else result.get("rejected"),
                "series_error": None if result is None else result.get("error"),
            }
        )
        if run["status"] != "success":
            problems.append(
                f"{code}: backfill run {run['ingestion_run_id']} ended {run['status']}"
            )
        if result is None:
            problems.append(
                f"{code}: backfill run {run['ingestion_run_id']} has no result for it"
            )
        elif result.get("error"):
            problems.append(
                f"{code}: backfill run {run['ingestion_run_id']} failed it: "
                f"{result['error']}"
            )
    if not out:
        problems.append(f"{code}: no backfill run ({BACKFILL_ENDPOINT}) names it")
    return out, problems


# ---------------------------------------------------------------------------
# DQ
# ---------------------------------------------------------------------------
def open_flags(db: Database, codes: Sequence[str]) -> list[dict]:
    """The open ``indicator_*`` flags of these series, by series, check and
    severity."""
    return db.fetchall(
        """
        SELECT code, check_name, severity, count(*) AS open
          FROM (SELECT record_key->>'series_code' AS code, check_name, severity
                  FROM ops.data_quality_flag
                 WHERE check_name LIKE 'indicator\\_%%' AND resolved_at IS NULL) f
         WHERE code = ANY(%s)
         GROUP BY code, check_name, severity
         ORDER BY code COLLATE "C",
                  CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,
                  check_name COLLATE "C"
        """,
        (list(codes),),
    )


def dorq_beside(
    db: Database, shadow_file: Optional[Path], codes: Sequence[str]
) -> Optional[dict]:
    """dorq's newest indicator shadow run, narrowed to these series: the
    nightly report's comparison (:func:`fafnir.indicators.report.dorq_section`)."""
    from fafnir.indicators import report

    section = report.dorq_section(db, shadow_file)
    if section is None:
        return None
    wanted = set(codes)
    findings = [f for f in section["findings"] if f["series_code"] in wanted]
    by_check: dict[str, int] = {}
    for f in findings:
        by_check[f["check_name"]] = by_check.get(f["check_name"], 0) + 1
    return {
        "file": section["file"],
        "as_of": section["as_of"],
        "dorq_version": section["dorq_version"],
        "dorq_config_hash": section["dorq_config_hash"],
        "judged": sorted(c for c in section["series"] if c in wanted),
        "not_judged": sorted(wanted - set(section["series"])),
        "by_check": dict(sorted(by_check.items())),
        "findings": findings,
        "bounds": {
            k: [b for b in v if b[0] in wanted] for k, v in section["bounds"].items()
        },
    }


# ---------------------------------------------------------------------------
# hand checks
# ---------------------------------------------------------------------------
def sample_dates(periods: Sequence[dt.date]) -> list[dt.date]:
    """The percentile vintage dates of :data:`SAMPLE_RULE`, without repeats."""
    n = len(periods)
    out: list[dt.date] = []
    for p in SAMPLE_PERCENTILES:
        if not n:
            break
        rank = max(1, -(-p * n // 100))
        day = periods[rank - 1]
        if day not in out:
            out.append(day)
    return out


def hand_checks(
    db: Database, code: str, reg: dict, periods: Sequence[dt.date]
) -> tuple[list[dict], list[str]]:
    """Three as-of reads of a FRED series (``periods``: its stored realtime
    periods, ascending), each with where to check it."""
    if reg["source"] != "fred":
        return [], []
    out, problems = [], []
    for vintage in sample_dates(periods):
        row = db.fetchone(
            """
            SELECT obs_date, value_text, value
              FROM core.indicator_vintage
             WHERE indicator_id = %s AND realtime_start = %s
               AND derivation_version IS NULL
             ORDER BY obs_date DESC LIMIT 1
            """,
            (reg["indicator_id"], vintage),
        )
        obs = row["obs_date"]
        as_of = vintage + dt.timedelta(days=1)
        served, refused = None, None
        try:
            with db.transaction():
                served = db.fetchone(
                    """
                    SELECT value, realtime_start, available_on, vintage_source,
                           strict_gap
                      FROM mart.fn_indicator_transform(ARRAY[%s], %s, false,
                                                       'strict', 'native', 'level',
                                                       %s, %s)
                    """,
                    (code, as_of, obs, obs),
                )
        except Exception as exc:  # noqa: BLE001 -- a refusal is the evidence
            refused = getattr(getattr(exc, "diag", None), "message_primary", None)
            refused = refused or str(exc)
        sc = reg["source_code"]
        check = {
            "code": code,
            "percentile_vintage": vintage,
            "obs_date": obs,
            "as_of": as_of,
            "stored_value_text": row["value_text"],
            "served_value": None if served is None else served["value"],
            "served_realtime_start": (
                None if served is None else served["realtime_start"]
            ),
            "served_vintage_source": (
                None if served is None else served["vintage_source"]
            ),
            "strict_gap": None if served is None else served["strict_gap"],
            "refused": refused,
            "alfred_url": f"https://alfred.stlouisfed.org/series?seid={sc}",
            "fred_api_url": (
                "https://api.stlouisfed.org/fred/series/observations?"
                f"series_id={sc}&realtime_start={vintage}&realtime_end={vintage}"
                f"&observation_start={obs}&observation_end={obs}&file_type=json"
            ),
        }
        out.append(check)
        if refused:
            problems.append(f"{code} as of {as_of}: the read was refused: {refused}")
        elif served is None or served["strict_gap"]:
            problems.append(f"{code} as of {as_of}: fafnir serves no value for {obs}")
        elif served["value"] != row["value"] or served["realtime_start"] != vintage:
            problems.append(
                f"{code} as of {as_of}: fafnir serves {served['value']} (vintage "
                f"{served['realtime_start']}) for {obs}, but stores "
                f"{row['value_text']} from {vintage}"
            )
    return out, problems


# ---------------------------------------------------------------------------
# the whole
# ---------------------------------------------------------------------------
def build(
    db: Database,
    codes: Sequence[str] = PILOT_SERIES,
    *,
    measured: Optional[dict[str, Optional[int]]] = None,
    shadow_file: Optional[Path] = None,
) -> dict:
    """The review's evidence as one object. ``measured`` is the inventory's
    ``vintages_measured`` by code (None: the inventory was not read);
    ``shadow_file`` is dorq's newest indicator shadow file (None: none). Reads
    only; the caller holds the transaction and rolls it back."""
    from fafnir import __version__

    codes = list(dict.fromkeys(codes))
    regs = registry(db, codes)
    out: dict[str, Any] = {
        "command": "pilot-review",
        "milestone": "EI-8",
        "issue": "https://github.com/rtrimble13/fafnir/issues/343",
        "fafnir_version": __version__,
        "run_at": db.fetchval("SELECT now()"),
        "run_at_label": "the database's now() when the review ran; not evidence",
        "series": codes,
        "inventory_read": measured is not None,
        "registry": [],
        "vintages": [],
        "size": {},
        "time": [],
        "dq": {},
        "hand_checks": [],
        "sample_rule": SAMPLE_RULE,
        "problems": [],
    }
    problems = out["problems"]
    sizes = {}
    for code in codes:
        reg = regs.get(code)
        problems.extend(_registry_problems(code, reg))
        out["registry"].append(
            {
                "code": code,
                "registered": reg is not None,
                **(
                    {k: v for k, v in reg.items() if k != "indicator_id"} if reg else {}
                ),
            }
        )
        if reg is None:
            continue
        periods = stored_periods(db, reg["indicator_id"])
        v, said = vintages(
            db,
            code,
            reg,
            periods,
            None if measured is None else measured.get(code),
        )
        out["vintages"].append(v)
        problems.extend(said)
        sizes[code] = series_size(db, reg["indicator_id"])
        # A derived series is computed on read: no backfill loads it.
        if reg["source"] != "derived":
            runs, said = times(db, code)
            out["time"].append({"code": code, "runs": runs})
            problems.extend(said)
        checks, said = hand_checks(db, code, reg, periods)
        out["hand_checks"].extend(checks)
        problems.extend(said)

    totals: dict[str, Any] = {
        k: sum(s[k] for s in sizes.values())
        for k in (
            "vintage_rows",
            "vintage_bytes",
            "landing_documents",
            "landing_stored_bytes",
            "landing_received_bytes",
            "landing_vintage_stored_bytes",
            "landing_vintage_received_bytes",
            "landing_periods",
        )
    }
    totals["landing_stored_bytes_per_period"] = _ratio(
        totals["landing_vintage_stored_bytes"], totals["landing_periods"]
    )
    totals["landing_received_bytes_per_period"] = _ratio(
        totals["landing_vintage_received_bytes"], totals["landing_periods"]
    )
    out["size"] = {
        "series": [{"code": c, **s} for c, s in sizes.items()],
        "total": totals,
        "tables": [table_size(db, VINTAGE_TABLE), table_size(db, LANDING_TABLE)],
        "scale_to": CORE_FETCHED_SERIES,
        "scaling_rule": SCALING_RULE,
        "sizing_estimate": dict(SIZING_ESTIMATE),
    }

    flags = open_flags(db, codes)
    for f in flags:
        problems.append(
            f"{f['code']}: {f['open']} open {f['check_name']} flag(s) at "
            f"{f['severity']}: clean or explained before the full load"
        )
    # dorq judges stored, fetched series only (fafnir.dq.dorq_indicators): a
    # derived series is computed on read from inputs checked where they are held,
    # so it is not expected among the judged (nor is it a problem that it is not).
    fetched = [c for c in codes if (regs.get(c) or {}).get("source") != "derived"]
    dorq = dorq_beside(db, shadow_file, fetched)
    if dorq is None:
        problems.append(
            "no dorq shadow run on file: dorq's results are part of the review "
            "(fafnir dq run --indicators-only)"
        )
    elif dorq["not_judged"]:
        problems.append(
            "dorq's newest shadow run did not judge " + ", ".join(dorq["not_judged"])
        )
    out["dq"] = {"open_flags": flags, "dorq": dorq}
    return out


def jsonable(value: Any) -> Any:
    """The evidence as JSON holds it: dates as ISO text, decimals as text, never
    a float."""
    from fafnir.indicators.report import jsonable as report_jsonable

    return report_jsonable(value)


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------
def _show(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return str(value)


def _size(value: Optional[int]) -> str:
    """Bytes, and the same in MB (10^6 bytes)."""
    if value is None:
        return "-"
    mb = (Decimal(value) / Decimal(10**6)).quantize(Decimal("0.01"))
    return f"{value:,} B ({mb} MB)"


def _diff(value: Optional[int]) -> str:
    if value is None:
        return "-"
    return f"{value:+d}" if value else "0"


def _tables(section: dict) -> list[tuple[str, list[str], list[list[str]], tuple]]:
    """Every table of the review: (title, headers, rows, right-aligned columns)."""
    out = []
    out.append(
        (
            "Registry",
            ["CODE", "SOURCE", "TIER", "FREQ", "STATE", "LAG RULE", "BOUNDS"],
            [
                (
                    [
                        r["code"],
                        r["source"],
                        r["tier"],
                        r["frequency"],
                        f"{r['state'] or '-'} from {_show(r['state_from'])}",
                        (
                            f"{r['lag_rule_days']} days"
                            if r["lag_rule_days"] is not None
                            else "-"
                        ),
                        (
                            f"{r['bound_low']} to {r['bound_high']}"
                            if r["bound_low"] is not None
                            else "-"
                        ),
                    ]
                    if r["registered"]
                    else [r["code"], "not registered", "", "", "", "", ""]
                )
                for r in section["registry"]
            ],
            (),
        )
    )
    out.append(
        (
            "Vintages (realtime periods stored, against ALFRED's vintage_dates in "
            "the latest full-vintage document)",
            [
                "CODE",
                "STORED",
                "TO DOCUMENT",
                "ALFRED",
                "DIFF",
                "MEASURED 2026-12-05",
                "DOCUMENT",
            ],
            [
                [
                    v["code"],
                    _show(v["stored"]),
                    _show(v["stored_to_document"]),
                    _show(v["alfred"]),
                    _diff(v["difference"]),
                    _show(v["vintages_measured"]),
                    (
                        f"landing {v['document']['landing_id']} (run "
                        f"{v['document']['ingestion_run_id']}), to "
                        f"{_show(v['document']['last_vintage_date'])}"
                        if v["document"]
                        else v["compared"]
                    ),
                ]
                for v in section["vintages"]
            ],
            (1, 2, 3, 4, 5),
        )
    )
    size = section["size"]
    out.append(
        (
            "Size per series (row data by pg_column_size; landing payloads after "
            "JSONB and TOAST compression, and as received)",
            [
                "CODE",
                "VINTAGE ROWS",
                "VINTAGE BYTES",
                "DOCUMENTS",
                "LANDING STORED",
                "LANDING RECEIVED",
                "PERIODS",
                "STORED/PERIOD",
                "RECEIVED/PERIOD",
            ],
            [
                [
                    s["code"],
                    _show(s["vintage_rows"]),
                    _show(s["vintage_bytes"]),
                    _show(s["landing_documents"]),
                    _show(s["landing_stored_bytes"]),
                    _show(s["landing_received_bytes"]),
                    _show(s["landing_periods"]),
                    _show(s["landing_stored_bytes_per_period"]),
                    _show(s["landing_received_bytes_per_period"]),
                ]
                for s in [*size["series"], {"code": "total", **size["total"]}]
            ],
            (1, 2, 3, 4, 5, 6, 7, 8),
        )
    )
    est = size["sizing_estimate"]
    vt, lt = size["tables"]
    out.append(
        (
            f"Tables, and the scale-up to {size['scale_to']} series ("
            + size["scaling_rule"]
            + ")",
            [
                "TABLE",
                "ROWS",
                "SERIES",
                "TOTAL RELATION",
                "ESTIMATE ROWS",
                "ESTIMATE SIZE",
                "SIZING REPORT",
            ],
            [
                [
                    vt["table"],
                    _show(vt["rows"]),
                    _show(vt["series"]),
                    _size(vt["total_relation_bytes"]),
                    _show(vt["estimate_core_rows"]),
                    _size(vt["estimate_core_bytes"]),
                    f"{est['vintage_rows']:,} rows, {_size(est['vintage_table_bytes'])}",
                ],
                [
                    lt["table"],
                    _show(lt["rows"]),
                    _show(lt["series"]),
                    _size(lt["total_relation_bytes"]),
                    _show(lt["estimate_core_rows"]),
                    _size(lt["estimate_core_bytes"]),
                    f"{_size(est['landing_bytes'])}; "
                    f"{est['landing_bytes_per_period_received']} bytes a period "
                    "as received",
                ],
            ],
            (1, 2, 3, 4, 5),
        )
    )
    out.append(
        (
            "Backfill time (ops.ingestion_run, indicators-backfill; a series' "
            "seconds run from its landing stamp to the next series')",
            [
                "CODE",
                "RUN",
                "STATUS",
                "STARTED",
                "RUN SECONDS",
                "SERIES IN RUN",
                "SERIES SECONDS",
                "NEW ROWS",
                "REJECTED",
            ],
            [
                [
                    t["code"],
                    str(r["run_id"]),
                    r["status"],
                    _show(r["started_at"]),
                    _show(r["run_seconds"]),
                    _show(r["run_series"]),
                    _show(r["series_seconds"]),
                    _show(r["series_new"]),
                    _show(r["series_rejected"]),
                ]
                for t in section["time"]
                for r in (t["runs"] or [None])
                if r is not None
            ],
            (1, 4, 5, 6, 7, 8),
        )
    )
    out.append(
        (
            "Open indicator flags",
            ["CODE", "CHECK", "SEVERITY", "OPEN"],
            [
                [f["code"], f["check_name"], f["severity"], _show(f["open"])]
                for f in section["dq"]["open_flags"]
            ],
            (3,),
        )
    )
    out.append(
        (
            "Hand checks (" + section["sample_rule"] + ")",
            [
                "CODE",
                "VINTAGE",
                "OBSERVATION",
                "AS OF",
                "FAFNIR SERVES",
                "CHECK IN ALFRED",
            ],
            [
                [
                    h["code"],
                    _show(h["percentile_vintage"]),
                    _show(h["obs_date"]),
                    _show(h["as_of"]),
                    (
                        h["refused"]
                        and "refused"
                        or (
                            "no value"
                            if h["served_value"] is None
                            else str(h["served_value"])
                        )
                    ),
                    f"{h['alfred_url']} (vintage {_show(h['percentile_vintage'])})",
                ]
                for h in section["hand_checks"]
            ],
            (),
        )
    )
    return out


def _dorq_lines(section: dict) -> list[str]:
    d = section["dq"]["dorq"]
    if d is None:
        return ["dorq shadow: no shadow run on file"]
    by_check = ", ".join(f"{k} {v}" for k, v in d["by_check"].items())
    b = d["bounds"]
    lines = [
        f"dorq shadow: {d['as_of']}, dorq {d['dorq_version'] or '?'}; judged "
        f"{', '.join(d['judged']) or 'none of these'}; " + (by_check or "no findings"),
        f"dorq bounds against indicator_out_of_range on the latest vintages: both "
        f"{len(b['both'])}, dorq only {len(b['dorq_only'])}, SQL only "
        f"{len(b['sql_only'])} (shadow: gates nothing)",
    ]
    for f in d["findings"]:
        lines.append(
            f"  {f['series_code']} {f['date']} {f['check_name']} {f['severity']}"
        )
    return lines


def _header(section: dict) -> list[str]:
    return [
        f"Pilot review (EI-8, {section['issue']})",
        f"fafnir {section['fafnir_version']}; series " + ", ".join(section["series"]),
        f"Run at {_show(section['run_at'])} ({section['run_at_label']})",
    ]


def _plain(headers: list[str], rows: list[list[str]], right: tuple) -> list[str]:
    if not rows:
        return ["  none"]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))
    ]

    def line(cells):
        return (
            "  "
            + "  ".join(
                c.rjust(widths[i]) if i in right else c.ljust(widths[i])
                for i, c in enumerate(cells)
            ).rstrip()
        )

    return [line(headers), line(["-" * w for w in widths]), *(line(r) for r in rows)]


def render(section: dict) -> list[str]:
    """The evidence as the lines ``fafnir indicators pilot-review`` prints."""
    lines = _header(section)
    if not section["inventory_read"]:
        lines.append(
            "The inventory was not read: no vintages_measured beside ALFRED's."
        )
    for title, headers, rows, right in _tables(section):
        lines += ["", title, *_plain(headers, rows, right)]
    lines += ["", *_dorq_lines(section)]
    if section["problems"]:
        lines.append("")
    lines += [f"!! {p}" for p in section["problems"]]
    return lines


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def render_markdown(section: dict) -> list[str]:
    """The evidence as Markdown, to paste into the issue as the gate's evidence."""
    lines = [
        "## Pilot review evidence (EI-8)",
        "",
        f"- fafnir version: {section['fafnir_version']}",
        f"- Run at: {_show(section['run_at'])} ({section['run_at_label']})",
        f"- Series: {', '.join(section['series'])}",
        f"- Issue: {section['issue']}",
        "- Produced by `fafnir indicators pilot-review --format markdown` "
        "(read-only). Lines marked !! are problems.",
    ]
    if not section["inventory_read"]:
        lines.append("- The inventory was not read: no vintages_measured shown.")
    for title, headers, rows, right in _tables(section):
        lines += ["", f"### {title}", ""]
        if not rows:
            lines.append("None.")
            continue
        lines.append("| " + " | ".join(headers) + " |")
        lines.append(
            "|"
            + "|".join("---:" if i in right else "---" for i in range(len(headers)))
            + "|"
        )
        lines += ["| " + " | ".join(_md_cell(c) for c in r) + " |" for r in rows]
    lines += ["", "### dorq (shadow)", ""]
    lines += [f"- {line.strip()}" for line in _dorq_lines(section)]
    lines += ["", "### Problems", ""]
    lines += [f"- !! {p}" for p in section["problems"]] or ["None."]
    lines += [
        "",
        "### Recorded by the operator beside this",
        "",
        "- `df -h` and `free -h` on the host",
        "- dismal's installed size",
    ]
    return lines
