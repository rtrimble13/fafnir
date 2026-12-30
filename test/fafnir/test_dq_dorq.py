"""dorq as a DQ engine: export, run, ingest, shadow (dorq plan DR-0702).

Most of these run a *fake* dorq -- a script that records what it was given and
prints canned fafnir-format rows -- so the export, the guards and the shadow file
are tested without the C++ binary. The tests marked ``real_dorq`` run the binary
named by ``FAFNIR_TEST_DORQ`` and are skipped without it.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import stat
import sys

import pytest
from click.testing import CliRunner

import fafnir
from fafnir import cli
from fafnir.config import FafnirConfig
from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.dq import dorq

REAL_DORQ = os.environ.get("FAFNIR_TEST_DORQ", "")
real_dorq = pytest.mark.skipif(
    not REAL_DORQ, reason="set FAFNIR_TEST_DORQ to a dorq binary to run"
)

# A fake dorq: `--version` prints a version; `check` saves its arguments and stdin
# beside itself and prints the rows in FAKE_DORQ_ROWS (a file), or fails with
# FAKE_DORQ_FAIL. FAKE_DORQ_SLEEP makes the check take that many seconds. Each
# check's arguments are also appended to calls.txt, one line a call. With
# FAKE_DORQ_FILTER it prints only the rows a real dorq could: on a security it was
# sent bars for (or on none: a cohort row), dated from its --since.
_FAKE = """#!{python}
import csv, io, json, os, sys, pathlib, time
here = pathlib.Path(__file__).parent
if "--version" in sys.argv:
    print(os.environ.get("FAKE_DORQ_VERSION") or "9.9.9-fake")
    sys.exit(0)
time.sleep(float(os.environ.get("FAKE_DORQ_SLEEP") or 0))
data = sys.stdin.buffer.read()
(here / "stdin.csv").write_bytes(data)
(here / "args.txt").write_text("\\n".join(sys.argv[1:]))
with (here / "calls.txt").open("a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
for name in ("--calendar-file", "--actions", "--meta", "--market"):
    if name in sys.argv:
        src = pathlib.Path(sys.argv[sys.argv.index(name) + 1])
        (here / (name.strip("-") + ".csv")).write_bytes(src.read_bytes())
if os.environ.get("FAKE_DORQ_FAIL"):
    sys.stderr.write(os.environ["FAKE_DORQ_FAIL"] + "\\n")
    sys.exit(2)
rows = os.environ.get("FAKE_DORQ_ROWS")
if rows and os.environ.get("FAKE_DORQ_FILTER"):
    sent = {{r["security_id"] for r in csv.DictReader(io.StringIO(data.decode()))}}
    since = sys.argv[sys.argv.index("--since") + 1] if "--since" in sys.argv else ""
    for line in pathlib.Path(rows).read_text().splitlines():
        r = json.loads(line)
        if r["security_id"] is not None and str(r["security_id"]) not in sent:
            continue
        if r["record_key"]["trade_date"] < since:
            continue
        sys.stdout.write(line + "\\n")
elif rows:
    sys.stdout.write(pathlib.Path(rows).read_text())
"""


@pytest.fixture()
def fake_dorq(tmp_path, monkeypatch):
    path = tmp_path / "dorq"
    path.write_text(_FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    rows = tmp_path / "rows.jsonl"
    rows.write_text("")
    monkeypatch.setenv("FAKE_DORQ_ROWS", str(rows))
    monkeypatch.delenv("FAKE_DORQ_FAIL", raising=False)
    monkeypatch.delenv("FAKE_DORQ_SLEEP", raising=False)
    monkeypatch.delenv("FAKE_DORQ_FILTER", raising=False)
    monkeypatch.delenv("FAKE_DORQ_VERSION", raising=False)
    return path


def _row(sid, day, check="dorq_bad_print", severity="error", code="DQ201", p=0.99):
    return {
        "security_id": sid,
        "table_name": "core.daily_price",
        "record_key": {"trade_date": day},
        "check_name": check,
        "severity": severity,
        "detail": {
            "series": str(sid),
            "date": day,
            "code": code,
            "p_error": p,
            "dorq": {"version": "9.9.9-fake", "config_hash": "x"},
        },
    }


def _emit(fake, rows):
    (fake.parent / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


# ---------------------------------------------------------------------------
# No database
# ---------------------------------------------------------------------------


def test_settings_default_to_an_isolated_run(tmp_path):
    cfg = FafnirConfig(str(tmp_path / "missing.toml"))
    s = dorq.settings_from(cfg)
    assert s.path == "/opt/dorq/bin/dorq"
    assert s.base_args() == ["/opt/dorq/bin/dorq", "check", "--isolated"]
    assert cfg.dq_engine == "sql"
    assert cfg.dorq_shadow is True
    assert cfg.dorq_lookback_sessions == 260
    assert s.market == "SPY"


@pytest.mark.parametrize(
    "name, leverage",
    [
        ("Direxion Daily Semiconductor Bull 3X Shares", 3),
        ("Direxion Daily S&P 500 Bear 1X Shares", -1),
        ("GraniteShares 1.25x Long Tsla Daily ETF", 1.25),
        ("MAX S&P 500 4X Leveraged ETN", 4),
        ("UBS ETRACS M Reset 2xLvg S&P 500 TR ETN", 2),
        ("T-REX 2X Inverse Tesla Daily Target ETF", -2),
        ("-1x Short VIX Futures ETF", -1),
        ("Volatility Shares Trust - 2x XRP ETF", 2),
        ("MicroSectors FANG+ Index 3 Leveraged ETNs", 3),
        ("MicroSectors FANG+ Index -3 Inverse Leveraged ETN", -3),
        ("Rydex Government Long Bd 1.2x Strat H", 1.2),
        ("DB Gold Double Long ETN", 2),
        ("DB Gold Double Short ETN", -2),
        ("ProShares UltraPro QQQ", 3),
        ("ProShares UltraPro Short QQQ", -3),
        ("ProShares UltraShort Bloomberg Crude Oil", -2),
        ("ProShares Ultra FTSE Europe", 2),
        ("ProShares - Short S&P500", -1),
        ("ProShares Trust II - ProShares Ultra Gold", 2),
        ("ProShares Ultra VIX Short-Term Futures ETF", 1.5),
        ("ProShares Short VIX Short-Term Futures ETF", -0.5),
        # A name that states no multiple, or whose words are about something else.
        ("ProShares Short Term USD Emerging Markets Bond ETF", None),
        ("ProShares VIX Mid-Term Futures ETF", None),
        ("JPMorgan Ultra-Short Income ETF", None),
        ("Vanguard Short-Term Bond ETF", None),
        ("DB Gold Short ETN", None),
        ("GraniteShares YieldBOOST AMD ETF", None),
        ("Direxion Daily Regional Banks Bull 15X Shares", None),
        ("SPDR S&P 500 ETF Trust", None),
        ("", None),
        (None, None),
    ],
)
def test_a_funds_leverage_is_the_multiple_its_name_states(name, leverage):
    """DE-32: dorq reads it as the fund's beta to the market and its volatility."""
    assert dorq.fund_leverage(name) == leverage


@pytest.mark.parametrize(
    "name, family",
    [
        ("ProShares UltraPro QQQ", "proshares"),
        ("ProShares UltraShort Bloomberg Crude Oil", "proshares"),
        ("Direxion Daily Semiconductor Bull 3X Shares", "direxion"),
        ("iShares Core S&P 500 ETF", "ishares"),
        ("First Trust Dow Jones Internet Index Fund", "first trust"),
        ("Global X Uranium ETF", "global x"),
        ("Cohen & Steers Infrastructure Fund, Inc", "cohen & steers"),
        ("Technology Select Sector SPDR Fund", "spdr"),
        ("SPDR S&P 500 ETF Trust", "spdr"),
        ("The Gabelli Equity Trust Inc.", "gabelli"),
        ("The Select Sector SPDR Trust", "spdr"),
        ("Gabelli Utility Trust", "gabelli"),
        ("Ultra Short Duration Fund", None),
        ("First Seacoast Bancorp", None),
        ("2x Bitcoin Strategy ETF", None),
        ("", None),
        (None, None),
    ],
)
def test_a_funds_family_is_the_brand_its_name_starts_with(name, family):
    assert dorq.fund_family(name) == family


def test_a_family_needs_three_members():
    rows = [
        {"security_id": 1, "name": "ProShares Ultra QQQ", "is_fund_like": True},
        {"security_id": 2, "name": "ProShares Short QQQ", "is_fund_like": True},
        {"security_id": 3, "name": "ProShares Ultra Gold", "is_fund_like": True},
        {"security_id": 4, "name": "Roundhill Magnificent Seven", "is_fund_like": True},
        {"security_id": 5, "name": "Roundhill Ball Metaverse", "is_fund_like": True},
        # An operating company is in no family, whatever its name.
        {"security_id": 6, "name": "ProShares Holdings Inc", "is_fund_like": False},
    ]
    assert dorq.fund_families(rows) == {1: "proshares", 2: "proshares", 3: "proshares"}


def test_settings_from_the_dq_section(tmp_path, monkeypatch):
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        '[dq]\nengine = "both"\ndorq_path = "/x/dorq"\ndorq_config = "/etc/dorq.toml"\n'
        "dorq_threads = 4\ndorq_shadow = false\ndorq_lookback_sessions = 300\n"
    )
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    cfg = FafnirConfig(str(rc))
    s = dorq.settings_from(cfg)
    assert cfg.dq_engine == "both"
    assert cfg.dorq_shadow is False
    assert s.base_args() == [
        "/x/dorq",
        "check",
        "--config",
        "/etc/dorq.toml",
        "--threads",
        "4",
    ]
    assert s.lookback_sessions == 300
    monkeypatch.setenv("FAFNIR_DORQ_PATH", "/env/dorq")
    assert dorq.settings_from(cfg).path == "/env/dorq"


