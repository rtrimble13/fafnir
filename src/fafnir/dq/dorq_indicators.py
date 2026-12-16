"""dorq in shadow on the economic indicators (ADR 0035 §4; milestone EI-5).

ADR 0035 gives the indicator gate to fafnir's SQL checks
(:data:`fafnir.dq.checks.INDICATOR_CHECKS`) and runs dorq beside them **in shadow
only**: its findings are written to a file the nightly report compares with the
SQL checks' flags, and they gate nothing (ADR 0013). This module cannot do more:

* it writes **no** ``ops.data_quality_flag`` row, no ``ops.ingestion_run`` row and
  no watermark -- it never writes to the warehouse at all, and there is no option
  that would (``dq run --no-shadow`` leaves it in shadow, and says so);
* its only output is ``<dorq_shadow_dir>/indicators/<as-of>.jsonl`` and the
  ``<as-of>.meta.json`` beside it, each written whole or not at all.

What dorq judges: the **latest vintage** of every observation of each fetched
series active on the date (a withdrawn value is left out, so it reads as the gap
it is), as point series (``kind = "point"``). dorq has no notion of a vintage, so
the revision chain is the SQL checks' alone (ADR 0035 §4). The checks are the four
ADR 0035 names, and no others:

* DQ108, out of bounds, from the registry's ``bound_low`` and ``bound_high``;
* DQ201 (bad print) and DQ202 (scale shift), on the log or the difference scale
  (the committed profile names the series on the difference scale; the rest are
  dorq's ``auto``: log where every value is positive);
* DQ305, frequency gaps, for monthly and quarterly series.

The profiles live in fafnir (``etc/dorq/indicators/dorq.toml``, the
committed base). The per-series part -- each series' bounds and frequency, read
from the registry when the run is made -- is written beside the run's input and
includes the base, so the base is reviewed in a pull request and the bounds have
one home, the registry. dorq itself is not changed (ADR 0035 §4).
"""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Optional

from psycopg import sql

from fafnir.db.connection import Database
from fafnir.dq import dorq as engine
from fafnir.logging_config import get_logger

logger = get_logger("dq")

#: The checks ADR 0035 §4 runs, and the only ones the base profile selects.
SELECTED_CHECKS = ("DQ108", "DQ201", "DQ202", "DQ305")
#: The shadow files go to a directory of their own under ``[dq] dorq_shadow_dir``,
#: so ``fafnir dq compare`` (the bars' nightly comparison) never reads them.
SHADOW_SUBDIR = "indicators"
#: The run's working directory prefix (:func:`fafnir.dq.dorq.work_dir`).
WORK_PREFIX = engine.WORK_PREFIX + "indicators-"
#: The table dorq names on each row (the base profile's ``[fafnir] table_name``).
TABLE = "core.indicator_vintage"
#: The registry's frequency as dorq's ``[coverage] frequency``.
FREQUENCY = {"D": "daily", "W": "weekly", "M": "monthly", "Q": "quarterly"}
#: The frequencies DQ305 judges (ADR 0035 §4: monthly and quarterly gaps).
GAP_FREQUENCIES = ("M", "Q")
#: Where the committed base profile is, relative to the repository.
BASE_CONFIG = Path("etc") / "dorq" / "indicators" / "dorq.toml"


def find_base_config() -> Path:
    """The committed base profile, ``etc/dorq/indicators/dorq.toml``.

    ``[dq] dorq_indicators_config`` names another; otherwise a walk up from this
    file and from the current directory, as :func:`fafnir.db.migrate.find_sql_dir`
    finds ``sql/``: the host runs fafnir from an editable install in a checkout.
    """
    for base in [*Path(__file__).resolve().parents, Path.cwd()]:
        candidate = base / BASE_CONFIG
        if candidate.is_file():
            return candidate
    raise engine.DorqError(
        f"Could not locate {BASE_CONFIG}. Set [dq] dorq_indicators_config, or run "
        "from the repository."
    )


def shadow_dir(settings: engine.DorqSettings) -> Path:
    """Where the indicator shadow files go: a directory of their own."""
    return Path(settings.shadow_dir) / SHADOW_SUBDIR


@dataclass
class IndicatorRun:
    """One shadow run: what it judged and where it wrote."""

    as_of: dt.date
    version: str = ""
    config_hash: Optional[str] = None
    series: list[str] = field(default_factory=list)
    rows_sent: int = 0
    bytes_sent: int = 0
    detected: dict[str, int] = field(default_factory=dict)
    shadow_file: Optional[Path] = None
    meta_file: Optional[Path] = None

    def meta(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "dorq_version": self.version,
            "dorq_config_hash": self.config_hash,
            "fafnir_version": engine.fafnir_version(),
            "series": self.series,
            "rows_sent": self.rows_sent,
            "bytes": self.bytes_sent,
            "detected": self.detected,
            "selected": list(SELECTED_CHECKS),
            "shadow": True,
        }


def judged_series(db: Database, on: dt.date) -> list[dict]:
    """The series a run judges: fetched (not derived), active on ``on``, and
    holding a value. With each one's frequency and bounds, ordered by code."""
    return db.fetchall(
        """
        SELECT s.indicator_id, s.code, s.frequency, s.bound_low, s.bound_high
          FROM core.indicator_series s
         WHERE s.source <> 'derived'
           AND (SELECT l.state FROM core.indicator_lifecycle l
                 WHERE l.indicator_id = s.indicator_id AND l.effective_from <= %s
                 ORDER BY l.effective_from DESC LIMIT 1) = 'active'
           AND EXISTS (SELECT 1 FROM core.indicator_vintage v
                        WHERE v.indicator_id = s.indicator_id
                          AND v.value IS NOT NULL)
         ORDER BY s.code COLLATE "C"
        """,
        (on,),
    )


