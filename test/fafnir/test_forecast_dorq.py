"""dorq on the forecast outputs (VM-A10, fafnir#367; ADR 0042 §5).

Three parts:

* the profile, ``etc/dorq-forecast.toml.example``, on SYNTHETIC EWMA volatility
  series carrying spike S3's fault set (the test strategy's item 11): the ×100
  value and era, the zero and negative values and the ×5 spike are caught at error,
  the clean series raise nothing at warn or above, and the stale run and the single
  missing session are asserted as **misses**, so this test changes when dorq ships
  issues D1 and D2 (dorq#71, #72) and the interim checks retire with them. These run
  the binary ``FAFNIR_TEST_DORQ`` names and are skipped without it;
* the pass (:mod:`fafnir.dq.dorq_forecasts`) on norn's golden run, loaded, with a
  *fake* dorq that records what it was given and prints canned rows: the export,
  the namespace, the run's row, the watermark, and a failure that is a warning;
* the selectors the dorq efficacy study and the labels use (``fafnir.dq.labels``,
  ``recheck_dorq``, ``fafnir.dq.audit``, ``compare``, ``sample``), held to drawing
  none of the namespace's flags or files.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import inspect
import json
import math
import os
import random
import re
import stat
import subprocess
import sys
from pathlib import Path
from test.duk.factor_support import factor_calendar, factor_loaded  # noqa: F401
from test.fafnir import forecast_artifact_fixture as F
from test.fafnir.test_forecast_load import _sync, fdb, load, store  # noqa: F401

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.dq import checks
from fafnir.dq import dorq as engine
from fafnir.dq import dorq_forecasts as fdq

REPO = Path(__file__).resolve().parents[2]
PROFILE = REPO / "etc" / "dorq-forecast.toml.example"
REAL_DORQ = os.environ.get("FAFNIR_TEST_DORQ", "")
real_dorq = pytest.mark.skipif(
    not REAL_DORQ, reason="set FAFNIR_TEST_DORQ to a dorq binary to run"
)

# ---------------------------------------------------------------------------
# The namespace, without a database
# ---------------------------------------------------------------------------


def test_series_key_round_trips():
    key = fdq.series_key(1001, "sec_vol_ewma", "us_vol_v1.1")
    assert key == "1001/sec_vol_ewma/us_vol_v1.1"
    assert fdq.parse_series_key(key) == (1001, "sec_vol_ewma", "us_vol_v1.1")


def test_a_dorq_row_becomes_the_forecast_namespace():
    row = {
        "security_id": "1001/sec_vol_ewma/us_vol_v1.1",
        "table_name": "security_state",
        "record_key": {"trade_date": "2024-10-16"},
        "check_name": "dorq_bad_print",
        "severity": "error",
        "detail": {"code": "DQ201", "p_error": 0.99},
    }
    out = fdq.to_queue(row)
    assert out == {
        "security_id": 1001,
        "table_name": "security_state",
        "record_key": {
            "model": "us_vol_v1.1",
            "series": "sec_vol_ewma",
            "origin": "2024-10-16",
        },
        "check_name": "forecast_dorq_bad_print",
        "severity": "error",
        "detail": {
            "code": "DQ201",
            "p_error": 0.99,
            "series_key": "1001/sec_vol_ewma/us_vol_v1.1",
        },
    }
    # A cohort row (no series) keeps a null security and its date as the origin.
    cohort = fdq.to_queue(
        {
            "security_id": None,
            "record_key": {"trade_date": "2024-10-16", "ratio": "2:1"},
            "check_name": "dorq_cohort_gap",
            "severity": "warn",
        }
    )
    assert cohort["security_id"] is None
    assert cohort["record_key"] == {"origin": "2024-10-16", "ratio": "2:1"}
    with pytest.raises(engine.DorqError):
        fdq.check_name("bad_print")


def test_the_output_directory_is_never_inside_the_shadow_directory(tmp_path):
    shadow = tmp_path / "dorq-shadow"
    assert fdq.check_output_dir(str(tmp_path / "forecast-dq"), str(shadow)) is None
    for inside in (shadow, shadow / "forecast", shadow / "statements" / "x"):
        assert "inside [dq] dorq_shadow_dir" in fdq.check_output_dir(
            str(inside), str(shadow)
        )


# ---------------------------------------------------------------------------
# The profile on S3's fault set (the real binary)
# ---------------------------------------------------------------------------
SESSIONS = 1000
FAULT_AT = 500
KEY = "1003/sec_vol_ewma/s3.1"


def _weekdays(n: int) -> list[dt.date]:
    out, d = [], dt.date(2019, 1, 2)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _ewma_vol(seed: int, n: int) -> list[float]:
    """√(252 σ²) of an EWMA(0.94) variance over GARCH(1,1) returns: S3's series."""
    r = random.Random(seed)
    lam, var, h, out = 0.94, 0.25**2 / 252, 0.25**2 / 252, []
    for _ in range(n):
        z = r.gauss(0, 1) * (1.6 if r.random() < 0.02 else 1.0)
        ret = math.sqrt(h) * z
        h = 2e-6 + 0.08 * ret * ret + 0.9 * h
        var = lam * var + (1 - lam) * ret * ret
        out.append(math.sqrt(252 * var))
    return out


