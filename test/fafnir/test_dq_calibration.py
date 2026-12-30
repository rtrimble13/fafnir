"""`fafnir dq export-calibration`: the input of a refit of dorq's bars settings.

SYNTHETIC bars throughout. The last test runs the command it prints with the dorq
``FAFNIR_TEST_DORQ`` names, and is skipped without one.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import random
import shlex
import stat
import subprocess
import sys

import pytest
from click.testing import CliRunner

from fafnir import cli
from fafnir.db import repository as repo
from fafnir.dq import calibration
from fafnir.dq import labels as lb

D = dt.date
REAL_DORQ = os.environ.get("FAFNIR_TEST_DORQ", "")

_FAKE = """#!{python}
print("0.29.0")
"""


def _mk(db, symbol, name=None):
    repo.ensure_exchange(db, "NASDAQ", "Nasdaq", "US")
    return repo.upsert_security(
        db,
        primary_symbol=symbol,
        company_name=name or f"{symbol} Inc",
        asset_type="equity",
        exchange_code="NASDAQ",
    )


def _sessions(db, n, start=D(2022, 1, 3)):
    return [
        r["trade_date"]
        for r in db.fetchall(
            "SELECT trade_date FROM ref.trading_calendar WHERE exchange_code = 'NASDAQ'"
            " AND is_open AND trade_date >= %s ORDER BY trade_date LIMIT %s",
            (start, n),
        )
    ]


def _walk(db, sid, days, seed):
    rng = random.Random(seed)
    close, rows = 100.0, []
    for d in days:
        close *= 1 + rng.gauss(0, 0.012)
        c = round(close, 2)
        rows.append(
            {
                "security_id": sid,
                "trade_date": d,
                "open": c,
                "high": round(c * 1.01, 2),
                "low": round(c * 0.99, 2),
                "close": c,
                "volume": 100000 + rng.randrange(50000),
            }
        )
    repo.upsert_daily_prices(db, rows)


def _bad_bar(db, sid, day):
    """A bar at a tenth of its price, then deleted: a repair the labels describe."""
    db.execute(
        "UPDATE core.daily_price SET open = open / 10, high = high / 10,"
        " low = low / 10, close = close / 10"
        " WHERE security_id = %s AND trade_date = %s",
        (sid, day),
    )
    repo.delete_operator_bars(
        db, security_id=sid, trade_dates=[day], note="bad print", created_by="t"
    )


def _verified(db, sid, day):
    """What the audit or a person adds to a repair: a label checked and marked so."""
    db.execute(
        "INSERT INTO ops.dq_label (security_id, first_date, last_date, class,"
        " kind, expect, note, verified, source, decided_by)"
        " VALUES (%s, %s, %s, 'data_error', 'bad_print', 'DQ201', 'n', true, 't', 't')",
        (sid, day, day),
    )


def _export(db, tmp_path, dorq_path, monkeypatch, *args):
    rc = tmp_path / "fafnirrc"
    rc.write_text(
        f'[database]\ndsn = "{db.dsn}"\n'
        f'[dq]\ndorq_path = "{dorq_path}"\ndorq_lookback_sessions = 40\n'
    )
    monkeypatch.delenv("FAFNIR_DSN", raising=False)
    out = tmp_path / "fit"
    result = CliRunner().invoke(
        cli.main,
        ["--config", str(rc), "dq", "export-calibration", "--out-dir", str(out)]
        + list(args),
    )
    return result, out


@pytest.fixture
def fake_dorq(tmp_path):
    path = tmp_path / "dorq"
    path.write_text(_FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _read(path):
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_the_fit_reads_labels_on_one_securitys_bars():
    def label(**extra):
        return {"series": "7", "class": "data_error", "expect": "DQ201", **extra}

    kept = [label(), label(series="8", expect="DQ101|DQ204")]
    left = [
        label(series="*", members="7,8"),
        label(expect="DQ912"),
        label(expect=None, statement="income"),
    ]
    export = lb.LabelExport(labels=[left[0], *kept, *left[1:]])
    assert calibration.bar_labels(export) == kept


@pytest.mark.integration
def test_labelled_securities_go_whole_and_the_rest_by_the_nightlys_window(
    db, tmp_path, fake_dorq, monkeypatch
):
    days = _sessions(db, 200)
    labelled, rest, unread = (_mk(db, s) for s in ("DQCALA", "DQCALB", "DQCALC"))
    for i, sid in enumerate((labelled, rest, unread)):
        _walk(db, sid, days, seed=i + 1)
    _bad_bar(db, labelled, days[50])
    _bad_bar(db, unread, days[60])
    _verified(db, labelled, days[50])
    result, out = _export(db, tmp_path, fake_dorq, monkeypatch)
    assert result.exit_code == 0, result.output
    assert "1 label on 1 security " in result.output

    labels = [json.loads(x) for x in (out / "labels.jsonl").read_text().splitlines()]
    assert [lab["series"] for lab in labels] == [str(labelled)]
    assert "Left out 1 label on bars not marked verified" in result.output
    # The repair whose label the fit does not read is not put back.
    before = _read(out / "before.csv")
    assert [(r["series"], r["date"]) for r in before] == [
        (str(labelled), days[50].isoformat())
    ]

    bars = _read(out / "bars.csv")
    assert list(bars[0]) == (
        "security_id,trade_date,open,high,low,close,volume,source,loaded_on".split(",")
    )
    by_sid = {}
    for r in bars:
        by_sid.setdefault(int(r["security_id"]), []).append(r["trade_date"])
    # A series' rows together and in order, which is how dorq reads them.
    assert [int(r["security_id"]) for r in bars] == [
        sid for sid in sorted(by_sid) for _ in by_sid[sid]
    ]
    assert by_sid[labelled] == [d.isoformat() for i, d in enumerate(days) if i != 50]
    assert by_sid[rest] == by_sid[unread]
    assert by_sid[rest][-1] == days[-1].isoformat()
    assert 40 <= len(by_sid[rest]) <= 41

    command = shlex.split(result.output.strip().splitlines()[-1])
    assert command[:2] == [str(fake_dorq), "calibrate"]
    assert "--clean-unlabelled" not in command
    assert command[command.index("--holdout") + 1] == "0.3"
    for flag in ("--labels", "--restore", "--restore-actions", "--actions", "--meta"):
        assert os.path.exists(command[command.index(flag) + 1]), flag


@pytest.mark.integration
def test_nothing_to_fit_to_is_said(db, tmp_path, fake_dorq, monkeypatch):
    _walk(db, _mk(db, "DQCALN"), _sessions(db, 5), seed=1)
    result, _ = _export(db, tmp_path, fake_dorq, monkeypatch)
    assert result.exit_code == 1
    assert "no verified label on a bar" in result.output


@pytest.mark.integration
@pytest.mark.skipif(
    not REAL_DORQ, reason="set FAFNIR_TEST_DORQ to a dorq binary to run"
)
def test_the_printed_command_fits(db, tmp_path, monkeypatch):
    days = _sessions(db, 250)
    for i in range(12):
        sid = _mk(db, f"DQCALR{i}")
        _walk(db, sid, days, seed=i + 1)
        if i < 8:
            _bad_bar(db, sid, days[60 + 10 * i])
            _verified(db, sid, days[60 + 10 * i])
    result, out = _export(db, tmp_path, REAL_DORQ, monkeypatch)
    assert result.exit_code == 0, result.output
    command = shlex.split(result.output.strip().splitlines()[-1])
    done = subprocess.run(command, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    fitted = out / "dorq-calibration.toml"
    assert "[calibration" in fitted.read_text()
    # dorq reads its own fit back over the same bars.
    again = subprocess.run(
        [REAL_DORQ, "check", str(out / "bars.csv"), "--config", str(fitted)]
        + ["--meta", str(out / "meta.csv"), "--exit-zero"],
        capture_output=True,
        text=True,
    )
    assert again.returncode == 0, again.stderr
