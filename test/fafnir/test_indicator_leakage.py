"""fafnir's leakage test (ADR 0032 §5; the indicators test strategy, Reads; #339).

Every vintage with ``available_on >= T`` is changed, or deleted, and every read as
of T must be byte-identical. The warehouse is built three times: the past alone
(the future deleted), and the past with each of two different futures. A future
holds what a later load brings: revisions of past observations, new observations,
withdrawals, lag_rule back history, Treasury revisions and new rates, and NBER
turns announced on or after T, or stated to be known from a date on or after T
(migration 0060). Each lands on T itself as well as after it, since
the session rule makes T's own date the boundary.

The reads covered, each strict and dated where it has the mode:

* ``mart.fn_indicator_as_of`` (native values, with every lineage column);
* ``mart.fn_indicator_transform`` on the native, session and month-end grids,
  with every transform;
* derived spreads (Treasury legs, an indicator leg) and a ratio, through both;
* the recession labels, dated by the NBER announcements and by stated turns;
* ``mart.fn_indicator_vintages`` and ``mart.fn_indicator_panel_members``;
* ``duk.datasource.macro.panel_indicators`` and ``panel_indicator_vintages``: the
  table, and the lineage block's ``inputs``, ``flags`` and arguments.

A new read path joins this test in the same commit (EI-R3). Composites (EI-13) and
the regime read (EI-14) join it when they are built. Every row is SYNTHETIC.
"""

from __future__ import annotations

import datetime as dt
from test.fafnir.indicator_reads_fixture import Rows, empty

import psycopg
import pytest

from duk.datasource import macro

pytestmark = pytest.mark.integration

T = "2024-03-15"
CODES = ["FFS", "RAT", "SPRD", "SYNA", "SYNFF", "SYNL", "SYNP", "SYNW", "USREC"]
#: The grids end on T; they start early enough to cross a month-end and a year.
START, END = "2024-01-02", T
GRIDS = ("native", "session", "month_end")
TRANSFORMS = ("level", "diff", "pct", "log_diff", "yoy")


def _past(rows: Rows) -> None:
    """Everything known before T (and one lag_rule row whose realtime_start is
    after T, which strict excludes as of T)."""
    rows.series("SYNA")
    rows.series("SYNP", units="Percent", panel="coincident")
    rows.series("SYNW", frequency="W", units="Number")
    rows.series("SYNL", panel="lagging")
    rows.series("SYNFF", frequency="D", units="Percent", panel="none")
    rows.series("SYNCR", units="Bil. of $", panel="none")
    rows.series("SYNPI", units="Bil. of $", panel="none")
    rows.series("USREC", panel="label", units="+1 or 0")
    rows.series(
        "SPRD",
        frequency="D",
        units="pct_points",
        derivation="DGS10 - DGS3MO",
        inputs=["treasury:DGS10", "treasury:DGS3MO"],
    )
    rows.series(
        "FFS",
        frequency="D",
        units="pct_points",
        derivation="DGS10 - SYNFF",
        inputs=["treasury:DGS10", "indicator:SYNFF"],
    )
    rows.series(
        "RAT",
        units="ratio",
        panel="lagging",
        derivation="SYNCR / SYNPI",
        inputs=["indicator:SYNCR", "indicator:SYNPI"],
    )

    for n, month in enumerate(_months("2022-12-01", "2024-01-01")):
        first = _plus(month, 33)
        rows.vintage("SYNA", month, first, f"{100 + n}.{n % 7}")
        rows.vintage("SYNA", month, _plus(first, 31), f"{100 + n}.{n % 5}5")
        rows.vintage("SYNP", month, first, f"{3 + n % 4}.{n % 9}")
        rows.vintage("SYNCR", month, _plus(first, 3), f"{500 + 7 * n}")
        rows.vintage("SYNPI", month, _plus(first, 10), f"{2000 + 11 * n}")
    rows.vintage("SYNA", "2024-02-01", "2024-03-08", "113.3")
    rows.vintage("SYNPI", "2023-11-01", "2024-02-29", "2222")
    # SYNL: back history from a first vintage after T, and genuine vintages.
    for month in _months("2023-01-01", "2023-10-01"):
        rows.vintage(
            "SYNL",
            month,
            "2024-06-03",
            "4" + month[5:7],
            source="lag_rule",
            available_on=_plus(month, 70),
        )
    rows.vintage("SYNL", "2023-11-01", "2024-01-05", "50")
    rows.vintage("SYNL", "2023-12-01", "2024-02-02", ".")
    for week in _days("2022-12-03", "2024-03-09", 7):
        rows.vintage("SYNW", week, _plus(week, 5), f"{200 + int(week[8:10])}")
    # The daily rows stop where their vintage would reach T: the past is
    # strictly before it.
    for day in _days("2023-12-01", "2024-03-13", 1):
        rows.vintage("SYNFF", day, _plus(day, 1), f"5.{30 + int(day[8:10]) % 5}")
    for day in _days("2023-12-01", "2024-03-13", 1):
        if dt.date.fromisoformat(day).weekday() < 5:
            rows.treasury("DGS10", day, _plus(day, 1), f"4.{10 + int(day[8:10])}")
            if _plus(day, 2) < T:
                rows.treasury(
                    "DGS3MO", day, _plus(day, 2), f"5.{40 + int(day[8:10]) % 9}"
                )
    rows.treasury("DGS10", "2024-01-03", "2024-02-01", "4.99")
    # USREC: back history dated by the lag rule, a vintage after, and the turns.
    for month in _months("2021-01-01", "2024-01-01"):
        value = "1" if "2022-06-01" <= month <= "2023-02-01" else "0"
        rows.vintage(
            "USREC",
            month,
            "2024-09-01",
            value,
            source="lag_rule",
            available_on=_plus(month, 45),
        )
    rows.turn("2021-03-01", "trough", "2021-10-04")
    rows.turn("2022-05-01", "peak", "2022-12-12")
    rows.turn("2023-02-01", "trough", "2024-01-08")
    # A stated turn (migration 0060) known before T: it decides 2021-01 and
    # 2021-02, which precede every announced turn.
    rows.turn("2020-06-01", "peak", "2024-02-01", "stated")


