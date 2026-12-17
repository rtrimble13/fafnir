"""dorq on the forecast outputs (ADR 0042 §5; VM-A10, #367).

dorq is primary for the per-series anomalies of the forecasts a production model
publishes: a ×100 value or era, a zero or negative value, a reverting spike told
from a real jump (spike S3). It runs after promotion, as a step of the forecast
nightly (ADR 0043 §4, step 6), config-only: dorq's code is unchanged, and its
profile is the operator's ``/etc/fafnir/dorq-forecast.toml``, installed from
``etc/dorq-forecast.toml.example``.

**What dorq reads.** Every daily volatility series of each production model
version's designated rows (``security_state``, ``<code>__var_h1``) over a lookback
window of ``[forecast] dorq_lookback_sessions`` NYSE sessions ending at the night,
one point series per security, series and model version (:func:`series_key`), as
the **annualized** one-session volatility √(252 σ²): the units S3's bounds
(0.01-3.0) were measured in. A refused value (no variance) is left out, as the gap
it is; a variance at or below zero, which the loader refuses
(``forecast_variance_positive``), is sent as 0 so the profile's positivity check
names it. Aggregates join when their state is loaded (VM-A7's small tables).

**The forecast-only namespace** (ADR 0042 §5), so nothing the dorq efficacy study
or the labels read ever meets a forecast finding:

* the night's findings go to ``[forecast] dq_output_dir/<as-of>.jsonl`` (and a
  ``.meta.json`` beside it), never under ``[dq] dorq_shadow_dir``, which
  ``dq compare``, ``dq sample`` and ``dq audit`` read; a directory inside it is
  refused (:func:`check_output_dir`);
* queue rows are named ``forecast_dorq_<check>`` (:func:`to_queue`), never
  ``dorq_<check>``, with ``table_name`` the dataset and a ``record_key`` of
  ``model``, ``series`` and ``origin``; the file holds the same rows;
* the run is an ``ops.ingestion_run`` row with ``source = 'dorq'`` and endpoint
  :data:`ENDPOINT`, and the watermark of the same name.

**A dorq failure is a warning.** dorq is not validated (0.378 strict precision on
bars against a 0.85 bar), so it must never stall production: :func:`run` catches
every failure, records the run as failed, and returns a :class:`ForecastDorqRun`
whose ``warning`` the nightly summary carries, with the night's status unchanged.
Findings flag rows and alert; they never block a promotion.

**What is reported.** The window is judged whole, so dorq has the history its
models need; only findings dated from :func:`since` are reported: the first
session after the watermark (the last night judged), less
:data:`OVERLAP_SESSIONS`, so a spike dorq holds as provisional for its first
sessions is reported once it is not. A condition already open (or accepted) in
the queue is not written again.

Two gaps S3 measured are fafnir's interim SQL checks until dorq ships them
(:data:`fafnir.forecast.stored.RETIRE_ON`): stale runs on point series and a
single missing session.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

from fafnir.db.connection import Database
from fafnir.dq import dorq as engine
from fafnir.logging_config import get_logger

logger = get_logger("dq")

#: The run's ``ops.ingestion_run`` endpoint and its watermark (ADR 0042 §5).
ENDPOINT = "forecast-dq"
#: Every queue row and every row of the output file takes this before dorq's own
#: ``dorq_<check>``: ``forecast_dorq_<check>``.
CHECK_PREFIX = "forecast_"
#: The calendar the forecasts' origins are sessions of (the stored checks' too).
CALENDAR = "NYSE"
#: The dataset the series come from: each flag's ``table_name``.
TABLE = "security_state"
#: The input's columns, as the profile names them (``[columns]``).
COLUMNS = ("series_key", "origin_date", "annual_vol")
#: Sessions in a year: the series is √(ANNUAL σ²).
ANNUAL = 252
#: Sessions before the first unjudged one that are reported again: dorq holds a
#: spike in a series' newest sessions as provisional (at most info), so it is
#: reported on a later night (the bars run's overlap).
OVERLAP_SESSIONS = engine.SINCE_OVERLAP_SESSIONS
#: The oldest dorq this pass runs: S3 measured the profile on 0.18.0-dev.
MIN_VERSION = "0.18.0"
#: The run's working directory prefix (:func:`fafnir.dq.dorq.work_dir`).
WORK_PREFIX = engine.WORK_PREFIX + "forecasts-"
#: The fewest sessions a lookback may hold: dorq's models need a history.
MIN_LOOKBACK = 20


@dataclass(frozen=True)
class ForecastDorqSettings:
    """``[forecast]``'s dorq keys (:func:`settings_from`). The binary, its threads
    and its working directory are ``[dq]``'s (:class:`fafnir.dq.dorq.DorqSettings`)."""

    enabled: bool = False
    config: str = "/etc/fafnir/dorq-forecast.toml"
    output_dir: str = "var/fafnir/forecast-dq"
    lookback_sessions: int = 260


