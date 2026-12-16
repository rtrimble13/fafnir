"""The nightly report's indicators section (ADR 0035 §3 and §4; milestone EI-5).

``fafnir indicators report`` prints it, and ``scripts/collect_facts.sh`` puts it in
the morning email's evidence (doc/nightly_report.md). It reads what the night left
behind and writes nothing:

* the night's indicator load (``fafnir ingest indicators``): the series loaded,
  failed or skipped, and the new vintages each one stored;
* the releases the calendar expected that night (by ``indicator_release_missed``'s
  rule), and whether each brought a new vintage;
* the values the loader quarantined (``indicator_rejected``) and the registry's
  drift: the source against the registry (``indicator_metadata_drift``), and the
  registry against the inventory (what ``fafnir indicators sync`` would do);
* the open ``indicator_*`` flags, and those raised since the load began;
* dorq's shadow run on the indicators, compared with the SQL checks: its findings
  gate nothing (ADR 0013), so they are only ever set beside the SQL flags.

Lines in the text form that start "!!" are problems, as in ``fafnir factor
status``. Alerting goes through this report and the DQ queue; there is no other
channel (ADR 0035 §3).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Optional

from fafnir.db.connection import Database

#: The loader's nightly endpoint (fafnir.ingest.indicators.ENDPOINT); a backfill's
#: is its own and is not a night.
LOAD_SOURCE = "dismal"
LOAD_ENDPOINT = "indicators"
#: The checks a dorq DQ108 finding is compared with.
DORQ_BOUNDS = "dorq_out_of_bounds"
#: At most this many findings are listed by name in the text form.
LIST_LIMIT = 12


def last_load(db: Database, night: Optional[dt.date] = None) -> Optional[dict]:
    """The latest nightly indicator load, or the latest whose load date
    (``params.seen_on``) is ``night``; None when there is none."""
    return db.fetchone(
        """
        SELECT ingestion_run_id, status, started_at, finished_at, rows_inserted,
               rows_quarantined, symbols_requested, error_message, params
          FROM ops.ingestion_run
         WHERE source = %s AND endpoint = %s
           AND (%s::date IS NULL OR params->>'seen_on' = %s::date::text)
         ORDER BY started_at DESC, ingestion_run_id DESC
         LIMIT 1
        """,
        (LOAD_SOURCE, LOAD_ENDPOINT, night, night),
    )


def new_vintages(db: Database, run_id: int) -> list[dict]:
    """The vintages a load stored, per series: how many, and the latest
    ``realtime_start`` among them."""
    return db.fetchall(
        """
        SELECT s.code, count(*) AS rows, max(v.realtime_start) AS latest_realtime_start
          FROM core.indicator_vintage v
          JOIN core.indicator_series s USING (indicator_id)
         WHERE v.ingestion_run_id = %s
         GROUP BY s.code
         ORDER BY s.code COLLATE "C"
        """,
        (run_id,),
    )


def expected_releases(db: Database, night: dt.date) -> list[dict]:
    """The releases on ``night`` the calendar expected a series to publish on,
    by ``indicator_release_missed``'s own rule
    (:func:`fafnir.dq.checks.indicator_expected_releases`), and whether each
    brought the series a new vintage. A monthly series in a daily release is
    listed on the night its month was due, not every night."""
    from fafnir.dq.checks import indicator_expected_releases

    return db.fetchall(
        f"""
        SELECT code, source_release_id AS release, release_date, lag_spread,
               brought AS new_vintage
          FROM ({indicator_expected_releases(judged=False)}) e
         WHERE release_date = %s
         ORDER BY code COLLATE "C"
        """,
        (night + dt.timedelta(days=1), night),
    )


def open_flags(db: Database, since: Optional[dt.datetime]) -> list[dict]:
    """The open ``indicator_*`` flags per check and severity, with how many were
    raised at or after ``since`` (the load's start)."""
    return db.fetchall(
        """
        SELECT check_name, severity, count(*) AS open,
               count(*) FILTER (WHERE %s::timestamptz IS NOT NULL
                                  AND detected_at >= %s::timestamptz) AS new
          FROM ops.data_quality_flag
         WHERE check_name LIKE 'indicator\\_%%' AND resolved_at IS NULL
         GROUP BY check_name, severity
         ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,
                  check_name COLLATE "C"
        """,
        (since, since),
    )


def flag_keys(db: Database, check: str, since: Optional[dt.datetime] = None) -> list:
    """The record keys and details of the open flags of one check (raised at or
    after ``since``, when given), in a stable order."""
    return db.fetchall(
        """
        SELECT record_key, detail, severity, detected_at
          FROM ops.data_quality_flag
         WHERE check_name = %s AND resolved_at IS NULL
           AND (%s::timestamptz IS NULL OR detected_at >= %s::timestamptz)
         ORDER BY record_key::text COLLATE "C"
        """,
        (check, since, since),
    )


def sql_bounds_on_latest(db: Database, codes: list[str]) -> set[tuple[str, str]]:
    """The open ``indicator_out_of_range`` flags on the latest vintage of their
    observation, for these series: what dorq's DQ108 judges too."""
    rows = db.fetchall(
        """
        SELECT f.record_key->>'series_code' AS code,
               f.record_key->>'obs_date' AS obs_date
          FROM ops.data_quality_flag f
          JOIN core.indicator_series s ON s.code = f.record_key->>'series_code'
         WHERE f.check_name = 'indicator_out_of_range' AND f.resolved_at IS NULL
           AND s.code = ANY(%s)
           AND (f.record_key->>'realtime_start')::date = (
                SELECT max(v.realtime_start) FROM core.indicator_vintage v
                 WHERE v.indicator_id = s.indicator_id
                   AND v.vintage_source <> 'derived'
                   AND v.obs_date = (f.record_key->>'obs_date')::date)
        """,
        (codes,),
    )
    return {(r["code"], r["obs_date"]) for r in rows}


def dorq_section(db: Database, shadow_file: Optional[Path]) -> Optional[dict]:
    """dorq's newest indicator shadow run beside the SQL checks: its findings by
    check, and its out-of-bounds findings matched with the SQL check's flags on
    the latest vintages of the series it judged."""
    from fafnir.dq import dorq_indicators

    if shadow_file is None:
        return None
    meta = dorq_indicators.read_meta(shadow_file) or {}
    records = [
        json.loads(line)
        for line in shadow_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    judged = list(meta.get("series") or [])
    findings = sorted(
        (
            {
                "series_code": str(r["security_id"]),
                "date": (r.get("record_key") or {}).get("trade_date"),
                "check_name": r["check_name"],
                "severity": r["severity"],
                "message": (r.get("detail") or {}).get("message"),
            }
            for r in records
        ),
        key=lambda f: (f["series_code"], f["date"] or "", f["check_name"]),
    )
    dorq_bounds = {
        (f["series_code"], f["date"])
        for f in findings
        if f["check_name"] == DORQ_BOUNDS
    }
    sql_bounds = sql_bounds_on_latest(db, judged) if judged else set()
    by_check: dict[str, int] = {}
    for f in findings:
        by_check[f["check_name"]] = by_check.get(f["check_name"], 0) + 1
    return {
        "file": str(shadow_file),
        "as_of": meta.get("as_of") or shadow_file.name[:10],
        "dorq_version": meta.get("dorq_version"),
        "dorq_config_hash": meta.get("dorq_config_hash"),
        "series": judged,
        "by_check": dict(sorted(by_check.items())),
        "findings": findings,
        "bounds": {
            "both": sorted(dorq_bounds & sql_bounds),
            "dorq_only": sorted(dorq_bounds - sql_bounds),
            "sql_only": sorted(sql_bounds - dorq_bounds),
        },
    }


def build(
    db: Database,
    *,
    shadow_file: Optional[Path] = None,
    night: Optional[dt.date] = None,
    registry: Optional[dict] = None,
) -> dict:
    """The section as one object. ``shadow_file`` is dorq's newest indicator
    shadow file (None: none); ``registry`` is the registry against the inventory
    (``in_sync``, ``changes``), when the caller could read the inventory."""
    load = last_load(db, night)
    out: dict[str, Any] = {
        "registered": int(db.fetchval("SELECT count(*) FROM core.indicator_series")),
        "night": None,
        "load": None,
        "new_vintages": [],
        "expected": [],
        "quarantined": [],
        "metadata_drift": [],
        "registry": registry,
        "flags": [],
        "dorq": None,
        "problems": [],
    }
    since = None
    problems = out["problems"]
    if load is not None:
        params = load["params"] or {}
        results = params.get("results") or []
        night = night or dt.date.fromisoformat(params["seen_on"])
        since = load["started_at"]
        out["load"] = {
            "run_id": load["ingestion_run_id"],
            "status": load["status"],
            "started_at": load["started_at"],
            "finished_at": load["finished_at"],
            "seen_on": params.get("seen_on"),
            "requested": params.get("series") or [],
            "loaded": [
                r["code"]
                for r in results
                if not r.get("error") and not r.get("skipped")
            ],
            "failed": [
                {"code": r["code"], "error": r["error"]}
                for r in results
                if r.get("error")
            ],
            "skipped": [
                {"code": r["code"], "skipped": r["skipped"]}
                for r in results
                if r.get("skipped")
            ],
            "rows_inserted": load["rows_inserted"],
            "rows_quarantined": load["rows_quarantined"],
            "error_message": load["error_message"],
        }
        out["new_vintages"] = new_vintages(db, load["ingestion_run_id"])
        if load["status"] != "success":
            problems.append(
                f"the indicator load (run {load['ingestion_run_id']}) ended "
                f"{load['status']}"
            )
        for f in out["load"]["failed"]:
            problems.append(f"{f['code']} did not load: {f['error']}")
    out["night"] = night
    if night is not None:
        out["expected"] = expected_releases(db, night)
        for e in out["expected"]:
            # A series whose release lags vary may still come; the check judges
            # it that many nights later (indicator_release_missed).
            if not e["new_vintage"] and not e["lag_spread"]:
                problems.append(
                    f"{e['code']}: release {e['release']} of {e['release_date']} "
                    "brought no new vintage"
                )
    out["quarantined"] = [
        {**r["record_key"], "new": since is not None and r["detected_at"] >= since}
        for r in flag_keys(db, "indicator_rejected")
    ]
    new_rejected = [q for q in out["quarantined"] if q["new"]]
    if new_rejected:
        problems.append(
            f"{len(new_rejected)} value(s) quarantined tonight (indicator_rejected)"
        )
    out["metadata_drift"] = [
        {**r["record_key"], "refused": (r["detail"] or {}).get("refused")}
        for r in flag_keys(db, "indicator_metadata_drift")
    ]
    for d in out["metadata_drift"]:
        problems.append(
            f"{d['series_code']}: the source's {d.get('field')} differs from the "
            "registry's (indicator_metadata_drift)"
            + (", so it was not loaded" if d.get("refused") else "")
        )
    # Before the first sync the registry is empty and every inventory line is a
    # change to make: the operator's step, not a fault (doc/operations.md).
    if out["registered"] and registry is not None and not registry.get("in_sync"):
        problems.append(
            "the registry is not in sync with the inventory "
            f"({registry.get('changes', 0)} change(s) `fafnir indicators sync` "
            "would make)"
        )
    out["flags"] = open_flags(db, since)
    for f in out["flags"]:
        if f["severity"] == "error" and f["check_name"] not in (
            "indicator_rejected",
            "indicator_metadata_drift",
        ):
            problems.append(f"{f['open']} open {f['check_name']} flag(s) at error")
    out["dorq"] = dorq_section(db, shadow_file)
    return out


def jsonable(value: Any) -> Any:
    """The section as JSON holds it: dates as ISO text, sets as sorted lists."""
    from fafnir.indicators.registry import jsonable as reg_jsonable

    if isinstance(value, (set, frozenset)):
        return sorted(jsonable(v) for v in value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return reg_jsonable(value)


def _names(items: list, limit: int = LIST_LIMIT) -> str:
    shown = ", ".join(str(i) for i in items[:limit])
    more = len(items) - limit
    return shown + (f" and {more} more" if more > 0 else "")


def render(section: dict) -> list[str]:
    """The section as the lines ``fafnir indicators report`` prints."""
    lines: list[str] = []
    if not section["registered"]:
        lines.append("Registry                : empty (no indicator series registered)")
    load = section["load"]
    if load is None:
        lines.append("Last indicator load     : none on record")
    else:
        lines.append(
            f"Last indicator load     : run {load['run_id']} for {load['seen_on']}, "
            f"{load['status']}; {len(load['loaded'])} of {len(load['requested'])} "
            f"series loaded, {load['rows_inserted']} new vintage row(s), "
            f"{load['rows_quarantined']} quarantined"
        )
        if load["failed"]:
            lines.append(
                "  failed                : "
                + _names([f["code"] for f in load["failed"]])
            )
        if load["skipped"]:
            lines.append(
                "  skipped               : "
                + _names([f"{s['code']} ({s['skipped']})" for s in load["skipped"]])
            )
    if section["new_vintages"]:
        lines.append(
            "New vintages            : "
            + _names(
                [
                    f"{v['code']} {v['rows']} (to {v['latest_realtime_start']})"
                    for v in section["new_vintages"]
                ]
            )
        )
    elif load is not None:
        lines.append("New vintages            : none")
    if section["night"] is not None:
        expected = section["expected"]
        if expected:
            lines.append(
                f"Releases {section['night']}  : "
                + _names(
                    [
                        f"{e['code']} ({e['release']}) "
                        + (
                            "new vintage"
                            if e["new_vintage"]
                            else (
                                f"none yet (its lags vary by {e['lag_spread']} days)"
                                if e["lag_spread"]
                                else "NO new vintage"
                            )
                        )
                        for e in expected
                    ]
                )
            )
        else:
            lines.append(f"Releases {section['night']}  : none expected")
    quarantined = section["quarantined"]
    lines.append(
        f"Quarantined (open)      : {len(quarantined)}"
        + (
            f", {sum(1 for q in quarantined if q['new'])} new tonight"
            if quarantined
            else ""
        )
    )
    drift = section["metadata_drift"]
    registry = section["registry"]
    lines.append(
        "Registry drift          : "
        + (
            _names([f"{d['series_code']} {d.get('field')}" for d in drift])
            if drift
            else "no metadata drift open"
        )
        + (
            ""
            if registry is None
            else (
                "; in sync with the inventory"
                if registry.get("in_sync")
                else f"; {registry.get('changes', 0)} inventory change(s) to sync"
            )
        )
    )
    flags = section["flags"]
    lines.append(
        "Open indicator flags    : "
        + (
            ", ".join(
                f"{f['check_name']} {f['severity']} {f['open']}"
                + (f" ({f['new']} new)" if f["new"] else "")
                for f in flags
            )
            if flags
            else "none"
        )
    )
    dorq = section["dorq"]
    if dorq is None:
        lines.append("dorq shadow (indicators): no shadow run on file")
    else:
        by_check = ", ".join(f"{k} {v}" for k, v in dorq["by_check"].items())
        lines.append(
            f"dorq shadow (indicators): {dorq['as_of']}, dorq "
            f"{dorq['dorq_version'] or '?'}, {len(dorq['series'])} series judged; "
            + (by_check or "no findings")
        )
        b = dorq["bounds"]
        lines.append(
            "  bounds vs SQL         : "
            f"both {len(b['both'])}, dorq only {len(b['dorq_only'])}, "
            f"SQL only {len(b['sql_only'])} (DQ108 against indicator_out_of_range on "
            "the latest vintages; shadow, gates nothing)"
        )
        if dorq["findings"]:
            lines.append(
                "  findings              : "
                + _names(
                    [
                        f"{f['series_code']} {f['date']} {f['check_name']}"
                        for f in dorq["findings"]
                    ]
                )
            )
    for p in section["problems"]:
        lines.append(f"!! {p}")
    return lines