def _future(rows: Rows, variant: int) -> None:
    """What a later load brings: every row has available_on >= T, and the two
    variants differ in every value and in which rows exist."""
    on = [T, "2024-03-18", "2024-04-30"]
    for n, month in enumerate(_months("2023-01-01", "2024-01-01")):
        when = on[(n + variant) % 3]
        rows.vintage("SYNA", month, when, "." if n % 4 == variant else f"9{n}{variant}")
        rows.vintage("SYNP", month, when, f"{variant}.{n}")
        rows.vintage("SYNPI", month, when, f"{3000 + n + variant}")
        rows.vintage("USREC", month, when, str((n + variant) % 2))
    for month in ("2024-02-01", "2024-03-01"):
        rows.vintage("SYNP", month, on[variant], f"7.{variant}")
        rows.vintage("SYNCR", month, on[variant + 1], f"{600 + variant}")
        rows.vintage("SYNPI", month, on[variant], f"{2600 + variant}")
        rows.vintage(
            "SYNL",
            month,
            "2024-09-30",
            f"6{variant}",
            source="lag_rule",
            available_on=on[variant],
        )
    for day in _days(T, "2024-04-05", 1):
        rows.vintage("SYNFF", day, day, f"{6 + variant}.1")
    rows.vintage("SYNFF", "2024-03-14", T, f"{9 - variant}.9")
    for week in _days("2024-03-16", "2024-04-06", 7):
        rows.vintage("SYNW", week, _plus(week, 2 + variant), "777")
    rows.vintage("SYNW", "2024-03-09", T, f"{300 + variant}")
    for day in _days("2024-02-01", "2024-03-14", 1):
        if dt.date.fromisoformat(day).weekday() < 5:
            rows.treasury("DGS10", day, on[variant], f"{3 + variant}.01")
    for day in _days(T, "2024-04-05", 1):
        rows.treasury("DGS3MO", day, day, f"{4 + variant}.5")
        rows.treasury("DGS10", day, _plus(day, variant), "4.4")
    rows.turn("2024-01-01", "peak", on[variant])
    if variant:
        rows.turn("2024-02-01", "trough", "2024-04-01")
    # Stated turns whose stated date lands on T and after it: either, read too
    # early, would decide 2021-01 and 2021-02 in place of the stated peak above.
    rows.turn("2020-12-01", "trough", on[variant], "stated")
    rows.turn("2020-10-01", "trough", "2024-04-30", "stated")


def _months(first: str, last: str) -> list[str]:
    out, day = [], dt.date.fromisoformat(first)
    while day <= dt.date.fromisoformat(last):
        out.append(day.isoformat())
        day = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return out


def _days(first: str, last: str, step: int) -> list[str]:
    out, day = [], dt.date.fromisoformat(first)
    while day <= dt.date.fromisoformat(last):
        out.append(day.isoformat())
        day += dt.timedelta(days=step)
    return out


