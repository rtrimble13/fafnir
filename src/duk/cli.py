"""
CLI entry point for duk.

This module provides the main command-line interface using Click.
"""

import csv
import datetime as dt
import difflib
import io
import json
import logging
import re
import sys
from decimal import Decimal
from pathlib import Path

import click
from click.core import ParameterSource

from duk import __version__, company_summary, identifiers
from duk import table as tables
from duk._deferred import pandas as pd
from duk._lazy import lazy_import
from duk.config import get_config
from duk.datasource import base as ds_base
from duk.datasource import db as ds_db
from duk.format_utils import (
    DEFAULT_DECIMALS,
    format_price_columns,
    plain_records,
    round_price_columns,
)
from duk.indicators import (
    calculate_ema,
    calculate_macd,
    calculate_rsi,
    calculate_sma,
)
from duk.logging_config import enable_console_logging, setup_logging
from duk.ls_utils import process_industries, process_sectors
from duk.return_utils import (
    annualized_return,
    cumulative_log_return,
    cumulative_simple_return,
    log_return,
    price_difference,
    simple_return,
)
from duk.stats import compute_summary_stats, format_summary_stats, summary_stats_rows

# The vendor clients, loaded when a command reaches a vendor: they bring requests
# and HTTP plumbing a warehouse read never needs (duk._lazy).
fmp_api = lazy_import("duk.fmp_api")
ds_live = lazy_import("duk.datasource.live")
ds_sharadar = lazy_import("duk.datasource.sharadar")

# The indicator vendors `duk -S ... macro` reads through dismal (fafnir ADR 0033 §6):
# `duk macro`'s alone (duk.datasource.macro_vendor.VENDORS).
MACRO_VENDORS = ("fred", "bls", "bea")

# Key rate tenors for yield curve analysis
KEY_RATE_TENORS = ["year1", "year5", "year10", "year20", "year30"]


# ---------------------------------------------------------------------------
# Output format: a table for a person, CSV or JSON for a program
# ---------------------------------------------------------------------------

TABLE_HELP = "Output a bordered table (the default when stdout is a terminal)"
CSV_HELP = "Output data as CSV (the default when stdout is not a terminal)"


def table_option(func):
    """``--table``, beside every command's ``--csv`` and ``--json``."""
    return click.option("--table", "output_table", is_flag=True, help=TABLE_HELP)(func)


def output_format(ctx, output_table, output_csv, output_json):
    """``table``, ``csv`` or ``json``: the flag given, else ``DUK_FORMAT`` /
    ``[general].console_format``, else a table on a terminal and CSV in a pipe
    (:func:`duk.table.resolve_format`). Two flags at once exit 1."""
    cfg = ctx.obj.get("config") if ctx.obj else None
    try:
        return tables.resolve_format(
            table=output_table,
            csv=output_csv,
            json=output_json,
            configured=getattr(cfg, "console_format", None),
        )
    except tables.FormatError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


def echo_table(rows, columns=None, **kwargs):
    """Render ``rows`` (records or a DataFrame) as a table on stdout, fitted to the
    terminal, in the characters stdout can encode."""
    style = tables.style_for_stream(sys.stdout)
    footer = kwargs.pop("footer", None)
    title = kwargs.pop("title", None)
    notes = kwargs.pop("notes", None) or []
    if isinstance(rows, pd.DataFrame):
        records = rows.to_dict(orient="records")
        columns = columns or list(rows.columns)
    else:
        records = list(rows)
    built = tables.table_from_rows(
        records, columns, style=style, title=title, footer=footer, **kwargs
    )
    built.notes = list(notes)
    click.echo(
        tables.render(
            built,
            style=style,
            max_width=tables.terminal_width(sys.stdout),
            color=tables.color_enabled(),
        )
    )


def echo_empty(console, message, *, quiet, json_value="[]"):
    """Say that a command found nothing, in the form its output takes.

    With --json the answer is still JSON -- ``[]`` for a list of records, ``null``
    where the command prints one object -- and the sentence goes to stderr, so a
    program parsing stdout never meets prose. As CSV or a table it is the
    sentence on stdout, as it always was. Exit 0 either way: nothing found is an
    answer, not a failure. ``-q`` prints neither.
    """
    if quiet:
        return
    if console == "json":
        click.echo(json_value)
        click.echo(message, err=True)
    else:
        click.echo(message)


def echo_summary_table(stats, *, title="Summary statistics", precision=4):
    """`--summary` as a table: one row per numeric column."""
    if stats is None:
        click.echo("No statistics available")
        return
    footer = tables.plural(stats["n_observations"], "observation")
    if stats.get("min_date") is not None and stats.get("max_date") is not None:
        footer += f" · {stats['min_date']} → {stats['max_date']}"
    rows = summary_stats_rows(stats)
    if not rows:
        click.echo(f"{title}: no numeric columns. {footer}")
        return
    echo_table(rows, title=title, footer=footer, decimals=precision)


def bars_footer(count, first, last, *, symbol, adjusted, frequency, market_cap=False):
    """``61 bars · AAPL · raw · day · 2024-01-02 → 2024-03-28``; ``first`` and
    ``last`` are dates, or None to leave the span out. Beside adjusted prices, a
    market cap column is said to be unadjusted: it is a dollar amount."""
    parts = [
        tables.plural(count, "bar"),
        symbol,
        "adjusted" if adjusted else "raw",
        frequency,
    ]
    if first is not None and last is not None:
        parts.append(f"{first.isoformat()} → {last.isoformat()}")
    if market_cap and adjusted:
        parts.append("market_cap unadjusted")
    return " · ".join(parts)


def bar_footer(frame, *, symbol, adjusted, frequency, market_cap=False):
    """:func:`bars_footer` for a frame with a ``date`` column."""
    dated = "date" in frame.columns and len(frame)
    return bars_footer(
        len(frame),
        pd.Timestamp(frame["date"].iloc[0]).date() if dated else None,
        pd.Timestamp(frame["date"].iloc[-1]).date() if dated else None,
        symbol=symbol,
        adjusted=adjusted,
        frequency=frequency,
        market_cap=market_cap,
    )


def match_column(df, column):
    """``column`` as ``df`` spells it, matched case-insensitively when there is
    exactly one such column; otherwise unchanged, so the caller's "not found"
    names what was typed."""
    if column in df.columns:
        return column
    found = [c for c in df.columns if str(c).lower() == str(column).lower()]
    return found[0] if len(found) == 1 else column


def apply_precision_to_dataframe(df, precision, exclude_columns=None):
    """
    Apply precision rounding to numeric columns in a DataFrame.

    Args:
        df: pandas DataFrame to apply precision to
        precision: Number of decimal places to round to
        exclude_columns: List of column names to exclude from rounding
            (default: ['date'])

    Returns:
        The modified DataFrame with precision applied
    """
    if exclude_columns is None:
        exclude_columns = ["date"]

    # Select numeric columns
    numeric_columns = df.select_dtypes(include=["float", "int"]).columns
    # Exclude specified columns
    numeric_columns = [col for col in numeric_columns if col not in exclude_columns]
    # Apply rounding
    df[numeric_columns] = df[numeric_columns].round(precision)
    return df


def parse_security_argument(argument):
    """Parse a SYMBOL argument that may be ``cik:``/``isin:``/``cusip:`` prefixed.

    Exits 1 on a malformed identifier rather than letting it reach a data source:
    ``cik:51413`` transposed is not a lookup that should come back "no data found",
    which is what sending it on as a ticker would produce.
    """
    try:
        return identifiers.parse(argument)
    except identifiers.IdentifierError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


def require_source_credentials(ctx, source, *, needs_key=True):
    """Exit 1 with an actionable message when the active source cannot be read.

    ``db`` needs a DSN or an API address; ``fmp`` and ``sharadar`` need that vendor's key. Stated
    once so every command gives the same instruction, and so a missing DSN under
    the db default reads as configuration advice rather than a psycopg traceback.
    """
    cfg = ctx.obj["config"]
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if source == "db":
        if not cfg.dsn:
            logger.error("No warehouse DSN or API address configured")
            click.echo(
                "Error: no fafnir DSN configured. Set FAFNIR_DSN or [database].dsn "
                "in ~/.dukrc (or, for the HTTP API, FAFNIR_API_URL / "
                "[api].fafnir_url and a key), or read a vendor directly with "
                "-S fmp / -S sharadar.",
                err=True,
            )
            sys.exit(1)
        return None
    if not needs_key:
        return None
    if source == "fmp":
        if not cfg.fmp_key:
            logger.error("FMP API key not configured")
            click.echo(
                "Error: FMP API key not configured. Set FMP_API_KEY environment "
                "variable or add fmp_key to [api] section in ~/.dukrc",
                err=True,
            )
            sys.exit(1)
        return cfg.fmp_key
    if source == "sharadar":
        if not cfg.sharadar_key:
            logger.error("Sharadar API key not configured")
            click.echo(
                "Error: Sharadar API key not configured. Set SHARADAR_API_KEY "
                "environment variable or add sharadar_key to [api] section in "
                "~/.dukrc",
                err=True,
            )
            sys.exit(1)
        return cfg.sharadar_key
    return None