def settings_from(cfg) -> ForecastDorqSettings:
    return ForecastDorqSettings(
        enabled=cfg.forecast_dorq_enabled,
        config=cfg.forecast_dorq_config,
        output_dir=cfg.forecast_dq_output_dir,
        lookback_sessions=cfg.forecast_dorq_lookback_sessions,
    )


# ---------------------------------------------------------------------------
# The namespace
# ---------------------------------------------------------------------------
def series_key(security_id: int, code: str, model: str) -> str:
    """One series' name to dorq: ``<security_id>/<series code>/<model>.<version>``."""
    return f"{int(security_id)}/{code}/{model}"


def parse_series_key(key: str) -> tuple[int, str, str]:
    sid, code, model = str(key).split("/", 2)
    return int(sid), code, model


def check_name(dorq_name: str) -> str:
    """``dorq_<check>`` as the forecast namespace's ``forecast_dorq_<check>``."""
    if not dorq_name.startswith(engine.DORQ_PREFIX):
        raise engine.DorqError(f"dorq reported a check named {dorq_name!r}")
    return CHECK_PREFIX + dorq_name


def to_queue(record: dict) -> dict:
    """dorq's row as the forecast namespace's: ``forecast_dorq_<check>``, the
    security as ``security_id``, and a ``record_key`` of ``model``, ``series`` and
    ``origin`` with any key field of the check's own. A row about no one series (a
    cohort) keeps ``security_id`` null and dorq's key, its date as ``origin``."""
    key = dict(record.get("record_key") or {})
    origin = key.pop("trade_date", None)
    out_key: dict = {}
    sid = None
    raw = record.get("security_id")
    if raw is not None:
        sid, code, model = parse_series_key(raw)
        out_key = {"model": model, "series": code}
    if origin is not None:
        out_key["origin"] = origin
    out_key.update(key)
    detail = dict(record.get("detail") or {})
    if raw is not None:
        detail["series_key"] = raw
    return {
        "security_id": sid,
        "table_name": record.get("table_name") or TABLE,
        "record_key": out_key,
        "check_name": check_name(record["check_name"]),
        "severity": record.get("severity") or "warn",
        "detail": detail,
    }