def test_an_unknown_engine_is_an_error(tmp_path):
    rc = tmp_path / "fafnirrc"
    rc.write_text('[dq]\nengine = "dork"\n')
    with pytest.raises(ValueError, match="engine"):
        FafnirConfig(str(rc)).dq_engine


def test_a_missing_binary_says_how_to_fix_it(tmp_path):
    with pytest.raises(dorq.DorqError, match="FAFNIR_DORQ_PATH"):
        dorq.dorq_version(dorq.DorqSettings(path=str(tmp_path / "nope")))


def test_the_bars_are_ordered_by_security_then_date():
    """dorq streams a large input, which needs each series' rows together."""
    stmt = dorq.bars_copy_statement(dt.date(2024, 1, 2), [3, 1]).as_string(None)
    assert "ORDER BY security_id, trade_date" in stmt
    assert "trade_date >= '2024-01-02'" in stmt
    assert "ARRAY[3, 1]" in stmt or "'{3,1}'" in stmt


def test_a_dorq_that_reads_them_is_sent_each_bars_source_and_load_day():
    """DE-26: ``source`` and the UTC date of ``loaded_at``, as dorq 0.19 reads them."""
    plain = dorq.bars_copy_statement(None, None).as_string(None)
    assert "source" not in plain and "loaded_on" not in plain
    stmt = dorq.bars_copy_statement(None, None, provenance=True).as_string(None)
    assert (
        "SELECT security_id, trade_date, open, high, low, close, volume, source,"
        " (loaded_at AT TIME ZONE 'UTC')::date AS loaded_on FROM core.daily_price"
    ) in stmt
    assert "ORDER BY security_id, trade_date" in stmt


@pytest.mark.parametrize(
    "version, reads",
    [
        ("0.13.0", False),
        ("0.18.0", False),
        ("0.19.0-dev", True),
        ("0.19.0", True),
        ("1.0.0", True),
        ("9.9.9-fake", True),
        ("not a version", False),
    ],
)
def test_the_provenance_columns_go_only_to_a_dorq_that_reads_them(version, reads):
    assert dorq.reads_provenance(version) is reads


def test_a_load_cohort_is_one_condition_a_load_day_whatever_its_members():
    """DQ306 keys its report on the load day; its members change as the nights
    re-judge it, and must not make it a new condition."""

    def cohort(members):
        return {
            "security_id": None,
            "check_name": dorq.LOAD_COHORT_CHECK,
            "record_key": {"trade_date": "2026-11-21"},
            "detail": {"detail": {"codes": "carry", "members": members}},
        }

    assert dorq.condition_key(cohort("1,2,3")) == dorq.condition_key(cohort("1,2"))
    assert dorq.condition_record_key(cohort("1,2,3")) == {"trade_date": "2026-11-21"}
    assert dorq.LOAD_COHORT_CHECK in dorq.CROSS_SECTIONAL_CHECKS
    assert dorq.LOAD_COHORT_CHECK in dorq.BACKFILL_LEFT_OUT


def test_a_vendors_hole_is_one_condition_a_quarter_whatever_its_members():
    """DQ952 keys its report on the quarter; its members shrink as the quarter is
    reloaded, and must not make it a new condition."""

    def hole(members, quarter="2024-09-30"):
        return {
            "security_id": None,
            "check_name": dorq.PERIOD_GAP_COHORT_CHECK,
            "record_key": {"trade_date": quarter},
            "detail": {"detail": {"members": members}},
        }

    assert dorq.condition_key(hole("1,2,3")) == dorq.condition_key(hole("1,2"))
    assert dorq.condition_key(hole("1,2")) != dorq.condition_key(
        hole("1,2", "2024-06-30")
    )
    assert dorq.PERIOD_GAP_COHORT_CHECK in dorq.CROSS_SECTIONAL_CHECKS
    assert dorq.PERIOD_GAP_COHORT_CHECK in dorq.BACKFILL_LEFT_OUT


def test_shadow_files_are_named_by_as_of_date(tmp_path):
    path = dorq.shadow_path(str(tmp_path), dt.date(2024, 6, 3))
    assert path.name == "2024-06-03.jsonl"
    rows = [_row(1, "2024-06-03")]
    dorq.write_shadow(rows, path)
    assert dorq.read_shadow(path) == rows
    assert not list(tmp_path.glob("*.tmp"))


def test_a_shadow_night_that_fails_part_way_leaves_no_file(tmp_path):
    """A row that does not parse, met while the night streams to its file, leaves
    neither a half-written night nor its temporary file, and the previous night
    where it was."""
    path = dorq.shadow_path(str(tmp_path), dt.date(2024, 6, 3))
    dorq.write_shadow([_row(1, "2024-06-03")], path)
    before = path.read_bytes()

    def rows():
        yield _row(2, "2024-06-03")
        raise json.JSONDecodeError("not json", "x", 0)

    with pytest.raises(json.JSONDecodeError):
        dorq.write_shadow(rows(), path)
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


# ---------------------------------------------------------------------------
# Working files and memory (#219)
# ---------------------------------------------------------------------------


def test_working_files_go_beside_the_shadow_directory_unless_set(tmp_path):
    """Never the system temporary directory, which a unit's PrivateTmp on a tmpfs
    /tmp makes memory; and beside the shadow directory, not inside it."""
    s = dorq.DorqSettings(shadow_dir="/var/lib/fafnir/dorq-shadow")
    assert dorq.work_root(s) == dorq.Path("/var/lib/fafnir/dorq-work")
    s = dorq.DorqSettings(shadow_dir="/x/sh", work_dir=str(tmp_path / "w"))
    assert dorq.work_root(s) == tmp_path / "w"
    with dorq.work_dir(s) as wd:
        assert wd.parent == tmp_path / "w" and wd.name.startswith("fafnir-dorq-")
        (wd / "out.jsonl").write_text("{}\n")
    assert list((tmp_path / "w").iterdir()) == []


def test_settings_carry_the_work_dir(tmp_path):
    rc = tmp_path / "fafnirrc"
    rc.write_text('[dq]\ndorq_work_dir = "/data/dorq-work"\n')
    assert dorq.settings_from(FafnirConfig(str(rc))).work_dir == "/data/dorq-work"
    cfg = FafnirConfig(str(tmp_path / "missing.toml"))
    assert cfg.dorq_work_dir == "" and dorq.settings_from(cfg).work_dir == ""


def test_prune_removes_only_what_killed_runs_left(tmp_path):
    now = 1_000_000.0
    old = tmp_path / "fafnir-dorq-abc"
    old_statements = tmp_path / "fafnir-dorq-statements-def"
    fresh = tmp_path / "fafnir-dorq-ghi"
    other = tmp_path / "keep-me"
    for d in (old, old_statements, fresh, other):
        d.mkdir()
        (d / "out.jsonl").write_text("{}\n")
    for d in (old, old_statements, other):
        os.utime(d, (now - dorq.WORK_STALE_SECONDS - 60,) * 2)
    os.utime(fresh, (now - 60,) * 2)
    assert dorq.prune_work(tmp_path, now=now) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fafnir-dorq-ghi", "keep-me"]


def test_records_are_read_a_row_at_a_time(tmp_path):
    path = tmp_path / "out.jsonl"
    path.write_text('{"a": 1}\n\n{"a": 2}\n')
    rows = dorq.read_records(path)
    assert next(rows) == {"a": 1}
    assert list(rows) == [{"a": 2}]


def test_a_tally_counts_the_rows_it_passes_on():
    hashed = {**_row(1, "2024-06-03"), "detail": {"dorq": {"config_hash": "h1"}}}
    tally = dorq.Tally(iter([hashed, _row(2, "2024-06-03")]))
    assert tally.count == 0 and tally.config_hash is None
    assert [r["security_id"] for r in tally] == [1, 2]
    assert tally.count == 2 and tally.config_hash == "h1"
    assert tally.by_check() == {hashed["check_name"]: 2}


def test_an_error_message_is_read_from_its_end(tmp_path):
    path = tmp_path / "err.txt"
    path.write_text("x" * 100_000 + "the reason")
    assert dorq._tail(path, 10) == "the reason"
    assert len(dorq._tail(path)) == 2000


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ru_maxrss in KiB")
def test_waiting_for_dorq_gives_its_exit_status_and_peak_memory():
    """The kernel's account of the child's peak resident memory, which the
    statements run records (#219): a child that touches 60 MB peaks above it."""
    child = dorq.subprocess.Popen(
        [sys.executable, "-c", "b = bytearray(60_000_000); raise SystemExit(3)"]
    )
    status, rss_kb = dorq._wait(child)
    assert status == 3 and child.returncode == 3
    assert rss_kb is not None and rss_kb > 60_000_000 // 1024
    killed = dorq.subprocess.Popen(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), 9)"]
    )
    assert dorq._wait(killed)[0] == -9


# ---------------------------------------------------------------------------
# With a database
# ---------------------------------------------------------------------------


def _mk(db, symbol, asset_type="equity", is_fund=False):
    repo.ensure_exchange(db, "NASDAQ", "Nasdaq", "US")
    sid = repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=f"{symbol} Inc",
        asset_type=asset_type,
        exchange_code="NASDAQ",
    )
    if is_fund:
        db.execute(
            "UPDATE core.security SET is_fund = true WHERE security_id = %s", (sid,)
        )
    return sid


