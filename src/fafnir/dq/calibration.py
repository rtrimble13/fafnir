"""`fafnir dq export-calibration`: the input of a refit of dorq's bars settings.

``dorq calibrate`` fits the price model's priors, and from dorq 0.29.0 each class of
series' volatility and jumps and each profile's priors (dorq's doc/calibration.md),
to the warehouse's labels. It scores the bars as ``dorq check`` would, so it needs
the context ``dq run`` gives, and the bars as they stood before the repairs.

It also holds every bar it is given in memory, where ``dorq check`` streams them. The
warehouse's 150M rows do not fit the host. So the export is the whole history of each
security with a label the fit uses, and only the nightly's window of the rest. Without
``--clean-unlabelled`` a security without a label teaches the priors nothing; what it
teaches is its class's volatility, and there the nightly's window is the right one to
learn from, since it is what the nightly judges by.

Reads only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from psycopg import sql

from fafnir.db.connection import Database
from fafnir.dq import dorq
from fafnir.dq import labels as lb

#: The share of the series held out of the fit: what a part of it must not do worse
#: on to be kept, and the figures to quote.
HOLDOUT = "0.3"


@dataclass(frozen=True)
class CalibrationExport:
    labels: int
    labelled: int  # securities with a label the fit reads
    left_out: int  # labels on bars not marked verified, a repair's own among them
    bars_bytes: int
    command: list[str]


def bar_labels(export: lb.LabelExport) -> list[dict]:
    """The labels on one security's bars: no cohort's, none about statements."""
    return [
        lab
        for lab in export.labels
        if lab["series"] != "*" and not lb.is_statements(lab)
    ]


def bars_statement(security_ids, bars_from, *, provenance: bool) -> sql.Composed:
    """``COPY`` of the whole history of ``security_ids`` and of every other
    security's bars from ``bars_from``, a series' rows together, in the columns the
    bars run sends (:func:`fafnir.dq.dorq.bars_copy_statement`)."""
    columns = "security_id, trade_date, open, high, low, close, volume"
    if provenance:
        columns += dorq.PROVENANCE_COLUMNS
    ids = sql.SQL("ANY({}::bigint[])").format(sql.Literal(list(security_ids)))
    return sql.SQL(
        "COPY (SELECT "
        + columns
        + " FROM core.daily_price WHERE security_id = {ids}"
        + " UNION ALL SELECT "
        + columns
        + " FROM core.daily_price WHERE trade_date >= {start} AND security_id <> ALL"
        + "({rest}::bigint[]) ORDER BY 1, 2) TO STDOUT (FORMAT csv, HEADER)"
    ).format(
        ids=ids, start=sql.Literal(bars_from), rest=sql.Literal(list(security_ids))
    )


def export(
    db: Database, settings: dorq.DorqSettings, exchange_code: str, out_dir: Path
) -> CalibrationExport:
    """Write the files to ``out_dir`` and return the ``dorq calibrate`` command that
    reads them. Raises :class:`fafnir.dq.dorq.DorqError` when dorq is missing or too
    old, or there is nothing to fit."""
    version = dorq.dorq_version(settings)
    dorq.require_supported(version)
    export = lb.build(db)
    on_bars = bar_labels(export)
    # What dorq reads by default ([calibration] unverified = "exclude"): a label with
    # no ``verified``, as a repair's own has none, is left out as one marked false is.
    export.labels = [lab for lab in on_bars if lab.get("verified") is True]
    if not export.labels:
        raise dorq.DorqError("the warehouse has no verified label on a bar to fit to")
    as_of = dorq.market_latest(db, exchange_code)
    if as_of is None:
        raise dorq.DorqError("the warehouse has no bars")
    bars_from = dorq.session_back(db, exchange_code, as_of, settings.lookback_sessions)
    ids = sorted({int(lab["series"]) for lab in export.labels})
    # A repair whose label the fit does not read stays repaired: put back, it would
    # be a fault nothing says is one, or a lone bar years before the window.
    fitted = {str(i) for i in ids}
    export.restore = [r for r in export.restore if str(r["series"]) in fitted]
    export.restore_actions = [
        r for r in export.restore_actions if str(r[lb.ACTION_FIELDS[0]]) in fitted
    ]

    out_dir.mkdir(parents=True, exist_ok=True)
    files = {
        name: out_dir / f"{name}.{suffix}"
        for name, suffix in (
            ("labels", "jsonl"),
            ("before", "csv"),
            ("actions-before", "csv"),
            ("bars", "csv"),
        )
    }
    lb.write(export, files["labels"], files["before"], files["actions-before"])
    context = dorq.export_context(db, out_dir, exchange_code, market=settings.market)
    written = 0
    with files["bars"].open("wb") as fh, db.conn.cursor() as cur:
        statement = bars_statement(
            ids, bars_from, provenance=dorq.reads_provenance(version)
        )
        with cur.copy(statement) as copy:
            for chunk in copy:
                written += fh.write(chunk)

    command = [settings.path, "calibrate", str(files["bars"])]
    command += ["--labels", str(files["labels"]), "--restore", str(files["before"])]
    command += ["--restore-actions", str(files["actions-before"])]
    command += ["--config", settings.config] if settings.config else ["--isolated"]
    command += ["--calendar-file", str(context["calendar"])]
    command += ["--calendar-exchange", exchange_code]
    command += ["--actions", str(context["actions"]), "--meta", str(context["meta"])]
    if "market" in context:
        command += ["--market", str(context["market"])]
    command += ["--as-of", as_of.isoformat(), "--holdout", HOLDOUT]
    command += ["--out", str(out_dir / "dorq-calibration.toml")]
    return CalibrationExport(
        labels=len(export.labels),
        labelled=len(ids),
        left_out=len(on_bars) - len(export.labels),
        bars_bytes=written,
        command=command,
    )