def resolve_security_identifier(ctx, identifier):
    """Turn an identifier into the ``(symbol, security_id)`` of one security.

    ``security_id`` is None in live mode, which has no security master; the ticker
    the vendor returned is the whole of what live resolution yields.

    Never picks among several. A CIK is an issuer and an issuer can list more than
    one class, so "the first one" would silently answer about GOOG when the caller
    meant GOOGL -- the same reason a name matching several companies prints a
    did-you-mean and stops.
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    cfg = ctx.obj["config"]
    source = ctx.obj.get("source", "db")

    if identifier.scheme == identifiers.TICKER_AT and source != "db":
        click.echo(
            f"Error: {identifier.describe()} resolves through the warehouse's "
            "ticker history; use -S db.",
            err=True,
        )
        sys.exit(1)
    if identifier.scheme == identifiers.SECURITY_ID and source != "db":
        click.echo(
            f"Error: {identifier.describe()} is the warehouse's own key; a vendor "
            "has no such identifier. Use -S db.",
            err=True,
        )
        sys.exit(1)

    if source == "sharadar":
        # Sharadar's TICKERS carries CUSIPs and the CIK, but duk does not read it
        # yet; the warehouse (which will hold the permaticker link) and FMP's
        # search both resolve identifiers today. Refuse rather than guess.
        click.echo(
            f"Error: {identifier.describe()} cannot be resolved against the "
            "Sharadar source yet; pass a ticker, or resolve it with -S db / -S fmp.",
            err=True,
        )
        sys.exit(1)

    try:
        if source == "db":
            candidates = ds_db.resolve_identifier(dsn=cfg.dsn, identifier=identifier)
        else:
            candidates = ds_live.resolve_identifier(
                api_key=cfg.fmp_key, identifier=identifier
            )
    except Exception as exc:
        logger.error(f"Identifier lookup failed: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    if not candidates:
        click.echo(f"No security found for {identifier.describe()}.", err=True)
        sys.exit(1)
    if len(candidates) > 1:
        click.echo(
            f"{identifier.describe()} matches {len(candidates)} securities. "
            "Re-run with one of these tickers:",
            err=True,
        )
        click.echo(company_summary.render_candidates(candidates), err=True)
        sys.exit(1)

    matched = candidates[0]
    logger.info(f"Resolved {identifier.describe()} to {matched['symbol']}")
    return matched["symbol"], matched.get("security_id")


def hint_reused_ticker(ctx, identifier):
    """On stderr, when a bare ticker has named more than one security: which, and
    the ``TICKER@YYYY-MM-DD`` form that reaches each (#80).

    The bare ticker still answers as it always has -- the security holding it now,
    or that held it last -- so a script's output is unchanged. Best effort: a
    failed lookup here never fails the command.
    """
    if not identifier.is_ticker or ctx.obj.get("source", "db") != "db":
        return
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    try:
        periods = ds_db.ticker_periods(
            dsn=ctx.obj["config"].dsn, symbol=identifier.value
        )
    except Exception as exc:  # noqa: BLE001 -- a hint, never a failure
        logger.debug(f"Ticker history lookup failed: {exc}")
        return
    if len(periods) < 2:
        return
    click.echo(
        f"Note: {identifier.value} has named {len(periods)} securities. The bare "
        "ticker reads the one holding it now, or last; for another, name a day "
        "it traded:",
        err=True,
    )
    click.echo(
        company_summary.render_ticker_periods(identifier.value, periods), err=True
    )


@click.group()
@click.version_option(version=__version__, message="%(version)s")
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    help="Path to configuration file (default: ~/.dukrc)",
)
@click.option(
    "--source",
    "-S",
    type=click.Choice(
        ["db", "fmp", "sharadar", "live", *MACRO_VENDORS], case_sensitive=False
    ),
    default=None,
    help="Data source: 'db' (the fafnir warehouse, the default), or a vendor's API "
    "directly: 'fmp' or 'sharadar' ('live' is the older name for fmp). "
    "'fred', 'bls' and 'bea' are `duk macro`'s alone: indicators read live "
    "through dismal, nothing stored. "
    "Defaults to [general].default_source, else db.",
)
@click.pass_context
def main(ctx, config, source):
    """
    duk - A CLI tool for downloading markets and financial data.

    Reads the fafnir PostgreSQL warehouse by default (-S db), or a vendor's API
    directly (-S fmp, -S sharadar). Use 'duk <subprogram> --help' for information
    on specific subprograms.
    """
    # Ensure that ctx.obj exists and is a dict
    ctx.ensure_object(dict)

    # Load configuration
    ctx.obj["config"] = get_config(config)

    # Setup logging
    cfg = ctx.obj["config"]
    # Console output is opt-in per subcommand via -v/--verbose; until then the
    # terminal carries only the command's own output.
    logger = setup_logging(
        log_level=cfg.log_level,
        log_dir=cfg.log_dir,
        console_output=False,
    )
    ctx.obj["logger"] = logger

    # Resolve the active data source (per-invocation override or configured default).
    # The indicator vendors are `duk macro`'s alone, and only when named: every
    # other command would otherwise fall through to its warehouse branch and
    # answer from the warehouse under a vendor's name.
    if source and source.lower() in MACRO_VENDORS:
        if ctx.invoked_subcommand != "macro":
            click.echo(
                f"Error: -S {source.lower()} reads economic indicators live through "
                f"dismal, and only `duk -S {source.lower()} macro ...` does. "
                f"{ctx.invoked_subcommand or 'This command'} reads the warehouse "
                "(-S db) or -S fmp / -S sharadar.",
                err=True,
            )
            sys.exit(1)
        ctx.obj["source"] = source.lower()
    else:
        ctx.obj["source"] = ds_base.resolve_source(source, cfg.default_source)

    logger.debug("duk initialized")
    logger.debug(f"Configuration loaded from: {cfg.config_path}")
    logger.debug(f"Log level: {cfg.log_level}")
    logger.debug(f"Data source: {ctx.obj['source']}")


@main.command()
@click.argument("symbol")
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option(
    "-q", "--quiet", is_flag=True, help="Suppress printing price history data to stdout"
)
@click.option("-s", "--start-date", help="Start date (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="End date (YYYY-MM-DD)")
@click.option(
    "-n",
    "--limit",
    type=int,
    help="Number of bars to return (trading periods at --frequency)",
)
@click.option(
    "-f",
    "--frequency",
    type=click.Choice(
        ["day", "week", "month", "quarter", "semi-annual", "annual"],
        case_sensitive=False,
    ),
    default="day",
    help="Data frequency (default: day)",
)
@click.option("--ohlc", is_flag=True, help="Return Date, Open, High, Low, Close fields")
@click.option("--hlc", is_flag=True, help="Return Date, High, Low, Close fields")
@click.option("--close", is_flag=True, help="Return Date and Close fields")
@click.option(
    "--hlcv", is_flag=True, help="Return Date, High, Low, Close, Volume fields"
)
@click.option("--cv", is_flag=True, help="Return Date, Close, Volume fields")
@click.option("--adj", is_flag=True, help="Retrieve dividend-adjusted price history")
@click.option(
    "--mcap",
    is_flag=True,
    help=(
        "Append each bar's market_cap: the raw close x the shares known that day "
        "(-S db; `duk mc` shows how), or Sharadar's DAILY figure (-S sharadar). "
        "Never adjusted, even with --adj; the period's last when resampled."
    ),
)
@click.option(
    "--exact",
    is_flag=True,
    help=(
        "Print prices exactly as the warehouse stores them, as decimal text, never "
        "through a float. Daily bars from the warehouse (-S db) only; --precision "
        "does not apply."
    ),
)
@click.option(
    "-p",
    "--precision",
    type=int,
    default=DEFAULT_DECIMALS,
    help=(
        f"Decimal places for price columns (default: {DEFAULT_DECIMALS}). Prices too "
        "small for that precision keep significant digits instead of showing 0.00. "
        "Applies to --output files only when given explicitly."
    ),
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "--summary",
    is_flag=True,
    help="Print summary statistics instead of data observations",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help=(
        "Write data to file (CSV, or JSON with --json). If path is a directory, "
        "format filename as <symbol>_<start>_<end>.<ext>"
    ),
)
@click.pass_context
def ph(
    ctx,
    symbol,
    verbose,
    quiet,
    start_date,
    end_date,
    limit,
    frequency,
    ohlc,
    hlc,
    close,
    hlcv,
    cv,
    adj,
    mcap,
    exact,
    precision,
    output_table,
    output_csv,
    output_json,
    summary,
    output,
):
    """
    Request price history for a symbol.

    SYMBOL: The ticker symbol (e.g., AAPL, MSFT). Case insensitive. A security may
    also be named by identifier -- cik:51143, isin:US4592001014, cusip:459200101 --
    which is resolved to its ticker before anything else happens.

    --mcap appends market_cap to whichever fields are printed: with --adj, the
    adjusted prices a total return needs and the weights beside them.
    """
    # Get logger from context
    logger = ctx.obj.get("logger", logging.getLogger("duk"))

    # Adjust logging based on verbose flag
    if verbose:
        enable_console_logging(logger)

    # Ticker, or an identifier standing in for one. Parsed before anything else so
    # a malformed identifier is a parse error, not an empty price series.
    identifier = parse_security_argument(symbol)
    symbol = identifier.value

    # Resolve data source and credentials
    cfg = ctx.obj["config"]
    source = ctx.obj.get("source", "db")
    precision_requested = (
        ctx.get_parameter_source("precision") == ParameterSource.COMMANDLINE
    )
    # --exact is a contract with a program that will not read a price through a
    # float: refused outright wherever it cannot be kept, rather than quietly
    # printing something rounded.
    if exact:
        if source != "db":
            raise click.UsageError(
                "--exact prints the warehouse's stored decimals; a vendor API sends "
                "floats, so there is nothing exact to print. Use it with -S db."
            )
        if frequency.lower() != "day":
            raise click.UsageError(
                "--exact prints stored daily bars; resampling to --frequency "
                f"{frequency} would compute new ones."
            )
        if summary:
            raise click.UsageError("--exact prints bars, not --summary statistics.")
        if precision_requested:
            raise click.UsageError(
                "--exact prints every stored digit; --precision does not apply."
            )
    if mcap and source == "fmp":
        raise click.UsageError(_FMP_MARKET_CAP_REFUSAL)
    api_key = require_source_credentials(ctx, source)

    # An identifier is resolved to ONE security up front, so everything downstream
    # -- the query, the log line, the -o filename -- works on a ticker exactly as it
    # always has. In db mode the resolved security_id is carried through too: a
    # security found by CIK must not be re-found by its primary_symbol, which a
    # reused ticker can resolve to somebody else.
    security_id = None
    if not identifier.is_ticker:
        symbol, security_id = resolve_security_identifier(ctx, identifier)
    else:
        hint_reused_ticker(ctx, identifier)

    logger.info(f"Requesting price history for {symbol}")

    # Determine output format: the console's, and the -o file's (never a table).
    console = output_format(ctx, output_table, output_csv, output_json)
    file_format = "json" if console == "json" else "csv"

    # Determine which fields to return
    fields = None
    field_filters = [ohlc, hlc, close, hlcv, cv]
    if sum(field_filters) > 1:
        logger.error("Only one field filter option can be specified")
        click.echo(
            "Error: Only one of --ohlc, --hlc, --close, --hlcv, --cv can be specified",
            err=True,
        )
        sys.exit(1)

    if ohlc:
        fields = ["open", "high", "low", "close"]
    elif hlc:
        fields = ["high", "low", "close"]
    elif close:
        fields = ["close"]
    elif hlcv:
        fields = ["high", "low", "close", "volume"]
    elif cv:
        fields = ["close", "volume"]

    if exact:
        # Exact bars never pass through pandas: read as stored, printed as text.
        try:
            rows = ds_db.exact_bars(
                dsn=cfg.dsn,
                symbol=symbol,
                security_id=security_id,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
                fields=fields,
                adjusted=adj,
                market_cap=mcap,
            )
        except Exception as e:
            logger.error(f"Failed to fetch price history: {e}")
            click.echo(f"Error: Failed to fetch price history: {e}", err=True)
            sys.exit(1)
        if not rows:
            logger.warning(f"No data returned for {symbol}")
            echo_empty(console, f"No data found for {symbol}", quiet=quiet)
            sys.exit(0)
        if mcap and all(r.get("market_cap") is None for r in rows):
            _note_no_market_cap(ctx, symbol, security_id)
        logger.info(f"Retrieved {len(rows)} records for {symbol}")
        _print_exact(
            plain_records(rows, exact=True),
            console=console,
            output=output,
            symbol=symbol,
            start_date=start_date,
            end_date=end_date,
            quiet=quiet,
            logger=logger,
            footer=bars_footer(
                len(rows),
                rows[0]["date"],
                rows[-1]["date"],
                symbol=symbol,
                adjusted=adj,
                frequency="day",
                market_cap=mcap,
            ),
        )
        return

    # Fetch price history from the active source
    try:
        if source == "db":
            df = ds_db.price_history(
                dsn=cfg.dsn,
                symbol=symbol,
                security_id=security_id,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                limit=limit,
                fields=fields,
                adjusted=adj,
                market_cap=mcap,
            )
        elif source == "sharadar":
            df = ds_sharadar.price_history(
                api_key=api_key,
                base_url=cfg.sharadar_base_url or None,
                symbol=symbol,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                limit=limit,
                fields=fields,
                adjusted=adj,
                market_cap=mcap,
            )
        else:
            df = ds_live.price_history(
                api_key=api_key,
                symbol=symbol,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                limit=limit,
                fields=fields,
                adjusted=adj,
            )
    except Exception as e:
        logger.error(f"Failed to fetch price history: {e}")
        click.echo(f"Error: Failed to fetch price history: {e}", err=True)
        sys.exit(1)

    if df.empty:
        logger.warning(f"No data returned for {symbol}")
        echo_empty(console, f"No data found for {symbol}", quiet=quiet)
        sys.exit(0)

    logger.info(f"Retrieved {len(df)} records for {symbol}")
    if mcap and ("market_cap" not in df.columns or df["market_cap"].isna().all()):
        _note_no_market_cap(ctx, symbol, security_id)

    # Prepare output
    # Reset index to include date as a column in output
    output_df = df.reset_index()
    if "market_cap" in output_df.columns:
        # To the cent: a float's tail past it is noise, not information.
        output_df["market_cap"] = pd.to_numeric(
            output_df["market_cap"], errors="coerce"
        ).round(2)

    # Display precision is applied at the output boundary only: `df` itself keeps
    # full precision, so the library contract and the db/live parity guarantee are
    # untouched. --output files are left alone unless --precision was given
    # explicitly, because -o feeds the `ti`/`rc` compute pipeline and rounding a
    # sub-dollar adjusted series to 2dp there is a real quantization error.

    def _as_text(frame):
        return format_price_columns(frame, decimals=precision)

    def _as_numbers(frame):
        return round_price_columns(frame, decimals=precision)

    # Handle output to file
    if output:
        output_path = Path(output)

        # If output is a directory, format filename
        if output_path.is_dir():
            start_str = start_date or "earliest"
            end_str = end_date or "latest"
            filename = f"{symbol}_{start_str}_{end_str}.{file_format}"
            output_path = output_path / filename

        # Ensure parent directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Write to file based on format
        if file_format == "json":
            file_df = _as_numbers(output_df) if precision_requested else output_df
            file_df.to_json(output_path, orient="records", date_format="iso")
        else:
            file_df = _as_text(output_df) if precision_requested else output_df
            file_df.to_csv(output_path, index=False)

        logger.info(f"Data written to {output_path}")

        if not quiet:
            click.echo(f"Data written to {output_path}")

    # Print to stdout unless quiet flag is set
    if not quiet:
        # Print summary statistics if requested
        if summary:
            stats = compute_summary_stats(df.reset_index())
            if console == "table":
                echo_summary_table(stats, title=f"{symbol} summary statistics")
            else:
                click.echo(format_summary_stats(stats))
        # Otherwise print data
        elif console == "json":
            click.echo(
                _as_numbers(output_df).to_json(orient="records", date_format="iso")
            )
        elif console == "table":
            echo_table(
                output_df,
                price_decimals=precision,
                footer=bar_footer(
                    output_df,
                    symbol=symbol,
                    adjusted=adj,
                    frequency=frequency,
                    market_cap=mcap,
                ),
            )
        else:
            click.echo(_as_text(output_df).to_csv(index=False))


def _exact_text(records, file_format):
    """Exact records as JSON (numbers as strings) or CSV (the same text)."""
    if file_format == "json":
        return json.dumps(records)
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=list(records[0]) if records else [], lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(records)
    return buffer.getvalue()


def _print_exact(
    records, *, console, output, symbol, start_date, end_date, quiet, logger, footer
):
    """`ph --exact` output: every value as the text the warehouse stores.

    JSON is a list of objects whose numbers are strings, so a reader that parses
    JSON numbers as floats cannot round one by accident; CSV is the same text. A
    table shows the same digits, every one, with thousands separators.
    """
    file_format = "json" if console == "json" else "csv"
    if output:
        output_path = Path(output)
        if output_path.is_dir():
            name = (
                f"{symbol}_{start_date or 'earliest'}_{end_date or 'latest'}."
                f"{file_format}"
            )
            output_path = output_path / name
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(_exact_text(records, file_format), encoding="utf-8")
        logger.info(f"Data written to {output_path}")
        if not quiet:
            click.echo(f"Data written to {output_path}")
    if quiet:
        return
    if console == "table":
        exact_rows = [
            {k: (v if k == "date" or v is None else Decimal(v)) for k, v in r.items()}
            for r in records
        ]
        echo_table(exact_rows, exact=True, footer=footer + " · exact")
    else:
        click.echo(_exact_text(records, file_format).rstrip("\n"))


# ---------------------------------------------------------------------------
# mc: daily market cap (migration 0042, ADR 0019 §5)
# ---------------------------------------------------------------------------

_FMP_MARKET_CAP_REFUSAL = (
    "market cap is read from the warehouse (-S db), which derives its own (ADR "
    "0019), or from Sharadar's DAILY table (-S sharadar) to check it; FMP's is not "
    "read."
)


def _note_no_market_cap(ctx, symbol, security_id=None):
    """On stderr: why ``symbol`` has no market cap, and for a secondary share class,
    which class carries the issuer's. Best effort: a failed lookup never fails the
    command."""
    source = ctx.obj.get("source", "db")
    if source == "sharadar":
        click.echo(
            f"Note: Sharadar's DAILY table has no market cap for {symbol}: it covers "
            "SEP's equities, not ETFs or funds.",
            err=True,
        )
        return
    issuer = None
    try:
        dsn = ctx.obj["config"].dsn
        if security_id is None:
            security_id = ds_db.resolve_symbols(dsn=dsn, symbols=[symbol]).get(symbol)
        if security_id is not None:
            issuer = ds_db.issuer_class(dsn=dsn, security_id=security_id)
    except Exception as exc:  # noqa: BLE001 -- a note, never a failure
        logger = ctx.obj.get("logger", logging.getLogger("duk"))
        logger.debug(f"Issuer class lookup failed: {exc}")
    if issuer:
        click.echo(
            f"Note: no market cap for {symbol}: SF1 files its issuer's statements "
            f"under {issuer['symbol']} (CIK {issuer['cik']}), whose market cap counts "
            f"every class's shares. Read {issuer['symbol']}'s.",
            err=True,
        )
    else:
        click.echo(
            f"Note: no market cap for {symbol}: the warehouse derives one only where "
            "SF1 holds a share count (not for funds, ETFs or securities Sharadar does "
            "not feed), from the first filing on, while the latest balance sheet "
            "ended under two years before.",
            err=True,
        )


def _symbols_from_file(handle):
    """Tickers or identifiers from ``--symbols-file``: whitespace or commas between
    them, ``#`` to the end of a line a comment."""
    out = []
    for line in handle:
        for token in line.split("#", 1)[0].replace(",", " ").split():
            out.append(token)
    return out


def _mc_securities(ctx, arguments):
    """``[(label, security_id)]`` for `mc`'s arguments in the warehouse: tickers by
    the ladder in one connection, identifiers one by one (each must name one
    security). Exits 1 naming every argument that matched nothing; a security
    named twice (FB and META) is read once, under the first name."""
    named = [parse_security_argument(argument) for argument in arguments]
    cfg = ctx.obj["config"]
    tickers = [i.value for i in named if i.is_ticker]
    try:
        by_ticker = (
            ds_db.resolve_symbols(dsn=cfg.dsn, symbols=tickers) if tickers else {}
        )
    except Exception as exc:
        click.echo(f"Error: Failed to resolve tickers: {exc}", err=True)
        sys.exit(1)
    if len(named) == 1 and named[0].is_ticker:
        hint_reused_ticker(ctx, named[0])
    out, missing, seen = [], [], set()
    for identifier in named:
        if identifier.is_ticker:
            label, sid = identifier.value, by_ticker.get(identifier.value)
            if sid is None:
                missing.append(identifier.value)
                continue
        else:
            label, sid = resolve_security_identifier(ctx, identifier)
        if sid not in seen:
            seen.add(sid)
            out.append((label, int(sid)))
    if missing:
        click.echo(
            f"Error: no security in the warehouse for {', '.join(missing)}.", err=True
        )
        sys.exit(1)
    return out


@main.command()
@click.argument("symbols", metavar="[SYMBOL]...", nargs=-1)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option(
    "--symbols-file",
    type=click.File("r"),
    help="Read more SYMBOLs from a file ('-' for stdin): separated by spaces, commas "
    "or lines; '#' starts a comment",
)
@click.option("-s", "--start-date", help="Start date (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="End date (YYYY-MM-DD)")
@click.option(
    "-n",
    "--limit",
    type=int,
    help="Number of bars per security (periods at --frequency)",
)
@click.option(
    "-f",
    "--frequency",
    type=click.Choice(
        ["day", "week", "month", "quarter", "semi-annual", "annual"],
        case_sensitive=False,
    ),
    default="day",
    help="Data frequency (default: day): each period's last bar, as `ph` resamples",
)
@click.option(
    "--exact",
    is_flag=True,
    help="Print every number as the decimal text the warehouse computes, never "
    "through a float. Daily, -S db only.",
)
@click.option(
    "-p",
    "--precision",
    type=int,
    default=DEFAULT_DECIMALS,
    help=f"Decimal places for close_raw (default: {DEFAULT_DECIMALS})",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file (CSV, or JSON with --json). If path is a directory, the "
    "filename is <symbol>_mcap_<start>_<end>.<ext> (market_cap_... for several)",
)
@click.pass_context
def mc(
    ctx,
    symbols,
    verbose,
    quiet,
    symbols_file,
    start_date,
    end_date,
    limit,
    frequency,
    exact,
    precision,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Daily market cap: one security's, or a list's in one read.

    SYMBOL as for `duk ph`: a ticker, an identifier (cik:, isin:, cusip:), sid:,
    or TICKER@YYYY-MM-DD. Name several, or read them from --symbols-file, for a
    constituent list: one row per security and day, with its symbol and
    security_id.

    The warehouse's market cap (-S db) is derived on read (ADR 0019 §5): the raw
    close x the shares outstanding of the latest balance sheet in force that day
    (filed within two years), put in that day's share terms with the warehouse's
    splits, x SF1's share factor (an ADR's ratio; a multi-class issuer's primary
    class). Each row says where the count came from: fiscal_date and known_from.
    A day with no count in force is left out. Funds, ETFs and securities Sharadar
    does not feed have none; a secondary share class (GOOG) has none of its own,
    because its issuer's (GOOGL's) counts every class.

    -S sharadar reads Sharadar's own figure from its DAILY table, for comparison
    (date and market_cap only). FMP's is not read.
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    source = ctx.obj.get("source", "db")
    if source == "fmp":
        raise click.UsageError(_FMP_MARKET_CAP_REFUSAL)
    arguments = list(symbols) + (
        _symbols_from_file(symbols_file) if symbols_file else []
    )
    arguments = list(dict.fromkeys(arguments))
    if not arguments:
        raise click.UsageError("name at least one SYMBOL, or give --symbols-file.")
    if exact:
        if source != "db":
            raise click.UsageError(
                "--exact prints the warehouse's decimals; a vendor API sends floats. "
                "Use it with -S db."
            )
        if frequency.lower() != "day":
            raise click.UsageError(
                f"--exact prints daily bars; resampling to --frequency {frequency} "
                "is float arithmetic."
            )
        if ctx.get_parameter_source("precision") == ParameterSource.COMMANDLINE:
            raise click.UsageError(
                "--exact prints every computed digit; --precision does not apply."
            )
    console = output_format(ctx, output_table, output_csv, output_json)
    api_key = require_source_credentials(ctx, source)
    cfg = ctx.obj["config"]

    if source == "sharadar":
        securities = []
        for argument in arguments:
            identifier = parse_security_argument(argument)
            if not identifier.is_ticker:
                resolve_security_identifier(ctx, identifier)  # refuses, and exits
            securities.append((identifier.value, None))
    else:
        securities = _mc_securities(ctx, arguments)
    several = len(securities) > 1
    label = securities[0][0] if not several else "market_cap"

    try:
        if source == "sharadar":
            frames = []
            for symbol, _ in securities:
                one = ds_sharadar.market_cap_history(
                    api_key=api_key,
                    base_url=cfg.sharadar_base_url or None,
                    symbol=symbol,
                    start_date=start_date,
                    end_date=end_date,
                    frequency=frequency,
                    limit=limit,
                )
                if not one.empty:
                    one = one.reset_index()
                    one.insert(1, "symbol", symbol)
                    frames.append(one)
            frame = (
                pd.concat(frames, ignore_index=True)
                if frames
                else pd.DataFrame(columns=["date", "symbol", "market_cap"])
            )
            if not several:
                frame = frame.drop(columns=["symbol"])
            got = set(frame["symbol"]) if several else {label} if len(frame) else set()
        else:
            ids = [sid for _, sid in securities]
            names = {sid: name for name, sid in securities}
            if exact:
                rows = ds_db.market_cap_rows(
                    dsn=cfg.dsn,
                    security_ids=ids,
                    start_date=start_date,
                    end_date=end_date,
                    limit=limit,
                )
                got = {names[int(r["security_id"])] for r in rows}
            else:
                frame = ds_db.market_cap_history(
                    dsn=cfg.dsn,
                    security_ids=ids,
                    start_date=start_date,
                    end_date=end_date,
                    frequency=frequency.lower(),
                    limit=limit,
                )
                got = {names[int(s)] for s in frame["security_id"]}
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read market cap: {exc}")
        click.echo(f"Error: Failed to read market cap: {exc}", err=True)
        sys.exit(1)

    missing = [(name, sid) for name, sid in securities if name not in got]
    if missing and not quiet:
        if len(missing) <= 3:
            for name, sid in missing:
                _note_no_market_cap(ctx, name, sid)
        else:
            click.echo(
                f"Note: no market cap for {len(missing)} of {len(securities)} "
                f"securities: {', '.join(n for n, _ in missing)}. Run `duk mc` on "
                "one of them for why.",
                err=True,
            )

    start_text, end_text = start_date or "earliest", end_date or "latest"
    file_name = f"{label if several else label + '_mcap'}_{start_text}_{end_text}"
    if source == "db" and exact:
        view = [
            {
                "date": r["date"],
                **(
                    {
                        "symbol": names[int(r["security_id"])],
                        "security_id": r["security_id"],
                    }
                    if several
                    else {}
                ),
                **{c: r[c] for c in ds_db.MARKET_CAP_COLUMNS},
            }
            for r in rows
        ]
        footer = _mc_footer(
            len(view),
            label,
            len(got),
            frequency="day",
            first=view[0]["date"] if view else None,
            last=view[-1]["date"] if view else None,
            several=several,
        )
        emit_records(
            view,
            console=console,
            output=output,
            default_name=file_name,
            quiet=quiet,
            logger=logger,
            exact=True,
            empty_message=f"No market cap for {', '.join(n for n, _ in securities)}",
            footer=footer + " · exact",
        )
        return

    if frame.empty:
        empty = f"No market cap for {', '.join(n for n, _ in securities)}"
        logger.warning(empty)
        echo_empty(console, empty, quiet=quiet)
        return
    if source == "db":
        frame["symbol"] = [names[int(s)] for s in frame["security_id"]]
        keep = ["date", *(["symbol", "security_id"] if several else [])]
        frame = frame[[*keep, *ds_db.MARKET_CAP_COLUMNS]].copy()
        frame["shares_outstanding"] = (
            frame["shares_outstanding"].round().astype("Int64")
        )
        for col in ("fiscal_date", "known_from"):
            frame[col] = [d.isoformat() if d is not None else None for d in frame[col]]
    # To the cent: a float's tail past it is noise, not information.
    frame["market_cap"] = frame["market_cap"].astype(float).round(2)
    logger.info(f"Retrieved {len(frame)} market caps for {label}")
    dates = pd.to_datetime(frame["date"])
    footer = _mc_footer(
        len(frame),
        label,
        len(got),
        frequency=frequency.lower(),
        first=dates.min().date(),
        last=dates.max().date(),
        several=several,
        vendor="Sharadar DAILY" if source == "sharadar" else None,
    )
    _emit_mc_frame(
        frame,
        console=console,
        output=output,
        file_name=file_name,
        quiet=quiet,
        logger=logger,
        precision=precision,
        footer=footer,
    )


def _mc_footer(
    count, label, securities, *, frequency, first, last, several, vendor=None
):
    """``2,515 bars · AAPL · market cap · day · 2016-01-04 → 2025-12-31``."""
    parts = [tables.plural(count, "bar")]
    parts.append(
        tables.plural(securities, "security", "securities") if several else label
    )
    parts += [f"market cap{f' ({vendor})' if vendor else ''}", frequency]
    if first is not None and last is not None:
        parts.append(f"{first.isoformat()} → {last.isoformat()}")
    return " · ".join(parts)


def _emit_mc_frame(
    frame, *, console, output, file_name, quiet, logger, precision, footer
):
    """`mc`'s frame as a table, CSV or JSON, and to ``output`` when asked: `ph`'s
    output rules, close_raw at ``precision``."""
    file_format = "json" if console == "json" else "csv"

    def as_text(fmt):
        if fmt == "json":
            return round_price_columns(frame, decimals=precision).to_json(
                orient="records", date_format="iso"
            )
        return format_price_columns(frame, decimals=precision).to_csv(index=False)

    if output:
        output_path = Path(output)
        if output_path.is_dir():
            output_path = output_path / f"{file_name}.{file_format}"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(as_text(file_format), encoding="utf-8")
        logger.info(f"Data written to {output_path}")
        if not quiet:
            click.echo(f"Data written to {output_path}")
    if quiet:
        return
    if console == "table":
        echo_table(frame, price_decimals=precision, footer=footer)
    else:
        click.echo(as_text(console).rstrip("\n"))


@main.command()
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option(
    "-q", "--quiet", is_flag=True, help="Suppress printing yield curve data to stdout"
)
@click.option("-s", "--start-date", help="Start date (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="End date (YYYY-MM-DD)")
@click.option(
    "-n",
    "--limit",
    type=int,
    help="Number of observations (trading days) to return",
)
@click.option(
    "-z",
    "--zero-rates",
    is_flag=True,
    help="Return zero rate yield curve (bootstrapped from par rates)",
)
@click.option(
    "--tenors",
    help=(
        "Filter tenor range. Specify as 'start_tenor, end_tenor'. "
        "Example: 'month6, year10' to return tenors from 6 months to 10 years."
    ),
)
@click.option(
    "--key-rates",
    is_flag=True,
    help="Return only key rate tenors: year1, year5, year10, year20, year30",
)
@click.option(
    "-i",
    "--interval",
    type=click.Choice(
        ["day", "week", "month", "quarter", "semi-annual", "annual"],
        case_sensitive=False,
    ),
    help="Interpolation interval between tenors",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "--summary",
    is_flag=True,
    help="Print summary statistics instead of data observations",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help=(
        "Write data to file. If path is a directory, "
        "format filename as yc_<start>_<end>.<ext>"
    ),
)
@click.option(
    "-p",
    "--precision",
    type=int,
    default=4,
    help="Decimal precision for yield rates (default: 4)",
)
@click.option(
    "--as-of",
    "as_of",
    metavar="YYYY-MM-DD",
    help="The curve as it was known on this date: each rate at its latest vintage "
    "published by then, and none published later. The warehouse only (-S db).",
)
@click.pass_context
def yc(
    ctx,
    verbose,
    quiet,
    start_date,
    end_date,
    limit,
    zero_rates,
    tenors,
    key_rates,
    interval,
    as_of,
    output_table,
    output_csv,
    output_json,
    summary,
    output,
    precision,
):
    """
    Request yield curve data.

    The US Treasury par curve, percent per annum. From the warehouse (-S db, the
    default) it is the constant-maturity yields fafnir loads from FRED: month1,
    month3, month6 and year1 to year30, each from the date FRED's series starts;
    a date before a tenor's first observation leaves it empty, and a tenor the
    warehouse does not hold (FMP's month2) is not printed. --as-of reads the curve
    as it was known on a date. Until the warehouse holds rates, -S db reads FMP's
    curve and says so on stderr. -S fmp always reads FMP's.
    """
    # Get logger from context
    logger = ctx.obj.get("logger", logging.getLogger("duk"))

    # Adjust logging based on verbose flag
    if verbose:
        enable_console_logging(logger)

    logger.info("Requesting yield curve data")

    # Resolve data source and credentials
    cfg = ctx.obj["config"]
    source = ctx.obj.get("source", "db")
    api_key = cfg.fmp_key

    if source == "sharadar":
        # Sharadar sells equity and fund data; it has no treasury curve.
        click.echo(
            "Error: yc has no Sharadar backend (Sharadar carries no treasury "
            "rates). Use -S fmp, or -S db, which reads FMP for it.",
            err=True,
        )
        sys.exit(1)
    if source == "fmp":
        require_source_credentials(ctx, source)

    # Determine output format: the console's, and the -o file's (never a table).
    console = output_format(ctx, output_table, output_csv, output_json)
    file_format = "json" if console == "json" else "csv"

    # Handle tenors parameter and key-rates mutual exclusivity
    if tenors and key_rates:
        logger.error("Cannot use both --tenors and --key-rates")
        click.echo(
            "Error: Cannot use both --tenors and --key-rates. Choose one.",
            err=True,
        )
        sys.exit(1)

    # Parse tenors parameter
    tenors_tuple = None
    if tenors:
        try:
            # Parse the tenors string (e.g., "month6, year10")
            # Tenor names are the curve's lowercase columns: Month6 is month6.
            tenor_parts = [t.strip().lower() for t in tenors.split(",")]
            if len(tenor_parts) != 2:
                raise ValueError("tenors must have exactly 2 values")
            tenors_tuple = (tenor_parts[0], tenor_parts[1])
        except Exception as e:
            logger.error(f"Invalid tenors format: {e}")
            click.echo(
                f"Error: Invalid tenors format. Use format: 'start_tenor, end_tenor'. "
                f"Example: 'month6, year10'. Error: {e}",
                err=True,
            )
            sys.exit(1)

    # Handle key-rates option
    if key_rates:
        tenors_tuple = (KEY_RATE_TENORS[0], KEY_RATE_TENORS[-1])

    # Under -S db the curve is the warehouse's, once it holds one (fafnir ADR 0027).
    # Until then it is FMP's, which is a different source from the one asked for,
    # so that is said on stderr, not only in the log: a curve that came from a
    # vendor must not read as the warehouse's. stdout is untouched either way.
    df = None
    curve_source = "FMP"
    if source == "db" and cfg.dsn:
        try:
            df = _warehouse_yield_curve(
                cfg.dsn,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
                zero_rates=zero_rates,
                tenors=tenors_tuple,
                interval=interval,
                as_of=as_of,
            )
        except _NoWarehouseCurve as exc:
            logger.warning(f"yc: {exc}; falling back to the FMP source")
            if as_of:
                click.echo(f"Error: {exc}. --as-of needs the warehouse.", err=True)
                sys.exit(1)
        except ds_base.DataSourceError as exc:
            logger.error(f"Failed to read the yield curve: {exc}")
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
        except Exception as e:
            logger.error(f"Failed to fetch yield curve: {e}")
            click.echo(f"Error: Failed to fetch yield curve: {e}", err=True)
            sys.exit(1)
        else:
            curve_source = "fafnir warehouse (FRED)"
    elif as_of:
        click.echo(
            "Error: --as-of reads the warehouse's vintages (-S db with a DSN or an "
            "API address); a vendor's curve has none.",
            err=True,
        )
        sys.exit(1)

    if df is None:
        if source == "db":
            if not api_key:
                click.echo(
                    "Error: the warehouse holds no treasury rates yet, and yc "
                    "requires the FMP API to read a curve elsewhere. Load them on "
                    "the host (`fafnir ingest rates --backfill`), or set "
                    "FMP_API_KEY / use -S fmp.",
                    err=True,
                )
                sys.exit(1)
            click.echo(
                "Note: the warehouse holds no treasury rates yet; yc reads FMP's "
                "curve (-S fmp says so explicitly).",
                err=True,
            )
        try:
            df = fmp_api.get_yield_curve(
                api_key=api_key,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
                zero_rates=zero_rates,
                tenors=tenors_tuple,
                interval=interval,
            )
        except Exception as e:
            logger.error(f"Failed to fetch yield curve: {e}")
            click.echo(f"Error: Failed to fetch yield curve: {e}", err=True)
            sys.exit(1)

    if df.empty:
        logger.warning("No data returned for yield curve")
        echo_empty(console, "No yield curve data found", quiet=quiet)
        sys.exit(0)

    # Apply precision to yield rates
    rate_columns = df.select_dtypes(include=["float", "int"]).columns
    # Exclude non-rate columns like 'date' or 'years'
    rate_columns = [col for col in rate_columns if col not in ["date", "years"]]
    df[rate_columns] = df[rate_columns].round(precision)

    # Filter for key-rates if specified (after fetching data)
    if key_rates:
        # Check if we have a single-date response (tenor-indexed)
        if "years" in df.columns:
            # Single date format - filter by index (tenor names)
            available_key_tenors = [t for t in KEY_RATE_TENORS if t in df.index]
            df = df.loc[available_key_tenors]
        else:
            # Multiple date format - filter by columns (tenor names)
            available_key_tenors = [t for t in KEY_RATE_TENORS if t in df.columns]
            df = df[available_key_tenors]

    logger.info(f"Retrieved yield curve data with {len(df)} records")

    # Prepare output
    # Reset index to include date/tenor as a column in output
    output_df = df.reset_index()

    # Handle output to file
    if output:
        output_path = Path(output)

        # If output is a directory, format filename
        if output_path.is_dir():
            start_str = start_date or "earliest"
            end_str = end_date or "latest"
            filename = f"yc_{start_str}_{end_str}.{file_format}"
            output_path = output_path / filename

        # Ensure parent directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Write to file based on format
        if file_format == "json":
            output_df.to_json(output_path, orient="records", date_format="iso")
        else:
            output_df.to_csv(output_path, index=False)

        logger.info(f"Data written to {output_path}")

        if not quiet:
            click.echo(f"Data written to {output_path}")

    # Print to stdout unless quiet flag is set
    if not quiet:
        # Print summary statistics if requested
        if summary:
            stats = compute_summary_stats(df.reset_index())
            if console == "table":
                echo_summary_table(stats, title="Yield curve summary statistics")
            else:
                click.echo(format_summary_stats(stats))
        # Otherwise print data
        elif console == "json":
            click.echo(output_df.to_json(orient="records", date_format="iso"))
        elif console == "table":
            kind = "zero rates" if zero_rates else "par rates"
            echo_table(
                output_df,
                decimals=precision,
                footer=f"{tables.plural(len(output_df), 'row')} · US Treasury "
                f"{kind}, percent · {curve_source}",
            )
        else:
            click.echo(output_df.to_csv(index=False))


@main.command()
@click.argument("query", required=False)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option(
    "-q", "--quiet", is_flag=True, help="Suppress printing list data to stdout"
)
@click.option("-n", "--limit", type=int, help="Limit number of records to return")
@click.option(
    "--sectors",
    "sectors_list_flag",
    is_flag=True,
    help="List the market sectors, with how many securities each holds",
)
@click.option(
    "--industries",
    "industries_list_flag",
    is_flag=True,
    help="List the industries, with each one's sector and how many securities it "
    "holds",
)
@click.option(
    "--sector",
    "sectors_filter",
    help="Screen by sectors (comma-separated; case-insensitive)",
)
@click.option(
    "--industry",
    "industries_filter",
    help="Screen by industries (comma-separated; case-insensitive)",
)
@click.option(
    "--market-cap",
    multiple=True,
    help=(
        "Filter by market cap (use >value or <value syntax, "
        "can be specified multiple times for range)"
    ),
)
@click.option(
    "--price",
    multiple=True,
    help=(
        "Filter by stock price (use >value or <value syntax, "
        "can be specified multiple times for range)"
    ),
)
@click.option(
    "--volume",
    multiple=True,
    help=(
        "Filter by trading volume (use >value or <value syntax, "
        "can be specified multiple times for range)"
    ),
)
@click.option(
    "--beta",
    multiple=True,
    help=(
        "Filter by beta value (use >value or <value syntax, "
        "can be specified multiple times for range)"
    ),
)
@click.option(
    "--dividend",
    multiple=True,
    help=(
        "Filter by dividend (use >value or <value syntax, "
        "can be specified multiple times for range)"
    ),
)
@click.option(
    "--exchange",
    help="Filter by exchange (e.g., NASDAQ, NYSE; case-insensitive)",
)
@click.option(
    "--country",
    help="Filter by country code (e.g., US; case-insensitive)",
)
@click.option(
    "--is-etf",
    is_flag=True,
    help="Filter for ETFs only",
)
@click.option(
    "--is-fund",
    is_flag=True,
    help="Filter for funds only",
)
@click.option(
    "--is-actively-trading",
    is_flag=True,
    help="Filter for actively trading securities only (the db default)",
)
@click.option(
    "--include-delisted",
    is_flag=True,
    help="Screen the warehouse's delisted securities too (-S db only)",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "--summary",
    is_flag=True,
    help="Print summary statistics instead of data observations",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write data to file",
)
@click.pass_context
def ls(
    ctx,
    query,
    verbose,
    quiet,
    limit,
    sectors_list_flag,
    industries_list_flag,
    sectors_filter,
    industries_filter,
    market_cap,
    price,
    volume,
    beta,
    dividend,
    exchange,
    country,
    is_etf,
    is_fund,
    is_actively_trading,
    include_delisted,
    output_table,
    output_csv,
    output_json,
    summary,
    output,
):
    """
    List company and market information, or summarize one company.

    With a QUERY (a ticker, an identifier such as cik:51143 / isin:US4592001014 /
    cusip:459200101, or a company name), prints everything the warehouse holds on
    that one company: meta, price-history and corporate-action statistics,
    fundamentals when loaded, and any open data-quality flags. Requires --source
    db, since three of those four describe the warehouse itself.

    Without a QUERY the behaviour is unchanged: returns actively trading
    securities with symbol and name.
    Use --sectors to list market sectors or --sector="Tech,Healthcare" to screen.
    Use --industries to list industries or --industry="Software,Banking" to screen.
    Names are case-insensitive (--sector=energy), and a name that is not one the
    source knows is refused with the nearest matches.

    In the warehouse, --sectors and --industries count the securities in each
    (actively trading unless --include-delisted), and --industries names each
    industry's sector. Screening flags scope the counts:
    `duk ls --industries --sector energy` lists the industries in Energy.

    Screening supports comparison operators:
    - Use > for greater than (e.g., --price=">50")
    - Use < for less than (e.g., --market-cap="<1000000000")
    """
    # Get logger from context
    logger = ctx.obj.get("logger", logging.getLogger("duk"))

    # Adjust logging based on verbose flag
    if verbose:
        enable_console_logging(logger)

    # Resolve data source and credentials
    cfg = ctx.obj["config"]
    source = ctx.obj.get("source", "db")
    api_key = cfg.fmp_key

    # ------------------------------------------------------------------
    # Profile mode: a QUERY names ONE company, and the whole command becomes a
    # report about it. Handled before anything else and returns, so the list and
    # screen paths below are untouched by this feature.
    # ------------------------------------------------------------------
    if query:
        _ls_company_summary(
            ctx,
            query=query,
            quiet=quiet,
            limit=limit,
            summary=summary,
            output=output,
            output_table=output_table,
            output_csv=output_csv,
            output_json=output_json,
            screening_flags=(
                sectors_list_flag,
                industries_list_flag,
                sectors_filter,
                industries_filter,
                market_cap,
                price,
                volume,
                beta,
                dividend,
                exchange,
                country,
                is_etf,
                is_fund,
                is_actively_trading,
                include_delisted,
            ),
        )
        return

    # FMP leaves `ls` in 4.0.0 (doc/plans/duk-screen.md, phase 4): duk reads the
    # warehouse, and keeps vendor reads for reconciliation only (`ph`, `mc`).
    # Said on stderr, so a pipe's stdout is unchanged until then.
    if source == "fmp":
        click.echo(
            "Warning: `duk -S fmp ls` is deprecated and will be removed in duk "
            "4.0.0; list and screen the warehouse with -S db (`duk ls`, `duk sc`).",
            err=True,
        )
        if dividend:
            click.echo(
                "Warning: `ls --dividend` goes with it; screen the factor panel's "
                'trailing yield instead: duk sc --where "dividend_yield_ttm > 0.03".',
                err=True,
            )

    if include_delisted and source != "db":
        click.echo(
            "Error: --include-delisted screens the warehouse; use -S db.", err=True
        )
        sys.exit(1)
    if include_delisted and is_actively_trading:
        click.echo(
            "Error: --include-delisted and --is-actively-trading contradict each "
            "other.",
            err=True,
        )
        sys.exit(1)

    if source == "sharadar":
        # Listing and screening read the warehouse snapshot or FMP's screener;
        # Sharadar's TICKERS/DAILY tables are not wired into duk.
        click.echo(
            "Error: ls is not available from the Sharadar source; use -S db "
            "(the warehouse) or -S fmp.",
            err=True,
        )
        sys.exit(1)
    require_source_credentials(ctx, source)

    # Check for mutually exclusive options in list mode
    if sectors_list_flag and industries_list_flag:
        logger.error("Only one list type option can be specified")
        click.echo(
            "Error: Only one of --sectors or --industries can be specified",
            err=True,
        )
        sys.exit(1)

    # Check if mixing list and filter flags
    if sectors_list_flag and sectors_filter:
        logger.error("Cannot use both --sectors and --sector")
        click.echo(
            "Error: Cannot use both --sectors (list flag) and --sector (filter)",
            err=True,
        )
        sys.exit(1)

    if industries_list_flag and industries_filter:
        logger.error("Cannot use both --industries and --industry")
        click.echo(
            "Error: Cannot use both --industries (list flag) and --industry (filter)",
            err=True,
        )
        sys.exit(1)

    console = output_format(ctx, output_table, output_csv, output_json)
    file_format = "json" if console == "json" else "csv"

    screening_params = [
        market_cap,
        price,
        volume,
        beta,
        dividend,
        exchange,
        country,
        is_etf,
        is_fund,
        is_actively_trading,
        include_delisted,
    ]
    has_screening_params = any(param for param in screening_params)
    list_mode = sectors_list_flag or industries_list_flag
    footer = None

    try:
        # Sector and industry names as the source spells them, whatever the case
        # typed: `energy`, `Energy` and `ENERGY` are one sector. Unknown names are
        # refused here, with the nearest, rather than screened into "No data".
        sectors_list = industries_list = None
        if sectors_filter or industries_filter:
            known_sectors, known_industries = _known_classification(
                cfg,
                source,
                api_key,
                need_sectors=bool(sectors_filter),
                need_industries=bool(industries_filter),
            )
            if sectors_filter:
                sectors_list = canonical_names(sectors_filter, known_sectors, "sector")
            if industries_filter:
                industries_list = canonical_names(
                    industries_filter, known_industries, "industry"
                )

        screen_kwargs = _screen_kwargs(
            market_cap=market_cap,
            price=price,
            volume=volume,
            beta=beta,
            dividend=dividend,
            sectors=sectors_list,
            industries=industries_list,
            exchange=exchange,
            country=country,
            is_etf=is_etf,
            is_fund=is_fund,
            is_actively_trading=is_actively_trading,
            source=source,
        )

        if list_mode and source == "db":
            # Counted lists: every filter given scopes the counts, so
            # `--industries --sector energy` is the industries within Energy.
            what = "sector" if sectors_list_flag else "industry"
            logger.info(f"Requesting {what} list with counts (db)")
            lister = ds_db.list_sectors if sectors_list_flag else ds_db.list_industries
            df = lister(dsn=cfg.dsn, includeDelisted=include_delisted, **screen_kwargs)
            if limit is not None and limit > 0:
                df = df.head(limit)
            footer = _count_footer(df, what, include_delisted=include_delisted)
        elif list_mode:
            # FMP lists names only. The counts, and an industry's sector, are
            # the warehouse's: computing them from FMP's screener would page the
            # whole universe on every call. The columns are there, as nulls, so a
            # reader sees the same shape and cannot mistake "not known" for 0.
            if sectors_list or industries_list or has_screening_params:
                click.echo(
                    "Error: with -S fmp, --sectors and --industries list names "
                    "only; screening flags scope the warehouse's counts (-S db).",
                    err=True,
                )
                sys.exit(1)
            if sectors_list_flag:
                logger.info("Requesting sector list")
                df = process_sectors(fmp_api.sector_list_api(api_key))
                df["security_count"] = None
            else:
                logger.info("Requesting industry list")
                df = process_industries(fmp_api.industry_list_api(api_key))
                df["sector_name"] = None
                df["security_count"] = None
            click.echo(
                "Note: -S fmp lists names only; security counts and each "
                "industry's sector come from the warehouse (-S db).",
                err=True,
            )
            if limit is not None and limit > 0:
                df = df.head(limit)
            footer = tables.plural(
                len(df),
                "sector" if sectors_list_flag else "industry",
                None if sectors_list_flag else "industries",
            )
        elif sectors_list or industries_list or has_screening_params:
            logger.info("Using security screening")
            if source == "db":
                df = ds_db.screen(
                    dsn=cfg.dsn,
                    includeDelisted=include_delisted,
                    limit=limit,
                    **screen_kwargs,
                )
            else:
                df = ds_live.screen(api_key=api_key, limit=limit, **screen_kwargs)
            logger.info(f"Retrieved {len(df)} screening results")
            # Reset index if it was set to symbol
            if not df.empty and df.index.name == "symbol":
                df = df.reset_index()
            footer = _screen_footer(df, limit=limit)
        elif source == "db":
            logger.info("Requesting actively trading list (db)")
            df = ds_db.list_actively_trading(dsn=cfg.dsn, limit=limit)
            if limit is not None and limit > 0:
                df = df.head(limit)
            footer = tables.plural(len(df), "security", "securities") + (
                " · actively trading"
            )
        else:
            logger.info("Requesting actively trading list")
            data = fmp_api.actively_trading_list_api(api_key)
            df = pd.DataFrame(data)
            expected_cols = ["symbol", "name"]
            available_cols = [col for col in expected_cols if col in df.columns]
            if available_cols:
                df = df[available_cols]
            if limit is not None and limit > 0:
                df = df.head(limit)
            footer = tables.plural(len(df), "security", "securities") + (
                " · actively trading · FMP"
            )

    except ValueError as e:
        logger.error(f"Invalid parameter value: {e}")
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except ds_base.DataSourceError as e:
        logger.error(f"Invalid screen: {e}")
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        logger.error(f"Failed to fetch list data: {e}")
        click.echo(f"Error: Failed to fetch list data: {e}", err=True)
        sys.exit(1)

    if df.empty:
        logger.warning("No data returned")
        echo_empty(console, "No data found", quiet=quiet)
        sys.exit(0)

    # Handle output to file
    if output:
        output_path = Path(output)

        # Ensure parent directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Write to file based on format
        if file_format == "json":
            df.to_json(output_path, orient="records", date_format="iso")
        else:
            df.to_csv(output_path, index=False)

        logger.info(f"Data written to {output_path}")

        if not quiet:
            click.echo(f"Data written to {output_path}")

    # Print to stdout unless quiet flag is set
    if not quiet:
        # Print summary statistics if requested
        if summary:
            click.echo(f"Number of results: {len(df)}")
        # Otherwise print data
        elif console == "json":
            click.echo(df.to_json(orient="records", date_format="iso"))
        elif console == "table":
            echo_table(df, decimals=2, footer=footer)
        else:
            click.echo(df.to_csv(index=False))


def parse_filter_values(value_tuple):
    """Parse filter values with > or < operators, supporting ranges.

    Args:
        value_tuple: Tuple of strings like (">100",) or (">50", "<100")

    Returns:
        Tuple of (more_than, lower_than) where both can be set for ranges
    """
    if not value_tuple:
        return None, None

    more_than = None
    lower_than = None

    for value_str in value_tuple:
        if not value_str:
            continue

        value_str = value_str.strip()

        if value_str.startswith(">"):
            try:
                val = float(value_str[1:])
                if more_than is not None:
                    raise ValueError(
                        "Cannot specify multiple '>' values for the same parameter"
                    )
                more_than = val
            except ValueError as e:
                if "Cannot specify" in str(e):
                    raise
                raise ValueError(f"Invalid numeric value: {value_str[1:]}")
        elif value_str.startswith("<"):
            try:
                val = float(value_str[1:])
                if lower_than is not None:
                    raise ValueError(
                        "Cannot specify multiple '<' values for the same parameter"
                    )
                lower_than = val
            except ValueError as e:
                if "Cannot specify" in str(e):
                    raise
                raise ValueError(f"Invalid numeric value: {value_str[1:]}")
        else:
            # No operator, treat as exact value (not used in screening API)
            raise ValueError(
                f"Filter value must start with > or < operator: {value_str}"
            )

    return more_than, lower_than


def _screen_kwargs(
    *,
    market_cap,
    price,
    volume,
    beta,
    dividend,
    sectors,
    industries,
    exchange,
    country,
    is_etf,
    is_fund,
    is_actively_trading,
    source,
):
    """The screener's arguments, in FMP's names, from `ls`'s flags.

    Exchange and country codes are uppercased, the spelling both sources use, so
    `--exchange nyse` and `--country us` mean what they say.
    """
    market_cap_more, market_cap_lower = parse_filter_values(market_cap)
    price_more, price_lower = parse_filter_values(price)
    beta_more, beta_lower = parse_filter_values(beta)
    dividend_more, dividend_lower = parse_filter_values(dividend)

    # Volume needs to be parsed as int
    volume_more, volume_lower = None, None
    if volume:
        volume_more_float, volume_lower_float = parse_filter_values(volume)
        if volume_more_float is not None:
            volume_more = int(volume_more_float)
        if volume_lower_float is not None:
            volume_lower = int(volume_lower_float)

    return dict(
        marketCapMoreThan=market_cap_more,
        marketCapLowerThan=market_cap_lower,
        sector=sectors,
        industry=industries,
        betaMoreThan=beta_more,
        betaLowerThan=beta_lower,
        priceMoreThan=price_more,
        priceLowerThan=price_lower,
        dividendMoreThan=dividend_more,
        dividendLowerThan=dividend_lower,
        volumeMoreThan=volume_more,
        volumeLowerThan=volume_lower,
        exchange=exchange.strip().upper() if exchange else None,
        country=country.strip().upper() if country else None,
        isEtf=is_etf if is_etf else None,
        isFund=is_fund if is_fund else None,
        isActivelyTrading=is_actively_trading if is_actively_trading else None,
    )


def _known_classification(cfg, source, api_key, *, need_sectors, need_industries):
    """``(sector names, industry names)`` the source knows; a list not needed is
    left empty rather than fetched."""
    sectors: list = []
    industries: list = []
    if source == "db":
        if need_sectors:
            sectors = ds_db.sector_names(dsn=cfg.dsn)
        if need_industries:
            industries = ds_db.industry_names(dsn=cfg.dsn)
    else:
        if need_sectors:
            sectors = [r["sector"] for r in fmp_api.sector_list_api(api_key)]
        if need_industries:
            industries = [r["industry"] for r in fmp_api.industry_list_api(api_key)]
    return sectors, industries


def _norm(text):
    return " ".join(str(text).split()).lower()


def canonical_names(typed, known, label):
    """The names ``typed`` means, as ``known`` spells them, case-insensitively.

    ``typed`` is the comma-separated flag value. A name may itself contain a comma
    (FMP's "Furnishings, Fixtures & Appliances"), so the longest run of pieces
    that is a known name wins before a piece is taken alone. A piece matching
    nothing raises ValueError naming the closest known names: screening an unknown
    sector would answer "No data found", which reads as a fact about the market.
    """
    by_norm = {_norm(name): name for name in known}
    pieces = [p.strip() for p in str(typed).split(",") if p.strip()]
    out = []
    i = 0
    while i < len(pieces):
        for j in range(len(pieces), i, -1):
            hit = by_norm.get(_norm(", ".join(pieces[i:j])))
            if hit is not None:
                if hit not in out:
                    out.append(hit)
                i = j
                break
        else:
            close = difflib.get_close_matches(
                _norm(pieces[i]), list(by_norm), n=3, cutoff=0.6
            )
            listing = "sectors" if label == "sector" else "industries"
            hint = (
                "Did you mean: " + ", ".join(by_norm[c] for c in close) + "?"
                if close
                else f"List them with `duk ls --{listing}`."
            )
            raise ValueError(f"Unknown {label} '{pieces[i]}'. {hint}")
    return out


def _count_footer(df, what, *, include_delisted):
    """``11 sectors · 5,432 securities, actively trading · 12 unclassified``."""
    noun = (what, None) if what == "sector" else ("industry", "industries")
    parts = [tables.plural(len(df), *noun)]
    if "security_count" in df.columns and len(df):
        total = int(pd.to_numeric(df["security_count"]).sum())
        scope = "including delisted" if include_delisted else "actively trading"
        parts.append(f"{tables.plural(total, 'security', 'securities')}, {scope}")
    unclassified = df.attrs.get("unclassified")
    if unclassified:
        parts.append(f"{unclassified:,} with no {what}")
    parts.append("as of the last mart refresh")
    return " · ".join(parts)


def _screen_footer(df, *, limit):
    """``142 securities`` and, when ``-n`` cut the screen short, that it did."""
    text = tables.plural(len(df), "security", "securities")
    if limit and len(df) >= limit:
        text += f" (the first {limit:,}: -n limited the screen)"
    return text


def _ls_company_summary(
    ctx,
    *,
    query,
    quiet,
    limit,
    summary,
    output,
    output_table,
    output_csv,
    output_json,
    screening_flags,
):
    """`duk ls <ticker|company name>` -- everything the warehouse holds on one
    company.

    Split out of `ls` rather than inlined: `ls` is already long, and profile mode
    shares only the option list with list/screen mode, not the logic.
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    cfg = ctx.obj["config"]
    source = ctx.obj.get("source", "db")

    if any(screening_flags):
        click.echo(
            "Error: a QUERY selects one company; screening flags select many "
            "-- pick one.",
            err=True,
        )
        sys.exit(1)
    if summary:
        # In list mode --summary means "print the row count instead of the rows".
        # A profile IS the summary, so honouring the flag would mean printing "1".
        click.echo(
            "Error: --summary applies to list/screen mode; the company report is "
            "already a summary.",
            err=True,
        )
        sys.exit(1)
    try:
        asked = tables.requested_format(
            table=output_table,
            csv=output_csv,
            json=output_json,
            configured=ctx.obj["config"].console_format,
        )
    except tables.FormatError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if source != "db":
        # Deliberately not a fallback like `yc`'s: three of the four sections
        # describe what the WAREHOUSE holds, and the live API cannot answer them.
        # Silently answering a different question would be worse than an error.
        click.echo(
            "Error: 'ls QUERY' reads the warehouse; re-run with -S db.", err=True
        )
        sys.exit(1)
    if limit is not None:
        logger.debug("--limit is ignored in company-summary mode")
    require_source_credentials(ctx, source)

    # Validated here rather than inside the datasource so a typo'd identifier is a
    # parse error naming the scheme, not a lookup that reports the security missing.
    # The parsed form also decides how a miss and an ambiguity are worded: "a more
    # specific name" is useless advice to someone who typed a CIK.
    identifier = parse_security_argument(query)

    try:
        candidates = ds_db.resolve_company(dsn=cfg.dsn, query=query)
    except Exception as exc:
        logger.error(f"Company lookup failed: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    if not candidates:
        if identifier.is_ticker:
            click.echo(f"No company found matching '{query}'.", err=True)
        else:
            click.echo(f"No security found for {identifier.describe()}.", err=True)
        sys.exit(1)
    if len(candidates) > 1:
        # A did-you-mean, never a guess: picking the first of several would answer
        # confidently about the wrong company -- and for a CIK, which identifies an
        # ISSUER rather than an issue, several is the ordinary case, not a typo.
        if identifier.is_ticker:
            click.echo(
                f"'{query}' matches {len(candidates)} companies. "
                "Re-run with a ticker, or a more specific name:",
                err=True,
            )
        else:
            click.echo(
                f"{identifier.describe()} matches {len(candidates)} securities. "
                "Re-run with one of these tickers:",
                err=True,
            )
        click.echo(company_summary.render_candidates(candidates), err=True)
        sys.exit(1)

    matched = candidates[0]
    hint_reused_ticker(ctx, identifier)
    try:
        raw = ds_db.company_summary(dsn=cfg.dsn, security_id=matched["security_id"])
    except Exception as exc:
        logger.error(f"Failed to build company summary: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    # The rename note is discovered during resolution, not by the summary query.
    raw["profile"]["matched_former_symbol"] = matched.get("matched_former_symbol")
    raw["profile"]["matched_former_valid_to"] = matched.get("matched_former_valid_to")

    report = company_summary.build_summary(raw)
    logger.info(f"Company summary for {report['meta'].get('symbol')}")

    # The sectioned report is the default in a terminal and a pipe alike, as it
    # always was: only --csv (or a configured csv) flattens it. On a terminal, or
    # with --table, it is drawn in a border; piped, it is the plain text it was.
    if asked == "json":
        payload = json.dumps(report, indent=2, default=str)
    elif asked == "csv":
        payload = pd.DataFrame([company_summary.render_flat(report)]).to_csv(
            index=False
        )
    elif asked == "table" or tables.is_terminal(sys.stdout):
        payload = company_summary.render_text(
            report, style=tables.style_for_stream(sys.stdout)
        )
    else:
        payload = company_summary.render_text(report)

    if output:
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(payload if payload.endswith("\n") else payload + "\n")
        logger.info(f"Data written to {output_path}")
        if not quiet:
            click.echo(f"Data written to {output_path}")

    if not quiet:
        click.echo(payload)


# ---------------------------------------------------------------------------
# Fundamentals: `duk fs` and `duk fa` (#107)
# ---------------------------------------------------------------------------

#: Decimal places `fa` shows by default: its factors are ratios, which two places
#: would flatten (an earnings yield of 0.0345 is not 0.03).
FACTOR_DECIMALS = 4


class _NoWarehouseCurve(Exception):
    """The warehouse is reachable and holds no Treasury curve to print."""


def _warehouse_yield_curve(
    dsn, *, start_date, end_date, limit, zero_rates, tenors, interval, as_of
):
    """`yc` from the warehouse: the stored constant-maturity yields, shaped as
    FMP's curve is (``rates_utils.shape_yield_curve``).

    Raises :class:`_NoWarehouseCurve` when the warehouse has no rates to give (it
    predates fafnir migration 0050, its host's fafnir does not serve the read yet,
    or nothing has been loaded), so the caller can read FMP's and say so. A date
    range that simply holds nothing is an empty frame, not that.
    """
    from duk._deferred import pandas as pd
    from duk.rates_utils import shape_yield_curve

    try:
        answer = ds_db.treasury_rates(
            dsn=dsn, start_date=start_date, end_date=end_date, limit=limit, as_of=as_of
        )
    except ds_base.DataSourceError as exc:
        text = str(exc)
        if "holds no treasury rates" in text or "does not serve" in text:
            raise _NoWarehouseCurve(text) from exc
        raise
    held = [t["tenor"] for t in answer["tenors"] if t["observations"]]
    if not held:
        raise _NoWarehouseCurve("the warehouse holds no treasury rates yet")
    rows = answer["rows"]
    if not rows:
        return pd.DataFrame()
    order = [t["tenor"] for t in answer["tenors"]]
    wide: dict = {}
    for row in rows:
        wide.setdefault(row["date"], {})[row["tenor"]] = float(row["value"])
    df = pd.DataFrame.from_dict(wide, orient="index")
    df.index.name = "date"
    df = df.sort_index()
    df = df[[t for t in order if t in df.columns]]
    if zero_rates or interval:
        # Bootstrapping and interpolation need a whole curve on every date. A
        # tenor missing on some of them (month1 before 2001) is dropped, and said
        # to be; it is never filled in.
        partial = [c for c in df.columns if df[c].isna().any()]
        if partial:
            df = df.drop(columns=partial)
            click.echo(
                "Note: "
                + ", ".join(partial)
                + " has no value on some of these dates and is left out of the "
                "curve being "
                + ("bootstrapped" if zero_rates else "interpolated")
                + ".",
                err=True,
            )
        if df.shape[1] < 2:
            raise ds_base.DataSourceError(
                "too few tenors hold a value on every one of these dates to "
                "build a curve; narrow the dates"
            )
    # The dates are already the ones asked for: the read applied --limit.
    return shape_yield_curve(
        df, zero_rates=zero_rates, tenors=tenors, interval=interval
    )


def _refuse_vendor_source(ctx, command, *, what="statements"):
    """`fs`, `fa`, `th`, `ca` and `tc` read the warehouse: no vendor backend, as
    `yc` has none on Sharadar."""
    source = ctx.obj.get("source", "db")
    if source != "db":
        click.echo(
            f"Error: {command} reads the warehouse's {what}; it has no "
            f"{'FMP' if source == 'fmp' else 'Sharadar'} backend (db mode only). "
            "Re-run with -S db.",
            err=True,
        )
        sys.exit(1)


def _fundamentals_security(ctx, symbol):
    """``(symbol, security_id)`` for `fs` / `fa`. An identifier or TICKER@date is
    resolved to one security here (#80); a ticker is left to the datasource's
    ladder, with the reused-ticker hint, and its security_id is None."""
    identifier = parse_security_argument(symbol)
    if not identifier.is_ticker:
        return resolve_security_identifier(ctx, identifier)
    hint_reused_ticker(ctx, identifier)
    return identifier.value, None


def _note_issuer_class(symbol, issuer):
    """Decision 5: say so when a secondary class is answered with its issuer's."""
    if issuer:
        click.echo(
            f"Note: {symbol} holds no statements of its own; SF1 files its "
            f"issuer's under {issuer['symbol']} (CIK {issuer['cik']}). Shown: "
            f"{issuer['symbol']}'s.",
            err=True,
        )


def _plain(value):
    """A warehouse value as `fs` / `fa` print it: dates as ISO text, decimals as
    floats (so --precision applies), the rest as is."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def _emit(payload, *, output, default_name, quiet, logger, echo=True):
    """Write ``payload`` to ``output`` (a directory gets ``default_name``) and/or
    stdout, as `ls QUERY` does. ``echo`` False writes the file only: the console
    gets a table instead."""
    if output:
        output_path = Path(output)
        if output_path.is_dir():
            output_path = output_path / default_name
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            payload if payload.endswith("\n") else payload + "\n", encoding="utf-8"
        )
        logger.info(f"Data written to {output_path}")
        if not quiet:
            click.echo(f"Data written to {output_path}")
    if not quiet and echo:
        click.echo(payload.rstrip("\n"))


#: Statement columns that say which period and version a row is, not an amount:
#: a table heads its period columns with them instead of listing them as items.
_STATEMENT_KEYS = ("fiscal_date", "fiscal_year", "fiscal_period", "period")


def _echo_statement_table(frame, *, symbol, statement, period, as_of, precision):
    """A statement as it is read: line items down, periods across, newest last.

    As many of the latest periods as fit the terminal are shown, and the footer
    says when some are not -- `-n`, or --csv, for the rest.
    """
    records = frame.to_dict(orient="records")
    label_key = next(
        (k for k in ("fiscal_date", "period_end") if k in frame.columns), None
    )
    labels = [
        str(r.get(label_key) or r.get("fiscal_year") or i)
        for i, r in enumerate(records)
    ]
    items = [c for c in frame.columns if c not in _STATEMENT_KEYS and c != label_key]
    width = tables.terminal_width(sys.stdout)
    shown = len(records)
    if width:
        label_width = max((len(str(item)) for item in items), default=4) + 4
        per_period = 18
        shown = max(1, min(len(records), (width - label_width) // per_period))
    first = len(records) - shown
    rows = []
    for item in items:
        row = {"item": item}
        for label, record in zip(labels[first:], records[first:]):
            row[label] = record.get(item)
        rows.append(row)
    columns = [tables.Column("item", header="ITEM", kind="text")]
    for label in labels[first:]:
        values = [r.get(label) for r in rows]
        kind = "number" if any(isinstance(v, (int, float)) for v in values) else "text"
        columns.append(
            tables.Column(label, header=label, kind=kind, decimals=precision)
        )
    footer = (
        f"{symbol} · {period} {statement} statement · as known on "
        f"{as_of.isoformat() if hasattr(as_of, 'isoformat') else as_of}"
    )
    if first:
        footer += (
            f" · the latest {shown} of {len(records)} periods (-n, or --csv, for all)"
        )
    style = tables.style_for_stream(sys.stdout)
    # Each cell is formatted by its row's own rule below, since one column holds a
    # date, a year, a version and amounts.
    body = []
    for row in rows:
        cells = [row["item"]]
        kind = tables.infer_kind(row["item"], [row.get(c.key) for c in columns[1:]])
        for column in columns[1:]:
            cell_column = tables.Column(
                column.key, kind=kind, decimals=precision if kind == "number" else None
            )
            cells.append(tables.format_cell(row.get(column.key), cell_column, style))
        body.append(cells)
    for column in columns[1:]:
        column.kind = "number"
    built = tables.Table(columns=columns, rows=body, footer=footer)
    click.echo(
        tables.render(built, style=style, max_width=width, color=tables.color_enabled())
    )


@main.command()
@click.argument("symbol")
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option(
    "--statement",
    type=click.Choice(list(ds_db.STATEMENT_VIEWS), case_sensitive=False),
    default="income",
    show_default=True,
    help="Which statement",
)
@click.option(
    "--period",
    type=click.Choice(list(ds_db.STATEMENT_PERIODS), case_sensitive=False),
    default="annual",
    show_default=True,
    help="Fiscal years or fiscal quarters",
)
@click.option(
    "--as-of",
    "as_of",
    metavar="YYYY-MM-DD",
    help="As known on this date: each period at its version in force then, and "
    "none filed later (default: today)",
)
@click.option("-n", "--limit", type=int, help="The latest N periods (default: all)")
@click.option(
    "-p",
    "--precision",
    type=int,
    default=DEFAULT_DECIMALS,
    help=f"Decimal places for amounts (default: {DEFAULT_DECIMALS})",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file. If path is a directory, the filename is "
    "<symbol>_<statement>_<period>.<ext>",
)
@click.pass_context
def fs(
    ctx,
    symbol,
    verbose,
    quiet,
    statement,
    period,
    as_of,
    limit,
    precision,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Print a financial statement from the warehouse, as known on a date.

    SYMBOL: a ticker, an identifier (cik:51143, isin:..., cusip:...), or
    TICKER@YYYY-MM-DD for the security that traded under a reused ticker that
    day. --as-of is separate: it bounds what was known, not which security.

    One row per period, oldest first. Each period is its version in force on the
    --as-of date (default today): a period filed later is absent and a later
    restatement does not show, and known_from / knowledge_source say when each
    became known. Share counts are in the share terms of known_from (ADR 0019).
    A secondary share class answers with its issuer's primary class, through
    the shared CIK, and says so. The warehouse only (-S db).
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "fs")
    console = output_format(ctx, output_table, output_csv, output_json)
    if limit is not None and limit < 1:
        click.echo("Error: --limit must be at least 1", err=True)
        sys.exit(1)
    require_source_credentials(ctx, "db")
    symbol, security_id = _fundamentals_security(ctx, symbol)
    statement, period = statement.lower(), period.lower()

    try:
        found = ds_db.statements(
            dsn=ctx.obj["config"].dsn,
            symbol=symbol,
            security_id=security_id,
            statement=statement,
            period=period,
            as_of=as_of,
            limit=limit,
        )
    except Exception as exc:
        logger.error(f"Failed to read statements: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    if found["security_id"] is None:
        click.echo(f"No security found for {symbol}.", err=True)
        sys.exit(1)
    _note_issuer_class(symbol, found["statements_of"])
    if not found["rows"]:
        logger.warning(f"No {statement} statements for {symbol}")
        echo_empty(
            console,
            f"No {period} {statement} statements for {symbol} as known on "
            f"{found['as_of'].isoformat()}",
            quiet=quiet,
        )
        sys.exit(0)
    logger.info(f"Retrieved {len(found['rows'])} {period} periods for {symbol}")

    frame = pd.DataFrame(
        [{k: _plain(v) for k, v in row.items()} for row in found["rows"]]
    )
    frame = apply_precision_to_dataframe(
        frame, precision, exclude_columns=["fiscal_year", "version_no"]
    )
    file_format = "json" if console == "json" else "csv"
    payload = (
        frame.to_json(orient="records")
        if file_format == "json"
        else frame.to_csv(index=False)
    )
    _emit(
        payload,
        output=output,
        default_name=f"{symbol}_{statement}_{period}.{file_format}",
        quiet=quiet,
        logger=logger,
        echo=console != "table",
    )
    if console == "table" and not quiet:
        _echo_statement_table(
            frame,
            symbol=(
                found["statements_of"]["symbol"] if found["statements_of"] else symbol
            ),
            statement=statement,
            period=period,
            as_of=found["as_of"],
            precision=precision,
        )


@main.command()
@click.argument("symbol")
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option(
    "--as-of",
    "as_of",
    metavar="YYYY-MM-DD",
    help="The panel's month-end on or before this date, every input as known "
    "then (default: the latest snapshot)",
)
@click.option(
    "-p",
    "--precision",
    type=int,
    default=FACTOR_DECIMALS,
    help=f"Decimal places (default: {FACTOR_DECIMALS})",
)
@table_option
@click.option(
    "--csv",
    "output_csv",
    is_flag=True,
    help="Output field,value CSV (the default when stdout is not a terminal)",
)
@click.option("--json", "output_json", is_flag=True, help="Output a JSON object")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file. If path is a directory, the filename is "
    "<symbol>_factors.<ext>",
)
@click.pass_context
def fa(
    ctx,
    symbol,
    verbose,
    quiet,
    as_of,
    precision,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Print one security's row of the factor panel from the warehouse.

    SYMBOL as for `duk fs`. Without --as-of, the latest snapshot
    (mart.security_fundamentals_latest, as of the last `fafnir db refresh-marts`);
    with it, the panel's month-end on or before that date (mart.fundamental_panel),
    every input as known then. One field per line: CSV `field,value`, or a JSON
    object. A ratio is empty where its denominator is missing, zero or negative
    (ADR 0019). A secondary share class answers with its issuer's primary class,
    and says so. The warehouse only (-S db).
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "fa")
    console = output_format(ctx, output_table, output_csv, output_json)
    require_source_credentials(ctx, "db")
    symbol, security_id = _fundamentals_security(ctx, symbol)

    try:
        found = ds_db.factor_row(
            dsn=ctx.obj["config"].dsn,
            symbol=symbol,
            security_id=security_id,
            as_of=as_of,
        )
    except Exception as exc:
        logger.error(f"Failed to read the factor panel: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    if found["security_id"] is None:
        click.echo(f"No security found for {symbol}.", err=True)
        sys.exit(1)
    _note_issuer_class(symbol, found["statements_of"])
    if found["row"] is None:
        when = found["as_of_date"]
        if when is None and as_of:
            message = (
                f"No factor row for {symbol}: the panel's first month-end is after "
                f"{as_of}"
            )
        elif when is None:
            message = f"No factor row for {symbol}: {found['source']} is empty"
        else:
            message = (
                f"No factor row for {symbol} at {when.isoformat()}: it did not "
                "trade in the week to that date"
            )
        logger.warning(message)
        # fa prints one object, so its JSON for "no row" is null, not [].
        echo_empty(console, message, quiet=quiet, json_value="null")
        sys.exit(0)

    frame = pd.DataFrame([{k: _plain(v) for k, v in found["row"].items()}])
    frame = apply_precision_to_dataframe(
        frame, precision, exclude_columns=["security_id", "fiscal_year"]
    )
    record = {
        k: (None if isinstance(v, float) and v != v else v)
        for k, v in frame.to_dict(orient="records")[0].items()
    }
    file_format = "json" if console == "json" else "csv"
    if file_format == "json":
        payload = json.dumps(record)
    else:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["field", "value"])
        writer.writerows([k, "" if v is None else v] for k, v in record.items())
        payload = buffer.getvalue()
    _emit(
        payload,
        output=output,
        default_name=f"{symbol}_factors.{file_format}",
        quiet=quiet,
        logger=logger,
        echo=console != "table",
    )
    if console == "table" and not quiet:
        click.echo(
            tables.render_key_values(
                list(record.items()),
                title=f"{record.get('symbol') or symbol} factors",
                footer=f"{found['source']} · as of "
                f"{_plain(found['as_of_date']) or '-'}",
                decimals=precision,
                style=tables.style_for_stream(sys.stdout),
                max_width=tables.terminal_width(sys.stdout),
                color=tables.color_enabled(),
            )
        )


# ---------------------------------------------------------------------------
# `duk sc`: the cross-sectional screen (doc/plans/duk-screen.md)
# ---------------------------------------------------------------------------

#: What a screen's table shows of each row before the columns asked for: enough to
#: recognise it. CSV and JSON carry every column.
_SC_TABLE_IDENTITY = ("symbol", "company_name", "sector_name", "market_cap")


# `--where`'s text. Equality and its negations are matched only to be refused by
# name: the read's operators are the four orderings.
_SC_FILTER_TEXT = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|>|<|==|=|!=|<>)\s*(\S(?:.*\S)?)\s*$"
)


def _parse_screen_filter(text):
    """``"roic > 0.12"`` as ``{"column": "roic", "op": ">", "value": "0.12"}``.

    Only the spelling is checked here; :func:`ds_db.cross_section` checks the
    column, the operator and the value, for every surface alike.
    """
    found = _SC_FILTER_TEXT.match(str(text or ""))
    if not found:
        raise ValueError(
            f"cannot read the filter {text!r}: expected COLUMN OP VALUE, such as "
            '"roic > 0.12", with OP one of ' + ", ".join(ds_db.SCREEN_OPERATORS)
        )
    column, op, value = found.groups()
    return {"column": column, "op": op, "value": value}


def _parse_screen_sort(text):
    """``"fcf_yield:desc"`` as ``{"column": "fcf_yield", "descending": True}``; no
    direction is ascending."""
    column, _, direction = str(text or "").strip().partition(":")
    direction = direction.strip().lower()
    if direction not in ("", "asc", "desc"):
        raise ValueError(
            f"cannot read the sort {text!r}: expected COLUMN or COLUMN:asc|desc"
        )
    return {"column": column.strip(), "descending": direction == "desc"}


def _sc_cell(value):
    """A screen value as CSV text: decimals in full, NULL (and NaN) empty."""
    if value is None or (isinstance(value, float) and value != value):
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def _sc_csv(records, columns):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for record in records:
        writer.writerow([_sc_cell(record.get(c)) for c in columns])
    return buffer.getvalue()


_SC_FUNNEL_COLUMNS = ("step", "remaining", "removed", "removed_null")


def _sc_meta(found):
    return {
        "as_of_date": _plain(found["as_of_date"]),
        "source": found["source"],
        "lag_days": found["lag_days"],
        "exact_date": found["exact_date"],
        "refreshed_as_of": _plain(found["refreshed_as_of"]),
        "matched": found["matched"],
        "funnel": found["funnel"],
    }


def _sc_footer(found):
    """``25 of 143 matched · mart.fundamental_panel · as of 2015-06-30``."""
    parts = [
        f"{len(found['frame']):,} of {found['matched']:,} matched",
        found["source"],
        f"as of {_plain(found['as_of_date']) or '-'}",
    ]
    if found["lag_days"]:
        parts.append(f"statements lagged {found['lag_days']} days")
    parts.append("classification and DQ are today's")
    return " · ".join(parts)


@main.command()
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option(
    "--as-of",
    "as_of",
    metavar="YYYY-MM-DD",
    help="The knowledge date: the panel's month-end on or before it, every input "
    "as known then (default: the latest snapshot)",
)
@click.option(
    "--exact-date",
    is_flag=True,
    help="Screen at --as-of itself (mart.fn_fundamental_snapshot, computed on "
    "read) instead of the panel's month-end",
)
@click.option(
    "--lag",
    "lag_days",
    type=int,
    default=None,
    metavar="DAYS",
    help="Statements as known DAYS before the as-of date; prices stay at it",
)
@click.option(
    "--sector", "sectors_filter", help="Sectors (comma-separated; case-insensitive)"
)
@click.option(
    "--industry",
    "industries_filter",
    help="Industries (comma-separated; case-insensitive)",
)
@click.option("--exchange", help="Exchange code (e.g. NYSE; case-insensitive)")
@click.option("--currency", help="Trading currency (e.g. USD)")
@click.option(
    "--min-mcap", metavar="AMOUNT", help="Market cap at least this (trading currency)"
)
@click.option(
    "--max-mcap", metavar="AMOUNT", help="Market cap at most this (trading currency)"
)
@click.option(
    "--exclude-currency-mismatch",
    is_flag=True,
    help="Drop rows whose statements are not in the trading currency (ADRs)",
)
@click.option(
    "--exclude-estimated",
    is_flag=True,
    help="Drop rows whose knowledge date is estimated (the strict historical rule)",
)
@click.option(
    "--exclude-dq",
    is_flag=True,
    help="Drop securities with an open DQ flag (today's queue: latest snapshot only)",
)
@click.option(
    "--where",
    "where",
    multiple=True,
    metavar='"COL OP VALUE"',
    help='A factor filter, e.g. "roic > 0.12"; OP is >, >=, < or <=. Repeatable; '
    "the filters are ANDed and a NULL never passes",
)
@click.option(
    "--pct",
    multiple=True,
    metavar="COL[,COL]",
    help="Add COL_pct, the percentile of COL within --within; --where may use it",
)
@click.option(
    "--within",
    type=click.Choice(ds_db.SCREEN_WITHIN),
    default="sector",
    show_default=True,
    help="The group --pct ranks within",
)
@click.option(
    "--columns",
    metavar="COL[,COL]|all",
    help="Columns to add to the identity and provenance columns ('all': every "
    "factor)",
)
@click.option(
    "--sort",
    multiple=True,
    metavar="COL[:asc|desc]",
    help="Repeatable; NULLs last, security_id breaks ties (default: "
    "market_cap:desc)",
)
@click.option(
    "-n", "--limit", type=int, help="Rows to return after sorting (default: all)"
)
@click.option(
    "-p",
    "--precision",
    type=int,
    default=FACTOR_DECIMALS,
    help=f"Decimal places in the table (default: {FACTOR_DECIMALS}); CSV and JSON "
    "are full precision",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output one JSON object: the provenance, the funnel and the rows",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file (CSV beside a FILE.funnel.csv, or one JSON object). A "
    "directory gets screen_<as-of>.<ext>",
)
@click.option(
    "--funnel", "funnel_only", is_flag=True, help="Print only the funnel (exit 0)"
)
@click.pass_context
def sc(
    ctx,
    verbose,
    quiet,
    as_of,
    exact_date,
    lag_days,
    sectors_filter,
    industries_filter,
    exchange,
    currency,
    min_mcap,
    max_mcap,
    exclude_currency_mismatch,
    exclude_estimated,
    exclude_dq,
    where,
    pct,
    within,
    columns,
    sort,
    limit,
    precision,
    output_table,
    output_csv,
    output_json,
    output,
    funnel_only,
):
    """
    Screen the whole universe on the factor panel, point in time.

    Every security with statements that traded in the week to the date, the dead
    included. Without --as-of, the latest snapshot
    (mart.security_fundamentals_latest); with it, the panel's month-end on or
    before that date (mart.fundamental_panel), every input as known then.

    In order: the universe filters (--sector ... --exclude-dq), then the ranks
    (--pct, within that universe), then the factor filters (--where), then
    --sort and -n. Every result says how it got there: the source, the resolved
    as-of date, and a funnel of how many securities each step removed (and how
    many for holding NULL). duk selects and ranks; scoring is the caller's.

    Columns that are today's state (dq_open_flags, feed_frozen_on,
    delisted_date) are shown always but refused as a filter or sort with
    --as-of: that would be look-ahead. Classification is today's. The warehouse
    only (-S db).

    \b
    Examples:
      duk sc --where "earnings_yield > 0.06" --where "roic > 0.12" -n 25
      duk sc --as-of 2015-06-30 --sector Technology --min-mcap 2e9 \\
             --where "fcf_yield > 0.05" --sort fcf_yield:desc -o screen.csv
      duk sc --pct roic --within sector --where "roic_pct >= 0.8" --json
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    if ctx.obj.get("source", "db") != "db":
        click.echo("Error: sc reads the warehouse; re-run with -S db.", err=True)
        sys.exit(1)
    console = output_format(ctx, output_table, output_csv, output_json)
    if lag_days is not None and not as_of:
        click.echo(
            "Error: --lag needs --as-of: the latest snapshot is lag 0 by "
            "construction.",
            err=True,
        )
        sys.exit(1)
    require_source_credentials(ctx, "db")
    cfg = ctx.obj["config"]

    def listed(values):
        return [v.strip() for value in values for v in value.split(",") if v.strip()]

    try:
        universe = {
            "exchange": exchange,
            "currency": currency,
            "min_mcap": min_mcap,
            "max_mcap": max_mcap,
            "exclude_currency_mismatch": exclude_currency_mismatch,
            "exclude_estimated": exclude_estimated,
            "exclude_dq": exclude_dq,
        }
        if sectors_filter or industries_filter:
            known_sectors, known_industries = _known_classification(
                cfg,
                "db",
                None,
                need_sectors=bool(sectors_filter),
                need_industries=bool(industries_filter),
            )
            if sectors_filter:
                universe["sector"] = canonical_names(
                    sectors_filter, known_sectors, "sector"
                )
            if industries_filter:
                universe["industry"] = canonical_names(
                    industries_filter, known_industries, "industry"
                )
        found = ds_db.cross_section(
            dsn=cfg.dsn,
            as_of=as_of,
            exact_date=exact_date,
            lag_days=lag_days or 0,
            universe={k: v for k, v in universe.items() if v},
            where=[_parse_screen_filter(w) for w in where],
            pct=listed(pct),
            within=within,
            columns=listed([columns]) if columns else None,
            sort=[_parse_screen_sort(s) for s in sort] or None,
            limit=limit,
        )
    except (ValueError, ds_base.DataSourceError) as exc:
        logger.error(f"Invalid screen: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to screen: {exc}")
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    frame = found["frame"]
    cols = list(found["columns"])
    records = frame.to_dict(orient="records")
    meta = _sc_meta(found)
    file_format = "json" if console == "json" else "csv"
    stem = f"screen_{meta['as_of_date'] or 'latest'}"

    def as_json(with_rows):
        body = dict(meta)
        if with_rows:
            body["rows"] = plain_records(records)
        return json.dumps(body)

    funnel_csv = _sc_csv(found["funnel"], list(_SC_FUNNEL_COLUMNS))

    if output:
        path = Path(output)
        if path.is_dir():
            path = path / f"{stem}.{file_format}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if file_format == "json":
            path.write_text(as_json(not funnel_only) + "\n", encoding="utf-8")
            written = [path]
        elif funnel_only:
            path.write_text(funnel_csv, encoding="utf-8")
            written = [path]
        else:
            side = path.with_name(f"{path.stem}.funnel.csv")
            path.write_text(_sc_csv(records, cols), encoding="utf-8")
            side.write_text(funnel_csv, encoding="utf-8")
            written = [path, side]
        for p in written:
            logger.info(f"Data written to {p}")
            if not quiet:
                click.echo(f"Data written to {p}")
    if quiet:
        return

    if console == "json":
        click.echo(as_json(not funnel_only))
        return
    if console == "csv":
        if funnel_only:
            click.echo(funnel_csv.rstrip("\n"))
            return
        # The rows are stdout's; the funnel is how they were reached, for the
        # person running the pipe.
        click.echo(_sc_csv(records, cols).rstrip("\n"))
        click.echo(
            f"# {_sc_footer(found)}\n" + funnel_csv.rstrip("\n"),
            err=True,
        )
        return

    if not funnel_only:
        if records:
            shown = [
                *_SC_TABLE_IDENTITY,
                *(c for c in cols if c not in ds_db.SCREEN_ALWAYS),
            ]
            echo_table(
                [{c: r.get(c) for c in shown} for r in records],
                shown,
                decimals=precision,
                footer=_sc_footer(found),
            )
        else:
            click.echo(f"No security passed the screen. {_sc_footer(found)}")
    echo_table(
        [{c: f.get(c) for c in _SC_FUNNEL_COLUMNS} for f in found["funnel"]],
        list(_SC_FUNNEL_COLUMNS),
        title="Funnel",
        decimals=0,
    )


# ---------------------------------------------------------------------------
# `duk th`, `duk ca`, `duk tc`: identity, actions and sessions, as stored
# ---------------------------------------------------------------------------


def emit_records(
    rows,
    *,
    console,
    output,
    default_name,
    quiet,
    logger,
    exact=False,
    empty_message,
    table_rows=None,
    **table_kwargs,
):
    """Print ``rows`` (dicts of warehouse values) as a table, CSV or JSON, and
    write them to ``output`` (CSV, or JSON with --json) when asked.

    ``table_rows`` is a narrower view for the table, when every column would not
    fit a terminal; CSV and JSON always carry every column.

    JSON keeps types -- numbers, booleans, null -- or, with ``exact``, every
    number as its stored decimal text. CSV is the same values as text, a NUMERIC
    always in full.
    """
    if not rows:
        logger.warning(empty_message)
        echo_empty(console, empty_message, quiet=quiet)
        return
    file_format = "json" if console == "json" else "csv"

    def as_text(fmt):
        if fmt == "json":
            return json.dumps(plain_records(rows, exact=exact))
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        for record in plain_records(rows, exact=True):
            writer.writerow({k: "" if v is None else v for k, v in record.items()})
        return buffer.getvalue()

    if output:
        output_path = Path(output)
        if output_path.is_dir():
            output_path = output_path / f"{default_name}.{file_format}"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(as_text(file_format), encoding="utf-8")
        logger.info(f"Data written to {output_path}")
        if not quiet:
            click.echo(f"Data written to {output_path}")
    if quiet:
        return
    if console == "table":
        echo_table(table_rows or rows, exact=exact, **table_kwargs)
    else:
        click.echo(as_text(console).rstrip("\n"))


def _split_ratio(row):
    """``2-for-1`` from a split's numerator and denominator, as stored; a spin-off
    stored as a split (fafnir #283) is ``spin factor 224278:100000``: its ratio is
    a price factor, not shares for shares."""
    num, den = row.get("split_numerator"), row.get("split_denominator")
    if num is None or den is None:
        return None

    def text(value):
        return f"{Decimal(value).normalize():f}"

    if row.get("split_kind") == "spin_factor":
        return f"spin factor {text(num)}:{text(den)}"
    return f"{text(num)}-for-{text(den)}"


def _db_security(ctx, argument):
    """``(symbol, security_id)`` for a db command's SYMBOL: an identifier,
    ``sid:`` or ``TICKER@DATE`` resolved to one security here; a ticker left to
    the datasource's ladder (security_id None), with the reused-ticker hint."""
    identifier = parse_security_argument(argument)
    if not identifier.is_ticker:
        return resolve_security_identifier(ctx, identifier)
    hint_reused_ticker(ctx, identifier)
    return identifier.value, None


@main.command()
@click.argument("symbols", metavar="SYMBOL...", nargs=-1, required=True)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option("-s", "--start-date", help="Keep periods that end on or after this date")
@click.option("-e", "--end-date", help="Keep periods that start on or before this date")
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file. If path is a directory, the filename is "
    "<symbol>_history.<ext>",
)
@click.pass_context
def th(
    ctx,
    symbols,
    verbose,
    quiet,
    start_date,
    end_date,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Ticker history: which security a ticker named, and when.

    SYMBOL is a ticker -- every security that has traded under it, each period
    from valid_from to valid_to inclusive (empty: still open) -- or a security
    (cik:, isin:, cusip:, sid:, TICKER@YYYY-MM-DD), for every ticker it has held:
    FB then META. Several tickers are read in one go, each one's periods in the
    order the tickers were given; several securities likewise. Name tickers or
    securities, not both. Each row describes the security it names: its security_id,
    current primary ticker, name, asset type, venue, currency, country and
    identifiers. A period starting 1900-01-01 is fafnir's "first seen" fallback,
    not a listing date. --start-date / --end-date keep the periods overlapping
    the range. Nothing is resolved or picked: where two periods cover one day,
    both are listed. The warehouse only (-S db).
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "th", what="ticker history")
    console = output_format(ctx, output_table, output_csv, output_json)
    require_source_credentials(ctx, "db")
    named_as = [parse_security_argument(argument) for argument in symbols]
    tickers = [i for i in named_as if i.is_ticker]
    if tickers and len(tickers) != len(named_as):
        raise click.UsageError(
            "name tickers or securities (cik:, isin:, cusip:, sid:, TICKER@DATE), "
            "not both: a ticker lists the securities it named, a security the "
            "tickers it held."
        )
    cfg = ctx.obj["config"]
    try:
        if tickers:
            rows = ds_db.ticker_history(
                dsn=cfg.dsn,
                symbols=[i.value for i in tickers],
                start_date=start_date,
                end_date=end_date,
            )
            label = ", ".join(dict.fromkeys(i.value for i in tickers))
        else:
            security_ids: list = []
            for identifier in named_as:
                candidates = ds_db.resolve_identifier(
                    dsn=cfg.dsn, identifier=identifier
                )
                if not candidates:
                    click.echo(
                        f"No security found for {identifier.describe()}.", err=True
                    )
                    sys.exit(1)
                # A listing, not a pick: a CIK's several classes each get theirs.
                security_ids += [
                    c["security_id"]
                    for c in candidates
                    if c["security_id"] not in security_ids
                ]
            rows = ds_db.ticker_history(
                dsn=cfg.dsn,
                security_ids=security_ids,
                start_date=start_date,
                end_date=end_date,
            )
            label = ", ".join(i.describe() for i in named_as)
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read ticker history: {exc}")
        click.echo(f"Error: Failed to read ticker history: {exc}", err=True)
        sys.exit(1)

    named = len({r["security_id"] for r in rows})
    view = [
        {
            "symbol": r["symbol"],
            "security_id": r["security_id"],
            "valid_from": r["valid_from"],
            "valid_to": r["valid_to"],
            "is_primary": r["is_primary"],
            "trades_now_as": r["primary_symbol"],
            "company_name": r["company_name"],
            "asset_type": r["asset_type"],
            "exchange": r["exchange_code"],
            "status": "active" if r["is_actively_trading"] else "delisted",
        }
        for r in rows
    ]
    emit_records(
        rows,
        table_rows=view,
        console=console,
        output=output,
        default_name=f"{named_as[0].value}_history",
        quiet=quiet,
        logger=logger,
        empty_message=f"No ticker history for {label}",
        footer=f"{tables.plural(len(rows), 'period')} · {label} · "
        f"{tables.plural(named, 'security', 'securities')} · --json for every "
        "column, identifiers included",
    )


@main.command()
@click.argument("symbol")
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option("-s", "--start-date", help="First ex-date (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="Last ex-date (YYYY-MM-DD)")
@click.option(
    "--type",
    "action_type",
    type=click.Choice(list(ds_db.ACTION_TYPES), case_sensitive=False),
    help="Splits or dividends only (default: both)",
)
@click.option(
    "--exact",
    is_flag=True,
    help="Print every number as the decimal text the warehouse stores (JSON "
    "strings), never through a float",
)
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file. If path is a directory, the filename is "
    "<symbol>_actions.<ext>",
)
@click.pass_context
def ca(
    ctx,
    symbol,
    verbose,
    quiet,
    start_date,
    end_date,
    action_type,
    exact,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Corporate actions: one security's splits and cash dividends, by ex-date.

    SYMBOL as for `duk ph`: a ticker, an identifier, sid:, or TICKER@YYYY-MM-DD.
    One row per event from mart.v_corporate_action: the ex-date (entitlement),
    record and payment dates (the cash), the split ratio or the dividend per
    share, and the vendor that supplied it. A spin-off is a split row whose ratio
    is its total-return factor, shown as a spin factor (split_kind): it adjusts
    prices and is no share change. Mergers and renames are not corporate actions
    here: a rename is `duk th`. --exact prints the stored NUMERIC text, as `ph
    --exact` does. The warehouse only (-S db).
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "ca", what="corporate actions")
    console = output_format(ctx, output_table, output_csv, output_json)
    require_source_credentials(ctx, "db")
    symbol, security_id = _db_security(ctx, symbol)
    try:
        found = ds_db.corporate_actions(
            dsn=ctx.obj["config"].dsn,
            symbol=symbol,
            security_id=security_id,
            start_date=start_date,
            end_date=end_date,
            action_type=action_type.lower() if action_type else None,
        )
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read corporate actions: {exc}")
        click.echo(f"Error: Failed to read corporate actions: {exc}", err=True)
        sys.exit(1)
    if found["security_id"] is None:
        click.echo(f"No security found for {symbol}.", err=True)
        sys.exit(1)
    rows = found["rows"]
    spins = sum(1 for r in rows if r.get("split_kind") == "spin_factor")
    splits = sum(1 for r in rows if r["action_type"] == "split") - spins
    view = [
        {
            "ex_date": r["ex_date"],
            "type": r["action_type"],
            "split": _split_ratio(r) if r["action_type"] == "split" else None,
            "dividend_amount": r["dividend_amount"],
            "currency": r["currency"] if r["action_type"] != "split" else None,
            "record_date": r["record_date"],
            "payment_date": r["payment_date"],
            "source": r["source"],
        }
        for r in rows
    ]
    emit_records(
        # JSON and CSV are portable's contract (test_db_portable_reads_integration):
        # the kind is shown in the table, and left out of them until portable reads it.
        [{k: v for k, v in r.items() if k != "split_kind"} for r in rows],
        table_rows=view,
        console=console,
        output=output,
        default_name=f"{symbol}_actions",
        quiet=quiet,
        logger=logger,
        exact=exact,
        empty_message=f"No corporate actions for {symbol}",
        footer=f"{symbol} · {tables.plural(splits, 'split')} · "
        + (f"{tables.plural(spins, 'spin factor')} · " if spins else "")
        + f"{tables.plural(len(rows) - splits - spins, 'dividend')}",
    )


@main.command()
@click.argument("exchange", required=False)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-q", "--quiet", is_flag=True, help="Suppress printing to stdout")
@click.option("-s", "--start-date", help="First day (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="Last day (YYYY-MM-DD)")
@table_option
@click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP)
@click.option("--json", "output_json", is_flag=True, help="Output data as JSON")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Write to a file. If path is a directory, the filename is "
    "<exchange>_calendar.<ext>",
)
@click.pass_context
def tc(
    ctx,
    exchange,
    verbose,
    quiet,
    start_date,
    end_date,
    output_table,
    output_csv,
    output_json,
    output,
):
    """
    Trading calendar: a venue's sessions, or which venues have one.

    Without EXCHANGE, every venue the warehouse holds a calendar for, with its
    span and how many open and closed days it marks. With one (case-insensitive),
    its days from --start-date to --end-date: fafnir seeds open days only, so a
    weekday absent inside the span is closed, and a closure no rule predicts is a
    row with is_open false. Outside the span nothing is known. A venue with no
    calendar is reported, never answered with another's. The warehouse only.
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "tc", what="trading calendar")
    console = output_format(ctx, output_table, output_csv, output_json)
    require_source_credentials(ctx, "db")
    cfg = ctx.obj["config"]
    try:
        if exchange:
            rows = ds_db.calendar_days(
                dsn=cfg.dsn,
                exchange=exchange,
                start_date=start_date,
                end_date=end_date,
            )
        else:
            if start_date or end_date:
                raise click.UsageError(
                    "--start-date / --end-date select one venue's days; name it."
                )
            rows = ds_db.calendars(dsn=cfg.dsn)
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except click.UsageError:
        raise
    except Exception as exc:
        logger.error(f"Failed to read the trading calendar: {exc}")
        click.echo(f"Error: Failed to read the trading calendar: {exc}", err=True)
        sys.exit(1)
    if exchange:
        venue = exchange.strip().upper()
        open_days = sum(1 for r in rows if r["is_open"])
        footer = (
            f"{venue} · {tables.plural(open_days, 'open day')} · "
            f"{tables.plural(len(rows) - open_days, 'closure')}"
        )
        empty = f"No trading calendar for {venue} in that range"
        name = f"{venue}_calendar"
    else:
        footer = tables.plural(len(rows), "calendar")
        empty = "No trading calendars in the warehouse"
        name = "calendars"
    emit_records(
        rows,
        console=console,
        output=output,
        default_name=name,
        quiet=quiet,
        logger=logger,
        empty_message=empty,
        footer=footer,
    )


# ---------------------------------------------------------------------------
# `duk panel`: the bulk point-in-time reads (fafnir ADR 0025)
# ---------------------------------------------------------------------------
PANEL_NAMES = (
    "prices",
    "statements",
    "universe",
    "classification",
    "rates",
    "filings",
    "attribute-snapshots",
    "bars",
    "calendar",
    "treasury-rates",
    "dq-flags",
)

#: The bulk reads that cover no securities.
_PANELS_WITHOUT_SECURITIES = ("rates", "calendar", "treasury-rates")


def _comma_list(value: str | None) -> list[str] | None:
    if value is None:
        return None
    items = [v.strip() for v in value.split(",") if v.strip()]
    return items or None


@main.command()
@click.argument("name", type=click.Choice(PANEL_NAMES))
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print log output to the console (default: log file only)",
)
@click.option("-s", "--start-date", help="First day (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="Last day (YYYY-MM-DD)")
@click.option(
    "--security-ids",
    help="Comma-separated security_ids (default: every security the read covers)",
)
@click.option(
    "--items",
    help="statements: comma-separated line items (column names of "
    "ref.statement_line_item, or share_factor)",
)
@click.option(
    "--map-version",
    help="classification: name a loaded industry map version to add its industries",
)
@click.option(
    "--exchange",
    help="calendar: the venue (default NYSE)",
)
@click.option(
    "--as-of",
    "as_of",
    help="treasury-rates: the curve as known on this date (YYYY-MM-DD); "
    "default the latest vintage of everything",
)
@click.option(
    "--min-severity",
    type=click.Choice(["info", "warn", "error"]),
    help="dq-flags: the lowest severity read (default error)",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(file_okay=False),
    help="Directory to write NAME.parquet and NAME.lineage.json into (and "
    "NAME.<extra>.parquet for a read's extra tables)",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Print the lineage block as JSON on stdout",
)
@click.pass_context
def panel(
    ctx,
    name,
    verbose,
    start_date,
    end_date,
    security_ids,
    items,
    map_version,
    exchange,
    as_of,
    min_severity,
    output,
    output_json,
):
    """
    A bulk point-in-time read: a universe at a time, as Parquet, with its lineage.

    NAME is one of prices, statements, universe, classification or rates (fafnir
    ADR 0025), filings or attribute-snapshots (ADR 0030), bars (adjusted open,
    high, low and close, ADR 0041), or calendar and treasury-rates (a venue's
    calendar, and the stored Treasury curve as known on --as-of: the rows of
    `duk tc` and `duk yc -S db` with a lineage block), or dq-flags (the
    data-quality flags on bars, open or since resolved, with when each was
    detected and resolved, ADR 0042). Each writes NAME.parquet into --output and,
    beside it, NAME.lineage.json: the relations read, the state of the fact tables
    behind them (highest ingestion run, latest load), when the read ran, the fafnir
    that served it and its arguments.
    statements also writes NAME.splits.parquet, the share splits that restate its
    share counts; treasury-rates writes NAME.tenors.parquet, what the warehouse
    holds for each tenor. --json prints the lineage block.

    Numbers are float64: these reads feed a statistical model. For exact decimals
    use the per-security commands with --exact. Meant for a database connection
    on the host: over the HTTP API a request beyond a size limit is refused.
    The warehouse only (-S db).

    \b
    Examples:
      duk panel prices -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel statements --items revenue,shares_outstanding \\
          -s 1999-01-01 -e 2024-12-31 -o panels/
      duk panel universe -s 2024-01-01 -e 2024-12-31 -o panels/ --json
      duk panel filings -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel attribute-snapshots -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel bars -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel calendar -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel treasury-rates -s 2024-01-01 -e 2024-12-31 --as-of 2024-12-31 \\
          -o panels/
      duk panel dq-flags -s 2024-01-01 -e 2024-12-31 -o panels/
      duk panel dq-flags -s 2024-01-01 -e 2024-12-31 --min-severity warn --json
    """
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "panel", what="bulk reads")
    if not output and not output_json:
        raise click.UsageError(
            "name a directory with -o, or print the lineage with --json"
        )
    require_source_credentials(ctx, "db")
    cfg = ctx.obj["config"]
    ids = _comma_list(security_ids)
    kwargs: dict = {"dsn": cfg.dsn}
    if name in (
        "prices",
        "statements",
        "universe",
        "rates",
        "filings",
        "attribute-snapshots",
        "bars",
        "calendar",
        "treasury-rates",
        "dq-flags",
    ):
        if not start_date or not end_date:
            raise click.UsageError(f"panel {name} needs --start-date and --end-date")
        kwargs.update(start_date=start_date, end_date=end_date)
    elif start_date or end_date:
        raise click.UsageError("panel classification reads every interval: no dates")
    if ids is not None:
        if name in _PANELS_WITHOUT_SECURITIES:
            raise click.UsageError(f"panel {name} has no securities")
        try:
            kwargs["security_ids"] = [int(i) for i in ids]
        except ValueError:
            raise click.UsageError("--security-ids takes whole numbers") from None
    if name == "statements":
        wanted = _comma_list(items)
        if not wanted:
            raise click.UsageError("panel statements needs --items")
        kwargs["items"] = wanted
    elif items:
        raise click.UsageError("--items is for panel statements")
    if name == "classification":
        kwargs["map_version"] = map_version
    elif map_version:
        raise click.UsageError("--map-version is for panel classification")
    if name == "calendar":
        kwargs["exchange"] = exchange or "NYSE"
    elif exchange:
        raise click.UsageError("--exchange is for panel calendar")
    if name == "treasury-rates":
        kwargs["as_of"] = as_of
    elif as_of:
        raise click.UsageError("--as-of is for panel treasury-rates")
    if name == "dq-flags":
        kwargs["min_severity"] = min_severity or "error"
    elif min_severity:
        raise click.UsageError("--min-severity is for panel dq-flags")
    from duk.datasource import panels

    try:
        result = panels.PANELS[name](**kwargs)
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read panel {name}: {exc}")
        click.echo(f"Error: Failed to read panel {name}: {exc}", err=True)
        sys.exit(1)
    lineage_text = json.dumps(result.lineage, indent=2, sort_keys=True)
    if output:
        import pyarrow.parquet as pq

        out = Path(output)
        out.mkdir(parents=True, exist_ok=True)
        pq.write_table(result.table, out / f"{name}.parquet")
        for extra, table in result.extras.items():
            pq.write_table(table, out / f"{name}.{extra}.parquet")
        (out / f"{name}.lineage.json").write_text(lineage_text + "\n", encoding="utf-8")
        click.echo(
            f"{name}: {result.table.num_rows:,} rows -> {out / (name + '.parquet')}",
            err=True,
        )
    if output_json:
        click.echo(lineage_text)


# ---------------------------------------------------------------------------
# `duk factor`: the factor API (roadmap M7; fafnir ADRs 0024, 0026)
# ---------------------------------------------------------------------------
_FACTOR_ESTIMATES = (
    "Every number is a floating-point estimate of a statistical model: there is "
    "no exact decimal form, so these commands have no --exact."
)


def _factor_value(value):
    """A factor read's value as JSON or CSV carries it: dates as ISO text, a NaN
    (never stored, but never let through) as null."""
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and value != value:
        return None
    return value


def _factor_rows(table) -> list[dict]:
    return [{k: _factor_value(v) for k, v in row.items()} for row in table.to_pylist()]


def _provenance_lines(prov: dict) -> list[str]:
    """The provenance block as the lines a table heads with and CSV writes to
    stderr: the model version, the dates, the runs, then each note."""
    model = prov.get("model")
    if model:
        head = (
            f"model {model['name']}@{model['version']} ({model['status']}), "
            f"config {model['config_hash'][:12]}"
        )
    else:
        head = "no model (raw descriptors)" if prov.get("dataset") else "all models"
    span = None
    if prov.get("as_of"):
        span = f"as of {prov['as_of']}"
    elif prov.get("start_date"):
        span = (
            prov["start_date"]
            if prov["start_date"] == prov.get("end_date")
            else f"{prov['start_date']}..{prov['end_date']}"
        )
    runs = prov.get("run_ids") or []
    lines = [" · ".join(p for p in (head, span) if p)]
    lines.append(f"runs: {', '.join(runs)}" if runs else "runs: none")
    lines.extend(f"note: {n}" for n in prov.get("notes") or [])
    return lines


def _emit_factor(
    panel,
    *,
    console,
    output,
    quiet,
    logger,
    default_name,
    labels=None,
    table_columns=None,
    title,
):
    """A factor read's rows and provenance, as JSON (one object: provenance and
    rows), CSV (rows on stdout, provenance on stderr as ``#`` lines; a file gets a
    ``.provenance.json`` beside it) or a table headed by the provenance."""
    rows = _factor_rows(panel.table)
    if labels:
        rows = [{"symbol": labels.get(r.get("security_id")), **r} for r in rows]
    prov = panel.lineage
    if rows:
        columns = list(rows[0])
    else:
        columns = (["symbol"] if labels else []) + list(panel.table.column_names)

    def csv_text():
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: "" if v is None else v for k, v in row.items()})
        return buffer.getvalue()

    def json_text():
        return json.dumps({"provenance": prov, "rows": rows})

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
            side = path.with_name(f"{path.stem}.provenance.json")
            side.write_text(
                json.dumps(prov, indent=2, sort_keys=True) + "\n", encoding="utf-8"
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
        click.echo("\n".join(f"# {line}" for line in _provenance_lines(prov)), err=True)
        return
    lines = _provenance_lines(prov)
    if not rows:
        click.echo(lines[0])
        for line in lines[1:]:
            click.echo(line)
        click.echo("No rows.")
        return
    shown = table_columns or columns
    echo_table(
        [{k: r.get(k) for k in shown} for r in rows],
        shown,
        title=f"{title} — {lines[0]}",
        notes=lines[1:],
        footer=tables.plural(len(rows), "row"),
    )


def _factor_options(func):
    """--model, the output flags, -o, -q and -v: every `duk factor` command's."""
    options = [
        click.option(
            "--model",
            metavar="NAME[@VERSION]",
            help="The model version (default: the production version of the "
            "one model that has one; NAME alone: its production version)",
        ),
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
        click.option("--csv", "output_csv", is_flag=True, help="Output CSV"),
        click.option(
            "--json",
            "output_json",
            is_flag=True,
            help="Output one JSON object: the provenance and the rows",
        ),
        click.option(
            "-o",
            "--output",
            type=click.Path(),
            help="Write to a file (CSV beside FILE.provenance.json, or one JSON "
            "object); a directory gets factor_<command>.<ext>",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


def _factor_read(ctx, read, verbose, **kwargs):
    """Run one read of duk.datasource.factors, or exit 1 with its message."""
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "factor", what="factor data")
    require_source_credentials(ctx, "db")
    cfg = ctx.obj["config"]
    from duk.datasource import factors as ds_factors

    try:
        return ds_factors.READS[read](dsn=cfg.dsn, **kwargs), logger
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read factor {read}: {exc}")
        click.echo(f"Error: Failed to read factor {read}: {exc}", err=True)
        sys.exit(1)


def _factor_list(values) -> list[str] | None:
    out = []
    for value in values or ():
        out.extend(v.strip() for v in value.split(",") if v.strip())
    return out or None


@main.group()
@click.pass_context
def factor(ctx):
    """
    Factor data: the registry, exposures, returns, risk and diagnostics.

    What `fafnir factor load` stored from fu's runs, read through the warehouse
    (fafnir ADRs 0024, 0026). Every command takes --model NAME[@VERSION]
    (default: the production version) and heads its output with a provenance
    block: the model version and its configuration hash, the dates read, the run
    ids the rows came from, and notes on what the rows cannot say (a factor not
    yet fully observed, a model that is not the production version). Only each
    session's current run is read.

    Every number is a floating-point estimate of a statistical model: there is no
    exact decimal form, so these commands have no --exact. The warehouse only
    (-S db). Security-level reads (exposures, specific) open the factor store on
    the host that serves them.
    """


@factor.command("models")
@_factor_options
@click.pass_context
def factor_models_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output
):
    """
    The registry: each model version's factors, in position order.

    One row per model version and factor: its status (draft, published,
    production, superseded), configuration hash, start date, and each factor's
    role, family, status and first fully observed date (empty until measured).
    --model NAME lists that model's versions; NAME@VERSION one version.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _factor_read(ctx, "models", verbose, model=model)
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_models",
        title="Factor models",
        table_columns=[
            "model_name",
            "model_version",
            "model_status",
            "position",
            "factor_code",
            "role",
            "factor_status",
            "first_observed_date",
        ],
    )


@factor.command("exposures")
@click.argument("symbols", metavar="[SYMBOL]...", nargs=-1)
@_factor_options
@click.option(
    "--symbols-file",
    type=click.File("r"),
    help="Read more SYMBOLs from a file ('-' for stdin)",
)
@click.option("--date", "day", metavar="YYYY-MM-DD", help="One session")
@click.option("-s", "--start-date", help="First session (YYYY-MM-DD)")
@click.option("-e", "--end-date", help="Last session (YYYY-MM-DD)")
@click.option(
    "--raw",
    is_flag=True,
    help="The model-independent raw descriptors instead of exposures",
)
@click.pass_context
def factor_exposures_cmd(
    ctx,
    symbols,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    symbols_file,
    day,
    start_date,
    end_date,
    raw,
):
    """
    Exposures per security and session.

    SYMBOLs (as for `duk mc`: tickers, cik:/isin:/cusip:, sid:, TICKER@DATE)
    over -s..-e, or --date for the whole cross-section on one session (SYMBOLs
    narrow it). Per style in position order: the final exposure the regression
    used, its transformed exposure (by the model's declared rule: stored, equal
    to the final, or recovered from the run's restandardization; empty for an
    imputed value) and whether it was imputed; with in_estu, covered, industry
    and the run each row came from. --raw reads the raw descriptors instead.

    \b
    Examples:
      duk factor exposures --date 2026-11-30 -o exposures.csv
      duk factor exposures AAPL MSFT -s 2026-11-02 -e 2026-11-30 --json
      duk factor exposures sid:2 --date 2026-11-30 --raw
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    arguments = list(symbols) + (
        _symbols_from_file(symbols_file) if symbols_file else []
    )
    if day and (start_date or end_date):
        raise click.UsageError("--date, or -s and -e: not both")
    if not day and not (start_date and end_date):
        raise click.UsageError("name --date, or -s and -e")
    if not day and not arguments:
        raise click.UsageError(
            "name SYMBOLs for a range, or --date for a cross-section"
        )
    labels = None
    ids = None
    if arguments:
        _refuse_vendor_source(ctx, "factor", what="factor data")
        require_source_credentials(ctx, "db")
        securities = _mc_securities(ctx, arguments)
        ids = [sid for _, sid in securities]
        labels = {sid: label for label, sid in securities}
    panel, logger = _factor_read(
        ctx,
        "exposures",
        verbose,
        model=model,
        security_ids=ids,
        date=day,
        start_date=start_date,
        end_date=end_date,
        raw=raw,
    )
    styles = (
        []
        if raw
        else [
            c
            for c in panel.table.column_names
            if not c.endswith(("__transformed", "__imputed"))
            and f"{c}__transformed" in panel.table.column_names
        ]
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_descriptors" if raw else "factor_exposures",
        labels=labels,
        title="Raw descriptors" if raw else "Exposures",
        table_columns=(
            None
            if raw
            else [
                *(["symbol"] if labels else []),
                "security_id",
                "date",
                "in_estu",
                *styles,
            ]
        ),
    )