def _stop_trading(db, sid):
    db.execute(
        "UPDATE core.security SET is_actively_trading = false WHERE security_id = %s",
        (sid,),
    )


def _sessions(db, start=dt.date(2023, 1, 3), end=dt.date(2024, 12, 31)):
    return [
        r["trade_date"]
        for r in db.fetchall(
            "SELECT trade_date FROM ref.trading_calendar WHERE exchange_code = 'NASDAQ'"
            " AND is_open AND trade_date BETWEEN %s AND %s ORDER BY trade_date",
            (start, end),
        )
    ]


def _walk(db, sid, days, start=50.0, seed=1, bad=None, write_from=None, source="fmp"):
    """A quiet random walk on ~1M shares a day. ``bad`` maps a date to a factor
    the whole bar is multiplied by: a bad print, which the series reverts from.
    ``write_from`` writes only the bars from that date: the next session's load,
    which leaves the older bars' ``loaded_at`` as it was. ``source`` is the
    writer."""
    state = seed
    price = start
    rows = []
    for d in days:
        state = (state * 1103515245 + 12345) % (1 << 31)
        prev = price
        price *= math.exp(((state / (1 << 31)) - 0.5) * 0.03)
        f = (bad or {}).get(d, 1.0)
        o, c = prev * f, price * f
        rows.append(
            {
                "security_id": sid,
                "trade_date": d,
                "open": round(o, 2),
                "high": round(max(o, c) * 1.004, 2),
                "low": round(min(o, c) * 0.996, 2),
                "close": round(c, 2),
                "volume": 1_000_000 + (state % 200_000),
            }
        )
    if write_from is not None:
        rows = [r for r in rows if r["trade_date"] >= write_from]
    repo.upsert_daily_prices(db, rows, source=source)


@pytest.mark.integration
def test_export_writes_calendar_actions_and_nav_metadata(db, fake_dorq):
    eq = _mk(db, "DQEQ")
    fund = _mk(db, "DQFD", is_fund=True)
    days = _sessions(db)
    _walk(db, eq, days[:30])
    _walk(db, fund, days[:30], seed=2)
    db.execute(
        "INSERT INTO core.corporate_action (security_id, action_type, ex_date,"
        " split_numerator, split_denominator) VALUES (%s, 'split', %s, 2, 1)",
        (eq, days[10]),
    )
    settings = dorq.DorqSettings(path=str(fake_dorq))
    result = dorq.run_dorq(db, settings, "NASDAQ", dorq.Window(as_of=days[29]))
    assert result.version == "9.9.9-fake"
    assert result.records == []

    here = fake_dorq.parent
    args = (here / "args.txt").read_text().splitlines()
    assert args[:2] == ["check", "--isolated"]
    assert "--format" in args and args[args.index("--format") + 1] == "fafnir"
    assert args[args.index("--as-of") + 1] == days[29].isoformat()
    assert "--since" not in args
    bars = (here / "stdin.csv").read_text().splitlines()
    assert bars[0] == (
        "security_id,trade_date,open,high,low,close,volume,source,loaded_on"
    )
    assert len(bars) == 61
    today = db.fetchone("SELECT (now() AT TIME ZONE 'UTC')::date AS d")["d"]
    assert all(b.endswith(f",fmp,{today.isoformat()}") for b in bars[1:])
    assert [int(b.split(",")[0]) for b in bars[1:]] == sorted(
        int(b.split(",")[0]) for b in bars[1:]
    )
    meta = (here / "meta.csv").read_text().splitlines()
    assert meta[0] == "security_id,asset_type,nav_priced,exchange,peer_group,leverage"
    assert f"{eq},equity,false,NASDAQ,," in meta
    assert f"{fund},equity,true,NASDAQ,," in meta
    # No security holds SPY here: the run goes without a market.
    assert "--market" not in args
    actions = (here / "actions.csv").read_text().splitlines()
    assert actions[1].startswith(f"{eq},{days[10].isoformat()},split,2")
    calendar = (here / "calendar-file.csv").read_text().splitlines()
    assert calendar[0] == "exchange_code,trade_date,is_open"


def _fund(db, symbol, name, asset_type="etf"):
    sid = _mk(db, symbol, asset_type=asset_type)
    db.execute(
        "UPDATE core.security SET company_name = %s, is_etf = %s"
        " WHERE security_id = %s",
        (name, asset_type == "etf", sid),
    )
    return sid


@pytest.mark.integration
def test_export_passes_a_funds_family_as_its_peer_group(db, fake_dorq):
    """DE-25 (#274): on 2026-11-19 13 ProShares ETFs split with no split row, and
    dorq judged each alone. Their family is ``peer_group``, counted over the whole
    security master, so a backfill pass of one names it too. Its ``leverage`` is the
    multiple its name states; an operating company's name states none."""
    days = _sessions(db)
    family = [_fund(db, f"DQPS{i}", f"ProShares Ultra Thing {i}") for i in range(3)]
    lone = _fund(db, "DQRH", "Roundhill Something ETF")
    eq = _mk(db, "DQPSEQ")
    db.execute(
        "UPDATE core.security SET company_name = 'Bull 3X Holdings Inc'"
        " WHERE security_id = %s",
        (eq,),
    )
    for i, sid in enumerate([*family, lone, eq]):
        _walk(db, sid, days[:30], seed=i + 1)
    settings = dorq.DorqSettings(path=str(fake_dorq))
    dorq.run_dorq(db, settings, "NASDAQ", dorq.Window(as_of=days[29]))
    meta = (fake_dorq.parent / "meta.csv").read_text().splitlines()
    for sid in family:
        assert f"{sid},etf,false,NASDAQ,proshares,2" in meta
    assert f"{lone},etf,false,NASDAQ,," in meta
    assert f"{eq},equity,false,NASDAQ,," in meta

    dorq.run_dorq(
        db, settings, "NASDAQ", dorq.Window(as_of=days[29]), security_ids=[family[0]]
    )
    meta = (fake_dorq.parent / "meta.csv").read_text().splitlines()
    assert meta[1:] == [f"{family[0]},etf,false,NASDAQ,proshares,2"]


@pytest.mark.integration
def test_export_passes_the_market_reference(db, fake_dorq, monkeypatch, caplog):
    """DE-25: SPY's raw bars go to dorq as --market, so it judges moves net of the
    market; ``[dq] dorq_market`` names another, or none."""
    import dataclasses

    days = _sessions(db)
    spy = _fund(db, "SPY", "SPDR S&P 500 ETF Trust")
    eq = _mk(db, "DQMKEQ")
    _walk(db, spy, days[:30], start=400.0)
    _walk(db, eq, days[:30], seed=2)
    settings = dorq.DorqSettings(path=str(fake_dorq))
    dorq.run_dorq(
        db, settings, "NASDAQ", dorq.Window(as_of=days[29]), security_ids=[eq]
    )
    here = fake_dorq.parent
    args = (here / "args.txt").read_text().splitlines()
    assert "--market" in args
    market = (here / "market.csv").read_text().splitlines()
    assert market[0] == "security_id,trade_date,open,high,low,close,volume"
    assert len(market) == 31 and {m.split(",")[0] for m in market[1:]} == {str(spy)}

    dorq.run_dorq(
        db,
        dataclasses.replace(settings, market=""),
        "NASDAQ",
        dorq.Window(as_of=days[29]),
    )
    assert "--market" not in (here / "args.txt").read_text().splitlines()

    monkeypatch.setattr(dorq.logger, "propagate", True)
    with caplog.at_level("WARNING"):
        dorq.run_dorq(
            db,
            dataclasses.replace(settings, market="NOSUCH"),
            "NASDAQ",
            dorq.Window(as_of=days[29]),
        )
    assert "NOSUCH" in caplog.text
    assert "--market" not in (here / "args.txt").read_text().splitlines()


@pytest.mark.integration
def test_export_keeps_a_zero_dividend(db, fake_dorq):
    """The feed sends dividends of 0 and the schema keeps them. They go to dorq as
    stored, and dorq (0.8.0 on) reports them as DQ705 rather than refusing the file."""
    sid = _mk(db, "DQZD")
    days = _sessions(db)
    _walk(db, sid, days[:30])
    db.execute(
        "INSERT INTO core.corporate_action (security_id, action_type, ex_date,"
        " dividend_amount) VALUES (%s, 'dividend', %s, 0), (%s, 'dividend', %s, 0.25)",
        (sid, days[10], sid, days[20]),
    )
    settings = dorq.DorqSettings(path=str(fake_dorq))
    dorq.run_dorq(db, settings, "NASDAQ", dorq.Window(as_of=days[29]))
    actions = (fake_dorq.parent / "actions.csv").read_text().splitlines()
    assert [a.split(",")[1] for a in actions[1:]] == [
        days[10].isoformat(),
        days[20].isoformat(),
    ]


@pytest.mark.integration
def test_the_nightly_window_reads_the_lookback_and_reports_from_the_last_run(db):
    sid = _mk(db, "DQWIN")
    days = _sessions(db)
    _walk(db, sid, days[:300])
    first = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_QUEUE)
    assert first.as_of == days[299]
    assert first.bars_from == days[299 - 259]
    assert first.since is None  # first run: the whole lookback

    dorq.write_watermark(db, dorq.WATERMARK_QUEUE, days[290])
    later = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_QUEUE)
    assert later.since == days[290 - dorq.SINCE_OVERLAP_SESSIONS]
    # The shadow's watermark is its own.
    assert dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW).since is None


