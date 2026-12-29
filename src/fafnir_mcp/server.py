"""
The MCP adapter: registers :mod:`fafnir_mcp.tools` with an MCP server by profile.

This file holds no logic. Every rule that matters -- argument validation, row caps,
the SQL allowlist, error wording -- lives in the modules it imports, so a change of
SDK is confined here and the surface stays testable without one.

**Profiles are enforced by registration, not by a check at call time.** The
ops-only tools, ``sql_read`` above all, are not registered under ``--profile read``:
they do not exist on that surface rather than existing and refusing. ADR 0010 asks
for exactly that, and it is the difference between a boundary and a reminder.

The one piece of real work here is :func:`_surfaced`, which translates our
:class:`fafnir_mcp.errors.ToolError` into the SDK's own error type so the message
actually reaches the caller. See its docstring -- without it, every carefully
worded diagnostic in this package is replaced by "Error executing tool <name>".
"""

from __future__ import annotations

import functools
from typing import Callable, Optional

from fafnir_mcp import DEFAULT_PROFILE, PROFILES, __version__
from fafnir_mcp import tools as T
from fafnir_mcp.errors import ToolError

INSTRUCTIONS = """\
The fafnir financial market-data warehouse.

Two facts that make answers wrong if forgotten:

* Prices come in two series. `price_history(adjusted=false)` is RAW, as traded --
  a 4:1 split shows as a 75% drop because that is what the tape says.
  `adjusted=true` is the split/dividend-adjusted series. Always say which you used.
* `screen_securities` reads a materialized view refreshed by
  `fafnir db refresh-marts`, so it lags the last load. It returns actively trading
  securities unless `include_delisted=true`: the warehouse retains every delisted
  security on purpose (no survivorship bias), thousands of them.

Before reasoning over a series, check `dq_summary` for that security: open flags
mean the warehouse itself is unsure about some of those bars.

Fundamentals are point in time. `statements_as_of(as_of=...)` and
`factor_row(as_of=...)` answer with what was known on that date; without as_of,
with what is known today, which includes later restatements. A backtest passes
as_of.

`factor_screen` screens the whole universe on the factor panel, as known on a date
(the panel's month-end on or before `as_of`; omit it for the latest snapshot). Filters
are structured, never SQL. It returns a shortlist (limit 50 by default) and a funnel of
how many securities each step removed; `matched` is the count before the limit.
Classification and open DQ flags are today's.

Market cap over time is `market_cap_history`: each day's raw close x the shares
known that day x SF1's share factor, never adjusted. For a cap-weighted index, pair
it with `price_history(adjusted=true)` for the returns.

Tickers are reused and renamed. `ticker_history` shows which security a ticker
named on each day, with its security_id; name that security to any other tool as
`sid:<security_id>` to be sure which one you mean.

Economic indicators (`macro_*`) are vintaged: every read states its time, as_of
(what was known before that session -- a backtest's answer) or latest=true (the
revised history, which a backtest must never use). Read lineage.as_of back. Values
are decimal text. `macro_catalogue` lists the series and panels; `macro_series`
with vintages=true is a series' revision history. Series under a third-party
licence are withheld unless this server was started with --third-party, and the
lineage lists them: say so, never treat them as missing data. `macro_regime` is the
business-cycle regime model's filtered probability of the latest observed month, as
known on each date: a classification of the present, never a forecast; do not project
it forward.

Nothing here writes. Changes to the warehouse go through the `fafnir` CLI.
"""


def _surfaced(fn: Callable) -> Callable:
    """Re-raise our ToolError as the MCP SDK's, so its message reaches the caller.

    This is not plumbing; it is the difference between the error surface ADR 0008
    specifies and no error surface at all. The SDK sorts exceptions from a tool
    body into two classes: its own ``ToolError`` is *"a failure you anticipated"``
    and the client receives the message, while **anything else** is treated as a
    crash -- the client gets only ``"Error executing tool <name>"`` and the real
    text stays in the server's log, where an agent cannot see it.

    ``fafnir_mcp.errors.ToolError`` is deliberately not the SDK's class, because
    :mod:`fafnir_mcp.tools` imports no SDK (which is what makes the validation and
    error wording unit-testable without one). So the translation has to happen
    here, and it has to happen for every tool -- measured, not assumed: before this
    existed, "no security matches 'NOPE'. The resolver tries the live ticker, then
    ..." and every refusal from the SQL guard reached the model as five generic
    words.

    ``functools.wraps`` matters too: ``@server.tool()`` builds the tool's JSON
    schema by inspecting the signature, and ``inspect.signature`` follows
    ``__wrapped__``, so the schema is still derived from the real parameters.
    """
    from mcp.server.mcpserver.exceptions import ToolError as SdkToolError

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as exc:
            raise SdkToolError(str(exc)) from exc

    return wrapper


