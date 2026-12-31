"""
``fafnir`` -- administration CLI for the warehouse: migrations, seeding, ingestion,
adjustment, data-quality, and status. Read access for analysis is via ``duk`` (db mode).

Examples
--------
    fafnir db migrate
    fafnir db seed
    fafnir ingest securities --limit 500
    fafnir ingest prices --symbols AAPL,MSFT --from 2023-01-01
    fafnir source probe-fund VFIAX && fafnir track add VFIAX --note "core sleeve"
    fafnir ingest tracked
    fafnir ingest actions --symbols AAPL && fafnir adjust
    fafnir source probe-actions && fafnir ingest actions --mode auto
    fafnir adjust --changed
    fafnir db refresh-marts
    fafnir dq run
    fafnir dq list --detail --check gap --symbol AAPL
    fafnir dq resolve 12841 --note "exchange holiday, no bar expected"
    fafnir actions delete 820263 -m "pre-announced duplicate split" --dry-run
    fafnir prices delete --symbol MMSRX --non-session -m "weekend NAV echoes"
    fafnir status
"""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Optional

import click

from fafnir import __version__
from fafnir.config import get_config
from fafnir.db.connection import Database, DatabaseConnectionError
from fafnir.instruments import INSTRUMENT_KINDS, select_descope_candidates
from fafnir.logging_config import LogDirectoryError, setup_logging


def _parse_date(value: Optional[str]) -> Optional[dt.date]:
    if not value:
        return None
    return dt.datetime.strptime(value, "%Y-%m-%d").date()


def _os_user() -> str:
    """Best-effort identity for `resolved_by` when `--by` is not given.

    A wrong-but-plausible name is worse than none, so anything unresolvable
    becomes "unknown" rather than a guess.
    """
    import getpass

    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return "unknown"


def _excluded_instruments(cfg) -> tuple[str, ...]:
    """``[general] exclude_instruments``, with a misspelt kind as one line, not a
    traceback. The setting is read by the nightly load, so its error is the first
    thing an operator sees in the journal after a typo.
    """
    try:
        return tuple(cfg.excluded_instruments)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _split_symbols(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [s.strip().upper() for s in value.split(",") if s.strip()]


#: The exit status of a command stopped by a vendor outage: sysexits'
#: EX_TEMPFAIL. ``daily_update.sh`` retries the night's payload step on it, and on
#: nothing else, so a failure that waiting cannot fix fails the night at once.
EX_TEMPFAIL = 75


class VendorUnavailable(click.ClickException):
    """A command stopped because a vendor could not be reached or answered
    (:class:`fafnir.sources.base.TransientSourceError`): exits
    :data:`EX_TEMPFAIL`, so a caller can tell an outage from a fault."""

    exit_code = EX_TEMPFAIL


class _FafnirGroup(click.Group):
    """Turns a connection failure into one actionable line, once, for every
    subcommand.

    Every command in this CLI ends in ``with Database(cfg.dsn)``, so without this
    a misconfigured host greets the operator with a psycopg traceback through
    click -- ten frames whose only useful line is libpq's, and whose actual cause
    is a config value none of the frames mention. Wrapping the group's invoke
    covers all of them without a try/except in each.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except DatabaseConnectionError as exc:
            # connection.py can only guess the provenance from the environment.
            # Here the config object is in hand, so the line can name the actual
            # file -- which matters most under `-c`, where the guess is wrong.
            cfg = (ctx.obj or {}).get("config")
            if cfg is not None:
                exc.source = cfg.dsn_source
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_FafnirGroup)
@click.version_option(version=__version__, message="%(version)s")
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    help="Path to config file (default: ~/.fafnirrc)",
)
@click.pass_context
def main(ctx, config):
    """fafnir -- financial market data warehouse administration."""
    ctx.ensure_object(dict)
    cfg = get_config(config)
    ctx.obj["config"] = cfg
    # A logging misconfiguration must not reach the user as a traceback through
    # click and pathlib: this runs before every command, so it is the first thing
    # a fresh install hits, and the raw PermissionError names a relative path that
    # appears nowhere the operator has looked.
    try:
        ctx.obj["logger"] = setup_logging(log_level=cfg.log_level, log_dir=cfg.log_dir)
    except LogDirectoryError as exc:
        raise click.ClickException(str(exc)) from exc


# ---------------------------------------------------------------------------
# config group
# ---------------------------------------------------------------------------
@main.group("config")
def config_group():
    """Read the settings the night's scripts branch on."""


@config_group.command("get")
@click.argument("key")
@click.pass_context
def config_get(ctx, key):
    """Print one setting as fafnir reads it, rc file and defaults applied.

    \b
      fafnir config get primary_price_vendor   # fmp | sharadar
      fafnir config get fmp_secondary          # true | false

    KEY is one of primary_price_vendor, fmp_secondary, actions_mode, dq_engine,
    log_dir, sharadar_bulk_dir, factor_store_dir, factor_artifact_dir,
    forecast_store_dir, forecast_artifact_dir. Booleans
    print as true or false. A value that does
    not validate exits non-zero, so a script stops rather than guessing. Keys and
    passwords are never printed.
    """
    from fafnir.config import SCRIPT_KEYS

    if key not in SCRIPT_KEYS:
        raise click.ClickException(
            f"unknown key {key!r}: expected one of {', '.join(SCRIPT_KEYS)}"
        )
    try:
        value = getattr(ctx.obj["config"], key)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(str(value).lower() if isinstance(value, bool) else value)


# ---------------------------------------------------------------------------
# db group
# ---------------------------------------------------------------------------
@main.group()
def db():
    """Schema migrations, seeding, partitions, mart refresh."""


@db.command("migrate")
@click.option("--target", help="Apply up to this migration version (e.g. 0005)")
@click.pass_context
def db_migrate(ctx, target):
    """Apply pending up-migrations."""
    from fafnir.db import migrate as m

    applied = m.migrate(ctx.obj["config"].dsn, target=target)
    if applied:
        click.echo(f"Applied: {', '.join(applied)}")
    else:
        click.echo("Up to date.")


@db.command("rollback")
@click.option("--steps", default=1, show_default=True, help="Migrations to roll back")
@click.pass_context
def db_rollback(ctx, steps):
    """Roll back the most recently applied migration(s)."""
    from fafnir.db import migrate as m

    rolled = m.rollback(ctx.obj["config"].dsn, steps=steps)
    click.echo(f"Rolled back: {', '.join(rolled) or '(none)'}")


@db.command("status")
@click.pass_context
def db_status(ctx):
    """Show migration status."""
    from fafnir.db import migrate as m

    for version, name, state in m.status(ctx.obj["config"].dsn):
        click.echo(f"  {version}  {state:8s}  {name}")


@db.command("seed")
@click.pass_context
def db_seed(ctx):
    """Apply SQL seeds and generate the US trading calendar."""
    from fafnir.db import seed as s

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        result = s.seed(database, cfg.calendar_start_year, cfg.calendar_end_year)
    click.echo(
        f"Seeds: {result['sql_seeds']}; calendar rows: {result['calendar_rows']}"
    )


@db.command("ensure-partitions")
@click.option("--start-year", type=int)
@click.option("--end-year", type=int)
@click.pass_context
def db_ensure_partitions(ctx, start_year, end_year):
    """Create yearly price partitions for a year range."""
    from fafnir.db import maintenance

    cfg = ctx.obj["config"]
    start_year = start_year or cfg.calendar_start_year
    end_year = end_year or cfg.calendar_end_year
    with Database(cfg.dsn) as database:
        created = maintenance.ensure_partitions(database, start_year, end_year)
    click.echo(f"Created {created} partition(s).")


@db.command("ensure-horizon")
@click.option(
    "--through-year",
    type=int,
    help="Target horizon year (default: max(current year + horizon_extra_years, "
    "calendar_end_year)).",
)
@click.option(
    "--floor-year",
    type=int,
    help="Earliest year to guarantee a partition for (default: calendar_start_year).",
)
@click.pass_context
def db_ensure_horizon(ctx, through_year, floor_year):
    """Roll partitions + trading calendar forward to a future horizon.

    Run nightly (it is in scripts/daily_update.sh) so the warehouse always stays
    a couple of years ahead with no config edits.
    """
    from fafnir.db import maintenance

    cfg = ctx.obj["config"]
    if through_year is None:
        through_year = max(
            maintenance.current_horizon_year(cfg.horizon_extra_years),
            cfg.calendar_end_year,
        )
    floor_year = floor_year or cfg.calendar_start_year
    with Database(cfg.dsn) as database:
        created, cal_rows = maintenance.ensure_horizon(
            database, through_year=through_year, floor_year=floor_year
        )
    click.echo(
        f"Horizon ensured through {through_year}: "
        f"{created} partition(s), {cal_rows} calendar rows."
    )


@db.command("refresh-marts")
@click.pass_context
def db_refresh_marts(ctx):
    """Refresh derived materialized views.

    Each view in turn, CONCURRENTLY where it holds data (readers keep the old rows
    meanwhile), each committed on its own. A view that fails does not stop the
    others; the command then exits non-zero naming it.
    """
    from fafnir.db import maintenance

    with Database(ctx.obj["config"].dsn) as database:
        try:
            done = maintenance.refresh_marts(database)
        except maintenance.MartRefreshError as exc:
            raise click.ClickException(f"Refreshing marts failed: {exc}") from exc
    for view, mode in done:
        click.echo(f"  {view}: refreshed {mode}")
    click.echo("Marts refreshed.")


@db.command("price-span")
@click.option(
    "--repair",
    is_flag=True,
    help="Recompute the rows that differ from the bars (the triggers' own recompute).",
)
@click.pass_context
def db_price_span(ctx, repair):
    """Compare core.security_price_span with the bars; --repair rewrites what differs.

    The span (each security's first and last trade date, which
    mart.v_security_lifecycle reads) is kept by triggers on core.daily_price in the
    same transaction as every write (0072, #473). What they cannot see -- a TRUNCATE
    or DETACH of one partition -- leaves it behind the bars; this finds that. It
    reads every bar once: minutes on the host. The weekly reconcile runs it with
    --repair.

    \b
    Exit status:
      0  the span agrees with the bars (or was repaired)
      1  it differs, and --repair was not given
    """
    from fafnir.db import maintenance

    with Database(ctx.obj["config"].dsn) as database:
        drift = maintenance.price_span_drift(database)
        for row in drift[:20]:
            click.echo(
                f"  security {row['security_id']}: bars "
                f"{row['bars_first'] or '-'}..{row['bars_last'] or '-'}, span "
                f"{row['span_first'] or '-'}..{row['span_last'] or '-'}"
            )
        if len(drift) > 20:
            click.echo(f"  ... and {len(drift) - 20} more")
        if not drift:
            click.echo("Price span agrees with the bars.")
            return
        if not repair:
            click.echo(
                f"Price span differs from the bars for {len(drift)} security(ies)."
            )
            ctx.exit(1)
        n = maintenance.repair_price_span(database, [r["security_id"] for r in drift])
        left = maintenance.price_span_drift(database)
    if left:
        raise click.ClickException(
            f"Repaired {n} security(ies), but {len(left)} still differ: a write raced "
            "the repair; run it again."
        )
    click.echo(f"Price span repaired for {n} security(ies); it agrees with the bars.")


# ---------------------------------------------------------------------------
# ingest group
# ---------------------------------------------------------------------------
@main.group()
def ingest():
    """Load data from sources into the warehouse."""


def _fmp_client(cfg):
    from fafnir.sources.fmp import FMPClient

    key = cfg.fmp_key
    if not key:
        raise click.ClickException(
            "No FMP API key. Set FMP_API_KEY or [api].fmp_key in ~/.fafnirrc"
        )
    return FMPClient(key, rate_per_min=cfg.request_rate_per_min)


def _sharadar_client(cfg):
    from fafnir.config import SHARADAR_KEY_ENV_VAR
    from fafnir.sources.sharadar import SharadarClient

    key = cfg.sharadar_api_key
    if not key:
        hint = (
            " [api].sharadar_key in the rc file is duk's; fafnir reads the key from "
            "the environment only."
            if cfg.sharadar_key_in_rc
            else ""
        )
        raise click.ClickException(
            f"No Sharadar API key. Set {SHARADAR_KEY_ENV_VAR} (on a host, in "
            f"/etc/fafnir/fafnir.env).{hint}"
        )
    return SharadarClient(
        key, base_url=cfg.sharadar_base_url, rate_per_min=cfg.sharadar_rate_per_min
    )


_allow_secondary = click.option(
    "--allow-secondary",
    is_flag=True,
    help="Load as the secondary vendor when [general] primary_price_vendor is "
    '"sharadar": only what FMP still feeds (#111).',
)


def _refuse_fmp_after_cutover(cfg, allow_secondary: bool, command: str) -> None:
    """FMP's loaders write only as the primary vendor, or when told they are the
    secondary: a stray cron line must not resume FMP's night after the cutover."""
    try:
        primary = cfg.primary_price_vendor
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if primary == "sharadar" and not allow_secondary:
        raise click.ClickException(
            f"`fafnir {command}` is FMP's, and [general] primary_price_vendor is "
            '"sharadar": `fafnir ingest sharadar` runs the night. Pass '
            "--allow-secondary to load what FMP still feeds (daily_update.sh does "
            "when [general] fmp_secondary is true)."
        )


@ingest.command("securities")
@click.option("--universe", default=None, help="Universe id (default from config)")
@click.option("--no-etfs", is_flag=True, help="Exclude ETFs")
@click.option("--limit", type=int, help="Cap securities (useful for testing)")
@click.option(
    "--enrich/--no-enrich",
    default=False,
    help="Also fetch per-symbol profiles (sector/industry)",
)
@_allow_secondary
@click.pass_context
def ingest_securities(ctx, universe, no_etfs, limit, enrich, allow_secondary):
    """Load the security master from FMP bulk lists."""
    from fafnir.ingest import security_master

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest securities")
    fmp = _fmp_client(cfg)
    universe = universe or cfg.universe
    excluded = _excluded_instruments(cfg)
    with Database(cfg.dsn) as database:
        result = security_master.load_securities(
            database,
            fmp,
            universe=universe,
            include_etfs=not no_etfs,
            limit=limit,
            excluded_kinds=excluded,
        )
        if enrich:
            syms = [
                r["primary_symbol"]
                for r in database.fetchall(
                    # Listed rows only. upsert_security arbitrates on the partial
                    # index over `delisted_date IS NULL`, so enriching a delisted
                    # ticker cannot update it -- it inserts a SECOND security_id
                    # for a company already held, with none of its price history.
                    "SELECT primary_symbol FROM core.security"
                    " WHERE delisted_date IS NULL ORDER BY security_id"
                    + (f" LIMIT {int(limit)}" if limit else "")
                )
            ]
            security_master.enrich_profiles(database, fmp, syms)
    click.echo(
        f"Loaded {result.total} securities ({len(result.new_symbols)} new). "
        f"FMP requests: {fmp.request_count}, bytes: {fmp.bytes_downloaded}"
    )
    if result.skipped_out_of_scope:
        click.echo(
            f"Skipped {len(result.skipped_out_of_scope)} out-of-scope instruments "
            f"({'/'.join(excluded)}); see [general] exclude_instruments."
        )
    if result.new_symbols:
        shown = ", ".join(result.new_symbols[:25])
        more = (
            ""
            if len(result.new_symbols) <= 25
            else f", +{len(result.new_symbols) - 25} more"
        )
        click.echo(f"New to the universe: {shown}{more}")
        click.echo(
            "Their price history loads on the next `fafnir ingest prices` "
            "(no watermark yet, so the first pull starts at "
            f"{cfg.calendar_start_year}-01-01)."
        )


@ingest.command("tracked")
@_allow_secondary
@click.pass_context
def ingest_tracked(ctx, allow_secondary):
    """Load the declared universe (ref.tracked_symbol) into the security master.

    The screener cannot reach a mutual fund -- it has no listing venue -- so this is
    how a declared symbol becomes a security_id. Run it AFTER `ingest securities`:
    both write on the same conflict key, and running second is what makes the
    declared asset_type and venue the ones that stand.
    """
    from fafnir.ingest import tracked

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest tracked")
    fmp = _fmp_client(cfg)
    with Database(cfg.dsn) as database:
        result = tracked.load_tracked(database, fmp)
    click.echo(
        f"Loaded {result.total} declared securities ({len(result.minted)} newly "
        f"minted). FMP bytes: {fmp.bytes_downloaded}"
    )
    if result.minted:
        click.echo(f"New to the master: {', '.join(result.minted)}")
        click.echo(
            "Their price history loads on the next `fafnir ingest prices` "
            "(no watermark yet, so the first pull starts at "
            f"{cfg.calendar_start_year}-01-01)."
        )
    for old, new in result.renamed:
        click.echo(f"Followed a rename: {old} -> {new} (declaration updated).")
    if result.missing:
        click.echo(
            f"Unknown to FMP: {', '.join(result.missing)} -- check the ticker; "
            "flagged in the DQ queue as tracked_symbol_unknown_to_source."
        )
    for symbol, sid in result.delisted:
        click.echo(
            f"Not minted: {symbol} is security {sid}, which is delisted. If it "
            f"relisted, `fafnir security venue-transfer {sid}`; if not, `fafnir "
            f"track rm {symbol}`. Flagged as tracked_symbol_delisted."
        )


@ingest.command("prices")
@click.option("--symbols", help="Comma-separated symbols (default: all securities)")
@click.option("--from", "from_date", help="Start date YYYY-MM-DD (else incremental)")
@click.option("--to", "to_date", help="End date YYYY-MM-DD")
@click.option(
    "--include-inactive",
    is_flag=True,
    help="Also load delisted securities (use for backfills -- omitting it is "
    "what makes a history survivorship-biased)",
)
@_allow_secondary
@click.pass_context
def ingest_prices(ctx, symbols, from_date, to_date, include_inactive, allow_secondary):
    """Load daily OHLCV (incremental by default).

    The incremental load never overwrites a stored bar by more than [prices]
    restatement_max_ratio (close) or restatement_max_volume_ratio (volume): it
    keeps the stored bar and flags price_restatement_conflict. With --from it is an
    explicit re-fetch: it overwrites, prints every bar it restated beyond those
    ratios, and resolves the conflicts on the dates it covered. Volumes at or below
    restatement_min_volume (100) on both sides are a round lot's rounding: never a
    conflict, and the stored volume is kept.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import daily_price

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest prices")
    try:
        guard = daily_price.RestatementGuard(
            max_ratio=cfg.restatement_max_ratio,
            max_volume_ratio=cfg.restatement_max_volume_ratio,
            min_volume=cfg.restatement_min_volume,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    restated: list = []
    fmp = _fmp_client(cfg)
    with Database(cfg.dsn) as database:
        # The nightly run wants the trading names only -- a delisted security will
        # never have another bar, so re-polling it burns requests forever. Trading
        # is not the vendor's isActivelyTrading alone: a listed security with a bar
        # in the last 30 days stays in (repo.nightly_universe, ADR 0014). A
        # historical backfill wants everything, or the resulting history only
        # contains companies that happened to survive to today.
        # Only securities FMP feeds (repo.fmp_price_universe, ADR 0015): an
        # operator-minted one or one another vendor minted carries a ticker FMP
        # serves for a different issuer, and pulling it would fetch that history.
        syms = _split_symbols(symbols) or repo.fmp_price_universe(
            database, include_inactive=include_inactive
        )
        n = daily_price.load_prices(
            database,
            fmp,
            syms,
            start_date=_parse_date(from_date),
            end_date=_parse_date(to_date),
            overlap_days=cfg.overlap_days,
            # A symbol with no watermark is new to the warehouse and gets its whole
            # history, not FMP's default ~5-year window.
            backfill_start=dt.date(cfg.calendar_start_year, 1, 1),
            guard=guard,
            restated=restated,
        )
    click.echo(
        f"Loaded {n} price rows for {len(syms)} symbols. "
        f"FMP bytes: {fmp.bytes_downloaded}"
    )
    if restated:
        _echo_restated(restated, guard)


def _echo_restated(restated, guard, *, limit: int = 50) -> None:
    """The bars an explicit re-fetch restated beyond the guard: the operator reads
    this to see that the re-fetch put right what it was meant to -- and nothing
    else (ZBAO's re-fetch restored its prices and returned volume x50)."""
    click.echo(
        f"Restated {_plural(len(restated), 'stored bar')} by more than "
        f"x{guard.max_ratio:g} (close) or x{guard.max_volume_ratio:g} (volume):"
    )

    def change(pair) -> str:
        old, new = pair
        try:
            ratio = float(new) / float(old)
        except (TypeError, ValueError, ZeroDivisionError):
            return f"{old} -> {new}"
        return f"{old} -> {new} (x{ratio:.3g})"

    _echo_table(
        ["SYMBOL", "DATE", "CLOSE", "VOLUME"],
        [
            [r["symbol"], r["date"], change(r["close"]), change(r["volume"])]
            for r in restated[:limit]
        ],
    )
    if len(restated) > limit:
        click.echo(f"... and {len(restated) - limit} more (the run's params.restated).")


@ingest.command("symbol-changes")
@click.option(
    "--full",
    is_flag=True,
    help="Sweep the entire rename feed instead of only its recent tail",
)
@_allow_secondary
@click.pass_context
def ingest_symbol_changes(ctx, full, allow_secondary):
    """Apply ticker renames to the securities that already hold the history.

    Run this BEFORE `ingest securities`: to the screener a renamed ticker looks
    like a new listing, and minting it as one forks the company's identity.
    """
    from fafnir.ingest import symbol_changes

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest symbol-changes")
    fmp = _fmp_client(cfg)
    with Database(cfg.dsn) as database:
        counts = symbol_changes.load_symbol_changes(
            database, fmp, max_pages=500 if full else 5
        )
    click.echo(
        f"Applied {counts['applied']} renames "
        f"({counts['folded']} duplicate stubs folded), "
        f"{counts['conflict']} conflicts, {counts['skipped']} already applied, "
        f"{counts['unknown']} not in the master. FMP bytes: {fmp.bytes_downloaded}"
    )
    if counts["conflict"]:
        click.echo(
            "Conflicts need a human: the new ticker already belongs to another "
            "listed security with its own history. See `fafnir status`."
        )


@ingest.command("delisted")
@click.option(
    "--full",
    is_flag=True,
    help="Sweep the entire delisted feed instead of only its recent tail",
)
@_allow_secondary
@click.pass_context
def ingest_delisted(ctx, full, allow_secondary):
    """Mark securities that have stopped trading (survivorship-bias guard)."""
    from fafnir.ingest import delisted

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest delisted")
    fmp = _fmp_client(cfg)
    with Database(cfg.dsn) as database:
        marked, seen = delisted.load_delisted(
            database, fmp, max_pages=500 if full else 5
        )
    click.echo(
        f"Marked {marked} newly delisted securities ({seen} feed rows on our venues). "
        f"FMP bytes: {fmp.bytes_downloaded}"
    )


@ingest.command("sharadar-prices")
@click.option(
    "--backfill",
    is_flag=True,
    help="The securities Sharadar feeds: those it minted whole, the rest from the "
    "link's start.",
)
@click.option(
    "--gap-fill",
    is_flag=True,
    help="Fill-only for the FMP securities linked to Sharadar that it does not feed: "
    "dates FMP never served.",
)
@click.option(
    "--nightly",
    is_flag=True,
    help="The delta files since the last nightly, for the securities Sharadar feeds.",
)
@click.option(
    "--as-if-fed",
    is_flag=True,
    help="With --nightly --dry-run: also compare the FMP securities linked to "
    "Sharadar with the bars they hold.",
)
@click.option("--symbols", help="Comma-separated tickers: only these securities.")
@click.option(
    "--security-id",
    "security_ids",
    type=int,
    multiple=True,
    help="Only this security, by id. Repeatable; adds to --symbols. For a ticker "
    "two securities share, which --symbols resolves to today's holder.",
)
@click.option("--dry-run", is_flag=True, help="Read and print counts; write nothing.")
@click.option(
    "--no-adjust",
    is_flag=True,
    help="Do not recompute the factors of the securities that gained bars.",
)
@click.pass_context
def ingest_sharadar_prices(
    ctx,
    backfill,
    gap_fill,
    nightly,
    as_if_fed,
    symbols,
    security_ids,
    dry_run,
    no_adjust,
):
    """Load Sharadar's daily bars into core.daily_price, raw recovered (#75, #98).

    \b
      fafnir ingest sharadar-prices --backfill --dry-run
      fafnir ingest sharadar-prices --backfill --gap-fill
      fafnir ingest sharadar-prices --nightly --dry-run --as-if-fed
      fafnir ingest sharadar-prices --backfill --security-id 951864 --dry-run

    Reads the ledger's current stocks and funds files under [sharadar] bulk_dir.
    --backfill loads the securities Sharadar feeds: the whole history of the dead
    issuers it minted, and for the FMP securities the cutover fed it, the dates
    they do not hold from the link's start (before it, the row may hold another
    issuer's era). --gap-fill adds the same for an FMP security linked to Sharadar
    that it does not feed (since the cutover, one a rollback gave back to FMP).
    Neither reads a date the security holds. Raw prices are
    recovered from closeunadj with the ACTIONS split product (the vendor's ratio
    where they disagree, flagged sharadar_split_ratio_mismatch). Non-session and
    operator-edited dates are set aside, and bad bars quarantined, as for FMP.
    Written as source sharadar under precedence, never as a correction. One
    ops.ingestion_run (sharadar/prices), its progress written every minute;
    factors recomputed for the securities that gained bars and hold actions.

    The files are grouped by ticker on disk first, a dry run included: allow
    about four times the zip's size free under bulk_dir (about 4 GB for SEP).

    --nightly reads instead the delta files `source sharadar-delta` recorded since
    the last nightly run (sharadar/prices:nightly), for the securities Sharadar
    feeds: new dates written, its own bars rewritten where the vendor revised them,
    other vendors' bars left alone. --as-if-fed adds the linked FMP securities to a
    dry run and reports, per trade date, the bars that agree or differ with FMP's,
    the ones FMP lacks (new) and the ones only FMP holds.
    """
    from fafnir.ingest import sharadar_prices as sp

    if nightly and (backfill or gap_fill):
        raise click.ClickException(
            "--nightly runs alone: not with --backfill/--gap-fill."
        )
    if not (backfill or gap_fill or nightly):
        raise click.ClickException("Give --backfill, --gap-fill or both, or --nightly.")
    if as_if_fed and not (nightly and dry_run):
        raise click.ClickException("--as-if-fed goes with --nightly --dry-run.")
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        ids = _sharadar_targets(database, symbols, security_ids)
        try:
            if nightly:
                result = sp.nightly(
                    database,
                    cfg.sharadar_bulk_dir,
                    security_ids=ids,
                    dry_run=dry_run,
                    as_if_fed=as_if_fed,
                    adjust=not no_adjust,
                )
            else:
                result = sp.load(
                    database,
                    cfg.sharadar_bulk_dir,
                    backfill=backfill,
                    gap_fill=gap_fill,
                    security_ids=ids,
                    dry_run=dry_run,
                    adjust=not no_adjust,
                )
        except (sp.PricesError, FileNotFoundError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    _echo_sharadar_prices(result)


def _sharadar_targets(database, symbols, security_ids):
    """The securities a Sharadar ingest is limited to, or None for all of them.

    --symbols resolves each ticker to the security holding it today, so a ticker
    two securities share (an old issuer split off a reused ticker) names only the
    current one; --security-id names the other. Both together are one list. An id
    that names no security is refused, like an unknown ticker."""
    from fafnir.db import repository as repo

    if not symbols and not security_ids:
        return None
    ids, missing = [], []
    for sym in _split_symbols(symbols):
        sid = repo.resolve_security_id(database, sym)
        (ids.append(sid) if sid is not None else missing.append(sym))
    for sid in security_ids:
        found = database.fetchval(
            "SELECT 1 FROM core.security WHERE security_id = %s", (sid,)
        )
        (ids.append(sid) if found is not None else missing.append(f"security_id {sid}"))
    if missing:
        raise click.ClickException(f"No security for: {', '.join(missing)}")
    return list(dict.fromkeys(ids))


def _echo_sharadar_prices(result) -> None:
    from fafnir.ingest import sharadar_prices as sp

    dry_run = result.dry_run
    head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
    if isinstance(result, sp.NightlyResult):
        files = ", ".join(
            f"{table} {len(ids)} file(s)" for table, ids in result.files.items()
        )
        head += f" Deltas: {files}."
        if result.as_if_fed:
            head += f" {result.as_if_fed} linked securities compared as if fed."
    click.echo(
        f"{head} {result.securities} securities in scope; {result.read} rows read; "
        f"{result.counts['to_write']} bars to write"
        + ("" if dry_run else f"; {result.written} written")
    )
    for reason, n in sorted(result.counts.items()):
        if n and reason != "to_write":
            click.echo(f"  {reason:<44} {n}")
    if result.mismatched_securities:
        click.echo(
            f"  {result.mismatched_securities} securities whose closeunadj/close "
            "disagrees with ACTIONS somewhere (sharadar_split_ratio_mismatch)"
        )
    by_date = getattr(result, "by_date", None)
    if by_date:
        click.echo("  by trade date:")
        for day, counts in sorted(by_date.items()):
            line = ", ".join(f"{k} {n:,}" for k, n in sorted(counts.items()))
            click.echo(f"    {day:<10}  {line}")
    if not dry_run and result.changed_security_ids:
        click.echo(f"  factors recomputed for {result.adjusted} securities")


@ingest.command("fundamentals")
@click.option(
    "--backfill",
    is_flag=True,
    help="The ledger's current SF1 full file; without it, the nightly's deltas.",
)
@click.option(
    "--symbols", help="Comma-separated tickers: only these securities' statements."
)
@click.option(
    "--period",
    type=click.Choice(["annual", "quarter", "both"]),
    default="both",
    show_default=True,
)
@click.option("--limit", type=int, help="Only the first N vendor keys in scope.")
@click.option(
    "--redated",
    is_flag=True,
    help="Retire the periods SF1 re-dated that earlier loads kept twice; reads no "
    "file.",
)
@click.option(
    "--zero-shares",
    is_flag=True,
    help="Restore the share counts loads before #491 stored as 0 under a deep "
    "reverse split; reads the ACTIONS file only.",
)
@click.option(
    "--restore-shares",
    is_flag=True,
    help="Put back the share counts a vendor correction replaced, from the rows "
    "--from-run wrote (--symbols and --fiscal-date); reads no file.",
)
@click.option(
    "--fiscal-date",
    "fiscal_dates",
    multiple=True,
    metavar="YYYY-MM-DD",
    help="A period end to restore (--restore-shares; repeatable).",
)
@click.option(
    "--from-run",
    type=int,
    help="The ingestion run whose rows hold the counts (--restore-shares).",
)
@click.option(
    "--column",
    "share_columns",
    multiple=True,
    type=click.Choice(
        [
            "shares_outstanding",
            "weighted_average_shares",
            "weighted_average_shares_diluted",
        ]
    ),
    help="Only this share count (--restore-shares; repeatable; default all three).",
)
@click.option("--note", help="The evidence: the filing the count is from.")
@click.option(
    "--allow-share-corrections",
    is_flag=True,
    help="Write SF1's share corrections the loader holds (5x or more), for "
    "--symbols only.",
)
@click.option("--dry-run", is_flag=True, help="Read and print counts; write nothing.")
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip the confirmation (--zero-shares, --restore-shares).",
)
@click.pass_context
def ingest_fundamentals(
    ctx,
    backfill,
    symbols,
    period,
    limit,
    redated,
    zero_shares,
    restore_shares,
    fiscal_dates,
    from_run,
    share_columns,
    note,
    allow_share_corrections,
    dry_run,
    yes,
):
    """Load SF1's statements into the three statement tables (#90; ADR 0018).

    \b
      fafnir ingest fundamentals --backfill --dry-run
      fafnir ingest fundamentals --backfill --symbols AAPL,MSFT
      fafnir ingest fundamentals

    Reads the ledger's SF1 files under [sharadar] bulk_dir: with --backfill the
    current full file, grouped by ticker on disk first (allow about four times the
    zip's size free); without it, the SF1 delta files recorded since the last
    nightly run (sharadar/fundamentals:nightly). Every security with a Sharadar
    link, dead issuers included, through its permaticker.

    First-reported rows (ARQ, ARY) are version 1, known from their filing date;
    a restated row (MRQ, MRY) that differs is a new version, known from today. A
    first-reported row SF1 changed is a vendor correction: the row is replaced and
    keeps its knowledge interval. Share counts are stored in the share terms of
    each version's knowledge date, so a later split writes nothing; a re-run writes
    nothing either. Bad rows are quarantined (fundamentals_* flags) and the rest
    load. One ops.ingestion_run, committed per vendor key.

    SF1 sometimes re-dates a period (a 52/53-week year end moved by days, the
    filing unchanged): the loader moves the period's versions to the new date.
    Loads before it kept both dates; --redated retires the older, from the
    database alone (with --symbols, for those securities), and flags each as a
    vendor correction.

    \b
      fafnir ingest fundamentals --redated --dry-run

    SF1's counts are whole shares in today's terms, so under a deep reverse split
    a period's count can round to 0; the loader keeps the count it holds, or stores
    NULL on a first load (#491). Loads before it stored the 0: --zero-shares
    restores each from the row a vendor correction replaced, else from the
    previous version, else sets NULL (not recoverable), and prints every count.

    \b
      fafnir ingest fundamentals --zero-shares --dry-run
      fafnir ingest fundamentals --zero-shares --yes

    A vendor correction that moves a held share count 5x or more either way is
    held: the count stays, the row's other values are corrected, and a
    fundamentals_share_correction_held flag names it. Where SF1's count is the
    right one, --allow-share-corrections with --symbols writes it. Where a
    correction the loader wrote before the hold (#515) replaced a right count,
    --restore-shares puts back the count of the row it replaced, from the run that
    wrote that row, and prints every count; --note cites the filing.

    \b
      fafnir ingest fundamentals --restore-shares --symbols TWX \\
          --fiscal-date 2003-12-31 --from-run 491 --column shares_outstanding \\
          --note "10-K cover ..." --dry-run

    A run for some securities, periods or keys leaves the delta files pending for
    the rest. A security linked after the backfill gets its history from
    --backfill --symbols. Until a backfill has loaded the statements, the nightly
    says so and does nothing: daily_update.sh runs it every night (#106).
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import fundamentals as fu
    from fafnir.sources.sharadar_files import SharadarFileError

    if limit is not None and limit < 1:
        raise click.ClickException("--limit is a positive number of keys.")
    if redated and zero_shares:
        raise click.ClickException("--redated and --zero-shares are separate runs.")
    if redated and (backfill or limit is not None or period != "both"):
        raise click.ClickException(
            "--redated reads no file: it takes --symbols and --dry-run only."
        )
    if zero_shares and (backfill or limit is not None or period != "both"):
        raise click.ClickException(
            "--zero-shares reads no SF1 file: it takes --symbols, --dry-run and "
            "--yes only."
        )
    if restore_shares and (redated or zero_shares):
        raise click.ClickException("--restore-shares is a separate run.")
    if restore_shares and (backfill or limit is not None or period != "both"):
        raise click.ClickException(
            "--restore-shares reads no file: it takes --symbols, --fiscal-date, "
            "--from-run, --note, --dry-run and --yes only."
        )
    if restore_shares and not (symbols and fiscal_dates and from_run):
        raise click.ClickException(
            "--restore-shares needs --symbols, --fiscal-date and --from-run."
        )
    if restore_shares and not dry_run and not (note and note.strip()):
        raise click.ClickException("--restore-shares needs --note: the evidence.")
    if (fiscal_dates or from_run is not None or share_columns) and not restore_shares:
        raise click.ClickException(
            "--fiscal-date, --from-run and --column are for --restore-shares."
        )
    if note is not None and not restore_shares:
        raise click.ClickException("--note is for --restore-shares.")
    if allow_share_corrections and not symbols:
        raise click.ClickException("--allow-share-corrections needs --symbols.")
    if allow_share_corrections and (redated or zero_shares or restore_shares):
        raise click.ClickException("--allow-share-corrections is for a load.")
    if yes and not (zero_shares or restore_shares):
        raise click.ClickException("--yes is for --zero-shares and --restore-shares.")
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        ids = None
        if symbols:
            ids, missing = [], []
            for sym in _split_symbols(symbols):
                sid = repo.resolve_security_id(database, sym)
                (ids.append(sid) if sid is not None else missing.append(sym))
            if missing:
                raise click.ClickException(f"No security for: {', '.join(missing)}")
        if redated:
            _echo_redated(
                fu.retire_redated(database, security_ids=ids, dry_run=dry_run)
            )
            return
        if restore_shares:
            days = [_parse_date(d) for d in fiscal_dates]
            kw = dict(
                security_ids=ids,
                fiscal_dates=days,
                from_run=from_run,
                columns=list(share_columns) or None,
                note=note or "dry run",
            )
            plan = fu.restore_replaced_shares(database, dry_run=True, **kw)
            if dry_run or not plan.restores:
                _echo_restore_shares(plan)
                return
            _echo_restore_shares(plan, heading=False)
            if not yes:
                click.confirm(
                    f"Restore {len(plan.restores)} share counts in {plan.rows} rows?",
                    abort=True,
                )
            try:
                done = fu.restore_replaced_shares(database, **kw)
            except fu.FundamentalsError as exc:
                raise click.ClickException(str(exc)) from exc
            _echo_restore_shares(done, rows=False)
            return
        if zero_shares:
            bulk = cfg.sharadar_bulk_dir
            try:
                plan = fu.restore_zero_shares(
                    database, bulk, security_ids=ids, dry_run=True
                )
                if dry_run or not plan.repairs:
                    _echo_zero_shares(plan)
                    return
                _echo_zero_shares(plan, heading=False)
                if not yes:
                    click.confirm(
                        f"Restore {len(plan.repairs)} share counts in {plan.rows} "
                        f"rows of {plan.securities} securities?",
                        abort=True,
                    )
                done = fu.restore_zero_shares(database, bulk, security_ids=ids)
            except (SharadarFileError, FileNotFoundError) as exc:
                raise click.ClickException(str(exc)) from exc
            _echo_zero_shares(done, rows=False)
            return
        try:
            result = fu.load(
                database,
                cfg.sharadar_bulk_dir,
                backfill=backfill,
                security_ids=ids,
                period=period,
                limit=limit,
                dry_run=dry_run,
                allow_share_corrections=allow_share_corrections,
            )
        except (fu.FundamentalsError, SharadarFileError, FileNotFoundError) as exc:
            raise click.ClickException(str(exc)) from exc
    _echo_fundamentals(result)


def _echo_redated(result) -> None:
    n = len(result.retired)
    head = (
        f"Dry run: {n} re-dated periods would be retired"
        if result.dry_run
        else (
            f"Run {result.run_id}: {n} re-dated periods retired"
            if result.run_id is not None
            else "No re-dated periods to retire"
        )
    )
    click.echo(f"{head}, on {result.securities} securities.")
    for table, sid, period_type, old, new in result.retired:
        click.echo(f"  {table:<26} {sid:>8} {period_type:<8} {old} -> {new}")
    if result.ambiguous:
        click.echo(f"  left alone, matched to more than one period: {result.ambiguous}")


def _echo_zero_shares(result, *, heading: bool = True, rows: bool = True) -> None:
    from collections import Counter

    n = len(result.repairs)
    where = f"in {result.rows} rows of {result.securities} securities"
    if result.dry_run and heading:
        click.echo(f"Dry run: {n} share counts stored as 0 would be restored, {where}.")
    elif result.dry_run:
        click.echo(f"{n} share counts stored as 0 to restore, {where}:")
    elif result.run_id is not None:
        click.echo(f"Run {result.run_id}: {n} share counts restored, {where}.")
    else:
        click.echo("No share counts stored as 0 to restore.")
    by = Counter(r.source for r in result.repairs)
    if by:
        click.echo("  " + ", ".join(f"{k} {v}" for k, v in sorted(by.items())))
    for reason, k in sorted(result.left.items()):
        click.echo(f"  left as 0, {reason}: {k}")
    if not rows:
        return
    for r in result.repairs:
        value = "NULL" if r.value is None else f"{r.value}"
        click.echo(
            f"  {r.table:<22} {r.security_id:>8} {r.period_type:<7} {r.fiscal_date} "
            f"v{r.version_no} known {r.known_from} {r.column:<32} 0 -> {value} "
            f"({r.source})"
        )


def _echo_restore_shares(result, *, heading: bool = True, rows: bool = True) -> None:
    n = len(result.restores)
    where = f"in {result.rows} rows"
    if result.dry_run and heading:
        click.echo(f"Dry run: {n} replaced share counts would be restored, {where}.")
    elif result.dry_run:
        click.echo(f"{n} replaced share counts to restore, {where}:")
    elif result.run_id is not None:
        click.echo(f"Run {result.run_id}: {n} share counts restored, {where}.")
    else:
        click.echo("No replaced share counts to restore.")
    for reason, k in sorted(result.left.items()):
        click.echo(f"  left as they are, {reason}: {k}")
    if not rows:
        return
    for r in result.restores:
        old = "NULL" if r.old is None else f"{r.old}"
        new = "NULL" if r.value is None else f"{r.value}"
        click.echo(
            f"  {r.table:<22} {r.security_id:>8} {r.period_type:<7} {r.fiscal_date} "
            f"v{r.version_no} known {r.known_from} {r.column:<32} {old} -> {new}"
        )


def _echo_fundamentals(result) -> None:
    if result.waiting:
        click.echo(
            "No fundamentals backfill yet: the nightly waits for "
            "`fafnir ingest fundamentals --backfill` (doc/backfill.md). Nothing read; "
            "the SF1 deltas stay pending."
        )
        return
    head = "Dry run: nothing written." if result.dry_run else f"Run {result.run_id}."
    files = ", ".join(str(f) for f in result.files) or "none"
    source = "SF1 file" if result.backfill else "SF1 delta file(s)"
    click.echo(
        f"{head} {source}: {files}. {result.keys} vendor keys in scope; "
        f"{result.read} rows read; "
        + (
            f"{result.securities} securities would change"
            if result.dry_run
            else f"{result.written} rows written to {result.securities} securities"
        )
    )
    for reason, n in sorted(result.counts.items()):
        if n:
            click.echo(f"  {reason:<44} {n}")
    if result.by_decade:
        click.echo("  versions by period decade and knowledge source:")
        for decade, counts in sorted(result.by_decade.items()):
            line = ", ".join(f"{k} {n:,}" for k, n in sorted(counts.items()))
            click.echo(f"    {decade:<6} {line}")
    if result.unmapped:
        click.echo(
            "  SF1 columns with no mapping, kept in extra: "
            + ", ".join(sorted(result.unmapped))
        )


@ingest.command("sharadar-actions")
@click.option(
    "--backfill",
    is_flag=True,
    help="Every split and dividend of the securities Sharadar feeds (minted).",
)
@click.option(
    "--gap-fill",
    is_flag=True,
    help="Fill-only for the FMP securities linked to Sharadar.",
)
@click.option(
    "--prune-outside-span",
    is_flag=True,
    help="Remove the Sharadar actions dated on or before a link's start, on "
    "securities another vendor minted. Runs alone.",
)
@click.option("--symbols", help="Comma-separated tickers: only these securities.")
@click.option(
    "--security-id",
    "security_ids",
    type=int,
    multiple=True,
    help="Only this security, by id. Repeatable; adds to --symbols. For a ticker "
    "two securities share, which --symbols resolves to today's holder.",
)
@click.option("--dry-run", is_flag=True, help="Plan and print counts; write nothing.")
@click.option(
    "--no-adjust",
    is_flag=True,
    help="Do not recompute the factors of the securities it changed.",
)
@click.option(
    "--by",
    "created_by",
    help="With --prune-outside-span: who, on the overrides and the closed flags "
    "[default: the OS user]",
)
@click.pass_context
def ingest_sharadar_actions(
    ctx,
    backfill,
    gap_fill,
    prune_outside_span,
    symbols,
    security_ids,
    dry_run,
    no_adjust,
    created_by,
):
    """Load Sharadar's splits and dividends into core.corporate_action (#73).

    \b
      fafnir ingest sharadar-actions --backfill --dry-run
      fafnir ingest sharadar-actions --backfill --gap-fill
      fafnir ingest sharadar-actions --prune-outside-span --dry-run
      fafnir ingest sharadar-actions --backfill --security-id 951864 --dry-run

    Reads the ledger's current ACTIONS file under [sharadar] bulk_dir. --backfill
    loads every split and dividend of the securities Sharadar feeds (the minted
    dead issuers); --gap-fill adds, fill-only, what an FMP security linked to
    Sharadar lacks, up to its last bar. A security another vendor minted takes only
    the actions dated after its link's start, fed or not, and never one within 7
    days of an action of the same type another source holds. Written as source
    sharadar under precedence, never as a correction; a future ex-date is never
    stored. One ops.ingestion_run (sharadar/actions); the factors of the securities
    it changed are recomputed, for those with bars.

    --prune-outside-span removes the Sharadar actions such a security holds on or
    before its link's start, written before that rule held. Each is deleted through
    the override path, reason cleanup (kept in ops.operator_override, no label);
    the dividend_no_prior_close, dividend_exceeds_price and
    dividend_split_basis_suspect flags of a removed dividend are closed with it.
    One ops.ingestion_run (sharadar/actions:prune).
    """
    from fafnir.ingest import sharadar_actions as sa

    if prune_outside_span and (backfill or gap_fill):
        raise click.ClickException("--prune-outside-span runs alone.")
    if not (backfill or gap_fill or prune_outside_span):
        raise click.ClickException(
            "Give --backfill, --gap-fill or both, or --prune-outside-span."
        )
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        ids = _sharadar_targets(database, symbols, security_ids)
        if prune_outside_span:
            pruned = sa.prune_outside_span(
                database,
                created_by=created_by or _os_user(),
                security_ids=ids,
                dry_run=dry_run,
                adjust=not no_adjust,
            )
            _echo_sharadar_prune(pruned)
            return
        try:
            result = sa.load(
                database,
                cfg.sharadar_bulk_dir,
                backfill=backfill,
                gap_fill=gap_fill,
                security_ids=ids,
                dry_run=dry_run,
                adjust=not no_adjust,
            )
        except (sa.ActionsError, FileNotFoundError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    _echo_sharadar_actions(result)


def _echo_sharadar_prune(result) -> None:
    c = result.counts
    securities = len({r["security_id"] for r in result.rows})
    head = "Dry run: nothing changed." if result.dry_run else f"Run {result.run_id}."
    click.echo(
        f"{head} {len(result.rows)} Sharadar actions outside the link's span on "
        f"{securities} securities: {c['split:reaches_bars']} splits and "
        f"{c['dividend:reaches_bars']} dividends reach a stored bar; "
        f"{c['split:before_bars']} splits and {c['dividend:before_bars']} dividends "
        "precede the first."
    )
    if result.dry_run or not result.rows:
        return
    click.echo(
        f"  removed {len(result.override_ids)} (overrides "
        f"{min(result.override_ids)}-{max(result.override_ids)}, reason cleanup); "
        f"closed {len(result.closed_flags)} dividend flags; factors recomputed for "
        f"{result.adjusted} securities"
    )


def _echo_sharadar_actions(result) -> None:
    from collections import Counter

    dry_run = result.dry_run
    kinds = Counter(p.action_type for p in result.planned)
    head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
    click.echo(
        f"{head} {result.securities} securities in scope; "
        f"{kinds['split']} splits and {kinds['dividend']} dividends to write"
        + ("" if dry_run else f"; {result.written} new or changed")
    )
    for reason, n in sorted(result.skipped.items()):
        if n:
            click.echo(f"  skipped {reason:<16} {n}")
    if not dry_run and result.changed_security_ids:
        click.echo(
            f"  factors recomputed for {result.adjusted} securities; "
            f"{result.awaiting_prices} await their prices (#75)"
        )


#: The --format option of the indicator commands.
_INDICATOR_FORMAT = click.option(
    "--format",
    "fmt",
    type=click.Choice(["table", "json"]),
    default="table",
    show_default=True,
    help="json: one object on stdout.",
)


@ingest.command("indicators")
@click.option(
    "--series",
    "series",
    help="Only these registered series, comma-separated (default: every series "
    "active today).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Ask dismal, check and plan; write nothing at all, not even a run row.",
)
@click.option(
    "--pause",
    type=click.FloatRange(min=0),
    help="Seconds between dismal commands (default 0.5).",
)
@_INDICATOR_FORMAT
@click.pass_context
def ingest_indicators(ctx, series, dry_run, pause, fmt):
    """Load economic indicators' new vintages through dismal (ADR 0035 §1).

    \b
      fafnir ingest indicators --dry-run
      fafnir ingest indicators                   # nightly: what is new
      fafnir ingest indicators --series PAYEMS --format json

    Every series the registry holds active today, or those named. For each: the
    source's units, frequency and seasonal adjustment are checked against the
    registry (a difference refuses the series: indicator_metadata_drift); one
    dismal document is fetched (every vintage on a first load, else those from
    the series' watermark), landed, and parsed from landing; the vintages it adds
    are written, change-only, each dated by ADR 0032 §2. A value changed under a
    key already stored is quarantined (indicator_rejected), never written. One
    transaction per series: one that fails leaves the others.

    Needs the dismal command, v0.2.2 ([fred] dismal_path), and its keys in the
    environment. Exits 1 if any series failed, 75 if every failure was the
    source being unreachable.
    """
    _run_indicator_load(ctx, series=series, dry_run=dry_run, pause=pause, fmt=fmt)


def _run_indicator_load(
    ctx,
    *,
    series=None,
    tier=None,
    backfill=False,
    dry_run=False,
    pause=None,
    fmt="table",
):
    import json as _json

    from fafnir.ingest import indicators as loader
    from fafnir.sources.base import SourceError, TransientSourceError

    cfg = ctx.obj["config"]
    sources = loader.Sources.from_path(cfg.dismal_path)
    with Database(cfg.dsn) as database:
        try:
            result = loader.load_indicators(
                database,
                sources,
                series_codes=_split_symbols(series),
                tier=tier,
                backfill=backfill,
                dry_run=dry_run,
                pause=pause,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except SourceError as exc:
            raise click.ClickException(str(exc)) from exc
    if fmt == "json":
        click.echo(_json.dumps(result.as_dict(), default=str, indent=2, sort_keys=True))
    else:
        head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
        # ``dismal --version`` prints "dismal 0.2.2"; say the name once
        version = (result.dismal_version or "-").strip()
        if version.lower().startswith("dismal "):
            version = version[len("dismal ") :]
        click.echo(f"{head} Load date {result.seen_on} (US Eastern); dismal {version}.")
        if not result.series:
            click.echo("No series to load: none is active in the registry.")
        rows = []
        for one in result.series:
            c = one.counts
            rows.append(
                [
                    one.code,
                    one.source,
                    one.mode or "-",
                    str(one.new),
                    " ".join(
                        f"{k}={c[k]}"
                        for k in (
                            "alfred",
                            "lag_rule",
                            "observed",
                            "calendar",
                            "withdrawn",
                        )
                        if c.get(k)
                    )
                    or "-",
                    str(one.unchanged),
                    str(one.rejected),
                    str(one.watermark_after or "-"),
                    one.skipped or ("FAILED: " + one.error if one.error else ""),
                ]
            )
        if rows:
            _echo_table(
                [
                    "CODE",
                    "SOURCE",
                    "MODE",
                    "NEW",
                    "BY SOURCE",
                    "UNCHANGED",
                    "REJECTED",
                    "WATERMARK",
                    "NOTE",
                ],
                rows,
                right=(3, 5, 6),
            )
    if result.failed:
        if all(one.transient for one in result.failed):
            raise VendorUnavailable(
                f"a source could not be reached for {len(result.failed)} series"
            )
        ctx.exit(1)


@ingest.command("rates")
@click.option(
    "--series",
    "series",
    help="Only these series, comma-separated (default: every FRED series in "
    "core.economic_series).",
)
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Read observations dated on or after this (default: ten days behind the "
    "last one stored).",
)
@click.option(
    "--backfill",
    is_flag=True,
    help="Read each series from its first observation; every new value's vintage "
    "is estimated.",
)
@click.option(
    "--estimate-vintage",
    is_flag=True,
    help="Date every new value by the release rule (the next weekday), even a "
    "recent one. For a catch-up run with --since.",
)
@click.option(
    "--dry-run", is_flag=True, help="Ask FRED, report, and write nothing at all."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_rates(ctx, series, since, backfill, estimate_vintage, dry_run, as_json):
    """Load Treasury rates from FRED, through the dismal command (ADR 0027).

    \b
      fafnir ingest rates --backfill --dry-run   # the first load, rehearsed
      fafnir ingest rates --backfill             # the first load
      fafnir ingest rates                        # nightly: what is new
      fafnir ingest rates --series DTB3 --since 2026-11-01 --estimate-vintage

    Each value is stored with the day it became known (its vintage): the load's
    date (US Eastern) for a value seen within a week of the day it describes,
    the next weekday after that day for an older one. A changed value is a new
    vintage; the earlier one stays. A series that holds nothing is loaded whole.

    Needs the dismal command ([fred] dismal_path) and its FRED_API_KEY in the
    environment. Exits 1 if any series failed, 75 if FRED could not be reached.
    """
    import json as _json

    from fafnir.ingest import rates
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.fred import FredClient

    cfg = ctx.obj["config"]
    if backfill and since:
        raise click.UsageError("--backfill reads from the start; drop --since.")
    client = FredClient(cfg.dismal_path)
    with Database(cfg.dsn) as database:
        try:
            result = rates.load_rates(
                database,
                client,
                series_codes=_split_symbols(series),
                since=since.date() if since else None,
                backfill=backfill,
                estimate_vintage=estimate_vintage,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except SourceError as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
    else:
        head = "Dry run: nothing written." if dry_run else "Loaded."
        click.echo(f"{head} Vintage date {result.seen_on} (US Eastern).")
        for one in result.series:
            if one.error:
                click.echo(f"  {one.series_code:<7} FAILED: {one.error}")
                continue
            span = (
                f"{one.first_obs_date} .. {one.last_obs_date}"
                if one.first_obs_date
                else "no observations"
            )
            click.echo(
                f"  {one.series_code:<7} {span}: {one.new} new "
                f"({one.estimated} read with an estimated vintage), "
                f"{one.revised} revised, {one.unchanged} unchanged, "
                f"{one.rejected} rejected"
            )
    if result.failed:
        # Every failure an outage: a later try may succeed, and the night says so.
        if all(one.transient for one in result.failed):
            raise VendorUnavailable(
                f"FRED could not be reached for {len(result.failed)} series"
            )
        raise click.exceptions.Exit(1)


@ingest.command("short-interest")
@click.option(
    "--backfill",
    is_flag=True,
    help="Ask for every settlement date the archive does not hold, from the first "
    "FINRA could serve.",
)
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Backfill from this settlement date on.",
)
@click.option(
    "--from-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Read files saved earlier (shrtYYYYMMDD.csv or .csv.gz) instead of FINRA; "
    "fills only the dates the archive does not hold.",
)
@click.option(
    "--dry-run", is_flag=True, help="Download and read the files; write nothing."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_short_interest(ctx, backfill, since, from_dir, dry_run, as_json):
    """Archive FINRA's twice-monthly equity short interest files.

    \b
      fafnir ingest short-interest --from-dir DIR   # the files saved 2026-12-31
      fafnir ingest short-interest --backfill       # what FINRA still serves
      fafnir ingest short-interest                  # nightly: what is new

    Each file is kept as published (landing.short_interest_file) with its rows
    typed beside it, dated by the day it became public, not by its settlement
    date. An empty archive is loaded whole. A date FINRA has no file for is not an
    error; short_interest_missing (dq run) flags one that is late.

    Exits 1 if any file failed, 75 if FINRA could not be reached.
    """
    import json as _json

    from fafnir.ingest import short_interest
    from fafnir.sources.finra import FinraClient

    if from_dir and backfill:
        raise click.UsageError("--from-dir reads the directory; drop --backfill.")
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        try:
            result = short_interest.load_short_interest(
                database,
                None if from_dir else FinraClient(),
                backfill=backfill,
                since=since.date() if since else None,
                from_dir=from_dir,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
    else:
        click.echo("Dry run: nothing written." if dry_run else "Loaded.")
        for one in result.of("stored", "replaced"):
            click.echo(
                f"  {one.settlement_date} {one.outcome}: {one.rows} rows, "
                f"{one.rejected} rejected, published {one.published_date} "
                f"({one.published_source})"
            )
        for one in result.failed:
            click.echo(f"  {one.settlement_date} FAILED: {one.error}")
        absent = result.of("not_found")
        if absent:
            click.echo(
                f"  not at FINRA: {len(absent)} settlement date(s), "
                f"{absent[0].settlement_date} .. {absent[-1].settlement_date}"
            )
        click.echo(f"  unchanged: {len(result.of('unchanged'))}")
    if result.failed:
        if all(one.transient for one in result.failed):
            raise VendorUnavailable(
                f"FINRA could not be reached for {len(result.failed)} file(s)"
            )
        raise click.exceptions.Exit(1)


def _echo_tips_rejected(rejected: list[dict]) -> None:
    for r in rejected:
        key = ", ".join(
            f"{k} {r[k]}"
            for k in ("cusip", "issue_date", "index_date", "price_date")
            if k in r
        )
        click.echo(f"  REJECTED {r['table']} {key}: {r['reason']}")


@ingest.command("tips")
@click.option(
    "--backfill",
    is_flag=True,
    help="Read the reference CPI from its first day (2008-05-01) whatever is stored, "
    "and compare every held day with the source.",
)
@click.option(
    "--dry-run", is_flag=True, help="Ask Treasury, check, and write nothing at all."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_tips(ctx, backfill, dry_run, as_json):
    """Load TIPS terms, auctions and reference CPI from Treasury (ADR 0046).

    \b
      fafnir ingest tips --dry-run     # the first load, rehearsed
      fafnir ingest tips               # the first load, and nightly: what is new

    A table that holds no reference CPI is loaded from 2008-05-01. Needs no key.
    Prices are not here: see `fafnir ingest tips-prices`.

    Exits 1 if anything was rejected, 75 if Treasury could not be reached.
    """
    import json as _json

    from fafnir.ingest import tips
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.fiscaldata import FiscalDataClient

    with Database(ctx.obj["config"].dsn) as database:
        try:
            result = tips.load_tips(
                database, FiscalDataClient(), backfill=backfill, dry_run=dry_run
            )
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except SourceError as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
    else:
        span = (
            f"{result.index_first} .. {result.index_last}"
            if result.index_first
            else "nothing newer published"
        )
        click.echo(
            f"{'Dry run: nothing written.' if dry_run else 'Loaded.'} "
            f"{result.securities} TIPS ({result.new_securities} new), "
            f"{result.auctions} auctions ({result.new_auctions} new); reference CPI "
            f"{span}: {result.index_days} new days, {result.index_ratios_checked} "
            "index ratios checked."
        )
        _echo_tips_rejected(result.rejected)
    if result.rejected:
        raise click.exceptions.Exit(1)


@ingest.command("tips-prices")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--date",
    "day",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="The day the prices are for. Required for a CSV, which does not say; a "
    "saved page states its own.",
)
@click.option("--dry-run", is_flag=True, help="Check the file and write nothing.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_tips_prices(ctx, file, day, dry_run, as_json):
    """Load one day's TIPS prices from a file you saved (ADR 0046).

    \b
      fafnir ingest tips-prices prices-2026-12-30.html
      fafnir ingest tips-prices prices-2026-12-30.csv --date 2026-12-30

    Open https://www.treasurydirect.gov/GA-FI/FedInvest/selectSecurityPriceDate,
    pick a day, and save the page or its CSV. fafnir does not fetch it: the site
    asks automated readers to stay out. Save it in the evening for the closing price;
    a file saved earlier has only the buy and sell prices, and a later one for the
    same day fills the rest in.
    """
    import json as _json

    from fafnir.ingest import tips
    from fafnir.sources import fedinvest
    from fafnir.sources.base import SourceError

    try:
        prices = fedinvest.parse(
            file.read_bytes(), price_date=day.date() if day else None
        )
        with Database(ctx.obj["config"].dsn) as database:
            result = tips.load_prices(database, prices, dry_run=dry_run)
    except (SourceError, ValueError) as exc:
        raise click.ClickException(f"{file}: {exc}") from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
    else:
        click.echo(
            f"{'Dry run: nothing written.' if dry_run else 'Loaded.'} "
            f"{result.price_date}: {result.tips} TIPS of {result.securities_in_file} "
            f"securities; {result.new} new, {result.filled} filled in, "
            f"{result.unchanged} unchanged."
        )
        if result.missing:
            click.echo(f"  no price in the file for {', '.join(result.missing)}")
        _echo_tips_rejected(result.rejected)
    if result.rejected:
        raise click.exceptions.Exit(1)


@ingest.command("tips-estimates")
@click.option(
    "--backfill",
    is_flag=True,
    help="Compute every day since 1999 again, not only the recent and revised ones.",
)
@click.option(
    "--dry-run", is_flag=True, help="Ask the Fed, compute, and write nothing at all."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_tips_estimates(ctx, backfill, dry_run, as_json):
    """Infer a price for every TIPS on every business day (ADR 0046).

    \b
      fafnir ingest tips-estimates --dry-run   # the first load, rehearsed
      fafnir ingest tips-estimates             # the first load, and nightly

    From the Federal Reserve Board's fitted real yield curve, and for the days it has
    not posted yet from Treasury's daily real yields (DFII5, 7, 10, 20 and 30 in the
    indicator registry). An estimate, never a quote; `ingest tips-prices` loads
    Treasury's own prices, and a read prefers them.

    A table that holds none is loaded from 1999. Needs no key. Exits 75 if the Fed
    could not be reached.
    """
    import json as _json

    from fafnir.ingest import tips_estimates
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.fedcurve import FedCurveClient

    with Database(ctx.obj["config"].dsn) as database:
        try:
            result = tips_estimates.load_estimates(
                database, FedCurveClient(), backfill=backfill, dry_run=dry_run
            )
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except (SourceError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
        return
    click.echo(
        f"{'Dry run: nothing written.' if dry_run else 'Loaded.'} The Fed's curve to "
        f"{result.curve_last} ({result.new_curve_days} days new or revised); estimates "
        f"to {result.last_day}: {result.new_estimates} new of {result.estimates} "
        "computed."
    )
    if result.note:
        click.echo(f"  {result.note}")


@ingest.command("attribute-snapshot")
@click.option(
    "--date",
    "day",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="The snapshot's date (default: today, US Eastern). Never behind a "
    "snapshot already recorded.",
)
@click.option(
    "--dry-run", is_flag=True, help="Count what would be recorded; write nothing."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_attribute_snapshot(ctx, day, dry_run, as_json):
    """Record the attributes fafnir holds only as of today, as they change (ADR 0030).

    \b
      fafnir ingest attribute-snapshot --dry-run
      fafnir ingest attribute-snapshot            # nightly

    Each security's exchange, vendor category, trading currency and fund and ETF
    flags, exactly as fu's estimation universe reads them today, go into
    core.security_attribute_snapshot: every security on the first snapshot, then a
    row only where something changed. History starts with the first snapshot; none
    is inferred before it.
    """
    import json as _json

    from fafnir.ingest import attribute_snapshot

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        try:
            result = attribute_snapshot.take_snapshot(
                database, day=day.date() if day else None, dry_run=dry_run
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
        return
    head = "Dry run: nothing written." if dry_run else "Recorded."
    click.echo(
        f"{head} Snapshot {result.snapshot_date} (US Eastern): "
        f"{result.securities} securities, {result.first_rows} first rows, "
        f"{result.changed} changed."
    )


@ingest.command("classification")
@click.option(
    "--backfill",
    "mode",
    flag_value="backfill",
    help="Read quarterly indexes and their filings' headers (from the watermark).",
)
@click.option(
    "--nightly",
    "mode",
    flag_value="nightly",
    help="Read the daily indexes since the last one read.",
)
@click.option(
    "--rebuild",
    "mode",
    flag_value="rebuild",
    help="Rebuild the intervals from the landed headers; read nothing from EDGAR.",
)
@click.option("--from", "from_q", metavar="YYYYQn", help="Backfill from this quarter.")
@click.option("--to", "to_q", metavar="YYYYQn", help="Backfill to this quarter.")
@click.option(
    "--date",
    "on_dates",
    multiple=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Nightly: read this day's index (repeatable) instead of catching up.",
)
@click.option(
    "--cik",
    "ciks",
    help="Only these CIKs, comma-separated. The watermark does not move.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    help="Read at most this many headers, then build and stop. The watermark "
    "does not move past a quarter left unfinished.",
)
@click.option(
    "--dry-run", is_flag=True, help="Read EDGAR, report, and write nothing at all."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_classification(
    ctx, mode, from_q, to_q, on_dates, ciks, limit, dry_run, as_json
):
    """Point-in-time SIC history from SEC EDGAR filing headers (ADR 0028).

    \b
      fafnir ingest classification --backfill --limit 50 --dry-run   # rehearse
      fafnir ingest classification --backfill --from 1993Q1 --to 1999Q4
      fafnir ingest classification --nightly        # the nightly upkeep
      fafnir ingest classification --rebuild        # from what is landed

    Per CIK and quarter one header is read (the first 10-K or 10-Q, else the
    first filing), its SIC code landed, and each security's intervals rebuilt:
    a code takes effect on the filing date that first shows it. Before a
    security's first matched filing the earliest code is carried back to its
    first trade date, marked carried_back.

    Needs [edgar] user_agent (a name and a contact address; the SEC requires
    one) and outbound access to www.sec.gov. A backfill from 1993 is about a
    million requests at 8 a second: run it over several nights; it resumes.
    Exits 75 if EDGAR could not be reached.
    """
    import json as _json

    from fafnir.ingest import classification as cls
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.edgar import EdgarClient

    cfg = ctx.obj["config"]
    if mode is None:
        raise click.UsageError("say which: --backfill, --nightly or --rebuild")
    if (from_q or to_q) and mode != "backfill":
        raise click.UsageError("--from and --to are for --backfill")
    if on_dates and mode != "nightly":
        raise click.UsageError("--date is for --nightly")
    try:
        quarters = (
            cls.parse_quarter(from_q) if from_q else None,
            cls.parse_quarter(to_q) if to_q else None,
        )
        wanted = [c for c in _split_symbols(ciks)]
        if any(not c.isdigit() or len(c) > 10 for c in wanted):
            raise ValueError("a CIK is up to ten digits")
        client = (
            None
            if mode == "rebuild"
            else EdgarClient(cfg.edgar_user_agent, rate_per_sec=cfg.edgar_rate_per_sec)
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    with Database(cfg.dsn) as database:
        try:
            result = cls.load_classification(
                database,
                client,
                mode=mode,
                from_quarter=quarters[0],
                to_quarter=quarters[1],
                days=[d.date() for d in on_dates] or None,
                ciks=wanted or None,
                limit=limit,
                dry_run=dry_run,
            )
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except (SourceError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(_json.dumps(result.as_dict(), default=str, sort_keys=True))
        return
    out = result.as_dict()
    click.echo(("Dry run: nothing written. " if dry_run else "") + f"Mode {mode}.")
    if out["quarters"]:
        click.echo(f"  quarters      {out['quarters'][0]} .. {out['quarters'][-1]}")
    if out["quarters_from_days"]:
        click.echo(
            f"  from days     {', '.join(out['quarters_from_days'])}: EDGAR's "
            "quarterly index was empty; read from the daily indexes"
        )
    if out["days"]:
        click.echo(f"  days          {', '.join(out['days'])}")
    if mode != "rebuild":
        click.echo(
            f"  headers       {out['chosen']} chosen, {out['already_landed']} already "
            f"landed, {out['fetched']} read, {out['landed']} landed, "
            f"{out['headers_without_code']} without a code, "
            f"{out['not_on_edgar']} not on EDGAR"
            + (" (stopped at --limit)" if out["stopped_at_limit"] else "")
        )
        if out["unanswered"]:
            shown = out["unanswered_filings"][:5]
            more = out["unanswered"] - len(shown)
            click.echo(
                f"  unanswered    {out['unanswered']} EDGAR did not serve on two "
                f"reads, passed over: {', '.join(shown)}"
                + (f" and {more} more (--json)" if more else "")
            )
    click.echo(
        f"  securities    {out['securities_changed']} changed, "
        f"{out['securities_unchanged']} unchanged, "
        f"{out['securities_without_headers']} with a CIK and no header, "
        f"{out['securities_carried_back']} carried back; "
        f"{out['securities_without_cik']} without a CIK"
    )
    if out["watermark"]:
        click.echo(f"  watermark     {out['watermark']}")


@ingest.command("holdings")
@click.option(
    "--quarter", metavar="YYYYQn", help="The quarter the reports were filed in."
)
@click.option("--fund", "funds", help="Only these funds, comma-separated tickers.")
@click.option(
    "--rebuild",
    is_flag=True,
    help="Write every report again from its landed document; read nothing from EDGAR.",
)
@click.option(
    "--dry-run", is_flag=True, help="Read EDGAR, report, and write nothing at all."
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def ingest_holdings(ctx, quarter, funds, rebuild, dry_run, as_json):
    """What the followed funds held, from SEC Form N-PORT (ADR 0045).

    \b
      fafnir ingest holdings --quarter 2026Q4 --fund IEI --dry-run   # rehearse
      fafnir ingest holdings --quarter 2026Q4
      fafnir ingest holdings --rebuild              # from what is landed

    One quarter of filings at a time, for the funds `fafnir holdings funds list`
    shows. Each filing of their trusts has its header read once (iShares Trust
    files several hundred a quarter); a followed fund's report is read whole. A
    second run of a quarter reads only what the first did not get.

    Needs [edgar] user_agent and outbound access to www.sec.gov. Exits 75 if EDGAR
    could not be reached.
    """
    import json as _json

    from fafnir.ingest import holdings as hld
    from fafnir.ingest.classification import parse_quarter
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.edgar import EdgarClient

    cfg = ctx.obj["config"]
    if rebuild == bool(quarter):
        raise click.UsageError("say which: --quarter YYYYQn, or --rebuild")
    if rebuild and funds:
        raise click.UsageError("--fund is for --quarter")
    try:
        q = parse_quarter(quarter) if quarter else None
        client = (
            None
            if rebuild
            else EdgarClient(cfg.edgar_user_agent, rate_per_sec=cfg.edgar_rate_per_sec)
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    with Database(cfg.dsn) as database:
        ids = [_holdings_fund_id(database, s) for s in _split_symbols(funds)] or None
        try:
            result = (
                hld.rebuild_holdings(database, dry_run=dry_run)
                if rebuild
                else hld.load_holdings(
                    database, client, q, security_ids=ids, dry_run=dry_run
                )
            )
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except (SourceError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    out = result.as_dict()
    if as_json:
        click.echo(_json.dumps(out, default=str, sort_keys=True))
        return
    head = "Dry run: nothing written. " if dry_run else ""
    click.echo(f"{head}{'Rebuild' if rebuild else 'Filed in ' + out['quarter']}.")
    if not rebuild:
        click.echo(
            f"  headers       {out['index_filings']} N-PORT filings of "
            f"{out['trusts']} trusts, {out['headers_already_landed']} already landed, "
            f"{out['headers_landed']} landed"
        )
    click.echo(
        f"  reports       {out['reports_written']} written with "
        f"{out['holdings_written']} positions, {out['reports_already_loaded']} "
        "already loaded"
    )
    for label, names in (
        ("no CIK", out["without_cik"]),
        ("unlinked", out["unlinked"]),
        ("refused", out["refused"]),
        ("unanswered", out["unanswered"]),
    ):
        if names:
            click.echo(f"  {label:<13} {len(names)}: {'; '.join(names[:10])}")
    if out["unanswered"]:
        click.echo("  EDGAR left those unanswered: run the quarter again to read them.")
    if out["trial"]:
        click.echo()
        _echo_holdings_trial(out["trial"])


@ingest.command("sharadar-universe")
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Events dated on or after this (default: 30 days before the last run).",
)
@click.option(
    "--dry-run", is_flag=True, help="Apply, report and roll back; write nothing."
)
@click.pass_context
def ingest_sharadar_universe(ctx, since, dry_run):
    """Apply Sharadar's renames, delistings and new listings through the xref (#93).

    \b
      fafnir ingest sharadar-universe --dry-run      # what tonight would do
      fafnir ingest sharadar-universe                # after the cutover only

    From cutover Sharadar's TICKERS/ACTIONS events drive the universe instead of
    `ingest symbol-changes`, `securities` and `delisted` (ADR 0016). Each event is
    resolved by its permaticker's open link, not by ticker. A rename moves the
    linked security to the new ticker (recorded in core.symbol_change, source
    sharadar); a delisting marks it, unless TICKERS, a relisting or its own bars
    contradict the date; a new listing with no link is minted (NYSE, NASDAQ,
    AMEX, BATS or TXSE; never a warrant, right or unit excluded by [general]
    exclude_instruments), unless a fafnir security already trades under its
    ticker (held: `vendor link` decides it).
    Reads the vendor tables: `ingest sharadar-master` first.

    Then, whatever the window: a fed security fafnir holds inactive while
    Sharadar lists its key live and its bars still arrive is flagged
    security_inactive_but_trading (`security relist` decides it), and such a flag
    whose condition has gone is resolved.

    A real run waits for [general] primary_price_vendor = "sharadar" (#125). Until
    then the FMP sweeps own the universe, and the dry run is the comparison with
    them: `already` where FMP's sweep did the same, a change where it did not.
    """
    from fafnir.ingest import sharadar_universe as su

    cfg = ctx.obj["config"]
    if not dry_run and cfg.primary_price_vendor != "sharadar":
        raise click.ClickException(
            "The FMP sweeps own the universe until the cutover ([general] "
            'primary_price_vendor = "sharadar"). Run with --dry-run to compare.'
        )
    with Database(cfg.dsn) as database:
        try:
            result = su.run(
                database,
                since=since.date() if since else None,
                dry_run=dry_run,
                excluded_kinds=cfg.excluded_instruments,
            )
        except su.UniverseError as exc:
            raise click.ClickException(str(exc)) from exc
    _echo_sharadar_universe(result)


def _echo_sharadar_universe(result) -> None:
    head = "Dry run: nothing written." if result.dry_run else f"Run {result.run_id}."
    click.echo(f"{head} Events from {result.since}.")
    # `open`: a step 4 flag raised on an earlier night, still standing.
    quiet = {"out_of_scope", "not_linked", "open"}
    for change in result.changes:
        if change.outcome in quiet or change.outcome.startswith("recorded_"):
            continue
        detail = f"  {change.detail}" if change.detail else ""
        click.echo(
            f"  {change.step:<9} {change.outcome:<26} {change.day}  "
            f"{change.symbol} ({change.vendor_key}){detail}"
        )
    counts = result.counts()
    click.echo("Counts:")
    for (step, outcome), n in sorted(counts.items()):
        click.echo(f"  {step:<9} {outcome:<26} {n}")


@ingest.command("sharadar-master")
@click.option(
    "--from-file",
    "file_id",
    type=int,
    default=None,
    metavar="FILE_ID",
    help="Load this ledger file (TICKERS or ACTIONS) instead of the current ones",
)
@click.pass_context
def ingest_sharadar_master(ctx, file_id):
    """Load Sharadar's security master and lifecycle events into the vendor tables.

    TICKERS goes to core.vendor_security, ACTIONS (all but splits and dividends) to
    core.vendor_security_event; core.security is not touched. Without --from-file,
    loads the ledger's current TICKERS, then its current ACTIONS (events resolve to
    a permaticker through the master). Reads the files under [sharadar] bulk_dir;
    downloads nothing. Re-running a file changes nothing. One ops.ingestion_run per
    file (endpoint master:<table>). Exits non-zero if a file failed.
    """
    from fafnir.ingest import sharadar_master

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        try:
            results = sharadar_master.load(
                database, cfg.sharadar_bulk_dir, file_id=file_id
            )
        except FileNotFoundError as exc:
            raise click.ClickException(str(exc)) from exc
    failed = _echo_sharadar_master(results)
    if failed:
        raise click.ClickException(f"{len(failed)} file(s) failed: {', '.join(failed)}")


def _echo_sharadar_master(results) -> list[str]:
    """One line per file loaded; the tables that failed."""
    failed = []
    for r in results:
        if r.error:
            failed.append(r.table)
            click.echo(f"{r.table:<8} file {r.file_id}: FAILED: {r.error}")
            continue
        click.echo(
            f"{r.table:<8} file {r.file_id}: {r.rows} rows read; {r.inserted} new, "
            f"{r.updated} changed, {r.unchanged} unchanged (run {r.run_id})"
        )
        for reason, n in r.skipped.items():
            click.echo(f"{'':<8} skipped {n}: {reason}")
    return failed


@ingest.command("sharadar")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Fetch the files and refresh the vendor tables; apply nothing to fafnir's "
    "own, and compare the linked FMP securities' bars as if Sharadar fed them.",
)
@click.pass_context
def ingest_sharadar(ctx, dry_run):
    """The Sharadar-primary night, in order (#98).

    \b
      fafnir ingest sharadar --dry-run   # before the cutover: set against FMP's night
      fafnir ingest sharadar             # after it: what daily_update.sh runs

    \b
      1. source sharadar-bulk --tables tickers,actions --force
      2. source sharadar-delta                  (SEP, SFP, SF1)
      3. ingest sharadar-master
      4. ingest sharadar-universe
      5. ingest sharadar-prices --nightly
      6. ingest sharadar-actions --backfill --gap-fill
      7. source sharadar-prune

    TICKERS and ACTIONS are small, so they are downloaded whole each night; the
    price tables and SF1 come as deltas. A step that fails stops the night with a
    non-zero exit, except SF1's delta: it is for `ingest fundamentals`, which
    daily_update.sh runs after this, and a failed one warns and is fetched again
    the next night. When what stopped steps 1 or 2 was Sharadar's availability (its
    429s, 5xx answers, timeouts or dropped connections outlasting the client's
    retries) the exit status is 75 (EX_TEMPFAIL), and daily_update.sh tries the
    night again later; any other failure exits 1. Every step is safe to run again,
    so the next run picks up where it stopped. Factors are recomputed for the
    securities whose bars or actions changed. Step 7 deletes the files nothing
    reads any more, keeping [sharadar] keep_days of them; it runs only after the
    rest succeeded, and if it cannot run it warns without failing the night.

    The dry run still downloads and records the files and refreshes the vendor
    tables (core.vendor_security, core.vendor_security_event): that is Sharadar's
    view, not fafnir's. Steps 4 to 6 then write nothing, and step 5 compares the
    FMP securities linked to Sharadar with FMP's bars (--as-if-fed): the five
    nights of the cutover's acceptance. Step 7 prunes as on a real night: the
    dry runs download the same files. A real run waits for [general]
    primary_price_vendor = "sharadar".
    """
    from fafnir.ingest import sharadar_actions as sa
    from fafnir.ingest import sharadar_bulk, sharadar_master
    from fafnir.ingest import sharadar_prices as sp
    from fafnir.ingest import sharadar_prune
    from fafnir.ingest import sharadar_universe as su

    cfg = ctx.obj["config"]
    if not dry_run and cfg.primary_price_vendor != "sharadar":
        raise click.ClickException(
            "FMP feeds the night until the cutover ([general] primary_price_vendor "
            '= "sharadar"). Run with --dry-run to compare.'
        )
    client = _sharadar_client(cfg)
    bulk_dir = cfg.sharadar_bulk_dir

    def step(n: int, name: str) -> None:
        click.echo(f"\n[{n}/7] {name}")

    def stop(n: int, why: str, results=()):
        # Every failure that stopped the step was the vendor's availability: say
        # so in the exit status, so daily_update.sh tries the night again later.
        transient = bool(results) and all(r.transient for r in results)
        if transient:
            raise VendorUnavailable(
                f"step {n} failed: {why}. The night stopped there: Sharadar could "
                "not be reached, so a later run may succeed."
            )
        raise click.ClickException(f"step {n} failed: {why}. The night stopped there.")

    def failures(results, tables=None):
        return [
            r
            for r in results
            if r.outcome == "failed" and (tables is None or r.table in tables)
        ]

    with Database(cfg.dsn) as database:
        step(1, "source sharadar-bulk --tables tickers,actions --force")
        results = sharadar_bulk.download_tables(
            database, client, ["tickers", "actions"], bulk_dir, force=True
        )
        failed = _echo_sharadar_files(results)
        if failed:
            stop(1, ", ".join(failed), failures(results))
        step(2, "source sharadar-delta")
        results = sharadar_bulk.fetch_deltas(
            database, client, sharadar_bulk.DELTA_TABLES, bulk_dir
        )
        failed = _echo_sharadar_files(results)
        # SF1's delta feeds the fundamentals, not tonight's prices: it never stops
        # the night. Its failed run is on record, and the next night's delta starts
        # from the same date.
        if any(t in sharadar_bulk.PRICE_TABLES for t in failed):
            stop(2, ", ".join(failed), failures(results, sharadar_bulk.PRICE_TABLES))
        if failed:
            click.echo(
                f"!! {', '.join(failed)} delta failed: the fundamentals wait for the "
                "next night; the prices go on"
            )
        step(3, "ingest sharadar-master")
        try:
            failed = _echo_sharadar_master(sharadar_master.load(database, bulk_dir))
        except FileNotFoundError as exc:
            stop(3, str(exc))
        if failed:
            stop(3, ", ".join(failed))
        try:
            step(4, "ingest sharadar-universe" + (" --dry-run" if dry_run else ""))
            _echo_sharadar_universe(
                su.run(
                    database,
                    dry_run=dry_run,
                    excluded_kinds=cfg.excluded_instruments,
                )
            )
            step(
                5,
                "ingest sharadar-prices --nightly"
                + (" --dry-run --as-if-fed" if dry_run else ""),
            )
            _echo_sharadar_prices(
                sp.nightly(database, bulk_dir, dry_run=dry_run, as_if_fed=dry_run)
            )
            step(
                6,
                "ingest sharadar-actions --backfill --gap-fill"
                + (" --dry-run" if dry_run else ""),
            )
            _echo_sharadar_actions(
                sa.load(
                    database, bulk_dir, backfill=True, gap_fill=True, dry_run=dry_run
                )
            )
        except (
            su.UniverseError,
            sp.PricesError,
            sa.ActionsError,
            FileNotFoundError,
            ValueError,
        ) as exc:
            raise click.ClickException(f"{exc}. The night stopped there.") from exc
        # Housekeeping, so it never costs the night: a prune that cannot run says
        # so, and the next night tries again (monitor.sh sharadar shows the size).
        step(7, "source sharadar-prune")
        try:
            _echo_sharadar_file_prune(
                sharadar_prune.prune(
                    database, bulk_dir, keep_days=cfg.sharadar_keep_days
                )
            )
        except (sharadar_prune.PruneError, OSError, ValueError) as exc:
            click.echo(f"!! prune skipped: {exc}")
    click.echo(f"\nBytes downloaded {client.bytes_downloaded:,}; files in {bulk_dir}.")


def _size_text(nbytes: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if nbytes < 1024 or unit == "GB":
            return f"{nbytes:,} {unit}" if unit == "bytes" else f"{nbytes:.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:.1f} GB"


def _echo_sharadar_file_prune(result) -> None:
    head = "Dry run: nothing deleted." if result.dry_run else f"Run {result.run_id}."
    removed = len(result.removals) - len(result.failed)
    click.echo(
        f"{head} {'Would remove' if result.dry_run else 'Removed'} {removed} "
        f"file(s), {_size_text(result.bytes_freed())}"
        + (
            ": " + ", ".join(f"{k} {n}" for k, n in sorted(result.counts().items()))
            if result.removals
            else ""
        )
    )
    if result.kept:
        click.echo(
            "  kept: " + ", ".join(f"{k} {n}" for k, n in sorted(result.kept.items()))
        )
    if result.foreign:
        shown = ", ".join(result.foreign[:5]) + (
            " ..." if len(result.foreign) > 5 else ""
        )
        click.echo(f"  not fafnir's, left alone: {len(result.foreign)} ({shown})")
    for name in result.failed:
        click.echo(f"!! could not remove {name}")


@ingest.command("actions")
@click.option("--symbols", help="Comma-separated symbols (always pulled per symbol)")
@click.option(
    "--mode",
    type=click.Choice(["symbol", "calendar", "auto"]),
    default=None,
    help="How to fetch [default: general.actions_mode, initially 'symbol']. "
    "symbol = full history per security every run; calendar = market-wide "
    "splits-calendar/dividends-calendar sweep against a watermark; auto = "
    "calendar, plus per-symbol for what it cannot cover (funds).",
)
@click.option(
    "--include-inactive",
    is_flag=True,
    help="Also pull delisted securities. A delisted security can never have "
    "another corporate action, so the nightly job leaves them out.",
)
@click.option(
    "--reconcile-buckets",
    type=int,
    default=None,
    help="Reconcile 1/N of the universe per run against the per-symbol feed "
    "(0 disables) [default: general.actions_reconcile_buckets].",
)
@click.option("--as-of", help="Treat this date as today (YYYY-MM-DD). Testing/replay.")
@_allow_secondary
@click.pass_context
def ingest_actions(
    ctx, symbols, mode, include_inactive, reconcile_buckets, as_of, allow_secondary
):
    """Load corporate actions (splits + dividends).

    Incremental by default once `general.actions_mode` is switched to `auto`: one
    market-wide calendar sweep against a watermark instead of a full history pull
    per security. See doc/adr/0007-incremental-corporate-actions.md, and run
    `fafnir source probe-actions` before switching.
    """
    from fafnir.ingest import corporate_actions

    cfg = ctx.obj["config"]
    _refuse_fmp_after_cutover(cfg, allow_secondary, "ingest actions")
    fmp = _fmp_client(cfg)
    mode = mode or cfg.actions_mode
    buckets = (
        cfg.actions_reconcile_buckets
        if reconcile_buckets is None
        else reconcile_buckets
    )
    with Database(cfg.dsn) as database:
        result = corporate_actions.run_actions(
            database,
            fmp,
            mode=mode,
            symbols=_split_symbols(symbols),
            as_of=_parse_date(as_of),
            overlap_days=cfg.actions_overlap_days,
            reconcile_buckets=buckets,
            include_inactive=include_inactive,
        )
    click.echo(
        f"Loaded {result.upserted} corporate actions "
        f"({result.changed} new or changed, across "
        f"{len(result.changed_security_ids)} securities). "
        f"FMP requests: {fmp.request_count}, bytes: {fmp.bytes_downloaded}"
    )
    if result.mode != "symbol":
        click.echo(
            f"Calendar sweep: {result.calendar_rows} rows "
            f"({result.unresolved_rows} for symbols outside this universe). "
            f"Per-symbol pulls: {result.symbols_pulled} "
            f"({result.first_loaded} with no prior history)."
        )
    if result.future_skipped:
        click.echo(
            f"{result.future_skipped} declared action(s) had not gone ex yet and "
            "were not stored -- they load on their ex-date."
        )
    if result.suppressed:
        click.echo(
            f"{result.suppressed} action(s) the feed still carries were set aside: an "
            "operator deleted them (`fafnir override list`)."
        )
    if result.reconciled:
        click.echo(
            f"Reconciled {result.reconciled} securities against the per-symbol "
            f"feed; {result.drift} disagreed."
        )
    if result.drift:
        click.echo(
            "Drift means the calendar sweep missed something. The rows were "
            "repaired; the securities are flagged as 'corporate_action_drift' in "
            "ops.data_quality_flag. See `fafnir dq list --check "
            "corporate_action_drift --detail`."
        )
    if result.changed_security_ids:
        click.echo("Recompute their factors with `fafnir adjust --changed`.")


@main.group()
def track():
    """Declare the symbols the security master must hold regardless of the screener.

    The nightly universe comes from FMP's company screener, which only returns
    exchange-listed securities. An open-end mutual fund has no venue and never
    appears there, so it has to be declared. See ADR 0006.
    """


@track.command("add")
@click.argument("symbol")
@click.option(
    "--asset-type",
    type=click.Choice(["fund", "etf", "equity", "other"]),
    default="fund",
    show_default=True,
    help="What this symbol is. Authoritative over the vendor profile.",
)
@click.option(
    "--exchange",
    default=None,
    help="Venue to record [default: MUTF for a fund, none otherwise]",
)
@click.option("--note", default=None, help="Why this symbol is tracked")
@click.option(
    "--allow-delisted",
    is_flag=True,
    help="Declare it although its only security is delisted: the ticker now "
    "belongs to another issuer. (Not a merge --force.)",
)
@click.pass_context
def track_add(ctx, symbol, asset_type, exchange, note, allow_delisted):
    """Declare SYMBOL. Loads on the next `fafnir ingest tracked`.

    A ticker whose only security is delisted is refused: the nightly would mint a
    new row for it every night, and the delisting sweep stamp each one (BURU,
    2026-10-13/14). If the security relisted, `fafnir security venue-transfer`
    reverses the delisting and the declaration finds it; if the ticker now belongs
    to a different issuer, pass --allow-delisted -- `ingest tracked` still mints
    nothing over a delisted row of the same CUSIP or name.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest.tracked import FUND_EXCHANGE

    symbol = symbol.strip().upper()
    if exchange is None and asset_type == "fund":
        exchange = FUND_EXCHANGE
    with Database(ctx.obj["config"].dsn) as database:
        retired = repo.delisted_rows_for_symbol(database, symbol)
        listed = repo.listed_security_for_declaration(database, symbol=symbol)
        if retired and listed is None and not allow_delisted:
            row = retired[0]
            raise click.ClickException(
                f"{symbol}'s only security, {row['security_id']} "
                f"({row['company_name'] or 'no name'}), was delisted on "
                f"{row['delisted_date']}. Declaring it would mint a new row every "
                "night, each stamped delisted by the sweep. If it relisted: "
                f"`fafnir security venue-transfer {row['security_id']}`, then "
                "declare it. If the ticker now belongs to another issuer: "
                "--allow-delisted."
            )
        added = repo.upsert_tracked_symbol(
            database,
            symbol=symbol,
            asset_type=asset_type,
            exchange_code=exchange.upper() if exchange else None,
            note=note,
        )
        database.commit()
    click.echo(
        f"{'Declared' if added else 'Re-declared'} {symbol} as {asset_type}"
        + (f" on {exchange}" if exchange else "")
        + "."
    )
    click.echo(
        "Run `fafnir ingest tracked` to mint it, then `fafnir ingest prices "
        f"--symbols {symbol}` for its history (or let the nightly job do both)."
    )


@track.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include untracked symbols")
@click.pass_context
def track_list(ctx, show_all):
    """Show the declared universe and whether each symbol has been loaded."""
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.list_tracked_symbols(database, tracked_only=not show_all)
    if not rows:
        click.echo(
            'Nothing declared. `fafnir track add VFIAX --note "..."` adds a symbol '
            "the screener cannot reach."
        )
        return
    table = [
        (
            row["symbol"],
            row["asset_type"],
            row["exchange_code"] or "-",
            "yes" if row["security_id"] else "NOT LOADED",
            "" if row["is_tracked"] else "untracked",
            (row["note"] or "")[:40],
        )
        for row in rows
    ]
    _echo_table(
        ("symbol", "type", "venue", "loaded", "state", "note"),
        table,
    )
    if any(not row["security_id"] for row in rows):
        click.echo(
            "\nSome declarations have no security yet -- run `fafnir ingest tracked`."
        )


@track.command("rm")
@click.argument("symbol")
@click.option(
    "--closed",
    "closed_on",
    default=None,
    help="The date the fund actually closed or merged, YYYY-MM-DD. Retires the "
    "security as well as the declaration.",
)
@click.pass_context
def track_rm(ctx, symbol, closed_on):
    """Stop declaring SYMBOL. History is always retained.

    Two different things are called "removing a fund", and they need saying apart:

    \b
      no --closed : stop loading it. The security stays active, so the freshness
                    check will flag it stale every night from here on.
      --closed D  : it stopped existing on D. Retires the security the ordinary
                    way -- delisted_date stamped, ticker period closed, every bar
                    kept -- so nothing goes on expecting a price.
    """
    from fafnir.db import repository as repo

    symbol = symbol.strip().upper()
    closed = _parse_date(closed_on)
    with Database(ctx.obj["config"].dsn) as database:
        untracked = repo.untrack_symbol(database, symbol=symbol)
        sec_id = repo.active_security_for_symbol(database, symbol)
        retired = False
        if closed is not None:
            if sec_id is None:
                raise click.ClickException(
                    f"{symbol} has no listed security to retire. Drop --closed to "
                    "just stop tracking it."
                )
            retired = repo.mark_delisted(
                database, security_id=sec_id, delisted_date=closed
            )
        database.commit()
    if not untracked:
        click.echo(f"{symbol} was not being tracked.")
    elif sec_id is None:
        # Declared but never minted: there is no security and so no history to
        # reassure anyone about, and nothing for the freshness check to flag.
        click.echo(f"Stopped tracking {symbol}. It had not been loaded yet.")
    else:
        click.echo(f"Stopped tracking {symbol}. Its history is retained.")
    if closed is not None:
        click.echo(
            f"Retired {symbol} as of {closed}."
            if retired
            else f"{symbol} was already retired; delisted_date left as it was."
        )
    elif untracked and sec_id is not None:
        click.echo(
            "The security is still marked actively trading, so `fafnir dq run` will "
            "flag it stale. Re-run with --closed <date> if it actually stopped "
            "existing."
        )


@main.command("adjust")
@click.option("--symbol", help="Recompute one symbol only (default: all with actions)")
@click.option(
    "--changed",
    is_flag=True,
    help="Recompute only the securities the last corporate-actions run changed. "
    "This is the nightly path: a few hundred securities instead of every one "
    "that has ever had an action.",
)
@click.pass_context
def adjust(ctx, symbol, changed):
    """Recompute adjustment factors from corporate actions."""
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments
    from fafnir.ingest.corporate_actions import ENDPOINT as ACTIONS_ENDPOINT

    cfg = ctx.obj["config"]
    if symbol and changed:
        raise click.ClickException("--symbol and --changed are mutually exclusive.")
    with Database(cfg.dsn) as database:
        sec_id = None
        sec_ids = None
        if symbol:
            sec_id = repo.resolve_security_id(database, symbol.upper())
            if sec_id is None:
                # Without this, an unresolved symbol falls through as "all" and a
                # mistyped ticker silently recomputes the entire universe.
                raise click.ClickException(
                    f"Unknown symbol {symbol.upper()}: not in the security master."
                )
        elif changed:
            run_id = repo.latest_run_id(database, "fmp", ACTIONS_ENDPOINT)
            if run_id is None:
                # Falling through to "all" here would turn a cheap nightly step into
                # a full recompute the first time the order of the job changed.
                raise click.ClickException(
                    "No corporate-actions run has been recorded, so there is no "
                    "changed set to recompute. Run `fafnir ingest actions` first, "
                    "or use `fafnir adjust` with no flags for a full recompute."
                )
            sec_ids = repo.securities_changed_by_run(database, run_id)
            if not sec_ids:
                click.echo(
                    f"No corporate actions changed in run {run_id}; "
                    "no factors to recompute."
                )
                return
        result = adjustments.adjust_all(
            database, security_id=sec_id, security_ids=sec_ids
        )
    click.echo(f"Recomputed adjustment factors for {result['securities']} securities.")
    if not result["failed"]:
        return

    # A stepped-over security keeps the factors from its last successful run (none,
    # on a first backfill), so its newest actions are missing from the series.
    click.echo(
        f"{result['failed']} securities failed and kept the factors from their last "
        "successful run -- none on a first backfill, stale otherwise, so their "
        "newest corporate actions are not reflected. Flagged as 'adjustment_failed' "
        "in ops.data_quality_flag; see `fafnir status`."
    )
    if result["aborted"]:
        raise click.ClickException(
            f"Stopped after the first {result['failed']} securities all failed without "
            "a single success. Check that migrations are applied "
            "(`fafnir db status`) and read the flags before re-running."
        )
    attempted = result["securities"] + result["failed"]
    systemic = (
        result["failed"] >= adjustments.SYSTEMIC_FAILURE_FLOOR
        and result["failed"] > adjustments.SYSTEMIC_FAILURE_RATIO * attempted
    )
    if systemic:
        # Not bad data at this scale -- the schema, the grants or a lock. Exiting 0
        # here would let a backfill under `set -e` sail on to refresh a mart built on
        # nothing, and a nightly cron report success while writing no factors at all.
        #
        # Both conditions, not either: the ratio is what catches it on the full
        # universe, the floor is what stops one bad security being called systemic on
        # a small or `--limit`-built one (see SYSTEMIC_FAILURE_FLOOR).
        raise click.ClickException(
            f"{result['failed']} of {attempted} securities failed "
            f"(>= {adjustments.SYSTEMIC_FAILURE_FLOOR} and "
            f"> {adjustments.SYSTEMIC_FAILURE_RATIO:.0%}); that is systemic, not bad "
            "data. Check that migrations are applied (`fafnir db status`) and read "
            "the flags before re-running."
        )
    # Otherwise a handful of bad securities: flagged, stepped over, exit 0 so a
    # backfill still reaches its mart refresh and DQ pass.


# ---------------------------------------------------------------------------
# security group -- repairs the loader deliberately will not make
# ---------------------------------------------------------------------------
#
# `ingest symbol-changes` applies every rename it safely can and records the rest
# as `conflict`, which it retries nightly. Two kinds of conflict never clear on
# their own, and both need a person:
#
#   merge-rename   -- the rename is real, but a security-master load minted the new
#                     ticker as a second security and then filled it with bars. Two
#                     rows, one company. Merging price histories is not a decision a
#                     loader should make silently, so it is made here.
#   dismiss-rename -- the rename is not real. The feed reported a pre-launch ticker
#                     shuffle, or emitted the same change in both directions. There
#                     is nothing to apply and nothing to merge.
#
# Both end with the conflict reaching a terminal status, which is what actually gets
# it out of `fafnir status` and the DQ queue. Resolving the flag alone would not:
# the sweep re-detects the condition and re-flags it the same night.


def _rename_change_date(database, old_symbol, new_symbol, override):
    """The rename's effective date: the operator's, else the recorded conflict's.

    Defaulting from core.symbol_change matters -- the date is what retarget_symbol
    closes the old ticker's xref period on, and an operator retyping it from a
    terminal is one transposed digit away from a period boundary that silently
    disagrees with the audit row it came from.
    """
    from fafnir.db import repository as repo

    if override is not None:
        return override.date() if hasattr(override, "date") else override
    row = database.fetchone(
        """
        SELECT change_date FROM core.symbol_change
         WHERE old_symbol = %s AND new_symbol = %s AND status = %s
         ORDER BY change_date DESC LIMIT 1
        """,
        (old_symbol, new_symbol, repo.CHANGE_CONFLICT),
    )
    if row is None:
        raise click.ClickException(
            f"No recorded conflict for {old_symbol} -> {new_symbol}, so there is no "
            "effective date to apply. Pass --change-date if you are repairing a "
            "rename the sweep never recorded."
        )
    return row["change_date"]


def _echo_merge_plan(plan) -> None:
    """The evidence for a merge, in the order it should be read."""
    click.echo(
        f"Survivor {plan.survivor_id} ({plan.survivor_symbol}): "
        f"{plan.survivor_bars} bars"
    )
    click.echo(
        f"Victim   {plan.victim_id} ({plan.victim_symbol}): "
        f"{plan.victim_bars} bars, {plan.victim_actions} actions, "
        f"{plan.victim_flags} flags"
    )
    click.echo(
        f"Overlap  : {plan.shared_days} shared sessions, "
        f"{plan.disagreeing_days} disagreeing on OHLC"
    )
    click.echo(
        f"Would move {plan.victim_only_bars} bars the survivor does not have, "
        f"drop {plan.shared_days} duplicated sessions, "
        f"move {plan.victim_actions - plan.colliding_actions} actions "
        f"({plan.colliding_actions} already held), and delete security "
        f"{plan.victim_id}."
    )
    if plan.echo_of and plan.victim_name:
        renames = ", ".join(f"{old} -> {new}" for old, new in plan.echo_of)
        click.echo(
            f"Would record {plan.victim_name!r} on the rename {renames}, so the "
            f"security-master load stops minting the vendor's lingering "
            f"{plan.victim_symbol} entry."
        )
    if plan.volume_only_disagreements:
        # Reported, never blocking: a restated volume across a rename is common and
        # costs no price accuracy. Silence here would be worse than a line of noise.
        click.echo(
            f"Note: {plan.volume_only_disagreements} shared sessions agree on OHLC "
            "but differ on volume; the survivor's volume is kept."
        )
    for line in plan.blockers:
        click.echo(f"BLOCKER: {line}", err=True)
    for row in plan.disagreement_sample:
        click.echo(
            f"  {row['trade_date']}  close {row['survivor_close']} vs "
            f"{row['victim_close']}",
            err=True,
        )


@main.group()
def security():
    """Security-master repairs a loader will not make: merges, renames, splits."""


@security.command("merge-rename")
@click.argument("old_symbol")
@click.argument("new_symbol")
@click.option(
    "--change-date",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Effective date of the rename  [default: from the recorded conflict]",
)
@click.option("--note", "-m", help="Why, kept on the resolved DQ flag.")
@click.option(
    "--by", "resolved_by", help="Who  [default: the OS user running the command]"
)
@click.option(
    "--dry-run", is_flag=True, help="Show the plan and the guards, change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.option(
    "--force",
    is_flag=True,
    help="Merge despite a failed guard. Read the blockers first.",
)
@click.pass_context
def security_merge_rename(
    ctx, old_symbol, new_symbol, change_date, note, resolved_by, dry_run, yes, force
):
    """Apply a blocked rename by merging the duplicate into the original.

    \b
      fafnir security merge-rename GREE VIP --dry-run
      fafnir security merge-rename GREE VIP -m "backfill minted VIP as a duplicate"

    For the conflict where OLD and NEW are the same instrument held as two
    security_ids -- the shape a security-master load leaves when it runs before the
    rename sweep. The row holding OLD survives and keeps its id; the row holding NEW
    is absorbed and deleted.

    Refuses unless the vendor's own identifiers agree (CUSIP/ISIN/CIK, where both
    sides have them) and the overlapping sessions agree on OHLC, and refuses a
    rename that would change what the instrument is (a share onto its unit's or
    warrant's ticker, ADR 0012). Run it with --dry-run first: the preview is the
    same comparison the guard runs.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    old_symbol, new_symbol = old_symbol.strip().upper(), new_symbol.strip().upper()
    if old_symbol == new_symbol:
        raise click.ClickException("OLD and NEW are the same ticker.")
    if resolved_by is None:
        resolved_by = _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        survivor_id = repo.active_security_for_symbol(database, old_symbol)
        if survivor_id is None:
            raise click.ClickException(
                f"{old_symbol} is not a listed security. A merge moves history onto "
                "the row that already holds it; there is nothing here to merge into."
            )
        victim_id = repo.active_security_for_symbol(database, new_symbol)
        if victim_id is None:
            # No duplicate means no conflict: the ticker is free and the ordinary
            # sweep can carry the rename. Sending the operator there is better than
            # inventing a merge with one side.
            raise click.ClickException(
                f"{new_symbol} is not held by any listed security, so there is no "
                "duplicate to merge. Run `fafnir ingest symbol-changes` -- this "
                "rename can apply on its own."
            )
        if victim_id == survivor_id:
            raise click.ClickException(
                f"{old_symbol} and {new_symbol} already resolve to security "
                f"{survivor_id}; the rename is applied. Run "
                "`fafnir ingest symbol-changes` to record it as terminal."
            )

        effective = _rename_change_date(database, old_symbol, new_symbol, change_date)
        plan = repo.compare_securities(
            database, survivor_id=survivor_id, victim_id=victim_id
        )
        click.echo(f"{old_symbol} -> {new_symbol}, effective {effective}")
        _echo_merge_plan(plan)
        # Not in the plan's blockers: merge_security re-checks those for any merge,
        # and this one is about the rename, which only this command carries out.
        refusal = repo.rename_instrument_refusal(
            database,
            security_id=survivor_id,
            old_symbol=old_symbol,
            new_symbol=new_symbol,
            new_name=plan.victim_name,
        )
        if refusal:
            click.echo(f"BLOCKER: {refusal}", err=True)

        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if (plan.blockers or refusal) and not force:
            raise click.ClickException(
                "Refusing to merge -- see the blockers above. If you have read them "
                "and this is still one instrument, re-run with --force."
            )
        if not yes:
            click.confirm(
                f"Merge security {victim_id} ({new_symbol}) into {survivor_id} "
                f"({old_symbol}) and delete {victim_id}?",
                abort=True,
            )

        # merge_security re-runs compare_securities and raises on blockers. The plan
        # above already cleared them, so reaching this means the rows changed while
        # the confirmation sat open -- a nightly ingest landing a bar the survivor
        # holds differently is enough. Report it the way the guard would rather than
        # unwinding as a traceback; `security dedupe` catches the same exception.
        try:
            report = repo.merge_security(
                database, victim_id=victim_id, survivor_id=survivor_id, force=force
            )
        except repo.MergeRefused as exc:
            raise click.ClickException(
                f"{exc} -- the rows changed since the comparison above. Re-run to "
                "see the current one."
            ) from exc
        # The name the vendor will keep serving the old ticker under, kept on the
        # audit row as apply_symbol_change does: the next security-master load
        # overwrites it on the survivor, and repo.renamed_away_securities needs it
        # to decline that echo instead of minting a copy of the company.
        old_company_name = database.fetchval(
            "SELECT company_name FROM core.security WHERE security_id = %s",
            (survivor_id,),
        )
        # Only now does the ticker move: the merge is about identity, the retarget
        # is about the rename, and they carry different dates.
        repo.retarget_symbol(
            database,
            security_id=survivor_id,
            old_symbol=old_symbol,
            new_symbol=new_symbol,
            change_date=effective,
        )
        detail = {
            "old_symbol": old_symbol,
            "new_symbol": new_symbol,
            "merged_security_id": victim_id,
            "merged_by": resolved_by,
        }
        if old_company_name:
            detail["old_company_name"] = old_company_name
        repo.record_symbol_change(
            database,
            old_symbol=old_symbol,
            new_symbol=new_symbol,
            change_date=effective,
            status=repo.CHANGE_APPLIED,
            security_id=survivor_id,
            detail=detail,
        )
        # The survivor's corporate actions just changed, so its factors are stale by
        # construction. Recomputing here rather than telling the operator to is the
        # difference between a repair that finishes and one that leaves a wrong
        # adjusted series behind whenever the follow-up step is forgotten.
        adjustments.compute_for_security(database, survivor_id)

        flag_ids = repo.open_dq_flag_ids_for_record(
            database,
            check_name="symbol_change_conflict",
            record_key={"old_symbol": old_symbol, "new_symbol": new_symbol},
        )
        closed = []
        if flag_ids:
            closed = repo.resolve_dq_flags(
                database,
                repo.DqFilter(state="open", flag_ids=tuple(flag_ids)),
                note=note or f"merged duplicate {victim_id} into {survivor_id}",
                resolved_by=resolved_by,
            )
        database.commit()

    click.echo(
        f"Merged {report.bars_moved} bars "
        f"({report.bars_dropped} duplicates dropped), "
        f"{report.actions_moved} actions "
        f"({report.actions_dropped} duplicates dropped), "
        f"{report.flags_moved} flags "
        f"({report.flags_dropped} duplicates dropped)."
    )
    click.echo(
        f"Security {survivor_id} is now {new_symbol}; {victim_id} is gone. "
        "Adjustment factors recomputed."
    )
    click.echo(f"Resolved {_plural(len(closed), 'DQ flag')} as {resolved_by}.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


@security.command("dedupe")
@click.option("--symbol", help="One ticker only, instead of the whole master.")
@click.option(
    "--limit", type=int, default=0, help="Stop after this many tickers (0 = all)."
)
@click.option("--note", "-m", help="Why, kept on the DQ flags this closes.")
@click.option(
    "--by",
    "resolved_by",
    help="Who is closing them  [default: the OS user running the command]",
)
@click.option(
    "--dry-run", is_flag=True, help="Show what would be folded and change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_dedupe(ctx, symbol, limit, note, resolved_by, dry_run, yes):
    """Fold re-minted duplicate rows into the security that holds the history.

    \b
      fafnir security dedupe --dry-run
      fafnir security dedupe --symbol AAIC --dry-run
      fafnir security dedupe --limit 50 -m "re-mint cleanup" --yes

    FMP keeps serving a delisted name on the screener, and before
    `is_retired_listing` the master minted a fresh security_id for it every night.
    The row with the bars keeps them but loses the ticker -- each mint closes the
    previous xref period and the newest open period wins -- so `resolve_symbol`
    returns an empty shell with no CUSIP, no history and no delisting.

    The survivor is the row holding the bars, and among rows naming one company
    that is the only rule. A ticker is reported and skipped when its rows name
    different companies -- ticker reuse, where two rows is correct, or a rebrand --
    and when no row has bars or more than one does, which is reuse or a missed
    rename. All of those need `security merge-rename` and a human.

    Shells with nothing on them are folded; shells that accumulated duplicate
    corporate actions go through the same guarded merge `merge-rename` uses, which
    refuses on a populated identity mismatch or disagreeing OHLC.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    if resolved_by is None:
        resolved_by = _os_user()

    folded = merged = skipped = 0
    rows_deleted = 0
    # Survivors whose group came out clean. Only these get their flag closed: the
    # condition the flag describes is "this ticker has more than one row", and that
    # is only untrue for a ticker every duplicate of which actually went away.
    cleaned_ids: list[int] = []

    with Database(ctx.obj["config"].dsn) as database:
        groups = repo.duplicate_symbol_groups(database, symbol=symbol, limit=limit)
        if not groups:
            click.echo("No ticker is held by more than one security. Nothing to do.")
            return

        actionable = [g for g in groups if g.survivor_id is not None]
        blocked = [g for g in groups if g.survivor_id is None]
        victims = sum(len(g.victims) for g in actionable)

        click.echo(
            f"{_plural(len(groups), 'duplicated ticker')}: "
            f"{len(actionable)} with one history-holder ({victims} rows to fold), "
            f"{len(blocked)} needing review."
        )
        for g in blocked[:20]:
            click.echo(f"  SKIP {g.symbol}: {g.blocker}")
        if len(blocked) > 20:
            click.echo(f"  ... and {len(blocked) - 20} more skipped.")

        if dry_run:
            for g in actionable[:20]:
                keep = g.survivor_id
                detail = ", ".join(
                    f"{r.security_id}"
                    + ("+actions" if r.has_actions or r.has_factors else "")
                    for r in g.victims
                )
                click.echo(f"  {g.symbol}: keep {keep}, fold {detail}")
            if len(actionable) > 20:
                click.echo(f"  ... and {len(actionable) - 20} more tickers.")
            click.echo(
                f"Dry run: {_plural(victims, 'security row')} would be deleted "
                f"across {_plural(len(actionable), 'ticker')}. Nothing changed."
            )
            return

        if not actionable:
            click.echo("Nothing to fold.")
            return
        if not yes:
            click.confirm(
                f"Delete {_plural(victims, 'security row')} across "
                f"{_plural(len(actionable), 'ticker')}?",
                abort=True,
            )

        # Collected and printed after the commit: an echo from inside this loop is
        # a stdout write mid-transaction, and a closed pipe there rolls back every
        # fold already made (see dq_resolve).
        skip_lines: list[str] = []
        for g in actionable:
            survivor = g.survivor_id
            actions_moved = False
            left_behind = 0
            for victim in g.victims:
                if not victim.has_history:
                    if repo.fold_empty_security(
                        database, victim_id=victim.security_id, survivor_id=survivor
                    ):
                        folded += 1
                        rows_deleted += 1
                    else:
                        # The guard disagreed with what duplicate_symbol_groups
                        # read. Something wrote to the row between the two, so
                        # leave it and say so rather than reaching for the merge.
                        skipped += 1
                        left_behind += 1
                        skip_lines.append(
                            f"  SKIP {g.symbol} {victim.security_id}: gained "
                            "history since it was listed"
                        )
                    continue
                try:
                    report = repo.merge_security(
                        database, victim_id=victim.security_id, survivor_id=survivor
                    )
                except repo.MergeRefused as exc:
                    skipped += 1
                    left_behind += 1
                    skip_lines.append(f"  SKIP {g.symbol} {victim.security_id}: {exc}")
                    continue
                merged += 1
                rows_deleted += 1
                actions_moved = actions_moved or bool(report.actions_moved)

            repo.reopen_symbol_period(database, security_id=survivor, symbol=g.symbol)
            # Only when actions actually moved: recomputing for every survivor
            # would walk the whole master for no change.
            if actions_moved:
                adjustments.compute_for_security(database, survivor)
            if not left_behind:
                cleaned_ids.append(survivor)

        # Scoped to the survivors, never the bare check name: a bare filter closes
        # the flag for every duplicated ticker in the warehouse, including the ones
        # `--symbol`/`--limit` never looked at and the ones reported above as
        # needing review. Their duplicates are still there, and the operator would
        # have no list of what to reopen.
        closed: list[int] = []
        if cleaned_ids:
            closed = repo.resolve_dq_flags(
                database,
                repo.DqFilter(
                    state="open",
                    checks=("security_duplicate_identity",),
                    security_ids=tuple(cleaned_ids),
                ),
                note=note
                or (
                    f"Re-mint cleanup: folded {rows_deleted} duplicate security "
                    "rows into the row holding the bars."
                ),
                resolved_by=resolved_by,
            )
        database.commit()

    for line in skip_lines:
        click.echo(line)
    click.echo(
        f"Folded {folded} empty rows, merged {merged} rows carrying actions, "
        f"skipped {skipped}."
    )
    click.echo(f"Deleted {_plural(rows_deleted, 'security row')}.")
    click.echo(f"Resolved {_plural(len(closed), 'DQ flag')} as {resolved_by}.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


@security.command("merge")
@click.argument("victim_id", type=int)
@click.argument("survivor_id", type=int)
@click.option(
    "--note", "-m", help="Why these are one instrument. Kept on the flags it closes."
)
@click.option(
    "--by",
    "resolved_by",
    help="Who is merging them  [default: the OS user running the command]",
)
@click.option("--dry-run", is_flag=True, help="Show the comparison and change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.option(
    "--force",
    is_flag=True,
    help="Merge despite blockers. Read them first; they mean the rows disagree "
    "about what they describe.",
)
@click.option(
    "--across-vendors",
    is_flag=True,
    help="The survivor is the vendor-fed row and the victim FMP's row of the same "
    "company after a rename -- its re-mint on the new ticker, or its row left on "
    "the old one: identity from the vendor, the survivor's bars kept (operations.md).",
)
@click.option(
    "--unjoined",
    type=click.Choice(["refuse", "drop", "carry"]),
    default="refuse",
    show_default=True,
    help="With --across-vendors: what to do with bars only the victim holds that "
    "do not join the survivor's series (another scale).",
)
@click.option(
    "--registrant-changed",
    is_flag=True,
    help="With --across-vendors, for a victim on a former ticker: the vendor carries "
    "the victim's older registrant under the fed key (a SPAC before its merger), so "
    "the victim's CIK may differ where the vendor gives the key the survivor's.",
)
@click.option(
    "--rename-date",
    metavar="YYYY-MM-DD",
    help="With --across-vendors: date the rename the vendor's events do not -- the "
    "relist's move to the vendor's ticker, or the rename away from a victim's "
    "former ticker.",
)
@click.pass_context
def security_merge(
    ctx,
    victim_id,
    survivor_id,
    note,
    resolved_by,
    dry_run,
    yes,
    force,
    across_vendors,
    unjoined,
    registrant_changed,
    rename_date,
):
    """Fold one security row into another, by id, when both are one instrument.

    \b
      fafnir security merge 264310 18821 --dry-run
      fafnir security merge 264310 18821 -m "MAPP re-minted after the MATR rename" --yes

    VICTIM_ID is absorbed and deleted; SURVIVOR_ID keeps its id and gains anything
    the victim held that it did not. On the overlap the survivor wins.

    The two commands either side of this one each assume something about the pair.
    `security dedupe` groups by ticker, so it cannot see a duplicate that spans two
    of them -- a rename re-minted on the OLD ticker looks like an unrelated
    security. `security merge-rename` needs the old ticker to be live, because it
    is for a rename the sweep has not applied yet. Neither fits a duplicate that is
    simply a duplicate, which is what a re-mint leaves behind once the rename is
    already terminal.

    Naming both ids is the whole interface: this command will not guess which row
    is the keeper, because the guess it would make -- most bars -- is wrong exactly
    when it matters, on the pair where the newer row has been fed by the daily load
    and the older one holds the history.

    When the victim holds a ticker the survivor was renamed away from, the merge
    also records the victim's name on that rename, so the next security-master load
    declines the vendor's lingering entry instead of minting it again.

    Refuses on a populated identity mismatch (CUSIP/ISIN/CIK) or disagreeing OHLC.
    Run --dry-run first: the preview is the same comparison the guard reads.

    --across-vendors is for one company held twice after a rename: SURVIVOR_ID the
    row the vendor feeds, VICTIM_ID FMP's row of the same company. The guard reads
    the vendor's identity, the CIK and today's prices instead of the whole overlap,
    and the survivor's bars win the overlap. Two shapes:

    \b
    - the survivor inactive on the old ticker, the victim FMP's re-mint on the
      ticker the vendor lists it as: the survivor takes the victim's identifiers
      and is relisted on the vendor's ticker, in the same transaction
      (operations.md, "A fed security held inactive");
    - the survivor already on the vendor's ticker, the victim FMP's row left on a
      ticker the vendor's events rename the key away from (`vendor link`'s
      duplicate_of_linked): the survivor keeps its identifiers, and the victim's
      ticker period is recorded in its history up to the rename (operations.md,
      "An FMP row left on a former ticker").
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    if victim_id == survivor_id:
        raise click.ClickException("VICTIM_ID and SURVIVOR_ID are the same security.")
    if resolved_by is None:
        resolved_by = _os_user()
    if across_vendors:
        if force:
            raise click.ClickException(
                "--force does not apply across vendors: its guard is the evidence."
            )
        _security_merge_across_vendors(
            ctx,
            victim_id=victim_id,
            survivor_id=survivor_id,
            note=note,
            by=resolved_by,
            dry_run=dry_run,
            yes=yes,
            unjoined=unjoined,
            rename_date=_parse_date(rename_date) if rename_date else None,
            registrant_changed=registrant_changed,
        )
        return
    if unjoined != "refuse" or rename_date or registrant_changed:
        raise click.ClickException(
            "--unjoined, --rename-date and --registrant-changed need --across-vendors."
        )

    with Database(ctx.obj["config"].dsn) as database:
        rows = {
            int(r["security_id"]): r
            for r in database.fetchall(
                """
                SELECT security_id, primary_symbol, company_name, cusip, isin, cik,
                       is_actively_trading, delisted_date
                  FROM core.security WHERE security_id = ANY(%s)
                """,
                ([victim_id, survivor_id],),
            )
        }
        for sid in (victim_id, survivor_id):
            if sid not in rows:
                raise click.ClickException(f"No such security: {sid}")
        victim, survivor = rows[victim_id], rows[survivor_id]

        plan = repo.compare_securities(
            database, survivor_id=survivor_id, victim_id=victim_id
        )
        click.echo(
            f"{victim['primary_symbol']} ({victim['company_name']}) "
            f"-> {survivor['primary_symbol']} ({survivor['company_name']})"
        )
        _echo_merge_plan(plan)

        # compare_securities only reports a mismatch where BOTH sides carry the
        # field, which is right for deciding whether these are one instrument and
        # silent about the thing a merge destroys: an identifier only the victim
        # has goes with its row. The next security-master load rewrites the
        # survivor's attributes, but it will not rewrite them for a delisted
        # security the vendor has stopped serving.
        losing = [
            f
            for f in ("cusip", "isin", "cik")
            if victim[f] is not None and survivor[f] is None
        ]
        if losing:
            click.echo(
                "WARNING: the victim carries "
                + ", ".join(f"{f}={victim[f]!r}" for f in losing)
                + " and the survivor has none. Deleting the victim discards it.",
                err=True,
            )

        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if plan.blockers and not force:
            raise click.ClickException(
                "Refusing to merge -- see the blockers above. If you have read them "
                "and this is still one instrument, re-run with --force."
            )
        if not yes:
            click.confirm(
                f"Merge security {victim_id} into {survivor_id} and delete "
                f"{victim_id}?",
                abort=True,
            )

        # merge_security re-runs compare_securities and raises on blockers. The plan
        # above already cleared them, so reaching this means the rows changed while
        # the confirmation sat open -- a nightly ingest landing a bar the survivor
        # holds differently is enough. Report it the way the guard would rather than
        # unwinding as a traceback; `security dedupe` catches the same exception.
        try:
            report = repo.merge_security(
                database, victim_id=victim_id, survivor_id=survivor_id, force=force
            )
        except repo.MergeRefused as exc:
            raise click.ClickException(
                f"{exc} -- the rows changed since the comparison above. Re-run to "
                "see the current one."
            ) from exc
        # The survivor's corporate actions may have changed, which makes its factors
        # stale by construction. merge-rename recomputes for the same reason.
        adjustments.compute_for_security(database, survivor_id)

        # Close `security_duplicate_identity` only for a ticker that is now actually
        # single. The flag's condition is "this ticker has more than one row"; a
        # merge that leaves a third row behind has not made that untrue, and closing
        # it would free the slot for the next `dq run` to write it straight back.
        # Reported after the commit, not from inside the merge: a line printed
        # here is a write to stdout between the delete and the commit, and a
        # closed pipe at that moment rolls the whole merge back (see dq_resolve).
        closed, still_forked = _close_duplicate_identity(
            database,
            {victim["primary_symbol"], survivor["primary_symbol"]},
            note=note or f"merged duplicate {victim_id} into {survivor_id}",
            resolved_by=resolved_by,
        )
        database.commit()

    for line in still_forked:
        click.echo(line)
    click.echo(
        f"Moved {report.bars_moved} bars ({report.bars_dropped} duplicated), "
        f"{report.actions_moved} actions ({report.actions_dropped} duplicated), "
        f"{report.flags_moved} flags ({report.flags_dropped} duplicated)."
    )
    click.echo(f"Security {victim_id} is gone. Adjustment factors recomputed.")
    if report.plan.echo_of and report.plan.victim_name:
        click.echo(
            f"Recorded {report.plan.victim_name!r} as a name the vendor still lists "
            f"{report.plan.victim_symbol} under; the next security-master load "
            "declines it."
        )
    if closed:
        click.echo(f"Resolved {_plural(len(closed), 'DQ flag')} as {resolved_by}.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


def _close_duplicate_identity(database, symbols, *, note, resolved_by):
    """Close `security_duplicate_identity` only for a ticker that is now actually
    single. The flag's condition is "this ticker has more than one row"; a merge that
    leaves a third row behind has not made that untrue, and closing it would free
    the slot for the next `dq run` to write it straight back. Returns the closed ids
    and a line for each ticker still forked."""
    from fafnir.db import repository as repo

    closed: list[int] = []
    still_forked: list[str] = []
    for symbol in sorted(symbols):
        remaining = int(
            database.fetchval(
                "SELECT count(*) FROM core.security WHERE primary_symbol = %s",
                (symbol,),
            )
        )
        if remaining > 1:
            still_forked.append(
                f"{symbol} still has {remaining} rows; leaving its "
                "security_duplicate_identity flag open."
            )
            continue
        flag_ids = repo.open_dq_flag_ids_for_record(
            database,
            check_name="security_duplicate_identity",
            record_key={"symbol": symbol},
        )
        if flag_ids:
            closed += repo.resolve_dq_flags(
                database,
                repo.DqFilter(state="open", flag_ids=tuple(flag_ids)),
                note=note,
                resolved_by=resolved_by,
            )
    return closed, still_forked


def _echo_cross_vendor_plan(plan) -> None:
    """The evidence for a cross-vendor merge, in the order it should be read."""
    from fafnir.ingest import cross_vendor_merge as cvm

    b = plan.base
    click.echo(
        f"Survivor {b.survivor_id} ({b.survivor_symbol}): {b.survivor_bars} bars"
        + (
            f"; fed by {plan.vendor} {plan.vendor_key}, which it lists as "
            f"{plan.vendor_ticker}"
            if plan.vendor_key
            else ""
        )
    )
    click.echo(
        f"Victim   {b.victim_id} ({b.victim_symbol}): {b.victim_bars} bars, "
        f"{b.victim_actions} actions, {b.victim_flags} flags"
    )
    if plan.former is not None:
        day, old, new = plan.former.rename
        click.echo(
            f"Ticker   : {b.victim_symbol} is a former ticker of {plan.vendor_key}: "
            f"renamed {old} -> {new} on {day} ("
            + (
                f"{plan.vendor}'s events"
                if plan.former.dated_by == "events"
                else "--rename-date"
            )
            + "). The survivor keeps its own name and identifiers and is not relisted."
        )
        if plan.former.period is not None:
            sym, start, end = plan.former.period
            click.echo(f"           records {sym} {start}..{end} on the survivor")
        else:
            click.echo(
                f"           the survivor holds a {b.victim_symbol} period already"
            )
        if plan.former.survivor_from is not None:
            sym, was, now = plan.former.survivor_from
            click.echo(
                f"           the survivor's {sym} period starts {now} (was {was})"
            )
    for line in plan.identifier_notes:
        click.echo(f"Identifier differs (reported, not a blocker): {line}")
    for line in plan.remarks:
        click.echo(f"Note     : {line}")
    if plan.recent_sessions:
        click.echo(
            f"Today    : {plan.recent_agree} of the last {plan.recent_sessions} shared "
            f"sessions close within {cvm.RECENT_TOLERANCE:.0%} "
            f"(largest gap {plan.recent_max_dev:.2%})"
        )
    click.echo(
        f"Overlap  : {b.shared_days} shared sessions: {plan.same} identical, "
        f"{plan.within_1pct} within 1%, {plan.scaled} scaled, {plan.other} other. "
        "The survivor's bars are kept."
    )
    click.echo(
        f"Victim-only bars: {cvm.victim_dates_summary(plan.joined)} join the "
        f"survivor's series; {cvm.victim_dates_summary(plan.unjoined)} do not"
        + (
            f" ({plan.unjoined_policy})"
            if plan.unjoined and plan.unjoined_policy != cvm.UNJOINED_REFUSE
            else ""
        )
        + (
            f". Ratio where the histories meet: {plan.boundary_ratio:.4g}"
            if plan.boundary_ratio
            else ""
        )
    )
    click.echo(
        f"Actions  : the victim's {plan.victim_actions_from_first} from the "
        f"survivor's first bar ({plan.survivor_first}) are dropped; the survivor "
        f"holds {plan.survivor_actions_from_first} there."
    )
    moving_early = any(d < (plan.survivor_first or d) for d in plan.victim_dates)
    if plan.victim_splits_before and moving_early:
        _echo_wrapped(
            f"Note: the victim holds {plan.victim_splits_before} split(s) before the "
            "survivor's first bar, inside the bars it brings. Where the histories meet "
            "cannot show whether those bars are pre-adjusted for them: check them "
            "after the merge (`vendor correct --split-bearing --dry-run`)."
        )
    for line in plan.blockers:
        _echo_wrapped(f"BLOCKER: {line}")


def _security_merge_across_vendors(
    ctx,
    *,
    victim_id,
    survivor_id,
    note,
    by,
    dry_run,
    yes,
    unjoined,
    rename_date,
    registrant_changed=False,
):
    from fafnir.db import repository as repo
    from fafnir.ingest import cross_vendor_merge as cvm
    from fafnir.ingest import relist as rl
    from fafnir.ingest.runlog import RunLog

    note = note or (
        f"one company after a rename: {victim_id} folded into the vendor-fed "
        f"{survivor_id}"
    )
    with Database(ctx.obj["config"].dsn) as database:
        for sid in (victim_id, survivor_id):
            if not database.fetchval(
                "SELECT 1 FROM core.security WHERE security_id = %s", (sid,)
            ):
                raise click.ClickException(f"No such security: {sid}")
        plan = cvm.plan_cross_vendor_merge(
            database,
            victim_id=victim_id,
            survivor_id=survivor_id,
            unjoined=unjoined,
            rename_date=rename_date,
            registrant_changed=registrant_changed,
        )
        _echo_cross_vendor_plan(plan)
        if plan.blockers:
            raise click.ClickException("Nothing was changed.")

        def after(done) -> None:
            row = database.fetchone(
                "SELECT primary_symbol, is_actively_trading, delisted_date "
                "FROM core.security WHERE security_id = %s",
                (survivor_id,),
            )
            bars = database.fetchval(
                "SELECT count(*) FROM core.daily_price WHERE security_id = %s",
                (survivor_id,),
            )
            r = done.report
            click.echo(
                f"Moved {r.bars_moved} bars, {r.actions_moved} actions "
                f"({r.actions_dropped} dropped), {r.flags_moved} flags; security "
                f"{victim_id} deleted."
            )
            if done.relisted is not None and done.relisted.rename:
                day, old, new = done.relisted.rename
                click.echo(f"Relisted: {old} -> {new} on {day}")
            for what, symbol, start, end in done.periods:
                click.echo(
                    f"Ticker period {what}: {symbol} {start}..{end}"
                    if what == "recorded"
                    else f"Ticker period {what}: {symbol} now from {end} (was {start})"
                )
            click.echo(
                f"After: {row['primary_symbol']}, "
                f"{'trading' if row['is_actively_trading'] else 'inactive'}, "
                f"delisted {row['delisted_date'] or 'never'}, {bars} bars"
            )

        if dry_run:
            with database.conn.transaction(force_rollback=True):
                try:
                    done = cvm.apply_cross_vendor_merge(
                        database, plan, note=note, by=by, rename_date=rename_date
                    )
                except (repo.MergeRefused, rl.RelistRefused) as exc:
                    raise click.ClickException(f"Would fail: {exc}") from exc
                after(done)
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Merge {victim_id} into the {plan.vendor}-fed {survivor_id}, delete "
                f"{victim_id} and "
                + (
                    f"record {plan.base.victim_symbol} in {survivor_id}'s ticker "
                    "history?"
                    if plan.mode == cvm.MODE_FORMER
                    else f"relist {survivor_id} as {plan.vendor_ticker}?"
                ),
                abort=True,
            )
        with RunLog(
            database,
            source="operator",
            endpoint="security-merge-across-vendors",
            params={
                "victim_id": victim_id,
                "survivor_id": survivor_id,
                "victim_symbol": plan.base.victim_symbol,
                "survivor_symbol": plan.base.survivor_symbol,
                "vendor": plan.vendor,
                "vendor_key": plan.vendor_key,
                "note": note,
                "by": by,
                "mode": plan.mode,
                "unjoined": unjoined,
                "registrant_changed": registrant_changed,
                "remarks": plan.remarks,
                "overlap": {
                    "shared": plan.base.shared_days,
                    "identical": plan.same,
                    "within_1pct": plan.within_1pct,
                    "scaled": plan.scaled,
                    "other": plan.other,
                },
                "joined": len(plan.joined),
                "unjoined_bars": len(plan.unjoined),
                "identifier_notes": plan.identifier_notes,
            },
        ) as run:
            try:
                done = cvm.apply_cross_vendor_merge(
                    database, plan, note=note, by=by, rename_date=rename_date
                )
            except (repo.MergeRefused, rl.RelistRefused) as exc:
                raise click.ClickException(
                    f"{exc} -- it changed since the plan above. Re-run to see the "
                    "current one."
                ) from exc
            closed, still_forked = _close_duplicate_identity(
                database,
                {plan.base.victim_symbol, plan.base.survivor_symbol},
                note=note,
                resolved_by=by,
            )
            run.symbols_requested = 2
            run.rows_inserted = done.report.bars_moved
            run.params.update(
                bars_moved=done.report.bars_moved,
                actions_moved=done.report.actions_moved,
                actions_dropped=done.report.actions_dropped,
                identity_flags_resolved=done.identity_flags,
                identity_before=done.identity_before,
                identity_after=(
                    None if plan.mode == cvm.MODE_FORMER else plan.victim_identity
                ),
                duplicate_flags_resolved=closed,
                relisted=(
                    {
                        "date": done.relisted.rename[0],
                        "old": done.relisted.rename[1],
                        "new": done.relisted.rename[2],
                    }
                    if done.relisted is not None and done.relisted.rename
                    else None
                ),
                former_ticker=(
                    {
                        "rename": {
                            "date": plan.former.rename[0],
                            "old": plan.former.rename[1],
                            "new": plan.former.rename[2],
                        },
                        "dated_by": plan.former.dated_by,
                        "periods": [
                            {"what": w, "symbol": sym, "from": a, "to": b}
                            for w, sym, a, b in done.periods
                        ],
                    }
                    if plan.former is not None
                    else None
                ),
            )
            run_id = run.run_id
        after(done)
    for line in still_forked:
        click.echo(line)
    click.echo(f"ops.ingestion_run {run_id}. Adjustment factors recomputed.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


@security.command("venue-transfer")
@click.argument("security_id", type=int)
@click.option(
    "--venue",
    required=True,
    help="The listed US venue it trades on now, e.g. TXSE (Texas; never TSX, "
    "which is Toronto).",
)
@click.option(
    "--date",
    "moved_on",
    required=True,
    metavar="YYYY-MM-DD",
    help="Its first session on that venue.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence for the move. Required -- it is the whole record.",
)
@click.option("--by", "recorded_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_venue_transfer(
    ctx, security_id, venue, moved_on, note, recorded_by, dry_run, yes
):
    """Record that a security moved to another listed venue (ADR 0014).

    \b
      fafnir security venue-transfer 12441 --venue TXSE --date 2026-10-05 \\
          -m "NYSE->TXSE 2026-10-05 (Energy Transfer press release)" --dry-run

    For a security that moved and kept its ticker: ET and five others moved from
    the NYSE to the Texas Stock Exchange on 2026-10-05, FMP's delisted feed reported
    each as a delisting, and the sweep stamped them. Whether or not the sweep has
    stamped it:

    \b
      * a stamped delisting is reversed: listed again, and the ticker period it
        closed re-opened (the ticker never changed hands);
      * the venue is recorded as an override the nightly load keeps, with the
        security active, until FMP names a venue other than the one it left;
      * the delisting sweep's security_delisting_contradicted flag is accepted for
        each feed record the move settles, so the sweep declines it without
        asking; any security_inactive_but_trading flag is resolved;
      * an ops.ingestion_run row (source 'operator', endpoint
        'security-venue-transfer') holds the row before and after.

    Refuses a ticker another security now holds, and one the vendor has no bar for
    after --date: the dry run shows those bars. For a security another vendor
    feeds (ADR 0015), they are that vendor's stored bars with volume; otherwise
    FMP's price feed is asked (1 request). Never for a move to OTC,
    which is a delisting here: use `security delist`. The next nightly
    `ingest prices` resumes from the watermark, so the bars since load on their own.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import venue_transfer as vt
    from fafnir.ingest.delisted import CONTRADICTED_CHECK
    from fafnir.ingest.runlog import RunLog
    from fafnir.ingest.security_master import INACTIVE_BUT_TRADING_CHECK, ensure_venue

    cfg = ctx.obj["config"]
    if recorded_by is None:
        recorded_by = _os_user()
    moved = _parse_date(moved_on)

    with Database(cfg.dsn) as database:
        plan = vt.plan_venue_transfer(
            database, security_id=security_id, venue_code=venue, moved_on=moved
        )
        if plan.symbol is not None:
            click.echo(
                f"Security {security_id} {plan.symbol} ({plan.company_name or ''})"
            )
        if plan.refusals:
            for refusal in plan.refusals:
                _echo_wrapped(f"Refused: {refusal}")
            raise click.ClickException("Nothing was changed.")
        # A fed security's own stored bars when a vendor feeds it (#390); FMP's
        # price feed by ticker otherwise.
        evidence = vt.fed_bars_after(database, security_id, after=moved)
        if evidence is None:
            evidence = vt.vendor_bars_after(
                _fmp_client(cfg), plan.symbol, after=moved, today=dt.date.today()
            )

        stamped = plan.delisted_date is not None
        click.echo(f"  {'':<10} {'before':<12} after")
        click.echo(f"  {'listed':<10} {'no' if stamped else 'yes':<12} yes")
        click.echo(f"  {'active':<10} {'yes' if plan.active_before else 'no':<12} yes")
        click.echo(f"  {'delisted':<10} {str(plan.delisted_date or '-'):<12} -")
        click.echo(
            f"  {'venue':<10} {str(plan.exchange_before):<12} {plan.venue}, held "
            f"until the vendor names a venue other than {plan.left}"
        )
        for p in plan.periods:
            click.echo(
                f"Ticker period re-opened: {p['symbol']} {p['valid_from']}.."
                f"{p['valid_to']} -> {p['valid_from']}..open"
            )
        if evidence.bars:
            first, last = evidence.bars[0], evidence.bars[-1]
            volume = last.get("volume")
            click.echo(
                f"Vendor bars after {moved}: {len(evidence.bars)}, "
                f"{str(first.get('date'))[:10]}..{str(last.get('date'))[:10]}; the "
                f"latest close {last.get('close')} volume "
                + (
                    f"{volume:,.0f}"
                    if isinstance(volume, (int, float))
                    else str(volume)
                )
                + (f" ({evidence.source})" if evidence.fed_by else "")
            )
        if evidence.fed_by:
            click.echo(
                f"Prices: {evidence.fed_by} feeds it, and its nightly load goes on "
                "as before."
            )
        elif plan.watermark is not None:
            resume = plan.watermark - dt.timedelta(days=cfg.overlap_days)
            click.echo(
                f"Prices: watermark {plan.watermark}. The next nightly `ingest prices` "
                f"resumes from {resume} and loads the bars since."
            )
        else:
            click.echo(
                "Prices: no watermark. The next nightly `ingest prices` loads its "
                f"full history from {cfg.calendar_start_year}."
            )
        click.echo(
            "Feed records settled, which the sweep then declines without asking: "
            + ", ".join(f"{k['symbol']} {k['delisted_date']}" for k in plan.arm_keys)
        )
        if plan.open_contradictions or plan.open_inactive:
            click.echo(
                "Flags: "
                + ", ".join(
                    [f"accept {i}" for i in plan.open_contradictions]
                    + [f"resolve {i}" for i in plan.open_inactive]
                )
            )
        refusals = vt.evidence_refusals(evidence, symbol=plan.symbol, moved_on=moved)
        if refusals:
            for refusal in refusals:
                _echo_wrapped(f"Refused: {refusal}")
            raise click.ClickException("Nothing was changed.")
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Record {plan.symbol} ({security_id}) as moved to {plan.venue} on "
                f"{moved}?",
                abort=True,
            )

        flag_note = f"Moved to {plan.venue} on {moved}: {note}"
        # The RunLog row commits first, and its exit commits the change with the
        # outcome; nothing is printed in between (see security descope).
        with RunLog(
            database,
            source="operator",
            endpoint="security-venue-transfer",
            params={
                "security_id": security_id,
                "symbol": plan.symbol,
                "note": note,
                "by": recorded_by,
                "date": moved,
                "before": {
                    "is_actively_trading": plan.active_before,
                    "delisted_date": plan.delisted_date,
                    "exchange_code": plan.exchange_before,
                },
                "after": {
                    "is_actively_trading": True,
                    "delisted_date": None,
                    "exchange_code": plan.venue,
                    "venue_override_left": plan.left,
                },
                "periods_reopened": [
                    f"{p['symbol']} {p['valid_from']}..{p['valid_to']}"
                    for p in plan.periods
                ],
                "vendor_bars_after": len(evidence.bars),
                "vendor_bars_source": evidence.source,
                "feed_records_settled": plan.arm_keys,
            },
        ) as run:
            if stamped:
                try:
                    repo.reverse_delisting(
                        database,
                        security_id=security_id,
                        delisted_date=plan.delisted_date,
                        periods=plan.periods,
                    )
                except repo.VenueTransferRefused as exc:
                    raise click.ClickException(
                        f"{exc} -- it changed since the plan above. Re-run to see "
                        "the current one."
                    ) from exc
            ensure_venue(database, plan.venue)
            repo.record_venue_override(
                database, security_id=security_id, venue=plan.venue, left=plan.left
            )
            for key in plan.arm_keys:
                repo.add_dq_flag_once(
                    database,
                    check_name=CONTRADICTED_CHECK,
                    security_id=security_id,
                    table_name="core.security",
                    record_key=key,
                    detail={"recorded_by": "security venue-transfer"},
                    ingestion_run_id=run.run_id,
                )
            accepted = repo.accept_dq_flags(
                database,
                repo.DqFilter(
                    state="open",
                    checks=(CONTRADICTED_CHECK,),
                    security_ids=(security_id,),
                ),
                note=flag_note,
                accepted_by=recorded_by,
            )
            resolved = []
            if plan.open_inactive:
                resolved = repo.resolve_dq_flags(
                    database,
                    repo.DqFilter(
                        state="open",
                        checks=(INACTIVE_BUT_TRADING_CHECK,),
                        security_ids=(security_id,),
                    ),
                    note=flag_note,
                    resolved_by=recorded_by,
                )
            run.symbols_requested = 1
            run.params.update(flags_accepted=accepted, flags_resolved=resolved)
            run_id = run.run_id

    click.echo(
        f"Recorded {plan.symbol} ({security_id}) as moved to {plan.venue} on {moved}, "
        f"as {recorded_by} (ops.ingestion_run {run_id})."
    )
    click.echo(
        f"Accepted {_plural(len(accepted), 'feed record')} as this move"
        + (f"; resolved {_plural(len(resolved), 'DQ flag')}." if resolved else ".")
    )
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


@security.command("delist")
@click.argument("security_id", type=int)
@click.option(
    "--date",
    "delisted_on",
    required=True,
    metavar="YYYY-MM-DD",
    help="The delisting date to record.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why it is a delisting. Required -- it is the whole record.",
)
@click.option("--by", "delisted_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_delist(ctx, security_id, delisted_on, note, delisted_by, dry_run, yes):
    """Confirm a delisting the sweep declined (ADR 0014).

    \b
      fafnir security delist 4321 --date 2025-12-31 \\
          -m "Left the NYSE for OTCQX (issuer notice)" --dry-run

    The delisting sweep will not stamp a recent delisting the vendor still has
    bars after: it flags security_delisting_contradicted instead. That is right
    for a venue transfer (`security venue-transfer`) and wrong for a security that
    left this warehouse's scope while still trading, such as a move to OTC (GRP-UN,
    2025-12-31). This stamps it the way the sweep would: delisted on --date, the
    ticker's open period closed, every bar kept. Any operator venue override is
    cleared, and the contradiction and inactive-but-trading flags are resolved
    with the note. An ops.ingestion_run row (source 'operator', endpoint
    'security-delist') records it. Reversible with `security venue-transfer`.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import venue_transfer as vt
    from fafnir.ingest.delisted import CONTRADICTED_CHECK
    from fafnir.ingest.runlog import RunLog
    from fafnir.ingest.security_master import INACTIVE_BUT_TRADING_CHECK

    cfg = ctx.obj["config"]
    if delisted_by is None:
        delisted_by = _os_user()
    when = _parse_date(delisted_on)

    with Database(cfg.dsn) as database:
        plan = vt.plan_delist(database, security_id=security_id, delisted_on=when)
        if plan.symbol is not None:
            click.echo(
                f"Security {security_id} {plan.symbol} ({plan.company_name or ''}) on "
                f"{plan.exchange}"
            )
        if plan.refusals:
            for refusal in plan.refusals:
                _echo_wrapped(f"Refused: {refusal}")
            raise click.ClickException("Nothing was changed.")
        click.echo(f"Delisted on {when}; last stored bar {plan.last_bar or 'none'}.")
        for p in plan.periods:
            click.echo(f"Ticker period closed: {p['symbol']} {p['valid_from']}..")
        click.echo(
            "Flags resolved: " + (", ".join(map(str, plan.open_flags)) or "none open")
        )
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Stamp {plan.symbol} ({security_id}) delisted on {when}?", abort=True
            )

        with RunLog(
            database,
            source="operator",
            endpoint="security-delist",
            params={
                "security_id": security_id,
                "symbol": plan.symbol,
                "note": note,
                "by": delisted_by,
                "delisted_date": when,
                "exchange_code": plan.exchange,
                "last_bar": plan.last_bar,
            },
        ) as run:
            if not repo.mark_delisted(
                database, security_id=security_id, delisted_date=when
            ):
                raise click.ClickException(
                    f"{plan.symbol} ({security_id}) was delisted since the plan above. "
                    "Nothing was changed."
                )
            repo.clear_venue_override(database, security_id)
            resolved = []
            if plan.open_flags:
                resolved = repo.resolve_dq_flags(
                    database,
                    repo.DqFilter(
                        state="open",
                        checks=(CONTRADICTED_CHECK, INACTIVE_BUT_TRADING_CHECK),
                        security_ids=(security_id,),
                    ),
                    note=f"Delisted on {when}: {note}",
                    resolved_by=delisted_by,
                )
            run.symbols_requested = 1
            run.params["flags_resolved"] = resolved
            run_id = run.run_id

    click.echo(
        f"Delisted {plan.symbol} ({security_id}) on {when} as {delisted_by} "
        f"(ops.ingestion_run {run_id})."
    )
    if resolved:
        click.echo(f"Resolved {_plural(len(resolved), 'DQ flag')}.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


@security.command("freeze")
@click.option(
    "--unfed",
    is_flag=True,
    help="Every security no vendor feeds: FMP's, once [general] fmp_secondary is false.",
)
@click.option(
    "--note",
    "-m",
    help="Why the feed stopped  [default: the --unfed note]",
)
@click.option("--by", "frozen_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_freeze(ctx, unfed, note, frozen_by, dry_run, yes):
    """Mark the securities nothing feeds as frozen, not stale (ADR 0020).

    \b
      fafnir security freeze --unfed --dry-run
      fafnir security freeze --unfed --yes      # the night, while fmp_secondary is false

    Once [general] fmp_secondary is false the FMP loaders no longer run, and what
    FMP alone fed -- the mutual funds, and the names with no Sharadar link -- takes
    no new bar. Those securities still trade; the warehouse's copy of each stops at
    its last bar. This stamps that date on core.security.feed_frozen_on with --note,
    so the freshness check skips them instead of flagging each stale, `dq recheck
    --check stale` closes any flag already written, and `dq compare` and dorq
    judge them as not fed. Nothing else changes: is_actively_trading stays true,
    no bar is touched, the ticker stays open.

    Refuses --unfed while fmp_secondary is true: FMP still feeds them. Already
    marked securities are left as they are, so the night may run it every time.
    Undone by `security thaw`, and by a feeding link to another vendor.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest.runlog import RunLog

    cfg = ctx.obj["config"]
    if not unfed:
        raise click.UsageError("Say which securities: --unfed.")
    if cfg.primary_price_vendor == "sharadar" and cfg.fmp_secondary:
        raise click.ClickException(
            "[general] fmp_secondary is true: FMP still feeds these securities. "
            "Nothing was changed."
        )
    if cfg.primary_price_vendor != "sharadar":
        raise click.ClickException(
            "FMP is the primary vendor: nothing is unfed. Nothing was changed."
        )
    if frozen_by is None:
        frozen_by = _os_user()
    note = (note or repo.UNFED_FREEZE_NOTE).strip()
    if not note:
        raise click.UsageError("--note must say why.")

    with Database(cfg.dsn) as database:
        rows = repo.unfed_securities(database)
        funds = sum(1 for r in rows if r["is_fund"])
        click.echo(
            f"Unfed and not yet frozen: {_plural(len(rows), 'security', 'securities')} "
            f"({funds} funds, {len(rows) - funds} others)."
        )
        for r in rows[:10]:
            click.echo(
                f"  {r['security_id']:>8}  {r['primary_symbol']:<10} last bar "
                f"{r['last_bar'] or 'none'}  {r['company_name'] or ''}"
            )
        if len(rows) > 10:
            click.echo(f"  ... and {len(rows) - 10} more")
        if not rows:
            click.echo("Nothing to freeze.")
            return
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(f"Freeze {len(rows)} securities?", abort=True)

        ids = [int(r["security_id"]) for r in rows]
        with RunLog(
            database,
            source="operator",
            endpoint="security-freeze",
            params={"unfed": True, "note": note, "by": frozen_by},
        ) as run:
            frozen = repo.freeze_feed(database, ids, note=note)
            run.symbols_requested = len(ids)
            run.params["frozen"] = len(frozen)
            run.params["funds"] = funds
            run_id = run.run_id

    click.echo(
        f"Froze {_plural(len(frozen), 'security', 'securities')} as {frozen_by} "
        f"(ops.ingestion_run {run_id})."
    )
    click.echo("Open stale flags on them close with `fafnir dq recheck --check stale`.")


@security.command("thaw")
@click.argument("security_ids", type=int, nargs=-1)
@click.option(
    "--unfed",
    is_flag=True,
    help="Every security `freeze --unfed` marked (by its note).",
)
@click.option("--by", "thawed_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_thaw(ctx, security_ids, unfed, thawed_by, dry_run, yes):
    """Clear the frozen-feed marker (ADR 0020).

    \b
      fafnir security thaw --unfed --dry-run     # what `freeze --unfed` stamped
      fafnir security thaw 12232 --yes           # one security

    The marker comes off; the freshness check measures the security again from
    the next `dq run`. `vendor feed` and a feeding link clear it on their own, so
    this is for the other case: FMP feeding again ([general] fmp_secondary back
    to true, or a rollback to FMP mode; both nights do it themselves), or a
    marker stamped in error. With nothing to clear it says so and exits 0.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest.runlog import RunLog

    cfg = ctx.obj["config"]
    if unfed == bool(security_ids):
        raise click.UsageError("Give security ids, or --unfed; not both, not neither.")
    if thawed_by is None:
        thawed_by = _os_user()

    with Database(cfg.dsn) as database:
        rows = repo.frozen_securities(
            database,
            note=repo.UNFED_FREEZE_NOTE if unfed else None,
            security_ids=None if unfed else list(security_ids),
        )
        click.echo(f"Frozen: {_plural(len(rows), 'security', 'securities')}.")
        for r in rows[:10]:
            click.echo(
                f"  {r['security_id']:>8}  {r['primary_symbol']:<10} frozen on "
                f"{r['feed_frozen_on']}  {r['feed_frozen_note']}"
            )
        if len(rows) > 10:
            click.echo(f"  ... and {len(rows) - 10} more")
        if security_ids:
            missing = sorted(set(security_ids) - {int(r["security_id"]) for r in rows})
            for sid in missing:
                click.echo(f"  {sid:>8}  not frozen")
        if not rows:
            click.echo("Nothing to thaw.")
            return
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(f"Thaw {len(rows)} securities?", abort=True)

        ids = [int(r["security_id"]) for r in rows]
        with RunLog(
            database,
            source="operator",
            endpoint="security-thaw",
            params={"unfed": unfed, "security_ids": ids, "by": thawed_by},
        ) as run:
            thawed = repo.thaw_feed(database, ids)
            run.symbols_requested = len(ids)
            run.params["thawed"] = len(thawed)
            run_id = run.run_id

    click.echo(
        f"Thawed {_plural(len(thawed), 'security', 'securities')} as {thawed_by} "
        f"(ops.ingestion_run {run_id})."
    )


@security.command("set-cik")
@click.option("--security-id", type=int, required=True, help="The security.")
@click.option(
    "--cik", required=True, help="Its EDGAR CIK: one to ten digits, zero-padded here."
)
@click.option(
    "--note", "-m", required=True, help="The evidence (the filing that names it)."
)
@click.option("--by", "set_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_set_cik(ctx, security_id, cik, note, set_by, dry_run, yes):
    """Correct a security's master CIK, and keep the loaders from undoing it.

    \b
      fafnir security set-cik --security-id 13189 --cik 899749 \\
          -m "old Healthcare Realty: 10-K 0000950144-04-001618 is CIK 899749" --dry-run

    core.security.cik is what the vendor profile said; a ticker another registrant
    took later can leave the old row with the new holder's CIK. This writes the
    CIK and records it in ops.security_cik_change (0073), and from then on the FMP
    security-master load and a cross-vendor merge keep it. fafnir already reads the
    Sharadar row's CIK where one is linked (#319); this corrects the master's, which
    `duk ph cik:`, the MCP profile and `security_cik_conflict` read. Run `dq recheck
    --check security_cik_conflict` after it.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest.runlog import RunLog

    cfg = ctx.obj["config"]
    if set_by is None:
        set_by = _os_user()
    try:
        new = repo.normalize_cik(cik)
    except repo.OverrideRefused as e:
        raise click.ClickException(str(e))
    if not note.strip():
        raise click.UsageError("--note must say what the CIK rests on.")

    with Database(cfg.dsn) as database:
        row = database.fetchone(
            "SELECT primary_symbol, company_name, cik FROM core.security "
            "WHERE security_id = %s",
            (security_id,),
        )
        if row is None:
            raise click.ClickException(f"No security {security_id}.")
        if not database.fetchval(
            "SELECT to_regclass('ops.security_cik_change') IS NOT NULL"
        ):
            raise click.ClickException(
                "ops.security_cik_change is missing: apply migration 0073 "
                "(`fafnir db migrate`) first."
            )
        ident = repo.security_identities(database, [security_id]).get(security_id, {})
        click.echo(
            f"Security {security_id} {row['primary_symbol']} "
            f"({row['company_name']}): master CIK {row['cik'] or 'none'} -> {new}."
        )
        if ident.get("cik_source") == "sharadar":
            agree = "agrees" if ident["cik"] == new else "DIFFERS"
            click.echo(
                f"  Its Sharadar row's CIK is {ident['cik']} "
                f"({ident['company_name']}): {agree}."
            )
        held = repo.security_cik_changes(database, security_id=security_id)
        if held:
            h = held[0]
            click.echo(
                f"  Set before: {h['old_cik']} -> {h['new_cik']} by {h['created_by']} "
                f"on {h['created_at']:%Y-%m-%d} (change {h['change_id']})."
            )
        if row["cik"] and row["cik"].lstrip("0") == new.lstrip("0"):
            click.echo("Nothing to change: the security has that CIK.")
            return
        if dry_run:
            click.echo("Dry run: 1 security's CIK would change. Nothing changed.")
            return
        if not yes:
            click.confirm(f"Set security {security_id}'s CIK to {new}?", abort=True)
        with RunLog(
            database,
            source="operator",
            endpoint="security-set-cik",
            params={"security_id": security_id, "cik": new, "by": set_by},
        ) as run:
            change_id = repo.set_security_cik(
                database,
                security_id,
                new,
                note=note,
                created_by=set_by,
                ingestion_run_id=run.run_id,
            )
            run.symbols_requested = 1
            run_id = run.run_id

    click.echo(
        f"Set security {security_id}'s CIK to {new} as {set_by} "
        f"(ops.security_cik_change {change_id}, ops.ingestion_run {run_id}). "
        "Run `fafnir dq recheck --check security_cik_conflict` for the flag this "
        "settles."
    )


@security.command("relist")
@click.argument("security_id", type=int)
@click.option(
    "--rename-date",
    metavar="YYYY-MM-DD",
    help="Date the move to the vendor's ticker, when the vendor's events name no "
    "rename to it.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why it trades as the vendor says. Required -- it is the whole record.",
)
@click.option("--by", "recorded_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_relist(ctx, security_id, rename_date, note, recorded_by, dry_run, yes):
    """List a fed security trading again, on the vendor's current ticker (#125).

    \b
      fafnir security relist 21009 \\
          -m "Innovator's LVHB, renamed BUFF 2020-07-17; Sharadar feeds it" --dry-run

    For a security the vendor that feeds it lists as live, with its bars still
    arriving, that fafnir holds inactive: FMP called many renames delistings,
    and the cutover fed those rows by permaticker. `ingest sharadar-universe`
    flags each security_inactive_but_trading. This:

    \b
      * reverses a stamped delisting, or lists the row as trading again;
      * moves it to the vendor's ticker when that differs, dated by the vendor's
        rename event (or --rename-date), through the rename sweep's rules: an
        empty row on that ticker is folded in, a row with history refuses;
      * records the rename in core.symbol_change under the vendor, and resolves
        the security_inactive_but_trading flags and the rename's conflict flag;
      * writes an ops.ingestion_run row (source 'operator', endpoint
        'security-relist') with the row before and the rename.

    Refuses unless the vendor lists the key live and a bar arrived within five
    sessions of its newest price date. Refuses too while a
    security_delisting_contradicted flag is open, and for a same-ticker row the
    vendor lists on another venue: those are `security venue-transfer`'s or
    `security delist`'s (ADR 0014). No bar changes. `security delist` takes it
    back.
    """
    from fafnir.ingest import relist as rl
    from fafnir.ingest.runlog import RunLog

    cfg = ctx.obj["config"]
    if recorded_by is None:
        recorded_by = _os_user()
    renamed_on = _parse_date(rename_date) if rename_date else None

    with Database(cfg.dsn) as database:
        plan = rl.plan_relist(database, security_id=security_id, rename_date=renamed_on)
        if plan.symbol is not None:
            state = "inactive" if not plan.active_before else "trading"
            if plan.delisted_date:
                state += f", delisted {plan.delisted_date}"
            click.echo(
                f"Security {security_id} {plan.symbol} ({plan.company_name or ''}) on "
                f"{plan.exchange}: {state}"
            )
        if plan.vendor_key is not None:
            click.echo(
                f"Fed by {plan.vendor} {plan.vendor_key}: {plan.vendor_ticker}; "
                f"last traded {plan.last_traded or 'not this month'}, vendor's newest "
                f"{plan.vendor_newest or 'none'}"
            )
        if plan.refusals:
            for refusal in plan.refusals:
                _echo_wrapped(f"Refused: {refusal}")
            raise click.ClickException("Nothing was changed.")
        if plan.delisted_date:
            click.echo(f"Delisting reversed: {plan.delisted_date}")
        if plan.rename:
            day, old, new = plan.rename
            click.echo(f"Rename: {old} -> {new} on {day}")
            if plan.folds:
                click.echo(f"  folds empty security {plan.folds} on {new}")
            if plan.venue_differs:
                _echo_wrapped(
                    f"Note: {plan.vendor} lists {new} on {plan.vendor_exchange}, not "
                    f"{plan.exchange}. If it moved, record that with `security "
                    f"venue-transfer {security_id}` after this."
                )
        elif plan.periods:
            for p in plan.periods:
                click.echo(
                    f"Ticker period re-opened: {p['symbol']} {p['valid_from']}.."
                )
        click.echo(
            "Flags resolved: " + (", ".join(map(str, plan.open_flags)) or "none open")
        )

        if dry_run:
            with database.conn.transaction(force_rollback=True):
                try:
                    rl.apply_relist(database, plan, note=note, by=recorded_by)
                except rl.RelistRefused as exc:
                    raise click.ClickException(f"Would fail: {exc}") from exc
                after = rl._security(database, security_id)
            click.echo(
                f"After: {after['primary_symbol']}, "
                f"{'trading' if after['is_actively_trading'] else 'inactive'}, "
                f"delisted {after['delisted_date'] or 'never'}"
            )
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Relist {plan.symbol} ({security_id})"
                + (f" as {plan.rename[2]}" if plan.rename else "")
                + "?",
                abort=True,
            )

        with RunLog(
            database,
            source="operator",
            endpoint="security-relist",
            params={
                "security_id": security_id,
                "symbol": plan.symbol,
                "note": note,
                "by": recorded_by,
                "vendor": plan.vendor,
                "vendor_key": plan.vendor_key,
                "before": {
                    "primary_symbol": plan.symbol,
                    "is_actively_trading": plan.active_before,
                    "delisted_date": plan.delisted_date,
                },
                "rename": (
                    {
                        "date": plan.rename[0],
                        "old": plan.rename[1],
                        "new": plan.rename[2],
                    }
                    if plan.rename
                    else None
                ),
                "last_traded": plan.last_traded,
            },
        ) as run:
            try:
                done = rl.apply_relist(database, plan, note=note, by=recorded_by)
            except rl.RelistRefused as exc:
                raise click.ClickException(
                    f"{exc} -- it changed since the plan above. Re-run to see the "
                    "current one."
                ) from exc
            run.symbols_requested = 1
            run.params.update(
                flags_resolved=done.flags_resolved,
                conflicts_closed=done.conflicts_closed,
                folded=done.folded,
                periods_ended=done.periods_ended,
            )
            run_id = run.run_id

    click.echo(
        f"Relisted {plan.symbol} ({security_id})"
        + (f" as {plan.rename[2]} from {plan.rename[0]}" if plan.rename else "")
        + f", as {recorded_by} (ops.ingestion_run {run_id})."
    )
    if done.flags_resolved:
        click.echo(f"Resolved {_plural(len(done.flags_resolved), 'DQ flag')}.")
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


def _descope_verb(table: str, *, done: bool = False) -> str:
    """What a descope does to one footprint entry: an unresolved rename is
    dismissed, a rename record detached, every other row deleted.
    """
    from fafnir.db import repository as repo

    if table == repo.UNRESOLVED_RENAMES:
        return "dismissed" if done else "dismiss"
    if table == "core.symbol_change":
        return "detached" if done else "detach"
    return "deleted" if done else "delete"


@security.command("descope")
@click.option(
    "--kind",
    "kinds",
    multiple=True,
    type=click.Choice(INSTRUMENT_KINDS),
    help="Only this kind; repeatable. It must be one [general] exclude_instruments "
    "excludes  [default: every kind it excludes]",
)
@click.option(
    "--note",
    "-m",
    help="Why. Kept on the ops.ingestion_run row that audits the run, and on any "
    "rename it dismisses.",
)
@click.option(
    "--keep",
    "keep_symbols",
    multiple=True,
    metavar="SYMBOL",
    help="Keep this security although its kind is excluded; repeatable. For one "
    "that no longer lists -- a listed one is declared with `track add` instead. "
    "A SYMBOL matching nothing this run would remove is refused, so a typo cannot "
    "delete the security it meant to keep.",
)
@click.option("--by", "removed_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="List what would be removed; change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_descope(ctx, kinds, note, keep_symbols, removed_by, dry_run, yes):
    """Delete every security of an excluded instrument kind, with all its rows.

    \b
      fafnir security descope --dry-run
      fafnir security descope -m "ADR 0012: no warrants, rights or units" --yes

    For a scope decision (ADR 0012), never for a delisting: a security that stopped
    trading keeps its history. Deploy the release that stops `ingest securities`
    minting these first, or the next nightly load mints them straight back. For
    the same reason a --kind that [general] exclude_instruments does not exclude is
    refused.

    Candidates are classified by their ticker (and, for two ambiguous shapes, their
    name); see `fafnir.instruments.instrument_kind`. There are two ways to keep one:

    \b
      * a symbol in the declared universe (`fafnir track add`), for a ticker that
        still lists -- every future descope skips it too;
      * --keep SYMBOL, for this run, for one that no longer lists. Declaring a
        delisted ticker makes `ingest tracked` mint it again as a new security.

    Every --keep must name a security this run would otherwise remove; one that
    names nothing is refused before anything is read out or changed.

    IRREVERSIBLE. Bars, corporate actions, factors, profiles, ticker periods,
    watermarks, operator overrides and DQ flags go with each security, in one
    transaction. Rename records are kept, detached; a rename still in conflict that
    names one of them is dismissed, because removing either side changes what the
    nightly sweep would do with it. Take a backup first. The audit trail is a single
    ops.ingestion_run row (source 'operator', endpoint 'security-descope') naming
    every symbol removed.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest.runlog import RunLog

    cfg = ctx.obj["config"]
    excluded = _excluded_instruments(cfg)
    wanted = tuple(kinds) or excluded
    if not wanted:
        raise click.ClickException(
            "No instrument kind is excluded ([general] exclude_instruments is empty) "
            "and no --kind was given, so there is nothing to descope."
        )
    admitted = [k for k in wanted if k not in excluded]
    if admitted:
        raise click.ClickException(
            f"[general] exclude_instruments does not exclude {'/'.join(admitted)}, so "
            "`ingest securities` still mints them: the next nightly load would mint "
            "every one back under a new id and pull its full price history. Exclude "
            "the kind first."
        )
    if removed_by is None:
        removed_by = _os_user()

    with Database(cfg.dsn) as database:
        declared = {r["symbol"] for r in repo.list_tracked_symbols(database)}
        securities = database.fetchall(
            "SELECT security_id, primary_symbol, company_name, is_etf, is_fund,"
            " is_actively_trading, delisted_date, source FROM core.security"
            " ORDER BY primary_symbol, security_id"
        )
        selection = select_descope_candidates(
            securities, excluded=wanted, declared=declared, keep=keep_symbols
        )
        if selection.unmatched_keeps:
            raise click.ClickException(
                f"--keep {', '.join(selection.unmatched_keeps)} matches no "
                f"{'/'.join(wanted)} security this run would remove. Nothing was "
                "changed. Check the ticker: a misspelt --keep would have deleted the "
                "security it was meant to keep."
            )
        candidates = selection.candidates

        if selection.kept_declared:
            click.echo(
                "Kept, declared in ref.tracked_symbol: "
                + ", ".join(k["primary_symbol"] for k in selection.kept_declared)
            )
        if selection.kept_by_request:
            click.echo(
                "Kept, --keep: "
                + ", ".join(
                    f"{k['primary_symbol']} ({k['security_id']}, "
                    + (
                        f"delisted {k['delisted_date']}"
                        if k["delisted_date"]
                        else "listed"
                    )
                    + ")"
                    for k in selection.kept_by_request
                )
            )
        if not candidates:
            click.echo(f"No {'/'.join(wanted)} securities to descope.")
            return

        ids = [int(c["security_id"]) for c in candidates]
        footprint = repo.security_footprint(database, ids)
        renames = repo.unresolved_renames(database, ids)
        for c in candidates:
            click.echo(
                f"{c['security_id']:>8}  {c['primary_symbol']:<9} {c['kind']:<8} "
                f"{'active' if c['is_actively_trading'] else 'inactive':<8} "
                f"{c['company_name'] or ''}"
            )
        for r in renames:
            click.echo(
                f"Unresolved rename, dismissed with them: {r['old_symbol']} -> "
                f"{r['new_symbol']} ({r['change_date']})"
            )
        for kind in wanted:
            of_kind = [c for c in candidates if c["kind"] == kind]
            active = sum(1 for c in of_kind if c["is_actively_trading"])
            click.echo(f"{kind:<8} {len(of_kind):>6} securities ({active} active)")
        for table, count in footprint.items():
            click.echo(f"  {_descope_verb(table):<9} {count:>9} rows  {table}")

        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Delete these {len(ids)} securities and every row keyed to them? "
                "This cannot be undone.",
                abort=True,
            )
        # The RunLog row commits first (it is the record that the run happened, even
        # if the purge then fails), and its exit commits the purge with the outcome.
        # Nothing is printed between the deletes and that commit: a closed pipe there
        # would roll the purge back after the screen said it was done.
        with RunLog(
            database,
            source="operator",
            endpoint="security-descope",
            params={
                "kinds": list(wanted),
                "note": note,
                "by": removed_by,
                "securities": len(ids),
                "symbols": [c["primary_symbol"] for c in candidates],
                "security_ids": ids,
                "kept_declared": [k["primary_symbol"] for k in selection.kept_declared],
                "kept_by_option": [
                    k["primary_symbol"] for k in selection.kept_by_request
                ],
                "renames_dismissed": [
                    f"{r['old_symbol']}->{r['new_symbol']}@{r['change_date']}"
                    for r in renames
                ],
            },
        ) as run:
            removed = repo.purge_securities(
                database, ids, removed_by=removed_by, note=note
            )
            run.symbols_requested = len(ids)
            run_id = run.run_id

    for table, count in removed.items():
        click.echo(f"  {_descope_verb(table, done=True):<9} {count:>9} rows  {table}")
    click.echo(
        f"Descoped {len(ids)} securit{'y' if len(ids) == 1 else 'ies'} as {removed_by} "
        f"(ops.ingestion_run {run_id})."
    )
    click.echo("Run `fafnir db refresh-marts` to pick this up in the marts.")


# The minted destination's default asset type, in one place: the option's default and
# the "this describes a new security" check have to agree about what "not given" is.
_SPLIT_ASSET_TYPE_DEFAULT = "equity"


@security.command("split-history")
@click.option("--symbol", help="Source security by ticker.")
@click.option("--security-id", type=int, help="Source security by id (unambiguous).")
@click.option(
    "--from",
    "from_date",
    metavar="YYYY-MM-DD",
    help="First date to move  [default: the source's first bar]",
)
@click.option("--to", "to_date", metavar="YYYY-MM-DD", help="Last date to move.")
@click.option(
    "--new-symbol", help="Mint the destination under this ticker (usually the same)."
)
@click.option("--new-name", help="The old issuer's name, for the minted destination.")
@click.option(
    "--exchange", help="Venue of the minted destination  [default: the source's]"
)
@click.option(
    "--asset-type",
    type=click.Choice(["equity", "etf", "fund", "other"]),
    default=_SPLIT_ASSET_TYPE_DEFAULT,
    show_default=True,
    help="Asset type of the minted destination.",
)
@click.option(
    "--delisted-date",
    metavar="YYYY-MM-DD",
    help="Delisting date of the minted destination  [default: the last date moved]",
)
@click.option(
    "--into-security-id",
    type=int,
    help="Move into this existing security instead of minting one.",
)
@click.option(
    "--restore-deleted",
    is_flag=True,
    help="Also move bars in the range that `prices delete` removed from the source.",
)
@click.option(
    "--undo",
    is_flag=True,
    help="Put back what a split from --security-id into --into-security-id moved.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="How you know these are two issuers. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_split_history(
    ctx,
    symbol,
    security_id,
    from_date,
    to_date,
    new_symbol,
    new_name,
    exchange,
    asset_type,
    delisted_date,
    into_security_id,
    restore_deleted,
    undo,
    note,
    created_by,
    dry_run,
    yes,
):
    """Move one issuer's history off a row that holds two issuers.

    \b
      fafnir security split-history --security-id 6598 --to 2019-10-02 \\
          --new-symbol BID --new-name "Sotheby's" \\
          -m "Sotheby's to its 2019 take-private; Tribeca SPAC lists 2026-07-20" \\
          --dry-run
      fafnir security split-history --security-id 423773 --from 2020-11-13 \\
          --to 2021-06-10 --into-security-id 7027 --restore-deleted -m "..." --dry-run
      fafnir security split-history --security-id 6598 --into-security-id 900123 \\
          --undo -m "wrong boundary" --dry-run

    A reused ticker arrives from the vendor as one continuous history, and the
    loader stores all of it on the security that holds the ticker today. This moves
    the bars and corporate actions dated --from..--to to a security of their own:
    a new one (--new-symbol/--new-name, minted delisted with source = operator and
    a closed ticker period, and never fed by the vendor loaders), or an existing
    one (--into-security-id), where a session it already holds must carry the same
    OHLC or the split is refused.

    Every moved key stays suppressed on the source by an active 'delete' override,
    so the next load of the ticker's full history does not put it back. The
    suppression is for the vendor whose rows moved: a vendor linked to the source
    by its own key (Sharadar) still loads the source issuer's row for that key.
    DQ flags about a moved date follow it. Adjustment factors of both securities are
    recomputed in the same transaction.

    --undo reverses exactly what the split moved, read from those overrides, and
    deletes a minted destination left empty. It refuses while the source holds a
    row of its own on a moved key.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    created_by = created_by or _os_user()
    if not note.strip():
        raise click.ClickException("--note may not be blank.")
    if undo:
        if (
            any(
                v is not None
                for v in (
                    from_date,
                    to_date,
                    new_symbol,
                    new_name,
                    exchange,
                    delisted_date,
                )
            )
            or restore_deleted
        ):
            raise click.ClickException(
                "--undo reads what the split recorded; it takes only the source, "
                "--into-security-id and a note."
            )
        if into_security_id is None or (symbol is None and security_id is None):
            raise click.ClickException(
                "--undo needs the source (--security-id) and the destination "
                "(--into-security-id) of the split."
            )
        with Database(ctx.obj["config"].dsn) as database:
            sid, sym = _resolve_one_security(database, symbol, security_id)
            if not dry_run and not yes:
                click.confirm(
                    f"Undo the split from {sym} ({sid}) into {into_security_id}?",
                    abort=True,
                )
            try:
                report = repo.undo_history_split(
                    database,
                    source_id=sid,
                    destination_id=into_security_id,
                    note=note,
                    revoked_by=created_by,
                )
            except repo.OverrideRefused as exc:
                raise click.ClickException(str(exc)) from exc
            adjustments.compute_for_security(database, sid)
            if not report.destination_deleted:
                adjustments.compute_for_security(database, into_security_id)
            if dry_run:
                database.rollback()
            else:
                database.commit()
        click.echo(
            f"{_plural(report.bars_returned, 'bar')} and "
            f"{_plural(report.actions_returned, 'corporate action')} back on {sym} "
            f"({sid}); {_plural(report.bars_unrestored, 'restored bar')} taken off "
            f"{into_security_id} (their original deletes stand); "
            f"{_plural(report.flags_returned, 'flag')} returned."
        )
        if report.destination_deleted:
            click.echo(f"Security {into_security_id} was left empty and is deleted.")
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        click.echo(f"Undone as {created_by}.")
        return

    if to_date is None:
        raise click.ClickException("--to is required.")
    if (into_security_id is None) == (new_symbol is None):
        raise click.ClickException(
            "Give exactly one destination: --new-symbol (with --new-name) or "
            "--into-security-id."
        )
    if into_security_id is not None and (
        new_name or exchange or delisted_date or asset_type != _SPLIT_ASSET_TYPE_DEFAULT
    ):
        raise click.ClickException(
            "--new-name, --exchange, --delisted-date and --asset-type describe a new "
            "security; they do not apply with --into-security-id."
        )
    kwargs = dict(
        to_date=_parse_date(to_date),
        from_date=_parse_date(from_date),
        destination_id=into_security_id,
        new_symbol=new_symbol,
        new_name=new_name,
        exchange_code=exchange,
        asset_type=asset_type,
        delisted_date=_parse_date(delisted_date),
        restore_deleted=restore_deleted,
    )

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        try:
            plan = repo.plan_history_split(database, source_id=sid, **kwargs)
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        _echo_split_plan(plan)
        before = {s: _factor_summary(database, s) for s in (sid, into_security_id) if s}
        if not dry_run and not yes:
            click.confirm("Split this history off?", abort=True)
        try:
            report = repo.split_security_history(
                database, source_id=sid, note=note, created_by=created_by, **kwargs
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        dest = report.destination_id
        adjustments.compute_for_security(database, sid)
        adjustments.compute_for_security(database, dest)
        after_src = _factor_summary(database, sid)
        after_dest = _factor_summary(database, dest)
        if dry_run:
            database.rollback()
        else:
            database.commit()

    click.echo(
        f"Moved {_plural(report.bars_moved, 'bar')}, restored "
        f"{_plural(report.bars_restored, 'deleted bar')}, moved "
        f"{_plural(report.actions_moved, 'corporate action')} and "
        f"{_plural(report.flags_moved, 'DQ flag')} to security {dest}"
        + (
            f"; {report.bars_duplicate} bar(s) and {report.actions_duplicate} "
            "action(s) it already held were only removed from the source"
            if report.bars_duplicate or report.actions_duplicate
            else ""
        )
        + "."
    )
    click.echo(
        f"Security {sid} factors: {before.get(sid, 'no factors')} -> {after_src}."
    )
    click.echo(
        f"Security {dest} factors: {before.get(dest, 'no factors')} -> {after_dest}."
    )
    if dry_run:
        click.echo("Dry run: nothing changed.")
        return
    click.echo(
        f"Split recorded as {_plural(len(report.override_ids), 'override')} by "
        f"{created_by}. Undo: `fafnir security split-history --security-id {sid} "
        f"--into-security-id {dest} --undo -m ...`."
    )
    _echo_wrapped(
        "Run `fafnir dq recheck --check outlier --check gap --check sparse_coverage` "
        "for the flags this settles, then `fafnir db refresh-marts`."
    )


def _echo_split_plan(plan) -> None:
    """What a split would move, and the prices either side of each boundary."""
    if plan.new_security:
        n = plan.new_security
        target = (
            f"a new security {n['primary_symbol']} \"{n['company_name']}\" "
            f"({n['asset_type']}, {n['exchange_code'] or 'no venue'}, delisted "
            f"{n['delisted_date']}, source operator)"
        )
    else:
        target = f"security {plan.destination_id} ({plan.destination_symbol})"
    click.echo(
        f"{plan.source_symbol} (security {plan.source_id}): "
        f"{plan.first_date}..{plan.last_date} -> {target}"
    )
    click.echo(
        f"Moves {_plural(len(plan.bars), 'bar')}, "
        f"{_plural(len(plan.restorable), 'previously deleted bar')}, "
        f"{_plural(len(plan.actions), 'corporate action')} and "
        f"{_plural(plan.flags, 'DQ flag')}; the source keeps "
        f"{_plural(plan.remaining_bars, 'bar')}."
    )
    if plan.duplicate_bar_dates or plan.duplicate_action_keys:
        click.echo(
            f"Already held identically by the destination: "
            f"{_plural(len(plan.duplicate_bar_dates), 'bar')}, "
            f"{_plural(len(plan.duplicate_action_keys), 'action')}."
        )
    moved = sorted(
        [(b["trade_date"], b["close"]) for b in plan.bars]
        + [
            (dt.date.fromisoformat(str(r["trade_date"])[:10]), r.get("close"))
            for r in plan.restorable
        ]
    )
    if plan.bars_kept_before:
        b = plan.bars_kept_before
        click.echo(
            f"  kept    {b['trade_date']}  close {_fmt_num(b['close'])}  (source)"
        )
    if moved:
        click.echo(f"  moved   {moved[0][0]}  close {_fmt_num(moved[0][1])}")
        click.echo(f"  moved   {moved[-1][0]}  close {_fmt_num(moved[-1][1])}")
    if plan.bars_kept_after:
        b = plan.bars_kept_after
        click.echo(
            f"  kept    {b['trade_date']}  close {_fmt_num(b['close'])}  (source)"
        )


@security.command("dismiss-rename")
@click.argument("old_symbol")
@click.argument("new_symbol")
@click.option(
    "--change-date",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Dismiss only the row with this date  [default: every unapplied row for "
    "the pair]",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why this is not a real rename. Required -- a dismissal without a reason "
    "is the one thing nobody can audit later.",
)
@click.option(
    "--by", "dismissed_by", help="Who  [default: the OS user running the command]"
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def security_dismiss_rename(
    ctx, old_symbol, new_symbol, change_date, note, dismissed_by, yes
):
    """Record that a reported rename is not a rename, so the sweep stops retrying.

    \b
      fafnir security dismiss-rename QAU SCAU \\
          -m "pre-launch ticker shuffle; both listed 2026-08-04 and still trading"
      fafnir security dismiss-rename VBX USSX -m "feed emitted the change both ways"

    For the conflict that can never clear itself: both tickers belong to live
    securities that each keep trading, so no ordering of the sweep will ever free
    the target. Without this the rename re-conflicts every night in an
    error-severity queue.

    This changes no price data and merges nothing. If the rename is real but blocked
    by a duplicate, use `fafnir security merge-rename` instead -- reaching `applied`
    is a different fact from deciding the feed was wrong.
    """
    from fafnir.db import repository as repo

    old_symbol, new_symbol = old_symbol.strip().upper(), new_symbol.strip().upper()
    if dismissed_by is None:
        dismissed_by = _os_user()
    effective = None
    if change_date is not None:
        effective = change_date.date() if hasattr(change_date, "date") else change_date

    with Database(ctx.obj["config"].dsn) as database:
        if not yes:
            scope = f"dated {effective}" if effective else "every unapplied row"
            click.confirm(
                f"Dismiss the reported rename {old_symbol} -> {new_symbol} "
                f"({scope}) as not a real rename?",
                abort=True,
            )
        rows = repo.dismiss_symbol_change(
            database,
            old_symbol=old_symbol,
            new_symbol=new_symbol,
            change_date=effective,
            note=note,
            dismissed_by=dismissed_by,
        )
        if not rows:
            # Not an error: re-running a dismissal, or dismissing something a
            # colleague already settled, is a no-op. Say which, because "nothing
            # happened" reads as success and a typo looks identical.
            existing = database.fetchall(
                """
                SELECT change_date, status FROM core.symbol_change
                 WHERE old_symbol = %s AND new_symbol = %s
                 ORDER BY change_date DESC
                """,
                (old_symbol, new_symbol),
            )
            if not existing:
                raise click.ClickException(
                    f"No recorded rename {old_symbol} -> {new_symbol}. Check the "
                    "spelling against `fafnir dq list --detail "
                    "--check symbol_change_conflict`."
                )
            states = ", ".join(f"{r['change_date']}={r['status']}" for r in existing)
            click.echo(
                f"Nothing to dismiss: {old_symbol} -> {new_symbol} is already "
                f"terminal ({states})."
            )
            return

        flag_ids = repo.open_dq_flag_ids_for_record(
            database,
            check_name="symbol_change_conflict",
            record_key={"old_symbol": old_symbol, "new_symbol": new_symbol},
        )
        closed = []
        if flag_ids:
            closed = repo.resolve_dq_flags(
                database,
                repo.DqFilter(state="open", flag_ids=tuple(flag_ids)),
                note=note,
                resolved_by=dismissed_by,
            )
        database.commit()

    click.echo(
        f"Dismissed {_plural(len(rows), 'rename')} "
        f"({old_symbol} -> {new_symbol}) as {dismissed_by}."
    )
    click.echo(f"Resolved {_plural(len(closed), 'DQ flag')}.")
    click.echo("The nightly sweep will not retry this rename again.")


# ---------------------------------------------------------------------------
# Operator corrections: actions, prices, override (migration 0025)
# ---------------------------------------------------------------------------
def _resolve_one_security(database, symbol, security_id) -> tuple[int, str]:
    """``(security_id, primary_symbol)`` from exactly one of --symbol / --security-id.

    An id is the unambiguous form. A ticker resolves the way the loaders resolve one,
    which is the wrong row exactly when a ticker has been re-minted -- so the error
    for a missing security says to use the id.
    """
    from fafnir.db import repository as repo

    if (symbol is None) == (security_id is None):
        raise click.ClickException("Give exactly one of --symbol or --security-id.")
    if symbol is not None:
        security_id = repo.resolve_security_id(database, symbol.strip().upper())
        if security_id is None:
            raise click.ClickException(
                f"No security for {symbol.upper()}. Pass --security-id if the ticker "
                "has more than one row or has changed."
            )
    row = database.fetchone(
        "SELECT security_id, primary_symbol FROM core.security WHERE security_id = %s",
        (security_id,),
    )
    if row is None:
        raise click.ClickException(f"No such security: {security_id}")
    return int(row["security_id"]), row["primary_symbol"]


def _fmt_action_value(row) -> str:
    if row["action_type"] == "split":
        ratio = (
            f"{_fmt_num(row['split_numerator'])}:{_fmt_num(row['split_denominator'])}"
        )
        # A spin-off stored as a split (#283): a price factor, not a share change.
        return (
            f"{ratio} spin factor" if row.get("split_kind") == "spin_factor" else ratio
        )
    return _fmt_num(row["dividend_amount"])


def _fmt_num(value) -> str:
    """A NUMERIC without its storage padding: 10.000000 -> 10, 0.480000 -> 0.48."""
    from decimal import Decimal

    if value is None:
        return "-"
    text = format(Decimal(str(value)).normalize(), "f")
    return text


def _parse_split(value: str):
    from decimal import Decimal, InvalidOperation

    try:
        num, den = (Decimal(p.strip()) for p in value.split(":"))
    except (ValueError, InvalidOperation):
        raise click.BadParameter(
            f"{value!r} is not N:D -- a 2-for-1 split is 2:1, a 1-for-10 reverse "
            "split is 1:10.",
            param_hint="--split",
        )
    if num <= 0 or den <= 0:
        raise click.BadParameter(
            "both sides of a split must be positive.", param_hint="--split"
        )
    return num, den


def _factor_summary(database, security_id: int) -> str:
    row = database.fetchone(
        """
        SELECT count(*) AS n, min(cumulative_price_factor) AS lowest
          FROM core.adjustment_factor WHERE security_id = %s
        """,
        (security_id,),
    )
    if not row or not row["n"]:
        return "no factors"
    return (
        f"{_plural(int(row['n']), 'factor')}, lowest cumulative price factor "
        f"{float(row['lowest']):.6g}"
    )


def _echo_price_context(database, security_id: int, ex_date, split=None) -> None:
    """The raw closes either side of an ex-date, so a ratio can be checked by eye.

    A split's ex-date is the first session at the new share count, so the close
    before it and the close on it should differ by the ratio. Printed, never
    enforced: a split coinciding with a real move is still a split.
    """
    before = database.fetchone(
        """
        SELECT trade_date, close FROM core.daily_price
         WHERE security_id = %s AND trade_date < %s
         ORDER BY trade_date DESC LIMIT 1
        """,
        (security_id, ex_date),
    )
    on = database.fetchone(
        """
        SELECT trade_date, close FROM core.daily_price
         WHERE security_id = %s AND trade_date >= %s
         ORDER BY trade_date LIMIT 1
        """,
        (security_id, ex_date),
    )
    if not before or not on or not before["close"]:
        click.echo("Raw closes: no bar on both sides of the ex-date to compare.")
        return
    move = float(on["close"]) / float(before["close"])
    line = (
        f"Raw close {_fmt_num(before['close'])} on {before['trade_date']} -> "
        f"{_fmt_num(on['close'])} on {on['trade_date']} (x{move:.4g})"
    )
    if split is not None:
        line += f"; a {_fmt_num(split[0])}:{_fmt_num(split[1])} split implies " + (
            f"x{float(split[1]) / float(split[0]):.4g}"
        )
    click.echo(line + ".")


_OVERRIDE_HINT = (
    "Run `fafnir dq recheck --check outlier` for the flags this settles, then "
    "`fafnir db refresh-marts`."
)

# Why an edit is made (ops.operator_override.reason, migration 0028). Only a
# data_error is exported as a label: a scope removal (CELG-RI) or bookkeeping is
# not a statement that the vendor's row was wrong.
_reason_option = click.option(
    "--reason",
    type=click.Choice(["data_error", "out_of_scope", "cleanup"]),
    default="data_error",
    show_default=True,
    help="Why: the row was wrong (data_error), the security does not belong "
    "(out_of_scope), or bookkeeping (cleanup). Only data_error becomes a label.",
)


@main.group()
def actions():
    """Correct corporate actions the vendor has wrong or missing.

    Every change is recorded in ops.operator_override with its note, and the
    loaders honour it: a deleted action is not re-inserted by the next sweep or
    reconciliation, and an added one is not overwritten or reported as drift.
    `fafnir override list` shows the record; `fafnir override revoke` undoes one.
    """


@actions.command("list")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option(
    "--type", "action_type", type=click.Choice(["split", "dividend"]), help="One kind."
)
@click.option("--from", "from_date", metavar="YYYY-MM-DD", help="Ex-date on or after.")
@click.option("--to", "to_date", metavar="YYYY-MM-DD", help="Ex-date on or before.")
@click.pass_context
def actions_list(ctx, symbol, security_id, action_type, from_date, to_date):
    """Show a security's corporate actions, with the ids the other commands take.

    \b
      fafnir actions list --symbol KEEX --type split
      fafnir actions list --security-id 420196 --from 2026-08-01
    """
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        rows = repo.list_corporate_actions(
            database,
            sid,
            action_type=action_type,
            from_date=_parse_date(from_date),
            to_date=_parse_date(to_date),
        )
        overrides = repo.list_operator_overrides(database, security_id=sid)

    click.echo(f"{sym} (security {sid})")
    if not rows:
        click.echo("No corporate actions match.")
    _echo_table(
        ["ID", "EX_DATE", "TYPE", "VALUE", "SOURCE", "LOADED"],
        [
            [
                str(r["corporate_action_id"]),
                str(r["ex_date"]),
                r["action_type"],
                _fmt_action_value(r),
                r["source"],
                _fmt_stamp(r["loaded_at"]),
            ]
            for r in rows
        ],
        right=(0,),
    )
    if overrides:
        click.echo(
            f"{_plural(len(overrides), 'active override')} on this security: "
            f"`fafnir override list --security-id {sid}`."
        )


@actions.command("add")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option("--ex-date", required=True, metavar="YYYY-MM-DD", help="The ex-date.")
@click.option(
    "--split", "split_ratio", metavar="N:D", help="A split: 2:1 forward, 1:10 reverse."
)
@click.option("--dividend", metavar="AMOUNT", help="A cash dividend per share.")
@click.option(
    "--spin-factor",
    is_flag=True,
    help="The --split is a spin-off's total-return factor (spin-as-split), not a "
    "share split: it adjusts prices, and no share count or volume.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence the feed is wrong. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def actions_add(
    ctx,
    symbol,
    security_id,
    ex_date,
    split_ratio,
    dividend,
    spin_factor,
    note,
    created_by,
    reason,
    dry_run,
    yes,
):
    """Add a corporate action the feed never reported.

    \b
      fafnir actions add --symbol OSCX --ex-date 2026-09-03 --split 1:3 \\
          -m "price 102.55 -> 38.35 on 2026-09-03 on normal volume; FMP has no split" \\
          --dry-run

    The row is stored with source = operator. The loaders never overwrite it and the
    reconciliation does not report it as withdrawn, so it survives every nightly.
    Adjustment factors are recomputed in the same transaction.

    A key that already holds a row of the same kind is refused: delete that row
    first, so the record says what was replaced. To move a misdated action use
    `fafnir actions redate`.

    A spin-off is a split row carrying its total-return factor (doc/operations.md,
    "A spin-off is a split row"); --spin-factor marks it as one, so the market cap,
    the factor panel and adjusted volume do not read it as a share change:

    \b
      fafnir actions add --security-id 14556 --ex-date 2007-03-27 --split 224278:100000 \\
          --spin-factor -m "<filing, prices, formula>" --dry-run

    A spin factor may share its ex-date with a share split (#392): a reverse split
    and a spin-off on one day are the split row, kind shares, and this one beside
    it. For ENOV's 1-for-3 and ESAB on 2022-04-05:

    \b
      fafnir actions kind 552001 --shares -m "Colfax 1-for-3 (8-K)"
      fafnir actions add --security-id 13992 --ex-date 2022-04-05 \\
          --split 163707:100000 --spin-factor \\
          -m "ESAB, 1 per post-split share; 70.45 / (70.45 + 44.88)" --dry-run
    """
    from decimal import Decimal, InvalidOperation

    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    if (split_ratio is None) == (dividend is None):
        raise click.ClickException("Give exactly one of --split or --dividend.")
    if spin_factor and split_ratio is None:
        raise click.ClickException("--spin-factor marks a --split.")
    split = _parse_split(split_ratio) if split_ratio else None
    amount = None
    if dividend is not None:
        try:
            amount = Decimal(dividend)
        except InvalidOperation:
            raise click.BadParameter(
                f"{dividend!r} is not a number.", param_hint="--dividend"
            )
    ex = _parse_date(ex_date)
    created_by = created_by or _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        kind = "split" if split else "dividend"
        value = f"{_fmt_num(split[0])}:{_fmt_num(split[1])}" if split else amount
        if spin_factor:
            value = f"{value} spin factor"
        click.echo(f"{sym} (security {sid}): add {kind} {value} on {ex}")
        _echo_price_context(database, sid, ex, split)
        before = _factor_summary(database, sid)
        if not dry_run and not yes:
            click.confirm(f"Add this {kind}?", abort=True)
        try:
            action_id, override_id = repo.add_operator_action(
                database,
                security_id=sid,
                action_type=kind,
                ex_date=ex,
                split_numerator=split[0] if split else None,
                split_denominator=split[1] if split else None,
                dividend_amount=amount,
                note=note,
                created_by=created_by,
                reason=reason,
                split_kind=(
                    repo.SPLIT_KIND_SPIN if spin_factor else repo.SPLIT_KIND_SHARES
                ),
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        adjustments.compute_for_security(database, sid)
        after = _factor_summary(database, sid)
        if dry_run:
            database.rollback()
            click.echo(f"Factors: {before} -> {after}.")
            click.echo("Dry run: nothing changed.")
            return
        database.commit()

    click.echo(
        f"Added corporate action {action_id} (override {override_id}) as {created_by}."
    )
    click.echo(f"Factors: {before} -> {after}.")
    click.echo(_OVERRIDE_HINT)


@actions.command("delete")
@click.argument("action_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why the feed's row is wrong. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def actions_delete(ctx, action_ids, note, created_by, reason, dry_run, yes):
    """Delete corporate actions by id, and keep the feed from putting them back.

    \b
      fafnir actions list --symbol KEEX --type split
      fafnir actions delete 820263 --dry-run \\
          -m "duplicate of the 09-09 4:1 split, loaded at its pre-announced date"

    The row as it stood is kept in ops.operator_override, and while that override
    is active the calendar sweep and the reconciliation set the vendor's copy aside
    instead of re-inserting it. Adjustment factors are recomputed in the same
    transaction.

    To undo a row an operator added, use `fafnir override revoke` instead: deleting
    it here would also suppress the key against the vendor.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    created_by = created_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        rows = []
        for aid in dict.fromkeys(action_ids):
            row = repo.corporate_action_by_id(database, aid)
            if row is None:
                raise click.ClickException(f"No corporate action {aid}.")
            rows.append(row)
        _echo_table(
            ["ID", "SYMBOL", "SECURITY", "EX_DATE", "TYPE", "VALUE", "SOURCE"],
            [
                [
                    str(r["corporate_action_id"]),
                    r["primary_symbol"],
                    str(r["security_id"]),
                    str(r["ex_date"]),
                    r["action_type"],
                    _fmt_action_value(r),
                    r["source"],
                ]
                for r in rows
            ],
            right=(0, 2),
        )
        securities = list(dict.fromkeys(int(r["security_id"]) for r in rows))
        before = {sid: _factor_summary(database, sid) for sid in securities}
        if not dry_run and not yes:
            click.confirm(
                f"Delete {_plural(len(rows), 'corporate action')} and suppress "
                "their keys?",
                abort=True,
            )
        override_ids = []
        try:
            for r in rows:
                override_ids.append(
                    repo.delete_operator_action(
                        database,
                        corporate_action_id=int(r["corporate_action_id"]),
                        note=note,
                        created_by=created_by,
                        reason=reason,
                    )
                )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        for sid in securities:
            adjustments.compute_for_security(database, sid)
        after = {sid: _factor_summary(database, sid) for sid in securities}
        if dry_run:
            database.rollback()
            for sid in securities:
                click.echo(f"Security {sid} factors: {before[sid]} -> {after[sid]}.")
            click.echo(
                f"Dry run: {_plural(len(rows), 'corporate action')} would be deleted. "
                "Nothing changed."
            )
            return
        database.commit()

    click.echo(
        f"Deleted {_plural(len(rows), 'corporate action')} as {created_by} "
        f"(overrides {', '.join(map(str, override_ids))})."
    )
    for sid in securities:
        click.echo(f"Security {sid} factors: {before[sid]} -> {after[sid]}.")
    click.echo(_OVERRIDE_HINT)


@actions.command("redate")
@click.argument("action_id", type=int)
@click.option(
    "--ex-date", required=True, metavar="YYYY-MM-DD", help="The correct ex-date."
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence for the correct date. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def actions_redate(ctx, action_id, ex_date, note, created_by, reason, dry_run, yes):
    """Move a misdated corporate action to its real ex-date.

    \b
      fafnir actions redate 3637912 --ex-date 2026-09-03 \\
          -m "price halves 09-02 -> 09-03 on 2x volume; feed dates it 09-09" --dry-run

    Recorded as two overrides that name each other: a delete of the old date, which
    keeps the feed's misdated copy from coming back, and an operator row at the new
    one. Revoke both to undo it. Adjustment factors are recomputed in the same
    transaction.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    new_date = _parse_date(ex_date)
    created_by = created_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        row = repo.corporate_action_by_id(database, action_id)
        if row is None:
            raise click.ClickException(f"No corporate action {action_id}.")
        sid = int(row["security_id"])
        split = (
            (row["split_numerator"], row["split_denominator"])
            if row["action_type"] == "split"
            else None
        )
        click.echo(
            f"{row['primary_symbol']} (security {sid}): {row['action_type']} "
            f"{_fmt_action_value(row)} from {row['ex_date']} to {new_date}"
        )
        click.echo("At the current date:")
        _echo_price_context(database, sid, row["ex_date"], split)
        click.echo("At the new date:")
        _echo_price_context(database, sid, new_date, split)
        before = _factor_summary(database, sid)
        if not dry_run and not yes:
            click.confirm("Re-date it?", abort=True)
        try:
            new_id, delete_id, add_id = repo.redate_operator_action(
                database,
                corporate_action_id=action_id,
                new_ex_date=new_date,
                note=note,
                created_by=created_by,
                reason=reason,
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        adjustments.compute_for_security(database, sid)
        after = _factor_summary(database, sid)
        if dry_run:
            database.rollback()
            click.echo(f"Factors: {before} -> {after}.")
            click.echo("Dry run: nothing changed.")
            return
        database.commit()

    click.echo(
        f"Re-dated as corporate action {new_id} (overrides {delete_id} and {add_id}) "
        f"as {created_by}."
    )
    click.echo(f"Factors: {before} -> {after}.")
    click.echo(_OVERRIDE_HINT)


_KIND_HINT = (
    "Run `fafnir db refresh-marts`: the market cap and the factor panel read the "
    "kind on their next refresh."
)


def _apply_kinds(database, changes, *, created_by) -> list[tuple[dict, int]]:
    """Set each ``(row, kind, basis, evidence, note)`` and recompute the factors of
    the securities touched (adjusted volume reads the kind). Returns the rows
    changed, with their change ids."""
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    done = []
    for row, kind, basis, evidence, note in changes:
        change_id = repo.set_split_kind(
            database,
            corporate_action_id=int(row["corporate_action_id"]),
            kind=kind,
            basis=basis,
            note=note,
            created_by=created_by,
            evidence=evidence,
        )
        if change_id is not None:
            done.append((row, change_id))
    for sid in dict.fromkeys(int(r["security_id"]) for r, _ in done):
        adjustments.compute_for_security(database, sid)
    return done


@actions.command("kind")
@click.argument("action_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.option(
    "--spin-factor",
    "kind",
    flag_value="spin_factor",
    help="A spin-off's total-return factor stored as a split.",
)
@click.option(
    "--shares", "kind", flag_value="shares", help="A share split (the default kind)."
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence: the filing, the spun-off company, the prices. Required.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def actions_kind(ctx, action_ids, kind, note, created_by, dry_run, yes):
    """Say whether split rows are share splits or spin factors (#283).

    \b
      fafnir actions list --symbol VHI --type split
      fafnir actions kind 589630 --spin-factor \\
          -m "TIMET distribution, Valhi 8-K 2007-03-27; ratio is 1/total-return factor" \\
          --dry-run

    A spin factor adjusts prices as a split does, and changes no share count: the
    market cap, the factor panel and adjusted volume skip it. The ratio, source and
    load lineage are left alone, so the loaders and the reconciliation see the row
    they wrote. Each change is recorded in ops.split_kind_change; adjustment factors
    are recomputed in the same transaction. `fafnir actions mark-spins` marks the
    rows the warehouse's own evidence names.
    """
    from fafnir.db import repository as repo

    if kind is None:
        raise click.ClickException("Give one of --spin-factor or --shares.")
    created_by = created_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        rows = []
        for aid in dict.fromkeys(action_ids):
            row = repo.corporate_action_by_id(database, aid)
            if row is None:
                raise click.ClickException(f"No corporate action {aid}.")
            if row["action_type"] != "split":
                raise click.ClickException(
                    f"Corporate action {aid} is a {row['action_type']}: only a split "
                    "has a kind."
                )
            rows.append(row)
        _echo_table(
            ["ID", "SYMBOL", "SECURITY", "EX_DATE", "VALUE", "SOURCE"],
            [
                [
                    str(r["corporate_action_id"]),
                    r["primary_symbol"],
                    str(r["security_id"]),
                    str(r["ex_date"]),
                    _fmt_action_value(r),
                    r["source"],
                ]
                for r in rows
            ],
            right=(0, 2),
        )
        pending = [r for r in rows if r["split_kind"] != kind]
        if not pending:
            click.echo(f"Nothing to change: every row is already {kind}.")
            return
        if not dry_run and not yes:
            click.confirm(f"Mark {_plural(len(pending), 'split')} {kind}?", abort=True)
        try:
            done = _apply_kinds(
                database,
                [(r, kind, "operator", {}, note) for r in pending],
                created_by=created_by,
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if dry_run:
            database.rollback()
            click.echo(
                f"Dry run: {_plural(len(done), 'split')} would be marked {kind}. "
                "Nothing changed."
            )
            return
        database.commit()
    click.echo(
        f"Marked {_plural(len(done), 'split')} {kind} as {created_by} (changes "
        f"{', '.join(str(c) for _, c in done)})."
    )
    click.echo(_KIND_HINT)


def _spin_event_text(event) -> str:
    if not event:
        return ""
    party = event.get("contra_ticker") or event.get("contra_name") or "?"
    value = event.get("value")
    return f"{event['action']} {party} {event['event_date']}" + (
        f" ({_fmt_num(value)})" if value is not None else ""
    )


def _mark_note(candidate) -> str:
    """The record of one rule's marking: what the evidence was."""
    if candidate["basis"] == "operator_note":
        return (
            "actions mark-spins: operator's add (override "
            f"{candidate['noted']['override_id']}) names a spin-off"
        )
    return (
        "actions mark-spins: Sharadar ACTIONS "
        f"{_spin_event_text(candidate['event'])} on the ex-date"
    )


#: What a candidate's ``reason`` (repository.spin_factor_candidates) says.
_SPIN_REASON_TEXT = {
    "reverse_split": "round reverse: a share split",
    "combined": "spin folded in: split in two",
}


@actions.command("mark-spins")
@click.option("--symbol", help="One security by ticker.")
@click.option("--security-id", type=int, help="One security by id.")
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    help="Also list the candidates no rule marks (a ratio with a side of 1,000 or "
    "more, a spin-off within 7 days, or a reverse ratio on a spin-off's date), for "
    "classifying by hand.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="List what would be marked; change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def actions_mark_spins(ctx, symbol, security_id, show_all, created_by, dry_run, yes):
    """Mark the split rows the warehouse's own evidence says are spin factors (#283).

    \b
      fafnir actions mark-spins --dry-run --all
      fafnir actions mark-spins

    Two rules, each recorded as its basis in ops.split_kind_change:

    \b
      operator_note     an operator's split whose add names a spin-off in its note
                        (the spin-as-split repairs: HON, NVRI, CTVA, VHI);
      sharadar_spinoff  an FMP split on the ex-date of a spin-off in Sharadar's
                        ACTIONS (spinoff, spinoffdividend) of the security's key,
                        whose ratio is above 1, as a spin factor's is.

    A ratio below 1 on a spin-off's date is a share consolidation (#384): a round
    one (1:2, 1:3) is the date's share split, and any other is a vendor's product
    of the consolidation and the spin factor, which an operator splits into two
    rows on the date (#392). Neither is marked. A row whose kind an operator set
    with `fafnir actions kind` is never a candidate again.

    Every other candidate stays a share split until an operator classifies it with
    `fafnir actions kind`: the ratio's shape cannot tell a spin factor from an odd
    split or a stock dividend (21:20 is a share change). --all lists them, with the
    nearest spin-off event and why a spin-off date's row was not marked. Rows an
    earlier run marked that the rule no longer would are listed for re-checking.
    Re-running marks only what is new. Adjustment factors are recomputed in the
    same transaction; then `fafnir db refresh-marts`.
    """
    from fafnir.db import repository as repo

    created_by = created_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        sid = None
        if symbol or security_id:
            sid, _ = _resolve_one_security(database, symbol, security_id)
        found = repo.spin_factor_candidates(database, security_id=sid)
        marked = [c for c in found if c["basis"] is not None]
        left = [c for c in found if c["basis"] is None]

        def table(rows):
            _echo_table(
                [
                    "ID",
                    "SYMBOL",
                    "SECURITY",
                    "EX_DATE",
                    "SPLIT",
                    "SOURCE",
                    "BASIS",
                    "EVIDENCE",
                ],
                [
                    [
                        str(c["corporate_action_id"]),
                        c["primary_symbol"],
                        str(c["security_id"]),
                        str(c["ex_date"]),
                        f"{_fmt_num(c['split_numerator'])}:"
                        f"{_fmt_num(c['split_denominator'])}",
                        c["source"],
                        c["basis"] or "-",
                        (
                            f"override {c['noted']['override_id']}"
                            if c["basis"] == "operator_note"
                            else _spin_event_text(c["event"])
                            + (
                                f"; {_SPIN_REASON_TEXT[c['reason']]}"
                                if c.get("reason")
                                else ""
                            )
                        ),
                    ]
                    for c in rows
                ],
                right=(0, 2),
            )

        click.echo(f"{_plural(len(marked), 'split')} a rule marks as a spin factor.")
        if marked:
            table(marked)
        shared = [c for c in marked if c["dividend_same_day"]]
        if shared:
            click.echo(
                f"{_plural(len(shared), 'of them shares', 'of them share')} an ex-date "
                "with a cash dividend, whose adjusted prices before it move: the "
                "dividend is valued against the raw prior close, not re-based by the "
                'ratio (doc/operations.md, "Marking spin factors").'
            )
        click.echo(
            f"{_plural(len(left), 'other candidate')} left as share splits"
            + (":" if show_all and left else " (--all lists them).")
        )
        if show_all and left:
            table(left)
        recheck = repo.spin_factors_to_recheck(database, security_id=sid)
        if recheck:
            click.echo(
                f"{_plural(len(recheck), 'split')} marked spin_factor by an earlier "
                "run, on a spin-off's date, with a ratio below 1: a share "
                "consolidation, which the rule no longer marks (#384). Re-check each "
                "and set it with `fafnir actions kind --shares`; a spin-off whose "
                "value the row does not carry is then added beside it with `actions "
                "add --spin-factor` (#392):"
            )
            _echo_table(
                ["ID", "SYMBOL", "SECURITY", "EX_DATE", "SPLIT", "MARKED BY", "WHY"],
                [
                    [
                        str(r["corporate_action_id"]),
                        r["primary_symbol"],
                        str(r["security_id"]),
                        str(r["ex_date"]),
                        f"{_fmt_num(r['split_numerator'])}:"
                        f"{_fmt_num(r['split_denominator'])}",
                        f"change {r['change_id']}",
                        _SPIN_REASON_TEXT[r["reason"]],
                    ]
                    for r in recheck
                ],
                right=(0, 2),
            )
        if not marked:
            return
        if dry_run:
            click.echo("Dry run: nothing changed.")
            return
        if not yes:
            click.confirm(
                f"Mark {_plural(len(marked), 'split')} spin_factor?", abort=True
            )
        changes = [
            (
                c,
                repo.SPLIT_KIND_SPIN,
                c["basis"],
                {"event": c["event"], "noted": c["noted"]},
                _mark_note(c),
            )
            for c in marked
        ]
        done = _apply_kinds(database, changes, created_by=created_by)
        database.commit()
    click.echo(
        f"Marked {_plural(len(done), 'split')} spin_factor as {created_by}, on "
        f"{_plural(len({int(r['security_id']) for r, _ in done}), 'security', 'securities')}."
    )
    click.echo(_KIND_HINT)


@main.group()
def prices():
    """Remove bars the vendor has wrong. See `fafnir actions` for the record kept."""


@prices.command("delete")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option(
    "--date",
    "dates",
    multiple=True,
    metavar="YYYY-MM-DD",
    help="A bar to delete. Repeatable.",
)
@click.option(
    "--non-session",
    is_flag=True,
    help="Every stored bar dated on a day the security's venue was closed.",
)
@click.option("--from", "from_date", metavar="YYYY-MM-DD", help="With --non-session.")
@click.option("--to", "to_date", metavar="YYYY-MM-DD", help="With --non-session.")
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why the bars are wrong. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def prices_delete(
    ctx,
    symbol,
    security_id,
    dates,
    non_session,
    from_date,
    to_date,
    note,
    created_by,
    reason,
    dry_run,
    yes,
):
    """Delete bars, and keep the price loader from putting them back.

    \b
      fafnir prices delete --symbol MMSRX --non-session -m "weekend NAV echoes" --dry-run
      fafnir prices delete --symbol OSCX --date 2026-09-08 \\
          -m "stale pre-split print: 120.87 on 348 shares between 38.36 and 36.97"

    Non-session bars are what the loader already sets aside on arrival; this removes
    the ones stored before it did. A bar on a real session is different: removing it
    leaves a hole `fafnir dq run` reports as a gap, and while the override is active
    the loader will not fill it -- delete a session bar only when no bar is better
    than the one stored, and accept the gap that follows.

    Each bar as it stood is kept in ops.operator_override. Adjustment factors are
    recomputed when the security has corporate actions, because a dividend is valued
    against the close before it.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments
    from fafnir.ingest import daily_price as dp

    if not dates and not non_session:
        raise click.ClickException("Nothing selected. Pass --date or --non-session.")
    if (from_date or to_date) and not non_session:
        raise click.ClickException("--from/--to narrow --non-session only.")
    created_by = created_by or _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        reasons: dict = {}
        for d in dates:
            reasons[_parse_date(d)] = "requested"
        if non_session:
            stored = database.fetchall(
                """
                SELECT trade_date FROM core.daily_price
                 WHERE security_id = %s
                   AND trade_date >= COALESCE(%s::date, DATE '1900-01-01')
                   AND trade_date <= COALESCE(%s::date, DATE '9999-12-31')
                """,
                (sid, _parse_date(from_date), _parse_date(to_date)),
            )
            profile = repo.security_price_profile(database, sid) or {}
            for d in dp.non_session_dates(
                database,
                profile.get("exchange_code"),
                [r["trade_date"] for r in stored],
            ):
                reasons.setdefault(d, "non-session")

        bars = {
            r["trade_date"]: r
            for r in database.fetchall(
                """
                SELECT trade_date, open, high, low, close, volume
                  FROM core.daily_price
                 WHERE security_id = %s AND trade_date = ANY(%s)
                """,
                (sid, list(reasons)),
            )
        }
        missing = sorted(d for d in reasons if d not in bars)
        click.echo(f"{sym} (security {sid})")
        _echo_table(
            ["TRADE_DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "WHY"],
            [
                [
                    str(d),
                    _fmt_num(b["open"]),
                    _fmt_num(b["high"]),
                    _fmt_num(b["low"]),
                    _fmt_num(b["close"]),
                    str(b["volume"]),
                    reasons[d],
                ]
                for d, b in sorted(bars.items())
            ],
            right=(1, 2, 3, 4, 5),
        )
        for d in missing:
            click.echo(f"No stored bar on {d}; skipping it.")
        if not bars:
            click.echo("Nothing to delete.")
            return
        written = repo.active_price_adds(database, sid, list(bars))
        if written:
            edits = sorted({w["edit"] for w in written.values()})
            raise click.ClickException(
                f"{_plural(len(written), 'bar')} of these "
                f"({', '.join(str(d) for d in sorted(written)[:5])}"
                f"{', ...' if len(written) > 5 else ''}) were written by `fafnir prices "
                f"shift|rescale` (edit {', '.join(map(str, edits))}). Deleting one "
                "would leave its edit half-undone; undo the edit with "
                f"`fafnir override revoke {edits[0]}` instead."
            )
        sessions = sorted(d for d in bars if reasons[d] == "requested")
        if sessions:
            _echo_wrapped(
                f"{_plural(len(sessions), 'bar')} requested by date. Any that falls "
                "on an open session becomes a gap for `fafnir dq run`, and the loader "
                "will not refill it while the override is active."
            )
        has_actions = bool(
            database.fetchval(
                "SELECT EXISTS (SELECT 1 FROM core.corporate_action "
                "WHERE security_id = %s)",
                (sid,),
            )
        )
        if not dry_run and not yes:
            click.confirm(f"Delete {_plural(len(bars), 'bar')}?", abort=True)
        try:
            override_ids = repo.delete_operator_bars(
                database,
                security_id=sid,
                trade_dates=list(bars),
                note=note,
                created_by=created_by,
                reason=reason,
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if has_actions:
            adjustments.compute_for_security(database, sid)
        if dry_run:
            database.rollback()
            click.echo(
                f"Dry run: {_plural(len(override_ids), 'bar')} would be deleted. "
                "Nothing changed."
            )
            return
        database.commit()

    click.echo(f"Deleted {_plural(len(override_ids), 'bar')} as {created_by}.")
    if has_actions:
        click.echo("Adjustment factors recomputed.")
    click.echo(_OVERRIDE_HINT)


_BAR_EDIT_HINT = (
    "Run `fafnir dq recheck --check outlier --check gap` for the flags this settles, "
    "then `fafnir db refresh-marts`."
)


def _range_option_dates(from_date, to_date):
    start, end = _parse_date(from_date), _parse_date(to_date)
    if start > end:
        raise click.BadParameter(
            f"--from {start} is after --to {end}.", param_hint="--from"
        )
    return start, end


def _factor_option(value: str, hint: str):
    from fafnir.ingest import price_edits

    try:
        return price_edits.parse_factor(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint=hint)


def _echo_plan_refusals(plan) -> None:
    for note in plan.notes:
        _echo_wrapped(f"Note: {note}")
    if plan.refusals:
        for refusal in plan.refusals:
            _echo_wrapped(f"Refused: {refusal}")
        raise click.ClickException(
            f"The {plan.kind} was refused ({_plural(len(plan.refusals), 'reason')} "
            "above). Nothing changed."
        )


def _has_actions(database, security_id: int) -> bool:
    return bool(
        database.fetchval(
            "SELECT EXISTS (SELECT 1 FROM core.corporate_action WHERE security_id = %s)",
            (security_id,),
        )
    )


@prices.command("rescale")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option(
    "--from", "from_date", required=True, metavar="YYYY-MM-DD", help="First bar."
)
@click.option("--to", "to_date", required=True, metavar="YYYY-MM-DD", help="Last bar.")
@click.option(
    "--factor",
    required=True,
    metavar="F",
    help="Multiply open/high/low/close/vwap by F: 20, 0.05 or 1/20.",
)
@click.option(
    "--volume-factor",
    default="1",
    show_default=True,
    metavar="V",
    help="Multiply volume by V (rounded to a whole share).",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence for the factor. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def prices_rescale(
    ctx,
    symbol,
    security_id,
    from_date,
    to_date,
    factor,
    volume_factor,
    note,
    created_by,
    reason,
    dry_run,
    yes,
):
    """Re-scale a block of bars the vendor stores at the wrong scale.

    \b
      fafnir prices rescale --symbol EQC --from 1990-01-02 --to 1997-10-16 \\
          --factor 20 --volume-factor 1/20 \\
          -m "pre-1997-10-17 bars are 1/20 of the traded price; volume ~20x" --dry-run

    Every bar in the range is replaced by a copy with its prices multiplied by
    --factor and its volume by --volume-factor. Each is recorded as a delete of the
    vendor's bar (kept whole, so the edit can be undone exactly) and an operator bar
    in its place, and the price loader sets the vendor's copy of those dates aside
    from then on. The dry run prints the closes either side of both ends of the
    range, before and after, so the factor can be checked against the sessions it
    has to join.

    A bar the loader would refuse -- a price below the column's resolution, past its
    range, or a range the rounding would flatten -- refuses the whole edit, naming
    the dates. So does a bar an operator already edited: revoke that edit first.

    When the vendor also fabricated a split to match the wrong scale (HUN, 2014),
    delete it with `fafnir actions delete` as part of the same repair, or the
    adjusted series applies the scale twice. Adjustment factors are recomputed.
    Undo with `fafnir override revoke`, which restores the vendor's bars.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments, price_edits

    start, end = _range_option_dates(from_date, to_date)
    price_factor = _factor_option(factor, "--factor")
    vol_factor = _factor_option(volume_factor, "--volume-factor")
    created_by = created_by or _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        plan = price_edits.plan_rescale(
            database, sid, start, end, price_factor, vol_factor
        )
        n = len(plan.changes)
        click.echo(
            f"{sym} (security {sid}): rescale {_plural(n, 'bar')} {start}..{end}, "
            f"prices x{_fmt_num(price_factor)}, volume x{_fmt_num(vol_factor)}"
        )
        for line in price_edits.boundary_lines(database, plan):
            click.echo(line)
        _echo_plan_refusals(plan)
        has_actions = _has_actions(database, sid)
        before = _factor_summary(database, sid) if has_actions else None
        if not dry_run and not yes:
            click.confirm(f"Rescale {_plural(n, 'bar')}?", abort=True)
        try:
            edit_id, override_ids, _ = price_edits.apply_plan(
                database, plan, note=note, created_by=created_by, reason=reason
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if has_actions:
            adjustments.compute_for_security(database, sid)
            after = _factor_summary(database, sid)
        if dry_run:
            database.rollback()
            if has_actions:
                click.echo(f"Factors: {before} -> {after}.")
            click.echo(
                f"Dry run: {_plural(n, 'bar')} would be rescaled. Nothing changed."
            )
            return
        database.commit()

    click.echo(
        f"Rescaled {_plural(n, 'bar')} as {created_by} (edit {edit_id}, "
        f"{_plural(len(override_ids), 'override')})."
    )
    if has_actions:
        click.echo(f"Factors: {before} -> {after}.")
    click.echo(f"Undo with `fafnir override revoke {edit_id}`. " + _BAR_EDIT_HINT)


@prices.command("fund-seams")
@click.option("--symbol", help="One security by ticker.")
@click.option("--security-id", type=int, help="One security by id.")
@click.option(
    "--asset-type",
    "asset_types",
    multiple=True,
    type=click.Choice(["fund", "etf", "equity", "other"]),
    help="The securities to read (repeatable)  [default: fund]",
)
@click.option(
    "--verdict",
    "verdicts",
    multiple=True,
    type=click.Choice(["seam", "raw", "adjusted_throughout", "mixed", "unclear"]),
    help="Show only these verdicts (repeatable).",
)
@click.option("--limit", type=int, default=0, help="Stop after N classified.")
@click.option("--json", "as_json", is_flag=True, help="One JSON object per line.")
@click.pass_context
def prices_fund_seams(ctx, symbol, security_id, asset_types, verdicts, limit, as_json):
    """Find funds whose FMP NAV is distribution-adjusted before a seam (#381).

    \b
      fafnir prices fund-seams --verdict seam
      fafnir prices fund-seams --symbol CGOAX

    Reads only. A fund's verdict is `seam` when its closes are off the cent (FMP's
    six-decimal adjusted NAV) up to one date and whole cents after it, and its
    large distributions' ex-date drops agree: adjusted-like before the seam,
    raw-like after. `raw` has no close off the cent. `adjusted_throughout`,
    `mixed` and `unclear` are left for an operator. A `seam` fund is repaired with
    `fafnir prices unadjust-fund`. Every fund with an FMP close off the cent is
    read, once: on the host, a few minutes.
    """
    import json

    from fafnir.ingest import fund_nav

    with Database(ctx.obj["config"].dsn) as database:
        sid = None
        if symbol or security_id:
            sid, _ = _resolve_one_security(database, symbol, security_id)
        found = fund_nav.find_seams(
            database,
            asset_types=asset_types or fund_nav.DEFAULT_ASSET_TYPES,
            security_id=sid,
            limit=limit,
        )
        if sid is not None and not found:
            seam = fund_nav.classify_security(database, sid)
            found = [seam] if seam is not None else []
    shown = [f for f in found if not verdicts or f.verdict in verdicts]
    if as_json:
        for f in shown:
            click.echo(json.dumps(f.as_dict()))
        return
    counts: dict = {}
    for f in found:
        counts[f.verdict] = counts.get(f.verdict, 0) + 1
    click.echo(
        f"{_plural(len(found), 'security', 'securities')} classified: "
        + (", ".join(f"{n} {v}" for v, n in sorted(counts.items())) or "none")
        + "."
    )
    if not shown:
        return

    def drops(d: dict) -> str:
        return f"{d.get('adjusted', 0)}/{d.get('raw', 0)}" if d else "-"

    _echo_table(
        [
            "SECURITY",
            "SYMBOL",
            "VERDICT",
            "SEAM",
            "BEFORE",
            "OFF CENT",
            "AFTER",
            "ADJ/RAW BEFORE",
            "ADJ/RAW AFTER",
        ],
        [
            [
                str(f.security_id),
                f.symbol,
                f.verdict,
                str(f.seam or "-"),
                str(f.adjusted_bars),
                f"{float(f.off_cent_share):.1%}" if f.off_cent_share else "-",
                str(f.raw_bars),
                drops(f.drops_before),
                drops(f.drops_after),
            ]
            for f in shown
        ],
        right=(0, 4, 5, 6),
    )


@prices.command("unadjust-fund")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option(
    "--all-seams",
    is_flag=True,
    help="Every fund `prices fund-seams` gives verdict seam, one edit each.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence: the seam, and the raw NAV checked against. Required.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def prices_unadjust_fund(
    ctx, symbol, security_id, all_seams, note, created_by, reason, dry_run, yes
):
    """Rebuild a fund's raw NAV before the seam where FMP's adjusted NAV ends (#381).

    \b
      fafnir prices unadjust-fund --symbol CGOAX \\
          -m "FMP adjusted NAV before 2021-12-07; checked against Yahoo's raw close" \\
          --dry-run
      fafnir prices unadjust-fund --all-seams -m "#381" --dry-run

    Each bar before the seam is divided by FMP's distribution factors from its date
    to the seam (close_ex / (close_ex + amount) per distribution) and rounded to the
    cent; volume is unchanged. The dry run prints the multiplier on the first bar,
    the join at the seam, and the ex-date drops once repaired, which should be
    raw-like. Check a sample against an outside raw NAV before writing.

    It is a bar edit, as `prices rescale` is: the vendor's bars are kept whole in
    ops.operator_override, the price loader sets them aside, and `fafnir override
    revoke <edit>` restores them. Adjustment factors are recomputed. With
    --all-seams each fund is its own edit and is committed as it is written, so a
    stopped run is resumed by running it again (a repaired fund is `raw`).
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments, fund_nav, price_edits

    if all_seams == bool(symbol or security_id):
        raise click.ClickException(
            "Give one of --symbol, --security-id or --all-seams."
        )
    created_by = created_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        if all_seams:
            seams = [f for f in fund_nav.find_seams(database) if f.verdict == "seam"]
        else:
            sid, _ = _resolve_one_security(database, symbol, security_id)
            one = fund_nav.classify_security(database, sid)
            if one is None:
                raise click.ClickException(f"Security {sid} has no stored bars.")
            seams = [one]
        if not seams:
            click.echo("No fund has verdict seam: nothing to unadjust.")
            return
        if all_seams and not dry_run and not yes:
            click.confirm(
                f"Unadjust {_plural(len(seams), 'fund')}, one edit each?", abort=True
            )
        written = bars = refused = 0
        for seam in seams:
            plan = fund_nav.plan_unadjust(database, seam.security_id, seam)
            n = len(plan.changes)
            click.echo(
                f"{seam.symbol} (security {seam.security_id}): unadjust "
                f"{_plural(n, 'bar')} before {seam.seam or '-'} "
                f"({plan.params.get('distributions', 0)} distributions)"
            )
            if all_seams and not plan.ok:
                # One fund refused is that fund's, not the run's: say why, go on.
                for note_line in plan.notes:
                    _echo_wrapped(f"Note: {note_line}")
                for refusal in plan.refusals or ["No bars to change."]:
                    _echo_wrapped(f"Refused: {refusal}")
                refused += 1
                continue
            _echo_plan_refusals(plan)
            if not all_seams and not dry_run and not yes:
                click.confirm(f"Unadjust {_plural(n, 'bar')}?", abort=True)
            try:
                edit_id, override_ids, _ = price_edits.apply_plan(
                    database, plan, note=note, created_by=created_by, reason=reason
                )
            except repo.OverrideRefused as exc:
                raise click.ClickException(str(exc)) from exc
            adjustments.compute_for_security(database, seam.security_id)
            if dry_run:
                database.rollback()
            else:
                database.commit()
                click.echo(
                    f"  edit {edit_id} ({_plural(len(override_ids), 'override')}); "
                    f"undo with `fafnir override revoke {edit_id}`."
                )
            written += 1
            bars += n
    verb = "would be" if dry_run else "were"
    click.echo(
        f"{_plural(written, 'fund')} {verb} unadjusted ({_plural(bars, 'bar')})"
        + (f", {refused} refused" if refused else "")
        + (". Dry run: nothing changed." if dry_run else ".")
    )
    if not dry_run and written:
        click.echo(
            "Adjustment factors recomputed. Resolve the dividend_exceeds_price flags "
            "this settles with `fafnir dq resolve`, then `fafnir db refresh-marts`."
        )


@prices.command("set")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option("--date", "trade_date", required=True, metavar="YYYY-MM-DD")
@click.option("--open", "open_", required=True, metavar="O")
@click.option("--high", required=True, metavar="H")
@click.option("--low", required=True, metavar="L")
@click.option("--close", required=True, metavar="C")
@click.option("--volume", required=True, metavar="V", help="Shares traded.")
@click.option("--vwap", metavar="W", help="The source's vwap, if it gives one.")
@click.option(
    "--note",
    "-m",
    required=True,
    help="The outside source and the values read there. Required -- it is the "
    "whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def prices_set(
    ctx,
    symbol,
    security_id,
    trade_date,
    open_,
    high,
    low,
    close,
    volume,
    vwap,
    note,
    created_by,
    reason,
    dry_run,
    yes,
):
    """Replace one wrong bar of a real session with values from a cited source.

    \b
      fafnir prices set --security-id 12325 --date 2012-08-01 --open 53.11 \\
          --high 53.32 --low 52.71 --close 53.10 --volume 4012300 \\
          -m "Yahoo chart v8 2012-08-01: O 53.11 H 53.32 L 52.71 C 53.10; the \\
          stored bar is the prior close carried flat" --dry-run

    For a session that traded and whose stored bar is wrong: a close carried flat, a
    volume of 0 on a day of trades, a print the source does not show. Deleting it
    would leave a gap on a session that traded, and a re-fetch returns the same bar.
    The vendor's bar is kept whole in a delete override and the operator's is written
    in its place, so `fafnir override revoke` restores the vendor's exactly; the
    price loader sets the vendor's copy of the date aside from then on.

    Refused: a date with no stored bar, a day that is not a session, a bar an
    operator already wrote (revoke it first), and a bar the loader would quarantine.
    The dry run prints the stored and the new bar, and the closes either side.
    Adjustment factors are recomputed when the close changes.
    """
    from decimal import Decimal, InvalidOperation

    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments, price_edits

    day = _parse_date(trade_date)
    values = {}
    for name, raw in (
        ("open", open_),
        ("high", high),
        ("low", low),
        ("close", close),
        ("volume", volume),
        ("vwap", vwap),
    ):
        if raw is None:
            continue
        try:
            values[name] = Decimal(str(raw).replace(",", ""))
        except InvalidOperation:
            raise click.BadParameter(
                f"{raw!r} is not a number.", param_hint=f"--{name}"
            )
    created_by = created_by or _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        plan = price_edits.plan_set(database, sid, day, values)
        click.echo(f"{sym} (security {sid}): set the bar of {day}")
        for line in price_edits.set_lines(database, plan):
            click.echo(line)
        _echo_plan_refusals(plan)
        old, new = plan.changes[0]
        refactor = Decimal(str(old["close"])) != new["close"] and _has_actions(
            database, sid
        )
        before = _factor_summary(database, sid) if refactor else None
        if not dry_run and not yes:
            click.confirm("Replace the bar?", abort=True)
        try:
            edit_id, override_ids, _ = price_edits.apply_plan(
                database, plan, note=note, created_by=created_by, reason=reason
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if refactor:
            adjustments.compute_for_security(database, sid)
            after = _factor_summary(database, sid)
        if dry_run:
            database.rollback()
            if refactor:
                click.echo(f"Factors: {before} -> {after}.")
            click.echo("Dry run: the bar would be replaced. Nothing changed.")
            return
        database.commit()

    click.echo(
        f"Replaced the bar of {day} as {created_by} (edit {edit_id}, "
        f"{_plural(len(override_ids), 'override')})."
    )
    if refactor:
        click.echo(f"Factors: {before} -> {after}.")
    click.echo(f"Undo with `fafnir override revoke {edit_id}`. " + _BAR_EDIT_HINT)


@prices.command("shift")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option(
    "--from", "from_date", required=True, metavar="YYYY-MM-DD", help="First bar."
)
@click.option("--to", "to_date", required=True, metavar="YYYY-MM-DD", help="Last bar.")
@click.option(
    "--days",
    required=True,
    type=int,
    help="Calendar days to move each bar: 1 = one day later, -1 = one day earlier.",
)
@click.option(
    "--allow-non-session",
    is_flag=True,
    help="Allow bars to land on days the venue calendar marks closed.",
)
@click.option(
    "--with-actions",
    is_flag=True,
    help="Re-date the corporate actions in the range by the same number of days.",
)
@click.option(
    "--note",
    "-m",
    required=True,
    help="The evidence for the new dates. Required -- it is the whole record.",
)
@click.option("--by", "created_by", help="Who  [default: the OS user]")
@_reason_option
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def prices_shift(
    ctx,
    symbol,
    security_id,
    from_date,
    to_date,
    days,
    allow_non_session,
    with_actions,
    note,
    created_by,
    reason,
    dry_run,
    yes,
):
    """Re-date a block of bars the vendor dates wrong.

    \b
      fafnir prices shift --symbol WLL --from 2004-01-01 --to 2022-07-01 --days 1 \\
          -m "whole history one day early: no Friday bars, Sunday bars are Monday" \\
          --dry-run

    Every bar in the range moves by --days calendar days, prices untouched. Each is
    recorded as a delete of the vendor's bar at its old date (kept whole) and an
    operator bar at the new one; the price loader sets the vendor's copies of both
    dates aside from then on, so a re-fetch of the misdated payload changes nothing.
    The dry run prints the bars per weekday before and after: a one-day misdating
    shows as bars on Sundays and none on Fridays, and a correct shift as five
    weekdays.

    Refused, naming the dates: a bar landing on a date that already has a bar outside
    the range, or on a day the venue calendar has no session (--allow-non-session
    overrides that one), or in the future. Corporate actions stay put unless
    --with-actions; the dry run lists the ones in the range so you can see whether
    they are misdated too.

    Adjustment factors are recomputed. Undo with `fafnir override revoke`, which
    restores the vendor's bars at their original dates.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments, price_edits

    start, end = _range_option_dates(from_date, to_date)
    created_by = created_by or _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        plan = price_edits.plan_shift(
            database,
            sid,
            start,
            end,
            days,
            allow_non_session=allow_non_session,
            with_actions=with_actions,
        )
        n = len(plan.changes)
        click.echo(
            f"{sym} (security {sid}): shift {_plural(n, 'bar')} {start}..{end} by "
            f"{days:+d} {'day' if abs(days) == 1 else 'days'}"
        )
        if plan.changes:
            before_days = price_edits.weekday_counts(
                old["trade_date"] for old, _ in plan.changes
            )
            after_days = price_edits.weekday_counts(
                new["trade_date"] for _, new in plan.changes
            )
            _echo_table(
                ["BARS", *price_edits.WEEKDAYS],
                [
                    ["before", *map(str, before_days)],
                    ["after", *map(str, after_days)],
                ],
                right=tuple(range(1, 8)),
            )
        if plan.actions:
            click.echo(
                f"{_plural(len(plan.actions), 'corporate action')} in the range "
                + (
                    f"move by {days:+d} too:"
                    if with_actions
                    else "stay where they are (pass --with-actions to move them):"
                )
            )
            _echo_table(
                ["ID", "EX_DATE", "DAY", "TYPE", "VALUE", "SOURCE"],
                [
                    [
                        str(a["corporate_action_id"]),
                        str(a["ex_date"]),
                        price_edits.WEEKDAYS[a["ex_date"].weekday()],
                        a["action_type"],
                        _fmt_action_value(a),
                        a["source"],
                    ]
                    for a in plan.actions
                ],
                right=(0,),
            )
        _echo_plan_refusals(plan)
        has_actions = _has_actions(database, sid)
        before = _factor_summary(database, sid) if has_actions else None
        if not dry_run and not yes:
            click.confirm(f"Shift {_plural(n, 'bar')}?", abort=True)
        try:
            edit_id, override_ids, moved = price_edits.apply_plan(
                database,
                plan,
                note=note,
                created_by=created_by,
                with_actions=with_actions,
                reason=reason,
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if has_actions:
            adjustments.compute_for_security(database, sid)
            after = _factor_summary(database, sid)
        if dry_run:
            database.rollback()
            if has_actions:
                click.echo(f"Factors: {before} -> {after}.")
            click.echo(
                f"Dry run: {_plural(n, 'bar')} would be shifted"
                + (
                    f" and {_plural(len(moved), 'corporate action')} re-dated"
                    if moved
                    else ""
                )
                + ". Nothing changed."
            )
            return
        database.commit()

    click.echo(
        f"Shifted {_plural(n, 'bar')} as {created_by} (edit {edit_id}, "
        f"{_plural(len(override_ids), 'override')})."
    )
    for new_id, delete_id, add_id in moved:
        click.echo(
            f"Re-dated a corporate action as {new_id} (overrides {delete_id} and {add_id})."
        )
    if has_actions:
        click.echo(f"Factors: {before} -> {after}.")
    click.echo(f"Undo with `fafnir override revoke {edit_id}`. " + _BAR_EDIT_HINT)


@main.group()
def override():
    """The record of operator corrections, and how to undo one."""


@override.command("list")
@click.option("--symbol", help="Security by ticker.")
@click.option("--security-id", type=int, help="Security by id (unambiguous).")
@click.option("--all", "include_revoked", is_flag=True, help="Include revoked ones.")
@click.option("--json", "as_json", is_flag=True, help="Every field, as JSON.")
@click.pass_context
def override_list(ctx, symbol, security_id, include_revoked, as_json):
    """List operator overrides: what was changed, by whom, and why.

    \b
      fafnir override list
      fafnir override list --symbol KEEX --all
    """
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        sid = None
        if symbol is not None or security_id is not None:
            sid, _ = _resolve_one_security(database, symbol, security_id)
        rows = repo.list_operator_overrides(
            database, security_id=sid, include_revoked=include_revoked
        )

    if as_json:
        _dq_json(rows)
        return
    if not rows:
        click.echo("No overrides." if include_revoked else "No active overrides.")
        return
    _echo_table(
        ["ID", "SYMBOL", "TARGET", "KEY", "OP", "BY", "CREATED", "STATE", "NOTE"],
        [
            [
                str(r["override_id"]),
                r["primary_symbol"] or str(r["security_id"]),
                "action" if r["target"] == "corporate_action" else "bar",
                (
                    f"{r['action_type']} {r['key_date']}"
                    if r["action_type"]
                    else str(r["key_date"])
                ),
                r["operation"]
                + (
                    f" ({r['detail']['transform'].get('kind')})"
                    if isinstance(r["detail"], dict) and r["detail"].get("transform")
                    else ""
                )
                + (
                    f" [{r['reason']}]"
                    if r.get("reason") not in (None, "data_error")
                    else ""
                ),
                r["created_by"],
                _fmt_stamp(r["created_at"]),
                "active" if r["revoked_at"] is None else "revoked",
                r["note"],
            ]
            for r in rows
        ],
        right=(0,),
    )


@override.command("revoke")
@click.argument("override_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.option(
    "--note", "-m", required=True, help="Why the correction no longer stands."
)
@click.option("--by", "revoked_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def override_revoke(ctx, override_ids, note, revoked_by, dry_run, yes):
    """Undo operator corrections, keeping their record.

    \b
      fafnir override revoke 14 -m "FMP now dates the split correctly"

    Revoking a delete lifts the suppression; it does not write the removed row back.
    A later load that re-reads the key brings back whatever the vendor serves for
    it. To fetch it now on a security FMP feeds, run `fafnir ingest actions
    --symbols SYM` or `fafnir ingest prices --symbols SYM --from D --to D`, with
    --allow-secondary while Sharadar is the primary vendor. On a security Sharadar
    feeds, run `fafnir ingest sharadar-actions --backfill --symbols SYM` or `fafnir
    ingest sharadar-prices --backfill --symbols SYM`, which read the unheld key from
    the ledger's current full file: the Sharadar nightly reads only the price deltas,
    so it brings a bar back only if a delta carries it. Dry-run the price backfill
    first: on a security FMP minted it is not bounded by the link's start. Revoking
    an add removes the operator's row. A re-date is two overrides; revoke both.

    A `prices shift` or `prices rescale` is undone whole: any override of the edit
    revokes all of them, removes the operator's bars and writes the vendor's bars back
    exactly as they stood, at their original dates.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    revoked_by = revoked_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        plain_ids: list[int] = []
        edits: dict[tuple[int, int], list[int]] = {}
        for oid in dict.fromkeys(override_ids):
            row = repo.override_by_id(database, oid)
            edit = repo.price_edit_of(row) if row else None
            if edit is None or row["revoked_at"] is not None:
                plain_ids.append(oid)
            else:
                edits.setdefault((int(row["security_id"]), edit), []).append(oid)
        for (sid, edit), requested in edits.items():
            n = len(repo.price_edit_overrides(database, security_id=sid, edit_id=edit))
            _echo_wrapped(
                f"Override {', '.join(map(str, requested))} belongs to bar edit {edit} "
                f"on security {sid}: all {_plural(n, 'override')} of it are revoked "
                "together, and the vendor's bars are restored."
            )
        if not dry_run and not yes:
            total = len(plain_ids) + len(edits)
            click.confirm(
                (
                    f"Revoke {_plural(len(plain_ids), 'override')}"
                    + (f" and {_plural(len(edits), 'bar edit')}" if edits else "")
                    + "?"
                    if total
                    else "Revoke?"
                ),
                abort=True,
            )
        revoked = []
        edit_results = []
        try:
            for oid in plain_ids:
                revoked.append(
                    repo.revoke_operator_override(
                        database, override_id=oid, note=note, revoked_by=revoked_by
                    )
                )
            for sid, edit in edits:
                edit_results.append(
                    (
                        sid,
                        edit,
                        repo.revoke_price_edit(
                            database,
                            security_id=sid,
                            edit_id=edit,
                            note=note,
                            revoked_by=revoked_by,
                        ),
                    )
                )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        recompute = [
            int(r["security_id"]) for r in revoked if r["target"] == "corporate_action"
        ] + [sid for sid, _, _ in edit_results if _has_actions(database, sid)]
        for sid in dict.fromkeys(recompute):
            adjustments.compute_for_security(database, sid)
        if dry_run:
            database.rollback()
        else:
            database.commit()

    for r in revoked:
        key = (
            f"{r['action_type']} {r['key_date']}"
            if r["action_type"]
            else f"bar {r['key_date']}"
        )
        effect = (
            "suppression lifted"
            if r["operation"] == "delete"
            else "operator row removed"
        )
        click.echo(
            f"Override {r['override_id']} (security {r['security_id']}, {key}): "
            f"{effect}."
        )
    for sid, edit, rows in edit_results:
        kind = rows[0]["detail"]["transform"].get("kind", "bar")
        bars = sum(
            1
            for r in rows
            if r["operation"] == "delete" and r["target"] == "daily_price"
        )
        acts = sum(
            1
            for r in rows
            if r["operation"] == "delete" and r["target"] == "corporate_action"
        )
        click.echo(
            f"Bar edit {edit} (security {sid}, {kind} of {_plural(bars, 'bar')}): "
            f"{_plural(len(rows), 'override')} revoked, vendor bars restored"
            + (
                f" and {_plural(acts, 'corporate action')} put back on its own ex-date"
                if acts
                else ""
            )
            + "."
        )
    if dry_run:
        click.echo("Dry run: nothing changed.")
        return
    # `revoked` holds only the plain overrides, so undoing a six-override bar edit
    # used to read "Revoked 0 overrides and 1 bar edit". Count the edit's own.
    in_edits = sum(len(rows) for _, _, rows in edit_results)
    click.echo(
        f"Revoked {_plural(len(revoked), 'override')}"
        + (
            f" and {_plural(len(edit_results), 'bar edit')} "
            f"({_plural(in_edits, 'override')})"
            if edit_results
            else ""
        )
        + f" as {revoked_by}."
    )
    if recompute:
        click.echo("Adjustment factors recomputed. " + _OVERRIDE_HINT)
    elif edit_results:
        click.echo(_BAR_EDIT_HINT)


@override.command("set-reason")
@click.argument("override_ids", nargs=-1, type=int, metavar="[ID]...")
@click.option("--security-id", type=int, help="Every active override on a security.")
@click.option(
    "--target",
    type=click.Choice(["daily_price", "corporate_action"]),
    help="With --security-id: bars or corporate actions only.",
)
@click.option(
    "--created-on",
    metavar="YYYY-MM-DD",
    help="With --security-id: only overrides made on this day.",
)
@click.option(
    "--reason",
    required=True,
    type=click.Choice(["data_error", "out_of_scope", "cleanup"]),
    help="What the edits were: the row was wrong, the security does not belong, "
    "or bookkeeping.",
)
@click.option(
    "--note", "-m", required=True, help="Why the reason changes. Kept in the record."
)
@click.option("--by", "set_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def override_set_reason(
    ctx,
    override_ids,
    security_id,
    target,
    created_on,
    reason,
    note,
    set_by,
    dry_run,
    yes,
):
    """Say why overrides were made, after the fact.

    \b
      fafnir override set-reason --security-id 809739 --target daily_price \\
          --reason out_of_scope -m "CELG-RI removed for scope, not error" --dry-run
      fafnir override set-reason 574799 574800 --reason data_error -m "..."

    Only `data_error` overrides are exported as labels (`fafnir dq export-labels`):
    a scope removal or a merge's leftovers say nothing about whether the vendor's
    row was right. This changes the reason and nothing else -- no row, no
    suppression, no factor -- and keeps the original note, appending the change to
    the override's `detail.reason_history`.
    """
    from fafnir.db import repository as repo

    if override_ids and (security_id or target or created_on):
        raise click.ClickException(
            "Give override ids or --security-id (with --target / --created-on), not "
            "both."
        )
    if not override_ids and security_id is None:
        raise click.ClickException(
            "Nothing selected. Pass override ids, or --security-id."
        )
    if (target or created_on) and security_id is None:
        raise click.ClickException("--target and --created-on narrow --security-id.")
    set_by = set_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.overrides_for_reason(
            database,
            override_ids=override_ids,
            security_id=security_id,
            target=target,
            created_on=_parse_date(created_on),
        )
        found = {int(r["override_id"]) for r in rows}
        for oid in override_ids:
            if oid not in found:
                click.echo(f"  {oid}: no such override.", err=True)
        changing = [r for r in rows if r["reason"] != reason]
        groups: dict = {}
        for r in changing:
            key = (r["security_id"], r["target"], r["operation"], r["reason"])
            groups.setdefault(key, []).append(r)
        if groups:
            _echo_table(
                ["SECURITY", "TARGET", "OP", "FROM", "TO", "N", "KEYS"],
                [
                    [
                        str(sid),
                        "action" if tgt == "corporate_action" else "bar",
                        op,
                        old,
                        reason,
                        str(len(rs)),
                        f"{min(r['key_date'] for r in rs)}.."
                        f"{max(r['key_date'] for r in rs)}",
                    ]
                    for (sid, tgt, op, old), rs in sorted(groups.items())
                ],
                right=(0, 5),
            )
        unchanged = len(rows) - len(changing)
        if unchanged:
            click.echo(f"{_plural(unchanged, 'override')} already {reason}.")
        if not changing:
            click.echo("Nothing to change.")
            return
        if dry_run:
            click.echo(
                f"Dry run: {_plural(len(changing), 'override')} would become "
                f"{reason}. Nothing changed."
            )
            return
        if not yes:
            click.confirm(
                f"Set {_plural(len(changing), 'override')} to {reason}?", abort=True
            )
        try:
            changed = repo.set_override_reason(
                database,
                override_ids=[int(r["override_id"]) for r in changing],
                reason=reason,
                note=note,
                set_by=set_by,
            )
        except repo.OverrideRefused as exc:
            raise click.ClickException(str(exc)) from exc
        database.commit()
    click.echo(f"Set {_plural(len(changed), 'override')} to {reason} as {set_by}.")
    if reason != "data_error":
        click.echo("They are no longer exported as labels (`fafnir dq export-labels`).")


# ---------------------------------------------------------------------------
# vendor: what one vendor wrote in place of another's (ADR 0015)
# ---------------------------------------------------------------------------
@main.group()
def vendor():
    """Work with more than one data vendor (ADR 0015)."""


@vendor.group("link", invoke_without_command=True)
@click.option(
    "--vendor",
    "vendor_name",
    type=click.Choice(["sharadar"]),
    default="sharadar",
    show_default=True,
)
@click.option("--dry-run", is_flag=True, help="Decide and print counts; write nothing.")
@click.option("--symbols", help="Comma-separated tickers: only these securities.")
@click.option(
    "--new",
    "new",
    is_flag=True,
    help="Only securities first seen since the last full run (the nightly mode).",
)
@click.option(
    "--prices",
    type=click.Choice(["auto", "bulk", "api"]),
    default="auto",
    show_default=True,
    help="Where Sharadar's closes come from: the bulk files, or the API (auto: the "
    "API for a small run when a key is set)",
)
@click.pass_context
def vendor_link(ctx, vendor_name, dry_run, symbols, new, prices):
    """Link FMP-minted securities to the vendor's identity (core.security_vendor_xref).

    \b
      fafnir vendor link --dry-run          # counts by outcome; writes nothing
      fafnir vendor link                    # every unlinked security
      fafnir vendor link --new              # those first seen since the last full run
      fafnir vendor link --symbols META,BID

    A candidate shares a ticker with the security, and its price history overlaps
    the security's bars. Five sampled raw closes against Sharadar's closeunadj
    decide it: one candidate agreeing on at least four is linked (price_history);
    failing that, the one whose latest sample agrees (latest_price), or the one
    sharing a CIK or CUSIP (identifier). A link whose samples disagree is flagged
    vendor_history_disagrees, for correction. Otherwise the security gets
    vendor_xref_ambiguous or vendor_xref_unmatched, with a reason. An existing link
    is never changed. One ops.ingestion_run per run (endpoint link or
    link:new). See doc/ingestion.md, "Linking to a vendor's identity".

    \b
    A person decides what the engine cannot (doc/operations.md, "Resolving vendor
    links"):
      fafnir vendor link show SYMBOL        # candidates, links, rejections, flags
      fafnir vendor link accept --security-id N --vendor-key K -m NOTE
      fafnir vendor link reject --security-id N --vendor-key K -m NOTE
    """
    if ctx.invoked_subcommand is not None:
        return
    from fafnir.db import repository as repo
    from fafnir.ingest import vendor_link as vl

    if new and symbols:
        raise click.ClickException("Give --new or --symbols, not both.")
    cfg = ctx.obj["config"]

    with Database(cfg.dsn) as database:
        ids = None
        if symbols:
            ids, missing = [], []
            for sym in _split_symbols(symbols):
                sid = repo.resolve_security_id(database, sym)
                (ids.append(sid) if sid is not None else missing.append(sym))
            if missing:
                raise click.ClickException(f"No security for: {', '.join(missing)}")

        try:
            result = vl.link(
                database,
                _link_closes(cfg, database, prices),
                security_ids=ids,
                new=new,
                dry_run=dry_run,
            )
        except vl.LinkError as exc:
            raise click.ClickException(str(exc)) from exc

    if result.note:
        click.echo(result.note)
        return
    counts = result.counts()
    head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
    click.echo(
        f"{head} {len(result.outcomes)} securities evaluated ({result.mode}); "
        f"{result.already_linked} already linked"
        + (
            f"; Sharadar closes from {result.price_source}"
            if result.price_source
            else ""
        )
    )
    for (outcome, reason), n in sorted(
        counts.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))
    ):
        click.echo(f"  {outcome:<10} {reason or '':<24} {n}")
    if result.to_correct():
        click.echo(
            f"  {result.to_correct()} of the links with history to correct "
            "(vendor_history_disagrees)"
        )


def _link_closes(cfg, database, prices: str):
    """``source_for(n)`` for the linking engine: Sharadar's closes from the API
    for a small run with a key set (or ``--prices api``), else the bulk files."""
    from fafnir.ingest import vendor_link as vl

    def source_for(n: int):
        use_api = prices == "api" or (
            prices == "auto"
            and n <= vl.API_MAX_CANDIDATES
            and bool(cfg.sharadar_api_key)
        )
        if use_api:
            return vl.ApiCloses(_sharadar_client(cfg))
        return vl.BulkCloses(database, cfg.sharadar_bulk_dir)

    return source_for


_REVIEW_TARGET = [
    click.option(
        "--symbol", help="The security, by ticker (resolved like the loaders)."
    ),
    click.option("--security-id", type=int, help="The security, by id."),
]


def _review_target(f):
    for opt in reversed(_REVIEW_TARGET):
        f = opt(f)
    return f


@vendor_link.command("show")
@click.argument("symbol_arg", metavar="[SYMBOL]", required=False)
@_review_target
@click.option(
    "--evaluate",
    is_flag=True,
    help="Also run the engine's price test on the candidates (reads Sharadar's closes)",
)
@click.option(
    "--prices",
    type=click.Choice(["auto", "bulk", "api"]),
    default="auto",
    show_default=True,
    help="With --evaluate: where Sharadar's closes come from",
)
@click.pass_context
def vendor_link_show(ctx, symbol_arg, symbol, security_id, evaluate, prices):
    """A security's Sharadar identity: links, rejections, open flags, candidates.

    \b
      fafnir vendor link show META
      fafnir vendor link show --security-id 1234 --evaluate

    Candidates are the Sharadar stocks and funds sharing a ticker with it, each with
    its status: linked, candidate, rejected, no_overlap (the dates never meet) or
    taken (another security's open link holds it). --evaluate prints what the
    engine would decide today, sampled prices included: vendor data, so keep it on
    the host. Writes nothing.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import vendor_link as vl
    from fafnir.ingest import vendor_review as vr

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        sid, sym = _resolve_one_security(database, symbol or symbol_arg, security_id)
        sec = vr.review_security(database, sid)
        links = repo.vendor_links_of(database, sid, vl.VENDOR)
        rejections = repo.vendor_rejections(database, vl.VENDOR, sid)
        flags = vr.open_flags(database, sid)
        linked_key = next(
            (r["vendor_key"] for r in links if r["valid_to"] is None), None
        )
        everything = repo.vendor_link_candidates(database, vl.VENDOR, vl.PRICED_TABLES)
        said_no = {(sid, r["vendor_key"]) for r in rejections}
        matches = vl.ticker_matches(sec, everything, said_no, linked_key)
        decision = None
        if evaluate:
            # The security's own key competes again: show what the engine says now.
            pool = [
                dict(c, taken=False) if c["vendor_key"] == linked_key else c
                for c in everything
            ]
            try:
                (decision,), _ = vl.evaluate(
                    database, [sec], pool, _link_closes(cfg, database, prices), said_no
                )
            except vl.LinkError as exc:
                raise click.ClickException(str(exc)) from exc

    click.echo(
        f"{sym} (security {sid}, {sec['asset_type']}): {sec['company_name']}; "
        f"bars {sec['first_trade_date']} .. {sec['last_trade_date']}; tickers "
        f"{', '.join(sorted(sec['tickers'] or [])) or '-'}"
    )
    click.echo("Links:" if links else "Links: none")
    for r in links:
        span = f"{r['valid_from']} .. {r['valid_to'] or 'open'}"
        conf = f", confidence {r['confidence']}" if r["confidence"] is not None else ""
        feed = ", FEED" if r["is_feed"] else ""
        click.echo(
            f"  {r['vendor_key']:<10} {span:<26} {r['match_method']}{conf}{feed} "
            f"(by {r['created_by']})"
        )
    for r in rejections:
        click.echo(
            f"Rejected: {r['vendor_key']} by {r['rejected_by']} "
            f"{r['rejected_at']:%Y-%m-%d}: {r['note']}"
        )
    for f in flags:
        detail = f.get("detail") or {}
        click.echo(
            f"Open flag {f['dq_flag_id']}: {f['check_name']} ({f['severity']}), "
            f"reason {detail.get('reason')}"
        )
    click.echo("Candidates:" if matches else "Candidates: none share a ticker")
    for c in matches:
        click.echo(
            f"  {c['vendor_key']:<10} {c['status']:<11} {c['vendor_table']:<7} "
            f"{c['ticker']:<8} {c['first_price_date']} .. {c['last_price_date']}  "
            f"{c['name'] or ''}"
        )
    if decision is not None:
        click.echo(
            f"Engine today: {decision.outcome}"
            + (f" ({decision.reason})" if decision.reason else "")
            + (
                f" -> {decision.vendor_key}, confidence {decision.confidence}"
                if decision.vendor_key
                else ""
            )
        )
        ev = decision.evidence
        for r in [ev] if ev else decision.candidates:
            if "agreed" in r and not ev:
                click.echo(
                    f"  {r['vendor_key']}: {r['agreed']} of {r['of']} agree"
                    + (f", {r['identifier']} matches" if r.get("identifier") else "")
                )
            for smp in r.get("samples", ()):
                click.echo(
                    f"    {smp['date']}  fmp {smp['fmp']}  sharadar {smp['sharadar']}"
                )


@vendor_link.command("accept")
@_review_target
@click.option("--vendor-key", required=True, help="The permaticker to link it to.")
@click.option(
    "--from",
    "valid_from",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="When the link starts  [default: where the two price histories meet]",
)
@click.option(
    "--note", "-m", required=True, help="Why: kept on the link and the flags."
)
@click.option("--by", help="Who decided  [default: the OS user running the command]")
@click.option("--dry-run", is_flag=True, help="Say what would change; write nothing.")
@click.pass_context
def vendor_link_accept(
    ctx, symbol, security_id, vendor_key, valid_from, note, by, dry_run
):
    """Link a security to a vendor key by hand (match_method manual).

    \b
      fafnir vendor link accept --security-id 1234 --vendor-key 199059 \\
          -m "share class B, CUSIP on the 10-K" --dry-run

    Refused when another security's open link holds the key (reject or close it
    there first), or when the security's own open link is its feed. Any other open
    link of the security is closed the day before this one starts. Resolves the
    security's open vendor_xref_* flags, and withdraws a rejection of this pair.
    The engine never moves a manual link.
    """
    from datetime import timedelta

    from fafnir.ingest import vendor_review as vr

    by = by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        try:
            plan = vr.plan_accept(
                database,
                security_id=sid,
                vendor_key=vendor_key,
                valid_from=valid_from.date() if valid_from else None,
            )
        except vr.ReviewRefused as exc:
            raise click.ClickException(str(exc)) from exc
        resolved = []
        if not dry_run:
            resolved = vr.apply_accept(database, plan, by=by, note=note)
            # Durable before it is reported (test_cli_commit_before_output).
            database.commit()

    head = "Would" if dry_run else "Did"
    if plan.noop:
        click.echo(f"{sym} (security {sid}) is already linked to {vendor_key}.")
    else:
        if plan.close is not None:
            click.echo(
                f"{head} close the link to {plan.close['vendor_key']} "
                f"(from {plan.close['valid_from']}) on "
                f"{plan.valid_from - timedelta(days=1)}."
            )
        click.echo(
            f"{head} link {sym} (security {sid}) to {vendor_key} from "
            f"{plan.valid_from}, manual, by {by}."
        )
    if plan.unrejects:
        click.echo(f"{head} withdraw the rejection of {vendor_key} for it.")
    n = len(plan.flags) if dry_run else len(resolved)
    if n:
        click.echo(f"{head} resolve {_plural(n, 'vendor_xref flag')}.")


@vendor_link.command("reject")
@_review_target
@click.option("--vendor-key", required=True, help="The permaticker it is not.")
@click.option("--note", "-m", required=True, help="Why: kept with the rejection.")
@click.option("--by", help="Who decided  [default: the OS user running the command]")
@click.option("--dry-run", is_flag=True, help="Say what would change; write nothing.")
@click.pass_context
def vendor_link_reject(ctx, symbol, security_id, vendor_key, note, by, dry_run):
    """Record that a security is NOT a vendor key; the engine never proposes it again.

    \b
      fafnir vendor link reject --security-id 1234 --vendor-key 199059 \\
          -m "different issuer: prices diverge after the 2009 spin-off" --dry-run

    If the security's open link is to that key, it is closed today (refused if it
    is the security's feed). Its flags stay open: the security is still
    undecided, and the next `fafnir vendor link` looks again without that key.
    """
    from fafnir.ingest import vendor_review as vr

    by = by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        sid, sym = _resolve_one_security(database, symbol, security_id)
        try:
            plan = vr.plan_reject(database, security_id=sid, vendor_key=vendor_key)
        except vr.ReviewRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if not dry_run:
            vr.apply_reject(database, plan, by=by, note=note)
            database.commit()

    head = "Would" if dry_run else "Did"
    if plan.close is not None:
        click.echo(
            f"{head} close the link to {vendor_key} (from {plan.close['valid_from']})."
        )
    verb = "restate the rejection" if plan.restates else "record a rejection"
    click.echo(f"{head} {verb}: {sym} (security {sid}) is not {vendor_key}, by {by}.")


@vendor.command("correct")
@click.option("--symbols", help="Comma-separated tickers: only these securities.")
@click.option(
    "--security-id",
    "security_ids",
    type=int,
    multiple=True,
    help="Only this security, by id. Repeatable; adds to --symbols. For a ticker "
    "two securities share, which --symbols resolves to today's holder.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Compare and print the report; write nothing. Counts only: safe to post.",
)
@click.option(
    "--volume",
    type=click.Choice(["keep", "sharadar"]),
    default=None,
    help="A corrected bar's volume: FMP's, or Sharadar's [default: keep; "
    "--split-bearing: sharadar]",
)
@click.option(
    "--split-bearing",
    is_flag=True,
    help="The FMP-minted securities holding Sharadar's splits, fed or not: replace "
    "only the bars FMP pre-adjusted for those splits.",
)
@click.option(
    "--no-adjust",
    is_flag=True,
    help="Do not recompute the factors of the corrected securities.",
)
@click.option(
    "--report",
    type=click.Path(dir_okay=False, allow_dash=True),
    default=None,
    help="Write each security's FMP/Sharadar close ratios by year, and its spans of a "
    "constant scale, as JSON lines to this file ('-' for stdout: the summary then "
    "goes to stderr). Not with --split-bearing.",
)
@click.pass_context
def vendor_correct(
    ctx, symbols, security_ids, dry_run, volume, split_bearing, no_adjust, report
):
    """Replace the FMP bars that disagree with Sharadar's, audited (#75).

    \b
      fafnir vendor correct --dry-run       # the comparison report (#69's)
      fafnir vendor correct
      fafnir vendor correct --split-bearing --dry-run
      fafnir vendor correct --dry-run --report - > ratios.jsonl 2> summary.txt
      fafnir vendor corrections list        # what it replaced; `revert` undoes one

    For every FMP-minted security linked to Sharadar, fed or not, compares the bars
    FMP supplied with Sharadar's, recovered raw as `ingest sharadar-prices` does, on
    the dates both hold from the link's start. Since the cutover fed every linked
    security, that is the whole linked universe: name the securities with --symbols
    (or --security-id, for a ticker two securities share) and read the dry run
    first. A bar whose close differs by more than
    max($0.01, 1 bp), or whose open, high or low differs by more than that and the
    recovery's rounding, is replaced through the correction path: the FMP row is
    kept in ops.vendor_correction. Operator-edited bars are never corrected. Volume
    stays FMP's unless --volume sharadar. Resolves a vendor_history_disagrees flag
    once every date it samples agrees. A split FMP made up to match its wrong scale
    stays on file: delete it with `fafnir actions delete`. One ops.ingestion_run
    (sharadar/correct), its progress written every minute. The files are grouped by
    ticker on disk first, as for `ingest sharadar-prices`: allow about 4 GB free
    under bulk_dir.

    --split-bearing takes the FMP-minted securities linked to Sharadar, fed or not,
    that hold Sharadar's splits (the splits FMP never listed). It replaces a bar only
    when FMP's close times the product of those splits after it meets Sharadar's
    recovered close within 0.5%: FMP's history pre-adjusted for them. A stretch
    between two such splits where 90% of the compared bars are explained is
    corrected whole: every compared bar from the vendor, with its volume, and FMP's
    bars on dates the vendor lacks rescaled by the same factor, as one revertible
    edit (`fafnir override revoke`). Other stretches are counted and left; the dry
    run lists the securities whose left bars differ from the vendor's.

    --report tells the differences apart by shape. Per security and year: bars
    compared and differing, FMP's close over Sharadar's (median, 5th and 95th
    percentile, the largest |log ratio|), the first and last differing date, the
    volume ratio, and a shape: agree, rounding (FMP's cent-rounded split-adjusted
    history), scale (a constant ratio: an event FMP applied to its history) or
    mixed (a step inside the year). Per run of 5 or more bars at a constant ratio
    away from 1, a span with its dates. It writes nothing to the warehouse.
    """
    import contextlib
    import functools

    from fafnir.db import repository as repo
    from fafnir.ingest import sharadar_prices as sp
    from fafnir.ingest import vendor_correct as vc

    if report is not None and split_bearing:
        raise click.ClickException(
            "--report covers the plain comparison, not --split-bearing"
        )
    to_stdout = report == "-"
    echo = functools.partial(click.echo, err=to_stdout)
    cfg = ctx.obj["config"]
    with contextlib.ExitStack() as stack, Database(cfg.dsn) as database:
        out = None
        if report is not None:
            out = (
                click.get_text_stream("stdout")
                if to_stdout
                else stack.enter_context(open(report, "w", encoding="utf-8"))
            )
        ids = None
        if symbols or security_ids:
            ids, missing = [], []
            for sym in _split_symbols(symbols or ""):
                sid = repo.resolve_security_id(database, sym)
                (ids.append(sid) if sid is not None else missing.append(sym))
            for sid in security_ids:
                if database.fetchone(
                    "SELECT 1 FROM core.security WHERE security_id = %s", (sid,)
                ):
                    ids.append(sid)
                else:
                    missing.append(f"security {sid}")
            if missing:
                raise click.ClickException(f"No security for: {', '.join(missing)}")
            ids = list(dict.fromkeys(ids))
        try:
            result = vc.correct(
                database,
                cfg.sharadar_bulk_dir,
                security_ids=ids,
                dry_run=dry_run,
                volume=volume,
                adjust=not no_adjust,
                split_bearing=split_bearing,
                report=out,
            )
        except (sp.PricesError, FileNotFoundError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        if out is not None:
            out.flush()

    head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
    echo(
        f"{head} {result.securities} linked securities; {result.read} vendor rows "
        f"read; {result.counts['differ']} bars differ"
        + (
            ""
            if dry_run
            else f"; {result.corrected} corrected, {result.flags_resolved} "
            "vendor_history_disagrees flags resolved"
        )
    )
    for reason, n in sorted(result.counts.items()):
        if n and reason != "differ":
            echo(f"  {reason:<40} {n}")
    for what in ("asset_type", "exchange", "decade"):
        cells = result.by.get(what) or {}
        if not cells:
            continue
        echo(f"By {what.replace('_', ' ')}:  compared  differ")
        for key in sorted(cells):
            b = cells[key]
            share = f"{100 * b.differ / b.compared:.2f}%" if b.compared else "-"
            echo(f"  {key:<12} {b.compared:>10} {b.differ:>8}  {share}")
    summary = result.volume_summary()
    if summary:
        echo(
            "Volume, FMP / Sharadar, on agreeing-price bars: "
            f"{summary['bars']} bars, median {summary['median']}, "
            f"p10 {summary['p10']}, p90 {summary['p90']}, "
            f"{100 * summary['within_1pct']:.1f}% within 1%, "
            f"{100 * summary['within_5pct']:.1f}% within 5%"
        )
    left = sorted(
        ((sym, c) for sym, c in result.split_bearing_by.items() if c["left_differ"]),
        key=lambda x: (-x[1]["left_differ"], x[0]),
    )
    if left:
        echo(
            f"Left, differing from the vendor ({len(left)} securities; the first 25): "
            "symbol, bars left, bars corrected, bars rescaled"
        )
        for sym, c in left[:25]:
            echo(
                f"  {sym:<8} {c['left_differ']:>8} {c['explained']:>8} {c['rescaled']:>8}"
            )
    if not dry_run and result.corrected_security_ids:
        echo(f"  factors recomputed for {result.adjusted} securities")
    if report is not None:
        echo(f"Report: {result.report_lines} lines")


@vendor.command("overlap")
@click.option("--dry-run", is_flag=True, help="Find and print counts; write nothing.")
@click.option(
    "--prices",
    type=click.Choice(["auto", "bulk", "api"]),
    default="auto",
    show_default=True,
    help="Where Sharadar's closes come from, as for `vendor link`",
)
@click.pass_context
def vendor_overlap(ctx, dry_run, prices):
    """Flag the history a reused ticker glued onto an FMP security (#68).

    \b
      fafnir vendor overlap --dry-run       # counts; writes nothing
      fafnir vendor overlap                 # flag, refresh, resolve

    Run it before `vendor mint-delisted` (#71), which does not mint a permaticker
    with an open vendor_history_overlap flag. Two kinds, on the FMP security:

    \b
      dead_issuer      it holds bars inside the span of a dead Sharadar issuer
                       that shares one of its tickers; five sampled closes say
                       whether they are that issuer's
      earlier_history  it is linked, and its bars start over 30 days before
                       its permaticker's

    A run resolves the open flags whose overlap is gone. The samples are vendor
    data: keep them on the host. See the vendor_history_overlap playbook and
    doc/operations.md, "Separating two issuers held on one security".
    """
    from collections import Counter

    from fafnir.ingest import vendor_link as vl
    from fafnir.ingest import vendor_overlap as vo

    cfg = ctx.obj["config"]
    excluded = _excluded_instruments(cfg)
    with Database(cfg.dsn) as database:
        try:
            result = vo.scan(
                database,
                _link_closes(cfg, database, prices),
                dry_run=dry_run,
                excluded_kinds=excluded,
            )
        except vl.LinkError as exc:
            raise click.ClickException(str(exc)) from exc

    head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
    click.echo(
        f"{head} {result.dead_issuers} dead issuers evaluated"
        + (
            f"; Sharadar closes from {result.price_source}"
            if result.price_source
            else ""
        )
    )
    for (kind, agreement), n in sorted(result.counts().items()):
        click.echo(f"  {kind:<16} {agreement:<9} {n}")
    if result.out_of_scope:
        kinds = Counter(result.out_of_scope.values())
        click.echo(
            f"  {len(result.out_of_scope)} dead issuers not evaluated, out of scope "
            "(ADR 0012): " + ", ".join(f"{n} {k}s" for k, n in sorted(kinds.items()))
        )
    click.echo(
        f"  {result.flagged_keys()} permatickers held back from minting"
        + ("" if dry_run else f"; {result.resolved} flags resolved")
    )


@vendor.command("mint-delisted")
@click.option("--dry-run", is_flag=True, help="Plan and print counts; write nothing.")
@click.option("--permaticker", help="Mint this one dead issuer only.")
@click.option(
    "--allow-overlap",
    is_flag=True,
    help="With --permaticker: mint it despite an open vendor_history_overlap flag.",
)
@click.option("--limit", type=int, default=0, help="Mint at most this many (0 = all).")
@click.option(
    "--sample",
    type=int,
    default=0,
    help="Mint this many, picked at random (#76's DQ measurement).",
)
@click.option(
    "--seed", type=int, default=0, show_default=True, help="The --sample pick's seed."
)
@click.pass_context
def vendor_mint_delisted(ctx, dry_run, permaticker, allow_overlap, limit, sample, seed):
    """Mint the issuers that died before fafnir first ran, from Sharadar (#71).

    \b
      fafnir vendor overlap                          # first, after a master load
      fafnir vendor mint-delisted --dry-run          # counts; writes nothing
      fafnir vendor mint-delisted
      fafnir vendor mint-delisted --permaticker 199057 --allow-overlap
      fafnir vendor mint-delisted --sample 200 --seed 1   # a random 200

    Mints a core.security row (source sharadar, delisted, no prices yet) for each
    dead Sharadar issuer ADR 0016 admits, with a closed ticker period per ticker it
    traded under and a minted, feeding link to its permaticker. A permaticker with
    an open vendor_history_overlap flag is held back: its history is already on an
    FMP security (the split-history playbook in doc/operations.md). A re-run mints
    nothing new. Refuses to run until `vendor overlap` has run since the master
    was last loaded.
    """
    from fafnir.ingest import vendor_mint as vm

    if allow_overlap and not permaticker:
        raise click.ClickException("--allow-overlap needs --permaticker.")
    if sample and permaticker:
        raise click.ClickException("Give --sample or --permaticker, not both.")
    cfg = ctx.obj["config"]
    excluded = _excluded_instruments(cfg)
    with Database(cfg.dsn) as database:
        try:
            result = vm.mint(
                database,
                permaticker=permaticker,
                allow_overlap=allow_overlap,
                limit=limit,
                sample=sample,
                seed=seed,
                dry_run=dry_run,
                excluded_kinds=excluded,
            )
        except vm.MintError as exc:
            raise click.ClickException(str(exc)) from exc

    if dry_run:
        click.echo(
            f"Dry run: nothing written. {len(result.mints)} to mint; "
            f"{result.held_back} held back by vendor_history_overlap."
        )
    else:
        click.echo(
            f"Run {result.run_id}. Minted {result.minted}; {result.held_back} held "
            f"back by vendor_history_overlap; {result.unclassified} without a sector "
            f"or industry fafnir knows; {result.periods_skipped} ticker periods "
            "skipped (another row starts that ticker on that date)."
        )
    if result.out_of_scope:
        click.echo(
            f"{result.out_of_scope} dead issuers left out: warrants, rights or units "
            "ADR 0012 keeps out ([general] exclude_instruments)."
        )
    for what in ("category", "exchange", "death year"):
        counts = result.by(what)
        if counts:
            click.echo(f"By {what}:")
            for key, n in sorted(counts.items(), key=lambda kv: str(kv[0])):
                click.echo(f"  {str(key):<40} {n}")


@vendor.command("feed")
@click.option(
    "--vendor",
    "vendor_name",
    required=True,
    type=click.Choice(["sharadar", "tiingo", "fmp"]),
    help="The vendor to feed the securities in scope (fmp: the rollback).",
)
@click.option("--all-linked", is_flag=True, help="Every security linked to the vendor.")
@click.option("--funds", is_flag=True, help="The linked securities that are funds.")
@click.option(
    "--security-id",
    "security_ids",
    multiple=True,
    type=int,
    metavar="ID",
    help="These securities. Repeatable.",
)
@click.option(
    "--dry-run", is_flag=True, help="Report what would change; write nothing."
)
@click.option("--by", "by", help="Who  [default: the OS user running the command]")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def vendor_feed(ctx, vendor_name, all_linked, funds, security_ids, dry_run, by, yes):
    """Choose which vendor loads a security's new rows (ADR 0015 §2, #98).

    \b
      fafnir vendor feed --vendor sharadar --all-linked --dry-run
      fafnir vendor feed --vendor tiingo --funds
      fafnir vendor feed --vendor fmp --all-linked          # the rollback

    One vendor feeds a security at a time. Sharadar or Tiingo: sets the feed on
    each in-scope security's open link to that vendor, clearing any other first; a
    security FMP was feeding leaves FMP's universes. One with no open link is
    reported, never linked (`vendor link` decides that). FMP: clears the feeds of
    the securities FMP minted, so FMP loads them again; a security another vendor
    minted keeps its feed. No price or action row changes. Recorded as an
    ingestion run (endpoint feed) with who made it and what it changed.
    """
    from collections import Counter

    from fafnir.ingest import vendor_feed as vf

    cfg = ctx.obj["config"]
    ids = list(security_ids) if security_ids else None
    who = by or _os_user()
    with Database(cfg.dsn) as database:

        def run(dry):
            return vf.feed(
                database,
                vendor_name,
                all_linked=all_linked,
                funds=funds,
                security_ids=ids,
                by=who,
                dry_run=dry,
            )

        try:
            preview = run(True)
            result = preview
            changing = len(preview.changed())
            if not dry_run and changing:
                if not yes:
                    click.confirm(
                        f"Move the feed of {changing} securities to {vendor_name}?",
                        abort=True,
                    )
                result = run(False)
        except vf.FeedError as exc:
            raise click.ClickException(str(exc)) from exc

    if dry_run:
        head = "Dry run: nothing written."
    elif not result.changed():
        head = "Nothing to change."
    else:
        head = f"Run {result.run_id}, by {who}."
    counts = result.counts()
    click.echo(
        f"{head} Feed to {vendor_name}: "
        + ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items()))
    )
    for c in result.changes:
        if c.outcome in ("no_link", "not_fmp_minted"):
            click.echo(f"  {c.outcome:<15} {c.symbol} (security {c.security_id})")
    moved = Counter(c.previous or "none" for c in result.changes if c.previous)
    if moved:
        click.echo(
            "  previously fed by: "
            + ", ".join(f"{v} {n}" for v, n in sorted(moved.items()))
        )


@vendor.group("corrections")
def vendor_corrections():
    """Rows one vendor replaced in place of another's (ops.vendor_correction)."""


@vendor_corrections.command("list")
@click.option("--symbol", help="Only this security (resolved like the loaders).")
@click.option("--security-id", type=int, help="Only this security, by id.")
@click.option("--all", "include_reverted", is_flag=True, help="Include reverted ones.")
@click.option("--limit", "-n", type=int, default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="One JSON object per line.")
@click.pass_context
def vendor_corrections_list(ctx, symbol, security_id, include_reverted, limit, as_json):
    """List corrections, newest first.

    \b
      fafnir vendor corrections list
      fafnir vendor corrections list --symbol AAPL --all

    Each row is a bar or corporate action a higher-ranked vendor replaced, with the
    party it replaced and why. `old` is what stood before; `revert` writes it back.
    """
    import json as _json

    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        sid = None
        if symbol is not None or security_id is not None:
            sid, _ = _resolve_one_security(database, symbol, security_id)
        rows = repo.list_vendor_corrections(
            database, security_id=sid, include_reverted=include_reverted, limit=limit
        )
    if as_json:
        for r in rows:
            click.echo(_json.dumps(r, default=str, sort_keys=True))
        return
    if not rows:
        click.echo("No corrections.")
        return
    for r in rows:
        key = (
            f"{r['action_type']} {r['key_date']}"
            if r["action_type"]
            else f"bar {r['key_date']}"
        )
        state = (
            f"reverted {r['reverted_at']:%Y-%m-%d} by {r['reverted_by']}"
            if r["reverted_at"]
            else "active"
        )
        click.echo(
            f"{r['correction_id']:>6}  security {r['security_id']}  {key}  "
            f"{r['old_source']} -> {r['new_source']}  {r['reason']}  "
            f"{r['corrected_at']:%Y-%m-%d}  {state}"
        )


@vendor_corrections.command("revert")
@click.argument("correction_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.option("--note", "-m", required=True, help="Why the correction is undone.")
@click.option("--by", "reverted_by", help="Who  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Make the change, show it, and roll it back."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def vendor_corrections_revert(ctx, correction_ids, note, reverted_by, dry_run, yes):
    """Write the replaced rows back, keeping the record of the correction.

    \b
      fafnir vendor corrections revert 41 -m "consolidated volume is the convention"

    Refuses a correction whose row has changed since it was written: a later load or
    correction would be lost. All or nothing: one refusal reverts none. The affected
    securities' adjustment factors are recomputed.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import adjustments

    reverted_by = reverted_by or _os_user()
    if not dry_run and not yes:
        click.confirm(
            f"Revert {_plural(len(set(correction_ids)), 'correction')}?", abort=True
        )
    with Database(ctx.obj["config"].dsn) as database:
        done = []
        try:
            for cid in dict.fromkeys(correction_ids):
                done.append(
                    repo.revert_vendor_correction(
                        database, cid, by=reverted_by, note=note
                    )
                )
        except repo.RevertRefused as exc:
            database.rollback()
            raise click.ClickException(str(exc)) from exc
        for sid in dict.fromkeys(int(c["security_id"]) for c in done):
            adjustments.compute_for_security(database, sid)
        if dry_run:
            database.rollback()
        else:
            database.commit()
    for c in done:
        key = (
            f"{c['action_type']} {c['key_date']}"
            if c["action_type"]
            else f"bar {c['key_date']}"
        )
        click.echo(
            f"Correction {c['correction_id']} (security {c['security_id']}, {key}): "
            f"{c['old_source']}'s row restored."
        )
    if dry_run:
        click.echo("Dry run: nothing changed.")
        return
    click.echo(
        f"Reverted {_plural(len(done), 'correction')} as {reverted_by}. "
        "Adjustment factors recomputed."
    )


# ---------------------------------------------------------------------------
# dq + status
# ---------------------------------------------------------------------------
@main.group()
def source():
    """Inspect the upstream data source."""


@source.command("ping")
@click.option(
    "--vendor",
    type=click.Choice(["sharadar"]),
    default="sharadar",
    show_default=True,
    help="Vendor to reach",
)
@click.option(
    "--table",
    default="tickers",
    show_default=True,
    help="Table to ask: a name (stocks, tickers) or a legacy code (SEP, SF1)",
)
@click.option("--ticker", default="AAPL", show_default=True, help="Ticker to ask for")
@click.option(
    "--require-paid",
    is_flag=True,
    help="Fail unless the key is served as a subscription, not the free tier",
)
@click.pass_context
def source_ping(ctx, vendor, table, ticker, require_paid):
    """Make one small request to a vendor and show what came back, then which
    tier the vendor serves the key as.

    Proves the key, the base URL and the payload parser work together. Costs two
    requests and writes nothing. Exits non-zero when a request fails or returns no
    rows (an empty answer is not proof the key works), and with --require-paid
    when the key is served as the free tier: Sharadar serves a missing or invalid
    key as free tier rather than refusing it.
    """
    from fafnir.sources.base import SourceError

    client = _sharadar_client(ctx.obj["config"])
    try:
        r = client.ping(table=table, ticker=ticker)
    except SourceError as exc:
        raise click.ClickException(f"{vendor} ping FAILED: {exc}") from None
    click.echo(f"GET {r['url']}  ticker={r['ticker']}")
    click.echo(
        f"  HTTP {r['status']}, {r['rows']} row(s), {r['bytes']} bytes, "
        f"{r['elapsed_ms']} ms"
    )
    if r["columns"]:
        click.echo(f"  columns: {', '.join(r['columns'])}")
    if not r["rows"]:
        raise click.ClickException(
            f"{vendor} answered with no rows for {r['ticker']} in {r['table']}: try "
            "a ticker the subscription covers (the free test-api-key serves roughly "
            "the DJIA names), or check the endpoint (SHARADAR_BASE_URL)."
        )
    try:
        tier = client.tier()
    except SourceError as exc:
        raise click.ClickException(f"{vendor} tier check FAILED: {exc}") from None
    click.echo(f"  tier: {tier}")
    if tier == "free":
        click.echo(
            "  The key is served as the FREE tier: missing, invalid, or not the "
            "subscription's (Sharadar does not refuse an invalid key)."
        )
    if require_paid and tier != "paid":
        raise click.ClickException(f"{vendor}: the key is not served as paid ({tier})")
    click.echo(f"{vendor}: OK")


@source.command("sharadar-bulk")
@click.option(
    "--tables",
    default="tickers,actions,SEP,SFP,SF1",
    show_default=True,
    help="Comma-separated tables: modern names (stocks) or legacy codes (SEP)",
)
@click.option(
    "--years",
    type=click.Choice(["5", "10", "full"]),
    default="full",
    show_default=True,
    help="History in each file (tickers is always a full snapshot)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Download a table even when the ledger holds a current file of it",
)
@click.pass_context
def source_sharadar_bulk(ctx, tables, years, force):
    """Download Sharadar's whole-table files and record them in the ledger.

    Each file lands in [sharadar] bulk_dir as <sha256>.csv.zip and gets one row in
    landing.sharadar_file; nothing is loaded into core. A table the ledger already
    holds is skipped unless --force, so a run that stopped part-way resumes; the
    same content downloaded again is one file, not two. A file whose header lacks
    expected columns fails its table, naming them. One ops.ingestion_run per
    table (endpoint bulk:<table>). Exits non-zero if any table failed.
    """
    from fafnir.ingest import sharadar_bulk

    cfg = ctx.obj["config"]
    client = _sharadar_client(cfg)
    names = [t.strip() for t in tables.split(",") if t.strip()]
    with Database(cfg.dsn) as database:
        results = sharadar_bulk.download_tables(
            database, client, names, cfg.sharadar_bulk_dir, years=years, force=force
        )
    _report_sharadar_files(results, cfg, client)


def _echo_sharadar_files(results) -> list[str]:
    """One line per table of a bulk or delta fetch; the tables that failed."""
    failed = []
    for r in results:
        if r.outcome == "skipped":
            click.echo(f"{r.table:<13} skipped: file {r.file_id} is current ({r.path})")
        elif r.outcome == "empty":
            click.echo(
                f"{r.table:<13} no rows stamped since the last file; none recorded"
            )
        elif r.outcome == "failed":
            failed.append(r.table)
            click.echo(f"{r.table:<13} FAILED: {r.error}")
        else:
            note = (
                "new file"
                if r.outcome == "recorded"
                else "same content as file on record"
            )
            click.echo(
                f"{r.table:<13} {r.rows:,} rows, {r.bytes:,} bytes -> {r.path} "
                f"(file {r.file_id}, {note}"
                + (f", {r.superseded} superseded" if r.superseded else "")
                + ")"
            )
            if r.unmapped_columns:
                click.echo(
                    f"{'':<13} unknown columns, read as text: {r.unmapped_columns}"
                )
    return failed


def _report_sharadar_files(results, cfg, client) -> None:
    failed = _echo_sharadar_files(results)
    click.echo(
        f"Files are in {cfg.sharadar_bulk_dir}; bytes downloaded {client.bytes_downloaded:,}"
    )
    if failed:
        raise click.ClickException(
            f"{len(failed)} table(s) failed: {', '.join(failed)}"
        )


@source.command("sharadar-delta")
@click.option(
    "--tables",
    default="SEP,SFP,SF1",
    show_default=True,
    help="Comma-separated tables: SEP, SFP, SF1 (or stocks, funds, fundamentals)",
)
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Rows stamped lastupdated on or after this (default: the day the "
    "table's newest file was fetched, less 3 days).",
)
@click.pass_context
def source_sharadar_delta(ctx, tables, since):
    """Fetch the rows Sharadar changed since its last file (the nightly slice).

    Asks the table API for each table's rows with lastupdated on or after --since:
    the new day's bars and filings, and the vendor's revisions of past ones. They
    land in [sharadar] bulk_dir as <sha256>.csv and get one row in
    landing.sharadar_file (kind delta); nothing is loaded into core (`ingest
    sharadar-prices --nightly` and `ingest fundamentals` do that). A delta with no
    rows is not recorded. One ops.ingestion_run per table (endpoint
    delta:<table>). Exits non-zero if any table failed.
    """
    from fafnir.ingest import sharadar_bulk

    cfg = ctx.obj["config"]
    client = _sharadar_client(cfg)
    names = [t.strip() for t in tables.split(",") if t.strip()]
    with Database(cfg.dsn) as database:
        results = sharadar_bulk.fetch_deltas(
            database,
            client,
            names,
            cfg.sharadar_bulk_dir,
            since=since.date() if since else None,
        )
    _report_sharadar_files(results, cfg, client)


@source.command("sharadar-prune")
@click.option(
    "--keep-days",
    type=click.IntRange(min=0),
    default=None,
    help="Keep superseded files and applied deltas this many days "
    "(default [sharadar] keep_days, 7).",
)
@click.option("--dry-run", is_flag=True, help="Report what would go; delete nothing.")
@click.pass_context
def source_sharadar_prune(ctx, keep_days, dry_run):
    """Delete the Sharadar files nothing reads any more, keeping a short history.

    \b
      fafnir source sharadar-prune --dry-run
      fafnir source sharadar-prune

    Decided from the file ledger (landing.sharadar_file). Kept: each table's
    current full file; the deltas the nightly has not applied, and those within
    the universe step's window (30 days before its last run, and 3 more), which a
    new listing reads; superseded
    files for --keep-days, and the newest superseded file of each table whatever
    its age. A deleted file's ledger row stays, marked deleted. Also removed: a
    download (.*.part) or sort scratch (.sharadar-sort-*) a killed run left, after
    24 hours, and a <sha256> file the ledger never recorded, after 14 days. Any
    other file is reported and left alone. Refuses to run when a current file is
    missing from [sharadar] bulk_dir. `fafnir ingest sharadar` runs it nightly.
    """
    from fafnir.ingest import sharadar_prune

    cfg = ctx.obj["config"]
    keep = cfg.sharadar_keep_days if keep_days is None else keep_days
    with Database(cfg.dsn) as database:
        try:
            result = sharadar_prune.prune(
                database, cfg.sharadar_bulk_dir, keep_days=keep, dry_run=dry_run
            )
        except sharadar_prune.PruneError as exc:
            raise click.ClickException(str(exc)) from exc
    _echo_sharadar_file_prune(result)
    if result.failed:
        raise click.ClickException(f"{len(result.failed)} file(s) could not be removed")


@source.command("probe-sharadar")
@click.option(
    "--sample",
    "sample_size",
    default=200,
    show_default=True,
    type=click.IntRange(10, 2000),
    help="Securities to sample, across decades and listed/delisted (10% funds)",
)
@click.option("--seed", default=0, show_default=True, type=int, help="Sample seed")
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print the full report, evidence rows included. It holds vendor data: "
    "keep it on the host",
)
@click.pass_context
def source_probe_sharadar(ctx, sample_size, seed, as_json):
    """Measure the Sharadar feed before anything loads it (plan #49).

    Asks the paid feed every question the loaders' design rests on -- API
    mechanics, precision, raw recovery, split and dividend conventions, ticker
    keys, permaticker, same-day values, update behaviour, nulls -- and gives each a
    PASS, NOTE or BLOCK verdict. Read-only. About 2 requests per sampled security
    plus 30. Exits non-zero on any BLOCK: nothing loads until each has a written
    mitigation in doc/plans/sharadar-adoption.md.
    """
    import json

    from fafnir.sources import sharadar_probe

    client = _sharadar_client(ctx.obj["config"])
    report = sharadar_probe.probe_sharadar(client, sample_size=sample_size, seed=seed)
    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
    else:
        click.echo(sharadar_probe.format_sharadar_report(report))
    blocks = sharadar_probe.blocking(report)
    if blocks:
        raise click.ClickException(
            f"{len(blocks)} blocking verdict(s): record a mitigation for each in the "
            "plan's decision log before any Sharadar load."
        )


@source.command("probe-fundamentals")
@click.option(
    "--vendor",
    type=click.Choice(["sharadar"]),
    default="sharadar",
    show_default=True,
    help="The fundamentals vendor (SF1, the only one)",
)
@click.option(
    "--symbols",
    default=",".join(("AAPL", "MSFT", "GE", "KO", "JPM", "XOM")),
    show_default=True,
    help="Comma-separated probe set: long histories, two fiscal calendars, a bank",
)
@click.option(
    "--dead",
    default=20,
    show_default=True,
    type=click.IntRange(0, 500),
    help="Random delisted issuers SF1 covers, added to the probe set",
)
@click.option(
    "--foreign",
    default=3,
    show_default=True,
    type=click.IntRange(0, 50),
    help="Random listed issuers that report outside USD, for the currency item",
)
@click.option("--seed", default=0, show_default=True, type=int, help="Sample seed")
@click.option(
    "--from-api",
    is_flag=True,
    help="Read SF1 from the API, one request per ticker, instead of the ledger's "
    "file (a machine with no ledger)",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print the full report, evidence rows included. It holds vendor data: "
    "keep it on the host",
)
@click.pass_context
def source_probe_fundamentals(
    ctx, vendor, symbols, dead, foreign, seed, from_api, as_json
):
    """Measure SF1 before the fundamentals schema is written (plan #83).

    Asks the SF1 rows of a probe set, random dead issuers and foreign reporters what the
    knowledge-date model and the schema rest on -- coverage, filing dates,
    restatements, the indicator inventory, quarterly completeness, nulls, currency,
    identity, vendor metrics, share terms -- and gives each a PASS, NOTE or BLOCK
    verdict. Reads the ledger's current SF1 and ACTIONS files under [sharadar]
    bulk_dir and the vendor master; writes nothing. Exits non-zero on a BLOCK: the
    knowledge-date model does not hold until it has a written mitigation.
    """
    import json

    from fafnir.ingest import sf1_probe

    cfg = ctx.obj["config"]
    tickers = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    sample = {"symbols": tickers, "dead": dead, "foreign": foreign, "seed": seed}
    try:
        if from_api:
            data = sf1_probe.from_api(_sharadar_client(cfg), **sample)
        else:
            with Database(cfg.dsn) as database:
                data = sf1_probe.from_ledger(database, cfg.sharadar_bulk_dir, **sample)
    except (sf1_probe.ProbeError, FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    report = sf1_probe.probe_fundamentals(data)
    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
    else:
        click.echo(sf1_probe.format_fundamentals_report(report))
    blocks = sf1_probe.blocking(report)
    if blocks:
        raise click.ClickException(
            f"{len(blocks)} blocking verdict(s): the knowledge-date model does not hold "
            "until each has a mitigation in the plan's decision log."
        )


@source.command("probe-prices")
@click.option("--symbol", default=None, help="Symbol to probe [default: AAPL]")
@click.option(
    "--date",
    "on_date",
    default=None,
    help="Date to compare, YYYY-MM-DD. Must sit behind a known split to be "
    "conclusive [default: 1990-01-02]",
)
@click.pass_context
def source_probe_prices(ctx, symbol, on_date):
    """Confirm FMP's price feed is unadjusted, and show its OHLC field names.

    Compares the unadjusted and split-adjusted endpoints for one old bar: they
    should differ by exactly the cumulative split ratio since that date. Costs 3
    requests and writes nothing. Run it before a backfill, and after any change to
    the price loader.

    FMP only: since the cutover FMP is the secondary vendor, and Sharadar's feed is
    checked by `probe-sharadar`.
    """
    from fafnir.ingest import fmp_probe as probe

    cfg = ctx.obj["config"]
    fmp = _fmp_client(cfg)
    kwargs = {}
    if symbol:
        kwargs["symbol"] = symbol.upper()
    if on_date:
        kwargs["on_date"] = _parse_date(on_date)
    report = probe.probe_prices(fmp, **kwargs)
    click.echo(probe.format_report(report))
    # `volume_ambiguous` is not a failure: it means the two feeds cannot settle the
    # question, which is a prompt to check one date against an outside source, not a
    # reason to block the run.
    passing = ("unadjusted_confirmed", "inconclusive")
    vol_passing = ("volume_raw_confirmed", "inconclusive", "volume_ambiguous")
    if report["verdict"] not in passing or report["volume_verdict"] not in vol_passing:
        raise click.ClickException(
            "Price feed check FAILED -- do not backfill until this is resolved."
        )


@source.command("probe-fund")
@click.argument("symbol")
@click.option(
    "--window",
    "window_days",
    default=10,
    show_default=True,
    type=int,
    help="Days either side of the ex-date to look for a bar",
)
@click.pass_context
def source_probe_fund(ctx, symbol, window_days):
    """Confirm a fund's NAV series is RAW before declaring funds.

    `probe-prices` settles the same question for equities using splits. Funds rarely
    split, so this asks it of distributions instead: a raw NAV drops by the
    distributed amount on the ex-date, an already-reinvested one does not. If it
    does not drop, loading fund distributions into core.corporate_action would
    adjust every one of them twice.

    Costs 3 requests and writes nothing. Run it before `fafnir track add`.
    """
    from fafnir.ingest import fmp_probe as probe

    cfg = ctx.obj["config"]
    fmp = _fmp_client(cfg)
    report = probe.probe_fund_nav(fmp, symbol.upper(), window_days=window_days)
    click.echo(probe.format_fund_report(report))
    if report["verdict"] not in ("nav_raw_confirmed", "inconclusive"):
        raise click.ClickException(
            "Fund NAV check FAILED -- do not declare funds until this is resolved. "
            "See doc/adr/0006-curated-fund-universe.md."
        )


@source.command("probe-actions")
@click.option(
    "--symbols",
    default="AAPL,MSFT,KO,SPY",
    show_default=True,
    help="Comma-separated symbols to compare. Include a reliable dividend payer.",
)
@click.option(
    "--days",
    default=90,
    show_default=True,
    type=int,
    help="Window to compare, ending today",
)
@click.pass_context
def source_probe_actions(ctx, symbols, days):
    """Confirm the market-wide action calendars match the per-symbol feeds.

    Gate for `actions_mode = "auto"`. The calendar sweep replaces two requests per
    security with two requests for the whole market, which is only sound if the
    calendar carries the same events -- and if it does not, the failure is silent: a
    missing dividend is not an error, it is an adjusted price series that is quietly
    wrong. This pulls a sample both ways and diffs them.

    Costs 2 + 2N requests and writes nothing. Probe a fund separately if you hold
    any; a fund has no listing venue and the calendar is not assumed to reach it.

    FMP only: it gates FMP's `ingest actions`, which since the cutover loads only what
    FMP alone still feeds. Sharadar's actions come from its own files.
    """
    from fafnir.ingest import fmp_probe as probe

    cfg = ctx.obj["config"]
    fmp = _fmp_client(cfg)
    syms = _split_symbols(symbols) or []
    if not syms:
        raise click.ClickException("--symbols must name at least one symbol.")
    report = probe.probe_actions(fmp, syms, days=days)
    click.echo(probe.format_actions_report(report))
    click.echo(f"FMP requests: {fmp.request_count}, bytes: {fmp.bytes_downloaded}")
    if report["verdict"] == "calendar_truncated":
        raise click.ClickException(
            "The calendar response was TRUNCATED, so this run says nothing about "
            "coverage -- the missing events all predate the earliest row the feed "
            "returned. This is a client-side paging fault, not a vendor gap. Fix "
            "FMPClient._actions_calendar and re-probe."
        )
    if report["verdict"] not in ("calendar_complete", "no_events"):
        raise click.ClickException(
            'Calendar coverage check FAILED -- keep `actions_mode = "symbol"`. '
            "See doc/adr/0007-incremental-corporate-actions.md."
        )


@source.command("vendor-gaps")
@click.option(
    "--min-sessions",
    default=2,
    show_default=True,
    type=click.IntRange(min=1),
    help="Open sessions behind the market's latest before a security counts.",
)
@click.option("--exchange", default="NASDAQ", show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def source_vendor_gaps(ctx, min_sessions, exchange, as_json):
    """List live securities FMP has stopped serving: the list for a vendor ticket.

    \b
      fafnir source vendor-gaps
      fafnir source vendor-gaps --min-sessions 3 --json

    A security is listed when it is in the nightly universe and not delisted, its
    last bar is --min-sessions behind the market, its newest payload was an
    open-ended request made after the market's latest session that returned
    nothing newer, at least 95% of its venue has a newer bar, and the newest
    delisted-companies payload does not name it. Its `stale` flag is not to be
    resolved: the security trades, the vendor does not serve it. Reads only.
    """
    from fafnir.ingest import vendor_gaps as vg

    with Database(ctx.obj["config"].dsn) as database:
        report = vg.vendor_gaps(
            database, exchange_code=exchange, min_sessions=min_sessions
        )
    if as_json:
        _dq_json(report.as_dict())
        return
    if report.market_latest is None:
        click.echo("No bars on an open session yet.")
        return
    n = len(report.gaps)
    click.echo(
        f"Market's latest session: {report.market_latest}. "
        + (
            f"{n} {'security' if n == 1 else 'securities'} the vendor stopped "
            "serving:"
            if n
            else "No security the vendor stopped serving."
        )
    )
    if not report.delisted_payload:
        click.echo(
            "  (No delisted-companies payload landed yet: the delisted test was "
            "skipped. `fafnir ingest delisted` lands one.)"
        )
    if not report.gaps:
        return
    _echo_table(
        [
            "SYMBOL",
            "ID",
            "VENUE",
            "LAST BAR",
            "BEHIND",
            "ASKED",
            "SERVED TO",
            "VENUE AHEAD",
            "OPEN FLAGS",
        ],
        [
            [
                g.symbol,
                str(g.security_id),
                g.exchange_code or "-",
                str(g.last_bar),
                str(g.sessions_behind),
                f"{g.request_from or '?'}..",
                str(g.payload_max_date or "nothing"),
                f"{g.venue_share:.0%}",
                ", ".join(f"{c} {n}" for c, n in g.open_flags.items()) or "-",
            ]
            for g in report.gaps
        ],
        right=(1, 4),
    )


@source.command("reconcile")
@click.argument("symbols")
@click.option(
    "--from",
    "from_date",
    default=None,
    help="First date compared, YYYY-MM-DD [default: 30 days ago]",
)
@click.option(
    "--vendor",
    type=click.Choice(["fmp", "sharadar"]),
    default="fmp",
    show_default=True,
    help="The vendor compared with. FMP falls back to Sharadar when it serves "
    "nothing for a symbol.",
)
@click.option(
    "--sessions",
    default=5,
    show_default=True,
    type=click.IntRange(min=1),
    help="Against Sharadar: the security's last N stored sessions.",
)
@click.pass_context
def source_reconcile(ctx, symbols, from_date, vendor, sessions):
    """Compare a sample's raw closes with a vendor's, date by date (#117).

    \b
      fafnir source reconcile AAPL,MSFT,SPY,BRK-B
      fafnir source reconcile AAPL --from 2026-10-01
      fafnir source reconcile AAPL --vendor sharadar

    `scripts/reconcile.sh` runs it weekly. A date the warehouse and the vendor
    disagree on is DRIFT when the stored bar is the vendor's own (it changed a bar it
    served), or DIFFERS when it is another vendor's (the two disagree). Dates `vendor
    correct` replaced, and bars an operator changed, are expected. Reads only; exits 1
    when no symbol could be compared.
    """
    from fafnir.ingest import reconcile as rc

    syms = _split_symbols(symbols)
    if not syms:
        raise click.ClickException("SYMBOLS must name at least one symbol.")
    cfg = ctx.obj["config"]
    today = dt.date.today()
    start = _parse_date(from_date) or today - dt.timedelta(days=rc.DEFAULT_DAYS)
    fmp = _fmp_client(cfg) if cfg.fmp_key else None
    sharadar = _sharadar_client(cfg) if cfg.sharadar_api_key else None
    click.echo(
        f"==> Reconciling {','.join(syms)}: the warehouse's raw closes against "
        f"{rc.VENDOR_NAME[vendor]}, from {start}"
    )
    with Database(cfg.dsn) as database:
        results = rc.reconcile(
            database,
            syms,
            vendor=vendor,
            from_date=start,
            to_date=today,
            fmp=fmp,
            sharadar=sharadar,
            sessions=sessions,
        )
    for line in rc.format_report(results):
        click.echo(line)
    if all(r.verdict == rc.NOT_COMPARED for r in results):
        raise click.ClickException("No symbol could be compared.")


@main.group()
def dq():
    """Data-quality checks."""


def _dq_engine(cfg, engine: Optional[str]) -> str:
    """``--engine``, else ``[dq] engine``, with a bad config value as one line."""
    if engine:
        return engine
    try:
        return cfg.dq_engine
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


@dq.command("run")
@click.option("--exchange", default="NASDAQ", show_default=True)
@click.option("--outlier-threshold", default=0.5, show_default=True, type=float)
@click.option(
    "--engine",
    type=click.Choice(["sql", "dorq", "both"]),
    help="Which checks run  [default: [dq] engine, else sql]",
)
@click.option(
    "--shadow/--no-shadow",
    default=None,
    help="dorq's flags to [dq] dorq_shadow_dir instead of the queue  "
    "[default: [dq] dorq_shadow, else shadow]",
)
@click.option(
    "--full",
    is_flag=True,
    help="dorq over every bar of every security, not the nightly lookback.",
)
@click.option(
    "--rerun",
    is_flag=True,
    help="dorq judges the latest night again although a run already judged it, "
    "over the span that run used, replacing its shadow file (after a repair).",
)
@click.option(
    "--statements/--no-statements",
    default=None,
    help="dorq also judges the statements' whole history, when the engine "
    "includes dorq  [default: [dq] dorq_statements, else no]",
)
@click.option(
    "--statements-only",
    is_flag=True,
    help="dorq on the statements alone: no SQL checks, no bars.",
)
@click.option(
    "--statements-info/--no-statements-info",
    default=None,
    help="The statements run reports info too (dorq's --show-info): on demand, as "
    "the nightly runs at warn and above  [default: [dq] dorq_statements_info, "
    "else no]",
)
@click.option(
    "--indicators/--no-indicators",
    default=None,
    help="dorq also judges the economic indicators' latest vintages, always in "
    "shadow, when the engine includes dorq  [default: [dq] dorq_indicators, "
    "else no]",
)
@click.option(
    "--indicators-only",
    is_flag=True,
    help="dorq on the economic indicators alone, in shadow: no SQL checks, no "
    "bars, no statements.",
)
@click.pass_context
def dq_run(
    ctx,
    exchange,
    outlier_threshold,
    engine,
    shadow,
    full,
    rerun,
    statements,
    statements_only,
    statements_info,
    indicators,
    indicators_only,
):
    """Run the data-quality checks; write flags to ops.data_quality_flag.

    \b
      fafnir dq run                          # [dq] engine: sql by default
      fafnir dq run --engine both            # SQL checks, and dorq in shadow
      fafnir dq run --engine dorq --full     # dorq over the whole history
      fafnir dq run --engine dorq --rerun    # dorq on a night it already judged
      fafnir dq run --statements-only        # dorq on the statements alone
      fafnir dq run --statements-only --rerun --statements-info  # with info

    The SQL engine is the gap / outlier / freshness / identity / classification
    checks. dorq (doc/dorq.md) judges every bar of the lookback for a data error
    and writes `dorq_*` flags -- or, in shadow mode, the shadow file
    `fafnir dq compare` reads, leaving the queue alone. Shadow is the default
    until the cutover criteria are met (dorq plan §7.4, §8).

    With [dq] dorq_statements (or --statements), dorq also judges the three
    statement tables' whole history, after the bars, into
    <dorq_shadow_dir>/statements/ while [dq] dorq_statements_shadow holds (the
    default). The bars run is the same with it or without it.

    dorq judges a night once. When no session has loaded since its last run (a
    failed load, a holiday, a second run by hand) it says which run judged the
    night and does nothing; the SQL checks run regardless. --rerun overrides that,
    for the bars and the statements alike.

    With [dq] dorq_indicators (or --indicators), dorq also judges the latest
    vintage of each active economic indicator series, after the rest, into
    <dorq_shadow_dir>/indicators/ (ADR 0035 §4). That run is always in shadow,
    --no-shadow included: its findings gate nothing and never reach the queue.
    The SQL engine's indicator checks (indicator_*) run with the other SQL checks.
    """
    if indicators_only and (
        statements_only or full or rerun or statements or indicators is False
    ):
        raise click.UsageError(
            "--indicators-only runs dorq on the indicators alone; it takes no "
            "--statements-only, --statements, --full, --rerun or --no-indicators."
        )
    if rerun and full:
        raise click.UsageError("--rerun is for the nightly window; --full always runs.")
    if statements_only and (full or statements is False):
        raise click.UsageError(
            "--statements-only judges the statements' whole history; it takes no "
            "--full or --no-statements."
        )
    cfg = ctx.obj["config"]
    if statements_only:
        engine, statements = "dorq", True
    if indicators_only:
        engine, statements, indicators = "dorq", False, True
    engine = _dq_engine(cfg, engine)
    if shadow is None:
        shadow = cfg.dorq_shadow
    if statements is None:
        statements = cfg.dorq_statements
    if indicators is None:
        indicators = cfg.dorq_indicators
    with Database(cfg.dsn) as database:
        if not (statements_only or indicators_only):
            _dq_run_bars(
                database, cfg, exchange, outlier_threshold, engine, shadow, full, rerun
            )
        if statements and engine in ("dorq", "both"):
            _dq_run_statements(database, cfg, exchange, rerun, statements_info)
        elif statements:
            click.echo(
                "dorq statements: not run, the engine is sql (--engine both, or"
                " --statements-only)"
            )
        if indicators and engine in ("dorq", "both"):
            _dq_run_indicators(database, cfg, shadow)
        elif indicators:
            click.echo(
                "dorq indicators: not run, the engine is sql (--engine both, or"
                " --indicators-only)"
            )


def _dq_run_bars(
    database, cfg, exchange, outlier_threshold, engine, shadow, full, rerun
):
    """`dq run`'s SQL checks and dorq's bars run, as they were before the
    statements run joined them."""
    from fafnir.dq import checks
    from fafnir.dq import dorq as dorq_engine

    if engine in ("sql", "both"):
        result = checks.run_all(
            database,
            exchange_code=exchange,
            outlier_threshold=outlier_threshold,
            factor_store_dir=cfg.factor_store_dir,
            forecast_store_dir=cfg.forecast_store_dir,
            market=cfg.dorq_market,
        )
        # Durable before dorq runs: a dorq failure must not cost the SQL flags.
        database.commit()
        click.echo(f"DQ flags written: {result}")
    if engine in ("dorq", "both"):
        settings = dorq_engine.settings_from(cfg)
        try:
            out = dorq_engine.run(
                database, settings, exchange, shadow=shadow, full=full, rerun=rerun
            )
        except dorq_engine.DorqError as exc:
            raise click.ClickException(str(exc)) from exc
        database.commit()
        if out.judged_by:
            j = out.judged_by
            at = j["started_at"].astimezone(dt.timezone.utc)
            click.echo(
                f"dorq: {out.window.as_of} was judged by run {j['ingestion_run_id']}"
                f" ({at:%Y-%m-%d %H:%M} UTC) and no newer session has loaded;"
                " nothing to judge. --rerun to judge it again."
            )
            return
        w = out.window
        span = (
            f"{w.bars_from or 'start'}..{w.as_of}"
            + (f", reporting from {w.since}" if w.since else "")
            if w.as_of
            else "no bars"
        )
        detected = sum(out.detected.values())
        if shadow:
            click.echo(
                f"dorq {out.version} ({span}): {_plural(detected, 'violation')}"
                f" written to the shadow file {out.shadow_file}"
            )
        else:
            click.echo(
                f"dorq {out.version} ({span}): {_plural(detected, 'violation')},"
                f" DQ flags written: {out.flagged}"
            )
        b = out.backfill
        if b and b["securities"]:
            n = b["securities"]
            whose = f"{n} {'security' if n == 1 else 'securities'}"
            why = ", ".join(f"{k} {v}" for k, v in (b.get("reasons") or {}).items())
            left = len(b.get("left_out") or ())
            click.echo(
                f"  backfill: {whose} with history before {b['before']} new or"
                " rewritten"
                + (f" ({why})" if why else "")
                + " -- "
                + (
                    f"{len(b['security_ids'])} judged, {left} left out over "
                    "dorq_backfill_max; use --full for the rest -- "
                    if left
                    else ""
                )
                + f"{_plural(b['reports'], 'violation')}, included above"
            )


def _dq_run_indicators(database, cfg, shadow):
    """dorq's indicator run (:mod:`fafnir.dq.dorq_indicators`), always in shadow,
    and its line. It writes nothing to the warehouse."""
    from fafnir.dq import checks
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_indicators

    if not checks.indicator_tables_exist(database):
        click.echo("dorq indicators: not run, no indicator tables (migration 0057)")
        return
    settings = dorq_engine.settings_from(cfg)
    try:
        out = dorq_indicators.run(
            database,
            settings,
            checks.indicator_today(),
            base_config=cfg.dorq_indicators_config or None,
        )
    except dorq_engine.DorqError as exc:
        raise click.ClickException(f"dorq indicators: {exc}") from exc
    finally:
        database.rollback()  # it only read; end the transaction it opened
    detected = sum(out.detected.values())
    note = "" if shadow else " (always in shadow: --no-shadow is for the bars)"
    click.echo(
        f"dorq indicators {out.version} (as of {out.as_of},"
        f" {_plural(len(out.series), 'series', 'series')}):"
        f" {_plural(detected, 'violation')} written to the shadow file"
        f" {out.shadow_file}{note}"
    )


def _dq_run_statements(database, cfg, exchange, rerun, show_info=None):
    """dorq's statements run (:mod:`fafnir.dq.dorq_statements`), and its line.
    ``show_info`` None takes ``[dq] dorq_statements_info``."""
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_statements

    settings = dorq_engine.settings_from(cfg)
    shadow = cfg.dorq_statements_shadow
    started = time.monotonic()
    try:
        out = dorq_statements.run(
            database,
            settings,
            exchange,
            shadow=shadow,
            rerun=rerun,
            show_info=show_info,
        )
    except dorq_engine.DorqError as exc:
        raise click.ClickException(f"dorq statements: {exc}") from exc
    database.commit()
    if out.judged_by:
        j = out.judged_by
        at = j["started_at"].astimezone(dt.timezone.utc)
        click.echo(
            f"dorq statements: {out.window.as_of} was judged by run"
            f" {j['ingestion_run_id']} ({at:%Y-%m-%d %H:%M} UTC); nothing to judge."
            " --rerun to judge it again."
        )
        return
    if not out.version:
        click.echo("dorq statements: nothing to judge (no statements or no session)")
        return
    detected = sum(out.detected.values())
    took = f"{time.monotonic() - started:.1f} s"
    peak = (out.usage or {}).get("dorq_max_rss_mb")
    if peak is not None:
        # The figure #219 asks the host for, with the time.
        took += f", dorq peak {peak:.0f} MB"
    if shadow:
        click.echo(
            f"dorq statements {out.version} (as of {out.window.as_of}, {took}):"
            f" {_plural(detected, 'violation')} written to the shadow file"
            f" {out.shadow_file}"
        )
    else:
        click.echo(
            f"dorq statements {out.version} (as of {out.window.as_of}, {took}):"
            f" {_plural(detected, 'violation')}, DQ flags written: {out.flagged}"
        )


@dq.command("compare")
@click.argument(
    "shadow_files", nargs=-1, type=click.Path(dir_okay=False), metavar="[FILE]..."
)
@click.option(
    "--labels",
    type=click.Path(exists=True, dir_okay=False, allow_dash=True),
    help="Labels (`dq export-labels`) to measure precision against; `-` is stdin.",
)
@click.option(
    "--labels-from-db",
    is_flag=True,
    help="The warehouse's own labels, as `dq export-labels` would write them, with "
    "no file. The normal way.",
)
@click.option(
    "--labels-ignore-time",
    is_flag=True,
    help="Judge with every label, including repairs made after the night ran "
    "(calibration-style).",
)
@click.option("--verified-only", is_flag=True, help="Only labels marked verified.")
@click.option(
    "--slack",
    default=3,
    show_default=True,
    type=int,
    help="Calendar days a report may sit from a flag or label and still match.",
)
@click.option(
    "--dorq-eval",
    "dorq_eval",
    type=click.Path(dir_okay=False),
    help="Also run dorq-eval on the same night and labels, and say where it "
    "disagrees  [default: dorq-eval beside [dq] dorq_path, when there is one]",
)
@click.option(
    "--statements",
    is_flag=True,
    help="Statements nights (<dorq_shadow_dir>/statements/) against the SQL "
    "fundamentals checks dorq succeeds, not bars.",
)
@click.option(
    "--audit",
    "audit_cycles",
    multiple=True,
    metavar="CYCLE",
    help="The cutover gate on an audit cycle (DE-04): weighted precision and "
    "recall with intervals, the paired test, calibration and volume, and the "
    "verdict. Give it more than once for consecutive cycles.",
)
@click.option(
    "--pool",
    is_flag=True,
    help="With --audit: the recall line on the named cycles' confirmed errors "
    "together (DE-06): one domain, one dorq, consecutive cycles by night. "
    "Everything else stays per cycle.",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def dq_compare(
    ctx,
    shadow_files,
    labels,
    labels_from_db,
    labels_ignore_time,
    verified_only,
    slack,
    dorq_eval,
    statements,
    audit_cycles,
    pool,
    as_json,
):
    """Compare shadow nights of dorq with the SQL checks and the labels.

    \b
      fafnir dq compare                                # the newest shadow night
      fafnir dq compare --labels-from-db               # with precision
      fafnir dq compare var/dorq-shadow/2026-10-1{2,3,4}.jsonl --labels-from-db
      fafnir dq export-labels --out - | fafnir dq compare --labels -

    Overlap: of the outlier / gap / stale flags keyed in the night's window
    (within the slack), how many dorq also reports, and how many of dorq's reports
    no SQL check made. Recall is on the flags whose condition still held when
    dorq ran, as the run's snapshot recorded them; stale flags keyed before the
    window that still held get a line of their own. New flags: the conditions this
    night holds that the previous night's file did not, against the SQL flags
    written between the two runs (the bar is 70% fewer). Precision, with labels:
    strict (right) and fault (right or another fault) per code, at warn and above
    and at error, judged only by the labels that applied when the night's run
    started. Several files add a summary over their distinct conditions. Reads
    only.

    --statements compares statements nights instead: of the thirteen SQL
    fundamentals checks dorq succeeds, the flags open when the night's run
    started and how many a successor report covers (same security, and the
    statement, period, fiscal year or span the flag names); the standing count at
    warn and above (the bar is 30% of the SQL checks' or less); new flags per
    night; and, with labels about statements, precision, and both engines'
    recall on the confirmed errors (dorq's reports, and the SQL checks' flags
    open or closed by the night's start).
    """
    import sys
    from pathlib import Path

    from fafnir.dq import compare as cmp
    from fafnir.dq import compare_statements as cst
    from fafnir.dq import dorq as dorq_engine

    cfg = ctx.obj["config"]
    if pool and not audit_cycles:
        raise click.ClickException("--pool pools audit cycles: name them with --audit.")
    if audit_cycles:
        if shadow_files or labels or labels_from_db or statements or dorq_eval:
            raise click.ClickException(
                "--audit reads its cycles' own nights and labels: give it alone."
            )
        _dq_compare_audit(cfg, audit_cycles, as_json, pooled=pool)
        return
    if labels and labels_from_db:
        raise click.ClickException("--labels or --labels-from-db, not both.")
    if (labels_ignore_time or verified_only) and not (labels or labels_from_db):
        raise click.ClickException(
            "--labels-ignore-time and --verified-only qualify --labels / "
            "--labels-from-db."
        )
    if statements and dorq_eval:
        raise click.ClickException(
            "--dorq-eval compares bars nights, not --statements."
        )
    paths = [Path(p) for p in shadow_files]
    where = cfg.dorq_shadow_dir
    if statements:
        settings = dorq_engine.settings_from(cfg)
        where = str(Path(cfg.dorq_shadow_dir) / "statements")
    if not paths:
        newest = (
            cst.latest_shadow_file(settings)
            if statements
            else cmp.latest_shadow_file(cfg.dorq_shadow_dir)
        )
        paths = [newest] if newest is not None else []
    if not paths or not all(p.is_file() for p in paths):
        missing = [str(p) for p in paths if not p.is_file()]
        run_hint = (
            "`fafnir dq run --statements-only` ([dq] dorq_statements_shadow is the "
            "default)"
            if statements
            else "`fafnir dq run --engine both` (shadow is the default)"
        )
        raise click.ClickException(
            (f"No such shadow file: {', '.join(missing)}." if missing else "")
            or f"No shadow file in {where}. Run {run_hint} first."
        )
    try:
        if labels == "-":
            label_rows = cmp.parse_labels(sys.stdin, "stdin")
        else:
            label_rows = cmp.read_labels(Path(labels)) if labels else None
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if statements:
        with Database(cfg.dsn) as database:
            if labels_from_db:
                label_rows = cmp.labels_from_db(database)
            nights = [
                cst.compare(
                    database,
                    path,
                    labels=label_rows,
                    slack_days=slack,
                    labels_ignore_time=labels_ignore_time,
                    verified_only=verified_only,
                )
                for path in paths
            ]
        if as_json:
            _dq_json(
                nights[0].as_dict()
                if len(nights) == 1
                else {"nights": [n.as_dict() for n in nights]}
            )
            return
        click.echo(
            ("\n\n" + "=" * 78 + "\n\n").join(map(cst.format_comparison, nights))
        )
        return
    if dorq_eval is None:
        beside = Path(cfg.dorq_path).with_name("dorq-eval")
        dorq_eval = str(beside) if beside.is_file() else None
    with Database(cfg.dsn) as database:
        if labels_from_db:
            label_rows = cmp.labels_from_db(database)
        results = [
            cmp.compare(
                database,
                path,
                labels=label_rows,
                slack_days=slack,
                labels_ignore_time=labels_ignore_time,
                verified_only=verified_only,
            )
            for path in paths
        ]
    if dorq_eval and label_rows is not None:
        for c in results:
            ev = cmp.run_dorq_eval(
                dorq_eval,
                Path(c.shadow_file),
                label_rows,
                c.state_at,
                ignore_time=labels_ignore_time,
                verified_only=verified_only,
            )
            ev["disagreements"] = cmp.eval_disagreements(c, ev)
            c.dorq_eval = ev
    summary = cmp.summarize(results) if len(results) > 1 else None
    if as_json:
        _dq_json(summary.as_dict() if summary else results[0].as_dict())
        return
    for i, c in enumerate(results):
        if i:
            click.echo("\n" + "=" * 78 + "\n")
        click.echo(cmp.format_comparison(c))
    if summary is not None:
        click.echo("\n" + "=" * 78 + "\n")
        click.echo(cmp.format_summary(summary))


@dq.command("sample")
@click.argument("shadow_file", required=False, type=click.Path(dir_okay=False))
@click.option(
    "--domain",
    type=click.Choice(["bars", "statements"]),
    help="Draw an audit cycle of this domain (DE-03) instead of the DR-0914 "
    "statements sample.",
)
@click.option("--cycle", "cycle_id", help="With --domain: the new cycle's id.")
@click.option(
    "--night",
    metavar="YYYY-MM-DD",
    help="With --domain: the shadow night to sample  [default: the newest]",
)
@click.option(
    "--size",
    default=200,
    show_default=True,
    type=click.IntRange(min=1),
    help="Conditions in all (more when the codes' minimum needs them).",
)
@click.option(
    "--per-code",
    type=click.IntRange(min=0),
    help="At least this many of every code, or all a code has  [default: 10; "
    "with --domain, the units each dorq code should give: 8 bars, 6 statements]",
)
@click.option(
    "--per-check",
    type=click.IntRange(min=0),
    help="With --domain: units from each SQL check's new flags, and as many from "
    "its standing ones  [default: 10 bars, 6 statements]",
)
@click.option(
    "--errors",
    type=click.IntRange(min=0),
    help="With --domain: units from dorq's reports at error  [default: 25, 20]",
)
@click.option(
    "--withheld",
    type=click.IntRange(min=0),
    help="With --domain statements: units from the reports the ingest withholds "
    "[default: 10]",
)
@click.option(
    "--random",
    "random_n",
    type=click.IntRange(min=0),
    help="With --domain: units neither engine keyed  [default: 40, 30]",
)
@click.option(
    "--near",
    type=click.IntRange(min=0),
    help="With --domain bars: of those, units near the thresholds  [default: 25]",
)
@click.option("--exchange", default="NASDAQ", show_default=True)
@click.option(
    "--seed",
    default=1,
    show_default=True,
    type=int,
    help="The same night and seed give the same sample.",
)
@click.option(
    "--out",
    "out_path",
    default="-",
    show_default=True,
    type=click.Path(dir_okay=False, allow_dash=True),
    help="The CSV; `-` is stdout. Not with --domain.",
)
@click.option("--by", "by", help="With --domain: who drew it  [default: the OS user]")
@click.option("--note", help="With --domain: a note on the cycle.")
@click.option(
    "--dry-run", is_flag=True, help="With --domain: show the design; write nothing."
)
@click.pass_context
def dq_sample(
    ctx,
    shadow_file,
    domain,
    cycle_id,
    night,
    size,
    per_code,
    per_check,
    errors,
    withheld,
    random_n,
    near,
    exchange,
    seed,
    out_path,
    by,
    note,
    dry_run,
):
    """A sample of a night to verify: an audit cycle (DE-03), or the DR-0914
    statements sample.

    \b
      fafnir dq sample --domain bars --cycle 2026-11-24-bars --seed 1124
      fafnir dq sample --domain statements --cycle 2026-11-24-st --seed 1124 --dry-run
      fafnir dq sample --out sample.csv          # DR-0914: the newest statements night
      fafnir dq sample <dorq_shadow_dir>/statements/2026-11-20.jsonl --seed 7

    With --domain, an audit cycle for the cutover gate (doc/dorq.md, "The audit"):
    the night's frame is every unit either engine keyed (dorq's conditions at warn
    and above, by code; the SQL checks' flags open when dorq ran, new and
    standing, by check) and the units neither keyed (random bars and missing
    sessions, with those near the thresholds, or statement periods). Each unit is
    drawn with a known probability by a hash of the seed, so the same night and
    seed give the same cycle on any host. The cycle and its units, with the data
    as it stood, go to ops.dq_audit_cycle and ops.dq_audit_item; `dq audit
    worksheet` gives the verifier the blind worksheet.

    The night's distinct conditions at warn and above, about one security each:
    --per-code of every code (or all it has), then the rest of --size in an order
    fixed by --seed. Each row has the report's scope and message, the company's
    filings on EDGAR, and the two `dq label add --verified` commands that state its
    verdict: `confirm` (a data error, with the code) or `refute` (a market fact on
    the code). Then `dq compare --statements --labels-from-db --verified-only`
    measures precision on the sample. Reads only.
    """
    import sys
    from pathlib import Path

    from fafnir.dq import compare_statements as cst
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import sample as smp

    cfg = ctx.obj["config"]
    audit_only = {
        "--cycle": cycle_id,
        "--night": night,
        "--per-check": per_check,
        "--errors": errors,
        "--withheld": withheld,
        "--random": random_n,
        "--near": near,
        "--by": by,
        "--note": note,
        "--dry-run": dry_run or None,
    }
    if domain:
        _dq_audit_sample(
            cfg,
            domain,
            shadow_file,
            cycle_id=cycle_id,
            night=night,
            counts={
                "per_code": per_code,
                "per_check": per_check,
                "errors": errors,
                "withheld": withheld,
                "random": random_n,
                "near": near,
            },
            exchange=exchange,
            seed=seed,
            by=by or _os_user(),
            note=note,
            dry_run=dry_run,
        )
        return
    given = [name for name, value in audit_only.items() if value is not None]
    if given:
        raise click.ClickException(f"{', '.join(given)}: only with --domain.")
    per_code = 10 if per_code is None else per_code
    if shadow_file:
        path: Optional[Path] = Path(shadow_file)
    else:
        path = cst.latest_shadow_file(dorq_engine.settings_from(cfg))
    if path is None or not path.is_file():
        where = Path(cfg.dorq_shadow_dir) / "statements"
        raise click.ClickException(
            f"No such shadow file: {path}."
            if path is not None
            else f"No shadow file in {where}. Run `fafnir dq run --statements-only` "
            "first."
        )
    drawn = smp.draw(
        dorq_engine.read_records(path), size=size, per_code=per_code, seed=seed
    )
    with Database(cfg.dsn) as database:
        sample_rows = smp.rows(database, drawn)
    if out_path == "-":
        smp.write_csv(sys.stdout, sample_rows)
    else:
        with open(out_path, "w", encoding="utf-8", newline="") as fh:
            smp.write_csv(fh, sample_rows)
    click.echo(smp.summary(drawn, str(path)), err=True)


def _dq_audit_sample(
    cfg,
    domain,
    shadow_file,
    *,
    cycle_id,
    night,
    counts,
    exchange,
    seed,
    by,
    note,
    dry_run,
):
    """`dq sample --domain`: draw an audit cycle and store it."""
    from dataclasses import replace
    from pathlib import Path

    from fafnir.dq import audit
    from fafnir.dq import compare as cmp
    from fafnir.dq import compare_statements as cst
    from fafnir.dq import dorq as dorq_engine

    if not cycle_id:
        raise click.ClickException("--domain needs --cycle (the new cycle's id).")
    if shadow_file and night:
        raise click.ClickException("A shadow file or --night, not both.")
    settings = dorq_engine.settings_from(cfg)
    if domain == "bars":
        where = Path(cfg.dorq_shadow_dir)
        newest = cmp.latest_shadow_file(cfg.dorq_shadow_dir)
    else:
        where = Path(cfg.dorq_shadow_dir) / "statements"
        newest = cst.latest_shadow_file(settings)
    if shadow_file:
        path = Path(shadow_file)
    elif night:
        path = where / f"{_parse_date(night).isoformat()}.jsonl"
    else:
        path = newest
    if path is None or not path.is_file():
        raise click.ClickException(f"No {domain} shadow file: {path or where}.")
    if counts.get("withheld") and domain == "bars":
        raise click.ClickException("--withheld is for statements.")
    if counts.get("near") and domain == "statements":
        raise click.ClickException("--near is for bars.")
    targets = audit.DEFAULT_TARGETS[domain]
    targets = replace(targets, **{k: v for k, v in counts.items() if v is not None})
    with Database(cfg.dsn) as database:
        if audit.load_cycle(database, cycle_id) is not None:
            raise click.ClickException(f"Cycle {cycle_id} exists.")
        cycle = audit.draw_cycle(
            database,
            domain,
            path,
            cycle_id=cycle_id,
            seed=seed,
            targets=targets,
            exchange_code=exchange,
        )
        click.echo(audit.format_design(cycle))
        if dry_run:
            click.echo("\nDry run: nothing written.")
            return
        audit.write_cycle(database, cycle, by=by, note=note)
        written = database.fetchval(
            "SELECT count(*) FROM ops.dq_audit_item WHERE cycle_id = %s", (cycle_id,)
        )
    click.echo(f"\nWrote cycle {cycle_id}: {written} units.")


@dq.group("audit")
def dq_audit():
    """The audit cycles that decide the dorq cutover (DE-03, #268).

    \b
      fafnir dq sample --domain bars --cycle C --seed N   # draw a cycle
      fafnir dq audit worksheet C --out ws.jsonl         # the blind worksheet
      fafnir dq audit verdicts C verdicts.jsonl --by claude
      fafnir dq audit worksheet C --second --out ws2.jsonl
      fafnir dq audit verdicts C second.jsonl --second --by claude-second
      fafnir dq compare --audit C                        # the gate
    """


@dq_audit.command("list")
@click.pass_context
def dq_audit_list(ctx):
    """The cycles, with how far their verification has got. Reads only."""
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        rows = database.fetchall("""
            SELECT c.cycle_id, c.domain, c.night, c.seed, c.dorq_version,
                   c.withdrawn_at,
                   count(i.*) AS units,
                   count(*) FILTER (WHERE i.status = 'judged') AS judged,
                   count(*) FILTER (WHERE i.status = 'unverifiable') AS unverifiable,
                   count(*) FILTER (WHERE i.second_check) AS second,
                   count(*) FILTER (WHERE i.second IS NOT NULL) AS second_done
              FROM ops.dq_audit_cycle c
              LEFT JOIN ops.dq_audit_item i ON i.cycle_id = c.cycle_id
             GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY c.night, c.cycle_id
            """)
    _echo_table(
        [
            "CYCLE",
            "DOMAIN",
            "NIGHT",
            "SEED",
            "DORQ",
            "UNITS",
            "JUDGED",
            "UNVER",
            "2ND",
            "GATE",
        ],
        [
            [
                r["cycle_id"],
                r["domain"],
                str(r["night"]),
                str(r["seed"]),
                r["dorq_version"] or "",
                str(r["units"]),
                str(r["judged"]),
                str(r["unverifiable"]),
                f"{r['second_done']}/{r['second']}",
                (
                    f"withdrawn {r['withdrawn_at']:%Y-%m-%d}"
                    if r["withdrawn_at"]
                    else ""
                ),
            ]
            for r in rows
        ],
        right=(3, 5, 6, 7),
    )


@dq_audit.command("withdraw")
@click.argument("cycle_id")
@click.option(
    "-m",
    "--reason",
    help="Why the gate should not read this cycle (required unless --undo).",
)
@click.option("--undo", is_flag=True, help="Take a withdrawal back: the cycle counts.")
@click.option("--by", "by", help="Who decided  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Say what would change; write nothing.")
@click.pass_context
def dq_audit_withdraw(ctx, cycle_id, reason, undo, by, dry_run):
    """Withdraw a cycle from the cutover gate, keeping its labels.

    For a cycle that should not have been drawn: its night turned out not to be
    ordinary (doc/audit/coordinator.md), say a load that failed after the shadow had
    run on it. The units and their verified labels stay, for calibration and
    `dq export-labels`. `dq compare --audit` still shows its gate, for
    information, with the verdict "withdrawn"; `--pool` refuses it by name and
    steps over it in a window, naming it and the reason; no streak counts it.

      fafnir dq audit withdraw 2026-12-02-bars -m "fafnir-daily OOM-killed mid-load"
      fafnir dq audit withdraw 2026-12-02-bars --undo
    """
    from fafnir.dq import audit

    if undo == bool(reason):
        raise click.UsageError("Give a reason (-m), or --undo, not both.")
    cfg = ctx.obj["config"]
    who = by or _os_user()
    with Database(cfg.dsn) as database:
        cycle = audit.load_cycle(database, cycle_id)
        if cycle is None:
            raise click.ClickException(f"No cycle {cycle_id}.")
        if undo and not cycle.get("withdrawn_at"):
            raise click.ClickException(f"{cycle_id} is not withdrawn.")
        if not undo and cycle.get("withdrawn_at"):
            raise click.ClickException(
                f"{cycle_id} was withdrawn on {cycle['withdrawn_at']:%Y-%m-%d} by "
                f"{cycle['withdrawn_by']}: {cycle['withdrawn_reason']}"
            )
        what = (
            f"{cycle_id} would count in the gate again"
            if undo
            else f"{cycle_id} would be withdrawn from the gate: {reason.strip()}"
        )
        if dry_run:
            click.echo(f"Dry run: {what}. Nothing changed.")
            return
        audit.withdraw_cycle(
            database, cycle_id, reason=None if undo else reason, by=who
        )
    click.echo(
        f"{cycle_id} counts in the gate again."
        if undo
        else f"Withdrew {cycle_id} from the gate; its labels stay."
    )


@dq_audit.command("worksheet")
@click.argument("cycle_id")
@click.option(
    "--second", is_flag=True, help="Only the units drawn for the second verification."
)
@click.option(
    "--out",
    "out_path",
    default="-",
    show_default=True,
    type=click.Path(dir_okay=False, allow_dash=True),
    help="The JSONL; `-` is stdout.",
)
@click.pass_context
def dq_audit_worksheet(ctx, cycle_id, second, out_path):
    """The blind worksheet of a cycle: per unit, its number and the data as it
    stood when drawn. Never the strata, the probability, what either engine said,
    or a verdict: the verifier judges each unit on an outside source alone.
    Reads only.

    Each line is one unit. A verdict file answers it line for line (doc/dorq.md,
    "The audit"): {"item", "verdict": error|correct|unverifiable, "kind",
    "source", "value", "note", "first", "last", "line_items"}.
    """
    import sys

    from fafnir.dq import audit

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        cycle = audit.load_cycle(database, cycle_id)
        if cycle is None:
            raise click.ClickException(f"No cycle {cycle_id}.")
        rows = audit.worksheet(
            cycle, audit.load_items(database, cycle_id), second=second
        )
    if out_path == "-":
        n = audit.write_jsonl(rows, sys.stdout)
    else:
        with open(out_path, "w", encoding="utf-8") as fh:
            n = audit.write_jsonl(rows, fh)
    click.echo(f"{n} units.", err=True)


@dq_audit.command("verdicts")
@click.argument("cycle_id")
@click.argument(
    "verdict_file", type=click.Path(exists=True, dir_okay=False, allow_dash=True)
)
@click.option(
    "--second",
    is_flag=True,
    help="The blind second verification: kept on the units, never as labels.",
)
@click.option(
    "--replace",
    is_flag=True,
    help="Re-verify units already judged: their labels are revoked and replaced.",
)
@click.option("--by", "by", help="Who verified  [default: the OS user]")
@click.option(
    "--dry-run", is_flag=True, help="Check the file and count; write nothing."
)
@click.pass_context
def dq_audit_verdicts(ctx, cycle_id, verdict_file, second, replace, by, dry_run):
    """Store a cycle's verdicts. A first verdict becomes labels (verified, with the
    cycle, the unit and the weight); `dq export-labels` writes them with dorq's
    `sample` and `weight`. Every verdict cites its outside source and the value
    read there. VERDICT_FILE `-` is stdin: on the host the fafnir user reads none
    of the agent's files.

    \b
      fafnir dq audit verdicts C - --by claude --dry-run < verdicts.jsonl
    """
    import sys

    from fafnir.dq import audit

    cfg = ctx.obj["config"]
    if second and replace:
        raise click.ClickException("--replace is for first verdicts.")
    with Database(cfg.dsn) as database:
        cycle = audit.load_cycle(database, cycle_id)
        if cycle is None:
            raise click.ClickException(f"No cycle {cycle_id}.")
        items = audit.load_items(database, cycle_id)
        by_no = {int(i["item_no"]): i for i in items}
        try:
            if verdict_file == "-":
                verdicts = audit.parse_verdicts(sys.stdin, cycle["domain"], by_no)
            else:
                with open(verdict_file, encoding="utf-8") as fh:
                    verdicts = audit.parse_verdicts(fh, cycle["domain"], by_no)
        except audit.VerdictError as exc:
            raise click.ClickException(f"{verdict_file}: {exc}") from exc
        result = audit.import_verdicts(
            database,
            cycle,
            items,
            verdicts,
            by=by or _os_user(),
            second=second,
            replace=replace,
            dry_run=dry_run,
        )
    if result.refused:
        raise click.ClickException(
            "Refused, nothing written:\n  " + "\n  ".join(result.refused)
        )
    what = "second verdicts" if second else "verdicts"
    click.echo(
        f"{'Dry run: would store' if dry_run else 'Stored'} {result.items} {what}"
        + (
            ""
            if second
            else f": {result.labels} labels, {result.unverifiable} unverifiable"
            + (f", {result.replaced} re-verified" if result.replaced else "")
        )
        + "."
    )


def _dq_compare_audit(cfg, cycle_ids, as_json, *, pooled: bool = False) -> None:
    """`dq compare --audit`: the gate on each cycle, then, per domain, how many
    consecutive cycles (by night) met it. With ``pooled`` (DE-06), the recall line
    over the cycles' confirmed errors together, and each cycle's verdict with the
    recall line of the pool of it and the cycles before it."""
    from fafnir.dq import audit

    gates = []
    with Database(cfg.dsn) as database:
        for cycle_id in dict.fromkeys(cycle_ids):
            cycle = audit.load_cycle(database, cycle_id)
            if cycle is None:
                raise click.ClickException(f"No cycle {cycle_id}.")
            gates.append(
                audit.gate(
                    cycle,
                    audit.load_items(database, cycle_id),
                    audit.cycle_labels(database, cycle_id),
                    scope=audit.night_scope(database, cycle),
                )
            )
        stored = (
            database.fetchall(
                "SELECT cycle_id, night, CASE WHEN withdrawn_at IS NOT NULL "
                "THEN withdrawn_reason END AS withdrawn "
                "FROM ops.dq_audit_cycle WHERE domain = %s",
                (gates[0].domain,),
            )
            if pooled
            else []
        )
    whole = None
    if pooled:
        try:
            whole = audit.pool_window(gates, stored)
        except audit.PoolRefused as exc:
            raise click.ClickException(str(exc)) from exc
    streak: dict[str, int] = {}
    for g in sorted(gates, key=lambda g: (g.domain, g.night)):
        if g.withdrawn:  # neither counts nor breaks a streak
            streak.setdefault(g.domain, 0)
            continue
        verdict = g.pooled_verdict if pooled else g.verdict
        streak[g.domain] = streak.get(g.domain, 0) + 1 if verdict == "met" else 0
    if as_json:
        _dq_json(
            {
                "cycles": [g.as_dict() for g in gates],
                "consecutive_met": streak,
                **({"pooled": whole.as_dict()} if whole is not None else {}),
            }
        )
        return
    for i, g in enumerate(gates):
        if i:
            click.echo("\n" + "=" * 78 + "\n")
        click.echo(audit.format_gate(g))
        if pooled:
            click.echo(f"  verdict with the pooled recall line: {g.pooled_verdict}")
    if whole is not None:
        click.echo("\n" + "=" * 78 + "\n")
        click.echo(audit.format_pool(whole))
    if len(gates) > 1:
        click.echo("")
        for domain, n in sorted(streak.items()):
            click.echo(
                f"{domain}: met on the last {n} consecutive cycle(s)"
                + (" with the pooled recall line" if pooled else "")
                + "; the cutover needs 2."
            )


@dq.command("export-labels")
@click.option(
    "--out",
    "out_path",
    required=True,
    type=click.Path(dir_okay=False, allow_dash=True),
    help="The labels, as JSON Lines (dorq's doc/labels.md). `-` is stdout.",
)
@click.option(
    "--restore",
    "restore_path",
    type=click.Path(dir_okay=False),
    help="Also write the repaired bars as they stood, for dorq --restore.",
)
@click.option(
    "--restore-actions",
    "actions_path",
    type=click.Path(dir_okay=False),
    help="Also write the deleted and re-dated corporate actions as they stood, "
    "in the shape of dorq's --actions file.",
)
@click.option(
    "--restore-statements",
    "statements_path",
    type=click.Path(dir_okay=False),
    help="Also write the statement rows SF1 corrected, as they stood, in the shape "
    "of the statements dorq reads.",
)
@click.option(
    "--verified-only",
    is_flag=True,
    help="Only labels marked verified: flags closed --per-flag, and stated labels "
    "added --verified.",
)
@click.option(
    "--drop-unverified",
    is_flag=True,
    help="Leave out the labels marked unverified (flags closed --by-rule), and keep "
    "those that say neither: for `dorq calibrate` before 0.16.0, which does not "
    "read `verified`.",
)
@click.pass_context
def dq_export_labels(
    ctx,
    out_path,
    restore_path,
    actions_path,
    statements_path,
    verified_only,
    drop_unverified,
):
    """Write the warehouse's repairs, judged flags and stated labels for dorq.

    \b
      fafnir dq export-labels --out labels.jsonl --restore before.csv
      fafnir dq export-labels --out - | fafnir dq compare --labels -
      dorq calibrate bars.csv --labels labels.jsonl --restore before.csv ...

    A repair (ops.operator_override, reason data_error) is a confirmed data error,
    and the override keeps the row as it stood, so --restore and --restore-actions
    put the evidence back. An outlier or dorq flag closed by judgement is a market
    fact. Labels a person stated (`fafnir dq label`) are merged in, and win over a
    derived label on the same security, dates and class. Every label carries
    decided_at and applies_until: a repair's label stops applying when the repair
    was made. See fafnir.dq.labels for what each becomes and what is left out.
    Reads only.

    The statements' labels come from SF1's corrections (the superseded rows keep
    the values as they stood, which --restore-statements writes) and from closed
    statement flags: accepted is a filing fact, resolved after SF1 corrected the
    period a data error.

    A label is marked `verified: false` where a flag was closed --by-rule, as the
    bulk acceptances were. dorq 0.16.0 and later leave those out of a calibration
    ([calibration] unverified, "exclude" by default); with an older dorq, pass
    --drop-unverified, so a by-rule decision does not teach the fit as much as one
    checked on EDGAR (DE-15).
    """
    from pathlib import Path

    from fafnir.dq import checks
    from fafnir.dq import labels as lb

    with Database(ctx.obj["config"].dsn) as database:
        export = lb.build(
            database, verified_only=verified_only, drop_unverified=drop_unverified
        )
        items = None
        if statements_path and checks.statements_exist(database):
            from fafnir.dq.dorq_statements import line_items

            items = [str(i["column_name"]) for i in line_items(database)]
    to_stdout = out_path == "-"
    lb.write(
        export,
        Path(out_path) if not to_stdout else "-",
        Path(restore_path) if restore_path else None,
        Path(actions_path) if actions_path else None,
        Path(statements_path) if statements_path else None,
        items,
    )
    # With the labels on stdout, the summary goes to stderr so a pipe reads JSONL.
    kinds = ", ".join(f"{k} {n}" for k, n in export.by_kind().items()) or "none"
    where = "stdout" if to_stdout else out_path
    click.echo(
        f"Wrote {_plural(len(export.labels), 'label')} to {where} ({kinds}).",
        err=to_stdout,
    )
    if restore_path:
        click.echo(
            f"Wrote {_plural(len(export.restore), 'bar')} as they stood to "
            f"{restore_path}.",
            err=to_stdout,
        )
    if statements_path:
        click.echo(
            f"Wrote {_plural(len(export.restore_statements), 'statement row')} as "
            f"they stood to {statements_path}.",
            err=to_stdout,
        )
    if actions_path:
        click.echo(
            f"Wrote {_plural(len(export.restore_actions), 'corporate action')} as "
            f"they stood to {actions_path}.",
            err=to_stdout,
        )


@dq.command("export-calibration")
@click.option(
    "--out-dir",
    required=True,
    type=click.Path(file_okay=False),
    help="The directory the files go to; created if it is not there.",
)
@click.option("--exchange", default="NASDAQ", show_default=True)
@click.pass_context
def dq_export_calibration(ctx, out_dir, exchange):
    """Write what `dorq calibrate` reads to refit the bars run's settings.

    \b
      fafnir dq export-calibration --out-dir /var/lib/fafnir/dorq-fit

    The verified labels on bars, the bars and actions as they stood before the
    repairs, and the calendar, actions, metadata and market `dq run` gives dorq. The
    bars are the whole history of each security with such a label, and the nightly's
    window ([dq] dorq_lookback_sessions) of every other: dorq learns a class's
    volatility from those, and needs no label for it. `dorq calibrate` holds every
    bar it is given, and the whole warehouse would not fit in the host's memory.

    Prints the `dorq calibrate` command for the files. Reads only.
    """
    import shlex
    from pathlib import Path

    from fafnir.dq import calibration
    from fafnir.dq import dorq as dq_engine

    settings = dq_engine.settings_from(ctx.obj["config"])
    try:
        with Database(ctx.obj["config"].dsn) as database:
            export = calibration.export(database, settings, exchange, Path(out_dir))
    except dq_engine.DorqError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"Wrote {_plural(export.labels, 'label')} on "
        f"{_plural(export.labelled, 'security', 'securities')} and "
        f"{export.bars_bytes / 1e6:,.0f} MB of bars to {out_dir}."
    )
    if export.left_out:
        click.echo(
            f"Left out {_plural(export.left_out, 'label')} on bars not marked "
            "verified, which dorq's fit does not read."
        )
    click.echo("")
    click.echo(shlex.join(export.command))


# ---------------------------------------------------------------------------
# dq label: labels a person states (ops.dq_label)
# ---------------------------------------------------------------------------


@dq.group("label")
def dq_label():
    """State what was true about a series, for measuring dorq.

    A label is derived automatically only where the disposition is unambiguous: a
    repair, an outlier or dorq flag accepted or resolved. Everything else -- a feed
    gap, a stale feed on odd lots, a real distribution, a vendor's wrong
    instrument, a cohort of real moves -- is stated here, by someone who checked.
    `fafnir dq export-labels` and `dq compare --labels-from-db` merge these in.
    A label changes no data and no flag.
    """


def _label_members(value: Optional[str]) -> Optional[list[int]]:
    if not value:
        return None
    try:
        return sorted({int(v) for v in value.split(",") if v.strip()})
    except ValueError as exc:
        raise click.BadParameter(
            "a comma-separated list of security ids", param_hint="--members"
        ) from exc


def _label_scope(r) -> str:
    """A statements label's scope, as a statement finding names its period."""
    parts = [r.get("statement"), r.get("period_type")]
    if r.get("version_no"):
        parts.append(f"v{r['version_no']}")
    parts.append(r.get("item"))
    return " ".join(str(p) for p in parts if p)


def _echo_labels(rows) -> None:
    rows = list(rows)
    scoped = any(_label_scope(r) for r in rows)
    headers = ["ID", "SERIES", "FIRST", "LAST", "CLASS", "KIND", "CODES", "V", "SOURCE"]
    table = [
        [
            str(r["label_id"]),
            (
                (r.get("primary_symbol") or str(r["security_id"]))
                if r["security_id"] is not None
                else "*" + (f"({len(r['members'])})" if r.get("members") else "")
            ),
            str(r["first_date"]),
            str(r["last_date"]),
            r["class"],
            r["kind"],
            r["expect"] or r["codes"] or "",
            "y" if r["verified"] else "",
            r["source"],
        ]
        for r in rows
    ]
    if scoped:
        # Only with a statements label: the bars' table is as it was.
        headers.insert(4, "SCOPE")
        for row, r in zip(table, rows):
            row.insert(4, _label_scope(r))
    _echo_table(headers, table, right=(0,))


@dq_label.command("add")
@click.option("--security-id", type=int, help="The security the label is about.")
@click.option("--cohort", is_flag=True, help="A cross-sectional label: give --members.")
@click.option("--members", help="With --cohort: the security ids, comma-separated.")
@click.option("--first", "first_date", metavar="YYYY-MM-DD", help="Or --fiscal-date.")
@click.option("--last", "last_date", metavar="YYYY-MM-DD", help="Default: --first.")
@click.option(
    "--fiscal-date",
    metavar="YYYY-MM-DD",
    help="A statements label about one period: its fiscal date (--first and --last).",
)
@click.option(
    "--statement",
    type=click.Choice(["income", "balance_sheet", "cash_flow"]),
    help="A statements label's statement  [default: every one]",
)
@click.option(
    "--period-type",
    type=click.Choice(["quarter", "annual"]),
    help="A statements label's period type  [default: either]",
)
@click.option(
    "--version-no", type=click.IntRange(min=1), help="Its version  [default: any]"
)
@click.option(
    "--item", help="Its line item, a statement table's column  [default: any]"
)
@click.option(
    "--class",
    "label_class",
    type=click.Choice(["data_error", "context_gap", "market_fact"]),
    help="Implied by a known --kind.",
)
@click.option(
    "--kind",
    required=True,
    help="feed_gap, odd_lots_only, distribution, dividend_units, wrong_instrument, "
    "bad_print, cohort_fact; for statements unit_error, sign_error, misdated_filing, "
    "structural_gap, fiscal_year_change, real_zero -- or any other word, with --class.",
)
@click.option("--expect", help="A fault's expected codes, e.g. DQ202|DQ205.")
@click.option("--codes", help="A market fact's code prefix, e.g. DQ705.")
@click.option(
    "--verified", is_flag=True, help="Checked on the bars or an outside source."
)
@click.option(
    "--applies-until",
    metavar="YYYY-MM-DDTHH:MM",
    help="When a repair changed what dorq reads (default: always applies).",
)
@click.option("--source", default=None, help="Free text  [default: cli]")
@click.option(
    "--note", "-m", required=True, help="What was checked, and how. Required."
)
@click.option("--by", "decided_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show the label; write nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def dq_label_add(
    ctx,
    security_id,
    cohort,
    members,
    first_date,
    last_date,
    fiscal_date,
    statement,
    period_type,
    version_no,
    item,
    label_class,
    kind,
    expect,
    codes,
    verified,
    applies_until,
    source,
    note,
    decided_by,
    dry_run,
    yes,
):
    """State one label.

    \b
      fafnir dq label add --security-id 601133 --first 2026-10-05 --last 2026-10-13 \\
          --kind feed_gap --verified -m "trades 10-05..10-13 on stockanalysis; FMP none"
      fafnir dq label add --cohort --members 3560,5286,19195 --first 2026-10-06 \\
          --kind cohort_fact --verified -m "each checked: three real 2:1-sized moves"
      fafnir dq label add --security-id 752016 --fiscal-date 2024-06-30 \\
          --statement income --period-type quarter --item revenue \\
          --kind unit_error --verified -m "10-Q: 412.3M; SF1 had 412,300M"

    A known kind fills in its class and codes: a `distribution` is two labels (a
    false DQ705 and a false price report). A label about statements names its
    period by its fiscal date, and its statement, period type, version and item as
    far as the fault has them; each left out covers every one.
    """
    from fafnir.db import repository as repo
    from fafnir.dq import labels as lb

    if cohort == (security_id is not None):
        raise click.ClickException("Give --security-id, or --cohort with --members.")
    if fiscal_date and (first_date or last_date):
        raise click.ClickException("--fiscal-date, or --first and --last: not both.")
    if fiscal_date:
        first_date = last_date = fiscal_date
    if not first_date:
        raise click.ClickException("Give --first (or --fiscal-date).")
    member_ids = _label_members(members)
    if member_ids and not cohort:
        raise click.ClickException("--members goes with --cohort.")
    try:
        until = _parse_stamp(applies_until)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--applies-until") from exc
    decided_by = decided_by or _os_user()
    try:
        rows = lb.stated_rows(
            security_id=security_id,
            members=member_ids,
            first=_parse_date(first_date),
            last=_parse_date(last_date),
            label_class=label_class,
            kind=kind,
            expect=expect,
            codes=codes,
            note=note,
            verified=verified,
            source=source or "cli",
            decided_by=decided_by,
            applies_until=until,
            statement=statement,
            period_type=period_type,
            version_no=version_no,
            item=item,
        )
    except lb.LabelRefused as exc:
        raise click.ClickException(str(exc)) from exc
    with Database(ctx.obj["config"].dsn) as database:
        ids = [security_id] if security_id is not None else (member_ids or [])
        _refuse_unknown_securities(database, ids)
        _echo_labels([{**r, "label_id": "-", "primary_symbol": None} for r in rows])
        if dry_run:
            click.echo(f"Dry run: {_plural(len(rows), 'label')} would be added.")
            return
        if not yes:
            click.confirm(f"Add {_plural(len(rows), 'label')}?", abort=True)
        new_ids = repo.insert_dq_labels(database, rows)
        database.commit()
    click.echo(
        f"Added {_plural(len(new_ids), 'label')} ({', '.join(map(str, new_ids))}) "
        f"as {decided_by}."
    )


def _parse_stamp(value: Optional[str]) -> Optional[dt.datetime]:
    """An ISO timestamp; one without a zone is UTC, as the warehouse's are."""
    if not value:
        return None
    stamp = dt.datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def _refuse_unknown_securities(database, security_ids) -> None:
    if not security_ids:
        return
    known = {
        int(r["security_id"])
        for r in database.fetchall(
            "SELECT security_id FROM core.security WHERE security_id = ANY(%s)",
            (list(security_ids),),
        )
    }
    unknown = sorted(set(security_ids) - known)
    if unknown:
        raise click.ClickException(
            f"Unknown security id(s): {', '.join(map(str, unknown[:10]))}"
            + (f" and {len(unknown) - 10} more" if len(unknown) > 10 else "")
            + "."
        )


@dq_label.command("list")
@click.option("--security-id", type=int, help="Labels on this security (or naming it).")
@click.option("--since", metavar="YYYY-MM-DD", help="Labels reaching this date.")
@click.option("--kind", help="One kind.")
@click.option("--all", "include_revoked", is_flag=True, help="Include revoked ones.")
@click.option("--json", "as_json", is_flag=True, help="Every field, as JSON.")
@click.pass_context
def dq_label_list(ctx, security_id, since, kind, include_revoked, as_json):
    """List stated labels."""
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.list_dq_labels(
            database,
            security_id=security_id,
            since=_parse_date(since),
            kind=kind,
            include_revoked=include_revoked,
        )
    if as_json:
        _dq_json(rows)
        return
    if not rows:
        click.echo("No labels.")
        return
    _echo_labels(rows)


@dq_label.command("revoke")
@click.argument("label_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.option("--note", "-m", required=True, help="Why the label no longer stands.")
@click.option("--by", "revoked_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Show what would be revoked.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def dq_label_revoke(ctx, label_ids, note, revoked_by, dry_run, yes):
    """Take stated labels back, keeping their record."""
    from fafnir.db import repository as repo

    revoked_by = revoked_by or _os_user()
    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.list_dq_labels(database, label_ids=label_ids)
        if rows:
            _echo_labels(rows)
        missing = sorted(set(label_ids) - {int(r["label_id"]) for r in rows})
        for i in missing:
            click.echo(f"  {i}: no such active label.", err=True)
        if not rows:
            click.echo("Nothing to revoke.")
            return
        if dry_run:
            click.echo(f"Dry run: {_plural(len(rows), 'label')} would be revoked.")
            return
        if not yes:
            click.confirm(f"Revoke {_plural(len(rows), 'label')}?", abort=True)
        done = repo.revoke_dq_labels(
            database, [r["label_id"] for r in rows], note=note, revoked_by=revoked_by
        )
        database.commit()
    click.echo(f"Revoked {_plural(len(done), 'label')} as {revoked_by}.")


@dq_label.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.option(
    "--verified",
    is_flag=True,
    help="Mark every label verified, unless its line says verified: false.",
)
@click.option(
    "--source",
    default=None,
    help="For lines with no source  [default: the file's name]",
)
@click.option("--by", "decided_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Count by class and kind; write nothing.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def dq_label_import(ctx, path, verified, source, decided_by, dry_run, yes):
    """Load labels from a dorq labels file (JSON Lines).

    \b
      fafnir dq label import hand-20261015.jsonl --verified --dry-run

    Every line needs a series (a security id, or * with members), first (or date)
    and class. A series that is not a security, a malformed line, or a line without
    a note refuses the whole file, naming the line.
    """
    import sys
    from pathlib import Path

    from fafnir.db import repository as repo
    from fafnir.dq import labels as lb

    decided_by = decided_by or _os_user()
    name = "stdin" if path == "-" else Path(path).name
    try:
        if path == "-":
            parsed = lb.read_label_file(sys.stdin, name)
        else:
            with open(path, encoding="utf-8") as fh:
                parsed = lb.read_label_file(fh, name)
        rows = []
        for p in parsed:
            if not p["note"].strip():
                raise lb.LabelRefused(
                    f"{name} line {p['line']}: no note -- a label says what was checked"
                )
            until = p["applies_until"]
            rows.append(
                {
                    "security_id": None if p["series"] == "*" else int(p["series"]),
                    "members": p["members"],
                    "first_date": p["first"],
                    "last_date": p["last"],
                    "class": p["class"],
                    "kind": p["kind"],
                    "expect": p["expect"] if p["class"] != "market_fact" else "",
                    "codes": p["codes"] if p["class"] == "market_fact" else "",
                    "note": p["note"],
                    "verified": verified if p["verified"] is None else p["verified"],
                    "source": p["source"] or source or name,
                    "decided_by": decided_by,
                    "applies_until": _parse_stamp(until),
                    **{f: p.get(f) for f in lb.SCOPE_FIELDS},
                }
            )
    except (lb.LabelRefused, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    counts: dict = {}
    for r in rows:
        counts[(r["class"], r["kind"])] = counts.get((r["class"], r["kind"]), 0) + 1
    with Database(ctx.obj["config"].dsn) as database:
        ids = {r["security_id"] for r in rows if r["security_id"] is not None}
        ids |= {m for r in rows for m in (r["members"] or ())}
        _refuse_unknown_securities(database, sorted(ids))
        _echo_table(
            ["CLASS", "KIND", "N"],
            [[c, k, str(n)] for (c, k), n in sorted(counts.items())],
            right=(2,),
        )
        click.echo(
            f"{_plural(len(rows), 'label')} on {len(ids)} "
            f"{'security' if len(ids) == 1 else 'securities'}, "
            f"{sum(1 for r in rows if r['verified'])} verified."
        )
        if dry_run:
            click.echo("Dry run: nothing written.")
            return
        if not rows:
            return
        if not yes:
            click.confirm(f"Import {_plural(len(rows), 'label')}?", abort=True)
        new_ids = repo.insert_dq_labels(database, rows)
        database.commit()
    click.echo(f"Imported {_plural(len(new_ids), 'label')} as {decided_by}.")


# ---------------------------------------------------------------------------
# dq queue presentation
# ---------------------------------------------------------------------------
#
# `fafnir dq run` writes the queue; `list` / `resolve` / `reopen` are how it is
# worked. The rendering lives here rather than in repository.py so the SQL stays
# one place and the terminal formatting another.


def _terminal_width(default: int = 100) -> int:
    """Width to fit a table into. Falls back when there is no tty (cron, pipes)."""
    import shutil

    try:
        return max(60, shutil.get_terminal_size((default, 24)).columns)
    except OSError:
        return default


def _fmt_stamp(value) -> str:
    """A timestamp as the day it fell on -- the queue is triaged by date, and the
    clock time costs six columns that the record_key needs more."""
    if value is None:
        return "-"
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d")
    return str(value)


def _fmt_scalar(value) -> str:
    """One JSONB leaf, short enough to sit in a table cell."""
    if isinstance(value, float):
        return f"{value:.6g}"
    text = str(value)
    return text if len(text) <= 40 else text[:37] + "..."


def _fmt_json(value) -> str:
    """A record_key or detail object as `k=v k=v`.

    The JSONB columns hold a handful of small fields (`trade_date`, `move`,
    `prev_close`), so one flat line reads better than pretty-printed JSON and keeps
    a flag to one row of the table. `--json` is there for the whole object.
    """
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(f"{k}={_fmt_scalar(v)}" for k, v in value.items())
    return _fmt_scalar(value)


def _echo_table(headers, rows, right=()):
    """Print a plain column-aligned table, trimmed to the terminal width.

    The last column is the one that gets cut: it is always the free-text one
    (`detail`, or the resolution note), and losing its tail costs less than
    wrapping every row of a 200-row page. A cut line ends in `...` so a truncated
    value is never mistaken for the whole of one -- `move=0.6` and a cut
    `move=0.62...` are different claims about the data.
    """
    if not rows:
        return
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))
    ]
    limit = _terminal_width()

    def line(cells: list[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            out.append(cell.rjust(widths[i]) if i in right else cell.ljust(widths[i]))
        text = "  ".join(out).rstrip()
        return text if len(text) <= limit else text[: limit - 3] + "..."

    click.echo(line(headers))
    click.echo(line(["-" * w for w in widths]))
    for row in rows:
        click.echo(line(row))


def _echo_wrapped(text: str) -> None:
    """A prose line (a caveat, a hint) folded to the terminal, not run off it.

    Never at a hyphen: the lines name flags (``--registrant-changed``) and dates,
    and a flag split across two lines cannot be copied."""
    import textwrap

    click.echo(
        textwrap.fill(text, width=min(_terminal_width(), 88), break_on_hyphens=False)
    )


def _plural(count: int, noun: str, plural: Optional[str] = None) -> str:
    """``count`` and ``noun``, made plural by ``s`` unless ``plural`` says how."""
    return f"{count} {noun}" if count == 1 else f"{count} {plural or noun + 's'}"


def _dq_json(payload) -> None:
    import json

    click.echo(json.dumps(payload, indent=2, default=str))


def _dq_filter(
    database,
    *,
    state="open",
    checks=(),
    severities=(),
    symbol=None,
    security_ids=(),
    since=None,
    until=None,
    trade_dates=(),
    flag_ids=(),
):
    """Turn the shared CLI options into one repository filter.

    `--symbol` is resolved here, and an unknown one is fatal. Falling through as
    "no security filter" would silently widen the command to the whole universe --
    a mistyped ticker listing 40,000 flags is noise, but a mistyped ticker on
    `dq resolve --yes` closes the entire queue.
    """
    from fafnir.db import repository as repo

    if symbol:
        resolved = repo.resolve_security_id(database, symbol.upper())
        if resolved is None:
            raise click.ClickException(
                f"Unknown symbol {symbol.upper()}: not in the security master."
            )
        if security_ids and set(security_ids) != {resolved}:
            raise click.ClickException(
                f"--symbol {symbol.upper()} is security_id {resolved}, which "
                "contradicts --security-id "
                f"{', '.join(str(i) for i in security_ids)}."
            )
        security_ids = (resolved,)
    return repo.DqFilter(
        state=state,
        checks=tuple(checks),
        severities=tuple(severities),
        security_ids=tuple(security_ids),
        since=since.date() if since else None,
        until=until.date() if until else None,
        trade_dates=tuple(d.date() for d in trade_dates),
        flag_ids=tuple(flag_ids),
    )


def _dq_filter_options(func):
    """The selection options `dq list` and `dq resolve` share.

    Shared deliberately: the workflow is to narrow with `list` until the page is
    the problem you mean, then re-run the same options under `resolve`. Options
    that drifted between the two commands would make that habit dangerous.
    """
    for option in reversed(
        [
            click.option(
                "--check",
                "checks",
                multiple=True,
                metavar="NAME",
                help="Check name, repeatable. Trailing * globs (e.g. 'price_*').",
            ),
            click.option(
                "--severity",
                "severities",
                multiple=True,
                type=click.Choice(["info", "warn", "error"]),
                help="Severity, repeatable.",
            ),
            click.option("--symbol", help="Limit to one security, by ticker."),
            # Repeatable so a cohort can be worked in one command. The sparse
            # -coverage cleanup is 642 securities; without this it is 642
            # invocations, and a loop that long is one typo away from resolving
            # the wrong thing without anyone reading the dry run.
            click.option(
                "--security-id",
                "security_ids",
                multiple=True,
                type=int,
                metavar="ID",
                help="Limit to these securities, by id. Repeatable.",
            ),
            # click.DateTime rather than the module's _parse_date: a bad date is a
            # usage error and should read as one ("invalid value for '--since'"),
            # not as a strptime traceback out of the middle of a query.
            click.option(
                "--since",
                type=click.DateTime(formats=["%Y-%m-%d"]),
                metavar="YYYY-MM-DD",
                help="Detected on or after.",
            ),
            click.option(
                "--until",
                type=click.DateTime(formats=["%Y-%m-%d"]),
                metavar="YYYY-MM-DD",
                help="Detected on or before (inclusive).",
            ),
            # --since/--until are about when the check ran; this is about the
            # session the flag describes. Keeping them separate is the point:
            # "the gaps on 2001-09-11" and "the flags written last Tuesday" are
            # different sets, and a bulk resolve needs to say the first one.
            click.option(
                "--trade-date",
                "trade_dates",
                multiple=True,
                type=click.DateTime(formats=["%Y-%m-%d"]),
                metavar="YYYY-MM-DD",
                help="Session the flag is about (record_key.trade_date), "
                "repeatable. Only matches checks keyed on a session (gap, "
                "outlier).",
            ),
        ]
    ):
        func = option(func)
    return func


@dq.command("shadow-prune")
@click.option(
    "--domain",
    type=click.Choice(["bars", "statements", "all"]),
    default="all",
    show_default=True,
    help="Which shadow directory: bars (dorq_shadow_dir) or statements "
    "(<dorq_shadow_dir>/statements).",
)
@click.option(
    "--keep-recent",
    type=click.IntRange(min=0),
    default=14,
    show_default=True,
    help="Keep the newest N nights of each domain whatever else holds.",
)
@click.option(
    "--keep",
    "keep_days",
    multiple=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Also keep this night (one compared by hand, say). Repeatable.",
)
@click.option(
    "--before",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="Only delete nights dated before this one.",
)
@click.option(
    "--delete",
    "do_delete",
    is_flag=True,
    help="Delete the files the plan marks. Without it, nothing is removed.",
)
@click.option("--yes", is_flag=True, help="With --delete: do not ask first.")
@click.option("--json", "as_json", is_flag=True, help="The plan as JSON.")
@click.pass_context
def dq_shadow_prune(
    ctx, domain, keep_recent, keep_days, before, do_delete, yes, as_json
):
    """Delete the dorq shadow nights the audit does not need (#331).

    \b
      fafnir dq shadow-prune                            # the plan; deletes nothing
      fafnir dq shadow-prune --domain statements --before 2026-11-27
      fafnir dq shadow-prune --domain statements --before 2026-11-27 --delete

    Keeps, per domain: the night of every audit cycle (ops.dq_audit_cycle,
    withdrawn ones too) and the night before it, which `dq compare` counts new
    flags against; the newest --keep-recent nights; every --keep night; and, with
    --before, every night on or after it. Only <YYYY-MM-DD>.jsonl files are nights:
    labels, .tmp and .gz files are listed and left alone. A deleted night cannot
    be compared or sampled again, so read the plan before --delete. See
    doc/dorq.md, "Pruning the shadow directory".
    """
    import json
    from pathlib import Path

    from fafnir.dq import shadow_files as sf

    cfg = ctx.obj["config"]
    domains = sf.DOMAINS if domain == "all" else (domain,)
    keep = [d.date() for d in keep_days]
    with Database(cfg.dsn) as database:
        plans = [
            sf.plan(
                database,
                cfg.dorq_shadow_dir,
                name,
                keep_recent=keep_recent,
                keep=keep,
                before=before.date() if before else None,
            )
            for name in domains
        ]
    if as_json:
        click.echo(json.dumps([p.as_dict() for p in plans], indent=2))
    else:
        for p in plans:
            click.echo(
                f"{p.domain}: {p.directory}: {len(p.nights)} file(s), "
                f"{sf.human_bytes(p.total_bytes)}; delete {len(p.to_delete)}, "
                f"freeing {sf.human_bytes(p.freed_bytes)}"
            )
            for n in p.kept:
                name = n.night.isoformat() if n.night else Path(n.path).name
                click.echo(
                    f"  keep    {name:<12} {sf.human_bytes(n.bytes):>9}  "
                    f"{'; '.join(n.keep)}"
                )
            for n in p.to_delete:
                click.echo(
                    f"  delete  {n.night.isoformat():<12} "
                    f"{sf.human_bytes(n.bytes):>9}"
                )
            for m in p.missing:
                click.echo(
                    f"  note: cycle {m['cycle_id']}'s night {m['night']} is not on "
                    f"disk ({m['shadow_file']})."
                )
    count = sum(len(p.to_delete) for p in plans)
    if not do_delete:
        if not as_json:
            click.echo("Plan only: nothing deleted. Re-run with --delete to remove.")
        return
    if count == 0:
        click.echo("Nothing to delete.", err=as_json)
        return
    if not yes:
        click.confirm(
            f"Delete {count} shadow night(s), "
            f"{sf.human_bytes(sum(p.freed_bytes for p in plans))}? This cannot be "
            "undone.",
            abort=True,
            err=as_json,
        )
    freed = sf.delete(plans)
    click.echo(f"Deleted {count} night(s), freed {sf.human_bytes(freed)}.", err=as_json)


@dq.command("list")
@click.option(
    "--detail",
    "-d",
    is_flag=True,
    help="List individual flags instead of the per-check summary.",
)
@_dq_filter_options
@click.option(
    "--state",
    type=click.Choice(["open", "resolved", "accepted", "all"]),
    default="open",
    show_default=True,
    help="Open queue, the resolved record, or both.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1, max=5000),
    default=50,
    show_default=True,
    help="Rows in --detail.",
)
@click.option(
    "--offset",
    type=click.IntRange(min=0),
    default=0,
    help="Skip this many rows in --detail.",
)
@click.option(
    "--oldest",
    is_flag=True,
    help="Oldest first in --detail (work the backlog from its front).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit rows as JSON.")
@click.pass_context
def dq_list(
    ctx,
    detail,
    checks,
    severities,
    symbol,
    security_ids,
    since,
    until,
    trade_dates,
    state,
    limit,
    offset,
    oldest,
    as_json,
):
    """Show the data-quality queue: a per-check summary, or the flags themselves.

    \b
      fafnir dq list                                  # what is open, by check
      fafnir dq list --detail --check gap --limit 20  # the gaps themselves
      fafnir dq list -d --symbol AAPL --state all     # one security's history
      fafnir dq list --check 'price_*' --since 2024-08-01
      fafnir dq list -d --check gap --trade-date 2001-09-11   # one session's gaps

    The same selection options work on `fafnir dq resolve`, so a filter narrowed
    here can be handed straight to it.
    """
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        filt = _dq_filter(
            database,
            state=state,
            checks=checks,
            severities=severities,
            symbol=symbol,
            security_ids=security_ids,
            since=since,
            until=until,
            trade_dates=trade_dates,
        )
        totals = repo.dq_flag_totals(database, filt)
        if detail:
            rows = repo.list_dq_flags(
                database, filt, limit=limit, offset=offset, newest_first=not oldest
            )
        else:
            rows = repo.summarize_dq_flags(database, filt)

    if as_json:
        _dq_json({"totals": totals, "rows": rows})
        return
    if detail:
        _echo_dq_detail(rows, totals, filt, limit=limit, offset=offset)
    else:
        _echo_dq_summary(rows, totals, filt)


def _echo_dq_empty(filt) -> None:
    """The empty queue reads differently depending on why it is empty."""
    scope = " match this filter" if filt.is_narrowed else ""
    click.echo(f"No {_dq_label(filt).lower()} DQ flags{scope}.")


def _dq_label(filt) -> str:
    # Keyed off DQ_STATES rather than a literal dict: `--state` takes its choices
    # from there, so a state added to one and not the other turns every listing of
    # it into a KeyError -- which is what shipping `accepted` without this line did.
    return {
        "open": "Open",
        "resolved": "Resolved",
        "accepted": "Accepted",
        "all": "All",
    }[filt.state]


def _echo_dq_summary(rows, totals, filt) -> None:
    flags = int(totals.get("flags") or 0)
    label = _dq_label(filt)
    if not flags:
        _echo_dq_empty(filt)
        return
    click.echo(
        f"{label} DQ flags: {flags} across {totals.get('securities') or 0} securities, "
        f"{totals.get('checks') or 0} checks"
    )
    click.echo(
        f"Detected     : {_fmt_stamp(totals.get('first_detected'))} .. "
        f"{_fmt_stamp(totals.get('last_detected'))}"
    )
    click.echo()
    _echo_table(
        ["CHECK", "SEV", "FLAGS", "SECURITIES", "FIRST SEEN", "LAST SEEN"],
        [
            [
                r["check_name"],
                r["severity"],
                str(r["flags"]),
                str(r["securities"]),
                _fmt_stamp(r["first_detected"]),
                _fmt_stamp(r["last_detected"]),
            ]
            for r in rows
        ],
        right={2, 3},
    )
    click.echo()
    if any(r["check_name"].startswith("price_") for r in rows):
        # Everywhere else one open flag is one problem; price_* is the documented
        # exception, and a reader comparing its count against the other checks
        # deserves to be told before drawing a conclusion from it.
        _echo_wrapped(
            "Note: price_* flags repeat per re-detection by design (the repeats "
            "bound the watermark hold on a persistently-bad bar), so their count "
            "is not a count of distinct problems."
        )
    click.echo(f"Detail: fafnir dq list --detail --check {rows[0]['check_name']}")


def _echo_dq_detail(rows, totals, filt, *, limit, offset, hints=True) -> None:
    """The per-flag page. ``hints`` is off where the next command is not `resolve`
    -- inside `dq resolve --dry-run`, telling the operator to run `dq resolve` is
    noise on top of the command they already ran."""
    flags = int(totals.get("flags") or 0)
    label = _dq_label(filt)
    if not rows:
        if flags:
            click.echo(
                f"No rows at --offset {offset}; "
                f"{_plural(flags, 'flag')} match ({label.lower()})."
            )
        else:
            _echo_dq_empty(filt)
        return
    show_resolution = filt.state != "open"
    headers = ["ID", "DETECTED", "SEV", "CHECK", "SYMBOL", "RECORD KEY", "DETAIL"]
    if show_resolution:
        headers[6:6] = ["RESOLVED", "BY"]
    table = []
    for r in rows:
        cells = [
            str(r["dq_flag_id"]),
            _fmt_stamp(r["detected_at"]),
            r["severity"],
            r["check_name"],
            r["primary_symbol"]
            or (f"#{r['security_id']}" if r["security_id"] else "-"),
            _fmt_json(r["record_key"]),
        ]
        if show_resolution:
            cells += [_fmt_stamp(r["resolved_at"]), r["resolved_by"] or "-"]
        cells.append(_fmt_json(r["detail"]))
        table.append(cells)
    _echo_table(headers, table, right={0})
    click.echo()
    shown = f"{offset + 1}-{offset + len(rows)}" if offset else str(len(rows))
    click.echo(f"Showing {shown} of {_plural(flags, 'flag')} ({label.lower()}).")
    if show_resolution:
        # Grouped by note, not listed per row: one `dq resolve --check gap` writes
        # the same sentence to every flag it closed, and repeating it 50 times
        # buries the one flag somebody closed for a different reason.
        by_note: dict[str, list[str]] = {}
        for r in rows:
            if r.get("resolution_note"):
                by_note.setdefault(r["resolution_note"], []).append(
                    str(r["dq_flag_id"])
                )
        if by_note:
            click.echo()
            click.echo("Notes:")
            for text, ids in by_note.items():
                _echo_wrapped(f"  {', '.join(ids)}: {text}")
    if offset + len(rows) < flags:
        click.echo(f"More      : --offset {offset + limit}")
    if hints and filt.state == "open":
        click.echo(
            "Resolve   : fafnir dq resolve "
            + " ".join(str(r["dq_flag_id"]) for r in rows[:3])
            + ' --note "..."'
        )


def _judgement_options(func):
    """How a closure was judged, and the label it states (migration 0028).

    Shared by `dq accept` and `dq resolve`: a judgement and its label are made in
    the same command, so neither is written without the other's context.
    """
    for option in reversed(
        [
            click.option(
                "--per-flag",
                is_flag=True,
                help="Each flag's own evidence was looked at (recorded; exported as "
                "verified).",
            ),
            click.option(
                "--by-rule",
                is_flag=True,
                help="Closed as one of a class, by a rule (exported as unverified).",
            ),
            click.option(
                "--label",
                "label_class",
                type=click.Choice(["market_fact", "data_error", "context_gap"]),
                help="Also state a label per closed flag, on its security and date.",
            ),
            click.option(
                "--kind", "label_kind", help="With --label: the label's kind."
            ),
            click.option(
                "--expect", "label_expect", help="With --label: a fault's codes."
            ),
            click.option(
                "--codes", "label_codes", help="With --label: a market fact's codes."
            ),
        ]
    ):
        func = option(func)
    return func


def _judgement_basis(per_flag: bool, by_rule: bool) -> Optional[str]:
    if per_flag and by_rule:
        raise click.ClickException("--per-flag and --by-rule: one or the other.")
    return "per_flag" if per_flag else "by_rule" if by_rule else None


def _check_label_options(label_class, label_kind, label_expect, label_codes) -> None:
    """Refuse a --label that could not be written, before anything is closed."""
    from fafnir.dq import labels as lb

    if not label_class:
        if label_kind or label_expect or label_codes:
            raise click.ClickException("--kind / --expect / --codes go with --label.")
        return
    try:
        lb.stated_rows(
            security_id=0,
            members=None,
            first=dt.date.today(),
            last=None,
            label_class=label_class,
            kind=label_kind or "check",
            expect=label_expect,
            codes=label_codes,
            note="check",
            verified=False,
            source="check",
            decided_by="check",
        )
    except lb.LabelRefused as exc:
        raise click.ClickException(str(exc)) from exc


def _state_flag_labels(
    database,
    closed_ids,
    *,
    label_class,
    label_kind,
    label_expect,
    label_codes,
    note,
    basis,
    decided_by,
    accepted,
) -> tuple[list[int], list[int]]:
    """Write the labels `--label` asks for, for the flags just closed. Returns
    ``(label_ids, skipped_flag_ids)``; the caller commits, then reports."""
    from fafnir.db import repository as repo
    from fafnir.dq import labels as lb

    flags = repo.flags_for_labels(database, closed_ids)
    try:
        rows, skipped = lb.flag_label_rows(
            flags,
            label_class=label_class,
            kind=label_kind,
            expect=label_expect,
            codes=label_codes,
            note=note or "",
            verified=basis == "per_flag",
            decided_by=decided_by,
            accepted=accepted,
        )
    except lb.LabelRefused as exc:
        raise click.ClickException(str(exc)) from exc
    return repo.insert_dq_labels(database, rows), skipped


def _echo_stated(label_class, stated) -> None:
    if not label_class:
        return
    ids, skipped = stated
    click.echo(f"Stated {_plural(len(ids), 'label')} ({label_class}).")
    if skipped:
        click.echo(
            f"  {_plural(len(skipped), 'flag')} could not be placed (no date, or a "
            f"cohort with no members): {', '.join(map(str, skipped[:10]))}",
            err=True,
        )


@dq.command("accept")
@click.argument("flag_ids", nargs=-1, type=int, metavar="[ID]...")
@_dq_filter_options
@click.option(
    "--note",
    "-m",
    required=True,
    help="Why there is nothing to do. Required -- this is the whole record.",
)
@click.option(
    "--by",
    "accepted_by",
    help="Who is accepting them  [default: the OS user running the command]",
)
@_judgement_options
@click.option(
    "--dry-run", is_flag=True, help="Show what would be accepted and change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def dq_accept(
    ctx,
    flag_ids,
    checks,
    severities,
    symbol,
    security_ids,
    since,
    until,
    trade_dates,
    note,
    accepted_by,
    per_flag,
    by_rule,
    label_class,
    label_kind,
    label_expect,
    label_codes,
    dry_run,
    yes,
):
    """Accept conditions that are real, permanent and have no repair.

    \b
      fafnir dq accept --check gap --symbol CBFV --dry-run
      fafnir dq accept --check gap --security-id 4212 -m "vendor has no 1990s bars"

    `dq resolve` says the condition went away. It is judged against the data, so it
    frees the condition's slot and the next `fafnir dq run` writes the flag again if
    the problem is still there -- which is why resolving a vendor's missing decade
    achieves nothing but churn.

    This says the opposite: the problem IS still there, it always will be, and there
    is nothing to do about it. The checks then skip the condition instead of asking
    again every night. A vendor that has no bars for a security's first decade will
    not produce them tomorrow.

    \b
    What acceptance does NOT suppress: the `price_<reason>` quarantine flags the
    loader writes on a rejected bar. Those go through `add_dq_flag`, which has no
    dedupe probe by design -- `count_price_quarantines` counts their repeats to
    decide when a persistently-bad bar has held the watermark long enough, and a
    probe there would freeze that counter behind the bar forever. Accepting them
    clears the backlog, but re-reading the same bar writes a new flag. Every
    condition written through `add_dq_flag_once` or one of the checks in
    `fafnir.dq.checks` is suppressed properly.

    Accepting is never automatic and no sweep may do it. `--note` is required, and
    `dq reopen` takes it back. Accepted flags stay visible under
    `dq list --state accepted`.

    \b
    --per-flag / --by-rule record how it was judged, and --label states what was
    true as a label (`fafnir dq label`), keyed to each flag's security and date:
      fafnir dq accept 893223 --per-flag --label data_error --kind feed_gap \\
          -m "trades 10-05..10-13 on stockanalysis; FMP has no bar"
    """
    from fafnir.db import repository as repo

    basis = _judgement_basis(per_flag, by_rule)
    _check_label_options(label_class, label_kind, label_expect, label_codes)
    narrowed = bool(
        checks or severities or symbol or since or until or trade_dates or security_ids
    )
    if flag_ids and narrowed:
        raise click.ClickException(
            "Give ids or filters, not both: the ids say exactly which rows, and a "
            "filter alongside them can only narrow that into something you did not "
            "list."
        )
    if not flag_ids and not narrowed:
        raise click.ClickException(
            "Nothing selected. Pass flag ids, or narrow with --check / --symbol / "
            "--severity / --since / --until / --trade-date / --security-id. "
            "Refusing to accept the whole queue."
        )

    if accepted_by is None:
        accepted_by = _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        filt = _dq_filter(
            database,
            state="open",
            checks=checks,
            severities=severities,
            symbol=symbol,
            security_ids=security_ids,
            since=since,
            until=until,
            trade_dates=trade_dates,
            flag_ids=flag_ids,
        )
        totals = repo.dq_flag_totals(database, filt)
        matched = int(totals.get("flags") or 0)

        if dry_run:
            preview = repo.list_dq_flags(database, filt, limit=20)
            _echo_dq_detail(preview, totals, filt, limit=20, offset=0, hints=False)
            click.echo(
                f"Dry run: {_plural(matched, 'flag')} would be accepted"
                + (f", each with a {label_class} label" if label_class else "")
                + ". Nothing changed."
            )
            return
        if not matched:
            click.echo("Nothing to accept: no open flags match.")
            return
        if not yes:
            click.confirm(
                f"Accept {_plural(matched, 'flag')}? The checks will stop "
                "reporting these conditions.",
                abort=True,
            )

        accepted = repo.accept_dq_flags(
            database,
            filt,
            note=note,
            accepted_by=accepted_by,
            judgement_basis=basis,
        )
        # One transaction: the judgement and its label stand or fall together.
        stated = ([], [])
        if label_class:
            stated = _state_flag_labels(
                database,
                accepted,
                label_class=label_class,
                label_kind=label_kind,
                label_expect=label_expect,
                label_codes=label_codes,
                note=note,
                basis=basis,
                decided_by=accepted_by,
                accepted=True,
            )
        database.commit()

    click.echo(f"Accepted {_plural(len(accepted), 'DQ flag')} as {accepted_by}.")
    click.echo(f'Note: "{note}"')
    _echo_stated(label_class, stated)
    click.echo("`fafnir dq list --state accepted` lists them; `dq reopen` undoes it.")


@dq.command("resolve")
@click.argument("flag_ids", nargs=-1, type=int, metavar="[ID]...")
@_dq_filter_options
@click.option(
    "--note",
    "-m",
    help="Why these are being closed. Kept on the row -- write it for whoever "
    "reads the flag next.",
)
@click.option(
    "--by",
    "resolved_by",
    help="Who is closing them  [default: the OS user running the command]",
)
@_judgement_options
@click.option(
    "--dry-run", is_flag=True, help="Show what would be closed and change nothing."
)
@click.option(
    "--yes", "-y", is_flag=True, help="Skip the confirmation on a filtered resolve."
)
@click.pass_context
def dq_resolve(
    ctx,
    flag_ids,
    checks,
    severities,
    symbol,
    security_ids,
    since,
    until,
    trade_dates,
    note,
    resolved_by,
    per_flag,
    by_rule,
    label_class,
    label_kind,
    label_expect,
    label_codes,
    dry_run,
    yes,
):
    """Close data-quality flags, recording who closed them and why.

    \b
      fafnir dq resolve 12841 12842 --note "exchange holiday, no bar expected"
      fafnir dq resolve --check gap --symbol AAPL --note "backfilled" --yes
      fafnir dq resolve --check outlier --since 2024-08-01 --dry-run
      fafnir dq resolve --check gap --trade-date 2012-10-29 -m "Sandy" --dry-run

    Takes explicit ids, or the same selection options as `fafnir dq list` -- run it
    as a list first and you can see exactly what will close. One or the other, not
    both, and never neither: an unfiltered resolve would close the whole queue.

    Resolving records a judgement, it does not fix the data. If the condition is
    still there the next `fafnir dq run` flags it again.

    --per-flag / --by-rule record how it was judged; --label states a label per
    closed flag (see `fafnir dq accept`).
    """
    from fafnir.db import repository as repo

    basis = _judgement_basis(per_flag, by_rule)
    _check_label_options(label_class, label_kind, label_expect, label_codes)
    if label_class and not (note and note.strip()):
        raise click.ClickException(
            "--label needs --note: a label says what was checked."
        )
    narrowed = bool(
        checks or severities or symbol or since or until or trade_dates or security_ids
    )
    if flag_ids and narrowed:
        raise click.ClickException(
            "Give ids or filters, not both: the ids say exactly which rows, and a "
            "filter alongside them can only narrow that into something you did not "
            "list. Run `fafnir dq list` with the filters to get the ids."
        )
    if not flag_ids and not narrowed:
        raise click.ClickException(
            "Nothing selected. Pass flag ids, or narrow with --check / --symbol / "
            "--severity / --since / --until / --trade-date. Refusing to close the "
            "whole queue."
        )

    if resolved_by is None:
        resolved_by = _os_user()

    with Database(ctx.obj["config"].dsn) as database:
        filt = _dq_filter(
            database,
            state="open",
            checks=checks,
            severities=severities,
            symbol=symbol,
            security_ids=security_ids,
            since=since,
            until=until,
            trade_dates=trade_dates,
            flag_ids=flag_ids,
        )
        totals = repo.dq_flag_totals(database, filt)
        matched = int(totals.get("flags") or 0)

        if dry_run:
            preview = repo.list_dq_flags(database, filt, limit=20)
            _echo_dq_detail(preview, totals, filt, limit=20, offset=0, hints=False)
            click.echo(
                f"Dry run: {_plural(matched, 'flag')} would be closed"
                + (f", each with a {label_class} label" if label_class else "")
                + ". Nothing changed."
            )
            return

        if not matched:
            # Not an error: re-running a resolve, or closing something a colleague
            # already closed, is a no-op, and a nightly script piping into this
            # should not die on it.
            click.echo("Nothing to resolve: no open flags match.")
            _warn_unclosed(database, flag_ids, closed=set())
            return

        if not flag_ids and not yes:
            click.confirm(
                f"Close {_plural(matched, 'open flag')} "
                f"({totals.get('securities') or 0} securities, "
                f"{totals.get('checks') or 0} checks)?",
                abort=True,
            )

        closed = repo.resolve_dq_flags(
            database,
            filt,
            note=note,
            resolved_by=resolved_by,
            judgement_basis=basis,
        )
        stated = ([], [])
        if label_class:
            stated = _state_flag_labels(
                database,
                closed,
                label_class=label_class,
                label_kind=label_kind,
                label_expect=label_expect,
                label_codes=label_codes,
                note=note,
                basis=basis,
                decided_by=resolved_by,
                accepted=False,
            )
        # Durable before a word of it is printed. The connection otherwise commits
        # only when this block exits cleanly, after the summary below -- so a
        # reader that stops early (`| head -2`) broke the pipe on the third line
        # and rolled back a resolve that had already printed its success. That
        # happened to 81 flags on 2026-09-10.
        database.commit()
        click.echo(f"Resolved {_plural(len(closed), 'flag')} as {resolved_by}.")
        if note:
            click.echo(f'Note: "{note}"')
        _echo_stated(label_class, stated)
        _warn_unclosed(database, flag_ids, closed=set(closed))
        remaining = repo.dq_flag_totals(database, repo.DqFilter())
        click.echo(f"Open DQ flags remaining: {remaining.get('flags') or 0}")


def _warn_unclosed(database, flag_ids, *, closed: set) -> None:
    """Say which requested ids did not close, and why.

    "Resolved 2 flags" after asking for 4 is the kind of quiet shortfall that gets
    read as success; the two that did not close are either a typo or a decision
    somebody else already made, and both are worth seeing.
    """
    from fafnir.db import repository as repo

    missing = [i for i in flag_ids if i not in closed]
    if not missing:
        return
    found = repo.list_dq_flags(
        database, repo.DqFilter(state="all", flag_ids=missing), limit=len(missing)
    )
    already = {int(r["dq_flag_id"]): r for r in found}
    for flag_id in missing:
        row = already.get(flag_id)
        if row is None:
            click.echo(f"  {flag_id}: no such flag.", err=True)
        else:
            click.echo(
                f"  {flag_id}: already resolved {_fmt_stamp(row['resolved_at'])}"
                f" by {row['resolved_by'] or 'unknown'}.",
                err=True,
            )


@dq.command("recheck")
@click.option(
    "--check",
    "checks",
    multiple=True,
    metavar="NAME",
    help="Only this check, repeatable. Default: every re-evaluable check.",
)
@click.option("--note", "-m", help="Prepended to the per-check reason on each row.")
@click.option(
    "--by",
    "resolved_by",
    help="Who is closing them  [default: the OS user running the command]",
)
@click.option(
    "--dry-run", is_flag=True, help="Show what no longer holds and change nothing."
)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def dq_recheck(ctx, checks, note, resolved_by, dry_run, yes):
    """Close the flags whose condition is no longer true.

    \b
      fafnir dq recheck --dry-run
      fafnir dq recheck --check stale --dry-run
      fafnir dq recheck --check gap --check outlier --by claude --yes

    The checks only ever add: `add_dq_flag_once` skips a condition already open and
    never retracts one, so a flag outlives the defect it describes and a repair
    leaves the queue asserting things that are not so. Until now the only way to
    correct that was to rebuild the repaired set by hand as a `dq resolve` filter --
    written in a different language from the check, against a different reading of
    the same rule, and wrong in the direction that closes live problems.

    This re-runs each check's OWN predicate against the flags it wrote and closes
    only the ones it would no longer write. That is not a judgement that the data is
    acceptable; it is the observation that the recorded condition is absent now.

    `price_*` and the NEVER_AUTO_RESOLVE checks are excluded and cannot be named:
    a quarantine describes a bar that was never stored, so there is nothing to
    re-evaluate, and a measurement's value is the record itself.

    `dorq_*` flags are rechecked by re-running dorq over the full history of the
    securities that carry them (dorq is deterministic), closing each flag it no
    longer emits. Without --check, they are included whenever any are open.
    """
    from fafnir.db import repository as repo
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import recheck as rc

    if resolved_by is None:
        resolved_by = _os_user()
    named = list(checks)
    sql_checks = [c for c in named if not c.startswith(dorq_engine.DORQ_PREFIX)]
    dorq_checks = [c for c in named if c.startswith(dorq_engine.DORQ_PREFIX)]
    cfg = ctx.obj["config"]
    try:
        results = None
        with Database(cfg.dsn) as database:
            results = []
            if sql_checks or not named:
                results += rc.recheck(
                    database, checks=sql_checks or None, market=cfg.dorq_market
                )
            if dorq_checks or (not named and rc.open_dorq_checks(database)):
                try:
                    results += rc.recheck_dorq(
                        database,
                        dorq_engine.settings_from(cfg),
                        checks=dorq_checks or None,
                    )
                except dorq_engine.DorqError as exc:
                    if dorq_checks:
                        raise click.ClickException(str(exc)) from exc
                    click.echo(f"  dorq_*: skipped -- {exc}", err=True)

            total = sum(r.stale for r in results)
            width = max(len(r.check_name) for r in results)
            for r in results:
                held = (
                    "re-keyed by a dorq release"
                    if r.kind == "rekeyed"
                    else "no longer hold"
                )
                click.echo(
                    f"  {r.check_name:<{width}}  {r.stale:>7} of {r.open_flags:>7} "
                    f"{held}"
                )
            if not total:
                click.echo("Nothing to close: every open flag's condition still holds.")
                return
            if dry_run:
                click.echo(
                    f"Dry run: {_plural(total, 'flag')} would be closed. "
                    "Nothing changed."
                )
                return
            if not yes:
                click.confirm(f"Close {_plural(total, 'flag')}?", abort=True)

            closed = 0
            for r in results:
                if not r.stale:
                    continue
                # One resolve per check, so the note carries that check's own
                # predicate. A single note across all of them would say nothing
                # true about any particular row.
                reason = f"Re-checked: {r.reason}."
                closed += len(
                    repo.resolve_dq_flags(
                        database,
                        repo.DqFilter(state="open", flag_ids=tuple(r.stale_flag_ids)),
                        note=f"{note} {reason}" if note else reason,
                        resolved_by=resolved_by,
                    )
                )
            database.commit()
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Resolved {_plural(closed, 'DQ flag')} as {resolved_by}.")


@dq.command("reopen")
@click.argument("flag_ids", nargs=-1, type=int, required=True, metavar="ID...")
@click.pass_context
def dq_reopen(ctx, flag_ids):
    """Put resolved flags back in the queue (undo a `dq resolve`).

    The resolution note and resolver are cleared with it -- a note explaining a
    decision that no longer stands is worse than none.

    Ids only. A flag whose condition has since been flagged afresh cannot reopen:
    the queue holds one open row per condition, and it already has one.
    """
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        reopened, conflicted = repo.reopen_dq_flags(
            database, flag_ids, reopened_by=_os_user()
        )
        # Durable before it is reported -- see dq_resolve.
        database.commit()
        missing = [
            i for i in flag_ids if i not in set(reopened) and i not in set(conflicted)
        ]
        click.echo(f"Reopened {_plural(len(reopened), 'flag')}.")
        for flag_id in conflicted:
            click.echo(
                f"  {flag_id}: the same condition is already open on a newer flag; "
                "left resolved.",
                err=True,
            )
        if missing:
            found = {
                int(r["dq_flag_id"])
                for r in repo.list_dq_flags(
                    database,
                    repo.DqFilter(state="all", flag_ids=missing),
                    limit=len(missing),
                )
            }
            for flag_id in missing:
                reason = "already open" if flag_id in found else "no such flag"
                click.echo(f"  {flag_id}: {reason}.", err=True)


def _dorq_status(cfg) -> Optional[str]:
    """The `status` line for dorq, or None on a host that does not use it.

    Shown when the engine includes dorq or a binary sits at the configured path:
    a host running the SQL checks alone, with no dorq installed, should not be
    told about a component it never asked for.
    """
    import os

    from fafnir.dq import dorq as dorq_engine

    try:
        engine = cfg.dq_engine
    except ValueError as exc:
        return f"dorq       : {exc}"
    settings = dorq_engine.settings_from(cfg)
    if engine == "sql" and not os.path.exists(settings.path):
        return None
    mode = f"engine {engine}" + (", shadow" if cfg.dorq_shadow else "")
    try:
        version = dorq_engine.dorq_version(settings)
    except dorq_engine.DorqError:
        return f"dorq       : NOT FOUND at {settings.path} ({mode})"
    ok, message = dorq_engine.supported(version)
    if not ok:
        return (
            f"dorq       : {version} ({mode}) -- TOO OLD: fafnir needs "
            f"{dorq_engine.DORQ_MIN_VERSION} or later"
        )
    if message:
        return f"dorq       : {version} ({mode}) -- a development build, not a release"
    return f"dorq       : {version} ({mode})"


@main.command("status")
@click.pass_context
def status(ctx):
    """Show warehouse freshness and volume."""
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        counts = repo.read_security_count(database)
        price_rows = database.fetchval("SELECT count(*) FROM core.daily_price")
        latest = database.fetchval("SELECT max(trade_date) FROM core.daily_price")
        actions = database.fetchval("SELECT count(*) FROM core.corporate_action")
        # Same count as ever -- count(*) WHERE resolved_at IS NULL -- now through
        # the queue's own read API, plus the error-severity slice, so the line says
        # whether the backlog contains anything that failed rather than warned.
        open_flags = int(repo.dq_flag_totals(database).get("flags") or 0)
        open_errors = int(
            repo.dq_flag_totals(database, repo.DqFilter(severities=("error",))).get(
                "flags"
            )
            or 0
        )
        new_by_source = repo.recent_listings_by_source(database, days=7)
        pending_renames = repo.count_unapplied_symbol_changes(database)
        rename_sample = repo.unapplied_symbol_changes(database, limit=10)
        sharadar = repo.vendor_status(
            database, "sharadar", order=("stocks", "funds", "fundamentals", "insiders")
        )
        fundamentals = repo.fundamentals_status(database)
        statements_run = _last_statements_run(database)
    click.echo(f"Primary    : {_primary_line(ctx.obj['config'])}")
    click.echo(
        f"Securities : {counts.get('securities', 0)} "
        f"(active {counts.get('active', 0)}, delisted {counts.get('delisted', 0)})"
    )
    new_line = f"New (7d)   : {sum(new_by_source.values())}"
    if new_by_source:
        # Who minted them: FMP's screener before the cutover, Sharadar's after.
        new_line += " (" + ", ".join(f"{s} {n}" for s, n in new_by_source.items()) + ")"
    click.echo(new_line)
    click.echo(f"Price rows : {price_rows}  (latest {latest})")
    click.echo(f"Actions    : {actions}")
    dq_line = f"Open DQ    : {open_flags}"
    if open_errors:
        dq_line += f" ({open_errors} error)"
    if open_flags:
        dq_line += "  -- fafnir dq list"
    click.echo(dq_line)
    dorq_line = _dorq_status(ctx.obj["config"])
    if dorq_line:
        click.echo(dorq_line)
        statements_line = _dorq_statements_status(ctx.obj["config"], statements_run)
        if statements_line:
            click.echo(statements_line)
    if pending_renames:
        click.echo(f"Renames    : {pending_renames} unapplied (need review)")
        for row in rename_sample:
            click.echo(
                f"             {row['old_symbol']} -> {row['new_symbol']} "
                f"({row['change_date']}, {row['status']})"
            )
    for line in _vendor_status_lines("Sharadar", sharadar):
        click.echo(line)
    for line in _fundamentals_status_lines(fundamentals):
        click.echo(line)


def _last_statements_run(database) -> Optional[dict]:
    """The newest dorq statements run, or None (none yet, or a database
    mid-migration)."""
    from fafnir.dq import dorq_statements

    return dorq_statements.last_run(database)


def _dorq_statements_status(cfg, run: Optional[dict]) -> Optional[str]:
    """The `status` line for dorq's statements run, under the dorq line: whether
    it is on, where it writes, and its newest run. None when it is off and has
    never run, so a host that does not use it prints what it always did."""
    on = cfg.dorq_statements
    if not on and run is None:
        return None
    line = "             statements " + (
        f"on ({'shadow' if cfg.dorq_statements_shadow else 'queue'})" if on else "off"
    )
    if run is None:
        return line + "; no run yet"
    params = run["params"] or {}
    line += f"; last as of {run['as_of']}"
    if run["status"] != "success":
        return line + f", {run['status']} (run {run['ingestion_run_id']})"
    reports = params.get("reports")
    if reports is not None:
        line += f", {_plural(int(reports), 'report')}"
    if run["finished_at"] and run["started_at"]:
        took = (run["finished_at"] - run["started_at"]).total_seconds()
        line += f" in {took:.0f} s"
    return line + f" (run {run['ingestion_run_id']})"


def _fundamentals_status_lines(st: dict) -> list[str]:
    """The `status` block for the statements and the factor panel (#102), after
    every existing line. Nothing without statements, so a host that has not loaded
    SF1 prints what it always did."""
    tables = st["tables"]
    if not tables or not sum(t["rows"] for t in tables):
        return []
    first = min(t["first_fiscal"] for t in tables if t["first_fiscal"])
    last = max(t["last_fiscal"] for t in tables if t["last_fiscal"])
    versions = sum(t["versions"] for t in tables)
    lines = [
        "Statements : "
        + ", ".join(f"{t['statement']} {t['rows']}" for t in tables)
        + f" rows (fiscal {first} to {last})",
        f"             versions {versions}, in force "
        f"{sum(t['in_force'] for t in tables)}; restated "
        f"{sum(t['restated'] for t in tables)}, corrected "
        f"{sum(t['rows'] for t in tables) - versions}",
        "             known "
        + ", ".join(
            f"{s} {st['sources'][s]}"
            for s in ("filed", "observed", "estimated")
            if s in st["sources"]
        ),
    ]
    panel = st["panel"]
    if panel is not None:
        lines.append(
            "Panel      : not refreshed -- fafnir db refresh-marts"
            if panel["rows"] is None
            else f"Panel      : {panel['rows']} rows  (latest {panel['latest']})"
        )
    return lines


def _primary_line(cfg) -> str:
    """The night's mode, as `daily_update.sh` reads it (#111)."""
    try:
        primary = cfg.primary_price_vendor
        if primary != "sharadar":
            return primary
        return f"sharadar (FMP secondary {'on' if cfg.fmp_secondary else 'off'})"
    except ValueError as exc:
        return f"invalid: {exc}"


def _vendor_status_lines(label: str, st: dict) -> list[str]:
    """The `status` block for a vendor's own tables (#58): its master by table and
    delisted flag, its events, and its newest master load. Nothing for a vendor
    with no rows, so a host without one prints what it always did."""
    if not st["tables"]:
        return []
    lines = [
        f"{t['vendor_table']} {t['listed']} listed, {t['delisted']} delisted"
        for t in st["tables"]
    ]
    tail = f"events {st['events']}"
    run = st["last_run"]
    if run:
        tail += (
            f"; last load {run['started_at']:%Y-%m-%d %H:%M} "
            f"({run['endpoint']}, run {run['ingestion_run_id']}, {run['status']})"
        )
    lines.append(tail)
    head = f"{label:<11}: "
    return [(head if i == 0 else " " * len(head)) + x for i, x in enumerate(lines)]


# ---------------------------------------------------------------------------
# API keys (ADR 0021)
# ---------------------------------------------------------------------------


@main.group()
def api():
    """The warehouse's HTTP API: its keys. The service itself is `fafnir-api`."""


@api.group("key")
def api_key():
    """Issue, list and revoke API keys (ops.api_key, migration 0046)."""


@api_key.command("create")
@click.argument("name")
@click.option(
    "--expires-days",
    type=click.IntRange(min=1),
    help="Stop working this many days from now [default: never]",
)
@click.option("--note", help="Who or what holds the key, and why")
@click.option("--by", help="Who is issuing it [default: the OS user]")
@click.option(
    "--third-party",
    "third_party",
    is_flag=True,
    help="The key is the owner's own: serve it third_party indicator series "
    "(ADR 0034 §4). Without it they are withheld from the key's reads, and "
    "reported as withheld",
)
@click.pass_context
def api_key_create(ctx, name, expires_days, note, by, third_party):
    """Issue a key called NAME and print it, once.

    NAME says who or what holds the key (`rob-laptop`, `portable-ci`): it is what
    `revoke` takes, and what the access log and pg_stat_activity attribute a query
    to. Lowercase letters, digits, '.', '_' and '-', up to 40 characters.

    The key is printed alone on standard output, so it can be piped to a secrets
    manager, and is not stored: only its SHA-256 is. A lost key is replaced, not
    recovered.

    --third-party marks the key as the owner's own, which is served the
    third_party indicator series (UMCSENT, the Reserve Banks' series and any
    series derived from one; ADR 0034 §4). It is set here and never changed: a key that should
    change is revoked and another issued.
    """
    from fafnir_api import keys

    if not keys.valid_name(name):
        raise click.ClickException(
            f"'{name}' is not a key name: lowercase letters, digits, '.', '_' and "
            "'-', starting with a letter or digit, at most 40 characters"
        )
    key_id, token = keys.generate()
    with Database(ctx.obj["config"].dsn) as database:
        if database.fetchone(
            "SELECT 1 AS x FROM ops.api_key WHERE name = %s AND revoked_at IS NULL",
            (name,),
        ):
            raise click.ClickException(
                f"a live key named '{name}' exists. Revoke it first "
                f"(`fafnir api key revoke {name}`), or choose another name"
            )
        row = database.fetchone(
            "INSERT INTO ops.api_key (key_id, name, key_sha256, created_by, "
            "expires_at, note, serves_third_party) VALUES (%s, %s, %s, %s, "
            "now() + make_interval(days => %s), %s, %s) RETURNING expires_at",
            (
                key_id,
                name,
                keys.digest(token),
                by or _os_user(),
                expires_days,
                note,
                third_party,
            ),
        )
    expiry = (
        f"expires {row['expires_at']:%Y-%m-%d}" if row["expires_at"] else "no expiry"
    )
    licence = (
        "served third_party indicator series"
        if third_party
        else "third_party indicator series withheld"
    )
    click.echo(
        f"Key '{name}' ({key_id}) issued, {expiry}, {licence}. It is shown once "
        "and not stored: put it where duk reads it (FAFNIR_API_KEY, or [api].fafnir_key "
        "in ~/.dukrc).",
        err=True,
    )
    click.echo(token)


@api_key.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include revoked keys")
@click.pass_context
def api_key_list(ctx, show_all):
    """List the keys: name, id, state, and when each was issued."""
    with Database(ctx.obj["config"].dsn) as database:
        rows = database.fetchall(
            "SELECT key_id, name, created_at, created_by, expires_at, revoked_at, "
            "note, serves_third_party, "
            "(expires_at IS NOT NULL AND expires_at <= now()) AS expired "
            "FROM ops.api_key WHERE %s OR revoked_at IS NULL "
            "ORDER BY created_at, key_id",
            (show_all,),
        )
    if not rows:
        click.echo("No keys." if show_all else "No live keys.")
        return
    click.echo(
        f"{'NAME':<24} {'KEY ID':<12} {'STATE':<18} {'ISSUED':<10} "
        f"{'3RD PARTY':<9} BY / NOTE"
    )
    for r in rows:
        if r["revoked_at"]:
            state = f"revoked {r['revoked_at']:%Y-%m-%d}"
        elif r["expired"]:
            state = f"expired {r['expires_at']:%Y-%m-%d}"
        elif r["expires_at"]:
            state = f"until {r['expires_at']:%Y-%m-%d}"
        else:
            state = "live"
        tail = r["created_by"] + (f": {r['note']}" if r["note"] else "")
        third = "served" if r["serves_third_party"] else "withheld"
        click.echo(
            f"{r['name']:<24} {r['key_id']:<12} {state:<18} "
            f"{r['created_at']:%Y-%m-%d} {third:<9} {tail}"
        )


@api_key.command("revoke")
@click.argument("name")
@click.option("--by", help="Who is revoking it [default: the OS user]")
@click.pass_context
def api_key_revoke(ctx, name, by):
    """Revoke the live key called NAME (or with that key id).

    A running fafnir-api stops honouring it within its key cache's lifetime, 30
    seconds. The row is kept, so the access log stays traceable.
    """
    with Database(ctx.obj["config"].dsn) as database:
        row = database.fetchone(
            "UPDATE ops.api_key SET revoked_at = now(), revoked_by = %s "
            "WHERE revoked_at IS NULL AND (name = %s OR key_id = %s) "
            "RETURNING key_id, name",
            (by or _os_user(), name, name),
        )
    if row is None:
        raise click.ClickException(f"no live key named '{name}'")
    click.echo(f"Revoked '{row['name']}' ({row['key_id']}).")


# ---------------------------------------------------------------------------
# factor group (ADR 0023, ADR 0024, ADR 0026)
# ---------------------------------------------------------------------------
@main.group()
def factor():
    """The factor platform: the registry, run loading and the store."""


@factor.group("registry")
def factor_registry():
    """The factor and model definitions fu exports."""


@factor_registry.command("sync")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.option("--dry-run", is_flag=True, help="Say what would change; write nothing.")
@click.option("--json", "as_json", is_flag=True, help="The plan as one JSON object.")
@click.pass_context
def factor_registry_sync(ctx, path, dry_run, as_json):
    """Load factor and model definitions from a registry file fu exported.

    \b
      fafnir factor registry sync registry.json --dry-run
      fafnir factor registry sync registry.json

    Adds new factors and model versions and updates what may still change: any
    factor's description and status, and a model version still in draft. A
    model version that has left draft is frozen: a file that changes its
    configuration or factors is refused, and nothing in it is written (a change
    that alters outputs is a new model version, ADR 0026). Nothing is ever
    deleted. Running it twice changes nothing the second time. The file's shape
    is doc/schemas/factor-registry.schema.json.

    Exits 0 when the file was applied or changed nothing, 1 when it was refused.
    """
    import json
    import sys
    from pathlib import Path

    from fafnir.db import repository as repo
    from fafnir.factor import registry as fr

    name = "stdin" if path == "-" else Path(path).name
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text("utf-8")
        parsed = fr.load_registry(text)
    except fr.RegistryRefused as exc:
        raise click.ClickException(f"{name}: {exc}") from exc

    with Database(ctx.obj["config"].dsn) as database:
        repo.lock_factor_registry(database)
        plan = fr.plan_sync(parsed, repo.factor_registry_state(database))
        applied = not (dry_run or plan.refusals or not plan.changes)
        if applied:
            repo.apply_factor_registry_sync(database, plan)
            # Commit before saying so: a line printed ahead of the commit is a
            # claim, not a fact (see test_cli_commit_before_output).
            database.commit()
        else:
            database.rollback()

    summary = plan.summary()
    if as_json:
        click.echo(
            json.dumps(
                {
                    "file": name,
                    "dry_run": dry_run,
                    "applied": applied,
                    "refused": bool(plan.refusals),
                    **summary,
                },
                indent=2,
            )
        )
    else:
        f, m, x = summary["factors"], summary["models"], summary["indices"]
        _echo_table(
            ["", "ADDED", "UPDATED", "PUBLISHED", "UNCHANGED"],
            [
                [
                    "factors",
                    str(len(f["added"])),
                    str(len(f["updated"])),
                    "-",
                    str(f["unchanged"]),
                ],
                [
                    "model versions",
                    str(len(m["added"])),
                    str(len(m["updated"])),
                    str(len(m["published"])),
                    str(m["unchanged"]),
                ],
                ["indices", str(x["added"]), str(x["updated"]), "-", "-"],
            ],
            right=(1, 2, 3, 4),
        )
        for label, names in (
            ("Factors added", f["added"]),
            ("Factors updated", f["updated"]),
            ("Model versions added", m["added"]),
            ("Draft model versions updated", m["updated"]),
            ("Model versions published", m["published"]),
        ):
            if names:
                click.echo(f"{label}: {', '.join(names)}")
        if f["not_in_file"]:
            click.echo(
                f"Stored and not in the file (left as they are): "
                f"{', '.join(f['not_in_file'])}"
            )
    if plan.refusals:
        for reason in plan.refusals:
            click.echo(f"Refused: {reason}", err=True)
        raise click.ClickException(
            f"{name} was refused; nothing was written "
            f"({_plural(len(plan.refusals), 'reason')} above)."
        )
    if as_json:
        return
    if dry_run:
        click.echo("Dry run: nothing written.")
    elif not plan.changes:
        click.echo("Nothing to change: the registry already matches the file.")
    else:
        click.echo(f"Synced the factor registry from {name}.")


def _factor_store(cfg):
    from fafnir.factor.store import Store

    return Store(cfg.factor_store_dir)


@factor.command("load")
@click.argument(
    "artifact", type=click.Path(exists=True, file_okay=False, path_type=str)
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and check; stage, promote and publish nothing.",
)
@click.option("--json", "as_json", is_flag=True, help="The result as one JSON object.")
@click.pass_context
def factor_load(ctx, artifact, dry_run, as_json):
    """Load one fu run artifact into the factor tables and the store.

    \b
      fafnir factor load /var/fafnir/factor-artifacts/<run_id> --dry-run
      fafnir factor load /var/fafnir/factor-artifacts/<run_id>

    Validate (the manifest, every file's checksum, rows, columns and dates, the
    model's registered hash, factors and indices, the transformed-columns rule,
    sessions), stage the security-level files in the store, run the factor DQ
    checks on the staged data, then promote in one transaction and rename the
    files into place (ADR 0026 §3). A run already loaded is not loaded again; the
    same run_id from a different manifest is refused.

    \b
    Exit status (fu's table, ADR 0029 §3):
      0  loaded, or already loaded
      1  unexpected error, the store or the filesystem included
      2  usage error
      3  the artifact failed validation; nothing was staged
      4  a factor DQ check failed on the staged data; nothing was promoted
    """
    import json

    from fafnir.ingest import factors as loader

    cfg = ctx.obj["config"]
    result = loader.load_artifact(
        cfg.dsn, _factor_store(cfg), artifact, dry_run=dry_run
    )
    if as_json:
        click.echo(json.dumps(result.as_dict(), indent=2, default=str))
    else:
        click.echo(result.message, err=result.exit_code != 0)
        for c in result.conditions[:20]:
            click.echo(
                f"  {c['severity']:5}  {c['check']}  {json.dumps(c['key'])}",
                err=result.exit_code != 0,
            )
        if len(result.conditions) > 20:
            click.echo(f"  ... {len(result.conditions) - 20} more (--json)")
        if result.counts:
            click.echo(
                "  rows: "
                + ", ".join(f"{k} {v}" for k, v in sorted(result.counts.items()))
            )
    ctx.exit(result.exit_code)


@factor.command("runs")
@click.option("--model", help="A model name, or name.version.")
@click.option(
    "--since",
    type=click.DateTime(["%Y-%m-%d"]),
    help="Runs whose dates reach this date or later.",
)
@click.option("-n", "--limit", type=int, default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="The runs as JSON.")
@click.pass_context
def factor_runs(ctx, model, since, limit, as_json):
    """The loaded runs, newest first: model, dates, status, current sessions."""
    import json

    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.factor_runs(
            database, model=model, since=since.date() if since else None, limit=limit
        )
    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo("No runs loaded.")
        return
    _echo_table(
        ["RUN", "MODEL", "TYPE", "FROM", "TO", "STATUS", "CURRENT", "LOADED"],
        [
            [
                r["run_id"],
                f"{r['model']}.{r['version']}" if r["model"] else "(descriptors)",
                r["run_type"],
                str(r["date_from"]),
                str(r["date_to"]),
                r["status"],
                str(r["current_sessions"]),
                f"{r['loaded_at']:%Y-%m-%d %H:%M}",
            ]
            for r in rows
        ],
        right=(6,),
    )


@factor.command("verify")
@click.option(
    "--repair",
    is_flag=True,
    help="Finish unfinished renames; remove staging of unrecorded runs.",
)
@click.option(
    "--prune-superseded",
    is_flag=True,
    help="Remove the files of runs superseded, and the loaded artifacts, "
    "more than [factor] artifact_retention_days (30) days ago.",
)
@click.option(
    "--quick",
    is_flag=True,
    help="Row counts from the footers only; skip the checksums.",
)
@click.option("--json", "as_json", is_flag=True, help="The report as JSON.")
@click.pass_context
def factor_verify(ctx, repair, prune_superseded, quick, as_json):
    """The store against factor.partition (ADR 0024 §3).

    Every registered file is published with its rows and checksum; nothing
    outside staging is unregistered; no staging is left over. --repair never
    deletes a published file. Exits 0 when the store matches (after any repair),
    4 when a problem remains.
    """
    import json
    from pathlib import Path

    from fafnir.ingest import factors as loader

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        report = loader.verify_store(
            database,
            _factor_store(cfg),
            repair=repair,
            deep=not quick,
            prune_superseded=prune_superseded,
            retention_days=cfg.factor_artifact_retention_days,
            artifact_dir=Path(cfg.factor_artifact_dir),
            artifact_retention_days=cfg.factor_artifact_retention_days,
        )
        database.commit()
    if as_json:
        click.echo(json.dumps(report.as_dict(), indent=2, default=str))
    else:
        click.echo(f"{_plural(report.checked, 'registered file')} checked.")
        for label, items in (
            ("Repaired", report.repaired),
            ("Pruned", report.pruned),
            ("Problem", report.problems),
        ):
            for item in items:
                click.echo(f"  {label}: {json.dumps(item, default=str)}")
        if not report.problems:
            click.echo("The store matches its register.")
    ctx.exit(report.exit_code)


def _version_command(ctx, action, name, version, dry_run, yes, as_json):
    import json

    from fafnir.ingest import factors as loader

    if not (dry_run or yes):
        raise click.UsageError(f"{action} needs --dry-run first, then --yes.")
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        try:
            if action == "purge":
                out = loader.purge_model_version(
                    database, _factor_store(cfg), name, version, dry_run=dry_run
                )
            else:
                out = loader.promote_model_version(
                    database, name, version, dry_run=dry_run
                )
        except loader.VersionRefused as exc:
            raise click.ClickException(str(exc)) from exc
        if dry_run:
            database.rollback()
        else:
            database.commit()
    if as_json:
        click.echo(json.dumps(out, indent=2, default=str))
    elif action == "purge":
        verb = "Would remove" if dry_run else "Removed"
        click.echo(
            f"{verb} {_plural(len(out['files']), 'exposure file')} of "
            f"{out['model']} ({out['rows']} rows)."
        )
    elif not out["changed"]:
        click.echo(f"{out['model']} is already production.")
    else:
        verb = "Would make" if dry_run else "Made"
        demoted = ", ".join(out["demoted"]) or "none"
        click.echo(f"{verb} {out['model']} production (superseded: {demoted}).")


@factor.command("purge")
@click.option("--model", "name", required=True, help="The model name.")
@click.option("--version", required=True, help="The model version.")
@click.option("--dry-run", is_flag=True, help="Say what would be removed.")
@click.option("--yes", is_flag=True, help="Remove it.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def factor_purge(ctx, name, version, dry_run, yes, as_json):
    """Remove a model version's security-level files (an operator command).

    Refused for the production version and the one before it, which the retention
    rule keeps (ADR 0026 §7). Run records, manifests and small tables stay; a
    purged version is recomputed from its manifests if it is ever needed.
    """
    _version_command(ctx, "purge", name, version, dry_run, yes, as_json)


@factor.command("promote")
@click.option("--model", "name", required=True, help="The model name.")
@click.option("--version", required=True, help="The model version.")
@click.option("--dry-run", is_flag=True, help="Say what would change.")
@click.option("--yes", is_flag=True, help="Make it production.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def factor_promote(ctx, name, version, dry_run, yes, as_json):
    """Make a published model version production (an operator command).

    The version must have left draft and have a loaded run; the name's previous
    production version becomes superseded (ADR 0026 §5).
    """
    _version_command(ctx, "promote", name, version, dry_run, yes, as_json)


@factor.command("nightly")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the plan; run nothing and write no summary.",
)
@click.option(
    "--today",
    type=click.DateTime(["%Y-%m-%d"]),
    help="Plan as of this date (default: today, US Eastern).",
)
@click.option("--json", "as_json", is_flag=True, help="The summary as one JSON object.")
@click.pass_context
def factor_nightly(ctx, dry_run, today, as_json):
    """The nightly factor step: plan, fu compute, load, fu diagnose (ADR 0029 §3).

    \b
      fafnir factor nightly --dry-run      # what tonight would compute
      fafnir factor nightly                # scripts/factor_update.sh runs this

    Computes the production version of [factor] nightly_model for the sessions
    after its last promoted one, up to the latest session whose price load is
    complete (at least [factor] nightly_min_bar_share of the median bar count of
    the five sessions before it). A re-run of a loaded night does nothing.
    Writes <log_dir>/factor-nightly.json (the latest) and a line of
    factor-nightly.jsonl.

    \b
    Exit status (fu's table, ADR 0029 §3):
      0  loaded; loaded with a diagnostic threshold breached (reported, the load
         kept); nothing to do; no production model yet
      1  unexpected error; a gap longer than nightly_max_sessions, or a production
         model with no history (a backfill, by its runbook); no session with a
         complete price load; fu diagnose failed (the load is kept)
      2  the step is not configured ([factor] fu_dsn, fu_sic_map, ...)
      3  the deployed fu computes another model than the production version, or
         fu or the loader refused the input
      4  an output invariant or a factor DQ check failed; nothing was promoted
    """
    import json

    from fafnir.factor import nightly
    from fafnir.ingest.rates import eastern_today

    cfg = ctx.obj["config"]
    day = today.date() if today else eastern_today()
    summary = nightly.run(cfg, day, dry_run=dry_run)
    if not dry_run:
        summary["summary_path"] = str(nightly.write_summary(summary, cfg.log_dir))
    if as_json:
        click.echo(json.dumps(summary, indent=2, default=nightly._default))
    else:
        plan = summary["plan"]
        click.echo(f"Status   : {summary['status']} (exit {summary['exit_code']})")
        if summary.get("model"):
            m = summary["model"]
            click.echo(f"Model    : {m['name']}.{m['version']}")
        click.echo(
            f"Sessions : {plan['date_from'] or '-'} .. {plan['date_to'] or '-'} "
            f"({len(plan['sessions'])}); last promoted {plan['last_promoted'] or '-'}; "
            f"price load complete through {plan['price_session'] or '-'}"
        )
        for note in plan["notes"]:
            click.echo(f"  note: {note}")
        if summary.get("run_id"):
            click.echo(f"Run      : {summary['run_id']}")
        if summary.get("diagnose"):
            click.echo(f"Breaches : {summary['diagnose']['breach_count']}")
        for alert in summary["alerts"]:
            click.echo(f"!! {alert}", err=True)
    ctx.exit(summary["exit_code"])


@factor.command("status")
@click.option(
    "--disk-warn-pct",
    type=float,
    default=85.0,
    show_default=True,
    help="Report the store's filesystem at or above this percentage used.",
)
@click.option("--json", "as_json", is_flag=True, help="The status as one JSON object.")
@click.pass_context
def factor_status(ctx, disk_warn_pct, as_json):
    """The factor platform's health, for scripts/monitor.sh and the morning report.

    Each production model's latest promoted session against the last session whose
    price load is complete, the breached diagnostics of its latest run, the open
    factor flags, the last nightly step's outcome, and the store's disk. Lines
    starting "!!" are problems (ADR 0029 §4). Read-only; exits 0 whatever it finds.
    """
    import json

    from fafnir.factor import nightly
    from fafnir.ingest.rates import eastern_today

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        report = nightly.status(
            database, cfg, eastern_today(), disk_warn_pct=disk_warn_pct
        )
    if as_json:
        click.echo(json.dumps(report, indent=2, default=nightly._default))
        return
    click.echo(f"Price load complete through : {report['price_session'] or '-'}")
    if not report["models"]:
        click.echo("Production models           : none")
    for m in report["models"]:
        click.echo(
            f"Model {m['name']}.{m['version']:<12} : latest session "
            f"{m['last_session'] or '-'}; {len(m['breaches'])} breach(es) in its "
            "latest run"
        )
    flags = ", ".join(
        f"{f['check_name']} {f['severity']} {f['flags']}"
        for f in report["open_factor_flags"]
    )
    click.echo(f"Open factor flags           : {flags or 'none'}")
    last = report["last_nightly"]
    click.echo(
        "Last nightly step           : "
        + (
            f"{last.get('status')} (exit {last.get('exit_code')}) at "
            f"{last.get('finished_at')}"
            if last
            else "none on record"
        )
    )
    store = report["store"]
    if store.get("exists"):
        click.echo(
            f"Store                       : {store['files']} files, "
            f"{store['bytes'] / 1e9:.2f} GB; filesystem "
            f"{store['filesystem_used_pct']}% used"
        )
    else:
        click.echo(f"Store                       : {store['store_dir']} (absent)")
    for p in report["problems"]:
        click.echo(f"!! {p}")


# ---------------------------------------------------------------------------
# forecast group (ADR 0037, ADR 0038, ADR 0039)
# ---------------------------------------------------------------------------
@main.group()
def forecast():
    """The forecast platform: norn's registry, its runs and the forecast store."""


@forecast.group("registry")
def forecast_registry():
    """The series, aggregates, asset classes and model versions norn exports."""


@forecast_registry.command("sync")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, allow_dash=True))
@click.option("--dry-run", is_flag=True, help="Say what would change; write nothing.")
@click.option("--json", "as_json", is_flag=True, help="The plan as one JSON object.")
@click.pass_context
def forecast_registry_sync(ctx, path, dry_run, as_json):
    """Load forecast definitions from a registry file norn exported.

    \b
      fafnir forecast registry sync registry.json --dry-run
      fafnir forecast registry sync registry.json

    Adds new series, aggregates, asset classes and model versions, and updates
    what may still change: a model version still in draft, and the other rows'
    descriptions and statuses. Refused, with nothing written: a change to a
    model version that has left draft (a change that alters outputs is a new
    version, ADR 0039 §7); a status that moves backward; a fu_model_ref that
    mart.v_factor_model does not hold; retiring a series the production version
    of a model names. Production is set by fafnir forecast promote, never here.
    Nothing is ever deleted. Running it twice changes nothing the second time.
    The file's shape is doc/schemas/forecast-registry.schema.json.

    Exits 0 when the file was applied or changed nothing, 1 when it was refused.
    """
    import json
    import sys
    from pathlib import Path

    from fafnir.db import repository as repo
    from fafnir.forecast import registry as fr

    name = "stdin" if path == "-" else Path(path).name
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text("utf-8")
        parsed = fr.load_registry(text)
    except fr.RegistryRefused as exc:
        raise click.ClickException(f"{name}: {exc}") from exc

    with Database(ctx.obj["config"].dsn) as database:
        repo.lock_forecast_registry(database)
        state = repo.forecast_registry_state(database)
        wanted = fr.references(parsed)
        state["fu_model_refs"] = repo.factor_model_refs(
            database, wanted["fu_model_refs"]
        )
        state["security_ids"] = repo.existing_security_ids(
            database, wanted["security_ids"]
        )
        plan = fr.plan_sync(parsed, state)
        applied = not (dry_run or plan.refusals or not plan.changes)
        if applied:
            repo.apply_forecast_registry_sync(database, plan)
            # Commit before saying so: a line printed ahead of the commit is a
            # claim, not a fact (see test_cli_commit_before_output).
            database.commit()
        else:
            database.rollback()

    summary = plan.summary()
    if as_json:
        click.echo(
            json.dumps(
                {
                    "file": name,
                    "dry_run": dry_run,
                    "applied": applied,
                    "refused": bool(plan.refusals),
                    **summary,
                },
                indent=2,
            )
        )
    else:
        rows = []
        for key, label in (
            ("series", "series"),
            ("aggregates", "aggregates"),
            ("asset_classes", "asset classes"),
            ("models", "model versions"),
        ):
            part = summary[key]
            rows.append(
                [
                    label,
                    str(len(part["added"])),
                    str(len(part["updated"])),
                    str(len(part["published"])) if key == "models" else "-",
                    str(part["unchanged"]),
                ]
            )
        _echo_table(
            ["", "ADDED", "UPDATED", "PUBLISHED", "UNCHANGED"],
            rows,
            right=(1, 2, 3, 4),
        )
        s, m = summary["series"], summary["models"]
        for label, names in (
            ("Series added", s["added"]),
            ("Series updated", s["updated"]),
            ("Aggregates added", summary["aggregates"]["added"]),
            ("Aggregates updated", summary["aggregates"]["updated"]),
            ("Asset classes added", summary["asset_classes"]["added"]),
            ("Asset classes updated", summary["asset_classes"]["updated"]),
            ("Model versions added", m["added"]),
            ("Draft model versions updated", m["updated"]),
            ("Model versions published", m["published"]),
        ):
            if names:
                click.echo(f"{label}: {', '.join(names)}")
        if s["not_in_file"]:
            click.echo(
                f"Stored and not in the file (left as they are): "
                f"{', '.join(s['not_in_file'])}"
            )
    if plan.refusals:
        for reason in plan.refusals:
            click.echo(f"Refused: {reason}", err=True)
        raise click.ClickException(
            f"{name} was refused; nothing was written "
            f"({_plural(len(plan.refusals), 'reason')} above)."
        )
    if as_json:
        return
    if dry_run:
        click.echo("Dry run: nothing written.")
    elif not plan.changes:
        click.echo("Nothing to change: the registry already matches the file.")
    else:
        click.echo(f"Synced the forecast registry from {name}.")


def _forecast_store(cfg):
    from fafnir.forecast.store import Store

    return Store(cfg.forecast_store_dir)


@forecast.command("load")
@click.argument(
    "artifact", type=click.Path(exists=True, file_okay=False, path_type=str)
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and check; stage, promote and publish nothing.",
)
@click.option("--json", "as_json", is_flag=True, help="The result as one JSON object.")
@click.pass_context
def forecast_load(ctx, artifact, dry_run, as_json):
    """Load one norn run artifact into the forecast store and tables.

    \b
      fafnir forecast load /var/fafnir/forecast-artifacts/<run_id> --dry-run
      fafnir forecast load /var/fafnir/forecast-artifacts/<run_id>

    Validate (the manifest, every file's checksum, rows, columns, encodings,
    origins and run id, no unlisted file; the model version's registered hash,
    family and status, its series, the securities, the sessions), stage the
    files in the store, run the structural checks on the staged data, then
    promote under a lock in one transaction and rename the files into place (ADR
    0039 §3). The loader decides each origin's provenance from its own promotion
    time: a live claim promoted after the next open is stored backfilled, and
    the load says so (ADR 0040 §3). It designates the run origin by origin (ADR
    0040 §4) and supersedes the runs it fully displaces. A run already loaded is
    not loaded again (any rename a crash left is finished); the same run_id from
    a different manifest is refused.

    \b
    Exit status (the factor loader's and norn's table):
      0  loaded, or already loaded
      1  unexpected error, the store or the filesystem included
      2  usage error
      3  the artifact failed validation; nothing was staged
      4  a structural check failed on the staged data; nothing was promoted
    """
    import json

    from fafnir.ingest import forecasts as loader

    cfg = ctx.obj["config"]
    result = loader.load_artifact(
        cfg.dsn, _forecast_store(cfg), artifact, dry_run=dry_run
    )
    if as_json:
        click.echo(json.dumps(result.as_dict(), indent=2, default=str))
    else:
        err = result.exit_code != 0
        click.echo(result.message, err=err)
        for c in result.conditions[:20]:
            click.echo(
                f"  {c['severity']:5}  {c['check']}  {json.dumps(c['key'])}  "
                f"{json.dumps(c['detail'], default=str)[:200]}",
                err=err,
            )
        if len(result.conditions) > 20:
            click.echo(f"  ... {len(result.conditions) - 20} more (--json)", err=err)
        if result.origins:
            click.echo(
                f"  origins: {result.origins['live']} live, "
                f"{result.origins['backfilled']} backfilled"
            )
        if result.designation.get("reasons"):
            click.echo(
                "  designated: "
                + ", ".join(
                    f"{k} {v}" for k, v in result.designation["reasons"].items()
                )
            )
    ctx.exit(result.exit_code)


@forecast.command("runs")
@click.option(
    "--model",
    help="A model name, NAME@VERSION, or 'realized' for the realized set.",
)
@click.option(
    "--since",
    type=click.DateTime(["%Y-%m-%d"]),
    help="Runs whose origins reach this date or later.",
)
@click.option(
    "--provenance",
    type=click.Choice(["live", "backfilled", "mixed"]),
    help="Only runs the loader stored with this provenance.",
)
@click.option("-n", "--limit", type=int, default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="The runs as JSON.")
@click.pass_context
def forecast_runs(ctx, model, since, provenance, limit, as_json):
    """The loaded runs, newest first: model, type, origins, provenance, status,
    and how many origins each is designated for. A score run's type carries its
    purpose (backfill/score, daily/rescore_pending): it is designated for none."""
    import json

    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.forecast_runs(
            database,
            model=model,
            since=since.date() if since else None,
            provenance=provenance,
            limit=limit,
        )
    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo("No runs loaded.")
        return
    _echo_table(
        [
            "RUN",
            "MODEL",
            "TYPE",
            "FROM",
            "TO",
            "PROVENANCE",
            "STATUS",
            "DESIGNATED",
            "LOADED",
        ],
        [
            [
                r["run_id"],
                f"{r['model']}@{r['version']}" if r["model"] else "(realized)",
                r["run_type"] + (f"/{r['purpose']}" if r["purpose"] else ""),
                str(r["date_from"]),
                str(r["date_to"]),
                r["provenance"]
                + ("" if r["provenance"] == r["claimed_provenance"] else "*"),
                r["status"],
                str(r["designated_origins"]),
                f"{r['loaded_at']:%Y-%m-%d %H:%M}",
            ]
            for r in rows
        ],
        right=(7,),
    )
    if any(r["provenance"] != r["claimed_provenance"] for r in rows):
        click.echo(
            "* norn claimed live; the loader stored the origins it promoted after "
            "their next open as backfilled (ADR 0040 §3)."
        )


@forecast.command("nightly")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the plan; run nothing and write no summary.",
)
@click.option(
    "--today",
    type=click.DateTime(["%Y-%m-%d"]),
    help="Plan as of this date (default: today, US Eastern).",
)
@click.option(
    "--dq-sweep",
    type=click.Choice(["succeeded", "failed", "not_run"]),
    default="not_run",
    show_default=True,
    help="How tonight's fafnir-dq ended (scripts/forecast_update.sh passes it).",
)
@click.option("--json", "as_json", is_flag=True, help="The summary as one JSON object.")
@click.pass_context
def forecast_nightly(ctx, dry_run, today, dq_sweep, as_json):
    """The nightly forecast step: preflight, plan, norn compute, load, norn score
    and diagnose, checks, retention (ADR 0043).

    \b
      fafnir forecast nightly --dry-run    # what tonight would compute
      fafnir forecast nightly              # scripts/forecast_update.sh runs this

    For the realized set and the production version of each [forecast]
    nightly_models name: the origins after its last designated one, up to the
    latest session whose price load is complete, in one daily run each; the
    loader decides each origin's provenance, so a night caught up is backfilled
    and tonight's origin live. The deployed norn must export each production
    version's config_hash first. Every forecast directory must be off the root
    filesystem. Then norn score over the months whose targets can have matured
    in the last 63 sessions, and over those of pending targets fu's delisting
    return now resolves; each run loaded and each accuracy run diagnosed. Writes
    <log_dir>/forecast-nightly.json (the latest) and a line of
    forecast-nightly.jsonl.

    \b
    Exit status (ADR 0043 §5):
      0  loaded; loaded with a diagnostic threshold breached (the loads kept);
         nothing to do; no production model yet
      1  unexpected error; a gap longer than nightly_max_sessions, or a model or
         the realized set never backfilled (a backfill, by its runbook); no
         session with a complete price load; a compute, score or diagnose failed
      2  misconfigured: a forecast directory on the root filesystem, no norn, no
         norn_dsn
      3  the deployed norn computes another version than the production one; the
         loader refused a run; an artifact scoring reads is no longer kept
      4  a structural or output check failed (the loads that passed stand)
    """
    import json

    from fafnir.forecast import nightly
    from fafnir.ingest.rates import eastern_today

    cfg = ctx.obj["config"]
    day = today.date() if today else eastern_today()
    summary = nightly.run(cfg, day, dry_run=dry_run, dq_sweep=dq_sweep)
    if not dry_run:
        summary["summary_path"] = str(nightly.write_summary(summary, cfg.log_dir))
    if as_json:
        click.echo(json.dumps(summary, indent=2, default=nightly._default))
    else:
        plan = summary.get("plan") or {}
        click.echo(f"Status   : {summary['status']} (exit {summary['exit_code']})")
        click.echo(
            f"Session  : price load complete through {plan.get('price_session') or '-'}"
            + (" (a month-end)" if plan.get("month_end") else "")
        )
        for key, m in (plan.get("models") or {}).items():
            origins = m["origins"]
            click.echo(
                f"  {key:<20} last {m['last_promoted_origin'] or '-'}; "
                + (
                    f"{len(origins)} origin(s) {origins[0]} .. {origins[-1]}"
                    if origins
                    else "nothing to compute"
                )
                + (
                    f", {len(m['catch_up_origins'])} caught up"
                    if m["catch_up_origins"]
                    else ""
                )
            )
        for note in plan.get("notes") or []:
            click.echo(f"  note: {note}")
        for key, r in summary.get("runs", {}).items():
            load = r.get("load") or {}
            click.echo(
                f"Run      : {key} {r.get('run_id') or '-'} "
                f"{load.get('status', 'not loaded')} {r.get('provenance') or ''}"
            )
        score = summary.get("score") or {}
        for purpose in ("score", "rescore_pending"):
            part = score.get(purpose)
            if not part:
                continue
            for what, r in (part.get("runs") or {}).items():
                click.echo(
                    f"{'Score' if purpose == 'score' else 'Rescore'}    : "
                    f"{part['months'][0]}..{part['months'][1]} {what} "
                    f"{r.get('run_id') or '-'} {r.get('status')}"
                )
        diagnose = summary.get("diagnose") or {}
        if diagnose.get("ran"):
            click.echo(f"Diagnose : {diagnose.get('breach_count', 0)} breach(es)")
        for alert in summary["alerts"]:
            click.echo(f"!! {alert}", err=True)
    ctx.exit(summary["exit_code"])


@forecast.command("status")
@click.option(
    "--disk-warn-pct",
    type=float,
    default=85.0,
    show_default=True,
    help="Report the store's filesystem at or above this percentage used.",
)
@click.option("--json", "as_json", is_flag=True, help="The status as JSON.")
@click.pass_context
def forecast_status(ctx, disk_warn_pct, as_json):
    """The forecast platform's health, for scripts/monitor.sh and the morning
    report (ADR 0043 §5).

    \b
      fafnir forecast status
      fafnir forecast status --json

    Each production model's latest designated origin against the last session
    whose price load is complete; the breached diagnostics of its promoted runs;
    the open forecast flags (forecast_dorq_* among them); the pending register
    (security targets waiting on fu's imputed delisting return, ADR 0040 §8) and
    how many a rescoring could score now; the last nightly step's outcome; the
    store's disk. Lines starting "!!" are problems. Read-only; exits 0 whatever
    it finds.
    """
    import json

    from fafnir.forecast import nightly
    from fafnir.ingest.rates import eastern_today

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        report = nightly.status(
            database, cfg, eastern_today(), disk_warn_pct=disk_warn_pct
        )
    if as_json:
        click.echo(json.dumps(report, indent=2, default=nightly._default))
        return
    click.echo(f"Price load complete through : {report['price_session'] or '-'}")
    if not report["models"]:
        click.echo("Production models           : none")
    for m in report["models"]:
        click.echo(
            f"Model {m['name']}@{m['version']:<12} : latest origin "
            f"{m['last_origin'] or '-'}; {len(m['breaches'])} breach(es)"
        )
    flags = ", ".join(
        f"{f['check_name']} {f['severity']} {f['flags']}"
        for f in report["open_forecast_flags"]
    )
    click.echo(f"Open forecast flags         : {flags or 'none'}")
    pending = report["pending"]
    resolvable = pending.get("resolvable")
    click.echo(
        f"pending targets: {pending.get('pending')} open"
        + (
            f" (oldest delisting {pending['oldest_delisting']})"
            if pending.get("pending")
            else ""
        )
        + f", {pending.get('resolved')} resolved; resolvable now: "
        + ("unknown" if resolvable is None else str(resolvable))
    )
    if pending.get("note"):
        click.echo(f"!! {pending['note']}")
    last = report["last_nightly"]
    click.echo(
        "Last nightly step           : "
        + (
            f"{last.get('status')} (exit {last.get('exit_code')}) at "
            f"{last.get('finished_at')}"
            if last
            else "none on record"
        )
    )
    store = report["store"]
    if store.get("exists"):
        click.echo(
            f"Store                       : {store['files']} files, "
            f"{store['bytes'] / 1e9:.2f} GB; filesystem "
            f"{store['filesystem_used_pct']}% used"
        )
    else:
        click.echo(f"Store                       : {store['store_dir']} (absent)")
    for p in report["problems"]:
        click.echo(f"!! {p}")


@forecast.command("verify")
@click.option(
    "--repair",
    is_flag=True,
    help="Finish unfinished renames and removals; remove staging of unrecorded runs.",
)
@click.option(
    "--quick",
    is_flag=True,
    help="Row counts from the footers only; skip the checksums (the backup's too).",
)
@click.option(
    "--prune-superseded",
    is_flag=True,
    help="Remove files of runs superseded more than [forecast] "
    "artifact_retention_days ago, and run artifacts loaded that long ago.",
)
@click.option(
    "--store-dir",
    type=click.Path(file_okay=False, path_type=str),
    help="The store to check (default: [forecast] store_dir).",
)
@click.option(
    "--backup-dir",
    type=click.Path(file_okay=False, path_type=str),
    help="Also mirror the store into this backup copy by the register.",
)
@click.option(
    "--prune-backup",
    is_flag=True,
    help="With --backup-dir: delete copies the store removed more than "
    "--backup-retain-days ago, logging each in removed/YYYY-MM-DD.json.",
)
@click.option(
    "--backup-retain-days",
    type=click.IntRange(min=0),
    envvar="FAFNIR_BACKUP_RETAIN_DAYS",
    default=14,
    show_default=True,
    help="Days a removed file stays in the backup copy (the dumps' retention).",
)
@click.option("--json", "as_json", is_flag=True, help="The report as JSON.")
@click.pass_context
def forecast_verify(
    ctx,
    repair,
    quick,
    prune_superseded,
    store_dir,
    backup_dir,
    prune_backup,
    backup_retain_days,
    as_json,
):
    """The forecast store against forecast.partition (ADR 0038 §2, §5, §6).

    Every registered file is published with its rows and checksum; a file the
    register says was removed is gone; nothing under the datasets is
    unregistered; no staging is left over. --repair never deletes a file the
    register names. --prune-superseded applies retention: files of superseded
    runs and old run artifacts go, their rows stay with removed_at. --backup-dir
    mirrors the store by the register (what scripts/backup_dump.sh runs). Exits 0
    when the store (and the copy) match, 4 when a problem remains.

    \b
      fafnir forecast verify --quick
      fafnir forecast verify --prune-superseded
      fafnir forecast verify --backup-dir /var/backups/fafnir/forecast-store --prune-backup
    """
    import json
    from pathlib import Path

    from fafnir.forecast.store import Store
    from fafnir.ingest import forecasts as loader

    if prune_backup and not backup_dir:
        raise click.UsageError("--prune-backup needs --backup-dir.")
    cfg = ctx.obj["config"]
    store = Store(store_dir) if store_dir else _forecast_store(cfg)
    days = cfg.forecast_artifact_retention_days
    with Database(cfg.dsn) as database:
        report = loader.verify_store(
            database,
            store,
            repair=repair,
            deep=not quick,
            prune_superseded=prune_superseded,
            retention_days=days,
            artifact_dir=Path(cfg.forecast_artifact_dir),
            artifact_retention_days=days,
            score_keep_days=cfg.forecast_score_keep_days,
        )
        database.commit()
        if backup_dir:
            report.backup = loader.mirror_backup(
                database,
                store,
                Path(backup_dir),
                prune=prune_backup,
                retain_days=backup_retain_days,
                retention_days=days,
                deep=not quick,
            )
        database.rollback()
    if as_json:
        click.echo(json.dumps(report.as_dict(), indent=2, default=str))
        ctx.exit(report.exit_code)
    click.echo(f"{_plural(report.checked, 'registered file')} checked.")
    for label, items in (
        ("Pruned", report.pruned),
        ("Repaired", report.repaired),
        ("Problem", report.problems),
    ):
        for item in items:
            click.echo(f"  {label}: {json.dumps(item, default=str)}")
    if not report.problems:
        click.echo("The store matches its register.")
    b = report.backup
    if b is not None:
        click.echo(
            f"Backup {b.root}: {_plural(len(b.copied), 'file')} copied, "
            f"{b.checked - len(b.copied)} checked, {len(b.deleted)} deleted, "
            f"{b.kept_removed} removed from the store but kept."
        )
        for label, items in (
            ("Deleted", b.deleted),
            ("Repaired", b.repaired),
            ("Problem", b.problems),
        ):
            for item in items:
                click.echo(f"  {label}: {json.dumps(item, default=str)}")
        if b.manifest:
            click.echo(f"  Deletions logged in {b.manifest}")
    ctx.exit(report.exit_code)


def _parse_evaluations(values) -> dict[str, str]:
    out: dict[str, str] = {}
    for v in values:
        code, sep, run_id = v.partition("=")
        if not sep or not code or not run_id:
            raise click.UsageError(f"--evaluation takes SERIES=RUN_ID, not {v!r}.")
        if code in out:
            raise click.UsageError(f"--evaluation names {code} twice.")
        out[code] = run_id.strip().lower()
    return out


def _forecast_version_command(ctx, action, name, version, dry_run, yes, as_json, **kw):
    import json

    from fafnir.ingest import forecasts as loader

    if not (dry_run or yes):
        raise click.UsageError(f"{action} needs --dry-run first, then --yes.")
    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        try:
            if action == "purge":
                out = loader.purge_model_version(
                    database, _forecast_store(cfg), name, version, dry_run=dry_run
                )
            else:
                out = loader.promote_model_version(
                    database, name, version, dry_run=dry_run, **kw
                )
        except loader.VersionRefused as exc:
            database.rollback()
            raise click.ClickException(str(exc)) from exc
        if dry_run:
            database.rollback()
        else:
            database.commit()
    if as_json:
        click.echo(json.dumps(out, indent=2, default=str))
    elif action == "purge":
        verb = "Would remove" if dry_run else "Removed"
        click.echo(
            f"{verb} {_plural(len(out['files']), 'security-level file')} of "
            f"{out['model']} ({out['rows']} rows); run records and every table "
            "row stay."
        )
        if out["live_origins"]:
            click.echo(
                f"  {_plural(out['live_origins'], 'live origin')} "
                f"({out['live_from']} to {out['live_to']}) go with them: a backfill "
                "cannot recreate a live row (ADR 0040 §3)."
            )
    elif not out["changed"]:
        click.echo(f"{out['model']} is already production.")
    else:
        verb = "Would make" if dry_run else "Made"
        demoted = ", ".join(out["demoted"]) or "none"
        click.echo(f"{verb} {out['model']} production (superseded: {demoted}).")
        for code, run_id in out["evidence"].get("evaluations", {}).items():
            click.echo(f"  {code}: evaluation report {run_id}")
        if "owner_review" in out["evidence"]:
            click.echo(f"  owner's review: {out['evidence']['owner_review']}")
        if not dry_run:
            click.echo(f"  Recorded as ingestion run {out['ingestion_run_id']}.")


@forecast.command("dq")
@click.option(
    "--as-of",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The night judged (default: the newest designated origin of the models).",
)
@click.option(
    "--run-id",
    "run_ids",
    multiple=True,
    help="Scope the SQL checks over files to the origins this run is designated "
    "for (repeat; the nightly passes the night's runs). Default: every origin.",
)
@click.option(
    "--model",
    "model_refs",
    multiple=True,
    help="NAME@VERSION for dorq to judge in place of the production versions "
    "(repeat; a pilot's version, by hand).",
)
@click.option("--no-dorq", is_flag=True, help="Run the SQL checks only.")
@click.option("--json", "as_json", is_flag=True, help="The result as one JSON object.")
@click.pass_context
def forecast_dq(ctx, as_of, run_ids, model_refs, no_dorq, as_json):
    """The output checks after promotion: the nightly's step 6 (ADR 0043 §4).

    \b
      fafnir forecast dq --run-id <run_id> --as-of 2026-12-15
      fafnir forecast dq --model us_vol_v1@1 --as-of 2026-12-15 --json

    First the stored SQL checks and the two interim checks (ADR 0042 §3-§4;
    fafnir.forecast.stored), scoped to --run-id's origins; then dorq on the
    production models' daily volatility series (ADR 0042 §5;
    fafnir.dq.dorq_forecasts), with [forecast] dorq_config, its findings to
    [forecast] dq_output_dir/<as-of>.jsonl and the queue as forecast_dorq_<check>,
    recorded as ingestion run endpoint forecast-dq. Both flag; neither blocks or
    undoes a promotion.

    \b
    Exit status:
      0  checked; a dorq failure, or dorq disabled, is a warning ("dorq.warning")
         and leaves the status 0
      1  the SQL checks could not run
      2  usage
    """
    import json

    from fafnir.db import repository as repo
    from fafnir.dq import checks
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_forecasts

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        models = None
        if model_refs:
            known = {
                f"{m['name']}@{m['version']}": m
                for m in repo.forecast_designated_models(database)
            }
            missing = [r for r in model_refs if r not in known]
            if missing:
                raise click.UsageError(
                    "no designated rows for " + ", ".join(missing) + " (NAME@VERSION)"
                )
            models = [known[r] for r in model_refs]
        judged = (
            models if models is not None else dorq_forecasts.production_models(database)
        )
        day = as_of.date() if as_of else None
        if day is None:
            latest = [
                max(repo.forecast_designated(database, m["model_id"])) for m in judged
            ]
            if not latest and not no_dorq:
                raise click.UsageError(
                    "no production model has a designated origin: pass --as-of"
                )
            day = max(latest) if latest else None
        sql = checks.run_forecast_checks(
            database, cfg.forecast_store_dir, run_ids=list(run_ids) or None
        )
        database.commit()
        dorq_out = None
        if not no_dorq:
            dorq_out = dorq_forecasts.run(
                database,
                _forecast_store(cfg),
                dorq_engine.settings_from(cfg),
                dorq_forecasts.settings_from(cfg),
                day,
                models=models,
            )
    result = {
        "sql": sql,
        "dorq": dorq_out.as_dict() if dorq_out else {"status": "skipped"},
    }
    if as_json:
        click.echo(json.dumps(result, indent=2, default=str))
        return
    new = {k: v for k, v in sql.items() if v}
    click.echo(
        "SQL checks: "
        + (", ".join(f"{k} {v}" for k, v in new.items()) or "nothing new flagged")
    )
    if dorq_out is None:
        click.echo("dorq: not run (--no-dorq)")
    elif dorq_out.status != "ok":
        click.echo(f"!! dorq: {dorq_out.warning}")
    else:
        flagged = sum(dorq_out.flagged.values())
        click.echo(
            f"dorq {dorq_out.version}: {dorq_out.series} series, {dorq_out.values} "
            f"values from {dorq_out.window_from}, reported from {dorq_out.since}; "
            f"{sum(dorq_out.detected.values())} findings, {flagged} newly flagged; "
            f"{dorq_out.output_file}"
        )


@forecast.command("promote")
@click.option("--model", "name", required=True, help="The model name.")
@click.option("--version", required=True, help="The model version.")
@click.option(
    "--evaluation",
    "evaluations",
    multiple=True,
    metavar="SERIES=RUN_ID",
    help="A challenger series' evaluation report run (one per challenger).",
)
@click.option(
    "--owner-review",
    help="For a CMA model: the owner's recorded review (who, when, where).",
)
@click.option("--dry-run", is_flag=True, help="Say what would change.")
@click.option("--yes", is_flag=True, help="Make it production.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def forecast_promote(
    ctx, name, version, evaluations, owner_review, dry_run, yes, as_json
):
    """Make a published forecast model version production (an operator command).

    The version must have left draft and have a loaded daily or backfill run.
    Every challenger series needs its evaluation report's run id (norn ADR 0003
    §6); a CMA model needs the owner's recorded review instead. The name's
    previous production version becomes superseded, and the evidence is recorded
    in ops.ingestion_run.

    \b
      fafnir forecast promote --model us_vol_v1 --version 2 \\
          --evaluation sec_vol_garch_t=<run-id> --evaluation sec_vol_gjr_skewt=<run-id> \\
          --evaluation sec_vol_har_rv=<run-id> --dry-run
      fafnir forecast promote --model us_cma_v1 --version 1 \\
          --owner-review "reviewed by R.T. 2027-01-04, memo 12" --yes
    """
    _forecast_version_command(
        ctx,
        "promote",
        name,
        version,
        dry_run,
        yes,
        as_json,
        evaluations=_parse_evaluations(evaluations),
        owner_review=owner_review,
    )


@forecast.command("purge")
@click.option("--model", "name", required=True, help="The model name.")
@click.option("--version", required=True, help="The model version.")
@click.option("--dry-run", is_flag=True, help="Say what would be removed.")
@click.option("--yes", is_flag=True, help="Remove it.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def forecast_purge(ctx, name, version, dry_run, yes, as_json):
    """Remove a forecast model version's security-level files (an operator command).

    Refused for the production version and the one before it, which the retention
    rule keeps (ADR 0038 §5). The files' rows stay with removed_at; run records,
    designations and every Postgres result stay. The dry run counts the live
    origins the files hold: a backfill cannot recreate a live row.
    """
    _forecast_version_command(ctx, "purge", name, version, dry_run, yes, as_json)


# ---------------------------------------------------------------------------
# Fund holdings (ADR 0045)
# ---------------------------------------------------------------------------
def _holdings_fund_id(database, symbol: str) -> int:
    """The security a ticker or ``sid:N`` names."""
    from fafnir.db import repository as repo

    if symbol.lower().startswith("sid:"):
        if not symbol[4:].isdigit():
            raise click.UsageError(f"not a security id: {symbol}")
        sid = int(symbol[4:])
        if not database.fetchval(
            "SELECT 1 FROM core.security WHERE security_id = %s", (sid,)
        ):
            raise click.ClickException(f"no security {sid}")
        return sid
    sid = repo.resolve_security_id(database, symbol.upper())
    if sid is None:
        raise click.ClickException(f"no security trades or traded as {symbol}")
    return sid


def _pct(value) -> str:
    return "-" if value is None else f"{value:.2f}"


def _echo_holdings_trial(found: dict) -> None:
    """The trial's table (ADR 0045 §7): one line per followed fund."""
    rows = []
    for f in found["funds"]:
        loaded = f["status"] == "loaded"
        rows.append(
            [
                f["symbol"],
                f["status"] + (" (amended)" if loaded and f["is_amendment"] else ""),
                str(f["report_date"]) if loaded else "-",
                str(f["days_to_public"]) if loaded else "-",
                str(f["positions"]) if loaded else "-",
                _pct(f["weight"]) if loaded else "-",
                _pct(f["weight_resolved"]) if loaded else "-",
                (
                    f"{_pct(f['corporate_issuer_cik'])} of "
                    f"{_pct(f['corporate_weight'])}"
                    if loaded
                    else (f["note"] or "")
                ),
            ]
        )
    _echo_table(
        [
            "FUND",
            "STATUS",
            "AS OF",
            "DAYS",
            "POSITIONS",
            "WEIGHT %",
            "RESOLVED %",
            "COMPANIES WITH A CIK %",
        ],
        rows,
        right={3, 4, 5, 6},
    )
    size = found["size"]
    mb = 1024 * 1024
    click.echo()
    click.echo(
        f"  {found['loaded']} loaded, {found['linked']} linked, "
        f"{found['unlinked']} unlinked, {found['exceptions']} filing no N-PORT"
    )
    click.echo(
        f"  US-equity funds at {found['covered_min_pct']}% resolved: "
        f"{found['us_equity_covered']} of {found['us_equity_funds']}"
    )
    click.echo(
        f"  stored in all: {size['filings_landed']} headers, {size['reports']} "
        f"reports, {size['holdings']} positions; "
        f"{size['landing_bytes'] / mb:.1f} MB landed, {size['core_bytes'] / mb:.1f} "
        "MB in core"
    )


@main.group()
def holdings():
    """What funds held, from SEC Form N-PORT (ADR 0045)."""


@holdings.group("funds")
def holdings_funds():
    """The funds whose holdings are loaded."""


@holdings_funds.command("list")
@click.option("--json", "as_json", is_flag=True, help="The list as JSON.")
@click.pass_context
def holdings_funds_list(ctx, as_json):
    """Every fund followed, and the stated exceptions."""
    import json

    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.holdings_funds(database)
    if as_json:
        click.echo(json.dumps(rows, default=str))
        return
    if not rows:
        click.echo("no fund is followed: `fafnir holdings funds add`")
        return
    _echo_table(
        ["FUND", "ID", "PURPOSE", "N-PORT", "CIK", "NAME", "NOTE"],
        [
            [
                r["symbol"],
                str(r["security_id"]),
                r["purpose"],
                "yes" if r["files_nport"] else "no",
                r["cik"] or "-",
                (r["name"] or "-")[:32],
                r["note"] or "",
            ]
            for r in rows
        ],
        right={1},
    )


@holdings_funds.command("add")
@click.argument("symbols", nargs=-1, required=True)
@click.option(
    "--purpose",
    required=True,
    type=click.Choice(["asset_class_proxy", "index_tracker", "other"]),
    help="Why the fund is followed.",
)
@click.option(
    "--no-nport",
    is_flag=True,
    help="The fund files no Form N-PORT: list it as an exception (needs --note).",
)
@click.option("--note", help="Free text; the reason, with --no-nport.")
@click.option("--by", "added_by", help="Who  [default: the OS user]")
@click.pass_context
def holdings_funds_add(ctx, symbols, purpose, no_nport, note, added_by):
    """Follow funds, by ticker or sid:N; one already followed is changed.

    \b
      fafnir holdings funds add VTI EFA EEM --purpose asset_class_proxy
      fafnir holdings funds add DBC --purpose asset_class_proxy --no-nport \\
          --note "commodity pool: files no Form N-PORT"

    Nothing is loaded: `fafnir ingest holdings` does that.
    """
    import getpass

    from fafnir.db import repository as repo

    if no_nport and not (note or "").strip():
        raise click.UsageError("--no-nport needs --note: why the fund is an exception")
    with Database(ctx.obj["config"].dsn) as database:
        ids = [(s.upper(), _holdings_fund_id(database, s)) for s in symbols]
        with database.transaction():
            for symbol, sid in ids:
                new = repo.set_holdings_fund(
                    database,
                    sid,
                    purpose=purpose,
                    files_nport=not no_nport,
                    note=note,
                    added_by=added_by or getpass.getuser(),
                )
                click.echo(
                    f"{symbol} (security {sid}): {'added' if new else 'changed'}"
                )
        database.commit()


@holdings_funds.command("remove")
@click.argument("symbols", nargs=-1, required=True)
@click.pass_context
def holdings_funds_remove(ctx, symbols):
    """Stop following funds. What was loaded for them stays."""
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        for symbol in symbols:
            sid = _holdings_fund_id(database, symbol)
            gone = repo.remove_holdings_fund(database, sid)
            click.echo(
                f"{symbol.upper()} (security {sid}): "
                + ("removed" if gone else "was not followed")
            )
        database.commit()


@holdings.command("trial")
@click.argument("quarter", metavar="YYYYQn")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def holdings_trial(ctx, quarter, as_json):
    """What a loaded quarter gave each followed fund: the one-quarter trial.

    Reads the warehouse alone. RESOLVED is the share of net assets in positions
    that are a security fafnir holds; COMPANIES WITH A CIK, the share of net assets
    in corporate positions whose issuer is known by CIK, bonds included.
    """
    import json

    from fafnir.ingest import holdings as hld
    from fafnir.ingest.classification import parse_quarter

    try:
        q = parse_quarter(quarter)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    with Database(ctx.obj["config"].dsn) as database:
        found = hld.trial(database, q)
    if as_json:
        click.echo(json.dumps(found, default=str))
        return
    _echo_holdings_trial(found)


@holdings.command("show")
@click.argument("symbol")
@click.option(
    "--date",
    "report_date",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The report as of this date  [default: the latest]",
)
@click.option(
    "--known-by",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="As known at the end of this day (US Eastern): filings accepted by then.",
)
@click.option("--by-issuer", is_flag=True, help="Add the positions up per issuer.")
@click.option("--top", type=click.IntRange(min=1), default=25, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def holdings_show(ctx, symbol, report_date, known_by, by_issuer, top, as_json):
    """Print a fund's largest positions, or its largest issuers.

    \b
      fafnir holdings show VTI
      fafnir holdings show VTI --by-issuer          # GOOG and GOOGL are one line
      fafnir holdings show AGG --known-by 2026-06-30
    """
    import json
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from fafnir.db import repository as repo

    known = (
        (known_by + timedelta(days=1)).replace(tzinfo=ZoneInfo("America/New_York"))
        - timedelta(microseconds=1)
        if known_by
        else None
    )
    with Database(ctx.obj["config"].dsn) as database:
        sid = _holdings_fund_id(database, symbol)
        report = repo.fund_report_as_of(
            database,
            sid,
            report_date=report_date.date() if report_date else None,
            known_by=known,
        )
        if report is None:
            raise click.ClickException(
                f"no report loaded for {symbol.upper()} (security {sid})"
                + (" with those dates" if report_date or known_by else "")
            )
        read = repo.fund_issuers_of if by_issuer else repo.fund_holdings_of
        rows = read(database, report["accession_no"], limit=top)
    if as_json:
        click.echo(json.dumps({"report": report, "rows": rows}, default=str))
        return
    click.echo(
        f"{symbol.upper()}: {report['series_name'] or report['fund_key']}, as of "
        f"{report['report_date']}, public {report['accepted_at']:%Y-%m-%d}, "
        f"{report['positions']} positions ({report['accession_no']})"
    )
    if by_issuer:
        _echo_table(
            ["WEIGHT %", "ISSUER", "NAME", "POSITIONS", "BONDS", "SYMBOLS"],
            [
                [
                    _pct(r["weight_pct"]),
                    r["issuer_key"],
                    (r["name"] or "-")[:32],
                    str(r["positions"]),
                    str(r["bonds"]),
                    " ".join(r["symbols"] or []),
                ]
                for r in rows
            ],
            right={0, 3, 4},
        )
        return
    _echo_table(
        ["WEIGHT %", "SYMBOL", "CUSIP", "KIND", "VALUE USD", "NAME"],
        [
            [
                _pct(r["weight_pct"]),
                r["symbol"] or "-",
                r["cusip"] or r["isin"] or "-",
                r["asset_category"] or "-",
                "-" if r["value_usd"] is None else f"{r['value_usd']:,.0f}",
                r["title"] or r["name"] or "-",
            ]
            for r in rows
        ],
        right={0, 4},
    )


# ---------------------------------------------------------------------------
# fafnir fund: funds the operator loads by hand (ADR 0047)
# ---------------------------------------------------------------------------
_fund_file = click.argument("file", type=click.File("rb"), metavar="FILE")
_fund_of_file = click.option(
    "--fund",
    metavar="SYMBOL",
    help="The fund the file is for, when it has no fund column.",
)


def _file_name(file) -> Optional[str]:
    """The name of an opened file, without its folder; None for standard input."""
    name = getattr(file, "name", None)
    return Path(name).name if isinstance(name, str) and name != "<stdin>" else None


def _plus_more(items, limit=8) -> str:
    items = [str(i) for i in items]
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" and {more} more" if more > 0 else "")


@main.group()
def fund():
    """Funds loaded by hand: the record, prices from a file, and splits (ADR 0047).

    \b
      fafnir fund add ZZGRX --name "Example Growth Fund"
      fafnir fund prices zzgrx.csv --fund ZZGRX
      fafnir fund mix zzgrx-splits.csv

    For a mutual fund no vendor feeds. `duk` then serves its prices like any other
    security's, and its splits with `duk fund mix`.
    """


@fund.command("add")
@click.argument("symbol")
@click.option("--name", help="The fund's name. Required for one fafnir does not hold.")
@click.option("--cik", help="The SEC number of the trust that files for the fund.")
@click.option("--isin")
@click.option("--cusip")
@click.option("--currency", default="USD", show_default=True)
@click.option("--note", "-m", help="Free text.")
@click.option("--by", "added_by", help="Who  [default: the OS user]")
@click.pass_context
def fund_add(ctx, symbol, name, cik, isin, cusip, currency, note, added_by):
    """Put a mutual fund in the security master, to be loaded by hand.

    \b
      fafnir fund add ZZGRX --name "Example Growth Fund"
      fafnir fund add ZZGRX --name "Example Growth Fund" --cik 1234567

    A fund a vendor used to feed is taken over with its history. One that a vendor
    still feeds is refused, and so is a ticker that is not a mutual fund. With the
    CIK, `fafnir holdings funds add` can also follow the fund's filed holdings.
    """
    from fafnir.db import repository as repo
    from fafnir.ingest import funds

    with Database(ctx.obj["config"].dsn) as database:
        try:
            added = funds.add_fund(
                database,
                symbol,
                name=name,
                cik=cik,
                isin=isin,
                cusip=cusip,
                currency=currency,
                note=note,
                added_by=added_by or _os_user(),
            )
        except (ValueError, repo.OverrideRefused) as exc:
            raise click.ClickException(str(exc)) from exc
        database.commit()
    said = {
        "new": "added to the security master",
        "adopted": "already in the security master; now loaded by hand",
        "listed": "already loaded by hand; its record is updated",
    }[added.status]
    click.echo(f"{added.symbol} (security {added.security_id}), {added.name}: {said}.")


@fund.command("list")
@click.option("--json", "as_json", is_flag=True, help="The list as JSON.")
@click.pass_context
def fund_list(ctx, as_json):
    """The funds loaded by hand, and how current each one is."""
    import json

    from fafnir.db import repository as repo
    from fafnir.ingest.funds import DIMENSIONS

    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.manual_funds(database)
    if as_json:
        click.echo(json.dumps(rows, default=str))
        return
    if not rows:
        click.echo("no fund is loaded by hand: `fafnir fund add`")
        return
    _echo_table(
        ["FUND", "ID", "LAST NAV", "NAV", "LAST DISTR."]
        + [d.replace("_", " ").upper() for d in DIMENSIONS]
        + ["NAME", "NOTE"],
        [
            [
                r["symbol"],
                str(r["security_id"]),
                str(r["last_nav_date"] or "-"),
                "-" if r["last_nav"] is None else f"{r['last_nav']:.2f}",
                str(r["last_distribution"] or "-"),
                *(str(r["mix"].get(d) or "-") for d in DIMENSIONS),
                (r["name"] or "-")[:32],
                r["note"] or "",
            ]
            for r in rows
        ],
        right={1, 3},
    )


@fund.command("remove")
@click.argument("symbols", nargs=-1, required=True)
@click.pass_context
def fund_remove(ctx, symbols):
    """Stop loading funds by hand. The security and what was loaded for it stay."""
    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        for symbol in symbols:
            sid = _holdings_fund_id(database, symbol)
            gone = repo.remove_manual_fund(database, sid)
            click.echo(
                f"{symbol.upper()} (security {sid}): "
                + ("removed" if gone else "was not loaded by hand")
            )
        database.commit()


def _echo_fund_prices(result) -> None:
    for f in result.funds:
        click.echo(
            f"{f.symbol} (security {f.security_id}), {f.first_date} to {f.last_date}: "
            f"{_plural(f.new, 'new NAV')}, {f.unchanged} unchanged"
            + (f", {f.revised} revised" if f.revised else "")
            + f"; {_plural(f.new_distributions, 'new distribution')}"
            + (
                f", {f.revised_distributions} revised"
                if f.revised_distributions
                else ""
            )
            + "."
        )
        if f.last_nav is not None:
            click.echo(f"  latest NAV {f.last_nav:.2f} on {f.last_nav_date}")
        if f.vendor_kept:
            click.echo(
                "  kept the vendor's value, which differs from the file's: "
                + _plus_more(f.vendor_kept)
            )
        if f.set_aside:
            click.echo(
                "  not loaded, an operator deleted or edited these dates (`fafnir "
                f"override list`): {_plus_more(f.set_aside)}"
            )
        for m in f.large_moves[:5]:
            click.echo(
                f"  check {m['date']}: {m['from']:.2f} to {m['to']:.2f}, a move of "
                f"{m['move']:.0%}"
            )
        if len(f.large_moves) > 5:
            click.echo(f"  ... and {len(f.large_moves) - 5} more moves that large")
        if f.last_distribution is None:
            click.echo(
                "  no distributions are on file, so its total returns are price "
                "returns: add a 'distribution' column, dated on the ex-date"
            )
        elif f.last_nav_date and (f.last_nav_date - f.last_distribution).days > 370:
            click.echo(
                f"  the last distribution on file went ex on {f.last_distribution}: if "
                "the fund has paid since, its total returns leave that out"
            )


@fund.command("prices")
@_fund_file
@_fund_of_file
@click.option(
    "--revise",
    is_flag=True,
    help="Where the file differs from what an earlier file loaded, take this one.",
)
@click.option(
    "--any-precision",
    is_flag=True,
    help="The fund publishes its NAV in fractions of a cent.",
)
@click.option("--dry-run", is_flag=True, help="Check the file and write nothing.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def fund_prices(ctx, file, fund, revise, any_precision, dry_run, as_json):
    """Load NAVs and distributions from a CSV file (- for standard input).

    \b
      fafnir fund prices zzgrx.csv --fund ZZGRX --dry-run
      fafnir fund prices all-funds.csv
      ssh HOST fafnir fund prices - --fund ZZGRX < zzgrx.csv

    The columns, in any order, with other columns ignored:

    \b
      date           2026-12-31 or 12/31/2026
      nav            or price, or close: the NAV as published, not adjusted
      distribution   or dividend, income, capital gains ...: per share, on the
                     ex-date; several such columns are added up. Optional, but
                     total returns need it.
      symbol         or fund, ticker: for a file that holds several funds

    A row may have a distribution and no NAV, so distributions can come in a file of
    their own. Daily, weekly or monthly NAVs all load.

    Files may overlap: what is stored already is passed over. A file with any problem
    loads nothing, and a value that differs from the stored one is a problem unless
    --revise is given. A vendor's value is never changed.
    """
    import json

    from fafnir.ingest import funds

    try:
        prices = funds.parse_prices(file.read(), fund=fund)
        with Database(ctx.obj["config"].dsn) as database:
            result = funds.load_prices(
                database,
                prices,
                filename=_file_name(file),
                revise=revise,
                any_precision=any_precision,
                dry_run=dry_run,
            )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(result.as_dict(), sort_keys=True))
        return
    if dry_run:
        click.echo("Dry run: nothing written. The file would load as:")
    _echo_fund_prices(result)
    if result.ignored:
        click.echo(f"Columns not read: {', '.join(result.ignored)}")


@fund.command("mix")
@_fund_file
@_fund_of_file
@click.option(
    "--as-of",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="The date the shares are of, when the file has no as_of column.",
)
@click.option(
    "--source", help="Where the figures came from, when the file has no source column."
)
@click.option(
    "--published",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="The day the figures were published, if known.",
)
@click.option("--by", "loaded_by", help="Who  [default: the OS user]")
@click.option("--dry-run", is_flag=True, help="Check the file and write nothing.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def fund_mix(ctx, file, fund, as_of, source, published, loaded_by, dry_run, as_json):
    """Load a fund's splits by asset class, geography and sector (- for stdin).

    \b
      fafnir fund mix splits.csv
      fafnir fund mix splits.csv --fund ZZGRX --as-of 2026-12-31 \\
          --source "fact sheet"

    One line per label. The columns, in any order:

    \b
      symbol      the fund (or use --fund)
      as_of       the date the shares are of (or use --as-of)
      dimension   asset_class, region, country or sector
      label       US Equity, Europe, Japan, Technology ...
      percent     35 for 35%; or name the column weight and write 0.35
      source      where the figures came from (or use --source)
      published   the day they were published; optional

    Any fund or ETF may have splits, not only one loaded by hand. A sector is stored
    under fafnir's name (Financials is Financial Services) and a country under its
    two-letter code; other labels are kept as written. Shares may add up to less than
    100%, and nothing is scaled. Loading a date again with other figures corrects it,
    and the earlier ones are kept.
    """
    import json

    from fafnir.ingest import funds

    try:
        parsed = funds.parse_mix(
            file.read(), fund=fund, as_of=as_of.date() if as_of else None
        )
        with Database(ctx.obj["config"].dsn) as database:
            result = funds.load_mix(
                database,
                parsed,
                loaded_by=loaded_by or _os_user(),
                filename=_file_name(file),
                source=source,
                published=published.date() if published else None,
                dry_run=dry_run,
            )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(result.as_dict(), sort_keys=True))
        return
    if dry_run:
        click.echo("Dry run: nothing written. The file would load as:")
    _echo_table(
        ["FUND", "DIMENSION", "AS OF", "LABELS", "TOTAL %", "RESULT"],
        [
            [
                m.symbol,
                m.dimension,
                str(m.as_of_date),
                str(m.labels),
                _pct(m.total * 100),
                m.status,
            ]
            for m in result.mixes
        ],
        right={3, 4},
    )
    for m in result.mixes:
        if m.total < funds.MIX_FULL:
            click.echo(
                f"  {m.symbol} {m.dimension} {m.as_of_date}: "
                f"{_pct(100 - m.total * 100)}% of the fund is not in the file"
            )
        if m.unknown:
            click.echo(
                f"  {m.symbol} {m.dimension} {m.as_of_date}: not one of fafnir's "
                f"labels, kept as written: {_plus_more(m.unknown)}"
            )
    if result.ignored:
        click.echo(f"Columns not read: {', '.join(result.ignored)}")


@fund.command("delete-mix")
@click.argument("symbol")
@click.option(
    "--as-of",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    metavar="YYYY-MM-DD",
    help="The date of the splits to delete.",
)
@click.option(
    "--dimension",
    type=click.Choice(["asset_class", "region", "country", "sector"]),
    help="Only this split  [default: all of the date's]",
)
@click.pass_context
def fund_delete_mix(ctx, symbol, as_of, dimension):
    """Delete a fund's splits of one date, loaded under the wrong date or fund.

    Wrong figures need no delete: load the corrected file.
    """
    from fafnir.db import repository as repo

    day = as_of.date()
    with Database(ctx.obj["config"].dsn) as database:
        sid = _holdings_fund_id(database, symbol)
        gone = repo.delete_fund_mix(database, sid, day, dimension)
        database.commit()
    if not gone:
        raise click.ClickException(f"{symbol.upper()} has no such splits of {day}")
    click.echo(
        f"{symbol.upper()} (security {sid}): deleted the splits of {day} by "
        + ", ".join(sorted({r["dimension"] for r in gone}))
    )


@main.group()
def classification():
    """Point-in-time industry classification (ADR 0028)."""


@classification.command("show")
@click.argument("symbol")
@click.option("--json", "as_json", is_flag=True, help="The intervals as JSON.")
@click.pass_context
def classification_show(ctx, symbol, as_json):
    """Print one security's SIC intervals, and how each is known.

    \b
      fafnir classification show AAPL
      fafnir classification show sid:913054
    """
    import json

    from fafnir.db import repository as repo

    with Database(ctx.obj["config"].dsn) as database:
        if symbol.lower().startswith("sid:"):
            try:
                sid = int(symbol[4:])
            except ValueError:
                raise click.UsageError(f"not a security id: {symbol}") from None
        else:
            sid = repo.resolve_security_id(database, symbol.upper())
        if sid is None:
            raise click.ClickException(f"no security trades or traded as {symbol}")
        rows = repo.classification_intervals_for(database, sid)
    if as_json:
        click.echo(json.dumps({"security_id": sid, "intervals": rows}, default=str))
        return
    if not rows:
        click.echo(
            f"security {sid}: no classification history (no CIK, or no header "
            "landed for it: `fafnir ingest classification`)"
        )
        return
    _echo_table(
        ["SIC", "FROM", "TO", "KNOWN", "FILING", "RUN"],
        [
            [
                r["code"],
                str(r["valid_from"]),
                str(r["valid_to"] or "open"),
                r["knowledge_source"],
                r["source_ref"] or "-",
                str(r["ingestion_run_id"] or "-"),
            ]
            for r in rows
        ],
    )


@classification.group("map")
def classification_map():
    """The versioned map from SIC codes to industries."""


@classification_map.command("load")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option("--version", "map_version", required=True, help="e.g. ff49-v1.")
@click.option(
    "--format",
    "file_format",
    type=click.Choice(["french", "csv"]),
    default="french",
    show_default=True,
    help="french: Kenneth French's Siccodes49.txt. csv: code,ff49_code,ff49_name,"
    "model_industry (a grouped version from fu).",
)
@click.option(
    "--provenance",
    type=click.Choice(["published", "grouped", "draft"]),
    help="Default: published for --format french, grouped for csv.",
)
@click.option("--description", default="", help="A line saying what this version is.")
@click.option("--dry-run", is_flag=True, help="Parse and check; write nothing.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def classification_map_load(
    ctx, path, map_version, file_format, provenance, description, dry_run, as_json
):
    """Load a version of the SIC-to-industry map from a file.

    \b
      fafnir classification map load Siccodes49.txt --version ff49-v1 --dry-run
      fafnir classification map load Siccodes49.txt --version ff49-v1

    The published Fama-French 49 definitions come from Kenneth French's data
    library (the "Detail for 49 Industry Portfolios" page, Siccodes49.zip). Each
    SIC range is expanded to its codes; model_industry is the FF49 short name
    until fu supplies a grouped version. A version never changes: the same file
    again does nothing, another file under the same version is refused.
    """
    import json
    from pathlib import Path

    from fafnir.ingest import classification as cls

    content = Path(path).read_bytes()
    provenance = provenance or ("published" if file_format == "french" else "grouped")
    with Database(ctx.obj["config"].dsn) as database:
        try:
            result = cls.load_map(
                database,
                content=content,
                source_file=Path(path).name,
                map_version=map_version,
                file_format=file_format,
                provenance=provenance,
                description=description,
                dry_run=dry_run,
            )
        except (ValueError, UnicodeDecodeError) as exc:
            raise click.ClickException(f"{Path(path).name}: {exc}") from exc
        database.commit()
    if as_json:
        click.echo(json.dumps(result.as_dict(), sort_keys=True))
        return
    if result.already_loaded:
        click.echo(f"{map_version} is already loaded from this file; nothing to do.")
        return
    click.echo(
        ("Dry run: nothing written. " if dry_run else "Loaded. ")
        + f"{map_version} ({result.provenance}): {result.codes} SIC codes in "
        f"{result.industries} industries; sha256 {result.source_sha256[:12]}"
    )


# ---------------------------------------------------------------------------
# indicators group (ADR 0031, migration 0057)
# ---------------------------------------------------------------------------
# _INDICATOR_FORMAT is defined above, before `ingest indicators`.


def _indicator_writer_options(func):
    """The options every writing ``indicators`` command shares."""
    for option in reversed(
        [
            click.option(
                "--dry-run", is_flag=True, help="Say what would change; write nothing."
            ),
            click.option(
                "--yes",
                is_flag=True,
                help="Apply without asking (required off a terminal).",
            ),
            click.option(
                "--reason", help="Why: recorded on every event. Required to write."
            ),
            click.option(
                "--by", "actor", help="Who is making the change (default: your login)."
            ),
            click.option(
                "--authorised-by",
                "authorisation",
                help="For an agent's change: the owner's authorisation, as stated.",
            ),
            _INDICATOR_FORMAT,
        ]
    ):
        func = option(func)
    return func


def _indicator_gate(dry_run: bool, yes: bool, reason: Optional[str]) -> None:
    """Off a terminal, a writing command needs --yes or --dry-run (ADR 0031 §2):
    nothing may stop on a prompt nobody can answer. A write needs a reason."""
    import sys

    if not dry_run and not yes and not sys.stdin.isatty():
        raise click.UsageError(
            "Not on a terminal: give --dry-run to see the plan, or --yes to apply it."
        )
    if not dry_run and not (reason and reason.strip()):
        raise click.UsageError("--reason is required to write: it is on every event.")


def _indicator_inventory(path: Optional[str]):
    from pathlib import Path

    from fafnir.indicators import inventory as inv

    try:
        target = Path(path) if path else inv.find_inventory()
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        return target, inv.load(target)
    except FileNotFoundError as exc:
        raise click.ClickException(f"{target}: not found") from exc
    except inv.InventoryRefused as exc:
        raise click.ClickException(
            f"{target.name} is refused:\n" + "\n".join(f"  {p}" for p in exc.problems)
        ) from exc


def _indicator_report(
    fmt: str, payload: dict, plan, edit: Optional[str] = None
) -> None:
    """Print a plan (and the inventory edit a single change needs)."""
    import json

    if fmt == "json":
        click.echo(
            json.dumps(
                {**payload, **plan.summary(), "inventory_edit": edit},
                indent=2,
                sort_keys=True,
            )
        )
        return
    head = payload.get("headline")
    if head:
        click.echo(head)
    if plan.changes:
        _echo_table(
            ["CODE", "ACTION", "WHAT"],
            [[c.code, c.action, _indicator_what(c)] for c in plan.changes],
        )
    for refusal in plan.refusals:
        click.echo(f"REFUSED {refusal.code}: " + "; ".join(refusal.reasons))
    if plan.not_in_file:
        click.echo(
            "Registered but not in the inventory (a series leaves only by purge; "
            "retire it with retired_from instead): " + ", ".join(plan.not_in_file)
        )
    for note in plan.notes:
        click.echo(f"Note: {note}")
    counts = plan.summary()["counts"]
    click.echo(
        f"{counts['changes']} change(s), {counts['refused']} refused, "
        f"{counts['unchanged']} unchanged, {counts['not_in_file']} not in the file."
    )
    if edit:
        click.echo("")
        click.echo(edit)


def _indicator_what(change) -> str:
    if change.action == "update":
        return ", ".join(sorted(change.fields))
    if change.action in ("retire", "reactivate"):
        return "from " + change.lifecycle[0]["effective_from"]
    if change.action == "reclassify":
        return "; ".join(
            f"{r['basis']} {r['panel'] or r['method']} from {r['effective_from']}"
            for r in change.classifications
        )
    return f"{change.fields.get('tier')} {change.fields.get('source')}"


def _indicator_apply(ctx, *, dry_run, yes, fmt, payload, edit=None, **event):
    """Lock, plan, confirm, write, commit, and only then print (the commit comes
    before the first line of output: test_cli_commit_before_output)."""
    from fafnir.db import repository as repo

    plan_of = payload.pop("_plan")
    with Database(ctx.obj["config"].dsn) as database:
        repo.lock_indicator_registry(database)
        plan = plan_of(repo.indicator_registry_state(database))
        events: list = []
        apply = not dry_run and bool(plan.changes)
        if apply and not yes:
            _indicator_report("table", {"headline": "The plan:"}, plan)
            click.confirm("Apply these changes?", abort=True, err=True)
        if apply:
            events = repo.apply_indicator_changes(database, plan.changes, **event)
            database.commit()
        else:
            database.rollback()
    payload.update(dry_run=dry_run, applied=apply, event_ids=events)
    payload["headline"] = (
        "Dry run: nothing written."
        if dry_run
        else (f"Applied {len(events)} change(s)." if apply else "Nothing to apply.")
    )
    if callable(edit):
        edit = edit(plan)
    _indicator_report(fmt, payload, plan, edit)
    if plan.drift:
        ctx.exit(1)


@main.group()
def indicators():
    """The economic indicator registry (ADR 0031): sync it from the inventory.

    \b
    doc/indicators/inventory.toml is the desired state; `sync` applies it. The
    single changes (add, retire, reclassify) are for an operator in a hurry and
    print the inventory edit that must follow. `purge` is the operator's alone.
    """


@indicators.command("sync")
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@click.option(
    "--pr",
    "pull_request",
    type=click.IntRange(min=1),
    help="The pull request that reviewed the file. Required to write.",
)
@_indicator_writer_options
@click.pass_context
def indicators_sync(
    ctx, path, pull_request, dry_run, yes, reason, actor, authorisation, fmt
):
    """Make the registry match the inventory, one event per change.

    \b
      fafnir indicators sync --dry-run
      fafnir indicators sync --yes --pr 412 --reason "add the extended tier"

    Adds new series, updates fields, retires, reactivates and reclassifies as the
    file says, and records the file's git commit on every event. A series that
    would be active without a lag rule and bounds, that changes an identity field,
    or whose dated change is not after the record it follows, is refused whole;
    the rest is applied. Nothing is deleted: a registered series missing from the
    file is reported. Running it twice changes nothing the second time.

    Exits 0 when the registry matches the file afterwards, 1 when anything was
    refused or is registered but missing from the file.
    """
    from fafnir.indicators import registry as reg

    _indicator_gate(dry_run, yes, reason)
    if not dry_run and pull_request is None:
        raise click.UsageError(
            "--pr is required to write: the file is applied from a reviewed pull request."
        )
    target, inventory = _indicator_inventory(path)
    commit = reg.inventory_commit(target)
    if not dry_run and (commit.commit is None or commit.dirty):
        raise click.ClickException(
            f"{target} has uncommitted changes or is not committed "
            f"({commit.problem or 'git status shows it modified'}): a sync records the "
            "file's commit on every event, so it applies only a committed file."
        )
    _indicator_apply(
        ctx,
        dry_run=dry_run,
        yes=yes,
        fmt=fmt,
        payload={
            "command": "sync",
            "inventory": str(target),
            "inventory_commit": commit.commit,
            "inventory_dirty": commit.dirty,
            "_plan": lambda state: reg.plan_sync(inventory, state),
        },
        actor=actor or _os_user(),
        command="sync",
        reason=reason,
        authorisation=authorisation,
        pull_request=pull_request,
        inventory_commit=commit.commit,
    )


@indicators.command("add")
@click.argument("code")
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="The file holding the new entry. Default: the repository's.",
)
@click.option(
    "--pr",
    "pull_request",
    type=click.IntRange(min=1),
    help="The pull request, if one is open.",
)
@_indicator_writer_options
@click.pass_context
def indicators_add(
    ctx, code, path, pull_request, dry_run, yes, reason, actor, authorisation, fmt
):
    """Register one series ahead of its pull request.

    \b
      fafnir indicators add T10Y2Y --inventory ~/inventory.toml --dry-run

    Reads CODE's entry from the inventory given (a working copy holding the new
    entry), applies the same rules as sync to it alone, and prints the entry the
    repository's inventory must then hold. The event records no commit.
    """
    from fafnir.indicators import registry as reg

    _indicator_gate(dry_run, yes, reason)
    target, inventory = _indicator_inventory(path)
    if code not in inventory.series:
        raise click.ClickException(f"{code} is not in {target}")

    def plan_of(state):
        if code in state.series:
            plan = reg.Plan()
            plan.refusals.append(
                reg.Refusal(code, ("already registered: change it with sync",))
            )
            return plan
        return reg.plan_sync(inventory, state, only=[code])

    _indicator_apply(
        ctx,
        dry_run=dry_run,
        yes=yes,
        fmt=fmt,
        payload={"command": "add", "inventory": str(target), "_plan": plan_of},
        edit=reg.add_edit(target, code),
        actor=actor or _os_user(),
        command="add",
        reason=reason,
        authorisation=authorisation,
        pull_request=pull_request,
    )


@indicators.command("retire")
@click.argument("code")
@click.option(
    "--from",
    "effective_from",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The first date the series is retired.",
)
@click.option(
    "--pr",
    "pull_request",
    type=click.IntRange(min=1),
    help="The pull request, if one is open.",
)
@_indicator_writer_options
@click.pass_context
def indicators_retire(
    ctx,
    code,
    effective_from,
    pull_request,
    dry_run,
    yes,
    reason,
    actor,
    authorisation,
    fmt,
):
    """Retire one series from a date: loading stops, history stays.

    \b
      fafnir indicators retire HOUST --from 2027-01-01 --reason "..." --yes

    Prints the inventory edit (retired_from) the file then needs.
    """
    from fafnir.indicators import registry as reg

    _indicator_gate(dry_run, yes, reason)
    when = effective_from.date().isoformat()
    holder: dict = {}

    def plan_of(state):
        plan, holder["edit"] = reg.plan_retire(state, code, when)
        return plan

    _indicator_apply(
        ctx,
        dry_run=dry_run,
        yes=yes,
        fmt=fmt,
        payload={"command": "retire", "_plan": plan_of},
        edit=lambda plan: holder.get("edit") if plan.changes else None,
        actor=actor or _os_user(),
        command="retire",
        reason=reason,
        authorisation=authorisation,
        pull_request=pull_request,
    )


@indicators.command("reclassify")
@click.argument("code")
@click.option(
    "--panel",
    required=True,
    type=click.Choice(["leading", "coincident", "lagging", "none", "label"]),
)
@click.option(
    "--from",
    "effective_from",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The first date the new classification holds.",
)
@click.option(
    "--canonical",
    help="The record's source (CB LEI, a paper). Default: the current record's.",
)
@click.option(
    "--pr",
    "pull_request",
    type=click.IntRange(min=1),
    help="The pull request, if one is open.",
)
@_indicator_writer_options
@click.pass_context
def indicators_reclassify(
    ctx,
    code,
    panel,
    effective_from,
    canonical,
    pull_request,
    dry_run,
    yes,
    reason,
    actor,
    authorisation,
    fmt,
):
    """Move one series to a panel from a date: a new canonical record.

    \b
      fafnir indicators reclassify PERMIT --panel coincident --from 2027-01-01 \\
          --reason "..." --yes

    The record before the date is kept, so a panel as of an earlier date is
    unchanged. Prints the inventory edit the file then needs.
    """
    from fafnir.indicators import registry as reg

    _indicator_gate(dry_run, yes, reason)
    when = effective_from.date().isoformat()
    holder: dict = {}

    def plan_of(state):
        plan, holder["edit"] = reg.plan_reclassify(state, code, panel, when, canonical)
        return plan

    _indicator_apply(
        ctx,
        dry_run=dry_run,
        yes=yes,
        fmt=fmt,
        payload={"command": "reclassify", "_plan": plan_of},
        edit=lambda plan: holder.get("edit") if plan.changes else None,
        actor=actor or _os_user(),
        command="reclassify",
        reason=reason,
        authorisation=authorisation,
        pull_request=pull_request,
    )


@indicators.command("status")
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_status(ctx, path, fmt):
    """The registry, and how far it is from the inventory. Writes nothing.

    \b
      fafnir indicators status
      fafnir indicators status --format json

    Lists every registered series with its state, panel of use and vintages, and
    what `sync` would do. Exits 0 whether or not the two differ; `in_sync` (json)
    and the last line (table) say which.
    """
    import json

    from fafnir.db import repository as repo
    from fafnir.indicators import registry as reg

    target, inventory = _indicator_inventory(path)
    commit = reg.inventory_commit(target)
    with Database(ctx.obj["config"].dsn) as database:
        rows = repo.indicator_registry_rows(database)
        plan = reg.plan_sync(inventory, repo.indicator_registry_state(database))
        database.rollback()
    in_sync = not (plan.changes or plan.drift)
    if fmt == "json":
        click.echo(
            json.dumps(
                {
                    "command": "status",
                    "inventory": str(target),
                    "inventory_commit": commit.commit,
                    "inventory_dirty": commit.dirty,
                    "in_sync": in_sync,
                    "registry": [reg.jsonable(dict(r)) for r in rows],
                    **plan.summary(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return
    if rows:
        _echo_table(
            [
                "CODE",
                "TIER",
                "SOURCE",
                "FREQ",
                "STATE",
                "FROM",
                "PANEL",
                "VINTAGES",
                "LAST LOAD",
            ],
            [
                [
                    r["code"],
                    r["tier"],
                    r["source"],
                    r["frequency"],
                    r["state"],
                    r["state_from"],
                    r["panel"] or "-",
                    str(r["vintages"]),
                    (
                        r["last_loaded_at"].isoformat(timespec="seconds")
                        if r["last_loaded_at"]
                        else "-"
                    ),
                ]
                for r in rows
            ],
            right=(7,),
        )
    else:
        click.echo("The registry is empty.")
    click.echo("")
    _indicator_report(
        "table", {"headline": "What `fafnir indicators sync` would do:"}, plan
    )
    click.echo(
        "In sync with the inventory."
        if in_sync
        else f"Not in sync with {target.name} ({commit.commit or 'uncommitted'})."
    )


@indicators.command("report")
@click.option(
    "--night",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The load date (US Eastern) to report on. Default: the latest nightly "
    "indicator load.",
)
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_report(ctx, night, path, fmt):
    """The nightly report's indicators section. Read-only; writes nothing.

    \b
      fafnir indicators report
      fafnir indicators report --night 2026-12-08 --format json

    The night's load (the series loaded, failed or skipped, and their new
    vintages), the releases the calendar expected that night and whether each
    brought one, quarantined values, registry drift, the open indicator_* flags,
    and dorq's shadow run beside the SQL checks (ADR 0035 §3-§4). Lines starting
    "!!" are problems. Exits 0 whatever it finds; scripts/collect_facts.sh puts it
    in the morning email (doc/nightly_report.md).
    """
    import json

    from fafnir.db import repository as repo
    from fafnir.dq import checks
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_indicators
    from fafnir.indicators import registry as reg
    from fafnir.indicators import report

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        if not checks.indicator_tables_exist(database):
            raise click.ClickException(
                "no indicator tables: migration 0057 is not applied"
            )
        registry = None
        try:
            _, inventory = _indicator_inventory(path)
        except click.ClickException as exc:
            # The report still runs; it says the comparison was not made.
            click.echo(f"!! the inventory was not read: {exc.message}", err=True)
        else:
            plan = reg.plan_sync(inventory, repo.indicator_registry_state(database))
            registry = {
                "in_sync": not (plan.changes or plan.drift),
                "changes": len(plan.changes),
            }
        shadow = dorq_indicators.newest_shadow(dorq_engine.settings_from(cfg))
        section = report.build(
            database,
            shadow_file=shadow,
            night=night.date() if night else None,
            registry=registry,
        )
        database.rollback()
    if fmt == "json":
        click.echo(json.dumps(report.jsonable(section), indent=2, sort_keys=True))
        return
    for line in report.render(section):
        click.echo(line)


@indicators.command("pilot-review")
@click.option(
    "--series",
    "series",
    help="These series, comma-separated (default: the pilot six, "
    "PAYEMS,GDPC1,ICSA,INDPRO,UMCSENT,T10Y3M).",
)
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="For vintages_measured. Default: the repository's "
    "doc/indicators/inventory.toml.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["table", "json", "markdown"]),
    default="table",
    show_default=True,
    help="json: one object on stdout; markdown: the gate's evidence, to paste "
    "into the issue.",
)
@click.pass_context
def indicators_pilot_review(ctx, series, path, fmt):
    """The pilot review's evidence (EI-8, #343). Read-only; writes nothing.

    \b
      fafnir indicators pilot-review
      fafnir indicators pilot-review --series PAYEMS,GDPC1 --format json
      fafnir indicators pilot-review --format markdown > pilot-review.md

    Per series and in total: the registry (lifecycle, lag rule, bounds); the
    realtime periods stored against ALFRED's vintage dates in the latest landed
    full-vintage document; rows and bytes in the vintage and landing tables, and
    their linear scale-up to the core tier's 27 series (an estimate); each
    backfill run's wall time; the open indicator_* flags and dorq's shadow
    beside them; and three as-of reads per series, chosen by a fixed rule, with
    the ALFRED page to check each by hand. It fetches nothing. One read-only
    transaction, rolled back. Lines starting "!!" are problems; it exits 0
    whatever it finds.
    """
    import json
    from pathlib import Path

    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_indicators
    from fafnir.indicators import inventory as inv
    from fafnir.indicators import pilot

    cfg = ctx.obj["config"]
    codes = _split_symbols(series) or list(pilot.PILOT_SERIES)
    measured = None
    try:
        target = Path(path) if path else inv.find_inventory()
        measured = {
            str(e.get("code")): e.get("vintages_measured")
            for e in inv.read_toml(target).get("series") or []
            if isinstance(e, dict)
        }
    except (OSError, inv.InventoryRefused) as exc:
        # The review still runs; it says what it could not set beside ALFRED's.
        click.echo(f"!! the inventory was not read: {exc}", err=True)
    with Database(cfg.dsn) as database:
        database.execute("SET TRANSACTION READ ONLY")
        missing = pilot.tables_ready(database)
        if missing:
            database.rollback()
            raise click.ClickException(missing)
        shadow = dorq_indicators.newest_shadow(dorq_engine.settings_from(cfg))
        section = pilot.build(database, codes, measured=measured, shadow_file=shadow)
        database.rollback()
    if fmt == "json":
        click.echo(json.dumps(pilot.jsonable(section), indent=2, sort_keys=True))
        return
    lines = (
        pilot.render_markdown(section) if fmt == "markdown" else pilot.render(section)
    )
    for line in lines:
        click.echo(line)


@indicators.command("purge")
@click.argument("code")
@click.option(
    "--confirm",
    "confirm_code",
    required=True,
    help="CODE again: a purge cannot be undone.",
)
@click.option("--reason", help="Why: recorded on the purge event. Required to write.")
@click.option(
    "--backup-dir",
    type=click.Path(file_okay=False),
    help="Where the logical dumps are (default: $FAFNIR_BACKUP_DIR or /var/backups/fafnir).",
)
@click.option("--by", "actor", help="Who is purging (default: your login).")
@click.option(
    "--dry-run", is_flag=True, help="Say what would be deleted; delete nothing."
)
@click.option(
    "--yes", is_flag=True, help="Purge without asking (required off a terminal)."
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_purge(
    ctx, code, confirm_code, reason, backup_dir, actor, dry_run, yes, fmt
):
    """Delete a retired series and everything stored for it. The operator's alone.

    \b
      fafnir indicators purge HOUST --confirm HOUST --dry-run
      fafnir indicators purge HOUST --confirm HOUST --reason "..." --yes

    Refuses unless the series is retired, no other series takes it as an input,
    and a logical dump of this database taken after the series' last write is in
    the backup directory (a fafnir_*.dump file that pg_restore -l reads, naming
    this database, created after the last write and holding the indicator
    tables' data: scripts/backup_dump.sh writes one). Deletes its vintages, landed
    documents, lifecycle and classification records and registry row; the events
    stay, with a purge event. Never offered to an agent: no MCP tool reaches it,
    and only fafnir_ingest may call core.fn_indicator_purge.
    """
    import json
    import os
    from pathlib import Path

    import psycopg

    from fafnir.db import repository as repo
    from fafnir.indicators import registry as reg

    if confirm_code != code:
        raise click.UsageError(f"--confirm must repeat the code: {code}")
    _indicator_gate(dry_run, yes, reason)
    directory = Path(
        backup_dir or os.environ.get("FAFNIR_BACKUP_DIR") or "/var/backups/fafnir"
    )
    with Database(ctx.obj["config"].dsn) as database:
        repo.lock_indicator_registry(database)
        stored = repo.indicator_registry_state(database).series.get(code)
        if stored is None:
            raise click.ClickException(f"{code} is not registered")
        refusals = []
        if stored.state != "retired":
            refusals.append(f"{code} is {stored.state}, not retired: retire it first")
        last = repo.indicator_last_write(database, code)
        if last is None:
            raise click.ClickException(
                f"{code} has no recorded write to date a dump against"
            )
        dbname = database.fetchval("SELECT current_database()")
        dump, passed = reg.find_dump(directory, dbname, last)
        if dump is None:
            refusals.append(
                f"no logical dump of {dbname} taken after the last write "
                f"({last.isoformat()}) is in {directory}; take one "
                "(scripts/backup_dump.sh) and run this again"
            )
        counts = repo.indicator_purge_counts(database, code)
        deleted = None
        if not refusals and not dry_run:
            if not yes:
                click.confirm(
                    f"Purge {code} and delete {counts}?", abort=True, err=True
                )
            try:
                deleted = repo.purge_indicator(
                    database, code, actor=actor or _os_user(), reason=reason
                )
            except psycopg.errors.RestrictViolation as exc:
                raise click.ClickException(str(exc).splitlines()[0]) from exc
            database.commit()
        else:
            database.rollback()
    result = {
        "command": "purge",
        "code": code,
        "dry_run": dry_run,
        "purged": deleted is not None,
        "would_delete": counts,
        "deleted": deleted,
        "dump": (
            None
            if dump is None
            else {"path": dump.path, "created_at": dump.created_at.isoformat()}
        ),
        "dumps_passed_over": [{"file": f, "reason": r} for f, r in passed],
        "refusals": refusals,
    }
    if fmt == "json":
        click.echo(json.dumps(result, indent=2, sort_keys=True))
    else:
        if dump is not None:
            click.echo(f"Dump: {dump.path} (created {dump.created_at.isoformat()})")
        for name, why in passed:
            click.echo(f"Passed over {name}: {why}")
        for refusal in refusals:
            click.echo(f"REFUSED: {refusal}")
        click.echo(
            (
                "Purged"
                if deleted
                else "Would delete" if not refusals else "Nothing deleted. It holds"
            )
            + ": "
            + ", ".join(f"{t} {n}" for t, n in (deleted or counts).items())
        )
    if refusals:
        ctx.exit(1)


@indicators.command("nber-sync")
@click.option(
    "--file",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/nber_turns.toml.",
)
@click.option(
    "--pr",
    "pull_request",
    type=click.IntRange(min=1),
    help="The pull request that reviewed the file. Required to write.",
)
@_indicator_writer_options
@click.pass_context
def indicators_nber_sync(
    ctx, path, pull_request, dry_run, yes, reason, actor, authorisation, fmt
):
    """Load NBER's turn announcement dates from the reviewed file (#383).

    \b
      fafnir indicators nber-sync --dry-run
      fafnir indicators nber-sync --yes --pr 412 --reason "NBER's dates, read"

    Adds each turn in doc/indicators/nber_turns.toml that core.nber_turn_announcement
    lacks, with one core.nber_turn_event per turn and the file's git commit. A
    loaded turn is never edited: a file that changes one is refused for that turn.
    A loaded turn missing from the file is reported. Running it twice adds nothing
    the second time. Each turn's basis is announced (a dated committee
    announcement) or stated (a turn before 1980, known from 1980-06-03; migration
    0060). The recession labels read as of a date use these turns (migration 0058).

    Exits 0 when the table matches the file afterwards, 1 when anything was refused
    or is loaded but missing from the file.
    """
    import json
    from pathlib import Path

    from fafnir.db import repository as repo
    from fafnir.indicators import nber
    from fafnir.indicators import registry as reg

    _indicator_gate(dry_run, yes, reason)
    if not dry_run and pull_request is None:
        raise click.UsageError(
            "--pr is required to write: the file is loaded from a reviewed pull request."
        )
    try:
        target = Path(path) if path else nber.find_turns_file()
        turns = nber.load(target)
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    except nber.TurnsRefused as exc:
        raise click.ClickException(
            f"{target.name} is refused:\n" + "\n".join(f"  {p}" for p in exc.problems)
        ) from exc
    commit = reg.inventory_commit(target)
    if not dry_run and (commit.commit is None or commit.dirty):
        raise click.ClickException(
            f"{target} has uncommitted changes or is not committed "
            f"({commit.problem or 'git status shows it modified'}): every row records "
            "the file's commit, so only a committed file is loaded."
        )
    with Database(ctx.obj["config"].dsn) as database:
        repo.lock_nber_turns(database)
        plan = nber.plan(turns, repo.nber_turn_state(database))
        events: list = []
        apply = not dry_run and bool(plan.add)
        if apply and not yes:
            for turn in plan.add:
                click.echo(
                    f"add {turn.label()} known from {turn.announced_on} "
                    f"({turn.basis})",
                    err=True,
                )
            click.confirm("Load these turns?", abort=True, err=True)
        if apply:
            events = repo.apply_nber_turns(
                database,
                plan.add,
                actor=actor or _os_user(),
                reason=reason,
                source_commit=commit.commit,
                pull_request=pull_request,
                authorisation=authorisation,
            )
            database.commit()
        else:
            database.rollback()
    headline = (
        "Dry run: nothing written."
        if dry_run
        else (f"Loaded {len(events)} turn(s)." if apply else "Nothing to load.")
    )
    if fmt == "json":
        click.echo(
            json.dumps(
                {
                    "command": "nber-sync",
                    "file": str(target),
                    "source_commit": commit.commit,
                    "file_dirty": commit.dirty,
                    "dry_run": dry_run,
                    "applied": apply,
                    "event_ids": events,
                    "headline": headline,
                    **plan.summary(),
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        click.echo(headline)
        if plan.add:
            _echo_table(
                ["TURN", "MONTH", "KNOWN FROM", "BASIS", "SOURCE"],
                [
                    [
                        t.turn_type,
                        f"{t.turn_month:%Y-%m}",
                        str(t.announced_on),
                        t.basis,
                        t.source_ref,
                    ]
                    for t in plan.add
                ],
            )
        for turn, why in plan.refused:
            click.echo(f"REFUSED {turn.label()}: {why}")
        if plan.not_in_file:
            click.echo(
                "Loaded but not in the file (a loaded turn is never removed): "
                + ", ".join(t.label() for t in plan.not_in_file)
            )
        summary = plan.summary()
        counts, by_basis = summary["counts"], summary["add_by_basis"]
        click.echo(
            f"{counts['add']} to add ({by_basis['announced']} announced, "
            f"{by_basis['stated']} stated), {counts['refused']} refused, "
            f"{counts['unchanged']} unchanged, {counts['not_in_file']} not in the file."
        )
    if plan.drift:
        ctx.exit(1)


@indicators.command("backfill")
@click.option("--series", "series", help="These registered series, comma-separated.")
@click.option(
    "--tier",
    type=click.Choice(["core", "extended"]),
    help="Every active series of this tier.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Ask dismal, check and plan; write nothing at all, not even a run row.",
)
@click.option(
    "--pause",
    type=click.FloatRange(min=0),
    help="Seconds between dismal commands (default 1.0; FRED allows 120 requests "
    "a minute).",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_backfill(ctx, series, tier, dry_run, pause, fmt):
    """Load series from the start of their history. The operator's (ADR 0035 §2).

    \b
      fafnir indicators backfill --series PAYEMS,GDPC1 --dry-run
      fafnir indicators backfill --series PAYEMS,GDPC1,ICSA,INDPRO,UMCSENT
      fafnir indicators backfill --tier core

    The same loader as `fafnir ingest indicators`, one series at a time, paced,
    and reading each FRED series' release as well. Restartable by series: a
    series already loaded continues from its watermark, so a backfill stopped
    midway and run again ends with the rows an uninterrupted one writes. The
    operator runs every production backfill; the pilot comes first (EI-8).
    """
    if bool(series) == bool(tier):
        raise click.UsageError("Give --series or --tier (one of them).")
    _run_indicator_load(
        ctx,
        series=series,
        tier=tier,
        backfill=True,
        dry_run=dry_run,
        pause=pause,
        fmt=fmt,
    )


@indicators.command("measure-lags")
@click.option("--series", "series", help="Inventory series, comma-separated.")
@click.option(
    "--tier",
    type=click.Choice(["core", "extended"]),
    help="Every FRED series of this tier in the inventory.",
)
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@click.option(
    "--document",
    "documents",
    multiple=True,
    metavar="CODE=PATH",
    help="Measure CODE from a saved `dismal fred data ID --vintages all --format "
    "json` document instead of running dismal for it. Repeatable.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Run dismal for nothing: only --document files are measured, without "
    "FRED's units, seasonal adjustment or release.",
)
@click.option(
    "--pause",
    type=click.FloatRange(min=0),
    default=1.0,
    show_default=True,
    help="Seconds between dismal commands.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_measure_lags(ctx, series, tier, path, documents, offline, pause, fmt):
    """Propose lag rules and bounds from ALFRED's vintages. Writes nothing.

    \b
      fafnir indicators measure-lags --series PAYEMS,GDPC1
      fafnir indicators measure-lags --tier core --format json > proposals.json
      fafnir indicators measure-lags --series PAYEMS --document PAYEMS=payems.json --offline

    For each FRED series of the inventory named: every vintage (dismal fred
    data ID --vintages all), FRED's description and its release. Prints the
    inventory lines to add, each with its evidence: lag_rule_days (the longest
    first-release lag since ALFRED's first vintage, plus 7 days, rounded up to a
    week: ADR 0032 §2), bounds (every value ever published, widened by half its
    range), release_id, units and seasonal_adjustment as FRED states them. It
    never writes the inventory or the database, and proposes nothing it could
    not measure. The owner reviews the edit in a pull request; then `sync`.

    Exits 0 when every series got a lag rule and bounds, 1 otherwise.
    """
    import json
    from pathlib import Path

    from fafnir.indicators import contracts, lags
    from fafnir.ingest.indicators import Pacer
    from fafnir.sources import dismal
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.fred import FredClient, parse_series_release, parse_vintages

    if bool(series) == bool(tier):
        raise click.UsageError("Give --series or --tier (one of them).")
    target, inventory = _indicator_inventory(path)
    files = {}
    for item in documents:
        code, sep, where = item.partition("=")
        if not sep or not code.strip() or not where.strip():
            raise click.UsageError(f"--document {item!r} is not CODE=PATH")
        files[code.strip().upper()] = Path(where.strip())
    if series:
        codes = _split_symbols(series)
        unknown = [c for c in codes if c not in inventory.series]
        if unknown:
            raise click.ClickException(f"not in {target.name}: {', '.join(unknown)}")
    else:
        codes = [c for c, e in inventory.series.items() if e.tier == tier]
    stray = sorted(set(files) - set(codes))
    if stray:
        raise click.UsageError(
            f"--document for a series not measured: {', '.join(stray)}"
        )
    client = FredClient(ctx.obj["config"].dismal_path)
    pacer = Pacer(pause)
    results, failed = [], False
    for code in codes:
        entry = inventory.series[code]
        if entry.source != "fred":
            results.append(
                {
                    "code": code,
                    "source": entry.source,
                    "refusals": [
                        (
                            "measure-lags reads ALFRED's vintages: a "
                            f"{entry.source} series has none to measure. Set its lag rule "
                            "and bounds by hand"
                            if entry.source != "derived"
                            else "derived: its availability is its inputs', so it needs no "
                            "lag rule; its bounds are set by hand"
                        )
                    ],
                    "edit": None,
                }
            )
            failed = failed or entry.source != "derived"
            continue
        try:
            if code in files:
                document = dismal.read_document(
                    files[code].read_text(encoding="utf-8"), dismal.FRED_VINTAGES
                )
            elif offline:
                raise SourceError("--offline, and no --document for it")
            else:
                pacer()
                document = client.vintages(entry.source_code)
            contracts.validate_document(document)
            info = releases = None
            if not offline:
                pacer()
                info = client.series_info(entry.source_code)
                pacer()
                release_doc = client.series_release(entry.source_code)
                contracts.validate_document(release_doc)
                releases = parse_series_release(release_doc.payload, entry.source_code)
            m = lags.measure(
                code,
                entry.frequency,
                parse_vintages(document.payload, entry.source_code),
                info=info,
                releases=releases,
            )
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except (SourceError, OSError, ValueError) as exc:
            results.append(
                {"code": code, "source": "fred", "refusals": [str(exc)], "edit": None}
            )
            failed = True
            continue
        failed = failed or m.lag_rule_days is None or m.bounds is None
        results.append(
            {**m.as_dict(), "source": "fred", "edit": lags.inventory_edit(m)}
        )
    if fmt == "json":
        click.echo(
            json.dumps(
                {
                    "command": "measure-lags",
                    "inventory": str(target),
                    "writes": "nothing",
                    "series": results,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        click.echo(
            f"Proposals for {target.name} (nothing written; review, edit the file, "
            "then sync):"
        )
        for one in results:
            click.echo("")
            if one["edit"]:
                click.echo(one["edit"])
            else:
                click.echo(
                    f"# {one['code']}: NOT PROPOSED: " + "; ".join(one["refusals"])
                )
    if failed:
        ctx.exit(1)


@indicators.command("calendar")
@click.option(
    "--start",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The first date, inclusive.",
)
@click.option(
    "--end",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="The last date, inclusive.",
)
@click.option(
    "--release",
    "releases",
    help="Only these FRED release ids, comma-separated (default: every release "
    "the registry knows).",
)
@click.option("--dry-run", is_flag=True, help="Ask dismal and report; write nothing.")
@_INDICATOR_FORMAT
@click.pass_context
def indicators_calendar(ctx, start, end, releases, dry_run, fmt):
    """Load the release calendar for an explicit range (dismal's release dates).

    \b
      fafnir indicators calendar --start 1990-01-01 --end 2026-12-31 --dry-run
      fafnir indicators calendar --start 2026-01-01 --end 2026-12-31 --release 50

    Every FRED release a registered series names, or those given: each release's
    dates in the range, landed and parsed from landing into
    core.indicator_release_date. A date already held stays as it is (its kind
    included); nothing is deleted. Both dates are required: nothing is counted
    from today. Exits 1 if any release failed.
    """
    import json

    from fafnir.ingest import indicators as loader
    from fafnir.sources.base import SourceError, TransientSourceError
    from fafnir.sources.fred import FredClient

    cfg = ctx.obj["config"]
    wanted = [r.strip() for r in (releases or "").split(",") if r.strip()]
    with Database(cfg.dsn) as database:
        try:
            result = loader.load_release_calendar(
                database,
                FredClient(cfg.dismal_path),
                start=start.date(),
                end=end.date(),
                releases=wanted,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        except TransientSourceError as exc:
            raise VendorUnavailable(str(exc)) from exc
        except SourceError as exc:
            raise click.ClickException(str(exc)) from exc
    if fmt == "json":
        click.echo(json.dumps(result.as_dict(), default=str, indent=2, sort_keys=True))
    else:
        head = "Dry run: nothing written." if dry_run else f"Run {result.run_id}."
        click.echo(f"{head} Release dates {result.start} .. {result.end}.")
        if not result.releases:
            click.echo("No release to read: no registered series names one.")
        else:
            _echo_table(
                ["RELEASE", "NAME", "DATES", "NEW", "FIRST", "LAST", "NOTE"],
                [
                    [
                        r.release,
                        r.name or "-",
                        str(r.dates),
                        str(r.new),
                        str(r.first or "-"),
                        str(r.last or "-"),
                        "FAILED: " + r.error if r.error else "",
                    ]
                    for r in result.releases
                ],
                right=(2, 3),
            )
    if result.failed:
        if all(r.transient for r in result.failed):
            raise VendorUnavailable(
                f"FRED could not be reached for {len(result.failed)} releases"
            )
        ctx.exit(1)


@indicators.command("replay")
@click.option(
    "--series",
    "series",
    help="These series, comma-separated (default: every fetched series registered).",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_replay(ctx, series, fmt):
    """Rebuild vintages from landed documents alone and compare. Writes nothing.

    \b
      fafnir indicators replay --series PAYEMS
      fafnir indicators replay --format json

    Re-parses each series' landed dismal documents, in landing order, with the
    loader's own rules and each load's date, and compares the rows with
    core.indicator_vintage: the evidence that the warehouse can be rebuilt from
    landing without a vendor call (EI-R4). Exits 0 when every series matches.
    """
    import json

    from fafnir.db import repository as repo
    from fafnir.ingest import indicators as loader

    with Database(ctx.obj["config"].dsn) as database:
        codes = _split_symbols(series) or [
            r["code"]
            for r in repo.indicator_load_targets(database, dt.date.max)
            if r["source"] in loader.FETCHED_SOURCES
        ]
        results = [loader.replay_series(database, code) for code in codes]
        database.rollback()
    if fmt == "json":
        click.echo(
            json.dumps(
                {"command": "replay", "series": [r.as_dict() for r in results]},
                default=str,
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for r in results:
            state = "matches" if r.matches else (r.error or "DIFFERS")
            click.echo(
                f"{r.code:<10} {r.documents} documents, {r.rebuilt} rows rebuilt, "
                f"{r.stored} stored: {state}"
            )
            for kind in ("missing", "extra", "different"):
                for item in getattr(r, kind):
                    click.echo(f"  {kind}: {item}")
    if not all(r.matches for r in results):
        ctx.exit(1)


@indicators.command("catalogue")
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Fail when the catalogue is not what the inventory renders to.",
)
@click.pass_context
def indicators_catalogue(ctx, path, check):
    """Render doc/indicators/catalogue.md from the inventory (the docs gate runs
    `--check`). Touches no database."""
    from fafnir.indicators import catalogue

    argv = (["--inventory", path] if path else []) + (["--check"] if check else [])
    ctx.exit(catalogue.main(argv))


@indicators.group("composite")
def indicators_composite():
    """The composites cb_style_v1 (ADR 0033 §5): compute, measure, verify.

    \b
    EI_LEADING, EI_COINCIDENT and EI_LAGGING are computed as of every date on
    which a member gained a vintage, from what was known before it, and stored as
    change-only derived vintages with what each computation read (migration 0062).
    """


_COMPOSITE_CODES = click.option(
    "--composite",
    "codes",
    help="These composites, comma-separated (default: every one).",
)


def _composite_targets(database, codes, inventory=None):
    from fafnir.indicators import composite as cm
    from fafnir.indicators import composite_run as cr

    try:
        return cr.targets(database, _split_symbols(codes) or None, inventory)
    except cm.CompositeRefused as exc:
        raise click.ClickException(str(exc)) from exc


def _composite_echo(fmt: str, command: str, results: list, headline: str) -> None:
    import json

    if fmt == "json":
        click.echo(
            json.dumps(
                {"command": command, "composites": [r.as_dict() for r in results]},
                indent=2,
                sort_keys=True,
            )
        )
        return
    click.echo(headline)
    rows = []
    for r in results:
        d = r.as_dict()
        rows.append(
            [
                d["code"],
                d["computations"],
                d["rows"],
                d["first_as_of"] or "-",
                d["last_as_of"] or "-",
                f"{d['value_low'] or '-'} .. {d['value_high'] or '-'}",
                (" .. ".join(d["proposed_bounds"]) if d["proposed_bounds"] else "-"),
                d["base"] or "-",
            ]
        )
    _echo_table(
        ["CODE", "AS-OF DATES", "ROWS", "FROM", "THROUGH", "VALUES", "BOUNDS", "BASE"],
        rows,
        right=(1, 2),
    )


@indicators_composite.command("update")
@_COMPOSITE_CODES
@click.option(
    "--as-of",
    "as_of",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Compute as of dates up to this one (default: every date an input gained "
    "a vintage).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Compute and report; write nothing at all, not even a run row.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_composite_update(ctx, codes, as_of, dry_run, fmt):
    """Compute the composites as of every new date, and store what changed.

    \b
      fafnir indicators composite update --dry-run
      fafnir indicators composite update
      fafnir indicators composite update --composite EI_LEADING --as-of 2026-12-11

    For each registered composite, every date after its last computation on which
    a member gained a vintage is a computation: the composite as known that day,
    from the vintages available before it, stored as the months whose value or
    members present changed. The first run computes the whole history. A
    composite the inventory lists and the registry does not is refused: measure
    it, set its bounds and sync it first. With no composite registered and none
    named there is nothing to compute: it says so and exits 0, because the nightly
    step runs before the first sync. Exits 0.
    """
    import json

    from fafnir.indicators import composite as cm
    from fafnir.indicators import composite_run as cr
    from fafnir.ingest.runlog import RunLog

    day = as_of.date() if as_of else None
    dsn = ctx.obj["config"].dsn
    results = []
    with Database(dsn) as database, Database(dsn) as reader:
        targets = _composite_targets(database, codes)
        if not targets:
            # Only when none was named: _composite_targets refuses a named composite
            # that is not registered.
            if fmt == "json":
                click.echo(
                    json.dumps({"command": "composite update", "composites": []})
                )
            else:
                click.echo("No composite is registered: nothing to compute.")
            return
        try:
            if dry_run:
                for t in targets:
                    results.append(cr.run(database, reader, t, as_of=day, dry_run=True))
            else:
                params = {"composites": [t.spec.code for t in targets], "as_of": day}
                with RunLog(
                    database,
                    cr.RUN_SOURCE,
                    cr.RUN_ENDPOINT,
                    params=params,
                    window_to=day,
                ) as log:
                    for t in targets:
                        r = cr.run(database, reader, t, as_of=day, run_log=log)
                        results.append(r)
                        log.symbols_requested += 1
                        params[t.spec.code] = r.as_dict()
        except cm.CompositeRefused as exc:
            raise click.ClickException(str(exc)) from exc
    _composite_echo(
        fmt,
        "composite update",
        results,
        "Dry run: nothing written." if dry_run else "Stored:",
    )


@indicators_composite.command("measure")
@_COMPOSITE_CODES
@click.option(
    "--inventory",
    "path",
    type=click.Path(dir_okay=False),
    help="Default: the repository's doc/indicators/inventory.toml.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_composite_measure(ctx, codes, path, fmt):
    """Compute each composite's whole history, write nothing, and propose bounds.

    \b
      fafnir indicators composite measure
      fafnir indicators composite measure --composite EI_LAGGING --format json

    For a composite the inventory lists, registered or not: the same computation
    `update` makes, from every vintage loaded, with the range of the values it
    would store and the bounds measure-lags' rule gives for them (the range
    widened by half of it each way, to a round step). The bounds go into the
    inventory by a reviewed pull request; `sync` then registers the composite.
    """
    from fafnir.indicators import composite as cm
    from fafnir.indicators import composite_run as cr

    _, inventory = _indicator_inventory(path)
    dsn = ctx.obj["config"].dsn
    results = []
    with Database(dsn) as database, Database(dsn) as reader:
        targets = _composite_targets(database, codes, inventory)
        try:
            for t in targets:
                results.append(cr.run(database, reader, t, measure=True))
        except cm.CompositeRefused as exc:
            raise click.ClickException(str(exc)) from exc
    _composite_echo(fmt, "composite measure", results, "Measured (nothing written):")


@indicators_composite.command("rebuild")
@_COMPOSITE_CODES
@click.option(
    "--verify",
    is_flag=True,
    help="Recompute every stored computation and compare (required).",
)
@click.option(
    "--no-flag",
    is_flag=True,
    help="Report a mismatch without writing the DQ flag.",
)
@_INDICATOR_FORMAT
@click.pass_context
def indicators_composite_rebuild(ctx, codes, verify, no_flag, fmt):
    """Recompute the stored composites from the vintage table and compare.

    \b
      fafnir indicators composite rebuild --verify
      fafnir indicators composite rebuild --verify --composite EI_LEADING

    Each stored computation is rebuilt from the set its rule names (its inputs'
    vintages available before its date, up to its high-water marks) and compared
    with what is stored: the rows, members present, base and the counts of what
    was read, and that no date an input gained a vintage lacks a computation. A
    difference is an indicator_composite_mismatch flag (error), once per
    composite and first date. Nothing is rewritten: the vintages are append-only,
    and a change of method is a new derivation version. Exits 0 when every
    composite matches, 1 otherwise.
    """
    import json

    from fafnir.indicators import composite as cm
    from fafnir.indicators import composite_run as cr

    if not verify:
        raise click.UsageError(
            "Give --verify: the stored vintages are append-only, so a rebuild only "
            "compares; a change of method is a new derivation version."
        )
    dsn = ctx.obj["config"].dsn
    results = []
    flagged = []
    with (
        Database(dsn) as database,
        Database(dsn) as r1,
        Database(dsn) as r2,
        Database(dsn) as r3,
    ):
        targets = _composite_targets(database, codes)
        try:
            for t in targets:
                result = cr.verify(database, (r1, r2, r3), t)
                results.append(result)
                if not no_flag and cr.flag(database, result):
                    flagged.append(result.code)
        except cm.CompositeRefused as exc:
            raise click.ClickException(str(exc)) from exc
        database.commit()
    if fmt == "json":
        click.echo(
            json.dumps(
                {
                    "command": "composite rebuild --verify",
                    "composites": [r.as_dict() for r in results],
                    "flagged": flagged,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for r in results:
            state = (
                "matches"
                if r.matches
                else (
                    f"{r.mismatches} difference(s) on {r.mismatching_dates} date(s), "
                    f"first {r.first_mismatch}"
                )
            )
            click.echo(
                f"{r.code:<14} v{r.version} {r.computations} computations, "
                f"{r.rows} rows: {state}"
            )
            for m in r.detail:
                click.echo(f"  {json.dumps(m.as_dict(), sort_keys=True)}")
        if flagged:
            click.echo(f"Flagged ({cr.CHECK}): {', '.join(flagged)}")
    if not all(r.matches for r in results):
        ctx.exit(1)


# ---------------------------------------------------------------------------
# fafnir regime (ADR 0036; EI-14)
# ---------------------------------------------------------------------------
@main.group()
def regime():
    """The business-cycle regime model's runs, loaded from fu (ADR 0036).

    fu estimates the model and writes a run artifact; fafnir loads it. What is
    stored is the filtered probability of the run's reference month as known at its
    as-of date: a filtered probability, not a forecast (EI-R15).
    """


@regime.command("load")
@click.argument(
    "artifact", type=click.Path(exists=True, file_okay=False, path_type=str)
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate, repeat the input read and check; write nothing.",
)
@click.option("--json", "as_json", is_flag=True, help="The result as one JSON object.")
@click.pass_context
def regime_load(ctx, artifact, dry_run, as_json):
    """Load one fu regime run artifact into core.regime_*.

    \b
      fafnir regime load /var/fafnir/regime-artifacts/<run_id> --dry-run
      fafnir regime load /var/fafnir/regime-artifacts/<run_id>

    Validate the manifest against the regime contract (a converged run, the model
    document's hash, exactly probability.parquet and parameter.parquet, the
    reference month's probabilities alone), check the model against the registry,
    repeat the composite read as of the run's date and require the same rows
    (regime_input_mismatch), check the probabilities (regime_probability_invalid),
    then register a new model version and record the run in one transaction (ADR
    0036 §3). A run already loaded is not loaded again; the same run_id from a
    different manifest is refused.

    \b
    Exit status (fu's table, as `fafnir factor load`):
      0  loaded, or already loaded
      1  unexpected error
      2  usage error
      3  the artifact failed validation, or conflicts with the registry
      4  a regime DQ check refused it; its flag is written
    """
    import json

    from fafnir.regime import load as loader

    cfg = ctx.obj["config"]
    result = loader.load_regime_artifact(cfg.dsn, artifact, dry_run=dry_run)
    if as_json:
        click.echo(json.dumps(result.as_dict(), indent=2, default=str))
    else:
        click.echo(result.message, err=result.exit_code != 0)
        for c in result.conditions:
            click.echo(
                f"  error  {c['check']}  {json.dumps(c['detail'], default=str)}",
                err=result.exit_code != 0,
            )
    ctx.exit(result.exit_code)


@regime.command("nightly")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the plan; run nothing and write no summary.",
)
@click.option(
    "--today",
    type=click.DateTime(["%Y-%m-%d"]),
    help="Plan as of this date (default: today, US Eastern).",
)
@click.option("--json", "as_json", is_flag=True, help="The summary as one JSON object.")
@click.pass_context
def regime_nightly(ctx, dry_run, today, as_json):
    """The nightly regime step: plan, fu regime compute, load (ADR 0036 §4).

    \b
      fafnir regime nightly --dry-run      # what tonight would compute
      fafnir regime nightly                # scripts/regime_update.sh runs this

    Computes the published regime model in [regime] model_file as of each date its
    input composite's usable vintage changed after its last daily or backfill run,
    up to today (the day after each vintage's available_on), and loads each run.
    Most nights a composite gains no vintage and nothing is computed. Writes
    <log_dir>/regime-nightly.json (the latest) and a line of regime-nightly.jsonl.
    Every probability is a filtered probability; not a forecast.

    \b
    Exit status (fu's table, as `fafnir factor nightly`):
      0  loaded; nothing to do; [regime] model_file not set
      1  unexpected error; the model has no loaded history, or a gap longer than
         [regime] nightly_max_runs (a backfill, by its runbook)
      2  the step is not configured ([factor] fu_dsn, fu_bin; a model file that
         cannot be read)
      3  the model file is a draft, was edited, or is not the version fafnir
         registered; or fu or the loader refused the input
      4  a refused estimate, an output invariant, or a regime DQ check failed;
         nothing more was loaded
    """
    import json

    from fafnir.ingest.rates import eastern_today
    from fafnir.regime import nightly

    cfg = ctx.obj["config"]
    day = today.date() if today else eastern_today()
    summary = nightly.run(cfg, day, dry_run=dry_run)
    if not dry_run:
        summary["summary_path"] = str(nightly.write_summary(summary, cfg.log_dir))
    if as_json:
        click.echo(json.dumps(summary, indent=2, default=nightly._default))
    else:
        click.echo(f"Status   : {summary['status']} (exit {summary['exit_code']})")
        if summary.get("model"):
            m = summary["model"]
            click.echo(f"Model    : {m['name']}@{m['version']}")
        plan = summary.get("plan") or {}
        dates = plan.get("as_of_dates") or []
        click.echo(
            f"As of    : {', '.join(str(d) for d in dates) or '-'}; last run as of "
            f"{plan.get('last_as_of') or '-'}; latest vintage known "
            f"{plan.get('latest_available_on') or '-'}"
        )
        for note in plan.get("notes") or []:
            click.echo(f"  note: {note}")
        for r in summary["runs"]:
            load = r.get("load") or {}
            click.echo(
                f"Run      : as of {r['as_of']}: {r.get('run_id') or '-'} "
                f"{load.get('status') or 'not loaded'}"
            )
        for alert in summary["alerts"]:
            click.echo(f"!! {alert}", err=True)
    ctx.exit(summary["exit_code"])


@regime.command("status")
@click.option("--json", "as_json", is_flag=True, help="The status as one JSON object.")
@click.pass_context
def regime_status(ctx, as_json):
    """The regime runs' health, for the morning report.

    Each registered regime model's latest real-time row (the reference month's
    filtered probability; not a forecast), the open regime flags, and the last
    nightly step's outcome. Lines starting "!!" are problems. Read-only; exits 0
    whatever it finds.
    """
    import json

    from fafnir.ingest.rates import eastern_today
    from fafnir.regime import nightly

    cfg = ctx.obj["config"]
    with Database(cfg.dsn) as database:
        report = nightly.status(database, cfg, eastern_today())
    if as_json:
        click.echo(json.dumps(report, indent=2, default=nightly._default))
        return
    click.echo(f"Model file        : {report['model_file'] or 'not set'}")
    if not report["models"]:
        click.echo("Regime models     : none loaded")
    for m in report["models"]:
        latest = m.get("latest")
        if latest:
            probs = ", ".join(
                f"{k} {v:.3f}" for k, v in latest["filtered_probability"].items()
            )
            row = (
                f"as of {latest['as_of']}, {latest['reference_month']}: {probs} "
                "(filtered probability; not a forecast)"
            )
        else:
            row = "no real-time row"
        click.echo(f"Model {m['name']}@{m['version']} : {m['runs']} run(s); {row}")
    flags = ", ".join(
        f"{f['check_name']} {f['severity']} {f['flags']}"
        for f in report["open_regime_flags"]
    )
    click.echo(f"Open regime flags : {flags or 'none'}")
    last = report["last_nightly"]
    click.echo(
        "Last nightly step : "
        + (
            f"{last.get('status')} (exit {last.get('exit_code')}) at "
            f"{last.get('finished_at')}"
            if last
            else "none on record"
        )
    )
    for problem in report["problems"]:
        click.echo(f"!! {problem}")


if __name__ == "__main__":
    main()
