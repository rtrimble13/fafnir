"""
``duk macro``: the economic indicators (fafnir ADR 0033 §6; EI-6, #341).

Six commands over ``duk.datasource.macro``, the reads EI-4 built and EI-6 serves:

    duk macro series [CODE]...            the registry: classification, lifecycle,
                                          coverage, licence, the evidence
    duk macro panel NAME                  a panel's members as of a date or latest,
                                          on a grid, transformed, long or wide
    duk macro obs CODE                    one series, the same way
    duk macro vintages CODE...            every vintage: the revision history
    duk macro calendar -s D -e D          release dates in an explicit range
    duk macro regime                      the regime model's filtered probabilities:
                                          the real-time path, or one run (EI-14)

**Say when.** A value read is ``--as-of DATE`` (strict unless ``--real-time
dated``) or ``--latest``. A bare call reads latest and says so on stderr and in
the lineage block (``requested``): ``latest (revised)`` is today's knowledge of
the whole history and never what was known on a date. The library has no such
default (``duk.datasource.macro`` refuses a read with neither).

**Exact values.** ``--json`` and ``--csv`` write every value as decimal text,
exactly as stored (``NUMERIC``), never a binary float: the float column a read
carries for a statistical consumer is dropped, and its ``*_exact`` twin takes its
name. A table rounds for display only.

**Vendor modes.** ``duk -S fred|bls|bea macro series|obs|vintages|calendar`` reads
the vendor live through dismal (``duk.datasource.macro_vendor``): nothing is
stored, there is no fafnir lineage, and stderr and the lineage block say so.

**One series' regressors.** ``duk macro panel ... --for-series DATES.csv --lag 1
--csv`` writes, for each date of a univariate series, the indicators on the NYSE
session ``lag`` sessions before it, as known on that session (the session grid):
what a model run on that date could have used. This is the whole of what the
operation does for a future forecasting engine (ADR 0033 §6).
"""

from __future__ import annotations

import bisect
import csv
import datetime as dt
import io
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path

import click

from duk.macro_rows import FloatInExactOutput
from duk.macro_rows import exact_rows as _exact_rows
from duk.macro_rows import plain, wide_rows

PANELS = ("leading", "coincident", "lagging", "none", "composites")
GRIDS = ("native", "session", "month_end")
TRANSFORMS = ("level", "diff", "pct", "log_diff", "yoy")
VENDORS = ("fred", "bls", "bea")

#: What a bare call reads, said on stderr and in the lineage block.
LATEST_BY_DEFAULT = (
    "neither --as-of nor --latest was given, so this reads latest (revised): today's "
    "knowledge of the whole history, revisions included, never what was known on a "
    "date. Give --as-of DATE for that, or --latest to say this is meant."
)

#: Display places of a value in a table (JSON and CSV are exact).
TABLE_DECIMALS = 4


