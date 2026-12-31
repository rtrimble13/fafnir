"""
``duk fund``: what a fund is made of (fafnir ADR 0047).

    duk fund mix ZZGRX                 its asset class, region, country, sector splits

``--json`` and ``--csv`` write every share as decimal text, a fraction of net assets;
a table shows percent.
"""

from __future__ import annotations

import click

from duk.macro_cli import _cli, _fail, _logger, _output_options
from duk.tips_cli import _emit


@click.group()
def fund():
    """A fund's published splits by asset class, geography and sector.

    \b
      duk fund mix ZZGRX
      duk fund mix ZZGRX ZZBDX --dimension sector --json

    The figures are the fund's own, loaded by hand on the fafnir host. For every
    position a fund filed with the SEC, see `fafnir holdings show` there.
    """


def _shown(row: dict) -> dict:
    """One row for a table: the share as percent, without the bookkeeping."""
    return {
        "symbol": row["symbol"],
        "dimension": row["dimension"],
        "label": row["label"],
        "percent": f"{row['weight'] * 100:.2f}",
        "as_of_date": str(row["as_of_date"]),
        "source": row["source"],
    }


@fund.command("mix")
@click.argument("symbols", nargs=-1, required=True)
@click.option(
    "--dimension",
    "dimensions",
    multiple=True,
    type=click.Choice(["asset_class", "region", "country", "sector"]),
    help="Only this split (repeatable)",
)
@click.option(
    "--as-of",
    metavar="DATE",
    help="Read what had been published by the end of this day (YYYY-MM-DD)",
)
@_output_options
@click.pass_context
def mix_cmd(
    ctx,
    symbols,
    dimensions,
    as_of,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
):
    """What each fund is made of, by asset class, region, country and sector.

    The newest split held of each kind. Shares may add up to less than 100%: the rest
    is not known. Accepts tickers and sid:, cusip:, isin: or cik: identifiers.
    """
    logger = _logger(ctx, verbose)
    console = _cli().output_format(ctx, output_table, output_csv, output_json)
    if ctx.obj.get("source", "db") != "db":
        _fail(logger, "fund reads the warehouse only (-S db)")
    _cli().require_source_credentials(ctx, "db")
    from duk.datasource import funds as ds_funds
    from duk.datasource.base import DataSourceError

    try:
        answer = ds_funds.fund_mix(
            dsn=ctx.obj["config"].dsn,
            symbols=list(symbols),
            as_of=as_of,
            dimensions=list(dimensions) or None,
        )
    except DataSourceError as exc:
        _fail(logger, str(exc))
    except Exception as exc:  # noqa: BLE001 -- one line, the cause in the log
        _fail(logger, f"Failed to read fund_mix: {exc}")
    without = answer["lineage"]["without_mix"]
    if without and answer["rows"] and not quiet:
        click.echo(f"No splits held: {', '.join(without)}", err=True)
    _emit(
        answer,
        console=console,
        quiet=quiet,
        output=output,
        name="fund-mix",
        title="Fund splits",
        empty="No splits held for that fund, date and dimension.",
        cells=_shown,
    )