def _number(value: Decimal) -> str:
    """A bound as a TOML number: plain digits, never an exponent (``1E+6``)."""
    return format(value, "f")


def series_profiles(base: Path, series: list[dict]) -> str:
    """The run's dorq config: the committed base, and one profile per series with
    its frequency, and its bounds where the registry has them. A weekly or daily
    series is not judged for gaps (DQ305 is for monthly and quarterly series)."""
    lines = [
        "# Written by fafnir for one indicator shadow run (ADR 0035 §4): the",
        "# committed base, then each series' frequency and bounds from the registry.",
        f"include = [{json.dumps(str(base.resolve()))}]",
    ]
    for s in series:
        lines += [
            "",
            f"[profiles.series_{s['code'].lower()}]",
            f"match = {{ series = [{json.dumps(s['code'])}] }}",
            f'coverage = {{ frequency = "{FREQUENCY[s["frequency"]]}" }}',
        ]
        if s["frequency"] not in GAP_FREQUENCIES:
            lines.append('ignore = ["DQ305"]')
        if s["bound_low"] is not None:
            lines.append(
                "integrity = { bounds = ["
                f"{_number(s['bound_low'])}, {_number(s['bound_high'])}] }}"
            )
    return "\n".join(lines) + "\n"


def latest_copy_statement(indicator_ids: list[int]) -> sql.Composed:
    """``COPY`` of the latest vintage of every observation of these series, with
    a value, ordered by series and date: dorq's point-series input."""
    return sql.SQL(
        "COPY (SELECT s.code AS series_code, l.obs_date, l.value"
        " FROM (SELECT DISTINCT ON (v.indicator_id, v.obs_date)"
        "        v.indicator_id, v.obs_date, v.value"
        "        FROM core.indicator_vintage v"
        "       WHERE v.indicator_id = ANY({}::bigint[])"
        "         AND v.vintage_source <> 'derived'"
        "       ORDER BY v.indicator_id, v.obs_date, v.realtime_start DESC) l"
        " JOIN core.indicator_series s USING (indicator_id)"
        " WHERE l.value IS NOT NULL"
        ' ORDER BY s.code COLLATE "C", l.obs_date)'
        " TO STDOUT (FORMAT csv, HEADER)"
    ).format(sql.Literal(indicator_ids))


def shadow_path(settings: engine.DorqSettings, as_of: dt.date) -> Path:
    return shadow_dir(settings) / f"{as_of.isoformat()}.jsonl"


def meta_path(shadow_file: Path) -> Path:
    return shadow_file.with_name(shadow_file.name[: -len(".jsonl")] + ".meta.json")


def run(
    db: Database,
    settings: engine.DorqSettings,
    as_of: dt.date,
    *,
    base_config: Optional[str] = None,
) -> IndicatorRun:
    """Run dorq on the indicators' latest vintages as of ``as_of``, into the shadow
    file. Writes nothing to the warehouse. A run for the same date replaces that
    date's file. A run with no series to judge writes an empty file and says so in
    its meta, so the report can tell "nothing judged" from "not run"."""
    base = Path(base_config) if base_config else find_base_config()
    if not base.is_file():
        raise engine.DorqError(f"dorq's indicator profile {base} is not a file")
    version = engine.dorq_version(settings)
    engine.require_supported(version)
    out = IndicatorRun(as_of=as_of, version=version)
    series = judged_series(db, as_of)
    out.series = [s["code"] for s in series]
    out.shadow_file = shadow_path(settings, as_of)
    records: list[dict] = []
    if series:
        with engine.work_dir(settings, WORK_PREFIX) as workdir:
            config = workdir / "indicators.toml"
            config.write_text(series_profiles(base, series), encoding="utf-8")
            args = settings.base_args(str(config)) + [
                "-",
                "--format",
                "fafnir",
                "--exit-zero",
            ]
            done = engine.run_to_file(
                db,
                args,
                latest_copy_statement([s["indicator_id"] for s in series]),
                workdir,
                version,
            )
            records = list(engine.read_records(done.out_path))
            out.bytes_sent = done.bytes_sent
        out.rows_sent = int(
            db.fetchval(
                """
                SELECT count(*) FROM (
                    SELECT DISTINCT ON (indicator_id, obs_date) value
                      FROM core.indicator_vintage
                     WHERE indicator_id = ANY(%s) AND vintage_source <> 'derived'
                     ORDER BY indicator_id, obs_date, realtime_start DESC) l
                 WHERE l.value IS NOT NULL
                """,
                ([s["indicator_id"] for s in series],),
            )
        )
    out.config_hash = engine.config_hash_of(records)
    out.detected = engine.count_by_check(records)
    engine.write_shadow(records, out.shadow_file)
    out.meta_file = meta_path(out.shadow_file)
    _write_meta(out.meta(), out.meta_file)
    logger.info(
        "dorq indicators %s (as of %s): %d series, %d violations to %s",
        version,
        as_of,
        len(series),
        len(records),
        out.shadow_file,
    )
    return out


def _write_meta(meta: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def newest_shadow(settings: engine.DorqSettings) -> Optional[Path]:
    """The newest indicator shadow file, by its date; None when there is none."""
    files = sorted(shadow_dir(settings).glob("????-??-??.jsonl"))
    return files[-1] if files else None


def read_meta(shadow_file: Path) -> Optional[dict]:
    """The meta beside a shadow file, or None when it has none."""
    path = meta_path(shadow_file)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))