def _cli():
    """``duk.cli``, loaded by the time a command runs (it imports this module)."""
    from duk import cli

    return cli


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------
def _output_options(func):
    options = [
        click.option(
            "-v",
            "--verbose",
            is_flag=True,
            help="Print log output to the console (default: log file only)",
        ),
        click.option("-q", "--quiet", is_flag=True, help="Suppress stdout"),
        click.option(
            "--table", "output_table", is_flag=True, help="Output a bordered table"
        ),
        click.option(
            "--csv",
            "output_csv",
            is_flag=True,
            help="Output CSV: exact decimal text; the lineage on stderr as # lines",
        ),
        click.option(
            "--json",
            "output_json",
            is_flag=True,
            help="Output one JSON object: the lineage block and the rows, every "
            "value as decimal text",
        ),
        click.option(
            "-o",
            "--output",
            type=click.Path(),
            help="Write to a file (CSV beside FILE.lineage.json, or one JSON "
            "object); a directory gets macro_<command>.<ext>",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


def _when_options(func):
    options = [
        click.option(
            "--as-of",
            "as_of",
            metavar="DATE",
            help="Read as known before DATE's session (YYYY-MM-DD): ADR 0032 §3",
        ),
        click.option(
            "--latest",
            is_flag=True,
            help="Read the latest vintage of everything: the revised history",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


def _real_time_option(func):
    return click.option(
        "--real-time",
        "real_time",
        type=click.Choice(("strict", "dated")),
        help="As of a date: strict (the default) leaves out a lag_rule row before "
        "its realtime_start; dated reads it, flagged dated_by_rule (ADR 0032 §4)",
    )(func)


def _range_options(func):
    options = [
        click.option("-s", "--start-date", help="First date (YYYY-MM-DD)"),
        click.option("-e", "--end-date", help="Last date (YYYY-MM-DD)"),
    ]
    for option in reversed(options):
        func = option(func)
    return func


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _logger(ctx, verbose):
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        from duk.logging_config import enable_console_logging

        enable_console_logging(logger)
    return logger


def _source(ctx, command: str) -> str:
    """``db`` or a vendor. FMP and Sharadar carry no indicators."""
    source = ctx.obj.get("source", "db")
    if source in ("fmp", "sharadar"):
        click.echo(
            f"Error: macro {command} reads the warehouse (-S db) or a vendor live "
            "through dismal (-S fred, -S bls, -S bea); "
            f"{'FMP' if source == 'fmp' else 'Sharadar'} carries no indicators.",
            err=True,
        )
        sys.exit(1)
    return source


def _when(as_of, latest, real_time) -> tuple[dict, str]:
    """The read's time as keyword arguments, and what was asked (``requested``).
    A bare call reads latest and says so."""
    if as_of and latest:
        raise click.UsageError("give --as-of DATE or --latest, not both")
    if as_of:
        return {"as_of": as_of, "latest": False, "real_time": real_time}, as_of
    if real_time:
        raise click.UsageError(
            "--real-time applies to an as-of read; a latest read is the revised "
            "history, latest (revised)"
        )
    if latest:
        return {"latest": True}, "latest"
    click.echo(f"duk macro: {LATEST_BY_DEFAULT}", err=True)
    return {"latest": True}, "none (latest by default)"


def _fail(logger, message: str):
    logger.error(message)
    click.echo(f"Error: {message}", err=True)
    sys.exit(1)


def _db(ctx, logger, read: str, **kwargs):
    """Run one read of duk.datasource.macro against the warehouse, or exit 1."""
    cli = _cli()
    cli.require_source_credentials(ctx, "db")
    from duk.datasource import macro as ds_macro
    from duk.datasource.base import DataSourceError

    try:
        return getattr(ds_macro, read)(dsn=ctx.obj["config"].dsn, **kwargs)
    except DataSourceError as exc:
        _fail(logger, str(exc))
    except Exception as exc:  # noqa: BLE001 -- one line, the cause in the log
        _fail(logger, f"Failed to read {read}: {exc}")


def _vendor(ctx, logger, read: str, **kwargs):
    """Run one vendor read through dismal, or exit 1. Says, before anything else,
    that nothing is stored."""
    from duk.datasource import macro_vendor
    from duk.datasource.base import DataSourceError

    source = ctx.obj["source"]
    try:
        panel = getattr(macro_vendor, read)(
            dismal_path=ctx.obj["config"].dismal_path, **kwargs
        )
    except DataSourceError as exc:
        _fail(logger, str(exc))
    version = panel.lineage.get("dismal_version")
    click.echo(
        f"duk macro: -S {source}: {macro_vendor.BASIS}"
        + (f"; dismal {version}" if version else ""),
        err=True,
    )
    return panel


def _vendor_refuses(ctx, what: str):
    click.echo(
        f"Error: -S {ctx.obj['source']} cannot answer {what}. {_VENDOR_REACH}",
        err=True,
    )
    sys.exit(1)


_VENDOR_REACH = (
    "Through dismal, FRED answers series, obs (--latest), vintages and calendar "
    "(--release); BLS and BEA answer obs (current values in a -s/-e window). "
    "Everything else is the warehouse's (-S db)."
)


def _date(value, label):
    if value is None:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise click.UsageError(f"{label} '{value}' is not a date (YYYY-MM-DD)")


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def _plain(value, *, csv_cell=False):
    try:
        return plain(value, csv_cell=csv_cell)
    except FloatInExactOutput as exc:
        raise click.ClickException(f"internal: {exc}; report this") from exc


def exact_rows(table) -> list[dict]:
    try:
        return _exact_rows(table)
    except FloatInExactOutput as exc:
        raise click.ClickException(f"internal: {exc}; report this") from exc


def _lineage_lines(lineage: dict) -> list[str]:
    """The lineage block as the lines a table heads with and CSV writes to
    stderr."""
    lines = []
    if lineage.get("stored") is False:
        lines.append(
            f"{lineage.get('source')}: live vendor data, nothing stored, no fafnir "
            f"lineage; {lineage.get('read_basis') or 'as the vendor has it now'}"
        )
        if lineage.get("dismal_version"):
            lines.append(
                f"dismal {lineage['dismal_version']}, {lineage.get('contract')} "
                f"v{lineage.get('contract_version')}, sha256 "
                f"{str(lineage.get('payload_sha256'))[:12]}"
            )
        return lines
    as_of = lineage.get("as_of")
    basis = lineage.get("read_basis") or ""
    head = f"as of {as_of}" if basis == "as of" else basis or str(as_of)
    if lineage.get("real_time"):
        head += f" ({lineage['real_time']})"
    if lineage.get("requested") == "none (latest by default)":
        head += ", by default: give --as-of or --latest"
    lines.append(head)
    if lineage.get("probability"):
        # The regime read (fafnir ADR 0036 §6): what its numbers are, always said.
        model = lineage.get("model") or {}
        lines.append(
            f"{model.get('name')}@{model.get('version')}, {lineage.get('path')} "
            f"path: {lineage['probability']}"
        )
    flags = lineage.get("flags") or {}
    if any(flags.values()):
        lines.append("flags: " + ", ".join(f"{k} {v}" for k, v in flags.items() if v))
    withheld = lineage.get("withheld") or []
    if withheld:
        lines.append(
            "withheld (third_party, ADR 0034 §4): "
            + ", ".join(w["code"] for w in withheld)
        )
    inputs = lineage.get("inputs") or {}
    runs = inputs.get("ingestion_runs") or []
    if "ingestion_runs" in inputs:
        lines.append(
            "ingestion runs: " + (", ".join(str(r) for r in runs) if runs else "none")
        )
    if inputs.get("dismal_versions"):
        lines.append("dismal: " + ", ".join(inputs["dismal_versions"]))
    return lines


def _notes_to_stderr(lineage: dict) -> None:
    """What a reader must not miss whatever the format: series withheld."""
    withheld = lineage.get("withheld") or []
    if withheld:
        click.echo(
            "duk macro: withheld, third_party (ADR 0034 §4; this key or server is "
            "not served them): " + ", ".join(w["code"] for w in withheld),
            err=True,
        )


def _decimal_cells(rows, columns, numeric=frozenset()):
    """Rows for a table: decimal text as Decimal, so the table rounds it for
    display and nothing passes through a float."""
    numeric = _NUMERIC_COLUMNS | set(numeric)
    out = []
    for row in rows:
        cell = {}
        for column in columns:
            value = row.get(column)
            if isinstance(value, str) and column in numeric:
                try:
                    value = Decimal(value)
                except ArithmeticError:
                    pass
            elif isinstance(value, list):
                value = ", ".join(str(v) for v in value)
            cell[column] = value
        out.append(cell)
    return out


_NUMERIC_COLUMNS = frozenset({"value", "level", "base_value"})


def emit(
    panel,
    *,
    console,
    output,
    quiet,
    logger,
    default_name,
    title,
    rows=None,
    lineage=None,
    table_columns=None,
    extras=(),
    numeric_columns=(),
):
    """Rows and their lineage block as JSON (one object), CSV (rows on stdout, the
    block on stderr as ``#`` lines; a file gets ``.lineage.json`` beside it) or a
    table headed by the block."""
    lineage = panel.lineage if lineage is None else lineage
    rows = exact_rows(panel.table) if rows is None else rows
    extra_rows = {name: exact_rows(panel.extras[name]) for name in extras}
    _notes_to_stderr(lineage)
    columns = list(rows[0]) if rows else list(panel.table.column_names)

    def csv_text():
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    k: "" if v is None else _plain(v, csv_cell=True)
                    for k, v in row.items()
                }
            )
        return buffer.getvalue()

    def json_text():
        return json.dumps(
            {"lineage": lineage, "rows": rows, **extra_rows}, allow_nan=False
        )

    if output:
        path = Path(output)
        fmt = "json" if console == "json" else "csv"
        if path.is_dir():
            path = path / f"{default_name}.{fmt}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "json":
            path.write_text(json_text() + "\n", encoding="utf-8")
        else:
            path.write_text(csv_text(), encoding="utf-8")
            side = path.with_name(f"{path.stem}.lineage.json")
            side.write_text(
                json.dumps(lineage, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        logger.info(f"Data written to {path}")
        if not quiet:
            click.echo(f"Data written to {path}", err=console == "json")
    if quiet:
        return
    if console == "json":
        click.echo(json_text())
        return
    if console == "csv":
        click.echo(csv_text().rstrip("\n"))
        click.echo("\n".join(f"# {line}" for line in _lineage_lines(lineage)), err=True)
        if extras:
            click.echo(f"# --json adds the {' and '.join(extras)} records", err=True)
        return
    lines = _lineage_lines(lineage)
    if not rows:
        for line in lines:
            click.echo(line)
        click.echo("No rows.")
        return
    cli = _cli()
    from duk import table as tables

    shown = [c for c in (table_columns or columns) if c in columns]
    cli.echo_table(
        _decimal_cells(rows, shown, numeric_columns),
        shown,
        title=f"{title} — {lines[0]}",
        notes=lines[1:],
        footer=tables.plural(len(rows), "row"),
        decimals=TABLE_DECIMALS,
    )
    for name in extras:
        if extra_rows[name]:
            cols = list(extra_rows[name][0])
            cli.echo_table(
                _decimal_cells(extra_rows[name], cols),
                cols,
                title=name.capitalize(),
                footer=tables.plural(len(extra_rows[name]), "record"),
            )


def _with_requested(lineage: dict, requested: str) -> dict:
    """The block, with what the call asked for: an ISO date, ``latest``, or
    ``none (latest by default)``. A consumer checks ``as_of`` against its own
    request and refuses a mismatch (ADR 0033 §6)."""
    return {**lineage, "requested": requested}


# ---------------------------------------------------------------------------
# The group
# ---------------------------------------------------------------------------
@click.group()
@click.pass_context
def macro(ctx):
    """
    Economic indicators: the registry, panels, one series, vintages, releases.

    Read from the warehouse (-S db, the default; fafnir ADRs 0032, 0033), or
    live from FRED, BLS or BEA through dismal (-S fred|bls|bea), which stores
    nothing and has no fafnir lineage.

    A value read says when: --as-of DATE reads what was known before DATE's
    session (strict unless --real-time dated), --latest the revised history. A
    bare call reads latest and says so on stderr and in the lineage block.

    --json and --csv write every value as decimal text, exactly as stored; a
    table rounds for display only. Every value read carries its lineage block:
    the as_of asked for, the ingestion runs, landed dismal documents and dismal
    versions, derivations, and what was withheld under a third_party licence.

    \b
    Examples:
      duk macro series
      duk macro series PAYEMS --json
      duk macro panel leading --as-of 2024-03-15 --grid month_end \\
          --transform yoy -s 2022-01-01 -e 2024-02-29
      duk macro obs PAYEMS --as-of 2024-03-15
      duk macro vintages PAYEMS -s 2024-01-01 -e 2024-02-01 --latest
      duk macro calendar -s 2024-01-01 -e 2024-03-31
      duk macro panel coincident --as-of 2024-06-28 --for-series dates.csv \\
          --lag 1 --csv
      duk -S fred macro vintages PAYEMS -s 2024-01-01 -e 2024-02-01
    """


# ---------------------------------------------------------------------------
# series
# ---------------------------------------------------------------------------
_SERIES_COLUMNS = [
    "code",
    "title",
    "frequency",
    "panel",
    "state",
    "licence",
    "served_as",
    "first_obs_date",
    "last_obs_date",
    "vintages",
]


@macro.command("series")
@click.argument("codes", nargs=-1)
@_output_options
@click.pass_context
def series_cmd(
    ctx, codes, verbose, quiet, output_table, output_csv, output_json, output
):
    """
    The registry: what each series is, its classification, lifecycle, coverage
    and licence.

    With no CODE, every series. --json adds every classification record
    (canonical, empirical, owner) with its evidence, and every lifecycle record:
    the leads and lags measured at turning points, on revised data, which are
    evidence for a classification and never a dating rule. -S fred CODE reads
    FRED's description of a series instead.
    """
    logger = _logger(ctx, verbose)
    source = _source(ctx, "series")
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    if source == "db":
        panel = _db(ctx, logger, "indicator_series", codes=list(codes) or None)
        emit(
            panel,
            console=console,
            output=output,
            quiet=quiet,
            logger=logger,
            default_name="macro_series",
            title="Indicator series",
            table_columns=_SERIES_COLUMNS,
            extras=(
                ("classification", "lifecycle") if codes or console == "json" else ()
            ),
        )
        if not codes and console != "json" and not quiet:
            click.echo(
                "duk macro: name a CODE for its classification and lifecycle "
                "records, or --json for them all",
                err=True,
            )
        return
    if source != "fred":
        _vendor_refuses(ctx, "series: BLS and BEA describe no series through dismal")
    if len(codes) != 1:
        raise click.UsageError("-S fred macro series takes one CODE")
    panel = _vendor(ctx, logger, "fred_info", code=codes[0])
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="macro_series",
        title="FRED series",
    )


# ---------------------------------------------------------------------------
# panel and obs: values
# ---------------------------------------------------------------------------
def _value_options(func):
    options = [
        click.option(
            "--grid",
            type=click.Choice(GRIDS),
            help="native (one row per observation, the default), session (per NYSE "
            "session) or month_end; session and month_end need -s and -e",
        ),
        click.option(
            "--transform",
            type=click.Choice(TRANSFORMS),
            default="level",
            show_default=True,
            help="Within one vintage set: level, diff, pct, log_diff or yoy",
        ),
        click.option(
            "--wide",
            is_flag=True,
            help="One row per date, one column per series (values only; the flags "
            "stay in the lineage block)",
        ),
        click.option(
            "--for-series",
            "for_series",
            type=click.Path(exists=True, dir_okay=False),
            help="A CSV of dates (a 'date' column, or the first): write, for each, "
            "the indicators on the session --lag sessions before it, as known on "
            "that session",
        ),
        click.option(
            "--lag",
            type=click.IntRange(min=1),
            help="With --for-series: how many NYSE sessions before each date (1: "
            "the session before)",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


_PANEL_COLUMNS = [
    "code",
    "grid_date",
    "obs_date",
    "value",
    "base_value",
    "age_days",
    "vintage_source",
    "available_on",
    "flags",
]


def _flags(row: dict) -> str:
    marks = [k for k in ("strict_gap", "dated_by_rule", "hindsight") if row.get(k)]
    if row.get("label_basis"):
        marks.append(f"label:{row['label_basis']}")
    return " ".join(marks)


def _read_dates(path: str) -> list[dt.date]:
    """The dates of a --for-series file: its ``date`` column, or its first."""
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise click.UsageError(f"{path} is empty") from None
        column = header.index("date") if "date" in header else 0
        out = []
        for line, row in enumerate(reader, start=2):
            if not row or not row[column].strip():
                raise click.UsageError(f"{path}:{line}: no date")
            text = row[column].strip()
            try:
                out.append(dt.date.fromisoformat(text[:10]))
            except ValueError:
                raise click.UsageError(
                    f"{path}:{line}: '{text}' is not a date (YYYY-MM-DD)"
                ) from None
    if not out:
        raise click.UsageError(f"{path} holds no dates")
    return out


def lagged_sessions(
    dates: list[dt.date], sessions: list[dt.date], lag: int
) -> list[dt.date]:
    """For each date, the NYSE session ``lag`` sessions before it (strictly
    before: a date that is a session counts from the one before it). Refused when
    the calendar does not reach back far enough."""
    out = []
    for day in dates:
        i = bisect.bisect_left(sessions, day)
        if i - lag < 0:
            raise click.UsageError(
                f"the warehouse's NYSE calendar has no session {lag} before {day}"
            )
        out.append(sessions[i - lag])
    return out


def _for_series(ctx, logger, path, lag, read_kwargs, requested):
    """``--for-series``: the session grid, read over the lagged sessions, one
    output row per given date."""
    cli = _cli()
    cli.require_source_credentials(ctx, "db")
    from duk.datasource import db as ds_db
    from duk.datasource.base import DataSourceError

    dates = _read_dates(path)
    first, last = min(dates), max(dates)
    try:
        calendar = ds_db.calendar_days(
            dsn=ctx.obj["config"].dsn,
            exchange="NYSE",
            start_date=first - dt.timedelta(days=7 * lag + 14),
            end_date=last,
        )
    except DataSourceError as exc:
        _fail(logger, str(exc))
    sessions = sorted(
        (
            r["date"]
            if isinstance(r["date"], dt.date)
            else dt.date.fromisoformat(str(r["date"]))
        )
        for r in calendar
        if r["is_open"]
    )
    used = lagged_sessions(dates, sessions, lag)
    panel = _db(
        ctx,
        logger,
        "panel_indicators",
        grid="session",
        start_date=min(used).isoformat(),
        end_date=max(used).isoformat(),
        **read_kwargs,
    )
    rows = exact_rows(panel.table)
    codes = sorted({r["code"] for r in rows} | set(panel.lineage.get("series") or []))
    by: dict = {}
    for r in rows:
        by.setdefault(r["grid_date"], {})[r["code"]] = r["value"]
    out = [
        {
            "date": day.isoformat(),
            "session_date": s.isoformat(),
            **{c: by.get(s.isoformat(), {}).get(c) for c in codes},
        }
        for day, s in zip(dates, used)
    ]
    lineage = {
        **_with_requested(panel.lineage, requested),
        "for_series": {
            "dates": len(dates),
            "lag_sessions": lag,
            "calendar": "NYSE",
            "rule": "each date's row is the session grid on the session lag "
            "sessions before it: the indicators as known on that session",
        },
    }
    return panel, out, lineage


def _values(
    ctx,
    *,
    command,
    codes,
    panel_name,
    as_of,
    latest,
    real_time,
    grid,
    transform,
    start_date,
    end_date,
    wide,
    for_series,
    lag,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    frequency=None,
):
    logger = _logger(ctx, verbose)
    source = _source(ctx, command)
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    if source != "db":
        return _vendor_values(
            ctx,
            logger,
            command=command,
            codes=codes,
            as_of=as_of,
            latest=latest,
            real_time=real_time,
            grid=grid,
            transform=transform,
            start_date=start_date,
            end_date=end_date,
            wide=wide,
            for_series=for_series,
            frequency=frequency,
            console=console,
            quiet=quiet,
            output=output,
        )
    if frequency:
        raise click.UsageError("--frequency is for -S bea macro obs")
    if lag is not None and not for_series:
        raise click.UsageError("--lag goes with --for-series")
    when, requested = _when(as_of, latest, real_time)
    base = {
        "codes": codes or None,
        "panel": panel_name,
        "transform": transform,
        **when,
    }
    if for_series:
        if lag is None:
            raise click.UsageError(
                "--for-series needs --lag N: how many sessions before each date"
            )
        if grid not in (None, "session"):
            raise click.UsageError("--for-series reads the session grid")
        if start_date or end_date or wide:
            raise click.UsageError(
                "--for-series takes its dates from the file, and is wide already"
            )
        panel, rows, lineage = _for_series(
            ctx, logger, for_series, lag, base, requested
        )
        emit(
            panel,
            console=console,
            output=output,
            quiet=quiet,
            logger=logger,
            default_name=f"macro_{command}",
            title="Indicators lagged on the series' dates",
            rows=rows,
            lineage=lineage,
            numeric_columns=[c for c in (rows[0] if rows else {}) if c.isupper()],
        )
        return
    panel = _db(
        ctx,
        logger,
        "panel_indicators",
        grid=grid or "native",
        start_date=start_date,
        end_date=end_date,
        **base,
    )
    lineage = _with_requested(panel.lineage, requested)
    rows = exact_rows(panel.table)
    if wide:
        wrows = wide_rows(rows)
        emit(
            panel,
            console=console,
            output=output,
            quiet=quiet,
            logger=logger,
            default_name=f"macro_{command}",
            title="Indicators",
            rows=wrows,
            lineage=lineage,
            numeric_columns=[c for c in (wrows[0] if wrows else {}) if c != "date"],
        )
        return
    if console == "table":
        for r in rows:
            r["flags"] = _flags(r)
    columns = [
        c
        for c in _PANEL_COLUMNS
        if not (c == "base_value" and transform == "level")
        and not (c == "age_days" and (grid or "native") == "native")
    ]
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name=f"macro_{command}",
        title="Indicators" if command == "panel" else codes[0],
        rows=rows,
        lineage=lineage,
        table_columns=columns,
    )


def _vendor_values(
    ctx,
    logger,
    *,
    command,
    codes,
    as_of,
    latest,
    real_time,
    grid,
    transform,
    start_date,
    end_date,
    wide,
    for_series,
    frequency,
    console,
    quiet,
    output,
):
    source = ctx.obj["source"]
    if command == "panel":
        _vendor_refuses(
            ctx,
            "a panel: membership, grids and availability are the warehouse's",
        )
    if as_of:
        _vendor_refuses(
            ctx,
            "--as-of: fafnir's as-of rule (known from the session after a value is "
            "available) needs the release times and calendar the warehouse stores. "
            "-S fred macro vintages CODE shows ALFRED's real-time periods",
        )
    if real_time or grid not in (None, "native") or transform != "level" or wide:
        _vendor_refuses(
            ctx,
            "--real-time, --grid, --transform or --wide: the warehouse's arithmetic",
        )
    if for_series:
        _vendor_refuses(ctx, "--for-series: it reads the warehouse's session grid")
    requested = "latest"
    if not latest:
        click.echo(f"duk macro: {LATEST_BY_DEFAULT}", err=True)
        requested = "none (latest by default)"
    start = _date(start_date, "--start-date")
    end = _date(end_date, "--end-date")
    code = codes[0]
    if source == "fred":
        if frequency:
            raise click.UsageError("--frequency is for -S bea macro obs")
        panel = _vendor(
            ctx, logger, "fred_latest", code=code, start_date=start, end_date=end
        )
    elif source == "bls":
        if frequency:
            raise click.UsageError("--frequency is for -S bea macro obs")
        panel = _vendor(
            ctx, logger, "bls_values", code=code, start_date=start, end_date=end
        )
    else:
        if not frequency:
            raise click.UsageError("-S bea macro obs needs --frequency M or Q")
        panel = _vendor(
            ctx,
            logger,
            "bea_values",
            code=code,
            frequency=frequency,
            start_date=start,
            end_date=end,
        )
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name=f"macro_{command}",
        title=f"{code} ({source}, live)",
        lineage=_with_requested(panel.lineage, requested),
    )


@macro.command("panel")
@click.argument("name", type=click.Choice(PANELS))
@_when_options
@_real_time_option
@click.option("--codes", help="More series to read beside the panel, comma-separated")
@_range_options
@_value_options
@_output_options
@click.pass_context
def panel_cmd(
    ctx,
    name,
    as_of,
    latest,
    real_time,
    codes,
    start_date,
    end_date,
    grid,
    transform,
    wide,
    for_series,
    lag,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    A panel's members as of a date or latest, on a grid, transformed.

    NAME is leading, coincident or lagging (the composite panels' members), none
    (series in no composite panel, such as the rates and spreads), or composites
    (EI_LEADING, EI_COINCIDENT and EI_LAGGING, stored by fafnir's `indicators
    composite update`, EI-13). A label (USREC) is never a panel member: read it
    with --codes or `duk macro obs`.

    Rows are long (one per series and date) with each row's flags (strict_gap,
    dated_by_rule, hindsight, label_basis); --wide pivots to one column per
    series. --for-series DATES.csv --lag N writes the indicators lagged N
    sessions on each date of a univariate series.
    """
    _values(
        ctx,
        command="panel",
        codes=[c.strip() for c in (codes or "").split(",") if c.strip()],
        panel_name=name,
        as_of=as_of,
        latest=latest,
        real_time=real_time,
        grid=grid,
        transform=transform,
        start_date=start_date,
        end_date=end_date,
        wide=wide,
        for_series=for_series,
        lag=lag,
        verbose=verbose,
        quiet=quiet,
        output_table=output_table,
        output_csv=output_csv,
        output_json=output_json,
        output=output,
    )


@macro.command("obs")
@click.argument("code")
@_when_options
@_real_time_option
@_range_options
@_value_options
@click.option(
    "--frequency",
    type=click.Choice(("M", "Q")),
    help="-S bea only: the table's frequency to read",
)
@_output_options
@click.pass_context
def obs_cmd(
    ctx,
    code,
    as_of,
    latest,
    real_time,
    start_date,
    end_date,
    grid,
    transform,
    wide,
    for_series,
    lag,
    frequency,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    One series as of a date or latest, on a grid, transformed.

    The warehouse's read (-S db) takes everything `duk macro panel` takes. Live
    through dismal: -S fred reads every observation's current value (latest only;
    -s/-e narrow it), -S bls a BLS series id and -S bea a DATASET/TABLE/KEY with
    --frequency, each in a -s/-e window. Nothing read live is stored.
    """
    _values(
        ctx,
        command="obs",
        codes=[code],
        panel_name=None,
        as_of=as_of,
        latest=latest,
        real_time=real_time,
        grid=grid,
        transform=transform,
        start_date=start_date,
        end_date=end_date,
        wide=wide,
        for_series=for_series,
        lag=lag,
        frequency=frequency,
        verbose=verbose,
        quiet=quiet,
        output_table=output_table,
        output_csv=output_csv,
        output_json=output_json,
        output=output,
    )


# ---------------------------------------------------------------------------
# vintages
# ---------------------------------------------------------------------------
_VINTAGE_COLUMNS = [
    "code",
    "obs_date",
    "realtime_start",
    "realtime_end",
    "value",
    "vintage_source",
    "available_on",
    "dated_by_rule",
]


@macro.command("vintages")
@click.argument("codes", nargs=-1, required=True)
@_when_options
@_range_options
@_output_options
@click.pass_context
def vintages_cmd(
    ctx,
    codes,
    as_of,
    latest,
    start_date,
    end_date,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Every vintage of the observations from -s to -e: the revision history.

    --as-of DATE shows the vintages known before DATE's session, each with
    realtime_end as it was known then; --latest every vintage. value is the
    stored decimal, value_text the source's text ('.' kept for a withdrawn
    value). -S fred CODE reads ALFRED's real-time periods live, as ALFRED dates
    them, and stores nothing.
    """
    logger = _logger(ctx, verbose)
    source = _source(ctx, "vintages")
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    if source == "db":
        when, requested = _when(as_of, latest, None)
        panel = _db(
            ctx,
            logger,
            "panel_indicator_vintages",
            codes=list(codes),
            start_date=start_date,
            end_date=end_date,
            **{k: v for k, v in when.items() if k != "real_time"},
        )
    else:
        if source != "fred":
            _vendor_refuses(ctx, "vintages: BLS and BEA keep current values only")
        if len(codes) != 1:
            raise click.UsageError("-S fred macro vintages takes one CODE")
        if as_of:
            _vendor_refuses(
                ctx,
                "--as-of: these are ALFRED's periods as ALFRED dates them; the "
                "warehouse reads as of a date (-S db)",
            )
        requested = "latest"
        if not latest:
            click.echo(f"duk macro: {LATEST_BY_DEFAULT}", err=True)
            requested = "none (latest by default)"
        panel = _vendor(
            ctx,
            logger,
            "fred_vintages",
            code=codes[0],
            start_date=_date(start_date, "--start-date"),
            end_date=_date(end_date, "--end-date"),
        )
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="macro_vintages",
        title="Vintages",
        lineage=_with_requested(panel.lineage, requested),
        table_columns=_VINTAGE_COLUMNS,
    )


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------
@macro.command("calendar")
@click.option("-s", "--start-date", required=True, help="First date (YYYY-MM-DD)")
@click.option("-e", "--end-date", required=True, help="Last date (YYYY-MM-DD)")
@click.option(
    "--codes", help="Only the releases that publish these series (comma-separated)"
)
@click.option(
    "--release",
    "release_id",
    type=click.IntRange(min=1),
    help="-S fred only: FRED's release id",
)
@_output_options
@click.pass_context
def calendar_cmd(
    ctx,
    start_date,
    end_date,
    codes,
    release_id,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Release dates in an explicit range: nothing is counted from today.

    From the warehouse, every release's dates (or those publishing --codes),
    each with its kind (regular, annual, benchmark, where a reviewed file says
    so) and the series it publishes. -S fred --release ID reads FRED's calendar
    of one release live. A date is a schedule, not a guarantee that data is
    available on it.
    """
    logger = _logger(ctx, verbose)
    source = _source(ctx, "calendar")
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    if source == "db":
        if release_id is not None:
            raise click.UsageError("--release is for -S fred; use --codes here")
        panel = _db(
            ctx,
            logger,
            "indicator_calendar",
            start_date=start_date,
            end_date=end_date,
            codes=[c.strip() for c in (codes or "").split(",") if c.strip()] or None,
        )
    else:
        if source != "fred":
            _vendor_refuses(ctx, "calendar: only FRED's release calendar is read")
        if release_id is None:
            raise click.UsageError("-S fred macro calendar needs --release ID")
        if codes:
            raise click.UsageError("--codes is the warehouse's (-S db)")
        panel = _vendor(
            ctx,
            logger,
            "fred_calendar",
            release_id=release_id,
            start_date=_date(start_date, "--start-date"),
            end_date=_date(end_date, "--end-date"),
        )
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="macro_calendar",
        title="Release calendar",
    )


@macro.command("regime")
@_when_options
@click.option(
    "--path",
    type=click.Choice(["realtime", "run"]),
    default="realtime",
    show_default=True,
    help="realtime: one run per as-of date (daily, else backfill); run: the last "
    "run known at the date",
)
@click.option(
    "--model",
    metavar="NAME@VERSION",
    help="The model version (the one " "loaded when only one is)",
)
@click.option("-s", "--start-date", help="realtime: the first as-of date (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="realtime: the last as-of date (YYYY-MM-DD)")
@_output_options
@click.pass_context
def regime_cmd(
    ctx,
    as_of,
    latest,
    path,
    model,
    start_date,
    end_date,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    The business-cycle regime model: a filtered probability; not a forecast.

    Each run estimates the model as known at its as-of date and gives the
    probability of contraction and expansion for its reference month, the last
    month the coincident composite had then (fafnir ADR 0036; fu ADR 0012). The
    real-time path is one run per as-of date, daily or else backfill; --as-of T
    reads the runs known at T (as_of <= T). Nothing is projected past the
    reference month.

    \b
      duk macro regime --latest --path run
      duk macro regime --as-of 2024-03-15 -s 2020-01-01 --csv
    """
    logger = _logger(ctx, verbose)
    if _source(ctx, "regime") != "db":
        _vendor_refuses(ctx, "regime: the regime runs are the warehouse's")
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    when, requested = _when(as_of, latest, None)
    when.pop("real_time", None)  # a regime run reads strictly; there is no mode
    panel = _db(
        ctx,
        logger,
        "regime_probabilities",
        path=path,
        model=model,
        start_date=start_date,
        end_date=end_date,
        **when,
    )
    emit(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="macro_regime",
        title="Regime probabilities",
        lineage=_with_requested(panel.lineage, requested),
        table_columns=[
            "as_of",
            "reference_month",
            "state",
            "probability",
            "run_type",
        ],
        numeric_columns=("probability",),
    )
