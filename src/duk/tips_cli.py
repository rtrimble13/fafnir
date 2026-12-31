"""
``duk tips``: Treasury inflation-protected securities (fafnir ADR 0046).

    duk tips list                      the outstanding issues' terms
    duk tips index -s D -e D           the daily reference CPI (--cusip: index ratios)
    duk tips prices                    a day's prices, actual or estimated, and yields

``--json`` and ``--csv`` write every rate and price as decimal text, never a binary
float; a table rounds yields for display only.
"""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal
from pathlib import Path

import click

from duk.macro_cli import _cli, _fail, _logger, _output_options
from duk.macro_rows import plain


def _read(ctx, logger, name: str, **kwargs) -> dict:
    """One read of ``duk.datasource.tips``, or one line of error and exit 1."""
    if ctx.obj.get("source", "db") != "db":
        _fail(logger, "tips reads the warehouse only (-S db)")
    _cli().require_source_credentials(ctx, "db")
    from duk.datasource import tips as ds_tips
    from duk.datasource.base import DataSourceError

    try:
        return getattr(ds_tips, name)(dsn=ctx.obj["config"].dsn, **kwargs)
    except DataSourceError as exc:
        _fail(logger, str(exc))
    except Exception as exc:  # noqa: BLE001 -- one line, the cause in the log
        _fail(logger, f"Failed to read {name}: {exc}")


def _split(cusips) -> list[str] | None:
    return [c.strip() for c in (cusips or "").split(",") if c.strip()] or None


def _cells(row: dict) -> dict:
    """One row for a table."""
    cells = {}
    for k, v in row.items():
        if k == "real_yield_pct" and v is not None:
            v = v.quantize(Decimal("0.001"))
        elif isinstance(v, list):
            v = ", ".join(d.isoformat() for d in v)
        cells[k] = None if v is None else str(v)
    return cells


def _emit(
    answer, *, console, quiet, output, name: str, title: str, empty: str, cells=_cells
) -> None:
    """The rows as JSON (one object with the lineage block), CSV (a file gets
    ``.lineage.json`` beside it) or a table, each row through ``cells``. ``-o`` writes
    CSV unless ``--json``."""
    rows, lineage = answer["rows"], answer["lineage"]

    def json_text():
        exact = [{k: plain(v) for k, v in r.items()} for r in rows]
        return json.dumps({"lineage": lineage, "rows": exact}, allow_nan=False)

    def csv_text():
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        if rows:
            writer.writerow(rows[0])
        for r in rows:
            cells = (plain(v, csv_cell=True) for v in r.values())
            writer.writerow("" if c is None else c for c in cells)
        return buffer.getvalue().rstrip("\n")

    if output:
        path = Path(output)
        fmt = "json" if console == "json" else "csv"
        if path.is_dir():
            path = path / f"{name}.{fmt}"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json_text() if fmt == "json" else csv_text()
        path.write_text(text + "\n", encoding="utf-8")
        if fmt == "csv":
            path.with_name(f"{path.stem}.lineage.json").write_text(
                json.dumps(lineage, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        if not quiet:
            click.echo(f"Data written to {path}", err=True)
    if quiet:
        return
    if console in ("json", "csv"):
        click.echo(json_text() if console == "json" else csv_text())
        if not rows:
            click.echo(empty, err=True)
        return
    if not rows:
        click.echo(empty)
        return
    from duk import table as tables

    shown = [cells(r) for r in rows]
    _cli().echo_table(
        shown, list(shown[0]), title=title, footer=tables.plural(len(rows), "row")
    )


def _as_of_option(func):
    return click.option(
        "--as-of",
        metavar="DATE",
        help="Read what was known at the end of this day (YYYY-MM-DD)",
    )(func)


@click.group()
def tips():
    """Treasury inflation-protected securities: terms, index ratios, prices.

    \b
      duk tips list                                    # what can be bought now
      duk tips index -s 2026-12-01 -e 2026-12-31 --cusip 91282CRR4
      duk tips prices --json                           # the last day held

    A price is per 100 of par, clean and before inflation adjustment; multiply it by
    the index ratio for dollars.
    """


@tips.command("list")
@click.option("--cusip", "cusips", metavar="CUSIPS", help="Only these, comma-separated")
@click.option("--include-matured", is_flag=True, help="Matured issues too")
@_as_of_option
@_output_options
@click.pass_context
def list_cmd(
    ctx,
    cusips,
    include_matured,
    as_of,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """Each issue's coupon, dates, reference CPI base and reopenings, by maturity."""
    logger = _logger(ctx, verbose)
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    answer = _read(
        ctx,
        logger,
        "tips_securities",
        as_of=as_of,
        include_matured=include_matured,
        cusips=_split(cusips),
    )
    _emit(
        answer,
        console=console,
        quiet=quiet,
        output=output,
        name="tips",
        title="TIPS",
        empty="No TIPS: none is loaded, or none was outstanding then.",
    )


@tips.command("index")
@click.option("-s", "--start-date", required=True, help="First day (YYYY-MM-DD)")
@click.option("-e", "--end-date", required=True, help="Last day (YYYY-MM-DD)")
@click.option("--cusip", help="This issue's index ratio on each day")
@_as_of_option
@_output_options
@click.pass_context
def index_cmd(
    ctx,
    start_date,
    end_date,
    cusip,
    as_of,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """The daily reference CPI as Treasury published it, and an issue's index ratio."""
    logger = _logger(ctx, verbose)
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    answer = _read(
        ctx,
        logger,
        "tips_index",
        start_date=start_date,
        end_date=end_date,
        cusip=cusip,
        as_of=as_of,
    )
    _emit(
        answer,
        console=console,
        quiet=quiet,
        output=output,
        name="tips-index",
        title=f"Index ratio of {cusip.upper()}" if cusip else "Reference CPI",
        empty="No reference CPI held for those days.",
    )


@tips.command("prices")
@click.option("-s", "--start-date", help="First day (default: the last day held)")
@click.option("-e", "--end-date", help="Last day (default: the first)")
@click.option("--cusip", "cusips", metavar="CUSIPS", help="Only these, comma-separated")
@click.option(
    "--actual-only", is_flag=True, help="Only Treasury's own prices, no estimates"
)
@_as_of_option
@_output_options
@click.pass_context
def prices_cmd(
    ctx,
    start_date,
    end_date,
    cusips,
    actual_only,
    as_of,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """Each issue's price and the real yield it implies.

    price_from says which price it is: Treasury's end_of_day, buy or sell where its
    file was loaded, otherwise an estimate inferred from the Federal Reserve Board's
    fitted real yield curve. An estimate values a holding. It is not a quote, and it
    cannot say whether an issue is rich or cheap: use --actual-only for that.
    """
    logger = _logger(ctx, verbose)
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    answer = _read(
        ctx,
        logger,
        "tips_prices",
        start_date=start_date,
        end_date=end_date or start_date,
        cusips=_split(cusips),
        as_of=as_of,
        actual_only=actual_only,
    )
    _emit(
        answer,
        console=console,
        quiet=quiet,
        output=output,
        name="tips-prices",
        title="TIPS prices per 100 of par, before inflation adjustment",
        empty="No TIPS prices held for those days.",
    )