@pytest.mark.integration
def test_ingest_carries_the_open_and_accepted_guards(db):
    a = _mk(db, "DQIA")
    b = _mk(db, "DQIB")
    rows = [
        _row(a, "2024-03-01"),
        _row(a, "2024-03-01"),  # the same condition twice in one run: one flag
        _row(b, "2024-03-04", check="dorq_scale_shift", code="DQ202"),
        _row(None, "2024-03-05", check="dorq_cohort_gap", code="DQ303"),
    ]
    assert dorq.ingest(db, rows) == {
        "dorq_bad_print": 1,
        "dorq_cohort_gap": 1,
        "dorq_scale_shift": 1,
    }
    # Open: not written again, including the cross-sectional row (NULL security).
    assert dorq.ingest(db, rows) == {}

    # Resolved: written again, because resolving is judged against the data.
    db.execute(
        "UPDATE ops.data_quality_flag SET resolved_at = now(), resolved_by = 't',"
        " resolution_note = 'n' WHERE check_name = 'dorq_bad_print'"
    )
    assert dorq.ingest(db, rows) == {"dorq_bad_print": 1}

    # Accepted: never written again.
    db.execute(
        "UPDATE ops.data_quality_flag SET resolved_at = now(), resolved_by = 't',"
        " resolution_note = 'n', accepted_at = now(), accepted_by = 't'"
        " WHERE check_name = 'dorq_scale_shift'"
    )
    assert dorq.ingest(db, rows) == {}
    detail = db.fetchval(
        "SELECT detail FROM ops.data_quality_flag WHERE check_name = 'dorq_bad_print'"
        " LIMIT 1"
    )
    assert detail["code"] == "DQ201"


@pytest.mark.integration
def test_dq_run_shadow_writes_the_file_and_not_the_queue(db, fake_dorq, tmp_path):
    sid = _mk(db, "DQSH")
    days = _sessions(db)
    _walk(db, sid, days[:40])
    _emit(fake_dorq, [_row(sid, days[20].isoformat())])
    settings = dorq.DorqSettings(
        path=str(fake_dorq), shadow_dir=str(tmp_path / "shadow")
    )
    out = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert out.shadow_file == tmp_path / "shadow" / f"{days[39].isoformat()}.jsonl"
    assert out.detected == {"dorq_bad_print": 1}
    assert out.flagged == {}
    assert db.fetchval("SELECT count(*) FROM ops.data_quality_flag") == 0
    assert len(dorq.read_shadow(out.shadow_file)) == 1
    run = db.fetchone(
        "SELECT source, endpoint, status, window_to FROM ops.ingestion_run"
        " ORDER BY ingestion_run_id DESC LIMIT 1"
    )
    assert run == {
        "source": "dorq",
        "endpoint": "dq-shadow",
        "status": "success",
        "window_to": days[39],
    }
    assert dorq.read_watermark(db, dorq.WATERMARK_SHADOW) == days[39]
    assert dorq.read_watermark(db, dorq.WATERMARK_QUEUE) is None

    # To the queue: written with the run as its lineage.
    out = dorq.run(db, settings, "NASDAQ", shadow=False)
    assert out.flagged == {"dorq_bad_print": 1}
    assert (
        db.fetchval(
            "SELECT count(*) FROM ops.data_quality_flag f JOIN ops.ingestion_run r"
            " USING (ingestion_run_id) WHERE r.endpoint = 'dq-run'"
        )
        == 1
    )


@pytest.mark.integration
def test_a_dorq_error_names_dorqs_own_message(db, fake_dorq, monkeypatch):
    sid = _mk(db, "DQERR")
    _walk(db, sid, _sessions(db)[:10])
    monkeypatch.setenv("FAKE_DORQ_FAIL", "dorq: error: dorq.toml:3: unknown key")
    settings = dorq.DorqSettings(path=str(fake_dorq))
    with pytest.raises(dorq.DorqError, match="unknown key"):
        dorq.run(db, settings, "NASDAQ", shadow=True)


@pytest.mark.integration
def test_a_failed_run_is_recorded_and_moves_no_watermark(db, fake_dorq, monkeypatch):
    """On 2026-10-08 dorq 0.7.0 refused the actions file, and nothing in
    ops.ingestion_run said a run had happened: the row was written only once dorq
    had succeeded. The agent has no journal, so the row is its only record."""
    sid = _mk(db, "DQFAIL")
    _walk(db, sid, _sessions(db)[:10])
    monkeypatch.setenv(
        "FAKE_DORQ_FAIL",
        'dorq: error: actions.csv line 84466: amount "0.000000" is not a positive'
        " number",
    )
    settings = dorq.DorqSettings(path=str(fake_dorq))
    # Not autocommit, as the CLI runs it: the connection rolls back on the way out.
    with pytest.raises(dorq.DorqError, match="dorq 9.9.9-fake exited 2"):
        with Database(db.dsn) as conn:
            dorq.run(conn, settings, "NASDAQ", shadow=True)
    (run,) = db.fetchall(
        "SELECT status, error_message, finished_at FROM ops.ingestion_run"
        " WHERE source = 'dorq'"
    )
    assert run["status"] == "failed"
    assert run["error_message"].startswith("DorqError: dorq 9.9.9-fake exited 2: ")
    assert "is not a positive number" in run["error_message"]
    assert run["finished_at"] is not None
    assert dorq.read_watermark(db, dorq.WATERMARK_SHADOW) is None


def _stale_feed_night(db, fake_dorq):
    """dorq reports a stale feed on a security still trading and on one that has
    stopped, and a bad print in the stopped one's history. Returns the two."""
    active = _mk(db, "DQSFA")
    stopped = _mk(db, "DQSFD")
    days = _sessions(db)
    _walk(db, active, days[:40])
    _walk(db, stopped, days[:40], seed=2)
    _stop_trading(db, stopped)
    _emit(
        fake_dorq,
        [
            _row(active, days[30].isoformat(), check="dorq_stale_feed", code="DQ304"),
            _row(stopped, days[30].isoformat(), check="dorq_stale_feed", code="DQ304"),
            _row(stopped, days[20].isoformat()),
        ],
    )
    return active, stopped


@pytest.mark.integration
def test_stale_feed_on_a_security_not_trading_is_left_out_of_the_shadow(
    db, fake_dorq, tmp_path
):
    """The SQL `stale` check judges only securities still trading. DQ304 cannot
    tell a delisting from an outage, so fafnir holds it to the same rule. The rest
    of the stopped security's history is still judged."""
    active, stopped = _stale_feed_night(db, fake_dorq)
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    out = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert out.detected == {"dorq_bad_print": 1, "dorq_stale_feed": 1}
    assert {
        (r["check_name"], r["security_id"]) for r in dorq.read_shadow(out.shadow_file)
    } == {("dorq_stale_feed", active), ("dorq_bad_print", stopped)}


@pytest.mark.integration
def test_stale_feed_on_a_security_not_trading_never_reaches_the_queue(db, fake_dorq):
    active, stopped = _stale_feed_night(db, fake_dorq)
    out = dorq.run(db, dorq.DorqSettings(path=str(fake_dorq)), "NASDAQ", shadow=False)
    assert out.flagged == {"dorq_bad_print": 1, "dorq_stale_feed": 1}
    assert {
        (r["check_name"], r["security_id"])
        for r in db.fetchall(
            "SELECT check_name, security_id FROM ops.data_quality_flag"
        )
    } == {("dorq_stale_feed", active), ("dorq_bad_print", stopped)}


@pytest.mark.integration
def test_a_run_records_its_hash_what_was_left_out_and_how_long_it_took(
    db, fake_dorq, tmp_path, monkeypatch
):
    """The hash is dorq's own (the config file, its options and the calendar), so
    `dorq config show` cannot recompute it; the run keeps it. finished_at was now(),
    the transaction's start, which made every run take no time at all."""
    _stale_feed_night(db, fake_dorq)
    monkeypatch.setenv("FAKE_DORQ_SLEEP", "0.3")
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    with Database(db.dsn) as conn:
        dorq.run(conn, settings, "NASDAQ", shadow=True)
    run = db.fetchone(
        "SELECT status, params, finished_at - started_at AS took"
        " FROM ops.ingestion_run WHERE source = 'dorq'"
    )
    assert run["status"] == "success"
    backfill = run["params"].pop("backfill")
    # No SQL flags open: the snapshot `dq compare` reads is empty, not absent.
    assert run["params"].pop("holding")["states"] == {}
    assert run["params"] == {
        "dorq_version": "9.9.9-fake",
        # the fafnir whose SQL checks the night is compared with (DE-06)
        "fafnir_version": fafnir.__version__,
        "dorq_config_hash": "x",
        "dropped": {"dorq_stale_feed": 1},
        "since": None,
        "shadow": True,
        "full": False,
    }
    # The first night has no previous one to have missed anything since.
    assert backfill["securities"] == 0 and backfill["reports"] == 0
    assert run["took"] >= dt.timedelta(seconds=0.3)


