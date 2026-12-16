#!/usr/bin/env python3
"""Time the composites (EI-13, #347) on a SYNTHETIC history at the real scale.

Not part of CI. The estimate in the pull request that built the composites, and
in doc/operations.md, was measured with this: the inventory's members and inputs,
registered in an EMPTY scratch database, with invented values on the shape of the
full core load (#344):

* every monthly series from its first observation (about 1960), back history in
  a first vintage dated by its lag rule, then a release a month revising the
  three months before it and, each February, the five years before it;
* UMCSENT quarterly before 1978; ICSA weekly, revised the week after and each
  April for five years; DFF daily; DGS10 daily, in core.economic_observation;
* NFCI weekly from 1971, every release since 2011-05 restating 45% of its
  history (its ALFRED vintages are whole-history re-estimates: about 943k rows);
* the core's other fetched series, which no composite reads, for the table's size.

Then, each a separate process with its time and peak memory (its maximum
resident set): the first ``composite update`` (the whole history), ``composite
rebuild --verify``, one night's new releases and the ``update`` that follows.

    python scripts/measure_composites.py --dsn "host=... dbname=scratch ..."

It refuses a database whose indicator registry is not empty: it writes invented
rows, and never into a warehouse. Every value it writes is SYNTHETIC.
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import io
import json
import os
import random
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
D = Decimal

#: First observation of each stored series (roughly the source's; invented values).
STARTS = {
    "ACOGNO": 1992, "ISRATIO": 1992, "CMRMTSPL": 1967, "NOCDFSA066MSFRBPHI": 1968,
    "CFNAIMA3": 1967, "USPHCI": 1979, "UEMPMEAN": 1960, "UMCSENT": 1960,
}
#: Its first ALFRED vintage: everything before is back history, dated by the rule.
FIRST_VINTAGE = {"NFCI": dt.date(2011, 5, 25), "ICSA": dt.date(2009, 6, 4),
                 "DFF": dt.date(2000, 1, 4)}
END = dt.date(2026, 12, 4)


def month_end(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def add_months(d: dt.date, n: int) -> dt.date:
    m = d.year * 12 + d.month - 1 + n
    return dt.date(m // 12, m % 12 + 1, 1)


class Writer:
    """Vintages buffered per series and copied in."""

    def __init__(self, conn, run_id):
        self.conn, self.run_id, self.rows = conn, run_id, 0

    def series(self, sid: int, landing: int, rows: dict) -> None:
        buf = io.StringIO()
        for (obs, rs), (period_end, value, source, avail) in rows.items():
            buf.write(f"{sid}\t{obs}\t{period_end}\t{rs}\t{value}\t{value}\t{source}\t"
                      f"{avail}\t{landing}\t{self.run_id}\n")
        with self.conn.cursor() as cur:
            with cur.copy(
                "COPY core.indicator_vintage (indicator_id, obs_date, period_end, "
                "realtime_start, value_text, value, vintage_source, available_on, "
                "landing_id, ingestion_run_id) FROM STDIN"
            ) as copy:
                copy.write(buf.getvalue())
        self.rows += len(rows)


def text(v: Decimal, places: int) -> str:
    return str(v.quantize(D(1).scaleb(-places)))


def monthly(code, rng, first_vintage, lag, quarterly_before=None, start_year=1960):
    out = {}
    level = D(rng.randint(50, 200))
    history: dict[dt.date, Decimal] = {}
    obs = dt.date(start_year, 1, 1)
    while month_end(obs) + dt.timedelta(days=lag) < END:
        level = max(D("0.5"), level * (1 + D(rng.randint(-20, 22)) / 1000))
        if quarterly_before is None or obs.year >= quarterly_before or obs.month in (2, 5, 8, 11):
            history[obs] = level
        obs = add_months(obs, 1)
    for o, v in history.items():
        avail = month_end(o) + dt.timedelta(days=lag)
        if avail < first_vintage:
            out[(o, first_vintage)] = (month_end(o), text(v, 3), "lag_rule", avail)
        else:
            out[(o, avail)] = (month_end(o), text(v, 3), "alfred", avail)
            for back in (1, 2, 3):
                p = add_months(o, -back)
                if p in history:
                    out[(p, avail)] = (month_end(p), text(history[p] * (1 + D(rng.randint(-5, 5)) / 1000), 3), "alfred", avail)
            if avail.month == 2:
                for back in range(4, 61):
                    p = add_months(o, -back)
                    if p in history:
                        out[(p, avail)] = (month_end(p), text(history[p] * (1 + D(rng.randint(-9, 9)) / 1000), 3), "alfred", avail)
    return out


def weekly(rng, start, first_vintage, lag, restate_share=0.0, revise_years=5, places=3):
    out = {}
    history: dict[dt.date, Decimal] = {}
    level = D(rng.randint(200, 400)) if restate_share == 0 else D(0)
    obs = start
    while obs + dt.timedelta(days=6 + lag) < END:
        if restate_share:
            level = max(D(-3), min(D(8), level + D(rng.randint(-60, 60)) / 1000))
        else:
            level = max(D(150), level * (1 + D(rng.randint(-40, 40)) / 1000))
        history[obs] = level
        obs += dt.timedelta(days=7)
    keys = sorted(history)
    for i, o in enumerate(keys):
        avail = o + dt.timedelta(days=6 + lag)
        if avail < first_vintage:
            out[(o, first_vintage)] = (o + dt.timedelta(days=6), text(history[o], places), "lag_rule", avail)
            continue
        out[(o, avail)] = (o + dt.timedelta(days=6), text(history[o], places), "alfred", avail)
        if restate_share:
            for p in keys[:i]:
                if rng.random() < restate_share:
                    out[(p, avail)] = (p + dt.timedelta(days=6), text(history[p] + D(rng.randint(-20, 20)) / 1000, places), "alfred", avail)
        else:
            if i:
                p = keys[i - 1]
                out[(p, avail)] = (p + dt.timedelta(days=6), text(history[p] * (1 + D(rng.randint(-3, 3)) / 1000), places), "alfred", avail)
            if avail.month == 4 and avail.day <= 7:
                for p in keys[max(0, i - 52 * revise_years):i - 1]:
                    out[(p, avail)] = (p + dt.timedelta(days=6), text(history[p] * (1 + D(rng.randint(-9, 9)) / 1000), places), "alfred", avail)
    return out


def daily(rng, start, first_vintage):
    out = {}
    level = D("2.5")
    obs = start
    while obs < END:
        level = max(D("0.05"), level + D(rng.randint(-5, 5)) / 100)
        avail = obs + dt.timedelta(days=1)
        source, rs = ("lag_rule", first_vintage) if avail < first_vintage else ("alfred", avail)
        out[(obs, rs)] = (obs, text(level, 2), source, avail)
        if source == "alfred" and rng.random() < 0.01:
            later = avail + dt.timedelta(days=rng.randint(2, 20))
            out[(obs, later)] = (obs, text(level + D("0.01"), 2), "alfred", later)
        obs += dt.timedelta(days=1)
    return out


def register(conn, inventory) -> dict[str, int]:
    """The inventory's core series, registered as sync would (members' composite
    fields included); the composites with no bounds (they have none yet)."""
    run = conn.execute(
        "INSERT INTO ops.ingestion_run (source, endpoint, status) VALUES "
        "('fred', 'indicators', 'success') RETURNING ingestion_run_id").fetchone()[0]
    ids = {}
    for s in inventory.series.values():
        if s.tier != "core" or s.code in ("USREC", "USRECM"):
            continue
        sid = conn.execute(
            "INSERT INTO core.indicator_series (code, source, source_code, title, units, "
            "frequency, geography, tier, licence, lag_rule_days, bound_low, bound_high, "
            "derivation, derivation_version, inputs, composite_of, base_year, "
            "min_member_share, composite, composite_basis, composite_change, sign) "
            "VALUES (%s, %s, %s, 'Synthetic', %s, %s, 'US', 'core', %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING indicator_id",
            (s.code, s.source, s.source_code, s.units, s.frequency, s.licence,
             s.lag_rule_days, None if s.composite_of else D("-1e9"),
             None if s.composite_of else D("1e9"), s.derivation,
             1 if s.derivation and not s.composite_of else None,
             list(s.inputs) if s.inputs else None, s.composite_of,
             s.base_year, s.min_member_share, s.composite, s.composite_basis,
             s.composite_change, s.sign)).fetchone()[0]
        event = conn.execute(
            "INSERT INTO core.indicator_event (actor, command, action, code, indicator_id, "
            "change, reason, pull_request, inventory_commit) VALUES ('scale-test', 'sync', "
            "'add', %s, %s, '{}', 'synthetic scale test', 1, %s) RETURNING event_id",
            (s.code, sid, "0" * 40)).fetchone()[0]
        conn.execute(
            "INSERT INTO core.indicator_lifecycle (indicator_id, state, effective_from, "
            "event_id) VALUES (%s, 'active', '-infinity', %s)", (sid, event))
        if not s.composite_of:
            conn.execute(
                "INSERT INTO core.indicator_classification (indicator_id, basis, panel, "
                "source, is_record_of_use, effective_from, event_id) VALUES (%s, "
                "'canonical', %s, 'synthetic', true, '-infinity', %s)",
                (sid, s.panel or "none", event))
        ids[s.code] = sid
    return run, ids


def generate(conn, inventory, seed: int) -> dict:
    rng = random.Random(seed)
    run, ids = register(conn, inventory)
    writer = Writer(conn, run)
    sizes = {}
    for code, sid in sorted(ids.items()):
        s = inventory.series[code]
        if s.source == "derived":
            continue
        landing = conn.execute(
            "INSERT INTO landing.economic_payload (source, contract, contract_version, "
            "dismal_version, indicator_id, subject, payload, payload_sha256, bytes, "
            "ingestion_run_id) VALUES ('fred', 'dismal.fred.vintages', 1, '0.2.1', %s, "
            "%s, '{}', %s, 2, %s) RETURNING landing_id",
            (sid, code, f"{sid:064x}", run)).fetchone()[0]
        lag = s.lag_rule_days or 30
        if code == "NFCI":
            rows = weekly(rng, dt.date(1971, 1, 8), FIRST_VINTAGE[code], 4, restate_share=0.45)
        elif code == "ICSA":
            rows = weekly(rng, dt.date(1967, 1, 7), FIRST_VINTAGE[code], 5)
        elif code == "DFF":
            rows = daily(rng, dt.date(1954, 7, 1), FIRST_VINTAGE[code])
        elif s.frequency == "Q":
            rows = {k: v for k, v in monthly(code, rng, dt.date(1997, 1, 15), 60).items()
                    if k[0].month in (1, 4, 7, 10)}
        else:
            rows = monthly(code, rng, dt.date(1997, 1, 15) + dt.timedelta(days=sid % 400),
                           lag, quarterly_before=1978 if code == "UMCSENT" else None,
                           start_year=STARTS.get(code, 1960))
        writer.series(sid, landing, rows)
        sizes[code] = len(rows)
        conn.commit()
    # DGS10, a Treasury input of T10YFF, in core.economic_observation.
    buf, obs = io.StringIO(), dt.date(1962, 1, 2)
    level, n = D("4.06"), 0
    while obs < END:
        if obs.weekday() < 5:
            level = max(D("0.5"), level + D(rng.randint(-6, 6)) / 100)
            buf.write(f"{obs}\t{obs + dt.timedelta(days=1)}\t{level}\t{run}\n")
            n += 1
        obs += dt.timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE t (obs date, vd date, v numeric, run bigint)")
        with cur.copy("COPY t FROM STDIN") as copy:
            copy.write(buf.getvalue())
        cur.execute(
            "INSERT INTO core.economic_observation (series_id, obs_date, vintage_date, "
            "vintage_source, value, source, ingestion_run_id, loaded_at) SELECT "
            "s.series_id, t.obs, t.vd, 'observed', t.v, 'fred', t.run, "
            "'2026-12-01 00:00+00' FROM t, core.economic_series s "
            "WHERE s.series_code = 'DGS10'")
    conn.commit()
    sizes["DGS10 (treasury)"] = n
    return {"vintages": writer.rows, "per_series": sizes}


def night(conn, inventory, seed: int) -> int:
    """One night's releases after END: NFCI restating 45%, a week of ICSA, a day
    of DFF and a month of PAYEMS (invented)."""
    rng = random.Random(seed + 1)
    when = END + dt.timedelta(days=5)
    n = 0
    with conn.cursor() as cur:
        for code, share in (("NFCI", 0.45), ("ICSA", 0.0), ("DFF", 0.0), ("PAYEMS", 0.0)):
            cur.execute(
                "SELECT DISTINCT ON (obs_date) obs_date, period_end, value, landing_id, "
                "ingestion_run_id, indicator_id FROM core.indicator_vintage v JOIN "
                "core.indicator_series s USING (indicator_id) WHERE s.code = %s "
                "ORDER BY obs_date DESC, available_on DESC, realtime_start DESC", (code,))
            rows = cur.fetchall()
            pick = rows[:1] if not share else [r for r in rows if rng.random() < share]
            for obs, pe, value, landing, run, sid in pick:
                v = value + D(rng.randint(-20, 20)) / 1000
                cur.execute(
                    "INSERT INTO core.indicator_vintage (indicator_id, obs_date, "
                    "period_end, realtime_start, value_text, value, vintage_source, "
                    "available_on, landing_id, ingestion_run_id) VALUES (%s, %s, %s, %s, "
                    "%s, %s, 'alfred', %s, %s, %s)",
                    (sid, obs, pe, when, str(v), v, when, landing, run))
                n += 1
    conn.commit()
    return n


#: Run by a small interpreter between this script and the command. A child's
#: ru_maxrss starts at its parent's resident set when it forks (and survives the
#: exec), and this script holds the generated history: measured directly, every
#: command reported this script's ~480 MB. The small parent's own children report
#: the command's peak alone. It writes that peak, in KiB, to the file named last.
_PEAK = (
    "import resource, subprocess, sys\n"
    "code = subprocess.call(sys.argv[1:-1])\n"
    "with open(sys.argv[-1], 'w') as f:\n"
    "    f.write(str(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss))\n"
    "sys.exit(code)\n"
)


def timed(dsn: str, *args: str) -> dict:
    """One fafnir command in its own process: wall time and that process's peak
    resident set (see ``_PEAK``)."""
    import tempfile

    env = dict(os.environ, FAFNIR_DSN=dsn)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, \
            tempfile.NamedTemporaryFile("r") as peak:
        started = time.perf_counter()
        status = subprocess.call(
            [sys.executable, "-I", "-c", _PEAK, sys.executable, "-m", "fafnir.cli",
             *args, peak.name],
            stdout=out, stderr=err, env=env)
        elapsed = time.perf_counter() - started
        out.seek(0)
        err.seek(0)
        text_out, text_err = out.read(), err.read()
        peak_kib = int(peak.read() or 0)
    result = {"command": " ".join(args), "seconds": round(elapsed, 1),
              "peak_rss_mb": round(peak_kib / 1024), "exit": status}
    try:
        result["output"] = json.loads(text_out)
    except ValueError:
        result["output"] = (text_out + text_err).decode()[-2000:]
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", required=True, help="An EMPTY scratch database at 0062.")
    ap.add_argument("--seed", type=int, default=347)
    args = ap.parse_args()
    from fafnir.indicators import inventory as inv

    inventory = inv.load(ROOT / "doc" / "indicators" / "inventory.toml")
    with psycopg.connect(args.dsn) as conn:
        if conn.execute("SELECT count(*) FROM core.indicator_series").fetchone()[0]:
            sys.exit("refused: the indicator registry is not empty; this writes "
                     "invented rows, and only into an empty scratch database")
        started = time.perf_counter()
        made = generate(conn, inventory, args.seed)
        made["seconds"] = round(time.perf_counter() - started, 1)
        print(json.dumps({"generated": made}, indent=2), flush=True)
        steps = [timed(args.dsn, "indicators", "composite", "update", "--format", "json")]
        print(json.dumps(steps[-1], indent=2), flush=True)
        steps.append(timed(args.dsn, "indicators", "composite", "rebuild", "--verify",
                           "--format", "json"))
        print(json.dumps(steps[-1], indent=2), flush=True)
        released = night(conn, inventory, args.seed)
        print(json.dumps({"night_vintages": released}), flush=True)
        steps.append(timed(args.dsn, "indicators", "composite", "update", "--format", "json"))
        print(json.dumps(steps[-1], indent=2), flush=True)
        stored = conn.execute(
            "SELECT count(*), pg_size_pretty(pg_total_relation_size("
            "'core.indicator_composite_read') + pg_total_relation_size("
            "'core.indicator_composite_value') + pg_total_relation_size("
            "'core.indicator_composite_computation')) FROM "
            "core.indicator_composite_value").fetchone()
        print(json.dumps({"composite_rows": stored[0], "lineage_tables": stored[1]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