@factor.command("returns")
@_factor_options
@click.option(
    "--factor",
    "factors",
    multiple=True,
    help="Factor codes (repeatable or comma-separated; default: every factor)",
)
@click.option("-s", "--start-date", required=True, help="First session (YYYY-MM-DD)")
@click.option("-e", "--end-date", required=True, help="Last session (YYYY-MM-DD)")
@click.option(
    "--cumulative",
    is_flag=True,
    help="Add each factor's compounded return from the first session",
)
@click.pass_context
def factor_returns_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    factors,
    start_date,
    end_date,
    cumulative,
):
    """
    Factor returns per session, decimal, with standard errors and t-statistics.

    \b
    Example:
      duk factor returns --factor momentum,value -s 2026-01-02 -e 2026-11-30 \\
          --cumulative
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _factor_read(
        ctx,
        "returns",
        verbose,
        model=model,
        factors=_factor_list(factors),
        start_date=start_date,
        end_date=end_date,
        cumulative=cumulative,
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_returns",
        title="Factor returns",
        table_columns=[
            "trade_date",
            "factor_code",
            "factor_return",
            "std_error",
            "t_stat",
            *(["cumulative_return"] if cumulative else []),
        ],
    )


@factor.command("specific")
@click.argument("symbols", metavar="[SYMBOL]...", nargs=-1)
@_factor_options
@click.option(
    "--symbols-file",
    type=click.File("r"),
    help="Read more SYMBOLs from a file ('-' for stdin)",
)
@click.option("-s", "--start-date", required=True, help="First session (YYYY-MM-DD)")
@click.option("-e", "--end-date", required=True, help="Last session (YYYY-MM-DD)")
@click.option(
    "--delisted-only",
    is_flag=True,
    help="Only the rows whose return is an imputed delisting return",
)
@click.pass_context
def factor_specific_cmd(
    ctx,
    symbols,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    symbols_file,
    start_date,
    end_date,
    delisted_only,
):
    """
    Specific returns and specific risk per security and session.

    SYMBOLs (as for `duk mc`: tickers, cik:/isin:/cusip:, sid:, TICKER@DATE), or
    read them from --symbols-file, one or more per line, for a portfolio's
    securities. Specific risk is daily: the EWMA of the security's own specific
    returns, or the structural fallback where its history is short
    (specific_risk_structural). --delisted-only keeps the rows whose total return
    is fu's imputed delisting return (return_imputed).

    \b
    Examples:
      duk factor specific AAPL MSFT -s 2026-11-02 -e 2026-11-30 --json
      duk factor specific --symbols-file ids.txt -s 2026-11-02 -e 2026-11-30 -o specific.csv
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    arguments = list(symbols) + (
        _symbols_from_file(symbols_file) if symbols_file else []
    )
    if not arguments:
        raise click.UsageError("name at least one SYMBOL, or give --symbols-file.")
    _refuse_vendor_source(ctx, "factor", what="factor data")
    require_source_credentials(ctx, "db")
    securities = _mc_securities(ctx, arguments)
    panel, logger = _factor_read(
        ctx,
        "specific",
        verbose,
        model=model,
        security_ids=[sid for _, sid in securities],
        start_date=start_date,
        end_date=end_date,
        # Sent only when asked, so a host on an older release still answers the rest.
        **({"delisted_only": True} if delisted_only else {}),
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_specific",
        title="Specific returns",
        labels={sid: label for label, sid in securities},
    )