@pytest.mark.integration
def test_cli_engine_both_runs_sql_and_dorq(db, fake_dorq, tmp_path, monkeypatch):
    sid = _mk(db, "DQCLI")
    days = _sessions(db)
    _walk(db, sid, days[:40])
    _emit(fake_dorq, [_row(sid, days[20].isoformat())])
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n'
        f'[dq]\ndorq_path = "{fake_dorq}"\ndorq_shadow_dir = "{tmp_path / "sh"}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    runner = CliRunner()
    result = runner.invoke(
        cli.main, ["--config", str(rc), "dq", "run", "--engine", "both"]
    )
    assert result.exit_code == 0, result.output
    assert "DQ flags written:" in result.output
    assert "dorq 9.9.9-fake" in result.output
    assert "shadow" in result.output
    assert (tmp_path / "sh" / f"{days[39].isoformat()}.jsonl").is_file()
    assert (
        db.fetchval(
            "SELECT count(*) FROM ops.data_quality_flag WHERE check_name LIKE 'dorq%'"
        )
        == 0
    )

    result = runner.invoke(
        cli.main,
        ["--config", str(rc), "dq", "run", "--engine", "dorq", "--no-shadow"],
    )
    assert result.exit_code == 0, result.output
    assert (
        db.fetchval(
            "SELECT count(*) FROM ops.data_quality_flag WHERE check_name LIKE 'dorq%'"
        )
        == 1
    )


@pytest.mark.integration
def test_cli_says_a_judged_night_is_skipped_and_still_runs_the_sql_checks(
    db, fake_dorq, tmp_path, monkeypatch
):
    sid = _mk(db, "DQSKP")
    days = _sessions(db)
    _walk(db, sid, days[:40])
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n'
        f'[dq]\ndorq_path = "{fake_dorq}"\ndorq_shadow_dir = "{tmp_path / "sh"}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    runner = CliRunner()
    args = ["--config", str(rc), "dq", "run", "--engine", "both"]
    assert runner.invoke(cli.main, args).exit_code == 0

    again = runner.invoke(cli.main, args)
    assert again.exit_code == 0, again.output
    assert "DQ flags written:" in again.output
    assert f"dorq: {days[39].isoformat()} was judged by run" in again.output
    assert "--rerun" in again.output

    rerun = runner.invoke(cli.main, args + ["--rerun"])
    assert rerun.exit_code == 0, rerun.output
    assert "written to the shadow file" in rerun.output

    both = runner.invoke(cli.main, args + ["--rerun", "--full"])
    assert both.exit_code == 2
    assert "--full always runs" in both.output


@pytest.mark.integration
def test_status_reports_the_dorq_version(db, fake_dorq, tmp_path, monkeypatch):
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n[dq]\nengine = "both"\n'
        f'dorq_path = "{fake_dorq}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    result = CliRunner().invoke(cli.main, ["--config", str(rc), "status"])
    assert result.exit_code == 0, result.output
    # The fake reports a version with a pre-release, as a dorq build of anything but
    # its tagged release does: fafnir runs it, and says it is not a release.
    assert (
        "dorq       : 9.9.9-fake (engine both, shadow) -- a development build, not a release"
        in result.output
    )


# ---------------------------------------------------------------------------
# The real binary
# ---------------------------------------------------------------------------


@real_dorq
@pytest.mark.integration
def test_real_dorq_finds_a_bad_print_and_is_deterministic(db, tmp_path):
    days = _sessions(db)
    sids = [_mk(db, f"RD{i}") for i in range(4)]
    for i, sid in enumerate(sids):
        bad = {days[200]: 1.6} if i == 0 else None
        _walk(db, sid, days, start=40.0 + i, seed=i + 7, bad=bad)
    one = dorq.DorqSettings(path=REAL_DORQ, threads=1)
    many = dorq.DorqSettings(path=REAL_DORQ, threads=4)
    window = dorq.full_window(db, "NASDAQ")
    a = dorq.run_dorq(db, one, "NASDAQ", window)
    b = dorq.run_dorq(db, many, "NASDAQ", window)
    assert a.records == b.records
    hits = [
        r
        for r in a.records
        if r["security_id"] == sids[0]
        and r["record_key"] == {"trade_date": days[200].isoformat()}
    ]
    assert [r["check_name"] for r in hits] == ["dorq_bad_print"]
    assert dorq.ingest(db, a.records)["dorq_bad_print"] >= 1
    assert dorq.ingest(db, a.records) == {}


@pytest.mark.integration
def test_an_older_dorq_is_sent_the_bars_as_before(db, fake_dorq, monkeypatch):
    monkeypatch.setenv("FAKE_DORQ_VERSION", "0.18.0")
    sid = _mk(db, "DQOLD")
    days = _sessions(db)
    _walk(db, sid, days[:10])
    settings = dorq.DorqSettings(path=str(fake_dorq))
    dorq.run_dorq(db, settings, "NASDAQ", dorq.Window(as_of=days[9]))
    bars = (fake_dorq.parent / "stdin.csv").read_text().splitlines()
    assert bars[0] == "security_id,trade_date,open,high,low,close,volume"


def _real_dorq_reads_provenance() -> bool:
    if not REAL_DORQ:
        return False
    return dorq.reads_provenance(dorq.dorq_version(dorq.DorqSettings(path=REAL_DORQ)))


@real_dorq
@pytest.mark.integration
def test_real_dorq_reports_a_history_stitched_from_two_vendors(db):
    """DE-26: a security's history before a seam is another vendor's, 18% above:
    a step under every outlier screen, which dorq 0.19 reports where the source
    changes (DQ205), and a real move nowhere else."""
    if not _real_dorq_reads_provenance():
        pytest.skip("FAFNIR_TEST_DORQ is older than dorq 0.19.0")
    days = _sessions(db)
    sids = [_mk(db, f"PV{i}") for i in range(4)]
    seam = days[300]
    for i, sid in enumerate(sids):
        _walk(db, sid, days, start=40.0 + i, seed=i + 11)
    # The first security's bars before the seam are sharadar's, at ×1.18.
    old = db.fetchall(
        "SELECT security_id, trade_date, open, high, low, close, volume"
        " FROM core.daily_price WHERE security_id = %s AND trade_date < %s",
        (sids[0], seam),
    )
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date < %s",
        (sids[0], seam),
    )
    repo.upsert_daily_prices(
        db,
        [
            {
                **r,
                **{
                    k: round(float(r[k]) * 1.18, 2)
                    for k in ("open", "high", "low", "close")
                },
            }
            for r in old
        ],
        source="sharadar",
    )
    settings = dorq.DorqSettings(path=REAL_DORQ, threads=1)
    result = dorq.run_dorq(db, settings, "NASDAQ", dorq.full_window(db, "NASDAQ"))
    at_seam = [
        r
        for r in result.records
        if r["security_id"] == sids[0]
        and r["record_key"] == {"trade_date": seam.isoformat()}
    ]
    assert [r["check_name"] for r in at_seam] == ["dorq_history_segment"]
    assert "sharadar to fmp" in at_seam[0]["detail"]["message"]


@real_dorq
@pytest.mark.integration
def test_real_dorq_reports_a_family_split_as_one_cohort(db):
    """DE-25: a family's split with no split row, as ProShares' 13 ETFs of
    2026-11-19, is one DQ601 family cohort once fafnir passes ``peer_group``."""
    days = _sessions(db)
    family = [_fund(db, f"RDPS{i}", f"ProShares Ultra Thing {i}") for i in range(5)]
    split_day = days[200]
    for i, sid in enumerate(family):
        rows_bad = {d: 0.5 for d in days if d >= split_day}
        _walk(db, sid, days[:260], start=60.0 + 3 * i, seed=i + 11, bad=rows_bad)
    settings = dorq.DorqSettings(path=REAL_DORQ, threads=1, market="")
    out = dorq.run_dorq(db, settings, "NASDAQ", dorq.full_window(db, "NASDAQ"))
    cohorts = [
        r
        for r in out.records
        if r["check_name"] == "dorq_cohort_move"
        and r["record_key"]["trade_date"] == split_day.isoformat()
    ]
    assert len(cohorts) == 1, [r["check_name"] for r in out.records]
    assert "proshares" in json.dumps(cohorts[0]["detail"])


@real_dorq
@pytest.mark.integration
def test_real_dorq_reports_a_zero_dividend(db):
    """On 2026-10-08 the first run on the host stopped at exit 3 over a dividend of
    0 (dorq 0.7.0). From 0.8.0 dorq reads it and reports it at warn (DQ705), and a
    dividend above the close is still an error."""
    days = _sessions(db)
    sid = _mk(db, "RDZD")
    _walk(db, sid, days, seed=5)
    db.execute(
        "INSERT INTO core.corporate_action (security_id, action_type, ex_date,"
        " dividend_amount) VALUES (%s, 'dividend', %s, 0), (%s, 'dividend', %s, 500)",
        (sid, days[100], sid, days[300]),
    )
    settings = dorq.DorqSettings(path=REAL_DORQ)
    run = dorq.run_dorq(db, settings, "NASDAQ", dorq.full_window(db, "NASDAQ"))
    implausible = {
        r["record_key"]["trade_date"]: r["severity"]
        for r in run.records
        if r["check_name"] == "dorq_dividend_implausible"
    }
    assert implausible == {
        days[100].isoformat(): "warn",
        days[300].isoformat(): "error",
    }


@real_dorq
@pytest.mark.integration
def test_real_dorq_stale_feed_is_left_out_for_a_security_not_trading(db):
    """The first shadow night reported DQ304 on 1,195 securities; 1,127 of them had
    stopped trading, such as CMCSV, delisted 192 sessions before the as-of date."""
    days = _sessions(db)
    live = _mk(db, "RDSL")
    quiet = _mk(db, "RDSQ")
    delisted = _mk(db, "RDSD")
    _walk(db, live, days, seed=21)
    _walk(db, quiet, days[:-60], seed=22)
    _walk(db, delisted, days[:-80], seed=23)
    _stop_trading(db, delisted)
    run = dorq.run_dorq(
        db,
        dorq.DorqSettings(path=REAL_DORQ),
        "NASDAQ",
        dorq.full_window(db, "NASDAQ"),
    )
    stale = {
        r["security_id"] for r in run.records if r["check_name"] == "dorq_stale_feed"
    }
    assert stale == {quiet}
    assert run.dropped == {"dorq_stale_feed": 1}