def _plus(day: str, days: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()


def _reads() -> dict[str, str]:
    codes = "ARRAY[" + ", ".join(f"'{c}'" for c in CODES) + "]"
    out = {}
    for mode in ("strict", "dated"):
        out[f"as_of {mode}"] = (
            f"SELECT * FROM mart.fn_indicator_as_of('{T}', {codes}, '{mode}')"
        )
        for grid in GRIDS:
            for transform in TRANSFORMS:
                out[f"{grid} {transform} {mode}"] = (
                    f"SELECT * FROM mart.fn_indicator_transform({codes}, '{T}', "
                    f"false, '{mode}', '{grid}', '{transform}', '{START}', '{END}')"
                )
    stored = "ARRAY['SYNA', 'SYNP', 'SYNW', 'SYNL', 'SYNFF', 'USREC']"
    out["vintages"] = (
        f"SELECT * FROM mart.fn_indicator_vintages({stored}, '{T}', false, NULL, NULL)"
    )
    for panel in ("leading", "coincident", "lagging", "none"):
        out[f"members {panel}"] = (
            f"SELECT * FROM mart.fn_indicator_panel_members('{panel}', '{T}', false)"
        )
    return out


def _copy(conn, sql: str) -> bytes:
    out = bytearray()
    with conn.cursor() as cur:
        with cur.copy(f"COPY ({sql}) TO STDOUT") as copy:
            for chunk in copy:
                out += chunk
    return bytes(out)


def _library(dsn: str) -> dict:
    """The duk reads: tables, and the parts of the lineage block that describe
    what was read (``sources`` and ``state`` describe the tables now, and
    ``read_at`` the clock)."""
    out = {}
    for name, kwargs in {
        "panel_indicators session yoy": dict(
            codes=CODES, grid="session", transform="yoy", start_date=START, end_date=END
        ),
        "panel_indicators lagging native diff dated": dict(
            panel="lagging", codes=["USREC"], real_time="dated", transform="diff"
        ),
    }.items():
        table, lineage = macro.panel_indicators(dsn=dsn, as_of=T, **kwargs)
        out[name] = (
            table,
            {k: lineage[k] for k in ("inputs", "flags", "args", "series", "as_of")},
        )
    table, lineage = macro.panel_indicator_vintages(
        dsn=dsn, codes=["SYNA", "SYNL", "USREC"], as_of=T
    )
    out["panel_indicator_vintages"] = (
        table,
        {k: lineage[k] for k in ("inputs", "flags", "args", "as_of")},
    )
    return out


def _snapshot(db, build) -> tuple[dict, dict]:
    empty(db)
    build(Rows(db))
    with psycopg.connect(db.dsn) as conn:
        got = {name: _copy(conn, sql) for name, sql in _reads().items()}
    return got, _library(db.dsn)


def test_every_read_as_of_t_ignores_every_vintage_available_on_or_after_t(
    indicator_db,
):
    def past(rows):
        _past(rows)

    def with_future(variant):
        def build(rows):
            _past(rows)
            _future(rows, variant)

        return build

    alone, alone_lib = _snapshot(indicator_db, past)
    first, first_lib = _snapshot(indicator_db, with_future(0))
    second, second_lib = _snapshot(indicator_db, with_future(1))

    # The fixture is not vacuous: every read returned rows, and the futures do
    # change what a later read sees.
    assert all(alone.values()), [k for k, v in alone.items() if not v]
    assert all(t.num_rows for t, _ in alone_lib.values())
    with psycopg.connect(indicator_db.dsn) as conn:
        later = _copy(
            conn,
            f"SELECT * FROM mart.fn_indicator_as_of('2024-05-01', "
            f"ARRAY{CODES!r}, 'dated')",
        )
    _snapshot(indicator_db, past)
    with psycopg.connect(indicator_db.dsn) as conn:
        later_alone = _copy(
            conn,
            f"SELECT * FROM mart.fn_indicator_as_of("
            f"'2024-05-01', ARRAY{CODES!r}, 'dated')",
        )
    assert later != later_alone

    # The rows exercise every flag the reads carry.
    flags = alone_lib["panel_indicators lagging native diff dated"][1]["flags"]
    assert flags["dated_by_rule"] and flags["hindsight"] is not None
    assert flags["nber_stated"] and flags["nber_announced"]
    inputs = alone_lib["panel_indicators lagging native diff dated"][1]["inputs"]
    assert inputs["nber_turn_counts"]["stated"] == 1
    strict = alone_lib["panel_indicators session yoy"][1]["flags"]
    assert strict["strict_gaps"]

    for name in alone:
        assert first[name] == alone[name], name
        assert second[name] == alone[name], name
    for name, (table, lineage) in alone_lib.items():
        for other in (first_lib, second_lib):
            assert other[name][0].equals(table), name
            assert other[name][1] == lineage, name