def check_output_dir(output_dir: str, shadow_dir: str) -> Optional[str]:
    """Why ``output_dir`` cannot hold the forecast findings, or None: it must not
    be ``[dq] dorq_shadow_dir`` or inside it, where the efficacy study's readers
    look (ADR 0042 §5)."""
    out = Path(output_dir).resolve()
    shadow = Path(shadow_dir).resolve()
    if out == shadow or shadow in out.parents:
        return (
            f"[forecast] dq_output_dir {output_dir} is inside [dq] dorq_shadow_dir "
            f"{shadow_dir}, which dq compare, sample and audit read (ADR 0042 §5)"
        )
    return None


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
@dataclass
class ForecastDorqRun:
    """One forecast dorq pass: what it judged, what it found and where it wrote.
    ``status`` is ``ok``, ``failed`` (``warning`` says why) or ``disabled``."""

    as_of: dt.date
    status: str = "ok"
    warning: str = ""
    version: str = ""
    config_hash: Optional[str] = None
    window_from: Optional[dt.date] = None
    since: Optional[dt.date] = None
    models: list[str] = field(default_factory=list)
    series: int = 0
    values: int = 0
    detected: dict[str, int] = field(default_factory=dict)
    flagged: dict[str, int] = field(default_factory=dict)
    output_file: Optional[Path] = None
    meta_file: Optional[Path] = None
    ingestion_run_id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "status": self.status,
            "warning": self.warning or None,
            "dorq_version": self.version or None,
            "dorq_config_hash": self.config_hash,
            "window_from": _iso(self.window_from),
            "since": _iso(self.since),
            "models": self.models,
            "series": self.series,
            "values": self.values,
            "detected": self.detected,
            "flagged": self.flagged,
            "output_file": str(self.output_file) if self.output_file else None,
            "ingestion_run_id": self.ingestion_run_id,
        }


def _iso(d: Optional[dt.date]) -> Optional[str]:
    return d.isoformat() if d else None


def production_models(db: Database) -> list[dict]:
    """The production model versions with designated rows: what dorq judges."""
    from fafnir.db import repository as repo

    return [
        m for m in repo.forecast_designated_models(db) if m["status"] == "production"
    ]


def model_values(db: Database, store, model: dict, lo: dt.date, hi: dt.date):
    """One model version's daily series over ``[lo, hi]``, designated rows only, as
    a frame of :data:`COLUMNS` ordered by series and origin; empty when it has
    none."""
    import numpy as np
    import pandas as pd

    from fafnir.db import repository as repo
    from fafnir.forecast import stored

    designated = {
        d: r
        for d, r in repo.forecast_designated(db, model["model_id"]).items()
        if lo <= d <= hi
    }
    empty = pd.DataFrame(columns=list(COLUMNS))
    if not designated:
        return empty
    s = stored.series_for(
        model, repo.forecast_model_series(db, model["model_id"]), designated, None
    )
    parts = [
        p
        for p in repo.forecast_partitions(db, model["model_id"])
        if p["is_current"]
        and p["dataset"] == TABLE
        and p["date_from"] <= hi
        and p["date_to"] >= lo
    ]
    wanted = ["security_id", "origin_date", "run_id"] + [
        f"{c}__var_h1" for c in s.codes
    ]
    frames = []
    for year in sorted({p["year"] for p in parts}):
        mine = [p for p in parts if p["year"] == year]
        frame = stored._designated_rows(stored._read(store, mine, lo, hi, wanted), s)
        for code in s.codes:
            col = f"{code}__var_h1"
            if not len(frame) or col not in frame.columns:
                continue
            rows = frame.loc[frame[col].notna(), ["security_id", "origin_date", col]]
            var = rows[col].astype("float64").to_numpy()
            vol = np.sqrt(ANNUAL * np.clip(var, 0.0, None))
            frames.append(
                pd.DataFrame(
                    {
                        "security_id": rows["security_id"].astype("int64").to_numpy(),
                        "code": code,
                        "origin_date": rows["origin_date"].to_numpy(),
                        "annual_vol": vol,
                    }
                )
            )
    if not frames:
        return empty
    out = pd.concat(frames, ignore_index=True)
    out = out.sort_values(["security_id", "code", "origin_date"], kind="mergesort")
    out["series_key"] = [
        series_key(sid, code, s.model)
        for sid, code in zip(out["security_id"], out["code"])
    ]
    return out[list(COLUMNS)].reset_index(drop=True)


def write_input(frames: Iterable, path: Path) -> tuple[int, int]:
    """dorq's input, the frames' rows in order; returns (series, values)."""
    series: set = set()
    values = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        for frame in frames:
            for key, origin, vol in frame.itertuples(index=False):
                if not math.isfinite(vol):
                    continue  # never sent as a plausible value; the loader refuses it
                w.writerow((key, _iso_day(origin), repr(float(vol))))
                series.add(key)
                values += 1
    return len(series), values