# ---------------------------------------------------------------------------
# dq recheck: rerun and negate (DR-0705)
# ---------------------------------------------------------------------------


def test_recheck_never_closes_the_never_three_or_a_cohort():
    from fafnir.dq import recheck as rc
    from fafnir_mcp.tools import NEVER_AUTO_RESOLVE

    excluded = rc.dorq_recheck_excluded()
    assert {c for c in NEVER_AUTO_RESOLVE if c.startswith("dorq_")} <= excluded
    assert {"dorq_cohort_gap", "dorq_cohort_move"} <= excluded
    for name in ("dorq_scale_shift", "dorq_cohort_gap", "outlier"):
        with pytest.raises(ValueError, match="not re-evaluable"):
            rc.recheck_dorq(None, dorq.DorqSettings(), checks=[name])


@pytest.mark.integration
def test_recheck_closes_what_dorq_no_longer_emits(db, fake_dorq):
    from fafnir.dq import recheck as rc

    still = _mk(db, "RCKA")
    gone = _mk(db, "RCKB")
    days = _sessions(db)
    _walk(db, still, days[:50])
    _walk(db, gone, days[:50], seed=3)
    old = _row(gone, days[20].isoformat())
    old["detail"]["dorq"]["version"] = "0.5.0"
    dorq.ingest(
        db,
        [
            _row(still, days[10].isoformat()),
            old,
            _row(gone, days[30].isoformat(), check="dorq_scale_shift", code="DQ202"),
        ],
    )
    assert rc.open_dorq_checks(db) == ["dorq_bad_print"]  # scale_shift is Never

    _emit(fake_dorq, [_row(still, days[10].isoformat())])
    settings = dorq.DorqSettings(path=str(fake_dorq))
    (result,) = rc.recheck_dorq(db, settings)
    assert result.check_name == "dorq_bad_print"
    assert result.open_flags == 2
    gone_id = db.fetchval(
        "SELECT dq_flag_id FROM ops.data_quality_flag WHERE security_id = %s"
        " AND check_name = 'dorq_bad_print'",
        (gone,),
    )
    assert list(result.stale_flag_ids) == [gone_id]
    assert "re-running dorq 9.9.9-fake" in result.reason
    assert "written by dorq 0.5.0" in result.reason
    # The run read only the securities with open flags, over their full history.
    args = (fake_dorq.parent / "args.txt").read_text().splitlines()
    assert "--since" not in args
    sent = {
        int(line.split(",")[0])
        for line in (fake_dorq.parent / "stdin.csv").read_text().splitlines()[1:]
    }
    assert sent == {still, gone}


@pytest.mark.integration
def test_recheck_closes_a_stale_feed_flag_once_the_security_stops_trading(
    db, fake_dorq
):
    """dorq still reports the stale feed; fafnir's rule leaves it out, as the SQL
    `stale` check would, so the flag is no longer emitted."""
    from fafnir.dq import recheck as rc

    active = _mk(db, "RCKSA")
    stopped = _mk(db, "RCKSD")
    days = _sessions(db)
    _walk(db, active, days[:50])
    _walk(db, stopped, days[:50], seed=3)
    rows = [
        _row(sid, days[40].isoformat(), check="dorq_stale_feed", code="DQ304")
        for sid in (active, stopped)
    ]
    dorq.ingest(db, rows)
    _stop_trading(db, stopped)
    _emit(fake_dorq, rows)
    (result,) = rc.recheck_dorq(db, dorq.DorqSettings(path=str(fake_dorq)))
    assert result.check_name == "dorq_stale_feed"
    assert result.open_flags == 2
    assert list(result.stale_flag_ids) == [
        db.fetchval(
            "SELECT dq_flag_id FROM ops.data_quality_flag WHERE security_id = %s",
            (stopped,),
        )
    ]
    # The note must not claim dorq stopped reporting it.
    assert "on a security no longer actively trading" in result.reason


@pytest.mark.integration
def test_cli_recheck_includes_dorq_and_skips_it_when_absent(
    db, fake_dorq, tmp_path, monkeypatch
):
    sid = _mk(db, "RCKC")
    days = _sessions(db)
    _walk(db, sid, days[:50])
    dorq.ingest(db, [_row(sid, days[10].isoformat())])
    rc_file = tmp_path / "fafnirrc"
    rc_file.write_text(
        f'[database]\ndsn = "{db.dsn}"\n[dq]\ndorq_path = "{fake_dorq}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    runner = CliRunner()
    result = runner.invoke(
        cli.main, ["--config", str(rc_file), "dq", "recheck", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "dorq_bad_print" in result.output and "1 of       1" in result.output

    result = runner.invoke(
        cli.main,
        [
            "--config",
            str(rc_file),
            "dq",
            "recheck",
            "--check",
            "dorq_bad_print",
            "--yes",
            "--by",
            "test",
        ],
    )
    assert result.exit_code == 0, result.output
    note = db.fetchval(
        "SELECT resolution_note FROM ops.data_quality_flag WHERE check_name = 'dorq_bad_print'"
    )
    assert note.startswith("Re-checked: re-running dorq 9.9.9-fake")

    # No binary: the SQL checks are still rechecked, and dorq is reported skipped.
    dorq.ingest(db, [_row(sid, days[11].isoformat())])
    rc_file.write_text(
        f'[database]\ndsn = "{db.dsn}"\n[dq]\ndorq_path = "{tmp_path / "nope"}"\n'
    )
    result = runner.invoke(
        cli.main, ["--config", str(rc_file), "dq", "recheck", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "dorq_*: skipped" in result.output
    result = runner.invoke(
        cli.main,
        [
            "--config",
            str(rc_file),
            "dq",
            "recheck",
            "--check",
            "dorq_bad_print",
            "--dry-run",
        ],
    )
    assert result.exit_code != 0


@real_dorq
@pytest.mark.integration
def test_real_dorq_recheck_closes_a_bad_print_once_it_is_deleted(db):
    from fafnir.dq import recheck as rc

    days = _sessions(db)
    sid = _mk(db, "RCKREAL")
    _walk(db, sid, days, seed=11, bad={days[200]: 1.6})
    settings = dorq.DorqSettings(path=REAL_DORQ)
    run = dorq.run_dorq(db, settings, "NASDAQ", dorq.full_window(db, "NASDAQ"))
    assert dorq.ingest(db, run.records).get("dorq_bad_print") == 1
    (before,) = rc.recheck_dorq(db, settings)
    assert before.stale == 0  # the bar is still bad

    repo.delete_operator_bars(
        db, security_id=sid, trade_dates=[days[200]], note="bad print", created_by="t"
    )
    (after,) = rc.recheck_dorq(db, settings)
    assert after.stale == 1


# ---------------------------------------------------------------------------
# A second run for a night already judged
#
# On 2026-10-12 the daily ran `dq run` and fafnir-dq ran it again. The second
# dorq run took its --since from the watermark the first had just moved, so it
# reported from five sessions before *that* night, and its shadow file replaced
# the first's: `dq compare` saw a narrower night.
# ---------------------------------------------------------------------------


def _night(db, fake_dorq, tmp_path, symbol="DQRR"):
    sid = _mk(db, symbol)
    days = _sessions(db)
    _walk(db, sid, days[:300])
    _emit(fake_dorq, [_row(sid, days[296].isoformat())])
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    return sid, days, settings


@pytest.mark.integration
def test_a_second_run_for_the_same_night_judges_the_same_window(
    db, fake_dorq, tmp_path
):
    sid, days, settings = _night(db, fake_dorq, tmp_path)
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])  # the last night
    first = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert first.window.since == days[290 - dorq.SINCE_OVERLAP_SESSIONS]
    night = first.shadow_file.read_bytes()

    again = dorq.run(db, settings, "NASDAQ", shadow=True, rerun=True)
    assert again.window == first.window
    assert again.shadow_file == first.shadow_file
    assert again.shadow_file.read_bytes() == night

    # A new night reports from five sessions before this one, as it always did.
    _walk(db, sid, days[:301])
    later = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW)
    assert later.as_of == days[300]
    assert later.since == days[299 - dorq.SINCE_OVERLAP_SESSIONS]


@pytest.mark.integration
def test_a_rerun_of_the_first_night_reports_the_whole_lookback_again(
    db, fake_dorq, tmp_path
):
    _, _, settings = _night(db, fake_dorq, tmp_path)
    first = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert first.window.since is None
    again = dorq.run(db, settings, "NASDAQ", shadow=True, rerun=True)
    assert again.window == first.window


@pytest.mark.integration
def test_the_queue_run_reproduces_its_own_night(db, fake_dorq, tmp_path):
    _, days, settings = _night(db, fake_dorq, tmp_path)
    dorq.write_watermark(db, dorq.WATERMARK_QUEUE, days[290])
    first = dorq.run(db, settings, "NASDAQ", shadow=False)
    assert first.window.since == days[290 - dorq.SINCE_OVERLAP_SESSIONS]
    again = dorq.run(db, settings, "NASDAQ", shadow=False, rerun=True)
    assert again.window == first.window
    # The shadow has had no night of its own.
    assert dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW).since is None


@pytest.mark.integration
def test_a_full_run_does_not_set_a_nightly_reruns_window(db, fake_dorq, tmp_path):
    """A --full run reports from no date at all. A nightly re-run of the same date
    takes the nightly's window, not that."""
    _, days, settings = _night(db, fake_dorq, tmp_path)
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])
    nightly = dorq.run(db, settings, "NASDAQ", shadow=True)
    full = dorq.run(db, settings, "NASDAQ", shadow=True, full=True)
    assert full.window.since is None and full.backfill is None
    assert db.fetchval(
        "SELECT params->'full' FROM ops.ingestion_run ORDER BY ingestion_run_id DESC"
        " LIMIT 1"
    )
    assert dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW) == (
        nightly.window
    )