@factor.command("covariance")
@_factor_options
@click.option(
    "--date",
    "day",
    required=True,
    metavar="YYYY-MM-DD",
    help="The matrix in force on this session (the latest on or before it)",
)
@click.option("--correlation", is_flag=True, help="The correlation matrix instead")
@click.pass_context
def factor_covariance_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    day,
    correlation,
):
    """
    The factor covariance matrix, labelled, in daily variance units.

    One row per factor, one column per factor, both in position order.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _factor_read(
        ctx, "covariance", verbose, model=model, date=day, correlation=correlation
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_correlation" if correlation else "factor_covariance",
        title="Factor correlation" if correlation else "Factor covariance",
    )


@factor.command("indices")
@_factor_options
@click.option(
    "--factor",
    "factors",
    multiple=True,
    help="Factor codes (repeatable or comma-separated; default: every factor)",
)
@click.option("-s", "--start-date", required=True, help="First session (YYYY-MM-DD)")
@click.option("-e", "--end-date", required=True, help="Last session (YYYY-MM-DD)")
@click.pass_context
def factor_indices_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    factors,
    start_date,
    end_date,
):
    """Factor-mimicking (pure-factor) index levels and returns per session."""
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _factor_read(
        ctx,
        "indices",
        verbose,
        model=model,
        factors=_factor_list(factors),
        start_date=start_date,
        end_date=end_date,
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_indices",
        title="Factor indices",
        table_columns=["trade_date", "factor_code", "method", "level", "index_return"],
    )


@factor.command("runs")
@_factor_options
@click.option("--since", metavar="YYYY-MM-DD", help="Runs ending on or after this day")
@click.pass_context
def factor_runs_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output, since
):
    """
    The runs fafnir promoted, oldest first, with their code and configuration.

    Each run's fu version and commit, configuration hash, row counts and status
    (promoted, or superseded by a later run of the same dates). The input lineage
    of each run (what fu read) is the operations tier's: `fafnir factor runs`.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _factor_read(ctx, "runs", verbose, model=model, since=since)
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_runs",
        title="Factor runs",
        table_columns=[
            "run_id",
            "model_name",
            "model_version",
            "run_type",
            "date_from",
            "date_to",
            "status",
            "fu_version",
        ],
    )