def build_server(
    *, dsn: str, profile: str = DEFAULT_PROFILE, third_party: bool = False
):
    """Construct an MCP server exposing the tools for ``profile``.

    ``third_party`` says whether this server serves indicator series under a
    third-party licence (fafnir ADR 0034 §4). The default withholds them: only the
    owner's own server, started with ``--third-party``, is served them. A tool takes
    no argument for it, so an agent cannot ask its way past the decision.
    """
    if profile not in PROFILES:
        raise ValueError(
            f"unknown profile {profile!r}; expected one of {', '.join(PROFILES)}"
        )
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "the fafnir MCP server requires the mcp SDK.\n"
            "  Install with: pip install 'fafnir[mcp]'"
        ) from exc

    server = MCPServer(
        name="fafnir",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    # -- read profile: mart + ref, via duk.datasource.db -------------------
    @server.tool()
    @_surfaced
    def resolve_symbol(symbol: str, as_of: Optional[str] = None) -> dict:
        """Resolve a ticker, an identifier or a company name to a security.

        Tries the live ticker, then the primary symbol, then a ticker the security
        used to trade under before a rename -- so a former ticker resolves, and
        says that it did. A security may also be named by identifier instead of
        ticker: cik:51143, isin:US4592001014, cusip:459200101. Tickers are reused:
        as_of (YYYY-MM-DD) asks who traded under the ticker on that date, and
        symbol='CC@2008-06-30' says the same. Every tool below that takes a
        `symbol` accepts those forms too.
        """
        return T.resolve_symbol(dsn=dsn, symbol=symbol, as_of=as_of)

    @server.tool()
    @_surfaced
    def price_history(
        symbol: str,
        adjusted: bool = False,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Daily OHLCV for one security. Dates are ISO (YYYY-MM-DD).

        adjusted=False returns the RAW series as traded, where a split is a real
        jump. adjusted=True returns the split/dividend-adjusted series. Pick
        deliberately and report which you used.
        """
        return T.price_history(
            dsn=dsn,
            symbol=symbol,
            start_date=start_date,
            end_date=end_date,
            adjusted=adjusted,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def market_cap_history(
        symbols: list[str],
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Daily market cap for one or more securities (up to 1,000): the inputs to
        a cap-weighted index. Dates are ISO (YYYY-MM-DD); limit is per security.

        The raw close x the shares known that day x SF1's share factor, derived on
        read; exact decimal strings. Never adjusted. For returns, pair it with
        price_history(adjusted=True). A fund, an ETF or a secondary share class
        has no cap and is listed in `missing`.
        """
        return T.market_cap_history(
            dsn=dsn,
            symbols=symbols,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def screen_securities(
        sector: Optional[list[str]] = None,
        industry: Optional[list[str]] = None,
        exchange: Optional[str] = None,
        country: Optional[str] = None,
        market_cap_more_than: Optional[float] = None,
        market_cap_less_than: Optional[float] = None,
        is_etf: Optional[bool] = None,
        is_fund: Optional[bool] = None,
        is_actively_trading: Optional[bool] = None,
        include_delisted: bool = False,
        limit: Optional[int] = None,
    ) -> dict:
        """Screen securities by sector, industry, venue, country or market cap.

        Reads a refresh-lagged materialized view. Actively trading securities only,
        unless include_delisted=true (or is_actively_trading=false: only delisted).
        """
        return T.screen_securities(
            dsn=dsn,
            sector=sector,
            industry=industry,
            exchange=exchange,
            country=country,
            market_cap_more_than=market_cap_more_than,
            market_cap_less_than=market_cap_less_than,
            is_etf=is_etf,
            is_fund=is_fund,
            is_actively_trading=is_actively_trading,
            include_delisted=include_delisted,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def list_sectors() -> dict:
        """Every sector name the warehouse classifies securities into."""
        return T.list_sectors(dsn=dsn)

    @server.tool()
    @_surfaced
    def list_industries() -> dict:
        """Every industry name the warehouse classifies securities into."""
        return T.list_industries(dsn=dsn)

    @server.tool()
    @_surfaced
    def security_profile(symbol: str) -> dict:
        """Everything the warehouse holds on one security, in one call.

        Profile, price coverage, corporate-action summary, last raw bar and open
        data-quality flags -- the five things needed to answer "what is here, and
        can I trust it?".
        """
        return T.security_profile(dsn=dsn, symbol=symbol)

    @server.tool()
    @_surfaced
    def dq_summary(symbol: str) -> dict:
        """Open data-quality flags for one security.

        Call this before reasoning over a price series: open flags mean the
        warehouse itself is unsure about some of those bars.
        """
        return T.dq_summary(dsn=dsn, symbol=symbol)

    @server.tool()
    @_surfaced
    def ticker_history(
        symbol: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Which security a ticker named, and when.

        A ticker lists every security that traded under it, one row per period
        (valid_from..valid_to inclusive, null = still open); an identifier
        (cik:, isin:, cusip:, sid:, TICKER@DATE) lists every ticker that security
        held. Each row has the security_id and master record. start_date /
        end_date keep the periods overlapping the range. Nothing is picked where
        periods overlap.
        """
        return T.ticker_history(
            dsn=dsn,
            symbol=symbol,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def corporate_actions(
        symbol: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        action_type: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """One security's splits and cash dividends, one row per event.

        Bounded by ex-date (start_date / end_date, YYYY-MM-DD); action_type is
        split or dividend. Ratios and amounts are exact decimal strings.
        """
        return T.corporate_actions(
            dsn=dsn,
            symbol=symbol,
            start_date=start_date,
            end_date=end_date,
            action_type=action_type,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def trading_calendar(
        exchange: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """A venue's trading days, or which venues have a calendar.

        Without exchange: every venue with a calendar and its span. With one
        (e.g. NYSE): its days from start_date to end_date, each open or an
        ad-hoc closure. A venue with no calendar returns no rows -- never
        another venue's days.
        """
        return T.trading_calendar(
            dsn=dsn,
            exchange=exchange,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def treasury_rates(
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        as_of: Optional[str] = None,
        risk_free: bool = False,
        limit: Optional[int] = None,
    ) -> dict:
        """US Treasury rates the warehouse stores, from FRED.

        Default: the par curve, one row per date and tenor (month1 to year30),
        percent per annum; as_of reads it as known on a date. risk_free=true:
        one row per NYSE session from start_date to end_date with the 3-month
        bill rate published before the session and the session's risk-free
        return, plus a lineage block naming the load behind it.
        """
        return T.treasury_rates(
            dsn=dsn,
            start_date=start_date,
            end_date=end_date,
            as_of=as_of,
            risk_free=risk_free,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def statements_as_of(
        symbol: str,
        statement: str = "income",
        period: str = "annual",
        as_of: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """One financial statement of one security, as known on a date.

        statement is income, balance or cash; period is annual or quarter. Every
        period at its version in force on as_of (YYYY-MM-DD, default today): a
        period filed later is absent and a later restatement does not show. limit
        keeps the latest periods. A secondary share class answers with its
        issuer's primary class, and says so (statements_of).
        """
        return T.statements_as_of(
            dsn=dsn,
            symbol=symbol,
            statement=statement,
            period=period,
            as_of=as_of,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def factor_row(symbol: str, as_of: Optional[str] = None) -> dict:
        """One security's row of the factor panel: value, quality, growth and yield
        factors with the basis period they come from.

        Without as_of, the latest snapshot (as of the last mart refresh); with
        as_of (YYYY-MM-DD), the panel's month-end on or before it, every input as
        known then.
        """
        return T.factor_row(dsn=dsn, symbol=symbol, as_of=as_of)

    @server.tool()
    @_surfaced
    def factor_screen(
        as_of: Optional[str] = None,
        sector: Optional[list[str]] = None,
        industry: Optional[list[str]] = None,
        exchange: Optional[str] = None,
        currency: Optional[str] = None,
        min_market_cap: Optional[float] = None,
        max_market_cap: Optional[float] = None,
        exclude_currency_mismatch: bool = False,
        exclude_estimated: bool = False,
        exclude_dq: bool = False,
        where: Optional[list[dict]] = None,
        pct: Optional[list[str]] = None,
        within: str = "sector",
        columns: Optional[list[str]] = None,
        sort: Optional[list[dict]] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Screen the whole universe on the factor panel, point in time.

        as_of (YYYY-MM-DD): the panel's month-end on or before it, every input as
        known then; omit for the latest snapshot.
        where: [{"column": "roic", "op": ">", "value": "0.12"}], ANDed; op is
        >, >=, < or <=; a NULL never passes. pct: factors to rank (adds
        <col>_pct within sector, industry or universe), usable in where. sort:
        [{"column": "fcf_yield", "descending": true}]. Returns a shortlist
        (limit 50 by default), matched (the count before the limit) and a funnel
        of what each step removed. Classification and DQ flags are today's;
        filtering a historical screen on today's state is refused.
        """
        return T.factor_screen(
            dsn=dsn,
            as_of=as_of,
            sector=sector,
            industry=industry,
            exchange=exchange,
            currency=currency,
            min_market_cap=min_market_cap,
            max_market_cap=max_market_cap,
            exclude_currency_mismatch=exclude_currency_mismatch,
            exclude_estimated=exclude_estimated,
            exclude_dq=exclude_dq,
            where=where,
            pct=pct,
            within=within,
            columns=columns,
            sort=sort,
            limit=limit,
        )

    # -- the factor API (roadmap M7): the reads behind `duk factor` -------------
    @server.tool()
    @_surfaced
    def factor_models(model: Optional[str] = None) -> dict:
        """The factor registry: each model version's factors in position order.

        One row per model version and factor: the version's status (draft,
        published, production, superseded) and configuration hash, and each
        factor's role (market, industry, style) and first fully observed date
        (null until measured). model is NAME or NAME@VERSION.
        """
        return T.factor_models(dsn=dsn, model=model)

    @server.tool()
    @_surfaced
    def factor_exposures(
        symbols: Optional[list[str]] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        model: Optional[str] = None,
        raw: bool = False,
        limit: Optional[int] = None,
    ) -> dict:
        """Factor exposures per security and session, from fafnir's factor store.

        symbols (tickers or cik:/isin:/cusip:/sid:) over start_date..end_date, or a
        date for the whole cross-section (symbols narrow it). Per style: the final
        exposure, its transformed exposure (null when imputed or when the model
        declares no rule) and whether it was imputed; with in_estu and industry.
        raw=true returns the raw descriptors instead. model defaults to the
        production version. Read provenance.notes before using the numbers.
        """
        return T.factor_exposures(
            dsn=dsn,
            symbols=symbols,
            date=date,
            start_date=start_date,
            end_date=end_date,
            model=model,
            raw=raw,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def factor_returns(
        start_date: str,
        end_date: str,
        model: Optional[str] = None,
        factors: Optional[list[str]] = None,
        cumulative: bool = False,
        limit: Optional[int] = None,
    ) -> dict:
        """Factor returns per session: decimal, with standard errors and
        t-statistics; cumulative=true adds each factor's compounded return from
        start_date. factors narrows to factor codes (see factor_models)."""
        return T.factor_returns(
            dsn=dsn,
            start_date=start_date,
            end_date=end_date,
            model=model,
            factors=factors,
            cumulative=cumulative,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def factor_covariance(
        date: str, model: Optional[str] = None, correlation: bool = False
    ) -> dict:
        """The factor covariance matrix in force on a date (the latest stored on or
        before it), daily variance units, one row and one column per factor in
        position order; correlation=true gives correlations instead."""
        return T.factor_covariance(
            dsn=dsn, date=date, model=model, correlation=correlation
        )

    # -- the forecast API (VM-A9): the reads behind `duk forecast` --------------
    @server.tool()
    @_surfaced
    def forecast_models(
        model: Optional[str] = None, status: Optional[str] = None
    ) -> dict:
        """The forecast registry: each model version (status draft, published,
        production, superseded; config_hash; configuration as published) and its
        series in position order, each with its method and role (benchmark or
        challenger). model is NAME or NAME@VERSION."""
        return T.forecast_models(dsn=dsn, model=model, status=status)

    @server.tool()
    @_surfaced
    def forecast_series(
        model: Optional[str] = None,
        status: Optional[str] = None,
        target: Optional[str] = None,
    ) -> dict:
        """Forecast series definitions: target, level, method, unit, horizons in
        sessions, cadence, benchmark and lifecycle status. With model
        (NAME[@VERSION][:METHOD]), that version's series and their roles."""
        return T.forecast_series(dsn=dsn, model=model, status=status, target=target)

    @server.tool()
    @_surfaced
    def forecast_runs(model: Optional[str] = None, since: Optional[str] = None) -> dict:
        """Loaded forecast runs: type, origins, the provenance the loader decided
        (live or backfilled), norn's version and commit, config_hash, status."""
        return T.forecast_runs(dsn=dsn, model=model, since=since)

    @server.tool()
    @_surfaced
    def forecast_realized(
        symbols: Optional[list[str]] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        series: Optional[list[str]] = None,
        targets: bool = False,
        horizon: Optional[list[int]] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        simple: bool = False,
        annualize: bool = False,
        run_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The realized set, outside any model version: per security and origin,
        trailing log returns and realized variances per session, one column per
        series (units in provenance.units; simple=true gives simple returns,
        annualize=true annualized volatilities). targets=true: the realized
        targets forecasts are scored against, per horizon in sessions, pending
        ones as pending with their reason (date or start_date..end_date
        required; as_of keeps those matured by then). symbols narrow a date's
        cross-section. run_id: that run's rows only (a realized-set run, or a
        score run's targets)."""
        return T.forecast_realized(
            dsn=dsn, symbols=symbols, date=date, start_date=start_date,
            end_date=end_date, series=series, targets=targets, horizon=horizon,
            as_of=as_of, provenance=provenance, simple=simple, annualize=annualize,
            run_id=run_id, limit=limit,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_vol(
        symbols: Optional[list[str]] = None,
        model: Optional[str] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        horizon: Optional[list[int]] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        level: Optional[str] = None,
        entities: Optional[list[str]] = None,
        run_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Volatility forecasts per origin and horizon in sessions
        (default 1, 21, 63, 252): variance of the log total return over the
        horizon, volatility, volatility_ann (sqrt(252/h x variance)), source
        (stored or derived from the row's own fit), blend_weight above 63
        sessions. date: one origin; start_date..end_date: a range (name
        symbols); neither: the latest; as_of: nothing after it. model is
        NAME[@VERSION][:METHOD] (default the production version's active
        challenger, else its benchmark, said in the notes). level aggregate or
        asset_class (entities names the codes, e.g. us_market, us_equity): a cma
        model's stored month-end horizons 756, 1260 and 2520 (model us_cma_v1).
        run_id: that run's own rows, not the designated ones."""
        return T.forecast_vol(
            dsn=dsn, symbols=symbols, model=model, date=date, start_date=start_date,
            end_date=end_date, horizon=horizon, as_of=as_of, provenance=provenance,
            level=level or "security", entities=entities, run_id=run_id,
            limit=limit,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_var(
        symbols: Optional[list[str]] = None,
        model: Optional[str] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        horizon: Optional[list[int]] = None,
        confidence: Optional[list[float]] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        run_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Value at risk and expected shortfall at 1 and 10 sessions, 95% and 99%:
        losses, positive, decimal log returns about the risk-free log return over
        the horizon; distribution names the constants (normal for EWMA and every
        fallback); ten sessions are an approximation, said in the row. HAR
        serves none. Selection as forecast_vol."""
        return T.forecast_var(
            dsn=dsn, symbols=symbols, model=model, date=date, start_date=start_date,
            end_date=end_date, horizon=horizon, confidence=confidence, as_of=as_of,
            provenance=provenance, run_id=run_id, limit=limit,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_returns(
        symbols: Optional[list[str]] = None,
        model: Optional[str] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        horizon: Optional[list[int]] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        run_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Expected security returns at month-end origins, 21, 63, 126 and 252
        sessions ahead: exp_log_return (log total return over the horizon),
        exp_return_ann (expected simple return at an annual rate), pred_sd,
        rf_component, and the CAPM-implied return's beta and erp. us_ret_v1 holds
        two benchmarks: name one, us_ret_v1:shrunk_mean or us_ret_v1:capm. A
        security with no value was refused by the model, not forecast at zero.
        Selection as forecast_vol."""
        return T.forecast_returns(
            dsn=dsn, symbols=symbols, model=model, date=date, start_date=start_date,
            end_date=end_date, horizon=horizon, as_of=as_of, provenance=provenance,
            run_id=run_id, limit=limit,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_accuracy(
        model: Optional[str] = None,
        series: Optional[list[str]] = None,
        horizon: Optional[list[int]] = None,
        level: Optional[str] = None,
        entity: Optional[str] = None,
        slice: Optional[str] = None,  # noqa: A002
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
    ) -> dict:
        """Accuracy of a forecast model version's series: one row per series,
        horizon (sessions), level, entity, slice, origin month (start_date and
        end_date are YYYY-MM), measure and provenance, with n, n_pending,
        n_refused and n_flagged_input. Live and backfilled are separate rows,
        never pooled; provenance live|backfilled|any (default any). as_of keeps
        rows complete through that date. model is NAME[@VERSION][:METHOD]."""
        return T.forecast_accuracy(
            dsn=dsn, model=model, series=series, horizon=horizon, level=level,
            entity=entity, slice=slice, start_date=start_date, end_date=end_date,
            as_of=as_of, provenance=provenance,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_cma(
        model: Optional[str] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        horizon: Optional[list[str]] = None,
        classes: Optional[list[str]] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> dict:
        """Capital market assumptions of a cma model version (model
        NAME[@VERSION][:METHOD], e.g. us_cma_v1): per asset class, month-end
        origin and horizon (3y, 5y, 10y), annual decimal exp_return_geo,
        exp_return_arith, volatility, outcome quantiles and, for US equity, the
        assumption band, with the inflation and real-growth assumptions. The
        method rule applies by class: a class without a forecast is named in the
        notes, and its past average is read by naming us_cma_v1:trailing. The
        reverse-optimization cross-check is not a CMA. date: one origin;
        start_date..end_date; neither: the latest."""
        return T.forecast_cma(
            dsn=dsn, model=model, date=date, start_date=start_date,
            end_date=end_date, horizon=horizon, classes=classes, as_of=as_of,
            provenance=provenance, run_id=run_id,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_covariance(
        model: Optional[str] = None,
        date: Optional[str] = None,
        as_of: Optional[str] = None,
        provenance: Optional[str] = None,
        correlation: bool = False,
        annualize: bool = False,
        run_id: Optional[str] = None,
    ) -> dict:
        """The asset-class covariance of a cma model version at one month-end
        (date, else the latest on or before as_of): a row per class, a column per
        class, covariances of monthly log returns (annualize: x 12) or
        correlation. :lw (the benchmark) or :ewma picks the method."""
        return T.forecast_covariance(
            dsn=dsn, model=model, date=date, as_of=as_of, provenance=provenance,
            correlation=correlation, annualize=annualize, run_id=run_id,
        )  # fmt: skip

    @server.tool()
    @_surfaced
    def forecast_diagnostics(
        model: Optional[str] = None,
        date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        scope: Optional[str] = None,
        breached_only: bool = False,
        run_id: Optional[str] = None,
    ) -> dict:
        """Diagnostics of a forecast model version's promoted runs (or run_id's)
        and their thresholds: scope fit, evaluation or output; breached_only for
        the breaches. A breach is reported; it never undoes a load."""
        return T.forecast_diagnostics(
            dsn=dsn, model=model, date=date, start_date=start_date,
            end_date=end_date, scope=scope, breached_only=breached_only,
            run_id=run_id,
        )  # fmt: skip

    # -- economic indicators (EI-6): the reads behind `duk macro` ---------------
    withhold = not third_party

    @server.tool()
    @_surfaced
    def macro_catalogue(
        codes: Optional[list[str]] = None, details: bool = False
    ) -> dict:
        """The indicator registry: every series with its title, units, frequency,
        source, panel (leading, coincident, lagging, none) and lifecycle state now,
        what it holds, and its licence. codes narrows it. details=true adds every
        classification record (with the evidence: leads and lags measured on revised
        data) and every lifecycle record, each with its dates."""
        return T.macro_catalogue(dsn=dsn, codes=codes, details=details)

    @server.tool()
    @_surfaced
    def macro_panel(
        panel: Optional[str] = None,
        codes: Optional[list[str]] = None,
        as_of: Optional[str] = None,
        latest: bool = False,
        real_time: Optional[str] = None,
        grid: str = "native",
        transform: str = "level",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """A panel's series (leading, coincident, lagging, none; and/or codes), as
        known as_of a date or latest=true (one of the two is required).

        real_time: 'strict' (only what was published then; a gap stays a gap) or
        'dated' (back history dated by each series' lag rule, flagged) -- with as_of
        only. grid: native, session (each NYSE session carries the last value known
        before it) or month_end. transform: level, diff, pct, log_diff, yoy, applied
        within one vintage. Values are decimal text."""
        return T.macro_panel(
            dsn=dsn,
            panel=panel,
            codes=codes,
            as_of=as_of,
            latest=latest,
            real_time=real_time,
            grid=grid,
            transform=transform,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            withhold_third_party=withhold,
        )

    @server.tool()
    @_surfaced
    def macro_series(
        code: str,
        as_of: Optional[str] = None,
        latest: bool = False,
        real_time: Optional[str] = None,
        grid: str = "native",
        transform: str = "level",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        vintages: bool = False,
        limit: Optional[int] = None,
    ) -> dict:
        """One indicator series as known as_of a date or latest=true (one of the two
        is required), with macro_panel's real_time, grid and transform.

        vintages=true returns its revision history instead: every value each
        observation has had, with the date each became available -- as_of limits it
        to what was known then, latest=true gives every vintage."""
        return T.macro_series(
            dsn=dsn,
            code=code,
            as_of=as_of,
            latest=latest,
            real_time=real_time,
            grid=grid,
            transform=transform,
            start_date=start_date,
            end_date=end_date,
            vintages=vintages,
            limit=limit,
            withhold_third_party=withhold,
        )

    @server.tool()
    @_surfaced
    def macro_calendar(
        start_date: str,
        end_date: str,
        codes: Optional[list[str]] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Scheduled release dates between start_date and end_date (both required),
        with each release's name, the series it publishes and its kind where a
        reviewed file declares one. codes narrows to releases of those series."""
        return T.macro_calendar(
            dsn=dsn, start_date=start_date, end_date=end_date, codes=codes, limit=limit
        )

    @server.tool()
    @_surfaced
    def macro_regime(
        as_of: Optional[str] = None,
        latest: bool = False,
        path: str = "realtime",
        model: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The business-cycle regime model: a filtered probability; not a forecast.

        Each row is the probability of contraction or expansion for a run's
        reference_month (the last month the coincident composite had at the run's
        as_of), estimated on data known then. It classifies a month already
        observed; never project it forward. as_of (runs known at that date) or
        latest=true is required. path: 'realtime' (one run per as-of date, daily
        else backfill; start_date/end_date bound the as-of dates) or 'run' (the
        last run known). model is name@version (the one loaded when only one is)."""
        return T.macro_regime(
            dsn=dsn,
            as_of=as_of,
            latest=latest,
            path=path,
            model=model,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )

    if profile == "ops":
        _register_ops_tools(server, dsn)

    return server


def _register_ops_tools(server, dsn: str) -> None:
    """The operational record and free-form reads. Ops profile only (ADR 0010)."""

    @server.tool()
    @_surfaced
    def dq_queue(
        check_name: Optional[str] = None,
        severity: Optional[str] = None,
        symbol: Optional[str] = None,
        state: str = "open",
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The data-quality queue WITH detail and resolution history.

        check_name accepts a trailing * to glob a family ('price_*'), like
        `fafnir dq list`. state is open (default), resolved, or all -- read
        'resolved' to see what was decided about this condition before, and by whom.
        """
        return T.dq_queue(
            dsn=dsn,
            check_name=check_name,
            severity=severity,
            symbol=symbol,
            state=state,
            since=since,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def dq_triage(
        check_name: Optional[str] = None,
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """Open flags plus the corroborating evidence a proactive sweep needs.

        Use this instead of dq_queue when working the queue in bulk. It adds three
        things per flag: cohort_size (how many securities share this check on this
        date -- one is a market fact, many is one missed load), prior_resolutions
        (this condition was closed before and came back, so read the old note), and
        never_auto_resolve. Reads only; resolving is `fafnir dq resolve`.
        """
        return T.dq_triage(dsn=dsn, check_name=check_name, since=since, limit=limit)

    @server.tool()
    @_surfaced
    def dq_totals(state: str = "open") -> dict:
        """Flag counts per check and severity -- the shape of the queue.

        Separates price_* (which repeat per detection by design) from every other
        check (one row per open condition), because mixing them makes one stuck
        symbol look like a spreading problem.
        """
        return T.dq_totals(dsn=dsn, state=state)

    @server.tool()
    @_surfaced
    def ingestion_runs(
        status: Optional[str] = None,
        endpoint: Optional[str] = None,
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The load lineage log: timings, row counts, bytes, failures.

        Answers which step dominated the nightly window, what failed, and how much
        FMP bandwidth has been spent (sum bytes_downloaded against 50 GB/month).
        """
        return T.ingestion_runs(
            dsn=dsn, status=status, endpoint=endpoint, since=since, limit=limit
        )

    @server.tool()
    @_surfaced
    def watermarks(symbol: Optional[str] = None, limit: Optional[int] = None) -> dict:
        """Incremental high-water marks per source/endpoint/security.

        A persistently quarantined bar holds a symbol's price watermark for up to
        five runs, so a symbol accumulating price_* flags has usually also stopped
        advancing -- this is where that shows.
        """
        return T.watermarks(dsn=dsn, symbol=symbol, limit=limit)

    @server.tool()
    @_surfaced
    def landing_payload(endpoint: str, symbol: Optional[str] = None) -> dict:
        """The most recent RAW vendor payload for an endpoint (and symbol).

        Ground truth when a field's meaning surprises you: what the vendor actually
        sent, which is what separates a loader bug from a feed change. Returns
        exactly one payload -- endpoint is required.
        """
        return T.landing_payload(dsn=dsn, endpoint=endpoint, symbol=symbol)

    @server.tool()
    @_surfaced
    def sharadar_files(
        table: Optional[str] = None,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The Sharadar file ledger, newest first: which bulk files and nightly
        deltas landed, when, from what request, with how many rows and bytes.

        table is stocks, funds, actions, tickers, fundamentals (or SEP, SFP, SF1);
        kind is full or delta; status is downloaded, superseded or deleted. The
        rows are in the files, not the database: this says whether tonight's delta
        landed, not what a bar was.
        """
        return T.sharadar_files(
            dsn=dsn, table=table, kind=kind, status=status, limit=limit
        )

    @server.tool()
    @_surfaced
    def macro_registry_status(code: Optional[str] = None) -> dict:
        """The indicator registry's state per series: panel and lifecycle state now,
        what it holds, the last availability and its age in days, the highest
        ingestion run and latest load, and its licence as served. code narrows it
        to one series."""
        return T.macro_registry_status(dsn=dsn, code=code)

    @server.tool()
    @_surfaced
    def macro_ingestion_runs(
        status: Optional[str] = None,
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The indicator loads in the lineage log -- the nightly upkeep, the backfill
        and the release calendar -- with timings, row counts and failures."""
        return T.macro_ingestion_runs(dsn=dsn, status=status, since=since, limit=limit)

    @server.tool()
    @_surfaced
    def macro_dq(
        check_name: Optional[str] = None,
        severity: Optional[str] = None,
        state: str = "open",
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> dict:
        """The indicator checks' flags (indicator_*) with detail and resolution
        history; check_name narrows to one check or an indicator_* glob. Resolving
        is `fafnir dq resolve`."""
        return T.macro_dq(
            dsn=dsn,
            check_name=check_name,
            severity=severity,
            state=state,
            since=since,
            limit=limit,
        )

    @server.tool()
    @_surfaced
    def schema_state() -> dict:
        """Applied migrations: is this host running the schema the repo expects?"""
        return T.schema_state(dsn=dsn)

    @server.tool()
    @_surfaced
    def sql_read(sql: str, limit: Optional[int] = None) -> dict:
        """Run an arbitrary read-only SELECT against the warehouse.

        Single statement, must begin with SELECT or WITH, runs in a read-only
        transaction as a role with no write privilege, capped at 500 rows. Use it
        for questions no named tool asks -- correlating flags across securities and
        dates is the main one. Changes go through the fafnir CLI, never here.
        """
        return T.sql_read(dsn=dsn, sql=sql, limit=limit)


__all__ = ["build_server", "INSTRUCTIONS", "ToolError"]