@pytest.mark.integration
def test_a_night_already_judged_is_not_judged_again(db, fake_dorq, tmp_path):
    """2026-10-31: Sharadar's SFP delta answered 503, the load stopped with no new
    session, and fafnir-dq still ran. dorq re-judged 10-29, replaced that night's
    file with one carrying the day's repairs, and its history pass doubled.

    Without --rerun a night is judged once: no run row, no file written, no
    watermark moved, no call to dorq. The SQL checks are the CLI's, not this."""
    _, days, settings = _night(db, fake_dorq, tmp_path)
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])
    first = dorq.run(db, settings, "NASDAQ", shadow=True)
    night = first.shadow_file.read_bytes()
    runs = db.fetchval("SELECT count(*) FROM ops.ingestion_run WHERE source = 'dorq'")
    calls = (fake_dorq.parent / "calls.txt").read_text().splitlines()

    _emit(fake_dorq, [])  # a re-run would now write an empty file
    again = dorq.run(db, settings, "NASDAQ", shadow=True)

    run_id = db.fetchval(
        "SELECT max(ingestion_run_id) FROM ops.ingestion_run WHERE source = 'dorq'"
    )
    assert again.judged_by["ingestion_run_id"] == run_id
    assert again.shadow_file is None and again.detected == {}
    assert first.shadow_file.read_bytes() == night
    assert (
        db.fetchval("SELECT count(*) FROM ops.ingestion_run WHERE source = 'dorq'")
        == runs
    )
    assert dorq.read_watermark(db, dorq.WATERMARK_SHADOW) == days[299]
    assert (fake_dorq.parent / "calls.txt").read_text().splitlines() == calls

    # --rerun judges it again, over the span that night's run used.
    rerun = dorq.run(db, settings, "NASDAQ", shadow=True, rerun=True)
    assert rerun.judged_by is None and rerun.window == first.window
    assert dorq.read_shadow(first.shadow_file) == []


@pytest.mark.integration
def test_a_skipped_night_leaves_nothing_out_of_the_next_nights_pass(
    db, fake_dorq, tmp_path, monkeypatch
):
    """The skip costs nothing: a security minted after the judged night, while the
    next run had no session to judge, is in the following night's history pass,
    which is measured from the last run that judged a night."""
    old, new, days, settings = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    # The judged night is days[299]. Take days[300] away for a moment, as a failed
    # load would, so the next run has nothing newer.
    db.execute("DELETE FROM core.daily_price WHERE trade_date = %s", (days[300],))
    skipped = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert skipped.judged_by is not None

    _walk(db, old, days[:301], write_from=days[300])
    _walk(db, new, days[:301], seed=3, bad={days[100]: 3.0})
    out = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert out.judged_by is None and out.window.as_of == days[300]
    assert out.backfill["security_ids"] == [new]


@pytest.mark.integration
def test_a_night_only_a_full_run_judged_is_not_judged_again(db, fake_dorq, tmp_path):
    """A --full run's file stands for its night too: a nightly on the same date,
    with nothing new loaded, leaves it in place."""
    _, days, settings = _night(db, fake_dorq, tmp_path)
    full = dorq.run(db, settings, "NASDAQ", shadow=True, full=True)
    whole = full.shadow_file.read_bytes()
    nightly = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert nightly.judged_by is not None
    assert full.shadow_file.read_bytes() == whole
    # --full itself always runs.
    assert dorq.run(db, settings, "NASDAQ", shadow=True, full=True).judged_by is None


@pytest.mark.integration
def test_a_night_only_a_full_run_judged_reports_from_five_sessions_back(
    db, fake_dorq, tmp_path
):
    _, days, settings = _night(db, fake_dorq, tmp_path)
    dorq.run(db, settings, "NASDAQ", shadow=True, full=True)
    window = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW)
    assert window.since == days[299 - dorq.SINCE_OVERLAP_SESSIONS]


# ---------------------------------------------------------------------------
# Backfill: history behind the window that is new or was rewritten
#
# CELG-RI was minted on 2026-10-13 with bars back to 2022. The SQL checks, which
# have no window, wrote ten outliers on its history that night. dorq read bars
# from 2025-09-30 and reported from 10-05, so it never judged them.
# ---------------------------------------------------------------------------


def _backfill_world(db, fake_dorq, tmp_path, monkeypatch):
    """One night judged (shadow and queue), then a security minted with years of
    history and a x3 print in it. Returns the old security, the new one, the
    sessions, and the settings."""
    monkeypatch.setenv("FAKE_DORQ_FILTER", "1")
    days = _sessions(db)
    old = _mk(db, "DQBFO")
    _walk(db, old, days[:300])
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    for endpoint, shadow in (
        (dorq.WATERMARK_SHADOW, True),
        (dorq.WATERMARK_QUEUE, False),
    ):
        dorq.write_watermark(db, endpoint, days[290])
        dorq.run(db, settings, "NASDAQ", shadow=shadow)

    new = _mk(db, "DQBFN")
    _walk(db, new, days[:301], seed=3, bad={days[100]: 3.0})
    _walk(db, old, days[:301], write_from=days[300])
    _emit(
        fake_dorq,
        [
            _row(new, days[100].isoformat()),  # the x3 print, long behind the window
            _row(new, days[150].isoformat(), check="dorq_stale_feed", code="DQ304"),
            _row(None, days[100].isoformat(), check="dorq_cohort_move", code="DQ601"),
            _row(new, days[298].isoformat()),  # inside the window: the nightly's
            _row(old, days[100].isoformat()),  # old history, not new: never judged
        ],
    )
    (fake_dorq.parent / "calls.txt").unlink(missing_ok=True)
    return old, new, days, settings


def _reports(path):
    return sorted(
        (r["check_name"], r["security_id"], r["record_key"]["trade_date"])
        for r in dorq.read_shadow(path)
    )


@pytest.mark.integration
def test_a_new_securitys_history_behind_the_window_is_judged(
    db, fake_dorq, tmp_path, monkeypatch
):
    old, new, days, settings = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    out = dorq.run(db, settings, "NASDAQ", shadow=True)
    since = days[299 - dorq.SINCE_OVERLAP_SESSIONS]
    assert out.window.since == since
    # The x3 print is reported; the pass's cohort and stale-feed rows are not.
    assert _reports(out.shadow_file) == [
        ("dorq_bad_print", new, days[100].isoformat()),
        ("dorq_bad_print", new, days[298].isoformat()),
    ]
    assert out.detected == {"dorq_bad_print": 2}
    expected = {
        "securities": 1,
        "security_ids": [new],
        "before": since.isoformat(),
        "reports": 1,
        # Minted since, so its older bars were all loaded since too.
        "reasons": {"new": 1, "loaded": 1},
        "deliberate": 1,
    }
    assert out.backfill == expected
    assert (
        db.fetchval(
            "SELECT params->'backfill' FROM ops.ingestion_run"
            " ORDER BY ingestion_run_id DESC LIMIT 1"
        )
        == expected
    )
    # The pass is the whole history of the new security alone, with no --since.
    calls = (fake_dorq.parent / "calls.txt").read_text().splitlines()
    assert len(calls) == 2
    assert "--since" in calls[0] and "--since" not in calls[1]
    sent = {
        line.split(",")[0]
        for line in (fake_dorq.parent / "stdin.csv").read_text().splitlines()[1:]
    }
    assert sent == {str(new)}

    # The next night it is not new.
    _walk(db, old, days[:302], write_from=days[301])
    _walk(db, new, days[:302], seed=3, bad={days[100]: 3.0}, write_from=days[301])
    nxt = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert nxt.backfill["securities"] == 0
    assert len((fake_dorq.parent / "calls.txt").read_text().splitlines()) == 3


@pytest.mark.integration
def test_a_rerun_of_the_night_keeps_the_pass(db, fake_dorq, tmp_path, monkeypatch):
    """A re-run measures "new" from the night before, not from the first run of
    the same night, which would leave the pass empty and the file without it."""
    _, new, _, settings = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    first = dorq.run(db, settings, "NASDAQ", shadow=True)
    night = first.shadow_file.read_bytes()
    again = dorq.run(db, settings, "NASDAQ", shadow=True, rerun=True)
    assert again.backfill["security_ids"] == [new]
    assert again.shadow_file.read_bytes() == night


@pytest.mark.integration
def test_the_queue_run_takes_the_pass_too(db, fake_dorq, tmp_path, monkeypatch):
    _, new, days, settings = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    out = dorq.run(db, settings, "NASDAQ", shadow=False)
    assert out.flagged == {"dorq_bad_print": 2}
    assert out.backfill["security_ids"] == [new]
    assert {
        r["d"]
        for r in db.fetchall(
            "SELECT record_key->>'trade_date' AS d FROM ops.data_quality_flag"
            " WHERE security_id = %s",
            (new,),
        )
    } == {days[100].isoformat(), days[298].isoformat()}