@factor.command("diagnostics")
@_factor_options
@click.option("--date", "day", metavar="YYYY-MM-DD", help="The run current that day")
@click.option("--run", "run_id", metavar="RUN_ID", help="Every row of one run")
@click.option("--breached", is_flag=True, help="Only diagnostics that breached")
@click.pass_context
def factor_diagnostics_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    day,
    run_id,
    breached,
):
    """
    Stored diagnostics and their breaches (fu ADR 0008).

    --date: the rows of the run current on that session, dated that day or
    whole-run. --run: every row of one run.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    if bool(day) == bool(run_id):
        raise click.UsageError("name --date or --run")
    panel, logger = _factor_read(
        ctx,
        "diagnostics",
        verbose,
        model=model,
        date=day,
        run_id=run_id,
        breached_only=breached,
    )
    _emit_factor(
        panel,
        console=console,
        output=output,
        quiet=quiet,
        logger=logger,
        default_name="factor_diagnostics",
        title="Factor diagnostics",
        table_columns=[
            "trade_date",
            "scope",
            "name",
            "factor_code",
            "value",
            "threshold",
            "breached",
        ],
    )


# ---------------------------------------------------------------------------
# `duk forecast`: the forecast API (fafnir ADRs 0040, 0044; VM-A9)
# ---------------------------------------------------------------------------
def _forecast_options(func):
    """--model NAME[@VERSION][:METHOD] and the output flags of `duk factor`."""
    func = _factor_options(func)
    for param in func.__click_params__:
        if param.name == "model":
            param.metavar = "NAME[@VERSION][:METHOD]"
            param.help = (
                "The model version (default: the production version); :METHOD "
                "names a series' method (default: the active challenger, else the "
                "benchmark)"
            )
        if param.name == "output":
            param.help = (
                "Write to a file (CSV beside FILE.provenance.json, or one JSON "
                "object); a directory gets forecast_<command>.<ext>"
            )
    return func


def _forecast_read(ctx, read, verbose, **kwargs):
    """Run one read of duk.datasource.forecasts, or exit 1 with its message: a
    read with nothing to return refuses and says why (ADR 0044 §6)."""
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    _refuse_vendor_source(ctx, "forecast", what="forecast data")
    require_source_credentials(ctx, "db")
    cfg = ctx.obj["config"]
    from duk.datasource import forecasts as ds_forecasts

    try:
        return ds_forecasts.READS[read](dsn=cfg.dsn, **kwargs), logger
    except ds_base.DataSourceError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        logger.error(f"Failed to read forecast {read}: {exc}")
        click.echo(f"Error: Failed to read forecast {read}: {exc}", err=True)
        sys.exit(1)


def _emit_forecast(ctx, panel, logger, command, title, columns, **out):
    _emit_factor(
        panel,
        console=out["console"],
        output=out["output"],
        quiet=out["quiet"],
        logger=logger,
        default_name=f"forecast_{command}",
        title=title,
        table_columns=columns,
    )


_PROVENANCE_OPTION = click.option(
    "--provenance",
    type=click.Choice(["live", "backfilled", "any"]),
    default="any",
    show_default=True,
    help="live: origins made on their night; backfilled: computed later; any: the "
    "designated row whatever its provenance (always a column)",
)
_AS_OF_OPTION = click.option(
    "--as-of",
    metavar="YYYY-MM-DD",
    help="Nothing that depends on a session after D (ADR 0040 §5). On the origin "
    "axis: not what fafnir held on D, and not stable for backfilled origins (pin "
    "--run)",
)
_RUN_OPTION = click.option(
    "--run",
    "run_id",
    metavar="RUN_ID",
    help="That run's own rows, not the designated ones: a read reproduced exactly "
    "while its files are retained (`duk forecast runs` lists the runs)",
)


@main.group()
@click.pass_context
def forecast(ctx):
    """
    Forecasts: the registry, runs, values, CMAs, accuracy and diagnostics.

    What `fafnir forecast load` stored from norn's runs, read through the
    warehouse (fafnir ADRs 0040, 0044). Every command takes --model
    NAME[@VERSION][:METHOD] (default: the production version; without a method,
    its one active challenger, else the benchmark, said in a note) and heads its
    output with a provenance block: the model version and its configuration hash,
    the runs the rows came from, the rules applied, and notes on what the rows
    cannot say. A read with nothing to return refuses and says why (exit 1),
    never an empty table.

    Every number is a floating-point estimate: there is no --exact. The
    warehouse only (-S db).
    """


@forecast.command("models")
@_forecast_options
@click.option(
    "--status", type=click.Choice(["draft", "published", "production", "superseded"])
)
@click.pass_context
def forecast_models_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output, status
):
    """
    The registry: each model version and its series, in position order.

    --model NAME lists that model's versions; NAME@VERSION one version.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _forecast_read(ctx, "models", verbose, model=model, status=status)
    _emit_forecast(
        ctx, panel, logger, "models", "Forecast models",
        ["model_name", "model_version", "status", "config_hash", "position",
         "series_code", "method", "role"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("series")
@_forecast_options
@click.option(
    "--status", type=click.Choice(["candidate", "active", "deprecated", "retired"])
)
@click.option("--target", help="variance, return, cma, covariance, ...")
@click.pass_context
def forecast_series_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    status,
    target,
):
    """
    Series definitions: target, level, method, horizons, role and status.

    Without --model, every series; with it, that version's in position order
    and each one's role (benchmark or challenger).
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _forecast_read(
        ctx, "series", verbose, model=model, status=status, target=target
    )
    _emit_forecast(
        ctx, panel, logger, "series", "Forecast series",
        ["series_code", "target", "level", "method", "horizons", "role",
         "benchmark_code", "status"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("runs")
@_forecast_options
@click.option("--since", metavar="YYYY-MM-DD", help="Runs ending on or after D")
@click.pass_context
def forecast_runs_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output, since
):
    """
    The runs fafnir has loaded: type, origins, provenance, norn's version and
    commit, configuration hash, status.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _forecast_read(ctx, "runs", verbose, model=model, since=since)
    _emit_forecast(
        ctx, panel, logger, "runs", "Forecast runs",
        ["run_id", "model_name", "model_version", "run_type", "provenance",
         "date_from", "date_to", "norn_version", "status"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


def _forecast_securities(ctx, symbols, symbols_file):
    """The security ids SYMBOLs name (as for `duk mc`), or None for none named."""
    arguments = list(symbols) + (
        _symbols_from_file(symbols_file) if symbols_file else []
    )
    if not arguments:
        return None
    _refuse_vendor_source(ctx, "forecast", what="forecast data")
    require_source_credentials(ctx, "db")
    return [sid for _, sid in _mc_securities(ctx, arguments)]


def _forecast_value_options(func):
    """SYMBOLs, --symbols-file, --date, -s/-e, --as-of, --provenance and --run:
    the value reads'."""
    options = [
        click.argument("symbols", metavar="[SYMBOL]...", nargs=-1),
        click.option(
            "--symbols-file",
            type=click.File("r"),
            help="Read more SYMBOLs from a file ('-' for stdin)",
        ),
        click.option(
            "--date", "day", metavar="YYYY-MM-DD", help="One origin (default: latest)"
        ),
        click.option("-s", "--start-date", metavar="YYYY-MM-DD", help="First origin"),
        click.option("-e", "--end-date", metavar="YYYY-MM-DD", help="Last origin"),
        _AS_OF_OPTION,
        _PROVENANCE_OPTION,
        _RUN_OPTION,
    ]
    for option in reversed(options):
        func = option(func)
    return func


def _range_needs_symbols(ids, day, start_date, end_date):
    if (start_date or end_date) and ids is None:
        raise click.UsageError(
            "name SYMBOLs for a range of origins, or --date for a cross-section"
        )
    if day and (start_date or end_date):
        raise click.UsageError("--date, or -s and -e: not both")


@forecast.command("realized")
@_factor_options
@_forecast_value_options
@click.option("--series", "series", multiple=True, help="Series codes (repeat, or a,b)")
@click.option(
    "--targets",
    is_flag=True,
    help="The realized targets forecasts are scored against, pending ones with "
    "their reason",
)
@click.option(
    "--horizon", multiple=True, help="With --targets: horizons in sessions (1,21)"
)
@click.option("--simple", is_flag=True, help="Log returns as simple returns")
@click.option("--annualize", is_flag=True, help="Variances as annualized volatilities")
@click.pass_context
def forecast_realized_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    symbols, symbols_file, day, start_date, end_date, as_of, provenance, run_id,
    series, targets, horizon, simple, annualize,
):  # fmt: skip
    """
    The realized set: trailing returns and realized variances, or with
    --targets the realized targets.

    Outside any model version (--model does not apply). One column per realized
    series (--series narrows them; their units in the provenance block), with
    the run each row came from and its provenance. --targets: per horizon, the
    window's log return and variance, pending targets as pending with their
    reason, never missing; --date or -s/-e is required, and --as-of keeps those
    matured on or before it.

    \b
    Examples:
      duk forecast realized AAPL --date 2026-11-30 --series sec_rv_cc_21
      duk forecast realized AAPL MSFT -s 2026-11-02 -e 2026-11-30 --annualize --csv
      duk forecast realized AAPL --date 2026-08-31 --targets --horizon 21
    """
    if model:
        raise click.UsageError("the realized set belongs to no model version")
    console = output_format(ctx, output_table, output_csv, output_json)
    ids = _forecast_securities(ctx, symbols, symbols_file)
    _range_needs_symbols(ids, day, start_date, end_date)
    panel, logger = _forecast_read(
        ctx, "realized", verbose, security_ids=ids, date=day, start_date=start_date,
        end_date=end_date, series=list(series) or None, targets=targets,
        horizon=list(horizon) or None, as_of=as_of, provenance=provenance,
        simple=simple, annualize=annualize, run_id=run_id,
    )  # fmt: skip
    columns = (
        ["symbol", "origin_date", "horizon_sessions", "matured_on",
         "realized_log_return", "realized_variance", "pending", "pending_reason"]
        if targets
        else [c for c in panel.table.column_names if c not in ("run_id",)]
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "realized", "Realized", columns,
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("vol")
@_forecast_options
@_forecast_value_options
@click.option(
    "--horizon",
    multiple=True,
    help="Horizons in sessions (default 1,21,63,252: those the series serves)",
)
@click.option(
    "--annualize",
    is_flag=True,
    help="Show volatility_ann in --table (every other output always has it)",
)
@click.option(
    "--level",
    type=click.Choice(["security", "aggregate", "asset_class"]),
    help="security (the default), aggregate or asset_class: every aggregate or "
    "class, unless --aggregate or --class names them",
)
@click.option(
    "--aggregate", "aggregates", multiple=True, help="Aggregate code(s): us_market"
)
@click.option(
    "--class", "classes", multiple=True, help="Asset class code(s): us_equity"
)
@click.pass_context
def forecast_vol_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    symbols, symbols_file, day, start_date, end_date, as_of, provenance, run_id,
    horizon, annualize, level, aggregates, classes,
):  # fmt: skip
    """
    Volatility forecasts per security, aggregate or asset class, origin and
    horizon.

    variance is of the log total return, cumulative over the horizon's sessions;
    volatility its square root; volatility_ann sqrt(252/h x variance). source
    says whether a horizon is stored or derived on read from the row's fit (the
    latest refit with training_end on or before the origin); horizons above 63
    sessions are capped and blended, with blend_weight. A horizon the series
    cannot serve at the origins read is refused, naming those it can.

    Aggregates and asset classes (--aggregate, --class, or --level for all of
    them) are a cma model's stored long horizons, 756, 1260 and 2520 sessions at
    month-ends (--model us_cma_v1), by the method rule class by class.

    \b
    Examples:
      duk forecast vol AAPL MSFT --as-of 2026-11-30 --horizon 21 --csv
      duk forecast vol AAPL --date 2026-11-30 --horizon 252 --annualize --table
      duk forecast vol --date 2026-11-30 --model us_vol_v1:gjr_skewt -o vol.csv
      duk forecast vol --model us_cma_v1 --class us_equity --horizon 2520 --annualize
      duk forecast vol AAPL --date 2026-11-30 --run RUN_ID
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    if aggregates and classes:
        raise click.UsageError("--aggregate or --class: not both")
    named = "aggregate" if aggregates else ("asset_class" if classes else None)
    if named and level and level != named:
        raise click.UsageError(f"--level {level} with --{named.split('_')[-1]}")
    level = named or level or "security"
    if level != "security":
        if symbols or symbols_file:
            raise click.UsageError(
                f"--level {level} reads aggregates or classes, not SYMBOLs"
            )
        panel, logger = _forecast_read(
            ctx, "vol", verbose, model=model, level=level,
            entities=list(aggregates or classes) or None, date=day,
            start_date=start_date, end_date=end_date,
            horizon=list(horizon) or None, as_of=as_of, provenance=provenance,
            run_id=run_id,
        )  # fmt: skip
        columns = ["entity_code", "origin_date", "series_code", "horizon_sessions",
                   "volatility_ann" if annualize else "volatility", "blend_weight",
                   "provenance"]  # fmt: skip
    else:
        ids = _forecast_securities(ctx, symbols, symbols_file)
        _range_needs_symbols(ids, day, start_date, end_date)
        panel, logger = _forecast_read(
            ctx, "vol", verbose, model=model, security_ids=ids, date=day,
            start_date=start_date, end_date=end_date, horizon=list(horizon) or None,
            as_of=as_of, provenance=provenance, level=level, run_id=run_id,
        )  # fmt: skip
        columns = ["symbol", "origin_date", "series_code", "horizon_sessions",
                   "volatility_ann" if annualize else "volatility", "source",
                   "blend_weight", "training_end", "provenance"]  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "vol", "Volatility forecasts", columns,
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("var")
@_forecast_options
@_forecast_value_options
@click.option("--horizon", multiple=True, help="1 and/or 10 sessions (default both)")
@click.option("--confidence", multiple=True, help="0.95 and/or 0.99 (default both)")
@click.pass_context
def forecast_var_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    symbols, symbols_file, day, start_date, end_date, as_of, provenance, run_id,
    horizon, confidence,
):  # fmt: skip
    """
    Value at risk and expected shortfall per security, origin and horizon.

    Losses, positive, in decimal log returns about the risk-free log return over
    the horizon (the DTB3 rate in force at the origin). distribution names the
    standardized constants (Normal for EWMA and every fallback row); ten
    sessions scale the one-session distribution by the cumulative variance, an
    approximation the rows and the provenance say. HAR serves none.

    \b
    Examples:
      duk forecast var AAPL --date 2026-11-30
      duk forecast var --date 2026-11-30 --horizon 10 --confidence 0.99 --csv
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    ids = _forecast_securities(ctx, symbols, symbols_file)
    _range_needs_symbols(ids, day, start_date, end_date)
    panel, logger = _forecast_read(
        ctx, "var", verbose, model=model, security_ids=ids, date=day,
        start_date=start_date, end_date=end_date, horizon=list(horizon) or None,
        confidence=list(confidence) or None, as_of=as_of, provenance=provenance,
        run_id=run_id,
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "var", "Value at risk",
        ["symbol", "origin_date", "series_code", "horizon_sessions", "confidence",
         "var", "es", "distribution", "approximation", "provenance"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("returns")
@_forecast_options
@_forecast_value_options
@click.option(
    "--horizon",
    multiple=True,
    help="Horizons in sessions: 21, 63, 126 and/or 252 (default all)",
)
@click.pass_context
def forecast_returns_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    symbols, symbols_file, day, start_date, end_date, as_of, provenance, run_id,
    horizon,
):  # fmt: skip
    """
    Expected security returns per security, month-end origin and horizon.

    exp_log_return is the expected log total return, cumulative over the
    horizon's sessions, and pred_sd its predictive standard deviation;
    exp_return_ann is the expected simple return at an annual rate,
    exp((exp_log_return + pred_sd^2/2) x 252/h) - 1. The CAPM-implied return has
    its beta and equity premium (erp) beside it. us_ret_v1 holds two benchmarks,
    :shrunk_mean and :capm: name one.

    \b
    Examples:
      duk forecast returns AAPL --date 2026-11-30 --model us_ret_v1:capm
      duk forecast returns --date 2026-11-30 --horizon 252 --model us_ret_v1:capm --json
      duk forecast returns AAPL --as-of 2026-11-15 --model us_ret_v1:shrunk_mean --csv
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    ids = _forecast_securities(ctx, symbols, symbols_file)
    _range_needs_symbols(ids, day, start_date, end_date)
    panel, logger = _forecast_read(
        ctx, "returns", verbose, model=model, security_ids=ids, date=day,
        start_date=start_date, end_date=end_date, horizon=list(horizon) or None,
        as_of=as_of, provenance=provenance, run_id=run_id,
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "returns", "Expected returns",
        ["symbol", "origin_date", "series_code", "horizon_sessions", "exp_log_return",
         "exp_return_ann", "pred_sd", "beta", "provenance"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("accuracy")
@_forecast_options
@click.option("--series", "series", multiple=True, help="Series codes (repeat, or a,b)")
@click.option("--horizon", multiple=True, help="Horizons in sessions (repeat, or 1,21)")
@click.option("--level", type=click.Choice(["security", "aggregate", "asset_class"]))
@click.option("--entity", metavar="CODE", help="An aggregate or asset class code")
@click.option("--slice", "slice_", metavar="NAME", help="A slice (default: every one)")
@click.option("-s", "--start-date", metavar="YYYY-MM", help="First origin month")
@click.option("-e", "--end-date", metavar="YYYY-MM", help="Last origin month")
@_AS_OF_OPTION
@_PROVENANCE_OPTION
@click.pass_context
def forecast_accuracy_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    series,
    horizon,
    level,
    entity,
    slice_,
    start_date,
    end_date,
    as_of,
    provenance,
):
    """
    Accuracy aggregates: live and backfilled always separate rows, with the
    pending, refused and flagged-input counts.

    \b
    Examples:
      duk forecast accuracy --model us_vol_v1 --horizon 21 --level security
      duk forecast accuracy --model us_vol_v1:ewma -s 2025-01 -e 2025-12 --csv
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _forecast_read(
        ctx, "accuracy", verbose, model=model, series=list(series) or None,
        horizon=list(horizon) or None, level=level, entity=entity, slice=slice_,
        start_date=start_date, end_date=end_date, as_of=as_of, provenance=provenance,
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "accuracy", "Forecast accuracy",
        ["series_code", "horizon_sessions", "level", "entity_code", "slice",
         "origin_month", "measure", "value", "n", "n_pending", "n_refused",
         "provenance"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("diagnostics")
@_forecast_options
@click.option("--date", "day", metavar="YYYY-MM-DD", help="One origin")
@click.option("-s", "--start-date", metavar="YYYY-MM-DD", help="First origin")
@click.option("-e", "--end-date", metavar="YYYY-MM-DD", help="Last origin")
@click.option("--scope", type=click.Choice(["fit", "evaluation", "output"]))
@click.option("--run", "run_id", metavar="RUN_ID", help="One run's rows")
@click.option("--breached", is_flag=True, help="Only diagnostics that breached")
@click.pass_context
def forecast_diagnostics_cmd(
    ctx,
    model,
    verbose,
    quiet,
    output_table,
    output_csv,
    output_json,
    output,
    day,
    start_date,
    end_date,
    scope,
    run_id,
    breached,
):
    """
    Diagnostics of a model version's runs and their thresholds (norn ADR 0007).

    The promoted runs' rows (whole-run statistics included), or --run's. A breach
    is reported; it never undoes a load.
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    if day and (start_date or end_date):
        raise click.UsageError("--date, or -s and -e: not both")
    panel, logger = _forecast_read(
        ctx, "diagnostics", verbose, model=model, date=day, start_date=start_date,
        end_date=end_date, scope=scope, breached_only=breached, run_id=run_id,
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "diagnostics", "Forecast diagnostics",
        ["origin_date", "series_code", "scope", "name", "entity_code", "value",
         "threshold", "breached"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("cma")
@_forecast_options
@click.option("--date", "day", metavar="YYYY-MM-DD", help="One month-end origin")
@click.option("-s", "--start-date", metavar="YYYY-MM-DD", help="First origin")
@click.option("-e", "--end-date", metavar="YYYY-MM-DD", help="Last origin")
@click.option("--as-of", metavar="YYYY-MM-DD", help="Nothing after this date")
@click.option(
    "--provenance", type=click.Choice(["live", "backfilled", "any"]), default="any"
)
@_RUN_OPTION
@click.option("--horizon", multiple=True, help="3y, 5y and/or 10y (default all)")
@click.option("--class", "classes", multiple=True, help="Asset class code(s)")
@click.pass_context
def forecast_cma_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    day, start_date, end_date, as_of, provenance, run_id, horizon, classes,
):  # fmt: skip
    """
    Capital market assumptions per asset class, origin and horizon.

    Annual, decimal: the geometric and arithmetic expected returns, the
    volatility, the outcome quantiles (of the realized annualized geometric
    return if the CMA were exactly right) and, for US equity, the assumption
    band; with the inflation and real-growth assumptions each row states. The
    method rule applies class by class (--model us_cma_v1:building_block names
    one); the reverse-optimization cross-check is never served as a CMA. A class
    with no figure at an origin is named in the notes, never served its past
    average in place of a forecast (--model us_cma_v1:trailing reads that).

    \b
    Examples:
      duk forecast cma --model us_cma_v1 --table
      duk forecast cma --model us_cma_v1:yield_rolldown --horizon 10y --csv
      duk forecast cma --model us_cma_v1 --as-of 2024-06-30 --class us_equity
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    panel, logger = _forecast_read(
        ctx, "cma", verbose, model=model, date=day, start_date=start_date,
        end_date=end_date, horizon=list(horizon) or None,
        classes=list(classes) or None, as_of=as_of, provenance=provenance,
        run_id=run_id,
    )  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "cma", "Capital market assumptions",
        ["class_code", "origin_date", "horizon_years", "series_code",
         "exp_return_geo", "exp_return_arith", "volatility", "outcome_p05",
         "outcome_p95", "provenance"],
        console=console, output=output, quiet=quiet,
    )  # fmt: skip


@forecast.command("covariance")
@_forecast_options
@click.option("--date", "day", metavar="YYYY-MM-DD", help="One month-end origin")
@click.option("--as-of", metavar="YYYY-MM-DD", help="Nothing after this date")
@click.option(
    "--provenance", type=click.Choice(["live", "backfilled", "any"]), default="any"
)
@_RUN_OPTION
@click.option("--correlation", is_flag=True, help="Correlations, not covariances")
@click.option("--annualize", is_flag=True, help="Scale the monthly covariance by 12")
@click.pass_context
def forecast_covariance_cmd(
    ctx, model, verbose, quiet, output_table, output_csv, output_json, output,
    day, as_of, provenance, run_id, correlation, annualize,
):  # fmt: skip
    """
    The asset-class covariance at one month-end, unpacked.

    One row per class, a column per class, in the matrix's order: covariances of
    monthly log returns (--annualize: x 12), or --correlation. The method by
    --model us_cma_v1:lw (the Ledoit-Wolf benchmark) or :ewma. n_months,
    psd_min_eig and shrinkage are in the provenance block, with the classes not
    in the matrix.

    \b
    Examples:
      duk forecast covariance --model us_cma_v1 --table
      duk forecast covariance --model us_cma_v1:ewma --date 2024-06-28 --correlation
    """
    console = output_format(ctx, output_table, output_csv, output_json)
    if correlation and annualize:
        raise click.UsageError("--correlation or --annualize: not both")
    panel, logger = _forecast_read(
        ctx, "covariance", verbose, model=model, date=day, as_of=as_of,
        provenance=provenance, correlation=correlation, annualize=annualize,
        run_id=run_id,
    )  # fmt: skip
    columns = [c for c in panel.table.column_names if c not in (
        "run_id", "model_name", "model_version", "config_hash", "method",
        "provenance")]  # fmt: skip
    _emit_forecast(
        ctx, panel, logger, "covariance",
        "Asset-class correlation" if correlation else "Asset-class covariance",
        columns, console=console, output=output, quiet=quiet,
    )  # fmt: skip


# ---------------------------------------------------------------------------
# `duk rc` and `duk ti ...`: compute on a price file
#
# The five commands differ only in what they compute. Reading the file, checking
# the column, warning on a short series, and writing and printing the result are
# one implementation each, below; test/duk/test_cli_compute_commands.py pins the
# bytes all five print.
# ---------------------------------------------------------------------------


def _apply(func, options):
    """Apply click ``options`` so they list in --help in the order given."""
    for option in reversed(options):
        func = option(func)
    return func


def compute_input_options(quiet_help):
    """-v, -q and -i: the head of every compute command's option list."""

    def decorate(func):
        return _apply(
            func,
            [
                click.option(
                    "-v",
                    "--verbose",
                    is_flag=True,
                    help="Print log output to the console (default: log file only)",
                ),
                click.option("-q", "--quiet", is_flag=True, help=quiet_help),
                click.option(
                    "-i",
                    "--input",
                    "input_file",
                    type=click.Path(exists=True),
                    required=True,
                    help="Input file containing price data (CSV or JSON)",
                ),
            ],
        )

    return decorate


def compute_output_options(func):
    """--table/--csv/--json, --summary, -p and -o: the tail of the option list."""
    return _apply(
        func,
        [
            table_option,
            click.option("--csv", "output_csv", is_flag=True, help=CSV_HELP),
            click.option(
                "--json", "output_json", is_flag=True, help="Output data as JSON"
            ),
            click.option(
                "--summary",
                is_flag=True,
                help="Print summary statistics instead of data observations",
            ),
            click.option(
                "-p",
                "--precision",
                type=int,
                default=3,
                help="Decimal precision for output values (default: 3)",
            ),
            click.option(
                "-o",
                "--output",
                type=click.Path(),
                help="Write data to file",
            ),
        ],
    )


def _fail(logger, message, *, logged=None):
    """Log ``logged`` (default: ``message``), print ``Error: message``, exit 1."""
    logger.error(logged or message)
    click.echo(f"Error: {message}", err=True)
    sys.exit(1)


def _warn(logger, message):
    """Log a warning and print it to stderr; the command carries on."""
    logger.warning(message)
    click.echo(f"Warning: {message}", err=True)


def read_compute_input(input_file, logger):
    """The price file as a DataFrame: JSON by its extension, else CSV.

    Exits 1 when it cannot be read or holds no rows.
    """
    try:
        if Path(input_file).suffix.lower() == ".json":
            df = pd.read_json(input_file)
        else:
            df = pd.read_csv(input_file)
        logger.info(f"Read {len(df)} records from {input_file}")
    except Exception as e:
        _fail(logger, f"Failed to read input file: {e}")
    if df.empty:
        logger.warning("Input file contains no data")
        click.echo("Error: Input file contains no data", err=True)
        sys.exit(1)
    return df


def resolve_numeric_column(df, column, logger):
    """``column`` as ``df`` spells it (case-insensitively), and numeric; or exit 1."""
    column = match_column(df, column)
    if column not in df.columns:
        _fail(
            logger,
            f"Column '{column}' not found in input data. "
            f"Available columns: {list(df.columns)}",
            logged=f"Column '{column}' not found in input data",
        )
    if not pd.api.types.is_numeric_dtype(df[column]):
        _fail(
            logger,
            f"Column '{column}' must be numeric",
            logged=f"Column '{column}' is not numeric",
        )
    return column


def emit_compute_frame(
    frame, *, console, output, quiet, summary, precision, logger, label, input_file
):
    """A computed frame at ``precision``: written to ``-o`` (CSV, or JSON with
    --json), then printed as ``console`` says, or as its summary statistics."""
    frame = apply_precision_to_dataframe(frame, precision)
    file_format = "json" if console == "json" else "csv"

    if output:
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if file_format == "json":
                frame.to_json(output_path, orient="records", date_format="iso")
            else:
                frame.to_csv(output_path, index=False)
            logger.info(f"Data written to {output_path}")
            if not quiet:
                click.echo(f"Data written to {output_path}")
        except Exception as e:
            _fail(logger, f"Failed to write output file: {e}")

    if quiet:
        return
    if summary:
        stats = compute_summary_stats(frame)
        if console == "table":
            echo_summary_table(stats, title=f"{label} summary statistics")
        else:
            click.echo(format_summary_stats(stats))
    elif console == "json":
        click.echo(frame.to_json(orient="records", date_format="iso"))
    elif console == "table":
        echo_table(
            frame,
            decimals=precision,
            footer=f"{tables.plural(len(frame), 'row')} · {label} · "
            f"{Path(input_file).name}",
        )
    else:
        click.echo(frame.to_csv(index=False))


def _compute_logger(ctx, verbose):
    logger = ctx.obj.get("logger", logging.getLogger("duk"))
    if verbose:
        enable_console_logging(logger)
    return logger


#: Average days between observations -> periods per year, for annualising.
_PERIODS_PER_YEAR = ((1.5, 252), (5, 52), (20, 12), (70, 4), (150, 2))


def _periods_per_year(index, logger):
    """Observations per year, inferred from the mean spacing of ``index``."""
    try:
        if len(index) < 2:
            _fail(logger, "Need at least 2 observations to infer periods_per_year")
        days_diff = (index[1:] - index[:-1]).mean().days
        periods = next((n for limit, n in _PERIODS_PER_YEAR if days_diff <= limit), 1)
        logger.info(
            f"Inferred periods_per_year={periods} from date index "
            f"(avg days between observations: {days_diff})"
        )
        return periods
    except SystemExit:
        raise
    except Exception as e:
        _fail(logger, f"Failed to infer periods_per_year: {e}")


@main.command()
@compute_input_options("Suppress printing return data to stdout")
@click.option(
    "-a",
    "--append",
    is_flag=True,
    help="Include input price data in the output",
)
@click.option(
    "--simple",
    is_flag=True,
    help="Compute arithmetic (simple) returns",
)
@click.option(
    "--log",
    "log_returns",
    is_flag=True,
    help="Compute log returns",
)
@click.option(
    "--diff",
    is_flag=True,
    help="Compute differenced prices",
)
@click.option(
    "--cum-simple",
    is_flag=True,
    help="Compute cumulative simple returns",
)
@click.option(
    "--cum-log",
    is_flag=True,
    help="Compute cumulative log returns",
)
@click.option(
    "--annual-simple",
    is_flag=True,
    help="Compute annualized simple returns (infers annual multiplier from date index)",
)
@click.option(
    "--annual-log",
    is_flag=True,
    help="Compute annualized log returns (infers annual multiplier from date index)",
)
@click.option(
    "-l",
    "--lookback",
    type=int,
    default=1,
    help=(
        "Number of periods to lookback for computing multi-period returns "
        "(default: 1)"
    ),
)
@compute_output_options
@click.pass_context
def rc(
    ctx,
    verbose,
    quiet,
    input_file,
    append,
    simple,
    log_returns,
    diff,
    cum_simple,
    cum_log,
    annual_simple,
    annual_log,
    lookback,
    output_table,
    output_csv,
    output_json,
    summary,
    precision,
    output,
):
    """
    Compute returns from price data.

    Reads price data from a file and computes various types of returns
    including simple returns, log returns, differenced prices, cumulative returns,
    and annualized returns.
    """
    logger = _compute_logger(ctx, verbose)
    logger.info(f"Computing returns from {input_file}")
    console = output_format(ctx, output_table, output_csv, output_json)

    if not any(
        [simple, log_returns, diff, cum_simple, cum_log, annual_simple, annual_log]
    ):
        _fail(
            logger,
            "At least one return calculation option must be specified "
            "(--simple, --log, --diff, --cum-simple, --cum-log, "
            "--annual-simple, --annual-log)",
            logged="At least one return calculation option must be specified",
        )

    df = read_compute_input(input_file, logger)

    # The date column, whatever its case, becomes the sorted index.
    date_col = next((col for col in df.columns if str(col).lower() == "date"), None)
    if date_col is None:
        _fail(
            logger,
            "Input data must contain a 'date' column",
            logged="No date column found in input data",
        )
    try:
        df[date_col] = pd.to_datetime(df[date_col])
        df = df.set_index(date_col).sort_index()
        logger.debug(f"Set '{date_col}' as index and sorted by date")
    except Exception as e:
        _fail(logger, f"Failed to process date column: {e}")

    # Every numeric column is a price series.
    price_columns = df.select_dtypes(include=["number"]).columns.tolist()
    if not price_columns:
        _fail(
            logger,
            "Input data must contain at least one numeric price column",
            logged="No numeric price columns found in input data",
        )
    logger.info(f"Found price columns: {price_columns}")
    prices = df[price_columns]

    periods_per_year = None
    if annual_simple or annual_log:
        periods_per_year = _periods_per_year(prices.index, logger)

    def simple_():
        return simple_return(prices, periods=lookback)

    def log_():
        return log_return(prices, periods=lookback)

    # (asked, column suffix, what it is for the log, how it is computed), in
    # the order the columns are written.
    kinds = [
        (simple, "simple_ret", "simple returns", simple_),
        (log_returns, "log_ret", "log returns", log_),
        (
            diff,
            "diff",
            "price differences",
            lambda: price_difference(prices, periods=lookback),
        ),
        (
            cum_simple,
            "cum_simple",
            "cumulative simple returns",
            lambda: cumulative_simple_return(simple_()),
        ),
        (
            cum_log,
            "cum_log",
            "cumulative log returns",
            lambda: cumulative_log_return(log_()),
        ),
        (
            annual_simple,
            "annual_simple",
            "annualized simple returns",
            lambda: annualized_return(
                simple_(), periods_per_year=periods_per_year, return_type="simple"
            ),
        ),
        (
            annual_log,
            "annual_log",
            "annualized log returns",
            lambda: annualized_return(
                log_(), periods_per_year=periods_per_year, return_type="log"
            ),
        ),
    ]

    result_df = pd.DataFrame(index=prices.index)
    if append:
        for col in price_columns:
            result_df[col] = prices[col]
    try:
        for asked, suffix, what, compute in kinds:
            if not asked:
                continue
            values = compute()
            if lookback != 1:
                suffix = f"{suffix}_l{lookback}"
            for col in price_columns:
                result_df[f"{col}_{suffix}"] = values[col]
            annualised = (
                f", periods_per_year={periods_per_year}"
                if suffix.startswith("annual")
                else ""
            )
            logger.info(f"Computed {what} with lookback={lookback}{annualised}")
    except Exception as e:
        _fail(logger, f"Failed to compute returns: {e}")
    logger.info(f"Computed returns for {len(result_df)} records")

    emit_compute_frame(
        result_df.reset_index(),
        console=console,
        output=output,
        quiet=quiet,
        summary=summary,
        precision=precision,
        logger=logger,
        label="returns",
        input_file=input_file,
    )


@main.group()
@click.pass_context
def ti(ctx):
    """
    Technical indicators commands.

    Compute technical indicators like moving averages on financial data.
    Use 'duk ti <command> --help' for information on specific indicator commands.
    """
    pass


def _run_indicator(
    ctx,
    *,
    label,
    checks,
    short_warning,
    calculate,
    calculated,
    verbose,
    quiet,
    input_file,
    column,
    output_table,
    output_csv,
    output_json,
    summary,
    precision,
    output,
):
    """One indicator over one column of a price file, start to finish.

    ``checks`` are ``(failed, message)`` pairs refused in order before anything
    is read; ``short_warning(rows)`` is the warning a series too short to fill
    the window gets, or None; ``calculate(df, column)`` computes the frame and
    ``calculated(column)`` is the line logged when it has.
    """
    logger = _compute_logger(ctx, verbose)
    logger.info(f"Computing {label} from {input_file}")
    for failed, message in checks:
        if failed:
            _fail(logger, message)
    console = output_format(ctx, output_table, output_csv, output_json)

    df = read_compute_input(input_file, logger)
    column = resolve_numeric_column(df, column, logger)
    warning = short_warning(len(df))
    if warning:
        _warn(logger, warning)

    try:
        result_df = calculate(df, column)
        logger.info(calculated(column))
    except Exception as e:
        _fail(logger, f"Failed to calculate {label}: {e}")

    emit_compute_frame(
        result_df,
        console=console,
        output=output,
        quiet=quiet,
        summary=summary,
        precision=precision,
        logger=logger,
        label=label,
        input_file=input_file,
    )


def _window_indicator(label, calculate, *, extra_rows=0, short_note=""):
    """`ti sma`, `ti ema`, `ti rsi`: one column, one window.

    ``extra_rows`` is how many rows past the window the indicator needs before
    its first value (RSI: one, for the first price change), and ``short_note`` the
    sentence that says so in the warning, with ``{needed}`` for that many rows.
    """

    def command(
        ctx,
        verbose,
        quiet,
        input_file,
        column,
        window,
        output_table,
        output_csv,
        output_json,
        summary,
        precision,
        output,
    ):
        def short_warning(rows):
            if rows >= window + extra_rows:
                return None
            return (
                f"Input data has {rows} records, but window size is {window}. "
                f"{short_note.format(needed=window + extra_rows)}"
                f"{label} will be NaN for all records."
            )

        _run_indicator(
            ctx,
            label=label,
            checks=[(window <= 0, "Window must be greater than 0")],
            short_warning=short_warning,
            calculate=lambda df, col: calculate(df, column=col, window=window),
            calculated=lambda col: (
                f"Calculated {label} with window={window} on column '{col}'"
            ),
            verbose=verbose,
            quiet=quiet,
            input_file=input_file,
            column=column,
            output_table=output_table,
            output_csv=output_csv,
            output_json=output_json,
            summary=summary,
            precision=precision,
            output=output,
        )

    return command


def _window_command(name, label, calculate, doc, *, default_window=None, **kwargs):
    """Register ``duk ti <name>`` for a one-window indicator."""
    window_help = (
        f"Window size for {label} calculation (number of periods, default: "
        f"{default_window})"
        if default_window is not None
        else f"Window size for {label} calculation (number of periods)"
    )
    command = _window_indicator(label, calculate, **kwargs)
    command.__name__ = name
    command.__doc__ = doc
    window = (
        click.option(
            "-w", "--window", type=int, default=default_window, help=window_help
        )
        if default_window is not None
        else click.option("-w", "--window", type=int, required=True, help=window_help)
    )
    return ti.command(name=name)(
        compute_input_options("Suppress printing indicator data to stdout")(
            click.option(
                "-c",
                "--column",
                required=True,
                help=f"Column name to calculate {label} on (e.g., 'close', 'high', "
                "'low')",
            )(window(compute_output_options(click.pass_context(command))))
        )
    )


sma = _window_command(
    "sma",
    "SMA",
    calculate_sma,
    """
    Calculate Simple Moving Average (SMA) on input data.

    Computes the arithmetic mean of data points over a specified window period.
    The SMA is the average of the last N periods, where N is the window size.

    Example:
        duk ti sma --input prices.csv --column close --window 20 --output sma_result.csv
    """,
)

ema = _window_command(
    "ema",
    "EMA",
    calculate_ema,
    """
    Calculate Exponential Moving Average (EMA) on input data.

    Computes a weighted moving average that gives more weight to recent data points.
    The EMA is more responsive to recent price changes compared to SMA.

    Example:
        duk ti ema --input prices.csv --column close --window 20 --output ema_result.csv
    """,
)

rsi = _window_command(
    "rsi",
    "RSI",
    calculate_rsi,
    """
    Calculate Relative Strength Index (RSI) on input data.

    The RSI is a momentum oscillator that measures the speed and magnitude
    of recent price changes to evaluate overbought or oversold conditions.
    RSI values range from 0 to 100, with values above 70 typically indicating
    overbought conditions and values below 30 indicating oversold conditions.

    The RSI uses Wilder's smoothing method (exponential moving average) to
    calculate average gains and losses over the specified window period.

    Example:
        duk ti rsi --input prices.csv --column close --window 14 --output rsi_result.csv
    """,
    default_window=14,
    # RSI needs window+1 records (window periods + 1 for price difference).
    extra_rows=1,
    short_note="RSI requires at least {needed} records. ",
)


@ti.command()
@compute_input_options("Suppress printing indicator data to stdout")
@click.option(
    "-c",
    "--column",
    required=True,
    help="Column name to calculate MACD on (e.g., 'close', 'high', 'low')",
)
@click.option(
    "--fast-window",
    type=int,
    default=12,
    help="Fast EMA window size (number of periods, default: 12)",
)
@click.option(
    "--slow-window",
    type=int,
    default=26,
    help="Slow EMA window size (number of periods, default: 26)",
)
@click.option(
    "--signal-window",
    type=int,
    default=9,
    help="Signal line EMA window size (number of periods, default: 9)",
)
@compute_output_options
@click.pass_context
def macd(
    ctx,
    verbose,
    quiet,
    input_file,
    column,
    fast_window,
    slow_window,
    signal_window,
    output_table,
    output_csv,
    output_json,
    summary,
    precision,
    output,
):
    """
    Calculate Moving Average Convergence Divergence (MACD) on input data.

    The MACD is a trend-following momentum indicator that shows the relationship
    between two exponential moving averages (EMAs). It consists of:
    - MACD Line: Difference between fast EMA and slow EMA
    - Signal Line: EMA of the MACD line
    - Histogram: Difference between MACD line and signal line

    The MACD is commonly used to identify trend changes and momentum. When MACD
    crosses above the signal line, it's a bullish signal. When it crosses below,
    it's a bearish signal.

    Example:
        duk ti macd --input prices.csv --column close --output macd_result.csv
    """
    # MACD needs slow_window + signal_window records for full calculation.
    min_required = slow_window + signal_window

    def short_warning(rows):
        if rows >= min_required:
            return None
        return (
            f"Input data has {rows} records, but MACD with "
            f"slow_window={slow_window} and signal_window={signal_window} "
            f"requires at least {min_required} records. "
            f"MACD values will be NaN for early records."
        )

    _run_indicator(
        ctx,
        label="MACD",
        checks=[
            (fast_window <= 0, "Fast window must be greater than 0"),
            (slow_window <= 0, "Slow window must be greater than 0"),
            (signal_window <= 0, "Signal window must be greater than 0"),
            (fast_window >= slow_window, "Fast window must be less than slow window"),
        ],
        short_warning=short_warning,
        calculate=lambda df, col: calculate_macd(
            df,
            column=col,
            fast_window=fast_window,
            slow_window=slow_window,
            signal_window=signal_window,
        ),
        calculated=lambda col: (
            f"Calculated MACD with fast_window={fast_window}, "
            f"slow_window={slow_window}, signal_window={signal_window} "
            f"on column '{col}'"
        ),
        verbose=verbose,
        quiet=quiet,
        input_file=input_file,
        column=column,
        output_table=output_table,
        output_csv=output_csv,
        output_json=output_json,
        summary=summary,
        precision=precision,
        output=output,
    )


# `duk macro`: the economic indicators (fafnir ADR 0033 §6), in their own module.
from duk.macro_cli import macro as _macro_group  # noqa: E402

main.add_command(_macro_group)

# `duk tips`: inflation-protected Treasuries (fafnir ADR 0046), likewise.
from duk.tips_cli import tips as _tips_group  # noqa: E402

main.add_command(_tips_group)

# `duk fund`: a fund's splits (fafnir ADR 0047), likewise.
from duk.fund_cli import fund as _fund_group  # noqa: E402

main.add_command(_fund_group)


if __name__ == "__main__":
    main(obj={})