def _iso_day(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)[:10]


def write_calendar(db: Database, path: Path) -> None:
    """``ref.trading_calendar``'s NYSE sessions, as the bars run sends its venue's:
    within its span the file decides which days were sessions."""
    rows = db.fetchall(
        """
        SELECT exchange_code, trade_date, is_open FROM ref.trading_calendar
         WHERE exchange_code = %s ORDER BY trade_date
        """,
        (CALENDAR,),
    )
    engine.write_csv(
        path,
        ("exchange_code", "trade_date", "is_open"),
        ((r["exchange_code"], r["trade_date"], r["is_open"]) for r in rows),
    )


def since(db: Database, window_from: dt.date, as_of: dt.date) -> dt.date:
    """The first date reported: the session after the watermark (or the window's
    first), less :data:`OVERLAP_SESSIONS`, never before the window."""
    mark = engine.read_watermark(db, ENDPOINT)
    first = window_from
    if mark is not None and mark >= window_from:
        nxt = db.fetchval(
            """
            SELECT min(trade_date) FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open AND trade_date > %s
            """,
            (CALENDAR, mark),
        )
        first = min(nxt or as_of, as_of)
    back = engine.session_back(db, CALENDAR, first, OVERLAP_SESSIONS + 1) or first
    return max(back, window_from)


def require_version(version: str) -> None:
    """:func:`fafnir.dq.dorq.require_supported`, and S3's :data:`MIN_VERSION`."""
    engine.require_supported(version)
    parsed = engine.DorqVersion.parse(version)
    minimum = engine.DorqVersion.parse(MIN_VERSION)
    assert parsed is not None and minimum is not None
    if parsed.release < minimum.release:
        raise engine.DorqError(
            f"dorq {version} is older than the {MIN_VERSION} the forecast profile "
            "was measured on (ADR 0042, spike S3)"
        )


def run_on_file(
    args: Sequence[str], input_path: Path, workdir: Path, version: str
) -> Path:
    """Run ``args`` on ``input_path`` (dorq reads it by name), its output to
    ``out.jsonl`` in ``workdir``; raises :class:`DorqError` on a non-zero exit."""
    out_path = workdir / "out.jsonl"
    err_path = workdir / "err.txt"
    logger.info("dorq: %s", " ".join(args))
    with out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.run(
            list(args), stdin=subprocess.DEVNULL, stdout=out, stderr=err, check=False
        )
    if proc.returncode != 0:
        tail = err_path.read_text(encoding="utf-8", errors="replace")[-2000:].strip()
        raise engine.DorqError(
            f"dorq {version} exited {proc.returncode}: {tail or 'no message'}"
        )
    return out_path


def output_path(fsettings: ForecastDorqSettings, as_of: dt.date) -> Path:
    return Path(fsettings.output_dir) / f"{as_of.isoformat()}.jsonl"


def meta_path(output_file: Path) -> Path:
    return output_file.with_name(output_file.name[: -len(".jsonl")] + ".meta.json")