@pytest.mark.integration
def test_over_the_cap_the_pass_judges_none_and_says_which_it_left_out(
    db, fake_dorq, tmp_path, monkeypatch, caplog
):
    import dataclasses

    _, new, days, settings = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    settings = dataclasses.replace(settings, backfill_max=0)
    monkeypatch.setattr(dorq.logger, "propagate", True)
    with caplog.at_level("WARNING"):
        out = dorq.run(db, settings, "NASDAQ", shadow=True)
    assert "dorq_backfill_max" in caplog.text
    assert out.backfill["securities"] == 1
    assert out.backfill["security_ids"] == []
    assert out.backfill["left_out"] == [new]
    assert _reports(out.shadow_file) == [("dorq_bad_print", new, days[298].isoformat())]
    assert len((fake_dorq.parent / "calls.txt").read_text().splitlines()) == 1


@pytest.mark.integration
def test_over_the_cap_deliberate_rewrites_go_first_then_the_most_bars(
    db, fake_dorq, tmp_path, monkeypatch
):
    """DE-24: a capped pass takes an operator's or a correction's rewrite before a
    vendor's own revisions, and among those the security with most bars written."""
    import dataclasses

    days = _sessions(db)
    few, many, edited = (_mk(db, n) for n in ("DQCPF", "DQCPM", "DQCPE"))
    for i, sid in enumerate((few, many, edited)):
        _walk(db, sid, days[:300], seed=i + 1)
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])
    dorq.run(db, settings, "NASDAQ", shadow=True)

    for i, sid in enumerate((few, many, edited)):
        _walk(db, sid, days[:301], seed=i + 1, write_from=days[300])
    _walk(db, few, days[:45], seed=1, write_from=days[40])  # 5 older bars
    _walk(db, many, days[:300], seed=2, write_from=days[10])
    repo.delete_operator_bars(
        db, security_id=edited, trade_dates=[days[50]], note="bad", created_by="t"
    )

    window = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW)
    order = dorq.rewritten(db, dorq.WATERMARK_SHADOW, window)
    assert [c.security_id for c in order] == [edited, many, few]
    assert order[0].reasons == {"override"} and order[0].deliberate
    assert order[1].reasons == {"loaded"} and not order[1].deliberate
    assert order[1].bars > order[2].bars > 0

    capped = dataclasses.replace(settings, backfill_max=2)
    out = dorq.run(db, capped, "NASDAQ", shadow=True)
    assert out.backfill["security_ids"] == [edited, many]
    assert out.backfill["left_out"] == [few]
    assert out.backfill["reasons"] == {"override": 1, "loaded": 2}
    assert out.backfill["deliberate"] == 1


@pytest.mark.integration
def test_a_vendor_rewrite_behind_the_window_puts_its_security_in_the_pass(
    db, fake_dorq, tmp_path
):
    """DE-24 (#273): on 2026-11-20 `vendor correct` rewrote 351 securities'
    histories and the next night's pass took none of them. A correction, its
    revert, a merge and a re-pull of older bars each put the security in."""
    days = _sessions(db)
    names = ("DQVCC", "DQVCR", "DQVMS", "DQVMV", "DQVRP", "DQVQT", "DQVWN")
    corrected, reverted, survivor, victim, repulled, quiet, inside = (
        _mk(db, n) for n in names
    )
    for i, sid in enumerate((corrected, reverted, survivor, quiet, inside, repulled)):
        _walk(db, sid, days[:300], seed=i + 1)
    # A duplicate holding an older era the survivor lacks.
    _walk(db, victim, days[:300], seed=4)
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date >= %s",
        (victim, days[60]),
    )
    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date < %s",
        (survivor, days[60]),
    )
    # A correction made before the last night, reverted after it.
    old_bar = repo.stored_bars(db, reverted, days[30], days[30])[0]
    repo.upsert_daily_prices(
        db,
        [{**old_bar, "security_id": reverted, "volume": 7}],
        source="sharadar",
        correct=True,
        reason="reconcile_divergence",
    )
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])
    dorq.run(db, settings, "NASDAQ", shadow=True)

    for i, sid in enumerate((corrected, reverted, survivor, quiet, inside, repulled)):
        _walk(db, sid, days[:301], seed=i + 1, write_from=days[300])
    # vendor correct: another vendor's bars over a window of FMP's.
    bars = repo.stored_bars(db, corrected, days[20], days[25])
    repo.upsert_daily_prices(
        db,
        [{**b, "security_id": corrected, "volume": 9} for b in bars],
        source="sharadar",
        correct=True,
        reason="reconcile_divergence",
    )
    # The revert of the older correction: its old row back, its old loaded_at.
    db.execute(
        "UPDATE ops.vendor_correction SET reverted_at = now(), reverted_by = 't'"
        " WHERE security_id = %s",
        (reverted,),
    )
    db.execute(
        "UPDATE core.daily_price SET loaded_at = now() - interval '30 days'"
        " WHERE security_id = %s",
        (reverted,),
    )
    # A merge: the victim's older era moves onto the survivor.
    report = repo.merge_security(db, victim_id=victim, survivor_id=survivor, force=True)
    assert report.bars_moved == 60
    # A re-pull of one security's whole history.
    _walk(db, repulled, days[:301], seed=6)
    # A bar rewritten inside the window: the nightly run judges it itself.
    _walk(db, inside, days[:301], seed=5, write_from=days[296])

    window = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW)
    found = {
        c.security_id: c for c in dorq.rewritten(db, dorq.WATERMARK_SHADOW, window)
    }
    assert set(found) == {corrected, reverted, survivor, repulled}
    assert found[corrected].reasons == {"correction", "loaded"}
    assert found[corrected].bars == len(bars)
    assert found[reverted].reasons == {"correction"}
    assert found[survivor].reasons == {"merge"}
    assert found[repulled].reasons == {"loaded"}
    assert found[repulled].bars == len([d for d in days[:301] if d < window.since])
    merge = db.fetchone(
        "SELECT params, window_from, rows_inserted FROM ops.ingestion_run"
        " WHERE source = 'operator' AND endpoint = %s",
        (repo.MERGE_BARS_ENDPOINT,),
    )
    assert merge["params"]["survivor_id"] == survivor
    assert merge["params"]["victim_id"] == victim
    assert merge["window_from"] == days[0] and merge["rows_inserted"] == 60


@pytest.mark.integration
def test_an_operator_rewrite_behind_the_window_puts_its_security_in_the_pass(
    db, fake_dorq, tmp_path
):
    days = _sessions(db)
    names = ("DQOPR", "DQOPD", "DQOPS", "DQOPT", "DQOPV", "DQOPQ")
    rescaled, deleted, source, dest, revoked, quiet = (_mk(db, n) for n in names)
    for i, sid in enumerate((rescaled, deleted, source, dest, revoked, quiet)):
        _walk(db, sid, days[:300], seed=i + 1)

    def override(sid, day, detail="{}"):
        return db.fetchval(
            "INSERT INTO ops.operator_override (security_id, target, key_date,"
            " operation, detail, note, created_by)"
            " VALUES (%s, 'daily_price', %s, 'delete', %s::jsonb, 'n', 't')"
            " RETURNING override_id",
            (sid, day, detail),
        )

    # Made before the last night: already judged.
    undone = override(revoked, days[20])
    override(quiet, days[21])
    settings = dorq.DorqSettings(path=str(fake_dorq), shadow_dir=str(tmp_path / "sh"))
    dorq.write_watermark(db, dorq.WATERMARK_SHADOW, days[290])
    dorq.run(db, settings, "NASDAQ", shadow=True)

    # Since: an era rescaled, long behind the window.
    olds = repo.stored_bars(db, rescaled, days[10], days[12])
    repo.replace_operator_bars(
        db,
        security_id=rescaled,
        kind="rescale",
        params={"price_factor": "10", "volume_factor": "0.1"},
        changes=[
            (o, {**o, **{k: o[k] * 10 for k in ("open", "high", "low", "close")}})
            for o in olds
        ],
        note="cents era",
        created_by="t",
    )
    # A bar deleted inside the window: the nightly run judges that itself.
    repo.delete_operator_bars(
        db, security_id=deleted, trade_dates=[days[298]], note="bad", created_by="t"
    )
    # History moved from one security to another: both sides changed.
    override(source, days[30], json.dumps({"split": {"destination_security_id": dest}}))
    # An older edit taken back.
    db.execute(
        "UPDATE ops.operator_override SET revoked_at = now(), revoked_by = 't'"
        " WHERE override_id = %s",
        (undone,),
    )
    _walk(db, quiet, days[:301], seed=6, write_from=days[300])  # the next session

    window = dorq.nightly_window(db, "NASDAQ", 260, dorq.WATERMARK_SHADOW)
    assert dorq.backfill_securities(db, dorq.WATERMARK_SHADOW, window) == sorted(
        [rescaled, source, dest, revoked]
    )
    # Its own endpoint: the queue has had no night, so nothing is "since" it.
    assert dorq.backfill_securities(db, dorq.WATERMARK_QUEUE, window) == []


@pytest.mark.integration
def test_cli_says_what_the_pass_judged(db, fake_dorq, tmp_path, monkeypatch):
    _, _, _, _ = _backfill_world(db, fake_dorq, tmp_path, monkeypatch)
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n'
        f'[dq]\ndorq_path = "{fake_dorq}"\ndorq_shadow_dir = "{tmp_path / "sh"}"\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    result = CliRunner().invoke(
        cli.main, ["--config", str(rc), "dq", "run", "--engine", "dorq"]
    )
    assert result.exit_code == 0, result.output
    assert "backfill: 1 security with history before" in result.output
    assert "1 violation, included above" in result.output