def _judge(tmp_path, series: dict[str, list], drop=()) -> list[dict]:
    """dorq with the committed profile on ``series`` (weekday sessions, a calendar
    file of weekdays), at warn and above as the profile says."""
    days = _weekdays(SESSIONS)
    data, cal = tmp_path / "in.csv", tmp_path / "cal.csv"
    with data.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(fdq.COLUMNS)
        for key, values in series.items():
            for i, (day, v) in enumerate(zip(days, values)):
                if (key, i) not in drop:
                    w.writerow([key, day.isoformat(), repr(v)])
    with cal.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["exchange_code", "trade_date", "is_open"])
        d = days[0]
        while d <= days[-1]:
            w.writerow(["TEST", d.isoformat(), str(d.weekday() < 5).lower()])
            d += dt.timedelta(days=1)
    done = subprocess.run(
        [REAL_DORQ, "check", "--config", str(PROFILE), str(data), "--format",
         "fafnir", "--exit-zero", "--calendar-file", str(cal),
         "--calendar-exchange", "TEST"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines() if line.strip()]


@pytest.fixture(scope="module")
def clean_series():
    return {f"{1000 + k}/sec_vol_ewma/s3.1": _ewma_vol(k, SESSIONS) for k in range(20)}


@real_dorq
def test_profile_keys_are_dorqs():
    done = subprocess.run(
        [REAL_DORQ, "config", "show", "--config", str(PROFILE)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    shown = done.stdout
    for line in ("kind = \"point\"", "positive_point_series = true",
                 "bounds = [0.01, 3]", "transform = \"log\"",
                 "frequency = \"daily\"", "name = \"XNYS\""):  # fmt: skip
        assert line in shown, line


@real_dorq
def test_clean_series_raise_nothing_at_warn(tmp_path, clean_series):
    assert _judge(tmp_path, clean_series) == []


def _faulted(clean_series, change) -> dict:
    values = list(clean_series[KEY])
    change(values)
    return {KEY: values}


def _at_error(rows) -> set[tuple[str, str]]:
    return {
        (r["check_name"], r["record_key"]["trade_date"])
        for r in rows
        if r["severity"] == "error"
    }


DAY = _weekdays(SESSIONS)[FAULT_AT].isoformat()


@real_dorq
@pytest.mark.parametrize(
    "fault, caught",
    [
        ("x100_value", {("dorq_bad_print", DAY), ("dorq_out_of_bounds", DAY)}),
        ("zero", {("dorq_non_positive", DAY), ("dorq_out_of_bounds", DAY)}),
        ("negative", {("dorq_non_positive", DAY), ("dorq_out_of_bounds", DAY)}),
        ("spike_x5", {("dorq_bad_print", DAY)}),
    ],
)
def test_value_faults_are_caught_at_error(tmp_path, clean_series, fault, caught):
    def change(v):
        v[FAULT_AT] = {
            "x100_value": v[FAULT_AT] * 100,
            "zero": 0.0,
            "negative": -v[FAULT_AT],
            "spike_x5": v[FAULT_AT] * 5,
        }[fault]

    rows = _judge(tmp_path, _faulted(clean_series, change))
    assert caught <= _at_error(rows), rows


@real_dorq
def test_a_x100_era_is_caught_at_error(tmp_path, clean_series):
    def change(v):
        for i in range(400, 460):
            v[i] *= 100

    rows = _judge(tmp_path, _faulted(clean_series, change))
    days = _weekdays(SESSIONS)
    bounds = {d for c, d in _at_error(rows) if c == "dorq_out_of_bounds"}
    # One finding a value (dorq#75 asks for one a run).
    assert bounds == {days[i].isoformat() for i in range(400, 460)}


@real_dorq
def test_a_stale_run_is_missed(tmp_path, clean_series):
    """dorq#71 (D1): DQ5xx is for bars only. forecast_stale_run is fafnir's until
    dorq ships it; when this fails, retire the interim check (ADR 0042 §4)."""

    def change(v):
        for i in range(FAULT_AT + 1, FAULT_AT + 11):
            v[i] = v[FAULT_AT]

    assert _judge(tmp_path, _faulted(clean_series, change)) == []


@real_dorq
def test_a_single_missing_session_is_missed(tmp_path, clean_series):
    """dorq#72 (D2): a missing session is a prior, at info. forecast_missing_session
    is fafnir's until dorq ships a complete coverage mode."""
    rows = _judge(tmp_path, {KEY: clean_series[KEY]}, drop={(KEY, FAULT_AT)})
    assert rows == []


# ---------------------------------------------------------------------------
# The pass on the golden run (a fake dorq)
# ---------------------------------------------------------------------------
_FAKE = """#!{python}
import os, sys, pathlib
here = pathlib.Path(__file__).parent
if "--version" in sys.argv:
    print(os.environ.get("FAKE_DORQ_VERSION") or "0.19.0")
    sys.exit(0)
args = sys.argv[1:]
(here / "args.txt").write_text("\\n".join(args))
(here / "input.csv").write_bytes(pathlib.Path(args[3]).read_bytes())
if os.environ.get("FAKE_DORQ_FAIL"):
    sys.stderr.write(os.environ["FAKE_DORQ_FAIL"] + "\\n")
    sys.exit(2)
rows = os.environ.get("FAKE_DORQ_ROWS")
if rows:
    sys.stdout.write(pathlib.Path(rows).read_text())
"""


@pytest.fixture()
def fake_dorq(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "dorq"
    path.parent.mkdir()
    path.write_text(_FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    rows = tmp_path / "rows.jsonl"
    rows.write_text("")
    monkeypatch.setenv("FAKE_DORQ_ROWS", str(rows))
    for name in ("FAKE_DORQ_FAIL", "FAKE_DORQ_VERSION"):
        monkeypatch.delenv(name, raising=False)
    return path


def _settings(tmp_path, dorq_path) -> tuple:
    profile = tmp_path / "dorq-forecast.toml"
    profile.write_text(PROFILE.read_text())
    settings = engine.DorqSettings(
        path=str(dorq_path),
        shadow_dir=str(tmp_path / "dorq-shadow"),
        work_dir=str(tmp_path / "dorq-work"),
    )
    fsettings = fdq.ForecastDorqSettings(
        enabled=True,
        config=str(profile),
        output_dir=str(tmp_path / "forecast-dq"),
        lookback_sessions=60,
    )
    return settings, fsettings


ORIGINS = F.origins()
AS_OF = ORIGINS[200]  # 2024-10-16
SID = 1001


@pytest.fixture()
def golden(fdb, load):  # noqa: F811
    _sync(fdb)
    result = load("golden_vol.1")
    assert result.status == "loaded", result.message
    # Production, as `fafnir forecast promote` would leave it (its evidence aside).
    fdb.execute("ALTER TABLE forecast.model_def DISABLE TRIGGER USER")
    fdb.execute(
        "UPDATE forecast.model_def SET status = 'production', promoted_at = now()"
    )
    fdb.execute("ALTER TABLE forecast.model_def ENABLE TRIGGER USER")
    _clear(fdb)
    yield fdb
    _clear(fdb)


def _clear(db):
    db.execute(
        "DELETE FROM ops.data_quality_flag WHERE check_name LIKE 'forecast\\_dorq\\_%%'"
    )
    db.execute("DELETE FROM ops.ingestion_run WHERE endpoint = %s", (fdq.ENDPOINT,))
    db.execute(
        "DELETE FROM ops.load_watermark WHERE source = 'dorq' AND endpoint = %s",
        (fdq.ENDPOINT,),
    )


def _rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _finding(series: str, day: dt.date, check="dorq_bad_print", sid=SID) -> dict:
    return {
        "security_id": f"{sid}/{series}/golden_vol.1",
        "table_name": "security_state",
        "record_key": {"trade_date": day.isoformat()},
        "check_name": check,
        "severity": "error",
        "detail": {"code": "DQ201", "dorq": {"config_hash": "abc123"}},
    }


@pytest.mark.integration
def test_the_pass_exports_annualized_volatility_and_flags_in_its_namespace(
    golden, store, fake_dorq, tmp_path  # noqa: F811
):
    _rows(tmp_path / "rows.jsonl", [_finding("sec_vol_ewma", AS_OF)])
    settings, fsettings = _settings(tmp_path, fake_dorq)
    out = fdq.run(golden, store, settings, fsettings, AS_OF)
    assert out.status == "ok", out.warning
    assert out.models == ["golden_vol.1"]
    assert out.window_from == ORIGINS[200 - 59] and out.since == out.window_from

    args = (fake_dorq.parent / "args.txt").read_text().splitlines()
    assert args[:3] == ["check", "--config", fsettings.config]
    assert "--isolated" not in args
    assert args[args.index("--calendar-exchange") + 1] == "NYSE"
    assert args[args.index("--as-of") + 1] == AS_OF.isoformat()
    assert args[args.index("--since") + 1] == out.since.isoformat()

    # The input: every daily series of every security, √(252 σ²), designated rows.
    sent = list(csv.DictReader((fake_dorq.parent / "input.csv").open()))
    assert list(sent[0]) == list(fdq.COLUMNS)
    keys = {r["series_key"] for r in sent}
    assert f"{SID}/sec_vol_ewma/golden_vol.1" in keys
    assert {k.split("/")[1] for k in keys} >= {"sec_vol_ewma", "sec_vol_garch_t"}
    assert {r["origin_date"] for r in sent} <= {d.isoformat() for d in ORIGINS}
    assert max(r["origin_date"] for r in sent) == AS_OF.isoformat()
    mine = [r for r in sent if r["series_key"] == f"{SID}/sec_vol_ewma/golden_vol.1"
            and r["origin_date"] == AS_OF.isoformat()]  # fmt: skip
    assert len(mine) == 1
    var = _stored_var(golden, store, SID, AS_OF, "sec_vol_ewma__var_h1")
    assert float(mine[0]["annual_vol"]) == pytest.approx(math.sqrt(252 * var))

    # The file and the queue: forecast_dorq_<check>, keyed by model, series, origin.
    assert out.output_file == Path(fsettings.output_dir) / f"{AS_OF}.jsonl"
    (row,) = [json.loads(x) for x in out.output_file.read_text().splitlines()]
    assert row["check_name"] == "forecast_dorq_bad_print"
    meta = json.loads(fdq.meta_path(out.output_file).read_text())
    assert meta["dorq_config_hash"] == "abc123" and meta["status"] == "ok"
    flags = golden.fetchall(
        "SELECT security_id, table_name, record_key, check_name, severity,"
        " ingestion_run_id FROM ops.data_quality_flag"
        " WHERE check_name LIKE 'forecast\\_dorq\\_%%'"
    )
    assert flags == [
        {
            "security_id": SID,
            "table_name": "security_state",
            "record_key": {
                "model": "golden_vol.1",
                "series": "sec_vol_ewma",
                "origin": AS_OF.isoformat(),
            },
            "check_name": "forecast_dorq_bad_print",
            "severity": "error",
            "ingestion_run_id": out.ingestion_run_id,
        }
    ]
    assert out.flagged == {"forecast_dorq_bad_print": 1}

    # The run's row and the watermark.
    run = golden.fetchone(
        "SELECT source, endpoint, status, rows_inserted, params"
        " FROM ops.ingestion_run WHERE ingestion_run_id = %s",
        (out.ingestion_run_id,),
    )
    assert (run["source"], run["endpoint"], run["status"]) == (
        "dorq", "forecast-dq", "success"
    )  # fmt: skip
    assert run["rows_inserted"] == 1
    assert run["params"]["dorq_version"] == "0.19.0"
    assert engine.read_watermark(golden, fdq.ENDPOINT) == AS_OF

    # The next night reports from the session after the watermark, less the overlap;
    # the condition still open is not written again.
    nxt = ORIGINS[201]
    again = fdq.run(golden, store, settings, fsettings, nxt)
    assert again.status == "ok", again.warning
    assert again.since == ORIGINS[201 - fdq.OVERLAP_SESSIONS]
    assert again.flagged == {}


def _stored_var(db, store, sid, origin, column) -> float:  # noqa: F811
    from fafnir.db import repository as repo

    (model,) = repo.forecast_designated_models(db)
    run_id = repo.forecast_designated(db, model["model_id"])[origin]
    for p in repo.forecast_partitions(db, model["model_id"]):
        if p["dataset"] == "security_state" and p["run_id"] == run_id:
            t = pq.read_table(store.published(p["path"])).to_pylist()
            for r in t:
                if r["security_id"] == sid and r["origin_date"] == origin:
                    return r[column]
    raise AssertionError("no stored row")


@pytest.mark.integration
def test_a_dorq_failure_is_a_warning(
    golden, store, fake_dorq, tmp_path, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("FAKE_DORQ_FAIL", "config: unknown key 'bounds2'")
    settings, fsettings = _settings(tmp_path, fake_dorq)
    out = fdq.run(golden, store, settings, fsettings, AS_OF)
    assert out.status == "failed"
    assert "unknown key 'bounds2'" in out.warning
    run = golden.fetchone(
        "SELECT status, error_message FROM ops.ingestion_run WHERE ingestion_run_id = %s",
        (out.ingestion_run_id,),
    )
    assert run["status"] == "failed" and "bounds2" in run["error_message"]
    assert engine.read_watermark(golden, fdq.ENDPOINT) is None
    assert not Path(fsettings.output_dir).exists()


@pytest.mark.integration
def test_an_old_dorq_a_missing_profile_and_no_dorq_are_warnings(
    golden, store, fake_dorq, tmp_path, monkeypatch  # noqa: F811
):
    settings, fsettings = _settings(tmp_path, fake_dorq)
    monkeypatch.setenv("FAKE_DORQ_VERSION", "0.17.2")
    out = fdq.run(golden, store, settings, fsettings, AS_OF)
    assert out.status == "failed" and "0.18.0" in out.warning
    monkeypatch.delenv("FAKE_DORQ_VERSION")
    gone = fdq.ForecastDorqSettings(
        enabled=True, config=str(tmp_path / "nope.toml"),
        output_dir=fsettings.output_dir, lookback_sessions=60,
    )  # fmt: skip
    out = fdq.run(golden, store, settings, gone, AS_OF)
    assert out.status == "failed" and "is not a file" in out.warning
    missing = engine.DorqSettings(path=str(tmp_path / "no-dorq"),
                                  shadow_dir=settings.shadow_dir)  # fmt: skip
    out = fdq.run(golden, store, missing, fsettings, AS_OF)
    assert out.status == "failed" and "not runnable" in out.warning
    inside = fdq.ForecastDorqSettings(
        enabled=True, config=fsettings.config,
        output_dir=str(Path(settings.shadow_dir) / "forecast"), lookback_sessions=60,
    )  # fmt: skip
    out = fdq.run(golden, store, settings, inside, AS_OF)
    assert out.status == "failed" and "inside [dq] dorq_shadow_dir" in out.warning
    assert (
        fdq.run(golden, store, settings, fdq.ForecastDorqSettings(), AS_OF).status
        == "disabled"
    )


@pytest.mark.integration
def test_the_command_exits_0_on_a_dorq_failure(
    golden, store, fake_dorq, tmp_path, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("FAKE_DORQ_FAIL", "boom")
    settings, fsettings = _settings(tmp_path, fake_dorq)
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{golden.dsn}"\n'
        f'[dq]\ndorq_path = "{fake_dorq}"\ndorq_shadow_dir = "{settings.shadow_dir}"\n'
        f'dorq_work_dir = "{settings.work_dir}"\n'
        f'[forecast]\nstore_dir = "{store.root}"\ndorq_enabled = true\n'
        f'dorq_config = "{fsettings.config}"\ndq_output_dir = "{fsettings.output_dir}"\n'
    )
    monkeypatch.delenv("FAFNIR_DORQ_PATH", raising=False)
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    result = CliRunner().invoke(
        cli.main,
        ["--config", str(rc), "forecast", "dq", "--as-of", str(AS_OF), "--json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    out = json.loads(result.output[result.output.index("{\n") :])  # after the log
    assert out["dorq"]["status"] == "failed" and "boom" in out["dorq"]["warning"]
    assert list(out["sql"]) == list(checks.FORECAST_CHECKS)


@real_dorq
@pytest.mark.integration
def test_the_real_dorq_on_the_golden_run(golden, store, tmp_path):  # noqa: F811
    """The committed profile runs on the golden run's series, and the clean run
    raises nothing at warn or above (S3's clean result)."""
    settings, fsettings = _settings(tmp_path, REAL_DORQ)
    out = fdq.run(golden, store, settings, fsettings, ORIGINS[-1])
    assert out.status == "ok", out.warning
    assert out.series > 0 and out.values > 0
    assert out.detected == {}, out.output_file.read_text()[:2000]


# ---------------------------------------------------------------------------
# The selectors never draw the namespace
# ---------------------------------------------------------------------------
SELECTOR_MODULES = (
    "fafnir.dq.labels",
    "fafnir.dq.recheck",
    "fafnir.dq.audit",
    "fafnir.dq.compare",
    "fafnir.dq.compare_statements",
    "fafnir.dq.sample",
)
#: Every name the namespace can take: dorq's checks, prefixed.
NAMESPACE = [fdq.CHECK_PREFIX + "dorq_" + n for n in (
    "bad_print", "out_of_bounds", "non_positive", "scale_shift", "coverage_gap",
    "cohort_gap", "stale_run", "stale_feed",
)]  # fmt: skip


def _like(pattern: str) -> re.Pattern:
    """SQL LIKE (with ``\\`` escapes) as a regular expression."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            out += re.escape(pattern[i + 1])
            i += 2
            continue
        out += ".*" if c == "%" else "." if c == "_" else re.escape(c)
        i += 1
    return re.compile(out + r"\Z", re.S)


def _strings(module) -> list[str]:
    tree = ast.parse(inspect.getsource(module))
    return [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


@pytest.mark.parametrize("name", SELECTOR_MODULES)
def test_no_selector_pattern_matches_the_namespace(name):
    """Every LIKE a selector writes, and every prefix it tests, misses
    forecast_dorq_<check> (ADR 0042 §5)."""
    module = __import__(name, fromlist=["_"])
    patterns = []
    for text in _strings(module):
        for m in re.finditer(r"LIKE\s+'((?:[^']|'')*)'", text, re.I):
            patterns.append(m.group(1).replace("%%", "%"))
    for pat in patterns:
        rx = _like(pat)
        assert not any(rx.match(n) for n in NAMESPACE), (name, pat)
    source = inspect.getsource(module)
    for prefix in re.findall(r"startswith\(\s*\"([^\"]*)\"", source):
        assert not any(n.startswith(prefix) for n in NAMESPACE), (name, prefix)


def test_no_selector_list_names_the_namespace():
    from fafnir.dq import compare as cmp
    from fafnir.dq import compare_statements as cst
    from fafnir.dq import labels

    for names in (cmp.SUCCESSORS, cst.SUCCESSORS, labels.ACCEPTED_AS_VENDOR_ERROR,
                  engine.CROSS_SECTIONAL_CHECKS, engine.REKEYED_CHECKS):  # fmt: skip
        assert not [n for n in names if n.startswith(fdq.CHECK_PREFIX)]


def test_no_shadow_reader_finds_the_output_files(tmp_path):
    """dq compare, sample and audit read <dorq_shadow_dir>/*.jsonl and
    statements/*.jsonl; the forecast files are elsewhere, and may not be inside."""
    from fafnir.dq import compare as cmp
    from fafnir.dq import dorq_statements

    shadow = tmp_path / "dorq-shadow"
    shadow.mkdir()
    out = tmp_path / "forecast-dq"
    out.mkdir()
    (out / "2024-10-16.jsonl").write_text("{}\n")
    assert cmp.latest_shadow_file(str(shadow)) is None
    settings = engine.DorqSettings(shadow_dir=str(shadow))
    assert not list(dorq_statements.shadow_dir(settings).glob("*.jsonl"))
    assert fdq.check_output_dir(str(out), str(shadow)) is None
    assert fdq.check_output_dir(str(shadow / "forecast"), str(shadow))


@pytest.mark.integration
def test_the_queue_selectors_draw_none_of_the_flags(golden):
    """With open and closed forecast_dorq_ flags in the queue (keyed adversarially,
    with a trade_date too), the labels, the rerun-and-negate set and the audit's SQL
    flags are what they were without them."""
    from fafnir.dq import audit, labels, recheck

    night = audit.Night(
        domain="bars", shadow_file=Path("unused.jsonl"), as_of=dt.date(2024, 10, 16)
    )

    def drawn():
        export = labels.build(golden)
        return (
            json.dumps([export.labels, export.restore, export.restore_actions],
                       default=str, sort_keys=True),
            recheck.open_dorq_checks(golden),
            sorted(f["dq_flag_id"] for f in audit._bars_sql_flags(golden, night)),
        )  # fmt: skip

    before = drawn()
    key = {"model": "golden_vol.1", "series": "sec_vol_ewma", "origin": "2024-10-16",
           "trade_date": "2024-10-16"}  # fmt: skip
    for i, name in enumerate(NAMESPACE):
        golden.execute(
            "INSERT INTO ops.data_quality_flag (security_id, table_name, record_key,"
            " check_name, severity, detail, detected_at, resolved_at)"
            " VALUES (%s, 'security_state', %s::jsonb, %s, 'error', '{}', now(),"
            " CASE WHEN %s THEN now() END)",
            (SID, json.dumps(key), name, i % 2 == 0),
        )
    assert drawn() == before