def run(
    db: Database,
    store,
    settings: engine.DorqSettings,
    fsettings: ForecastDorqSettings,
    as_of: dt.date,
    *,
    models: Optional[Sequence[dict]] = None,
) -> ForecastDorqRun:
    """The night's dorq pass over the production models' daily series as of
    ``as_of`` (or ``models``). Never raises for dorq: a failure is recorded on the
    run's row and returned as ``status = "failed"`` with its ``warning``."""
    out = ForecastDorqRun(as_of=as_of)
    if not fsettings.enabled:
        out.status = "disabled"
        out.warning = "[forecast] dorq_enabled is false: dorq did not judge the night"
        return out
    run_id: Optional[int] = None
    try:
        problem = check_output_dir(fsettings.output_dir, settings.shadow_dir)
        if problem:
            raise engine.DorqError(problem)
        if not fsettings.config:
            raise engine.DorqError(
                "[forecast] dorq_config is empty: the pass runs --config, never "
                "--isolated (dorq#74)"
            )
        if fsettings.lookback_sessions < MIN_LOOKBACK:
            raise engine.DorqError(
                f"[forecast] dorq_lookback_sessions must be at least {MIN_LOOKBACK}"
            )
        chosen = list(production_models(db) if models is None else models)
        out.models = [f"{m['name']}.{m['version']}" for m in chosen]
        lo = engine.session_back(db, CALENDAR, as_of, fsettings.lookback_sessions)
        out.window_from = lo or as_of
        out.since = since(db, out.window_from, as_of)
        run_id = engine.start_run(
            db,
            engine.Window(as_of=as_of, bars_from=out.window_from, since=out.since),
            shadow=False,
            endpoint=ENDPOINT,
            params={
                "kind": "forecasts",
                "models": out.models,
                "lookback_sessions": fsettings.lookback_sessions,
            },
        )
        out.ingestion_run_id = run_id
        db.commit()
        _judge(db, store, settings, fsettings, out, chosen)
    except Exception as exc:  # noqa: BLE001 - a dorq failure never stops the night
        logger.warning("forecast dorq pass failed", exc_info=True)
        db.rollback()
        out.status = "failed"
        out.warning = f"forecast dorq pass failed: {type(exc).__name__}: {exc}"
        if run_id is not None:
            engine.finish_run(db, run_id, status="failed", error=out.warning)
            db.commit()
        return out
    engine.write_watermark(db, ENDPOINT, as_of)
    engine.finish_run(
        db,
        run_id,
        status="success",
        flagged=sum(out.flagged.values()),
        params={
            "dorq_version": out.version,
            "fafnir_version": engine.fafnir_version(),
            "dorq_config_hash": out.config_hash,
            "series": out.series,
            "values": out.values,
            "detected": out.detected,
            "output_file": str(out.output_file),
        },
    )
    db.commit()
    return out


def _judge(db, store, settings, fsettings, out: ForecastDorqRun, models) -> None:
    out.version = engine.dorq_version(settings)
    require_version(out.version)
    config = Path(fsettings.config)
    if not config.is_file():
        raise engine.DorqError(f"dorq's forecast profile {config} is not a file")
    records: list[dict] = []
    with engine.work_dir(settings, WORK_PREFIX) as workdir:
        frames = (
            model_values(db, store, m, out.window_from, out.as_of) for m in models
        )
        input_path = workdir / "forecasts.csv"
        out.series, out.values = write_input(frames, input_path)
        if out.values:
            calendar = workdir / "calendar.csv"
            write_calendar(db, calendar)
            args = settings.base_args(str(config)) + [
                str(input_path),
                "--format",
                "fafnir",
                "--exit-zero",
                "--calendar-file",
                str(calendar),
                "--calendar-exchange",
                CALENDAR,
                "--as-of",
                out.as_of.isoformat(),
                "--since",
                out.since.isoformat(),
            ]
            done = run_on_file(args, input_path, workdir, out.version)
            raw = list(engine.read_records(done))
            out.config_hash = engine.config_hash_of(raw)
            records = [to_queue(r) for r in raw]
    out.detected = engine.count_by_check(records)
    out.output_file = engine.write_shadow(records, output_path(fsettings, out.as_of))
    out.meta_file = meta_path(out.output_file)
    _write_meta(out, out.meta_file)
    out.flagged = engine.ingest(db, records, ingestion_run_id=out.ingestion_run_id)
    logger.info(
        "dorq forecasts %s (as of %s): %d series, %d values, %d findings to %s",
        out.version,
        out.as_of,
        out.series,
        out.values,
        len(records),
        out.output_file,
    )


def _write_meta(out: ForecastDorqRun, path: Path) -> None:
    meta = {
        **out.as_dict(),
        "fafnir_version": engine.fafnir_version(),
        "flagged": None,  # the queue's, recorded on the run's row
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
