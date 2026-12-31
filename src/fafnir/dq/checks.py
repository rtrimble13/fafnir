"""
Scheduled data-quality checks. Each check writes to ``ops.data_quality_flag``
rather than failing the load, so anomalies surface for review instead of silently
corrupting research data.

  * gaps      -- trading-calendar days with no price row (per active security),
                for securities that trade densely enough for a missing day to mean
                something; the rest get one `sparse_coverage` flag instead
  * outliers  -- implausible close-to-close moves not explained by a split
  * freshness -- securities whose latest price lags the market's latest date
  * identity  -- one ticker carrying more than one security row
  * profile   -- actively-traded securities with no sector/industry
  * dividends -- cash dividends whose ex-date close does not fall by them, net of
                the market's move (#490): a misdated or spurious dividend, which
                the adjusted series shows as a gain of about the yield
  * fundamentals -- the SF1 statements (#102): identities and ties, gaps and
                staleness, coverage, impossible or suspicious values, the TTM's
                quarterly series and the knowledge-interval chains. The loader
                writes the rest (restatements, corrections, estimated dates).
  * indicators -- the economic indicator vintages (ADR 0035 §4): releases missed,
                stale series, values outside their bounds, rebased histories,
                broken vintage chains and outlying revisions. The loader writes
                indicator_rejected and indicator_metadata_drift, and
                `indicators composite rebuild --verify` writes
                indicator_composite_mismatch.

These are deliberately set-based SQL so they scale across the universe.

Every check runs on a schedule over the same data, so each one flags a standing
condition *once* rather than once per pass: the insert skips any (security_id,
check_name, record_key) that is already sitting unresolved in the queue. Without
that, a security with 40 missing days would contribute 40 rows a night forever
and the open-DQ count `fafnir status` reports would grow without bound while the
number of real problems stayed flat. A condition with a different record_key -- a
new gap date, a later stale date -- is a different occurrence and is still
recorded. See ``repository.add_dq_flag_once``, which is the same rule for the
row-at-a-time callers.

A condition that has been ACCEPTED (0024) is skipped as well, and that is a
different statement from a resolution. Resolving is judged against the data, so it
frees the slot and a condition still present is written again on the next pass --
which is what makes the queue trustworthy. Acceptance says the condition is real,
permanent and has no repair: a vendor that has no bars for a security's first
decade will not produce them tomorrow. Each guard below therefore carries two
NOT EXISTS probes rather than one widened predicate, so both stay matched to a
partial index (ix_dq_flag_open_condition, ix_dq_flag_accepted_condition).
"""

from __future__ import annotations

import datetime as _dt
from typing import Optional, Sequence

from fafnir.db.connection import Database
from fafnir.logging_config import get_logger

logger = get_logger("dq")

DEFAULT_OUTLIER_THRESHOLD = 0.5  # 50% close-to-close move flags for review

# The share of its own calendar sessions a security must actually have a bar for
# before a missing session is evidence of anything.
#
# `gap` asks the exchange calendar what a session was and flags every one without a
# bar. That is the right question for a security that trades daily and the wrong one
# for a security that does not: MAIR's median daily volume is one share, ACOM holds
# bars for 26% of its sessions since 1998, and for names like these an absent bar is
# a fact about liquidity, not about the load. Flagging per session turned ~2,900 such
# securities into 599,808 rows and buried the ~29 that look genuinely broken.
#
# Below this density the security gets ONE `sparse_coverage` flag carrying the
# numbers, and no per-session gap flags. Above it, nothing changes. 0.80 is chosen
# to sit clear of both populations rather than between them: of the 200 securities
# with the most gap flags, 171 fall below it and 29 above, and the ones above are
# the ones whose missing days look like real holes. It is deliberately not a tuning
# knob for queue size -- moving it down hides broken securities, and moving it up
# starts flagging thin ones per session again.
GAP_MIN_SESSION_DENSITY = 0.80

# Density at which a security already known to be sparse is checked per session
# again: a band above GAP_MIN_SESSION_DENSITY, so a long thin history does not flip
# on one bar.
#
# Density is bars over sessions across the security's whole window, so a sparse
# security that now trades daily climbs by a hair each night. Without a band it
# crosses 0.80 on one ordinary bar and every missing session of its thin years is
# flagged at once: Enveric (sid 10989) went from 6,303 bars over 7,879 sessions
# (0.79997) to 6,304 over 7,880 (0.80000) on 2026-12-14 and wrote 1,576 gap flags
# for 1997-2017, a history whose sparse_coverage flag was accepted on 2026-09-10.
# "Known to be sparse" is an open or accepted sparse_coverage flag, which is the
# state the check itself records. A security with neither crosses at 0.80 exactly
# as before, so a dense security is never hidden by the band. The cost is the
# other direction: a known-sparse history with a long thin era (Enveric needs about
# 2,600 more daily bars to reach 0.85) keeps one flag instead of per-session flags
# for its recent missing days. Those are still what sparse_coverage reports.
GAP_SPARSE_EXIT_DENSITY = 0.85

# Sessions a security's window must span before its density means anything.
#
# Density over a handful of sessions is noise: a security with two bars and one
# missing day scores 0.67 and would be called sparse on the strength of a single
# absence. Below this many sessions the security is treated as dense and flagged
# per session as before -- the check declines to guess rather than guessing wrong.
# On this warehouse the guard costs almost nothing: of the 642 securities under the
# density threshold, 42 span fewer than 60 sessions and they hold 584 gap flags
# between them.
GAP_MIN_SESSIONS_FOR_DENSITY = 60

# Asset types whose price is published after the equity close, and how many trading
# days behind the market they are allowed to sit before that counts as stale.
#
# An open-end fund strikes NAV at 4pm ET and the vendor posts it that evening, so a
# nightly run timed for equities routinely finds a fund one day behind. Without this
# allowance check_freshness flags every fund every night on a record_key (its own
# last_date) that changes daily -- so add_dq_flag_once cannot dedupe it, and the
# queue grows by one row per fund per night forever. That unbounded growth is the
# exact failure the once-per-occurrence rule exists to prevent, reintroduced by a
# security whose price is simply published later. Delaying the whole nightly job for
# a handful of symbols would be the more expensive fix.
#
# The allowance is also granted to any security whose master row carries is_fund,
# unless its asset_type trades in sessions (SESSION_TRADED_ASSET_TYPES, below). The
# screener stores funds as 'equity' -- all 5,097 on this warehouse -- so an allowance
# keyed on asset_type alone never fired for any of them.
NAV_LAGGING_ASSET_TYPES = ("fund",)
NAV_LAG_TRADING_DAYS = 1

# Open sessions a security must be missing -- counting the market's latest -- before
# check_freshness calls it stale. NAV-priced securities get NAV_LAG_TRADING_DAYS on
# top of this.
#
# One was too few. FMP posts the bar for a thin warrant, unit or ETF a night late
# often enough that a one-session threshold turned the vendor's publishing lag into a
# queue: about 300 stale flags a night, 128 of the 173 still stuck on 2026-09-10 had
# missed exactly one session, and the 2026-09-09 sweep closed 15,391 that had simply
# taken the later bar. A queue that refills with the vendor's lag every night hides
# the few securities the loader has genuinely stopped reaching. Two is the smallest
# threshold the lag cannot meet on its own, and a security the nightly has really
# lost is two sessions behind one night later.
STALE_MIN_SESSIONS_BEHIND = 2


def stale_sessions_required(nav_priced: bool) -> int:
    """Open sessions a security must be missing before it counts as stale.

    Shared by :func:`check_freshness` and ``dq recheck`` through
    :func:`freshness_cutoff_params`, so the check and its negation cannot disagree
    about what "stale" means.
    """
    return STALE_MIN_SESSIONS_BEHIND + (NAV_LAG_TRADING_DAYS if nav_priced else 0)


# The reference dates check_freshness judges against, as CTEs to follow a WITH.
# Shared verbatim with ``dq recheck`` for the same reason as the constants above.
#
# ``cutoff`` holds, per class, the oldest last_date a security may carry and still be
# current: the Nth open session back from the market's latest date, N being
# :func:`stale_sessions_required`. Measured in sessions off the calendar rather than
# calendar days -- a Monday-morning run must not treat the weekend as lateness.
# Binds :func:`freshness_cutoff_params`.
FRESHNESS_CUTOFF_CTES = """
market_latest AS (
    -- Restricted to open sessions on the venue calendar. A money-market fund
    -- strikes a NAV seven days a week, so an unrestricted max(trade_date) lands on
    -- a Saturday whenever one of them is loaded -- and then every security whose
    -- last bar is Friday's is "behind the market" and the whole universe is
    -- flagged stale at once.
    SELECT max(p.trade_date) AS d
      FROM core.daily_price p
      JOIN ref.trading_calendar c
        ON c.trade_date = p.trade_date
       AND c.exchange_code = %s AND c.is_open
),
cutoff AS (
    SELECT COALESCE(
               (SELECT min(c.trade_date)
                  FROM (SELECT trade_date
                          FROM ref.trading_calendar
                         WHERE exchange_code = %s AND is_open
                           AND trade_date <= (SELECT d FROM market_latest)
                         ORDER BY trade_date DESC
                         LIMIT %s) c),
               (SELECT d FROM market_latest)
           ) AS listed_d,
           COALESCE(
               (SELECT min(c.trade_date)
                  FROM (SELECT trade_date
                          FROM ref.trading_calendar
                         WHERE exchange_code = %s AND is_open
                           AND trade_date <= (SELECT d FROM market_latest)
                         ORDER BY trade_date DESC
                         LIMIT %s) c),
               (SELECT d FROM market_latest)
           ) AS nav_d
)
"""

# Asset types that trade in exchange sessions even when the master also marks the
# row is_fund: an ETF prints a session close, not a NAV struck after it. Kept equal
# to fafnir.ingest.daily_price.SESSION_TRADED_ASSET_TYPES -- a test pins the two --
# so the loader and this check agree on which securities are NAV-priced.
SESSION_TRADED_ASSET_TYPES = ("etf",)

# Whether the security aliased ``s`` is priced at a NAV: a NAV asset type, or is_fund
# on anything that does not trade in sessions -- the loader's _is_nav_priced rule.
# COALESCE keeps a fund with no asset_type NAV-priced here as it is there. Binds the
# NAV asset types; the session-traded types are literals from the constant above.
NAV_PRICED_PREDICATE = (
    "(s.asset_type = ANY(%s::text[]) OR (s.is_fund AND COALESCE(s.asset_type, '') "
    "NOT IN (" + ", ".join(f"'{t}'" for t in SESSION_TRADED_ASSET_TYPES) + ")))"
)


def freshness_cutoff_params(exchange_code: str) -> tuple:
    """The values :data:`FRESHNESS_CUTOFF_CTES` binds, in placeholder order."""
    return (
        exchange_code,
        exchange_code,
        stale_sessions_required(False),
        exchange_code,
        stale_sessions_required(True),
    )


# A security's own delivery lag (#285): how many sessions late its vendor delivers
# its bars, measured from the bars themselves.
#
# Some thin Sharadar ETFs (SFP, under 500 shares a day) get their bars days late: on
# 2026-11-25 the 26 flagged stale that night had their bars for 11-02..11-20 loaded a
# median of 5 days, p90 11, max 15 after the trade date. A late bar is not a missing
# one, but the two fixed thresholds read it as one: `stale` once a security is
# STALE_MIN_SESSIONS_BEHIND sessions behind, `gap` once a later bar exists. The bar
# lands a few nights on, `dq recheck` closes the flag, and the next late bar opens
# it again -- 26 of 26 new stale flags and 7 of 11 new gaps that night were on
# securities whose same check had been closed twice or more. A queue of them hides
# the feed that really stopped.
#
# So each security's allowance is its own measured lag. A bar's lag is the open
# sessions between its trade date and the day (UTC) it was loaded: 0 or 1 for a bar
# delivered that night. Over the security's last DELIVERY_LAG_BARS such bars from the
# last DELIVERY_LAG_WINDOW_DAYS, the lag's 90th percentile, less the one session of
# a bar delivered on time, is its allowance, at most DELIVERY_LAG_MAX_ALLOWANCE
# sessions. Only delivery counts: a bar loaded more than DELIVERY_LAG_HORIZON
# sessions late was a backfill or a correction, not latency, and a day that loaded
# more than DELIVERY_LAG_BULK_BARS of the security's window was a history load (a
# mint, a re-pull). A security with fewer than DELIVERY_LAG_MIN_BARS such bars, or
# a 90th percentile below 2 sessions, has no allowance, and the checks are as
# before.
DELIVERY_LAG_WINDOW_DAYS = 90
DELIVERY_LAG_BARS = 20
DELIVERY_LAG_MIN_BARS = 5
DELIVERY_LAG_HORIZON = 20
DELIVERY_LAG_BULK_BARS = 5
DELIVERY_LAG_MAX_ALLOWANCE = 8

# The most open sessions behind a security may be before `stale` calls it so,
# whatever its delivery lag: a feed that really stopped is caught within two weeks.
STALE_MAX_SESSIONS_BEHIND = 10

# The newest open session holding a bar, as FRESHNESS_CUTOFF_CTES' market_latest
# finds it. Binds the exchange.
LATEST_SESSION_SQL = """
    SELECT max(p.trade_date)
      FROM core.daily_price p
      JOIN ref.trading_calendar c
        ON c.trade_date = p.trade_date
       AND c.exchange_code = %s AND c.is_open"""

#: The reference day for a query that already holds FRESHNESS_CUTOFF_CTES: its
#: market_latest, not a second scan of core.daily_price.
MARKET_LATEST = "SELECT d FROM market_latest"


def delivery_lag_ctes(reference: str = LATEST_SESSION_SQL) -> str:
    """Each security's delivery lag allowance, as CTEs to follow a WITH, shared
    verbatim by check_freshness, check_gaps and their negations in ``dq recheck``.
    ``reference`` is the day the lag is judged to: :data:`LATEST_SESSION_SQL` by
    default, :data:`MARKET_LATEST` after FRESHNESS_CUTOFF_CTES. Binds
    :func:`delivery_lag_params`.

    ``lag_days`` numbers every calendar day of the window by the open sessions up
    to it, so the sessions between two days (a weekend load included) are a
    difference. ``delivery_lag`` holds ``allowance`` for the securities that have
    one."""
    return f"""
lag_ref AS (
    SELECT ({reference}) AS d
),
lag_days AS (""" + _DELIVERY_LAG_BODY


_DELIVERY_LAG_BODY = """
    SELECT g.d::date AS d, count(c.trade_date) OVER (ORDER BY g.d) AS n
      FROM generate_series(
               (SELECT d FROM lag_ref) - %s::int,
               (SELECT d FROM lag_ref) + %s::int,
               interval '1 day') AS g(d)
      LEFT JOIN ref.trading_calendar c
        ON c.exchange_code = %s AND c.is_open AND c.trade_date = g.d::date
),
lag_bars AS (
    SELECT p.security_id, p.trade_date,
           (p.loaded_at AT TIME ZONE 'UTC')::date AS loaded_d,
           count(*) OVER (PARTITION BY p.security_id,
                                       (p.loaded_at AT TIME ZONE 'UTC')::date) AS same_day
      FROM core.daily_price p
     WHERE p.trade_date > (SELECT d FROM lag_ref) - %s::int
),
lag_sessions AS (
    SELECT b.security_id, ld.n - td.n AS lag,
           row_number() OVER (PARTITION BY b.security_id
                              ORDER BY b.trade_date DESC) AS k
      FROM lag_bars b
      JOIN lag_days td ON td.d = b.trade_date
      JOIN lag_days ld ON ld.d = b.loaded_d
     WHERE b.same_day <= %s
       AND ld.n - td.n BETWEEN 0 AND %s
),
delivery_lag AS (
    SELECT security_id,
           percentile_disc(0.9) WITHIN GROUP (ORDER BY lag) AS lag_p90,
           LEAST(percentile_disc(0.9) WITHIN GROUP (ORDER BY lag) - 1, %s) AS allowance
      FROM lag_sessions
     WHERE k <= %s
     GROUP BY security_id
    HAVING count(*) >= %s
       AND percentile_disc(0.9) WITHIN GROUP (ORDER BY lag) >= 2
)
"""


def delivery_lag_params(exchange_code: str, *, own_reference: bool = True) -> tuple:
    """The values :func:`delivery_lag_ctes` binds, in placeholder order:
    ``own_reference`` for its default reference day, which binds the exchange."""
    return (*((exchange_code,) if own_reference else ()),) + (
        DELIVERY_LAG_WINDOW_DAYS,
        DELIVERY_LAG_WINDOW_DAYS,
        exchange_code,
        DELIVERY_LAG_WINDOW_DAYS,
        DELIVERY_LAG_BULK_BARS,
        DELIVERY_LAG_HORIZON,
        DELIVERY_LAG_MAX_ALLOWANCE,
        DELIVERY_LAG_BARS,
        DELIVERY_LAG_MIN_BARS,
    )


def sessions_between_sql(earlier: str, later: str) -> str:
    """SQL for the open sessions after day ``earlier`` up to day ``later``, from
    :func:`delivery_lag_ctes`' ``lag_days``; NULL for a day outside its window."""
    return (
        f"((SELECT n FROM lag_days WHERE d = ({later}))"
        f" - (SELECT n FROM lag_days WHERE d = ({earlier})))"
    )


def stale_past_lag_sql(last_date: str, nav: str) -> str:
    """SQL true when a security already behind the fixed threshold (its last bar on
    ``last_date``; ``nav`` says it is NAV-priced) is behind its delivery lag too:
    :func:`stale_sessions_required` plus the allowance in ``delivery_lag`` (aliased
    ``dl``), at most :data:`STALE_MAX_SESSIONS_BEHIND`. True for a security with no
    allowance. Binds :data:`STALE_PAST_LAG_PARAMS`."""
    behind = sessions_between_sql(last_date, "SELECT d FROM lag_ref")
    return (
        f"(dl.allowance IS NULL OR COALESCE({behind}, %s) >= LEAST("
        f"CASE WHEN {nav} THEN %s ELSE %s END + dl.allowance, %s))"
    )


#: What :func:`stale_past_lag_sql` binds: a behind count for a day outside the
#: window (far enough), the two classes' thresholds, and the ceiling.
STALE_PAST_LAG_PARAMS = (
    1_000_000,
    stale_sessions_required(True),
    stale_sessions_required(False),
    STALE_MAX_SESSIONS_BEHIND,
)


def gap_awaited_sql(session: str) -> str:
    """SQL true when a missing ``session`` is within its security's delivery lag
    (``delivery_lag`` aliased ``dl``): its bar is still expected, so it is no gap
    yet. False for a security with no allowance. Binds nothing."""
    since = sessions_between_sql(session, "SELECT d FROM lag_ref")
    return f"COALESCE(dl.allowance IS NOT NULL AND {since} <= dl.allowance, FALSE)"


def gap_exit_density(min_density: float, exit_density: Optional[float] = None) -> float:
    """The density at which a known-sparse security leaves the sparse path:
    ``exit_density`` as given, else :data:`GAP_SPARSE_EXIT_DENSITY`, never below
    ``min_density``. An exit below the entry would let a known-sparse security
    leave the sparse path before a new one joins it, so that is refused."""
    if exit_density is None:
        return max(GAP_SPARSE_EXIT_DENSITY, min_density)
    if exit_density < min_density:
        raise ValueError(
            f"exit_density {exit_density} is below min_density {min_density}: "
            "a known-sparse security would leave the sparse path before a new one "
            "joins it"
        )
    return exit_density


def known_sparse_sql(security_id: str) -> str:
    """SQL true when the security ``security_id`` names is already known to be
    sparse: it holds an open or an accepted ``sparse_coverage`` flag. Binds
    nothing. Shared by :func:`check_gaps` and its recheck negations, so the band of
    :data:`GAP_SPARSE_EXIT_DENSITY` cannot be read two ways."""
    return (
        "EXISTS (SELECT 1 FROM ops.data_quality_flag sc"
        " WHERE sc.check_name = 'sparse_coverage'"
        f" AND sc.security_id = {security_id}"
        " AND (sc.resolved_at IS NULL OR sc.accepted_at IS NOT NULL))"
    )


def sparse_sql(sessions: str, density: str, known_sparse: str) -> str:
    """SQL true when a window of ``sessions`` at ``density`` is sparse: long enough
    for density to mean anything, and under :data:`GAP_MIN_SESSION_DENSITY`, or
    under :data:`GAP_SPARSE_EXIT_DENSITY` for a security ``known_sparse`` already.
    Binds, in order: min_sessions, min_density, exit_density."""
    return (
        f"({sessions} >= %s AND ({density} < %s"
        f" OR ({known_sparse} AND {density} < %s)))"
    )


def check_gaps(
    db: Database,
    exchange_code: str = "NASDAQ",
    limit_securities: int = 0,
    min_density: float = GAP_MIN_SESSION_DENSITY,
    min_sessions: int = GAP_MIN_SESSIONS_FOR_DENSITY,
    exit_density: Optional[float] = None,
) -> int:
    """Flag trading days (per the calendar) missing from core.daily_price.

    Only checks securities that have at least one price row, between their own
    min and max loaded date, and only those holding a bar for at least
    ``min_density`` of the sessions in that window -- see
    :data:`GAP_MIN_SESSION_DENSITY`. A security below that line gets a single
    ``sparse_coverage`` flag instead of one flag per session it did not trade.
    A window shorter than ``min_sessions`` is too short for density to mean
    anything, so those securities stay on the per-session path. A session within
    its security's delivery lag is not a gap yet: its bar is still expected
    (:func:`delivery_lag_ctes`, #285).

    Returns the number of new flags written, of both kinds -- a condition already
    open in the queue is not flagged again.
    """
    exit_density = gap_exit_density(min_density, exit_density)
    limit_clause = f"LIMIT {int(limit_securities)}" if limit_securities else ""
    row = db.fetchone(
        f"""
        WITH {delivery_lag_ctes()},
        bounds AS (
            SELECT security_id, min(trade_date) AS dmin, max(trade_date) AS dmax,
                   count(*) AS bars
            FROM core.daily_price GROUP BY security_id {limit_clause}
        ),
        coverage AS (
            SELECT b.security_id, b.dmin, b.dmax, b.bars,
                   count(c.trade_date) AS sessions
            FROM bounds b
            JOIN ref.trading_calendar c
              ON c.exchange_code = %s AND c.is_open
             AND c.trade_date BETWEEN b.dmin AND b.dmax
            GROUP BY 1, 2, 3, 4
        ),
        measured AS (
            SELECT *, bars::numeric / nullif(sessions, 0) AS density,
                   {known_sparse_sql("coverage.security_id")} AS known_sparse
            FROM coverage
        ),
        classified AS (
            SELECT *, {sparse_sql("sessions", "density", "known_sparse")} AS is_sparse
            FROM measured
        ),
        dense AS (
            SELECT * FROM classified WHERE NOT is_sparse
        ),
        sparse AS (
            SELECT * FROM classified WHERE is_sparse
        ),
        detected AS (
            SELECT d.security_id,
                   jsonb_build_object('trade_date', c.trade_date::text) AS record_key,
                   dl.allowance
            FROM dense d
            JOIN ref.trading_calendar c
              ON c.exchange_code = %s AND c.is_open
             AND c.trade_date BETWEEN d.dmin AND d.dmax
            LEFT JOIN core.daily_price p
              ON p.security_id = d.security_id AND p.trade_date = c.trade_date
            LEFT JOIN delivery_lag dl ON dl.security_id = d.security_id
            WHERE p.security_id IS NULL
              -- a session within the security's delivery lag: its bar is still
              -- expected (#285)
              AND NOT {gap_awaited_sql("c.trade_date")}
        ),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT d.security_id, 'core.daily_price', d.record_key, 'gap', 'warn',
                   jsonb_build_object('exchange', %s::text)
                   || CASE WHEN d.allowance IS NULL THEN '{{}}'::jsonb
                           ELSE jsonb_build_object('delivery_lag_sessions', d.allowance)
                      END,
                   now()
            FROM detected d
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'gap'
                  AND f.security_id = d.security_id
                  AND f.record_key = d.record_key
                  AND f.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'gap'
                  AND f.security_id = d.security_id
                  AND f.record_key = d.record_key
                  AND f.accepted_at IS NOT NULL
            )
            RETURNING 1
        ),
        -- One row per security, keyed on an empty record_key so the condition
        -- dedupes for the life of the security. The window moves every night as
        -- new bars land; keying on it would defeat add_dq_flag_once and grow the
        -- queue by one row per sparse security per night, which is the failure
        -- NAV_LAG_TRADING_DAYS exists to prevent elsewhere. The moving numbers
        -- live in `detail`, which does not participate in the dedupe.
        written_sparse AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT s.security_id, 'core.daily_price', '{{}}'::jsonb,
                   'sparse_coverage', 'info',
                   jsonb_build_object('bars', s.bars,
                                      'sessions', s.sessions,
                                      'density', round(s.density, 4)::float8,
                                      'from', s.dmin::text,
                                      'to', s.dmax::text,
                                      'exchange', %s::text),
                   now()
            FROM sparse s
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'sparse_coverage'
                  AND f.security_id = s.security_id
                  AND f.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'sparse_coverage'
                  AND f.security_id = s.security_id
                  AND f.accepted_at IS NOT NULL
            )
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM detected)       AS detected,
               (SELECT count(*) FROM written)        AS flagged,
               (SELECT count(*) FROM sparse)         AS sparse_securities,
               (SELECT count(*) FROM written_sparse) AS sparse_flagged
        """,
        (
            *delivery_lag_params(exchange_code),
            exchange_code,
            min_sessions,
            min_density,
            exit_density,
            exchange_code,
            exchange_code,
            exchange_code,
        ),
    )
    logger.info(
        "gap check: %d missing days, %d newly flagged; "
        "%d securities below %.0f%% session density, %d newly flagged sparse",
        row["detected"],
        row["flagged"],
        row["sparse_securities"],
        min_density * 100,
        row["sparse_flagged"],
    )
    return int(row["flagged"]) + int(row["sparse_flagged"])


def check_outliers(db: Database, threshold: float = DEFAULT_OUTLIER_THRESHOLD) -> int:
    """Flag close-to-close moves exceeding ``threshold`` not explained by a split.

    Returns the number of new flags written; a move already open in the queue is
    not flagged again on the next pass over the same bars.
    """
    row = db.fetchone(
        """
        WITH moves AS (
            SELECT security_id, trade_date, close,
                   lag(close) OVER (PARTITION BY security_id ORDER BY trade_date) AS prev_close
            FROM core.daily_price
        ),
        detected AS (
            SELECT m.security_id, m.trade_date, m.close, m.prev_close,
                   abs(m.close - m.prev_close) / m.prev_close AS move
            FROM moves m
            WHERE m.prev_close IS NOT NULL AND m.prev_close > 0
              AND abs(m.close - m.prev_close) / m.prev_close > %s
              AND NOT EXISTS (
                    SELECT 1 FROM core.corporate_action ca
                    WHERE ca.security_id = m.security_id
                      AND ca.action_type = 'split'
                      AND ca.ex_date = m.trade_date)
        ),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT d.security_id, 'core.daily_price',
                   jsonb_build_object('trade_date', d.trade_date::text),
                   'outlier', 'warn',
                   jsonb_build_object('move', d.move::float8,
                                      'close', d.close::float8,
                                      'prev_close', d.prev_close::float8),
                   now()
            FROM detected d
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'outlier'
                  AND f.security_id = d.security_id
                  AND f.record_key = jsonb_build_object('trade_date', d.trade_date::text)
                  AND f.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'outlier'
                  AND f.security_id = d.security_id
                  AND f.record_key = jsonb_build_object('trade_date', d.trade_date::text)
                  AND f.accepted_at IS NOT NULL
            )
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM detected) AS detected,
               (SELECT count(*) FROM written)  AS flagged
        """,
        (threshold,),
    )
    logger.info(
        "outlier check: %d moves over threshold (%.0f%%), %d newly flagged",
        row["detected"],
        threshold * 100,
        row["flagged"],
    )
    return int(row["flagged"])


def check_freshness(db: Database, exchange_code: str = "NASDAQ") -> int:
    """Flag actively-trading securities whose latest price lags the market latest.

    Keyed on the security's own last loaded date, so a security that stays stale
    is flagged once; one that takes a bar and then falls behind again is a new
    occurrence and is flagged again.

    "The market's latest date" is the newest date carrying a bar *that is an open
    session on the calendar*. Some securities -- money-market funds especially --
    publish a price on days the market is shut, and one such bar is enough to move
    an unrestricted max(trade_date) onto a weekend and make every other security
    in the universe look a session behind.

    A security is stale once it is missing :data:`STALE_MIN_SESSIONS_BEHIND` open
    sessions, counting the market's latest. Securities priced at a NAV struck after
    the equity close -- :data:`NAV_LAGGING_ASSET_TYPES`, or ``is_fund`` -- get
    :data:`NAV_LAG_TRADING_DAYS` more. The reference dates are
    :data:`FRESHNESS_CUTOFF_CTES`, which ``dq recheck`` negates. A security whose
    vendor delivers its bars late has its measured delivery lag on top
    (:func:`delivery_lag_ctes`, #285), at most :data:`STALE_MAX_SESSIONS_BEHIND`
    sessions in all, and the flag's detail carries it (``delivery_lag_sessions``).

    A security no vendor feeds (``feed_frozen_on`` set, ADR 0020) is skipped: it
    trades, but nothing is expected to reach it, so there is no feed to measure.
    """
    row = db.fetchone(
        f"""
        WITH {FRESHNESS_CUTOFF_CTES}, {delivery_lag_ctes(MARKET_LATEST)},
        behind AS (
            SELECT s.security_id, max(p.trade_date) AS last_date, ml.d AS market_date,
                   ({NAV_PRICED_PREDICATE}) AS nav
            FROM core.security s
            JOIN core.daily_price p ON p.security_id = s.security_id
            CROSS JOIN market_latest ml
            CROSS JOIN cutoff co
            WHERE s.is_actively_trading AND s.feed_frozen_on IS NULL
            GROUP BY s.security_id, s.asset_type, s.is_fund,
                     ml.d, co.listed_d, co.nav_d
            HAVING max(p.trade_date) < CASE
                       WHEN {NAV_PRICED_PREDICATE} THEN co.nav_d
                       ELSE co.listed_d
                   END
        ),
        -- And behind its own delivery lag too, where it has one (#285).
        detected AS (
            SELECT b.security_id, b.last_date, b.market_date, dl.allowance
              FROM behind b
              LEFT JOIN delivery_lag dl ON dl.security_id = b.security_id
             WHERE {stale_past_lag_sql("b.last_date", "b.nav")}
        ),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT d.security_id, 'core.daily_price',
                   jsonb_build_object('last_date', d.last_date::text),
                   'stale', 'warn',
                   jsonb_build_object('market_date', d.market_date::text)
                   || CASE WHEN d.allowance IS NULL THEN '{{}}'::jsonb
                           ELSE jsonb_build_object('delivery_lag_sessions', d.allowance)
                      END,
                   now()
            FROM detected d
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'stale'
                  AND f.security_id = d.security_id
                  AND f.record_key = jsonb_build_object('last_date', d.last_date::text)
                  AND f.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'stale'
                  AND f.security_id = d.security_id
                  AND f.record_key = jsonb_build_object('last_date', d.last_date::text)
                  AND f.accepted_at IS NOT NULL
            )
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM detected) AS detected,
               (SELECT count(*) FROM written)  AS flagged
        """,
        (
            *freshness_cutoff_params(exchange_code),
            *delivery_lag_params(exchange_code, own_reference=False),
            list(NAV_LAGGING_ASSET_TYPES),
            list(NAV_LAGGING_ASSET_TYPES),
            *STALE_PAST_LAG_PARAMS,
        ),
    )
    logger.info(
        "freshness check: %d stale securities, %d newly flagged",
        row["detected"],
        row["flagged"],
    )
    return int(row["flagged"])


def check_duplicate_identity(db: Database) -> int:
    """Flag tickers carried by more than one row in ``core.security``.

    A ticker names one issuer at a time, so two rows under one symbol means the
    company's identity has forked: its bars sit on one security_id while the ticker
    resolves to another. The read path cannot detect this -- it asks for one
    security and gets one -- so nothing downstream ever complains, which is how
    4,321 forked tickers accumulated over three weeks without a single failed run.

    Keyed on the symbol rather than on a security_id, and flagged against the row
    holding the *oldest* identity, so re-forking the same ticker tomorrow does not
    open a second flag for the same condition. `detail` carries the competing ids
    and how many of them have no bars, which is what says whether this is a repair
    (shells to delete) or a genuine reuse to leave alone.

    Repair, then resolve: deleting the shells and re-pointing ``core.symbol_xref``
    is what closes this, not the resolve.

    Shaped to match ``var/fafnir-fixes-2026-09-06/survey-duplicate-securities.sql``,
    which measured this against production: a correlated EXISTS per security row
    against ``core.daily_price`` (partitioned on trade_date, ~150M rows, so a probe
    by security_id alone cannot prune and hits every partition) exceeded the read
    role's statement_timeout. One pass building the distinct set, joined, is the
    form that finishes -- and the forked groups are resolved first so the bar
    lookup covers ~18k rows rather than the whole master.
    """
    row = db.fetchone("""
        WITH groups AS (
            SELECT primary_symbol
              FROM core.security
             WHERE source = 'fmp'
             GROUP BY primary_symbol
            HAVING count(*) > 1
        ),
        withbars AS (
            SELECT DISTINCT security_id FROM core.daily_price
        ),
        forked AS (
            SELECT s.primary_symbol,
                   min(s.security_id) AS anchor_id,
                   count(*)           AS row_count,
                   count(*) FILTER (WHERE b.security_id IS NULL)
                       AS rows_without_bars,
                   count(DISTINCT s.company_name) AS distinct_names
              FROM core.security s
              JOIN groups g USING (primary_symbol)
              LEFT JOIN withbars b ON b.security_id = s.security_id
             WHERE s.source = 'fmp'
             GROUP BY s.primary_symbol
        ),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT f.anchor_id, 'core.security',
                   jsonb_build_object('symbol', f.primary_symbol),
                   'security_duplicate_identity', 'warn',
                   jsonb_build_object(
                       'row_count', f.row_count,
                       'rows_without_bars', f.rows_without_bars,
                       'distinct_company_names', f.distinct_names
                   ),
                   now()
            FROM forked f
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag d
                WHERE d.check_name = 'security_duplicate_identity'
                  AND d.record_key = jsonb_build_object('symbol', f.primary_symbol)
                  AND d.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag d
                WHERE d.check_name = 'security_duplicate_identity'
                  AND d.record_key = jsonb_build_object('symbol', f.primary_symbol)
                  AND d.accepted_at IS NOT NULL
            )
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM forked)  AS detected,
               (SELECT count(*) FROM written) AS flagged
        """)
    logger.info(
        "identity check: %d forked tickers, %d newly flagged",
        row["detected"],
        row["flagged"],
    )
    return int(row["flagged"])


def check_missing_classification(db: Database) -> int:
    """Flag actively-traded securities with no sector or industry.

    Cheap, and it is the check whose absence let an eight-day outage read as a
    feature request. The classification is a screener field on every universe
    load, so a listed security without one means either the vendor omitted it or
    something in the write path dropped it -- and the second case is silent in
    every other signal the warehouse produces.

    Actively-traded only. Delisted rows legitimately predate the classification
    and cannot be refreshed: the universe load no longer sees them, and enriching
    them through `upsert_security` would insert rather than update.

    The classification is the one readers see (#109): the feeding vendor's, from
    ``core.v_security_classification``. A security Sharadar feeds is flagged when
    neither Sharadar's names nor core.security's give it a sector and industry.

    A fund the operator minted (`fafnir fund add`, ADR 0047) has none to give: its
    sectors are a split, in ``core.fund_mix``.
    """
    row = db.fetchone("""
        WITH detected AS (
            SELECT s.security_id, s.primary_symbol
              FROM core.security s
              JOIN core.v_security_classification c ON c.security_id = s.security_id
             WHERE s.is_actively_trading
               AND s.delisted_date IS NULL
               AND (c.sector_id IS NULL OR c.industry_id IS NULL)
               AND NOT (s.source = 'operator' AND s.asset_type = 'fund')
        ),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT d.security_id, 'core.security',
                   jsonb_build_object('symbol', d.primary_symbol),
                   'security_missing_classification', 'info',
                   '{}'::jsonb,
                   now()
            FROM detected d
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'security_missing_classification'
                  AND f.security_id = d.security_id
                  AND f.resolved_at IS NULL
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag f
                WHERE f.check_name = 'security_missing_classification'
                  AND f.security_id = d.security_id
                  AND f.accepted_at IS NOT NULL
            )
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM detected) AS detected,
               (SELECT count(*) FROM written)  AS flagged
        """)
    logger.info(
        "classification check: %d unclassified securities, %d newly flagged",
        row["detected"],
        row["flagged"],
    )
    return int(row["flagged"])


# ---------------------------------------------------------------------------
# Fundamentals (#102; plan doc/plans/fundamentals-sf1.md §6.5)
# ---------------------------------------------------------------------------
#
# Each check is a SELECT of the conditions it finds -- security_id, table_name,
# record_key, severity, detail -- written through _write_flags, which applies the
# same once-per-condition rule as every check above: no second row while one is
# open, none at all once one is accepted. A statement condition's record_key names
# the period, and the version where the check reads every version, so a restated
# version that still fails is a new condition and one that passes leaves the old
# flag to be resolved.
#
# "Current" is the load timeline's (superseded_at IS NULL): every knowledge version
# fafnir holds. "In force" is today's version of each period, the one a read as of
# today sees (ADR 0018).

STATEMENT_TABLES = (
    "core.income_statement",
    "core.balance_sheet",
    "core.cash_flow_statement",
)
CURRENT = "superseded_at IS NULL"
IN_FORCE = "superseded_at IS NULL AND known_to IS NULL"
#: A balance sheet balances within the larger of 0.5% of total assets and 1M of the
#: reporting currency (the build prompt's §6.4).
IDENTITY_SHARE, TIE_FLOOR = 0.005, 1_000_000
#: What SF1 leaves out of both liabilities and parent equity, so that assets exceed
#: their sum with nothing wrong. Nine in ten of the 144,841 flags of the first run on
#: production (2026-10-28) were these:
#: - noncontrolling interest, where the period's income shows NCI income: not flagged;
#: - minority interest before SFAS 160 moved it into equity (periods ending before
#:   MINORITY_IN_EQUITY_FROM), up to MINORITY_SHARE of total assets: not flagged.
#:   SF1 has no NCI income line for those years to say so;
#: - temporary (mezzanine) equity: a SPAC's redeemable shares, a pre-IPO company's
#:   redeemable preferred. The parent's equity is then a deficit and the gap at least
#:   TEMPORARY_EQUITY_SHARE of assets, or the company is a shell: info.
#: Liabilities and equity above total assets are none of these: an error, NCI or not.
MINORITY_IN_EQUITY_FROM = "2009-12-15"
MINORITY_SHARE = 0.20
TEMPORARY_EQUITY_SHARE = 0.20
SHELL_INDUSTRY = "Shell Companies"
#: Cash: the period's change against the cash flow's, within 2% of the balance
#: (restricted cash, which SF1's balance leaves out, makes small gaps).
CASH_TIE_SHARE = 0.02
#: From 2018 (ASU 2016-18) the cash flow reconciles cash and restricted cash together,
#: and SF1's balance still holds cash alone, so the change in restricted cash is the
#: gap: up to this share of the balance passes (Apple's is about 4%).
RESTRICTED_CASH_FROM, RESTRICTED_CASH_SHARE = "2018-01-01", 0.10
#: Consecutive periods: a quarter 8 to 18 weeks after the last (TTM contiguity,
#: 0036), a year 300 to 430 days.
QUARTER_GAP = (56, 126)
YEAR_GAP = (300, 430)
#: No period end in this many days while the security traded is a gap.
GAP_DAYS = 400
#: The panel's survivorship floor (decision 4): a leading gap counts from here.
COVERAGE_FLOOR = "1998-01-01"
#: An actively trading security whose latest period ended this long ago is stale,
#: on its own reporting cycle: the median spacing of its period ends in force over the
#: three years to its latest. A quarterly reporter (spacing up to 100 days) at 200
#: days, a half-yearly one (up to 200) at 300, an annual one at 500: a foreign private
#: issuer's 20-F or 40-F, a year and the four months the form allows. 349 of the 376
#: stale flags of 2026-10-28 were ADRs and Canadian filers.
FUNDAMENTALS_STALE_DAYS = 200
STALE_DAYS_BY_SPACING = ((100, FUNDAMENTALS_STALE_DAYS), (200, 300))
STALE_DAYS_ANNUAL = 500
#: How far back the spacing is measured from a security's latest period end.
CADENCE_DAYS = 1096
#: A filing this soon after its period end is implausible.
FILING_LAG_MIN_DAYS = 5
#: Four discrete quarters sum to the year; this many years' worth is a quarter
#: reported year to date.
YTD_RATIO = 1.5
#: Items that are never absent for a reporting company, by table: a zero between
#: two non-zero neighbours is suspect (probe item 6).
NEVER_ZERO = {
    "core.income_statement": ("revenue", "net_income", "weighted_average_shares"),
    "core.balance_sheet": (
        "total_assets",
        "total_liabilities",
        "total_equity_parent",
        "cash_and_equivalents",
        "shares_outstanding",
    ),
    "core.cash_flow_statement": ("net_cash_operating",),
}
#: Revenue can be negative at a financial company: SF1's is net of trading and
#: investment losses for banks, brokers and mortgage REITs. There a negative revenue
#: is info; a negative total assets or share count is an error for anyone.
FINANCIAL_SECTORS = ("Financial Services",)
FINANCIAL_INDUSTRIES = ("REIT - Mortgage",)
#: Items that cannot be negative, by table.
NEVER_NEGATIVE = {
    "core.income_statement": (
        "revenue",
        "weighted_average_shares",
        "weighted_average_shares_diluted",
    ),
    "core.balance_sheet": ("total_assets", "shares_outstanding"),
}

_VERSION_KEY = (
    "jsonb_build_object('period_type', t.period_type, "
    "'fiscal_date', t.fiscal_date::text, 'version_no', t.version_no)"
)
_PERIOD_KEY = (
    "jsonb_build_object('period_type', t.period_type, "
    "'fiscal_date', t.fiscal_date::text)"
)
#: A check that reads more than one table names the statement in its record_key:
#: the open-condition index is (check_name, security_id, record_key), so one period
#: failing in two tables would otherwise be one condition.
_STATEMENT = {
    "core.income_statement": "income",
    "core.balance_sheet": "balance_sheet",
    "core.cash_flow_statement": "cash_flow",
}


def _keyed(key: str, table: str) -> str:
    """``key`` (a jsonb_build_object) with the table's statement added."""
    return key.replace(
        "jsonb_build_object(",
        f"jsonb_build_object('statement', '{_STATEMENT[table]}', ",
        1,
    )


def _in(names: tuple[str, ...]) -> str:
    """A SQL list of vocabulary names, which are constants here."""
    assert all("'" not in n for n in names), names
    return ", ".join(f"'{n}'" for n in names) or "NULL"


def _classified_as(
    *, sectors: tuple[str, ...] = (), industries: tuple[str, ...] = ()
) -> str:
    """The securities readers see in these sectors or industries (the classification
    view, #109)."""
    return f"""
        SELECT c.security_id
          FROM core.v_security_classification c
          LEFT JOIN ref.sector r ON r.sector_id = c.sector_id
          LEFT JOIN ref.industry i ON i.industry_id = c.industry_id
         WHERE r.sector_name IN ({_in(sectors)})
            OR i.industry_name IN ({_in(industries)})"""


def _per_period(fields: str) -> str:
    """One condition per period from the failing current versions grouped by it:
    the latest failing version's ``fields`` (jsonb_build_object arguments over the
    alias ``t``), and every failing version's number."""
    return (
        f"(array_agg(jsonb_build_object({fields}, 'version_no', t.version_no)"
        " ORDER BY t.version_no DESC))[1]"
        " || jsonb_build_object('versions', jsonb_agg(t.version_no"
        " ORDER BY t.version_no))"
    )


def statements_exist(db: Database) -> bool:
    """Whether the statement tables are there: a database mid-migration has none."""
    return bool(
        db.fetchval(
            "SELECT bool_and(to_regclass(t) IS NOT NULL) FROM unnest(%s::text[]) t",
            (list(STATEMENT_TABLES),),
        )
    )


def _write_flags(
    db: Database, check: str, detected: str, params: tuple = (), *, what: str
) -> int:
    """Insert the conditions ``detected`` selects as ``check`` flags, once each.

    ``detected`` selects ``security_id, table_name, record_key, severity, detail``.
    Returns the number of new flags; the detected count is logged.
    """
    row = db.fetchone(
        f"""
        WITH detected AS ({detected}),
        written AS (
            INSERT INTO ops.data_quality_flag
                (security_id, table_name, record_key, check_name, severity,
                 detail, detected_at)
            SELECT d.security_id, d.table_name, d.record_key, %s, d.severity,
                   d.detail, now()
              FROM detected d
             WHERE NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = %s
                       AND f.security_id IS NOT DISTINCT FROM d.security_id
                       AND f.record_key = d.record_key
                       AND f.resolved_at IS NULL)
               AND NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = %s
                       AND f.security_id IS NOT DISTINCT FROM d.security_id
                       AND f.record_key = d.record_key
                       AND f.accepted_at IS NOT NULL)
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM detected) AS detected,
               (SELECT count(*) FROM written)  AS flagged
        """,
        (*params, check, check, check),
    )
    logger.info(
        "%s check: %d %s, %d newly flagged",
        check,
        row["detected"],
        what,
        row["flagged"],
    )
    return int(row["flagged"])


def detect_balance_sheet_identity() -> str:
    """Assets against liabilities and parent equity, per period: the current versions
    that do not balance once what SF1 leaves out is allowed for (see
    ``MINORITY_IN_EQUITY_FROM``). ``error`` if any version's gap is unexplained,
    ``info`` if every one is temporary equity. ``detail`` is the latest failing
    version's figures and ``reason``, and ``versions`` lists every failing one."""
    detail = _per_period(
        "'total_assets', t.total_assets::float8, "
        "'total_liabilities', t.total_liabilities::float8, "
        "'total_equity_parent', t.total_equity_parent::float8, "
        "'gap', t.gap::float8, 'tolerance', t.tol::float8, 'reason', t.reason"
    )
    return f"""
        WITH shell AS ({_classified_as(industries=(SHELL_INDUSTRY,))}),
        v AS (
            SELECT t.security_id, t.period_type, t.fiscal_date, t.version_no,
                   t.total_assets, t.total_liabilities, t.total_equity_parent,
                   t.total_assets - t.total_liabilities - t.total_equity_parent
                       AS gap,
                   greatest(abs(t.total_assets) * {IDENTITY_SHARE}, {TIE_FLOOR})
                       AS tol,
                   EXISTS (
                       SELECT 1 FROM core.income_statement i
                        WHERE i.security_id = t.security_id
                          AND i.period_type = t.period_type
                          AND i.fiscal_date = t.fiscal_date
                          AND i.{CURRENT}
                          AND coalesce(i.net_income_noncontrolling, 0) <> 0) AS nci,
                   sh.security_id IS NOT NULL AS shell
              FROM core.balance_sheet t
              LEFT JOIN shell sh ON sh.security_id = t.security_id
             WHERE t.{CURRENT}
               AND t.total_assets IS NOT NULL AND t.total_liabilities IS NOT NULL
               AND t.total_equity_parent IS NOT NULL
        ),
        judged AS (
            SELECT v.*,
                   CASE
                       WHEN v.gap < 0 THEN 'liabilities_and_equity_exceed_assets'
                       WHEN v.nci THEN NULL
                       WHEN v.fiscal_date < DATE '{MINORITY_IN_EQUITY_FROM}'
                        AND v.gap <= abs(v.total_assets) * {MINORITY_SHARE} THEN NULL
                       WHEN v.shell OR (v.total_equity_parent < 0 AND v.gap
                            >= abs(v.total_assets) * {TEMPORARY_EQUITY_SHARE})
                           THEN 'temporary_equity'
                       ELSE 'unexplained'
                   END AS reason
              FROM v
             WHERE abs(v.gap) > v.tol
        )
        SELECT t.security_id, 'core.balance_sheet' AS table_name,
               {_PERIOD_KEY} AS record_key,
               CASE WHEN bool_and(t.reason = 'temporary_equity') THEN 'info'
                    ELSE 'error' END AS severity,
               {detail} AS detail
          FROM judged t
         WHERE t.reason IS NOT NULL
         GROUP BY t.security_id, t.period_type, t.fiscal_date
        """


def check_balance_sheet_identity(db: Database) -> int:
    """:func:`detect_balance_sheet_identity`, written once per open condition."""
    return _write_flags(
        db,
        "balance_sheet_identity",
        detect_balance_sheet_identity(),
        what="balance sheets that do not balance",
    )


def detect_cash_flow_tie() -> str:
    """Operating, investing and financing cash flows and FX against the net change
    in cash, per period: the current versions that do not sum (``warn``)."""
    detail = _per_period(
        "'components', t.s::float8, "
        "'net_change_in_cash', t.net_change_in_cash::float8, "
        "'gap', (t.s - t.net_change_in_cash)::float8, 'tolerance', t.tol::float8"
    )
    return f"""
        WITH v AS (
            SELECT t.security_id, t.period_type, t.fiscal_date, t.version_no,
                   t.net_change_in_cash, x.s, x.tol
              FROM core.cash_flow_statement t
              CROSS JOIN LATERAL (
                    SELECT t.net_cash_operating + t.net_cash_investing
                           + t.net_cash_financing + coalesce(t.fx_effect_on_cash, 0)
                               AS s,
                           greatest(greatest(abs(t.net_cash_operating),
                                             abs(t.net_cash_investing),
                                             abs(t.net_cash_financing))
                                    * {IDENTITY_SHARE}, {TIE_FLOOR}) AS tol) x
             WHERE t.{CURRENT}
               AND t.net_cash_operating IS NOT NULL
               AND t.net_cash_investing IS NOT NULL
               AND t.net_cash_financing IS NOT NULL
               AND t.net_change_in_cash IS NOT NULL
               AND abs(x.s - t.net_change_in_cash) > x.tol
        )
        SELECT t.security_id, 'core.cash_flow_statement' AS table_name,
               {_PERIOD_KEY} AS record_key, 'warn' AS severity, {detail} AS detail
          FROM v t
         GROUP BY t.security_id, t.period_type, t.fiscal_date
        """


def check_cash_flow_tie(db: Database) -> int:
    """:func:`detect_cash_flow_tie`, written once per open condition."""
    return _write_flags(
        db,
        "cash_flow_tie",
        detect_cash_flow_tie(),
        what="cash flows that do not sum to the change in cash",
    )


def detect_cash_balance_tie() -> str:
    """The change in cash between consecutive balance sheets against the cash flow's
    net change, as in force today (``warn``), within ``CASH_TIE_SHARE`` of the
    balance, or ``RESTRICTED_CASH_SHARE`` from ``RESTRICTED_CASH_FROM``.

    Two consecutive gaps that cancel (within the smaller of their tolerances) are one
    balance sheet's cash out of line with both cash flows around it: one condition on
    that balance sheet (``item`` = cash_and_equivalents) rather than two on the cash
    flows. 11,264 of the first run's 94,581 flags were such pairs. A run of gaps each
    cancelling the last pairs from its start, (1, 2), (3, 4) and so on: alternating
    gaps are every other balance sheet out of line, not every one, and a last gap left
    over stands on its own cash flow."""
    return f"""
        WITH b AS (
            SELECT security_id, period_type, fiscal_date,
                   cash_and_equivalents AS cash,
                   lag(fiscal_date) OVER w AS prev_fd,
                   lag(cash_and_equivalents) OVER w AS prev_cash
              FROM core.balance_sheet
             WHERE {IN_FORCE}
            WINDOW w AS (PARTITION BY security_id, period_type ORDER BY fiscal_date)
        ),
        t AS (
            SELECT b.security_id, b.period_type, b.fiscal_date, b.prev_fd, b.cash,
                   b.prev_cash, c.net_change_in_cash AS ncf,
                   (b.cash - b.prev_cash) - c.net_change_in_cash AS gap,
                   greatest(greatest(abs(b.cash), abs(b.prev_cash))
                            * CASE WHEN b.fiscal_date >= DATE '{RESTRICTED_CASH_FROM}'
                                   THEN {RESTRICTED_CASH_SHARE}
                                   ELSE {CASH_TIE_SHARE} END,
                            {TIE_FLOOR}) AS tol
              FROM b
              JOIN core.cash_flow_statement c
                ON c.security_id = b.security_id AND c.period_type = b.period_type
               AND c.fiscal_date = b.fiscal_date AND c.{IN_FORCE}
             WHERE b.cash IS NOT NULL AND b.prev_cash IS NOT NULL
               AND c.net_change_in_cash IS NOT NULL
               AND b.fiscal_date - b.prev_fd BETWEEN
                   CASE b.period_type WHEN 'quarter' THEN {QUARTER_GAP[0]}
                                      ELSE {YEAR_GAP[0]} END
                   AND CASE b.period_type WHEN 'quarter' THEN {QUARTER_GAP[1]}
                                          ELSE {YEAR_GAP[1]} END
        ),
        f AS (
            SELECT t.*,
                   lead(t.prev_fd) OVER w AS next_prev_fd,
                   lead(t.fiscal_date) OVER w AS next_fd,
                   lead(t.gap) OVER w AS next_gap, lead(t.tol) OVER w AS next_tol,
                   lag(t.fiscal_date) OVER w AS last_fd,
                   lag(t.gap) OVER w AS last_gap, lag(t.tol) OVER w AS last_tol
              FROM t
             WHERE abs(t.gap) > t.tol
            WINDOW w AS (PARTITION BY t.security_id, t.period_type
                         ORDER BY t.fiscal_date)
        ),
        p AS (
            SELECT f.*,
                   coalesce(f.prev_fd = f.last_fd
                            AND abs(f.gap + f.last_gap) <= least(f.tol, f.last_tol),
                            false) AS closes
              FROM f
        ),
        r AS (
            SELECT p.*,
                   count(*) FILTER (WHERE NOT p.closes) OVER w AS run,
                   coalesce(lead(p.closes) OVER w, false) AS next_closes
              FROM p
            WINDOW w AS (PARTITION BY p.security_id, p.period_type
                         ORDER BY p.fiscal_date)
        ),
        -- An odd place in its run opens a pair when the next gap cancels it, and
        -- stands alone when none does; an even one is the pair's other half.
        s AS (
            SELECT r.*,
                   row_number() OVER (PARTITION BY r.security_id, r.period_type, r.run
                                      ORDER BY r.fiscal_date) AS place
              FROM r
        )
        SELECT t.security_id, 'core.cash_flow_statement' AS table_name,
               {_PERIOD_KEY} AS record_key, 'warn' AS severity,
               jsonb_build_object(
                   'cash', t.cash::float8, 'previous_cash', t.prev_cash::float8,
                   'previous_fiscal_date', t.prev_fd::text,
                   'net_change_in_cash', t.ncf::float8, 'gap', t.gap::float8,
                   'tolerance', t.tol::float8) AS detail
          FROM s t
         WHERE mod(t.place, 2) = 1 AND NOT t.next_closes
        UNION ALL
        SELECT t.security_id, 'core.balance_sheet' AS table_name,
               jsonb_build_object('period_type', t.period_type,
                                  'fiscal_date', t.fiscal_date::text,
                                  'item', 'cash_and_equivalents') AS record_key,
               'warn' AS severity,
               jsonb_build_object(
                   'cash', t.cash::float8,
                   'from_cash_flow', (t.prev_cash + t.ncf)::float8,
                   'gap', t.gap::float8, 'next_fiscal_date', t.next_fd::text,
                   'next_gap', t.next_gap::float8) AS detail
          FROM s t
         WHERE mod(t.place, 2) = 1 AND t.next_closes
        """


def check_cash_balance_tie(db: Database) -> int:
    """:func:`detect_cash_balance_tie`, written once per open condition."""
    return _write_flags(
        db,
        "cash_balance_tie",
        detect_cash_balance_tie(),
        what="periods whose change in cash does not meet the cash flow",
    )


def detect_fundamentals_gap() -> str:
    """A security that traded through more than ``GAP_DAYS`` without a period end in
    force, between two of its periods or before its first (``info``). A period that
    has filed since closes it, as do bars that no longer reach into the stretch."""
    return f"""
        WITH p AS (
            SELECT security_id, fiscal_date,
                   lag(fiscal_date) OVER (PARTITION BY security_id
                                          ORDER BY fiscal_date) AS prev_fd
              FROM (SELECT DISTINCT security_id, fiscal_date
                      FROM core.income_statement WHERE {IN_FORCE}) d
        ),
        inner_gaps AS (
            SELECT p.security_id, p.prev_fd AS from_d, p.fiscal_date AS to_d
              FROM p
             WHERE p.fiscal_date - p.prev_fd > {GAP_DAYS}
               AND EXISTS (SELECT 1 FROM core.daily_price d
                            WHERE d.security_id = p.security_id
                              AND d.trade_date > p.prev_fd
                              AND d.trade_date < p.fiscal_date)
        ),
        leading_gaps AS (
            SELECT p.security_id, ft.d AS from_d, p.fiscal_date AS to_d
              FROM p
              CROSS JOIN LATERAL (
                    SELECT greatest(min(d.trade_date), DATE '{COVERAGE_FLOOR}') AS d
                      FROM core.daily_price d
                     WHERE d.security_id = p.security_id) ft
             WHERE p.prev_fd IS NULL AND p.fiscal_date - ft.d > {GAP_DAYS}
        )
        SELECT g.security_id, 'core.income_statement' AS table_name,
               jsonb_build_object('from', g.from_d::text, 'to', g.to_d::text)
                   AS record_key,
               'info' AS severity,
               jsonb_build_object('days', g.to_d - g.from_d) AS detail
          FROM (SELECT * FROM inner_gaps UNION ALL SELECT * FROM leading_gaps) g
        """


def check_fundamentals_gap(db: Database) -> int:
    """:func:`detect_fundamentals_gap`, written once per open condition."""
    return _write_flags(
        db,
        "fundamentals_gap",
        detect_fundamentals_gap(),
        what="stretches traded without a statement",
    )


def _stale_allowed(spacing: str) -> str:
    """The days a period end may age, by the reporting cycle ``spacing`` (days)."""
    steps = " ".join(
        f"WHEN {spacing} <= {upto} THEN {days}" for upto, days in STALE_DAYS_BY_SPACING
    )
    return f"CASE {steps} ELSE {STALE_DAYS_ANNUAL} END"


def detect_fundamentals_stale() -> str:
    """An actively trading security whose latest period in force has aged past what
    its own reporting cycle allows (``STALE_DAYS_BY_SPACING``; ``warn``). A single
    period is an annual cycle. A later filing is a new occurrence, and ``dq
    recheck`` closes the old one."""
    allowed = _stale_allowed("c.spacing")
    return f"""
        WITH l AS (
            SELECT security_id, max(fiscal_date) AS fd
              FROM core.income_statement WHERE {IN_FORCE}
             GROUP BY security_id
        ),
        e AS (
            SELECT DISTINCT i.security_id, i.fiscal_date
              FROM core.income_statement i
              JOIN l ON l.security_id = i.security_id
             WHERE i.{IN_FORCE} AND i.fiscal_date > l.fd - {CADENCE_DAYS}
        ),
        c AS (
            SELECT g.security_id,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY g.d) AS spacing
              FROM (SELECT security_id,
                           fiscal_date - lag(fiscal_date) OVER (
                               PARTITION BY security_id ORDER BY fiscal_date) AS d
                      FROM e) g
             WHERE g.d IS NOT NULL
             GROUP BY g.security_id
        ),
        a AS (
            SELECT l.security_id, l.fd, {allowed} AS allowed
              FROM l LEFT JOIN c ON c.security_id = l.security_id
        )
        SELECT a.security_id, 'core.income_statement' AS table_name,
               jsonb_build_object('latest_fiscal_date', a.fd::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object('days', current_date - a.fd, 'allowed', a.allowed)
                   AS detail
          FROM a
          JOIN core.security s ON s.security_id = a.security_id
         WHERE s.is_actively_trading AND s.delisted_date IS NULL
           AND current_date - a.fd > a.allowed
        """


def check_fundamentals_stale(db: Database) -> int:
    """:func:`detect_fundamentals_stale`, written once per open condition."""
    return _write_flags(
        db,
        "fundamentals_stale",
        detect_fundamentals_stale(),
        what="trading securities with stale statements",
    )


def detect_fundamentals_currency_mismatch() -> str:
    """Statements in force reported in a currency other than the security's trading
    currency (``info``): the panel's price ratios are NULL for them."""
    return f"""
        SELECT t.security_id, 'core.income_statement' AS table_name,
               jsonb_build_object('reported_currency', t.reported_currency)
                   AS record_key,
               'info' AS severity,
               jsonb_build_object('trading_currency', coalesce(s.currency, 'USD'),
                                  'periods', count(*)) AS detail
          FROM core.income_statement t
          JOIN core.security s ON s.security_id = t.security_id
         WHERE t.{IN_FORCE} AND t.reported_currency IS NOT NULL
           AND t.reported_currency <> coalesce(s.currency, 'USD')
         GROUP BY t.security_id, t.reported_currency, s.currency
        """


def check_fundamentals_currency_mismatch(db: Database) -> int:
    """:func:`detect_fundamentals_currency_mismatch`, written once per open
    condition."""
    return _write_flags(
        db,
        "fundamentals_currency_mismatch",
        detect_fundamentals_currency_mismatch(),
        what="securities reporting in another currency",
    )


def check_fundamentals_unmapped_fields(db: Database) -> int:
    """SF1 columns the map does not know, landed in ``extra.unmapped``: one flag per
    column name, for no security (``info``). The taxonomy's growth signal."""
    return _write_flags(
        db,
        "fundamentals_unmapped_fields",
        f"""
        SELECT NULL::bigint AS security_id, 'core.income_statement' AS table_name,
               jsonb_build_object('field', k.key) AS record_key,
               'info' AS severity,
               jsonb_build_object('rows', count(*),
                                  'securities', count(DISTINCT t.security_id))
                   AS detail
          FROM core.income_statement t
          CROSS JOIN LATERAL jsonb_object_keys(t.extra -> 'unmapped') AS k(key)
         WHERE t.{CURRENT} AND jsonb_typeof(t.extra -> 'unmapped') = 'object'
         GROUP BY k.key
        """,
        what="unmapped SF1 columns",
    )


def _contiguous(a: str, b: str, da: str, db_: str) -> str:
    lo, hi = QUARTER_GAP
    return f"({a} - {b} = 1 AND {da} - {db_} BETWEEN {lo} AND {hi})"


def detect_fundamentals_ttm_incomplete() -> str:
    """Quarters in force whose trailing four are not contiguous, past a security's
    first three: a missing or mislabelled quarter. One condition per security and
    fiscal year, listing the quarters (``info``).

    A fiscal year whose quarters in force are Q2 and Q4 alone is a half-yearly
    reporter's (a foreign issuer's interim and annual figures): it has no trailing
    four to break, and is not judged. 1,757 of the first run's 11,727 flags were."""
    c3 = " AND ".join(
        (
            _contiguous("qn", "qn1", "fiscal_date", "d1"),
            _contiguous("qn1", "qn2", "d1", "d2"),
            _contiguous("qn2", "qn3", "d2", "d3"),
        )
    )
    return f"""
        WITH q AS (
            SELECT security_id, fiscal_date, fiscal_year, fiscal_period,
                   fiscal_year * 4 + substr(fiscal_period, 2)::int AS qn
              FROM core.income_statement
             WHERE period_type = 'quarter' AND {IN_FORCE}
        ),
        half AS (
            SELECT security_id, fiscal_year
              FROM q
             GROUP BY security_id, fiscal_year
            HAVING array_agg(DISTINCT fiscal_period::text
                             ORDER BY fiscal_period::text) = ARRAY['Q2', 'Q4']
        ),
        w AS (
            SELECT q.*, row_number() OVER w AS rn,
                   lag(qn, 1) OVER w AS qn1, lag(fiscal_date, 1) OVER w AS d1,
                   lag(qn, 2) OVER w AS qn2, lag(fiscal_date, 2) OVER w AS d2,
                   lag(qn, 3) OVER w AS qn3, lag(fiscal_date, 3) OVER w AS d3
              FROM q
            WINDOW w AS (PARTITION BY security_id ORDER BY fiscal_date)
        )
        SELECT security_id, 'core.income_statement' AS table_name,
               jsonb_build_object('fiscal_year', fiscal_year) AS record_key,
               'info' AS severity,
               jsonb_build_object('quarters',
                                  jsonb_agg(fiscal_period ORDER BY fiscal_date))
                   AS detail
          FROM w
         WHERE rn >= 4 AND NOT coalesce({c3}, false)
           AND NOT EXISTS (SELECT 1 FROM half h
                            WHERE h.security_id = w.security_id
                              AND h.fiscal_year = w.fiscal_year)
         GROUP BY security_id, fiscal_year
        """


def check_fundamentals_ttm_incomplete(db: Database) -> int:
    """:func:`detect_fundamentals_ttm_incomplete`, written once per open condition."""
    return _write_flags(
        db,
        "fundamentals_ttm_incomplete",
        detect_fundamentals_ttm_incomplete(),
        what="security-years with an incomplete TTM",
    )


def detect_fundamentals_negative_impossible() -> str:
    """A negative total assets, revenue or share count in a current version
    (``error``). A financial company's negative revenue alone is ``info``
    (``FINANCIAL_SECTORS``): SF1's revenue there is net of losses."""
    financial = _classified_as(
        sectors=FINANCIAL_SECTORS, industries=FINANCIAL_INDUSTRIES
    )
    parts = []
    for table, items in NEVER_NEGATIVE.items():
        cond = " OR ".join(f"t.{c} < 0" for c in items)
        found = ", ".join(
            f"'{c}', CASE WHEN t.{c} < 0 THEN t.{c}::float8 END" for c in items
        )
        others = " OR ".join(f"t.{c} < 0" for c in items if c != "revenue")
        if "revenue" in items:
            severity = (
                "CASE WHEN fin.security_id IS NOT NULL"
                f" AND NOT coalesce({others}, false) THEN 'info' ELSE 'error' END"
            )
            join = f"LEFT JOIN ({financial}) fin ON fin.security_id = t.security_id"
        else:
            severity, join = "'error'", ""
        parts.append(f"""
        SELECT t.security_id, '{table}' AS table_name,
               {_keyed(_VERSION_KEY, table)} AS record_key,
               {severity} AS severity, jsonb_strip_nulls(jsonb_build_object({found}))
                   AS detail
          FROM {table} t
          {join}
         WHERE t.{CURRENT} AND ({cond})""")
    return "\n        UNION ALL".join(parts)


def check_fundamentals_negative_impossible(db: Database) -> int:
    """:func:`detect_fundamentals_negative_impossible`, written once per open
    condition."""
    return _write_flags(
        db,
        "fundamentals_negative_impossible",
        detect_fundamentals_negative_impossible(),
        what="versions with an impossible negative",
    )


def check_fundamentals_coverage(db: Database) -> int:
    """An actively trading security SF1 has statements for (its master's
    ``first_quarter``) with none in force here (``info``). Logs coverage by sector:
    the share of such securities with a statement, by the sector readers see
    (#109)."""
    eligible = f"""
        SELECT DISTINCT s.security_id, c.sector_id,
               EXISTS (SELECT 1 FROM core.income_statement t
                        WHERE t.security_id = s.security_id AND t.{IN_FORCE})
                   AS covered
          FROM core.security s
          JOIN core.v_security_classification c ON c.security_id = s.security_id
          JOIN core.security_vendor_xref x
            ON x.security_id = s.security_id AND x.vendor = 'sharadar'
           AND x.valid_to IS NULL
          JOIN core.vendor_security v
            ON v.vendor = 'sharadar' AND v.vendor_table = 'fundamentals'
           AND v.vendor_key = x.vendor_key AND v.first_quarter IS NOT NULL
         WHERE s.is_actively_trading AND s.delisted_date IS NULL
    """
    by_sector = db.fetchall(f"""
        SELECT coalesce(r.sector_name, '(none)') AS sector, count(*) AS n,
               count(*) FILTER (WHERE e.covered) AS covered
          FROM ({eligible}) e
          LEFT JOIN ref.sector r ON r.sector_id = e.sector_id
         GROUP BY 1 ORDER BY 1
        """)
    for r in by_sector:
        logger.info(
            "fundamentals coverage: %s %d of %d (%.1f%%)",
            r["sector"],
            r["covered"],
            r["n"],
            100.0 * r["covered"] / r["n"],
        )
    return _write_flags(
        db,
        "fundamentals_coverage",
        f"""
        SELECT e.security_id, 'core.income_statement' AS table_name,
               '{{}}'::jsonb AS record_key, 'info' AS severity,
               '{{}}'::jsonb AS detail
          FROM ({eligible}) e
         WHERE NOT e.covered
        """,
        what="SF1-covered securities without statements",
    )


def detect_fundamentals_suspicious_zero() -> str:
    """A zero, in force, between two in-force neighbours that report the item: SF1's
    zero for an absent value where the company does report it (``info``)."""
    parts = []
    for table, items in NEVER_ZERO.items():
        lags = ", ".join(
            f"lag({c}) OVER w AS {c}_prev, lead({c}) OVER w AS {c}_next" for c in items
        )
        hits = " OR ".join(
            f"({c} = 0 AND {c}_prev <> 0 AND {c}_next <> 0)" for c in items
        )
        listed = ", ".join(
            f"CASE WHEN {c} = 0 AND {c}_prev <> 0 AND {c}_next <> 0 " f"THEN '{c}' END"
            for c in items
        )
        parts.append(f"""
        SELECT t.security_id, '{table}' AS table_name,
               {_keyed(_PERIOD_KEY, table)} AS record_key,
               'info' AS severity,
               jsonb_build_object('items', to_jsonb(array_remove(ARRAY[{listed}],
                                                                 NULL))) AS detail
          FROM (SELECT *, {lags}
                  FROM {table} WHERE {IN_FORCE}
                WINDOW w AS (PARTITION BY security_id, period_type
                             ORDER BY fiscal_date)) t
         WHERE {hits}""")
    return "\n        UNION ALL".join(parts)


def check_fundamentals_suspicious_zero(db: Database) -> int:
    """:func:`detect_fundamentals_suspicious_zero`, written once per open
    condition."""
    return _write_flags(
        db,
        "fundamentals_suspicious_zero",
        detect_fundamentals_suspicious_zero(),
        what="periods with a suspicious zero",
    )


def detect_fundamentals_implausible_filing_lag() -> str:
    """A filed version known less than ``FILING_LAG_MIN_DAYS`` after its period
    ended (``warn``): a filing date that is probably the period's. Read on the income
    statement, which every SF1 row carries."""
    return f"""
        SELECT t.security_id, 'core.income_statement' AS table_name,
               {_VERSION_KEY} AS record_key, 'warn' AS severity,
               jsonb_build_object('known_from', t.known_from::text,
                                  'days', t.known_from - t.fiscal_date) AS detail
          FROM core.income_statement t
         WHERE t.{CURRENT} AND t.knowledge_source = 'filed'
           AND t.known_from - t.fiscal_date < {FILING_LAG_MIN_DAYS}
        """


def check_fundamentals_implausible_filing_lag(db: Database) -> int:
    """:func:`detect_fundamentals_implausible_filing_lag`, written once per open
    condition."""
    return _write_flags(
        db,
        "fundamentals_implausible_filing_lag",
        detect_fundamentals_implausible_filing_lag(),
        what="filings implausibly close to their period end",
    )


def detect_fundamentals_ytd_suspect() -> str:
    """A fiscal year whose four quarters in force sum to more than ``YTD_RATIO``
    times the year: quarters reported year to date, not discretely (``warn``).
    Revenue, and operating cash flow, which 10-Qs report year to date.

    A fiscal year with two annual periods in force (a change of year end can label a
    transition period with the year it shares) is not judged: its quarters cannot be
    told apart by the label, and two annual rows would be two flags on one key."""
    parts = []
    for table, item in (
        ("core.income_statement", "revenue"),
        ("core.cash_flow_statement", "net_cash_operating"),
    ):
        parts.append(f"""
        SELECT q.security_id, '{table}' AS table_name,
               jsonb_build_object('fiscal_year', q.fiscal_year, 'item', '{item}')
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('quarters', q.s::float8, 'year', a.v::float8)
                   AS detail
          FROM (SELECT security_id, fiscal_year, count({item}) AS n,
                       sum({item}) AS s
                  FROM {table} WHERE period_type = 'quarter' AND {IN_FORCE}
                 GROUP BY security_id, fiscal_year) q
          JOIN (SELECT security_id, fiscal_year, min({item}) AS v
                  FROM {table} WHERE period_type = 'annual' AND {IN_FORCE}
                 GROUP BY security_id, fiscal_year
                HAVING count(*) = 1) a
            ON a.security_id = q.security_id AND a.fiscal_year = q.fiscal_year
         WHERE q.n = 4 AND a.v <> 0 AND abs(q.s) > {YTD_RATIO} * abs(a.v)""")
    return "\n        UNION ALL".join(parts)


def check_fundamentals_ytd_suspect(db: Database) -> int:
    """:func:`detect_fundamentals_ytd_suspect`, written once per open condition."""
    return _write_flags(
        db,
        "fundamentals_ytd_suspect",
        detect_fundamentals_ytd_suspect(),
        what="years whose quarters look year to date",
    )


def detect_fundamentals_version_chain() -> str:
    """A period whose current versions do not chain: each ``known_to`` the next
    ``known_from``, only the last open (ADR 0018; ``error``). The loader keeps this;
    a break means a write went around it, and only the repair on the host closes
    it."""
    parts = []
    for table in STATEMENT_TABLES:
        parts.append(f"""
        SELECT security_id, '{table}' AS table_name,
               jsonb_build_object('statement', '{_STATEMENT[table]}',
                                  'period_type', period_type,
                                  'fiscal_date', fiscal_date::text) AS record_key,
               'error' AS severity,
               jsonb_build_object('versions', jsonb_agg(
                   jsonb_build_object('version_no', version_no,
                                      'known_from', known_from::text,
                                      'known_to', known_to::text)
                   ORDER BY known_from, version_no)) AS detail
          FROM (SELECT security_id, period_type, fiscal_date, version_no,
                       known_from, known_to,
                       lead(known_from) OVER w AS next_from
                  FROM {table} WHERE {CURRENT}
                WINDOW w AS (PARTITION BY security_id, period_type, fiscal_date
                             ORDER BY known_from, version_no)) v
         GROUP BY security_id, period_type, fiscal_date
        HAVING bool_or(CASE WHEN next_from IS NULL THEN known_to IS NOT NULL
                            ELSE known_to IS DISTINCT FROM next_from END)""")
    return "\n        UNION ALL".join(parts)


def check_fundamentals_version_chain(db: Database) -> int:
    """:func:`detect_fundamentals_version_chain`, written once per open
    condition."""
    return _write_flags(
        db,
        "fundamentals_version_chain",
        detect_fundamentals_version_chain(),
        what="periods whose versions do not chain",
    )


#: The fundamentals checks whose condition is a function of the statements as they
#: stand, each with the query that detects it. ``dq recheck`` closes a flag of theirs
#: that the query no longer selects: a vendor's fix, a restated version that
#: balances, a period that filed, the host's repair of a version chain, or a
#: recalibration of the check itself. Every SQL fundamentals check but
#: ``fundamentals_unmapped_fields`` (a map change) and ``fundamentals_coverage`` (a
#: rule of its own) is here, so the statements cutover can close their flags by
#: recheck (DR-0914).
FUNDAMENTALS_DETECTORS = {
    "balance_sheet_identity": detect_balance_sheet_identity,
    "cash_flow_tie": detect_cash_flow_tie,
    "cash_balance_tie": detect_cash_balance_tie,
    "fundamentals_gap": detect_fundamentals_gap,
    "fundamentals_stale": detect_fundamentals_stale,
    "fundamentals_currency_mismatch": detect_fundamentals_currency_mismatch,
    "fundamentals_ttm_incomplete": detect_fundamentals_ttm_incomplete,
    "fundamentals_negative_impossible": detect_fundamentals_negative_impossible,
    "fundamentals_suspicious_zero": detect_fundamentals_suspicious_zero,
    "fundamentals_implausible_filing_lag": detect_fundamentals_implausible_filing_lag,
    "fundamentals_ytd_suspect": detect_fundamentals_ytd_suspect,
    "fundamentals_version_chain": detect_fundamentals_version_chain,
}

#: The fundamentals checks, in the order ``run_all`` runs them: its keys.
FUNDAMENTALS_CHECKS = {
    "balance_sheet_identity": check_balance_sheet_identity,
    "cash_flow_tie": check_cash_flow_tie,
    "cash_balance_tie": check_cash_balance_tie,
    "fundamentals_gap": check_fundamentals_gap,
    "fundamentals_stale": check_fundamentals_stale,
    "fundamentals_currency_mismatch": check_fundamentals_currency_mismatch,
    "fundamentals_unmapped_fields": check_fundamentals_unmapped_fields,
    "fundamentals_ttm_incomplete": check_fundamentals_ttm_incomplete,
    "fundamentals_negative_impossible": check_fundamentals_negative_impossible,
    "fundamentals_coverage": check_fundamentals_coverage,
    "fundamentals_suspicious_zero": check_fundamentals_suspicious_zero,
    "fundamentals_implausible_filing_lag": check_fundamentals_implausible_filing_lag,
    "fundamentals_ytd_suspect": check_fundamentals_ytd_suspect,
    "fundamentals_version_chain": check_fundamentals_version_chain,
}


# ---------------------------------------------------------------------------
# Treasury rates (core.economic_observation; ADR 0027, migration 0050)
#
# Three conditions of the stored series, each a query over the latest vintage of
# every observation. Their flags carry no security_id: the series is in the
# record_key. All three are functions of the data as it stands, so `dq recheck`
# closes a flag its query no longer selects (a late observation arrived, a value
# was revised).
# ---------------------------------------------------------------------------
#: Percent per annum. A Treasury rate outside this band is worth a look: the lowest
#: constant-maturity yields on record are slightly negative, the highest about 17.
RATE_RANGE = (-1.0, 25.0)
#: A one-day change this large, in percentage points, is worth a look.
RATE_MAX_DAILY_CHANGE = 1.5
#: A series whose latest observation is more than this many sessions old is stale.
RATE_STALE_SESSIONS = 5
#: A stretch of missing sessions longer than this is the source not publishing the
#: series (a tenor not issued for some years), not a missed day.
RATE_GAP_LONG_SESSIONS = 5
#: The bond market closes on these days and the stock market does not, so a
#: session with no rate on one of them is expected (SIFMA's holiday schedule). One
#: entry per holiday, each a SQL condition on the date ``{d}``; the rate checks
#: take their union (:data:`RATE_BOND_HOLIDAY_SQL`). Other closures (a day of
#: mourning, a storm) are flagged and accepted by hand.
RATE_BOND_HOLIDAYS: dict[str, str] = {
    # The third Monday of January. The bond market closed for it from the first
    # federal observance; the NYSE traded through it until 1998
    # (``seed.MLK_DAY_FIRST_CLOSED``), so 1990-97 are sessions with no rate (#318).
    # From 1998 the day is no session and the condition selects nothing more.
    "mlk_day": (
        "(extract(month FROM {d}) = 1 AND extract(isodow FROM {d}) = 1"
        " AND extract(day FROM {d}) BETWEEN 15 AND 21)"
    ),
    # The second Monday of October.
    "columbus_day": (
        "(extract(month FROM {d}) = 10 AND extract(isodow FROM {d}) = 1"
        " AND extract(day FROM {d}) BETWEEN 8 AND 14)"
    ),
    # 11 November, observed on the Friday before or the Monday after when it falls
    # on a weekend.
    "veterans_day": (
        "((extract(month FROM {d}) = 11 AND extract(day FROM {d}) = 11)"
        " OR (extract(month FROM {d}) = 11 AND extract(day FROM {d}) = 10"
        " AND extract(isodow FROM {d}) = 5)"
        " OR (extract(month FROM {d}) = 11 AND extract(day FROM {d}) = 12"
        " AND extract(isodow FROM {d}) = 1))"
    ),
}
#: The union of :data:`RATE_BOND_HOLIDAYS`: true on a bond-market holiday. A
#: ``str.format`` template on ``d``, the date expression to test.
RATE_BOND_HOLIDAY_SQL = "(" + "\n     OR ".join(RATE_BOND_HOLIDAYS.values()) + ")"
#: The venue whose sessions the rate checks count by.
RATE_CALENDAR = "NYSE"

_RATE_LATEST = """
        SELECT DISTINCT ON (o.series_id, o.obs_date)
               o.series_id, s.series_code, o.obs_date, o.value
          FROM core.economic_observation o
          JOIN core.economic_series s USING (series_id)
         ORDER BY o.series_id, o.obs_date, o.vintage_date DESC
"""
_RATE_SESSIONS = f"""
        SELECT trade_date,
               row_number() OVER (ORDER BY trade_date DESC) AS sessions_ago
          FROM ref.trading_calendar
         WHERE exchange_code = '{RATE_CALENDAR}' AND is_open
           AND trade_date <= CURRENT_DATE
           AND NOT {RATE_BOND_HOLIDAY_SQL.format(d="trade_date")}
"""


def rate_tables_exist(db: Database) -> bool:
    """Whether the economic series tables exist (migration 0050)."""
    return bool(
        db.fetchval(
            "SELECT to_regclass('core.economic_observation') IS NOT NULL "
            "AND to_regclass('core.economic_series') IS NOT NULL"
        )
    )


def detect_rate_gap() -> str:
    """A stretch of sessions inside a series' span with no observation for it:
    one flag per stretch, keyed by its first and last session.

    ``warn`` for a stretch of up to ``RATE_GAP_LONG_SESSIONS`` sessions (a missed
    day: the source skipped it, or a closure nobody predicted); ``info`` for a
    longer one, which is the source not publishing the series at all for a while
    (a tenor the Treasury stopped issuing) and no fault of a load. The
    bond-market holidays that are stock-market sessions
    (:data:`RATE_BOND_HOLIDAYS`) are expected and are not part of any stretch.
    Only sessions before the series' latest observation are judged: after it,
    the series is late or stale, which ``rate_stale`` reports. Sessions before
    the calendar's first day are not known and not judged.
    """
    return f"""
        WITH latest AS ({_RATE_LATEST}),
        span AS (
            SELECT series_id, series_code, min(obs_date) AS first_d,
                   max(obs_date) AS last_d
              FROM latest GROUP BY series_id, series_code
        ),
        sessions AS (
            SELECT trade_date,
                   row_number() OVER (ORDER BY trade_date) AS n
              FROM ref.trading_calendar
             WHERE exchange_code = '{RATE_CALENDAR}' AND is_open
               AND NOT {RATE_BOND_HOLIDAY_SQL.format(d="trade_date")}
        ),
        missing AS (
            SELECT sp.series_code, c.trade_date, c.n,
                   c.n - row_number() OVER (PARTITION BY sp.series_id
                                            ORDER BY c.trade_date) AS stretch
              FROM span sp
              JOIN sessions c
                ON c.trade_date > sp.first_d AND c.trade_date < sp.last_d
             WHERE NOT EXISTS (SELECT 1 FROM latest l
                                WHERE l.series_id = sp.series_id
                                  AND l.obs_date = c.trade_date)
        ),
        stretches AS (
            SELECT series_code, min(trade_date) AS from_d, max(trade_date) AS to_d,
                   count(*) AS sessions
              FROM missing GROUP BY series_code, stretch
        )
        SELECT NULL::bigint AS security_id,
               'core.economic_observation' AS table_name,
               jsonb_build_object('series_code', g.series_code,
                                  'from', g.from_d::text,
                                  'to', g.to_d::text) AS record_key,
               CASE WHEN g.sessions > {RATE_GAP_LONG_SESSIONS}
                    THEN 'info' ELSE 'warn' END AS severity,
               jsonb_build_object('sessions', g.sessions) AS detail
          FROM stretches g
        """


def detect_rate_out_of_range() -> str:
    """A rate outside ``RATE_RANGE``, or one that moved more than
    ``RATE_MAX_DAILY_CHANGE`` points from the series' previous observation
    (``warn``). Judged on the latest vintage of each observation."""
    low, high = RATE_RANGE
    return f"""
        WITH latest AS ({_RATE_LATEST}),
        moved AS (
            SELECT series_code, obs_date, value,
                   lag(value) OVER (PARTITION BY series_id ORDER BY obs_date)
                       AS prev_value
              FROM latest
        )
        SELECT NULL::bigint AS security_id,
               'core.economic_observation' AS table_name,
               jsonb_build_object('series_code', m.series_code,
                                  'obs_date', m.obs_date::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object(
                   'value', m.value, 'prev_value', m.prev_value,
                   'reason', CASE WHEN m.value < {low} OR m.value > {high}
                                  THEN 'range' ELSE 'change' END) AS detail
          FROM moved m
         WHERE m.value < {low} OR m.value > {high}
            OR abs(m.value - m.prev_value) > {RATE_MAX_DAILY_CHANGE}
        """


def detect_rate_stale() -> str:
    """A series whose latest observation is more than ``RATE_STALE_SESSIONS``
    sessions old (``error``): the loader has stopped reaching it, and for the
    risk-free series the return is being carried.

    A series that holds nothing is not judged: it has not been loaded yet, which
    is a step not taken (``fafnir ingest rates --backfill``), not a series gone
    quiet. The failed run the loader leaves is that condition's record. A
    bond-market holiday (:data:`RATE_BOND_HOLIDAYS`) is not counted as a session
    behind: the source had nothing to publish for it.
    """
    return f"""
        WITH sessions AS ({_RATE_SESSIONS}),
        last AS (
            SELECT s.series_code, max(o.obs_date) AS last_d
              FROM core.economic_series s
              JOIN core.economic_observation o USING (series_id)
             GROUP BY s.series_code
        ),
        behind AS (
            SELECT l.series_code, l.last_d,
                   (SELECT count(*) FROM sessions c
                     WHERE c.trade_date > l.last_d) AS sessions_behind
              FROM last l
        )
        SELECT NULL::bigint AS security_id,
               'core.economic_observation' AS table_name,
               jsonb_build_object('series_code', b.series_code) AS record_key,
               'error' AS severity,
               jsonb_build_object('last_obs_date', b.last_d::text,
                                  'sessions_behind', b.sessions_behind) AS detail
          FROM behind b
         WHERE b.sessions_behind > {RATE_STALE_SESSIONS}
        """


def check_rate_gap(db: Database) -> int:
    """:func:`detect_rate_gap`, written once per open condition."""
    return _write_flags(
        db, "rate_gap", detect_rate_gap(), what="sessions without a rate"
    )


def check_rate_out_of_range(db: Database) -> int:
    """:func:`detect_rate_out_of_range`, written once per open condition."""
    return _write_flags(
        db,
        "rate_out_of_range",
        detect_rate_out_of_range(),
        what="rates outside the band or the daily move",
    )


def check_rate_stale(db: Database) -> int:
    """:func:`detect_rate_stale`, written once per open condition."""
    return _write_flags(
        db, "rate_stale", detect_rate_stale(), what="series no longer advancing"
    )


#: The reference CPI is published through the end of the month after the release, so
#: with this many days of it left the next month's is overdue.
TIPS_STALE_DAYS = 7
#: The newest TIPS price estimate is normally one business day old: more than this many
#: days is a source that has stopped.
TIPS_ESTIMATE_STALE_DAYS = 7


def tips_tables_exist(db: Database) -> bool:
    """Whether migration 0078 has run."""
    return db.fetchval("SELECT to_regclass('core.tips_reference_cpi')") is not None


def detect_tips_stale() -> str:
    """The stored reference CPI ends within ``TIPS_STALE_DAYS`` days, or the newest
    price estimate is more than ``TIPS_ESTIMATE_STALE_DAYS`` days old (``error``).

    Treasury publishes a month of it on the day of each CPI release, about the 12th,
    through the end of the next month, so there are normally two weeks or more in
    hand. Fewer means the load is failing, a day was rejected, or the release is
    late. An estimate stops when the Fed's curve does and Treasury's real yields no
    longer carry it on. A table that holds nothing is not judged: it has not been
    loaded yet.
    """
    return f"""
        SELECT NULL::bigint AS security_id,
               'core.tips_reference_cpi' AS table_name,
               jsonb_build_object('last_index_date', l.last_d::text) AS record_key,
               'error' AS severity,
               jsonb_build_object('last_index_date', l.last_d::text) AS detail
          FROM (SELECT max(index_date) AS last_d FROM core.tips_reference_cpi) l
         WHERE l.last_d < CURRENT_DATE + {TIPS_STALE_DAYS}
        UNION ALL
        SELECT NULL::bigint, 'core.tips_price_estimate',
               jsonb_build_object('last_price_date', l.last_d::text), 'error',
               jsonb_build_object('last_price_date', l.last_d::text)
          FROM (SELECT max(price_date) AS last_d FROM core.tips_price_estimate) l
         WHERE l.last_d < CURRENT_DATE - {TIPS_ESTIMATE_STALE_DAYS}
        """


def check_tips_stale(db: Database) -> int:
    """:func:`detect_tips_stale`, written once per open condition."""
    return _write_flags(
        db, "tips_stale", detect_tips_stale(), what="TIPS data running out"
    )


#: The TIPS check and the query that detects it. ``tips_rejected`` is the loader's
#: (``fafnir ingest tips``, ``tips-prices``) and is closed by hand.
TIPS_DETECTORS = {"tips_stale": detect_tips_stale}
TIPS_CHECKS = {"tips_stale": check_tips_stale}


#: The rate checks with the query that detects each, for ``dq recheck``.
RATE_DETECTORS = {
    "rate_gap": detect_rate_gap,
    "rate_out_of_range": detect_rate_out_of_range,
    "rate_stale": detect_rate_stale,
}

#: The rate checks, in the order ``run_all`` runs them: its last keys.
RATE_CHECKS = {
    "rate_gap": check_rate_gap,
    "rate_out_of_range": check_rate_out_of_range,
    "rate_stale": check_rate_stale,
}


# ---------------------------------------------------------------------------
# Economic indicators (core.indicator_vintage; ADR 0035 §4, migration 0057)
#
# The checks ADR 0035 §4 gives fafnir's SQL framework, scoped to the indicator
# tables alone: none reads core.economic_series or core.economic_observation, and
# no rate check reads an indicator table (test_dq_indicators.py holds both).
# Their flags carry no security_id; the series is in the record_key, by its code.
#
# Six are queries over the registry, the calendar and the vintages as they stand,
# so `dq recheck` closes a flag its query no longer selects. Two more are written
# by the loader (EI-3), which is the only code that sees what they describe:
# ``indicator_rejected`` (a value the source sent that was never stored) and
# ``indicator_metadata_drift`` (the source's description against the registry's).
# They are listed in INDICATOR_LOADER_CHECKS and are not re-detected here.
# ``indicator_composite_mismatch`` (EI-13, #347) is written by
# ``fafnir indicators composite rebuild --verify``, which is the only code that
# recomputes a composite from its inputs: it is listed in INDICATOR_COMPOSITE_CHECKS
# and, like the loader's, is not re-detected here, nor closed by `dq recheck` (a
# fresh rebuild that matches is the evidence; the operator resolves the flag).
# ``indicator_mirror_disagreement`` waits for a series marked for the cross-check,
# which the inventory has no field for yet (ADR 0034 §3): it is not registered, so
# it cannot report a clean result it did not compute.
#
# Two of them depend on the date they are judged on. It is a parameter, the US
# Eastern date by default (the night runs at 22:30 Eastern, ADR 0035 §3), never the
# database server's CURRENT_DATE.
# ---------------------------------------------------------------------------
#: The flags the loader writes (``fafnir ingest indicators``, EI-3), not ``dq run``.
INDICATOR_LOADER_CHECKS = ("indicator_rejected", "indicator_metadata_drift")
#: The flag ``fafnir indicators composite rebuild --verify`` writes (EI-13), not
#: ``dq run``: a stored composite value its inputs no longer reproduce.
INDICATOR_COMPOSITE_CHECKS = ("indicator_composite_mismatch",)
#: Fewer revisions than this and a series has no revision history to judge one by.
INDICATOR_REVISION_MIN_HISTORY = 20
#: A revision more than this many robust standard deviations (1.4826 x the median
#: absolute deviation) from the series' median revision is an outlier.
INDICATOR_REVISION_OUTLIER_SCALES = 10
#: A vintage that revises at least this many observations at once restates the
#: series (an annual, benchmark or comprehensive revision, a new base year or a
#: re-estimated history), and its revisions are not ordinary ones. The calendar's
#: ``annual`` and ``benchmark`` marks were to say so (ADR 0035 §4), but FRED does
#: not supply them and no reviewed file does yet: on the core load (2026-12-15)
#: every one of its 15,905 dates was unmarked, and the check judged each
#: observation of a restatement as an ordinary revision (177,297 flags, 98% of
#: them in vintages that revised a dozen observations or more). An ordinary vintage
#: revises one to six (PAYEMS, INDPRO, GDPC1, ICSA, PI: the 90th percentile is 1 to
#: 6, the 95th 22 to 1,639). The same twelve as INDICATOR_REBASE_MIN_OBSERVATIONS:
#: a rebasing is the uniform case of a restatement, and that check judges it.
INDICATOR_REVISION_RESTATEMENT = 12
#: A vintage that restates at least this many observations ...
INDICATOR_REBASE_MIN_OBSERVATIONS = 12
#: ... and at least this share of those the series held just before it ...
INDICATOR_REBASE_MIN_SHARE = 0.9
#: ... each by nearly the same ratio (the 10th and 90th percentile ratios within
#: this share of the median) ...
INDICATOR_REBASE_RATIO_SPREAD = 0.005
#: ... that is not 1 (the median at least this far from it) is a rebasing.
INDICATOR_REBASE_MIN_CHANGE = 0.005
#: How many of a series' latest first releases (ALFRED's first vintage of an
#: observation) its usual publication lag is measured over.
INDICATOR_FIRST_RELEASES = 24
#: Where the indicator checks' flags point when they name no one vintage.
_INDICATOR_TABLE = "core.indicator_vintage"


def indicator_today() -> _dt.date:
    """The date the indicator checks judge on by default: today in US Eastern
    time, the zone the night runs in (ADR 0035 §3)."""
    from zoneinfo import ZoneInfo

    return _dt.datetime.now(ZoneInfo("America/New_York")).date()


def indicator_tables_exist(db: Database) -> bool:
    """Whether the indicator registry, calendar and vintages exist (migration 0057)."""
    return bool(
        db.fetchval(
            "SELECT to_regclass('core.indicator_vintage') IS NOT NULL "
            "AND to_regclass('core.indicator_release_date') IS NOT NULL"
        )
    )


def _indicator_state_on(day: str, alias: str = "s") -> str:
    """The lifecycle state of series ``alias`` on ``day`` (SQL), NULL before its
    first record: ADR 0031's reading, as the loader's targets use it."""
    return f"""(SELECT l.state FROM core.indicator_lifecycle l
                 WHERE l.indicator_id = {alias}.indicator_id
                   AND l.effective_from <= {day}
                 ORDER BY l.effective_from DESC LIMIT 1)"""


def _next_period_end(period_end: str, frequency: str) -> str:
    """The end of the period after the one ending ``period_end`` (SQL), by the
    registry's frequency: the next day, week, month or quarter."""
    return f"""(CASE {frequency}
        WHEN 'D' THEN {period_end} + 1
        WHEN 'W' THEN {period_end} + 7
        WHEN 'M' THEN (date_trunc('month', {period_end}) + interval '2 month'
                       - interval '1 day')::date
        WHEN 'Q' THEN (date_trunc('quarter', {period_end}) + interval '6 month'
                       - interval '1 day')::date
     END)"""


#: The latest vintage of every observation of a fetched series.
_INDICATOR_LATEST = """
        SELECT DISTINCT ON (v.indicator_id, v.obs_date)
               v.indicator_id, v.obs_date, v.period_end, v.realtime_start, v.value
          FROM core.indicator_vintage v
         WHERE v.vintage_source <> 'derived'
         ORDER BY v.indicator_id, v.obs_date, v.realtime_start DESC
"""

#: Every revision of a fetched series: a vintage with a value whose observation
#: held a value in the vintage before it, on the series' scale (log where every
#: value it holds is positive, else the difference), with whether it came out on a
#: release date the calendar marks annual or benchmark, how many observations its
#: vintage revised (``breadth``), and the smallest revision the two values' stated
#: precision can show (``quantum``, on the same scale: one unit in the last decimal
#: of the coarser of the two, relative to the smaller value on the log scale).
_INDICATOR_REVISIONS = """
        WITH chained AS (
            SELECT v.indicator_id, v.obs_date, v.realtime_start, v.release_date_id,
                   v.value,
                   lag(v.value) OVER (PARTITION BY v.indicator_id, v.obs_date
                                      ORDER BY v.realtime_start) AS prev_value,
                   lag(v.realtime_start) OVER (PARTITION BY v.indicator_id, v.obs_date
                                               ORDER BY v.realtime_start)
                       AS prev_start
              FROM core.indicator_vintage v
             WHERE v.vintage_source <> 'derived'
        ),
        scale AS (
            SELECT indicator_id,
                   CASE WHEN min(value) > 0 THEN 'log' ELSE 'diff' END AS scale
              FROM core.indicator_vintage
             WHERE vintage_source <> 'derived' AND value IS NOT NULL
             GROUP BY indicator_id
        )
        SELECT c.indicator_id, s.code, c.obs_date, c.realtime_start, c.value,
               c.prev_value, sc.scale,
               CASE WHEN sc.scale = 'log' THEN ln(c.value / c.prev_value)
                    ELSE c.value - c.prev_value END AS revision,
               count(*) OVER (PARTITION BY c.indicator_id, c.realtime_start)
                   AS breadth,
               power(10::numeric, -least(scale(c.value), scale(c.prev_value)))
                   / CASE WHEN sc.scale = 'log'
                          THEN least(abs(c.value), abs(c.prev_value)) ELSE 1 END
                   AS quantum,
               EXISTS (
                   SELECT 1 FROM core.indicator_release_date d
                    WHERE d.kind IN ('annual', 'benchmark')
                      AND (d.release_date_id = c.release_date_id
                           OR (d.release_id = s.release_id
                               AND d.release_date = c.realtime_start))
               ) AS on_annual
          FROM chained c
          JOIN core.indicator_series s USING (indicator_id)
          JOIN scale sc USING (indicator_id)
         WHERE c.value IS NOT NULL AND c.prev_value IS NOT NULL
"""


def indicator_expected_releases(judged: bool = True) -> str:
    """The release dates the calendar expected a fetched series to publish on, and
    whether each brought it a vintage (``brought``). Takes the date judged on.

    The series' release lags are read from its own history: from a period's end
    to its first ALFRED vintage, over its latest ``INDICATOR_FIRST_RELEASES``
    first releases, the shortest (``lag_min``) and the spread to the longest
    (``lag_spread``); both 0 with none.

    A release date D of the series' release is expected for it when D is the first
    of the release's dates on or after the end of the period the series was due to
    publish next (the period after the latest it held before D) plus ``lag_min``.
    So a monthly series in a daily or weekly release (a monthly average the H.15 or
    H.8 publishes) is expected on one release date a month, not on every one; and
    once a period is missed, the dates after the first are not expected again for
    it. D brought a vintage when the series holds one current from D and before
    the later of the release's next date and D plus ``lag_spread``: a release that
    publishes the series a few days later than its fastest on record is still on
    time (ALFRED dates a late load's vintage by its release, so a load a night
    late counts too).

    D is judged from the night after D plus ``lag_spread`` (before that the
    series may still come), and only on or after the series' first load (fafnir's
    loads are what this judges; a backfill's history is ALFRED's), for a fetched
    series active on D whose registry names a release. With ``judged`` False,
    every date before the date judged on is listed, its spread not yet run (the
    nightly report lists the night's releases this way).
    """
    wait = "coalesce(u.lag_spread, 0)" if judged else "0"
    return f"""
        WITH p AS (SELECT %s::date AS today),
        loaded AS (
            SELECT indicator_id,
                   (min(loaded_at) AT TIME ZONE 'America/New_York')::date
                       AS first_load
              FROM core.indicator_vintage
             WHERE vintage_source <> 'derived'
             GROUP BY indicator_id
        ),
        first_release AS (
            SELECT DISTINCT ON (indicator_id, obs_date)
                   indicator_id, obs_date, realtime_start - period_end AS lag_days,
                   vintage_source
              FROM core.indicator_vintage
             WHERE vintage_source <> 'derived'
             ORDER BY indicator_id, obs_date, realtime_start
        ),
        usual_lag AS (
            SELECT indicator_id, min(lag_days) AS lag_min,
                   max(lag_days) - min(lag_days) AS lag_spread
              FROM (SELECT indicator_id, lag_days,
                           row_number() OVER (PARTITION BY indicator_id
                                              ORDER BY obs_date DESC) AS n
                      FROM first_release
                     WHERE vintage_source = 'alfred') f
             WHERE n <= {INDICATOR_FIRST_RELEASES}
             GROUP BY indicator_id
        ),
        candidates AS (
            SELECT s.indicator_id, s.code, s.frequency, s.release_id,
                   r.source_release_id, d.release_date,
                   coalesce(u.lag_min, 0) AS lag_min,
                   coalesce(u.lag_spread, 0) AS lag_spread,
                   (SELECT max(v.period_end) FROM core.indicator_vintage v
                     WHERE v.indicator_id = s.indicator_id
                       AND v.vintage_source <> 'derived'
                       AND v.realtime_start < d.release_date) AS held_end
              FROM core.indicator_series s
              JOIN loaded lo USING (indicator_id)
              JOIN core.indicator_release r ON r.release_id = s.release_id
              JOIN core.indicator_release_date d ON d.release_id = s.release_id
              LEFT JOIN usual_lag u USING (indicator_id)
              CROSS JOIN p
             WHERE s.source <> 'derived'
               AND d.release_date + {wait} < p.today
               AND d.release_date >= lo.first_load
               AND {_indicator_state_on("d.release_date")} = 'active'
        ),
        due AS (
            SELECT c.*,
                   {_next_period_end("c.held_end", "c.frequency")} + c.lag_min
                       AS expected_from
              FROM candidates c
             WHERE c.held_end IS NOT NULL
        ),
        expected AS (
            SELECT u.*,
                   (SELECT min(d2.release_date) FROM core.indicator_release_date d2
                     WHERE d2.release_id = u.release_id
                       AND d2.release_date > u.release_date) AS next_date
              FROM due u
             WHERE u.release_date >= u.expected_from
               AND NOT EXISTS (
                    SELECT 1 FROM core.indicator_release_date d3
                     WHERE d3.release_id = u.release_id
                       AND d3.release_date >= u.expected_from
                       AND d3.release_date < u.release_date)
        )
        SELECT e.indicator_id, e.code, e.source_release_id, e.release_date,
               e.held_end, e.expected_from, e.next_date, e.lag_min, e.lag_spread,
               EXISTS (
                SELECT 1 FROM core.indicator_vintage v
                 WHERE v.indicator_id = e.indicator_id
                   AND v.vintage_source <> 'derived'
                   AND v.realtime_start >= e.release_date
                   AND (e.next_date IS NULL OR v.realtime_start < e.next_date
                        OR v.realtime_start <= e.release_date + e.lag_spread))
                   AS brought
          FROM expected e
        """


def detect_indicator_release_missed() -> str:
    """A release the calendar expected for a series that has brought it no new
    vintage by the next night (``warn``): :func:`indicator_expected_releases`
    without ``brought``. One flag per missed period, keyed by its release date.
    Takes the date judged on; a series whose release lags vary is judged that
    many nights later (``lag_spread``)."""
    return f"""
        WITH e AS ({indicator_expected_releases()})
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_build_object('series_code', e.code,
                                  'release_date', e.release_date::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object(
                   'release', e.source_release_id,
                   'held_period_end', e.held_end::text,
                   'expected_from', e.expected_from::text,
                   'next_release_date', e.next_date::text,
                   'lag_min', e.lag_min,
                   'lag_spread', e.lag_spread,
                   'latest_realtime_start',
                   (SELECT max(v.realtime_start)::text FROM core.indicator_vintage v
                     WHERE v.indicator_id = e.indicator_id
                       AND v.vintage_source <> 'derived')) AS detail
          FROM e
         WHERE NOT e.brought
        """


def detect_indicator_stale() -> str:
    """A fetched series active on the date judged whose next observation is
    overdue (``warn``): its latest observation with a value ended a period ago,
    plus its lag rule, before that date. The lag rule is its longest first-release
    lag on record plus a week (ADR 0032 §2), so a series is stale only once it is
    later than it has ever been. Takes the date judged on.

    A series with no lag rule (a derived one: its availability is its inputs') is
    not judged, nor one that holds nothing yet (a load not run, which its run
    record says). Keyed by the latest observation, so a series that advances and
    falls behind again is a new condition.
    """
    return f"""
        WITH p AS (SELECT %s::date AS today),
        latest AS ({_INDICATOR_LATEST}),
        last AS (
            SELECT indicator_id, max(obs_date) AS last_obs,
                   max(period_end) AS last_end
              FROM latest WHERE value IS NOT NULL
             GROUP BY indicator_id
        ),
        due AS (
            SELECT s.code, s.frequency, s.lag_rule_days, l.last_obs, l.last_end,
                   {_next_period_end("l.last_end", "s.frequency")}
                       + s.lag_rule_days AS due_on,
                   p.today
              FROM core.indicator_series s
              JOIN last l USING (indicator_id)
              CROSS JOIN p
             WHERE s.source <> 'derived' AND s.lag_rule_days IS NOT NULL
               AND {_indicator_state_on("p.today")} = 'active'
        )
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_build_object('series_code', d.code,
                                  'last_obs_date', d.last_obs::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object('last_period_end', d.last_end::text,
                                  'frequency', d.frequency,
                                  'lag_rule_days', d.lag_rule_days,
                                  'due_on', d.due_on::text,
                                  'days_overdue', d.today - d.due_on) AS detail
          FROM due d
         WHERE d.today > d.due_on
        """


def detect_indicator_out_of_range() -> str:
    """A vintage whose value is outside its series' hard bounds (``error``):
    ``bound_low`` and ``bound_high`` in the registry, both allowed values. Every
    vintage is judged, not only the latest: an as-of read serves the old ones. A
    series without bounds, and a withdrawn value (NULL), are not judged."""
    return f"""
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_strip_nulls(jsonb_build_object(
                   'series_code', s.code,
                   'obs_date', v.obs_date::text,
                   'realtime_start', v.realtime_start::text,
                   'derivation_version', v.derivation_version)) AS record_key,
               'error' AS severity,
               jsonb_build_object('value', v.value_text,
                                  'bound_low', s.bound_low::text,
                                  'bound_high', s.bound_high::text,
                                  'vintage_id', v.vintage_id) AS detail
          FROM core.indicator_vintage v
          JOIN core.indicator_series s USING (indicator_id)
         WHERE s.bound_low IS NOT NULL AND v.value IS NOT NULL
           AND (v.value < s.bound_low OR v.value > s.bound_high)
        """


def detect_indicator_rebased() -> str:
    """A vintage that restates a fetched series' history by one constant ratio
    (``warn``): a new base year, or new units. The reviewer confirms it.

    At least ``INDICATOR_REBASE_MIN_OBSERVATIONS`` observations, and at least
    ``INDICATOR_REBASE_MIN_SHARE`` of those holding a value just before the
    vintage, are revised by it; the 10th and 90th percentiles of their ratios (the
    new value to the one before) lie within ``INDICATOR_REBASE_RATIO_SPREAD`` of
    the median, relative to it; and the median is at least
    ``INDICATOR_REBASE_MIN_CHANGE`` away from 1. An ordinary revision touches a
    few observations, or moves them by different ratios; a comprehensive one
    that scales them all alike is what this is for.
    """
    return f"""
        WITH revisions AS ({_INDICATOR_REVISIONS}),
        ratios AS (
            SELECT indicator_id, code, realtime_start, value / prev_value AS ratio
              FROM revisions WHERE prev_value <> 0
        ),
        by_vintage AS (
            SELECT indicator_id, code, realtime_start, count(*) AS restated,
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY ratio) AS median,
                   percentile_disc(0.1) WITHIN GROUP (ORDER BY ratio) AS p10,
                   percentile_disc(0.9) WITHIN GROUP (ORDER BY ratio) AS p90
              FROM ratios
             GROUP BY indicator_id, code, realtime_start
            HAVING count(*) >= {INDICATOR_REBASE_MIN_OBSERVATIONS}
        ),
        held AS (
            SELECT b.*,
                   (SELECT count(*) FROM (
                        SELECT DISTINCT ON (v.obs_date) v.value
                          FROM core.indicator_vintage v
                         WHERE v.indicator_id = b.indicator_id
                           AND v.vintage_source <> 'derived'
                           AND v.realtime_start < b.realtime_start
                         ORDER BY v.obs_date, v.realtime_start DESC) h
                     WHERE h.value IS NOT NULL) AS held
              FROM by_vintage b
             WHERE b.median <> 0
        )
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_build_object('series_code', h.code,
                                  'realtime_start', h.realtime_start::text)
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('ratio', h.median::text,
                                  'ratio_p10', h.p10::text,
                                  'ratio_p90', h.p90::text,
                                  'restated', h.restated,
                                  'held', h.held) AS detail
          FROM held h
         WHERE h.restated >= {INDICATOR_REBASE_MIN_SHARE} * h.held
           AND (h.p90 - h.p10) <= {INDICATOR_REBASE_RATIO_SPREAD} * abs(h.median)
           AND abs(h.median - 1) >= {INDICATOR_REBASE_MIN_CHANGE}
        """


def detect_indicator_vintage_chain() -> str:
    """A vintage dated as known before its period ended, or out of order with the
    vintages of its observation (``error``). ``reason`` says which:

    * ``available_before_period_end``: its ``available_on`` is before its
      ``period_end``, so an as-of read would serve a value before the period it
      describes was over;
    * ``out_of_order``: ordered by ``realtime_start``, its ``available_on`` is not
      after the previous vintage's, so an as-of read (the vintage with the latest
      ``available_on`` before the date, ADR 0032 §4) would pick the wrong one, or
      could not choose.

    A derived row is ordered among its own derivation version's.

    A series the inventory declares ``published_within_period`` (a survey whose
    month closes before it ends: UMCSENT, the Philadelphia Fed's) may be known
    before its period ends, but never before the observation's own date: such a
    vintage is ``available_before_period_end`` only if it precedes ``obs_date``
    (ADR 0035, amendments of 2026-12-09 and 2026-12-15 (surveys)). A derived series
    is available when its inputs are, and the inventory refuses the declaration on
    one, so a derived series is judged the same way when one of its inputs is
    declared: a member of the composite it computes (``composite_of``), or one its
    ``inputs`` name (amendment of 2026-12-19, composites). EI_LEADING's month is
    known on the day the Michigan or Philadelphia Fed survey for it comes out. The
    check is not loosened for any other series.
    """
    return f"""
        WITH within_period AS (
            SELECT s.indicator_id
              FROM core.indicator_series s
             WHERE s.published_within_period
                OR (s.source = 'derived' AND EXISTS (
                      SELECT 1 FROM core.indicator_series m
                       WHERE m.published_within_period
                         AND (m.composite = s.composite_of
                              OR 'indicator:' || m.code = ANY (s.inputs))))
        ),
        chained AS (
            SELECT v.*, s.code,
                   (wp.indicator_id IS NOT NULL) AS published_within_period,
                   lag(v.available_on) OVER w AS prev_available_on,
                   lag(v.realtime_start) OVER w AS prev_realtime_start
              FROM core.indicator_vintage v
              JOIN core.indicator_series s USING (indicator_id)
              LEFT JOIN within_period wp USING (indicator_id)
            WINDOW w AS (PARTITION BY v.indicator_id, v.obs_date, v.derivation_version
                         ORDER BY v.realtime_start)
        ),
        broken AS (
            SELECT c.*, 'available_before_period_end' AS reason
              FROM chained c
             WHERE c.available_on < CASE WHEN c.published_within_period
                                         THEN c.obs_date ELSE c.period_end END
            UNION ALL
            SELECT c.*, 'out_of_order' AS reason
              FROM chained c WHERE c.available_on <= c.prev_available_on
        )
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_strip_nulls(jsonb_build_object(
                   'series_code', b.code,
                   'obs_date', b.obs_date::text,
                   'realtime_start', b.realtime_start::text,
                   'derivation_version', b.derivation_version,
                   'reason', b.reason)) AS record_key,
               'error' AS severity,
               jsonb_strip_nulls(jsonb_build_object(
                   'available_on', b.available_on::text,
                   'period_end', b.period_end::text,
                   'previous_realtime_start', b.prev_realtime_start::text,
                   'previous_available_on', b.prev_available_on::text,
                   'vintage_source', b.vintage_source,
                   'vintage_id', b.vintage_id)) AS detail
          FROM broken b
        """


def detect_indicator_revision_outlier() -> str:
    """A revision far outside its series' own revision history (``warn``): more
    than ``INDICATOR_REVISION_OUTLIER_SCALES`` robust standard deviations (1.4826
    x the median absolute deviation) from the median revision, on the series'
    scale (the log change where every value it holds is positive, else the
    difference).

    Only ordinary revisions are judged, and only they make the history. Two kinds
    are not ordinary (ADR 0035 §4, amended 2026-12-15):

    * a vintage that came out on a release date the calendar marks ``annual`` or
      ``benchmark``: such a revision is expected to be large;
    * a vintage that revised at least ``INDICATOR_REVISION_RESTATEMENT``
      observations at once: a restatement, which the calendar's marks were to
      name and do not (FRED does not supply them). ``indicator_rebased`` judges
      the uniform case.

    The scale is never finer than the values can show: a revision must also be
    more than ``INDICATOR_REVISION_OUTLIER_SCALES`` units in the last decimal the
    two values state (``quantum``). NFCI was published to two decimals until 2020
    and to five since: its five-decimal revisions set a MAD of 0.00033, against
    which every two-decimal revision (0.01 at least) scored about 20 scales.

    A series with fewer than ``INDICATOR_REVISION_MIN_HISTORY`` ordinary
    revisions, or whose revisions do not vary (a MAD of 0), is not judged: NFCI
    re-estimates its whole history every week, so it has hardly any.
    """
    k = INDICATOR_REVISION_OUTLIER_SCALES
    return f"""
        WITH revisions AS ({_INDICATOR_REVISIONS}),
        ordinary AS (
            SELECT * FROM revisions
             WHERE NOT on_annual AND breadth < {INDICATOR_REVISION_RESTATEMENT}
        ),
        centre AS (
            SELECT indicator_id, count(*) AS n,
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY revision) AS median
              FROM ordinary GROUP BY indicator_id
        ),
        spread AS (
            SELECT o.indicator_id, c.n, c.median,
                   percentile_disc(0.5) WITHIN GROUP
                       (ORDER BY abs(o.revision - c.median)) AS mad
              FROM ordinary o JOIN centre c USING (indicator_id)
             GROUP BY o.indicator_id, c.n, c.median
        )
        SELECT NULL::bigint AS security_id,
               '{_INDICATOR_TABLE}' AS table_name,
               jsonb_build_object('series_code', o.code,
                                  'obs_date', o.obs_date::text,
                                  'realtime_start', o.realtime_start::text)
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object(
                   'value', o.value::text,
                   'previous_value', o.prev_value::text,
                   'scale', o.scale,
                   'revision', round(o.revision, 12)::text,
                   'median', round(sp.median, 12)::text,
                   'mad', round(sp.mad, 12)::text,
                   'quantum', round(o.quantum, 12)::text,
                   'revisions', sp.n,
                   'vintage_breadth', o.breadth,
                   'robust_scales',
                   round(abs(o.revision - sp.median) / (1.4826 * sp.mad), 2)::text)
                   AS detail
          FROM ordinary o
          JOIN spread sp USING (indicator_id)
         WHERE sp.n > {INDICATOR_REVISION_MIN_HISTORY} AND sp.mad > 0
           AND abs(o.revision - sp.median) > {k} * 1.4826 * sp.mad
           AND abs(o.revision - sp.median) > {k} * o.quantum
        """


def check_indicator_release_missed(
    db: Database, today: Optional[_dt.date] = None
) -> int:
    """:func:`detect_indicator_release_missed`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_release_missed",
        detect_indicator_release_missed(),
        (today or indicator_today(),),
        what="expected releases with no new vintage",
    )


def check_indicator_stale(db: Database, today: Optional[_dt.date] = None) -> int:
    """:func:`detect_indicator_stale`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_stale",
        detect_indicator_stale(),
        (today or indicator_today(),),
        what="series past their cadence and lag rule",
    )


def check_indicator_out_of_range(db: Database, today: Optional[_dt.date] = None) -> int:
    """:func:`detect_indicator_out_of_range`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_out_of_range",
        detect_indicator_out_of_range(),
        what="vintages outside their series' bounds",
    )


def check_indicator_rebased(db: Database, today: Optional[_dt.date] = None) -> int:
    """:func:`detect_indicator_rebased`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_rebased",
        detect_indicator_rebased(),
        what="vintages restating a history by one ratio",
    )


def check_indicator_vintage_chain(
    db: Database, today: Optional[_dt.date] = None
) -> int:
    """:func:`detect_indicator_vintage_chain`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_vintage_chain",
        detect_indicator_vintage_chain(),
        what="vintages known too early or out of order",
    )


def check_indicator_revision_outlier(
    db: Database, today: Optional[_dt.date] = None
) -> int:
    """:func:`detect_indicator_revision_outlier`, written once per open condition."""
    return _write_flags(
        db,
        "indicator_revision_outlier",
        detect_indicator_revision_outlier(),
        what="revisions far outside their series' history",
    )


#: The indicator checks with the query that detects each, for ``dq recheck``; the
#: two that take the date judged on are in INDICATOR_DATED.
INDICATOR_DETECTORS = {
    "indicator_release_missed": detect_indicator_release_missed,
    "indicator_stale": detect_indicator_stale,
    "indicator_out_of_range": detect_indicator_out_of_range,
    "indicator_rebased": detect_indicator_rebased,
    "indicator_vintage_chain": detect_indicator_vintage_chain,
    "indicator_revision_outlier": detect_indicator_revision_outlier,
}
#: The indicator detectors whose query takes the date judged on as its parameter.
INDICATOR_DATED = frozenset({"indicator_release_missed", "indicator_stale"})

#: The indicator checks, in the order ``run_all`` runs them: its last keys.
INDICATOR_CHECKS = {
    "indicator_release_missed": check_indicator_release_missed,
    "indicator_stale": check_indicator_stale,
    "indicator_out_of_range": check_indicator_out_of_range,
    "indicator_rebased": check_indicator_rebased,
    "indicator_vintage_chain": check_indicator_vintage_chain,
    "indicator_revision_outlier": check_indicator_revision_outlier,
}


# ---------------------------------------------------------------------------
# Regime runs (core.regime_*; ADR 0036 §5, migration 0065)
#
# ``regime_input_mismatch`` and ``regime_probability_invalid`` are written by
# ``fafnir regime load`` (fafnir.regime.load), which refuses the run: they are in
# REGIME_LOADER_CHECKS and are not re-detected here. ``regime_run_missing`` is a
# query: a model version the nightly step runs (one with a daily run) whose input
# composite gained a vintage that no daily or backfill run has used since. A
# vintage available on D is first read by a run as of D + 1 (``available_on < as_of``),
# so the condition is judged from D + 2 on, a night's grace. The loader closes the
# flag when a run after it loads; ``dq recheck`` closes it by the same query.
# ---------------------------------------------------------------------------
#: The flags ``fafnir regime load`` writes, not ``dq run``.
REGIME_LOADER_CHECKS = ("regime_input_mismatch", "regime_probability_invalid")


def regime_tables_exist(db: Database) -> bool:
    """Whether the regime tables exist (migration 0065)."""
    return bool(db.fetchval("SELECT to_regclass('core.regime_run') IS NOT NULL"))


def detect_regime_run_missing() -> str:
    """A composite vintage no run of its model has used (``warn``), keyed by the
    model (``name@version``) and the vintage's ``available_on``. Takes the date
    judged on as its parameter."""
    return """
        WITH models AS (
            SELECT m.model_id, m.name || '@' || m.version AS model, m.input_code,
                   (m.document #>> '{input,derivation_version}')::int
                       AS derivation_version
              FROM core.regime_model m
             WHERE EXISTS (SELECT 1 FROM core.regime_run r
                            WHERE r.model_id = m.model_id AND r.run_type = 'daily')
        ),
        latest AS (
            SELECT mo.*,
                   (SELECT max(v.available_on)
                      FROM core.indicator_vintage v
                      JOIN core.indicator_series s ON s.indicator_id = v.indicator_id
                     WHERE s.code = mo.input_code
                       AND v.derivation_version = mo.derivation_version)
                       AS available_on,
                   (SELECT max(r.as_of) FROM core.regime_run r
                     WHERE r.model_id = mo.model_id
                       AND r.run_type IN ('daily', 'backfill')) AS last_as_of
              FROM models mo
        )
        SELECT NULL::bigint AS security_id,
               'core.regime_run' AS table_name,
               jsonb_build_object('model', l.model,
                                  'available_on', l.available_on) AS record_key,
               'warn' AS severity,
               jsonb_build_object('input_code', l.input_code,
                                  'derivation_version', l.derivation_version,
                                  'last_run_as_of', l.last_as_of) AS detail
          FROM latest l
         WHERE l.available_on IS NOT NULL
           AND l.available_on < %s::date - 1
           AND (l.last_as_of IS NULL OR l.last_as_of <= l.available_on)
        """


def check_regime_run_missing(db: Database, today: Optional[_dt.date] = None) -> int:
    """:func:`detect_regime_run_missing`, written once per open condition."""
    return _write_flags(
        db,
        "regime_run_missing",
        detect_regime_run_missing(),
        (today or indicator_today(),),
        what="composite vintages no regime run has used",
    )


#: The regime check with the query that detects it, for ``dq recheck``.
REGIME_DETECTORS = {"regime_run_missing": detect_regime_run_missing}
#: The regime checks, in the order ``run_all`` runs them: its last keys.
REGIME_CHECKS = {"regime_run_missing": check_regime_run_missing}


# ---------------------------------------------------------------------------
# Classification history (core.security_classification_history; ADR 0028,
# migration 0052)
#
# Six conditions of the history as it stands, each a query, so `dq recheck` closes
# a flag its query no longer selects. Overlapping intervals are not a check: the
# table's deferred constraint trigger refuses them at commit.
# ---------------------------------------------------------------------------
#: Below this share of the coverage universe classified today, coverage is low.
CLASSIFICATION_COVERAGE_MIN = 0.90
#: A code that changes and changes back within this many days is a likely header
#: error (four quarters).
CLASSIFICATION_FLIP_DAYS = 366
#: A live security whose latest landed header is older than this many days is
#: stale (six quarters).
CLASSIFICATION_STALE_DAYS = 549

#: The coverage universe of the classification checks: securities trading today
#: whose Sharadar key has statements (a `fundamentals` row), as the factor model's
#: coverage universe is defined (fu ADR 0003).
_CLASSIFICATION_UNIVERSE = """
        SELECT s.security_id
          FROM core.security s
         WHERE s.is_actively_trading
           AND EXISTS (
                SELECT 1 FROM core.security_vendor_xref x
                  JOIN core.vendor_security v
                    ON v.vendor = x.vendor AND v.vendor_key = x.vendor_key
                 WHERE x.security_id = s.security_id AND x.vendor = 'sharadar'
                   AND x.valid_to IS NULL AND v.vendor_table = 'fundamentals')
"""
_CLASSIFICATION_TODAY = """
        SELECT h.security_id, h.code, h.valid_from, h.knowledge_source
          FROM core.security_classification_history h
         WHERE h.scheme = 'sic' AND h.valid_from <= CURRENT_DATE
           AND (h.valid_to IS NULL OR h.valid_to >= CURRENT_DATE)
"""


def classification_tables_exist(db: Database) -> bool:
    """Whether the classification tables exist (migration 0052)."""
    return bool(
        db.fetchval(
            "SELECT to_regclass('core.security_classification_history') IS NOT NULL "
            "AND to_regclass('ref.industry_map') IS NOT NULL"
        )
    )


def detect_classification_missing() -> str:
    """A security in the coverage universe with no interval covering today
    (``info``): no CIK, no header landed for its CIK, or a CIK whose every header
    gave no code. The count of these flags is the coverage statistic."""
    return f"""
        WITH universe AS ({_CLASSIFICATION_UNIVERSE}),
        today AS ({_CLASSIFICATION_TODAY})
        SELECT u.security_id,
               'core.security_classification_history' AS table_name,
               jsonb_build_object('scheme', 'sic') AS record_key,
               'info' AS severity,
               '{{}}'::jsonb AS detail
          FROM universe u
         WHERE NOT EXISTS (SELECT 1 FROM today t WHERE t.security_id = u.security_id)
        """


def detect_classification_coverage_low() -> str:
    """The share of the coverage universe with an interval covering today is
    below ``CLASSIFICATION_COVERAGE_MIN`` (``warn``, one flag, no security). Not
    judged while the history is empty: that is a backfill not run yet."""
    return f"""
        WITH universe AS ({_CLASSIFICATION_UNIVERSE}),
        today AS ({_CLASSIFICATION_TODAY}),
        counts AS (
            SELECT count(*) AS securities,
                   count(*) FILTER (WHERE EXISTS (
                        SELECT 1 FROM today t
                         WHERE t.security_id = u.security_id)) AS classified
              FROM universe u
        )
        SELECT NULL::bigint AS security_id,
               'core.security_classification_history' AS table_name,
               jsonb_build_object('scheme', 'sic', 'universe', 'active_with_statements')
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('securities', c.securities,
                                  'classified', c.classified,
                                  'minimum', {CLASSIFICATION_COVERAGE_MIN}) AS detail
          FROM counts c
         WHERE c.securities > 0
           AND EXISTS (SELECT 1 FROM core.security_classification_history)
           AND c.classified < c.securities * {CLASSIFICATION_COVERAGE_MIN}
        """


def detect_classification_unmapped() -> str:
    """A code in the history that the latest published or grouped map version
    does not map (``warn``, one flag per version and code, no security). Not
    judged while no such version is loaded: a draft map is not a reference."""
    return """
        WITH current_map AS (
            SELECT map_version FROM ref.industry_map_version
             WHERE provenance IN ('published', 'grouped')
             ORDER BY loaded_at DESC, map_version DESC
             LIMIT 1
        ),
        codes AS (
            SELECT h.code, count(DISTINCT h.security_id) AS securities
              FROM core.security_classification_history h
             WHERE h.scheme = 'sic'
             GROUP BY h.code
        )
        SELECT NULL::bigint AS security_id,
               'core.security_classification_history' AS table_name,
               jsonb_build_object('map_version', m.map_version, 'code', c.code)
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('securities', c.securities) AS detail
          FROM codes c CROSS JOIN current_map m
         WHERE NOT EXISTS (SELECT 1 FROM ref.industry_map im
                            WHERE im.map_version = m.map_version
                              AND im.scheme = 'sic' AND im.code = c.code)
        """


def detect_classification_flip() -> str:
    """A security whose code changes and changes back within
    ``CLASSIFICATION_FLIP_DAYS`` (``warn``): A, then B, then A again. Usually a
    header error; sometimes a real reassignment undone. A person decides."""
    return f"""
        WITH filed AS (
            SELECT security_id, code, valid_from, source_ref,
                   lead(code) OVER w AS next_code,
                   lead(valid_from) OVER w AS next_from,
                   lag(code) OVER w AS prev_code
              FROM core.security_classification_history
             WHERE scheme = 'sic' AND knowledge_source = 'filed'
            WINDOW w AS (PARTITION BY security_id ORDER BY valid_from)
        )
        SELECT f.security_id,
               'core.security_classification_history' AS table_name,
               jsonb_build_object('scheme', 'sic', 'valid_from', f.valid_from::text)
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('code', f.code, 'around', f.prev_code,
                                  'until', f.next_from::text,
                                  'filing', f.source_ref) AS detail
          FROM filed f
         WHERE f.prev_code IS NOT NULL AND f.prev_code = f.next_code
           AND f.next_from - f.valid_from <= {CLASSIFICATION_FLIP_DAYS}
        """


def detect_classification_stale() -> str:
    """A security trading today with a CIK and landed headers, none filed in the
    last ``CLASSIFICATION_STALE_DAYS`` (``warn``): the nightly is not reaching it,
    or the company has stopped filing. A CIK never read is
    ``classification_missing``'s, not this."""
    return f"""
        WITH cik AS (
            SELECT s.security_id,
                   lpad(ltrim(btrim(coalesce(
                        (SELECT v.cik FROM core.security_vendor_xref x
                           JOIN core.vendor_security v
                             ON v.vendor = x.vendor AND v.vendor_key = x.vendor_key
                          WHERE x.security_id = s.security_id
                            AND x.vendor = 'sharadar'
                            AND btrim(v.cik) ~ '^[0-9]{{1,10}}$'
                          ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC
                          LIMIT 1),
                        CASE WHEN btrim(s.cik) ~ '^[0-9]{{1,10}}$' THEN s.cik END)),
                        '0'), 10, '0') AS cik
              FROM core.security s
             WHERE s.is_actively_trading
        ),
        last AS (
            SELECT c.security_id, c.cik, max(h.filing_date) AS last_filed
              FROM cik c
              JOIN landing.edgar_filing_header h ON h.cik = c.cik
             WHERE c.cik <> '0000000000'
             GROUP BY c.security_id, c.cik
        )
        SELECT l.security_id,
               'landing.edgar_filing_header' AS table_name,
               jsonb_build_object('cik', l.cik) AS record_key,
               'warn' AS severity,
               jsonb_build_object('last_filed', l.last_filed::text) AS detail
          FROM last l
         WHERE l.last_filed < CURRENT_DATE - {CLASSIFICATION_STALE_DAYS}
        """


def detect_classification_disagrees() -> str:
    """A security whose SIC code in force today, from a filing, differs from
    the code on its Sharadar row today (``info``). Disagreement is expected
    sometimes (the vendor's code is its own reading, or newer or older than the
    last header); many at once says something changed in one source."""
    return f"""
        WITH today AS ({_CLASSIFICATION_TODAY}),
        vendor AS (
            SELECT DISTINCT ON (x.security_id)
                   x.security_id, lpad(btrim(v.sic_code), 4, '0') AS sic_code
              FROM core.security_vendor_xref x
              JOIN core.vendor_security v
                ON v.vendor = x.vendor AND v.vendor_key = x.vendor_key
             WHERE x.vendor = 'sharadar' AND x.valid_to IS NULL
               AND btrim(v.sic_code) ~ '^[0-9]{{1,4}}$'
             ORDER BY x.security_id, v.vendor_table
        )
        SELECT t.security_id,
               'core.security_classification_history' AS table_name,
               jsonb_build_object('scheme', 'sic', 'edgar', t.code,
                                  'sharadar', v.sic_code) AS record_key,
               'info' AS severity,
               jsonb_build_object('valid_from', t.valid_from::text) AS detail
          FROM today t
          JOIN vendor v USING (security_id)
         WHERE t.knowledge_source = 'filed' AND t.code <> v.sic_code
        """


def detect_security_cik_conflict() -> str:
    """A security whose master CIK (``core.security.cik``, the value it was minted
    with) differs from its Sharadar row's (``info``, #319). The CIK fafnir reads is
    the Sharadar row's (``repository.security_identities``); the master's still
    names another registrant for any reader of ``core.security`` itself. Closed by
    ``dq recheck`` once the two agree."""
    from fafnir.db.repository import _resolved_cik_sql

    return f"""
        WITH c AS (SELECT s.security_id, {_resolved_cik_sql()})
        SELECT c.security_id, 'core.security' AS table_name,
               jsonb_build_object('master_cik', c.master_cik,
                                  'sharadar_cik', c.vendor_cik) AS record_key,
               'info' AS severity,
               jsonb_build_object('sharadar_name', c.vendor_name) AS detail
          FROM c
         WHERE c.vendor_cik IS NOT NULL AND c.master_cik IS NOT NULL
           AND c.vendor_cik <> c.master_cik
        """


def check_security_cik_conflict(db: Database) -> int:
    return _write_flags(
        db,
        "security_cik_conflict",
        detect_security_cik_conflict(),
        what="securities whose master CIK is not their Sharadar row's",
    )


def check_classification_missing(db: Database) -> int:
    return _write_flags(
        db,
        "classification_missing",
        detect_classification_missing(),
        what="securities without a classification today",
    )


def check_classification_coverage_low(db: Database) -> int:
    return _write_flags(
        db,
        "classification_coverage_low",
        detect_classification_coverage_low(),
        what="coverage below the minimum",
    )


def check_classification_unmapped(db: Database) -> int:
    return _write_flags(
        db,
        "classification_unmapped",
        detect_classification_unmapped(),
        what="codes the current map does not map",
    )


def check_classification_flip(db: Database) -> int:
    return _write_flags(
        db,
        "classification_flip",
        detect_classification_flip(),
        what="codes changed and changed back",
    )


def check_classification_stale(db: Database) -> int:
    return _write_flags(
        db,
        "classification_stale",
        detect_classification_stale(),
        what="securities with no recent header",
    )


def check_classification_disagrees(db: Database) -> int:
    return _write_flags(
        db,
        "classification_disagrees",
        detect_classification_disagrees(),
        what="codes that differ from Sharadar's",
    )


#: The classification checks with the query that detects each, for ``dq recheck``.
CLASSIFICATION_DETECTORS = {
    "classification_missing": detect_classification_missing,
    "classification_coverage_low": detect_classification_coverage_low,
    "classification_unmapped": detect_classification_unmapped,
    "classification_flip": detect_classification_flip,
    "classification_stale": detect_classification_stale,
    "classification_disagrees": detect_classification_disagrees,
    # Not a classification as such, but the CIK classification reads (#319).
    "security_cik_conflict": detect_security_cik_conflict,
}

#: The classification checks, in the order ``run_all`` runs them: its last keys.
CLASSIFICATION_CHECKS = {
    "classification_missing": check_classification_missing,
    "classification_coverage_low": check_classification_coverage_low,
    "classification_unmapped": check_classification_unmapped,
    "classification_flip": check_classification_flip,
    "classification_stale": check_classification_stale,
    "classification_disagrees": check_classification_disagrees,
    "security_cik_conflict": check_security_cik_conflict,
}


# ---------------------------------------------------------------------------
# The attribute snapshot (ADR 0030, migration 0054)
# ---------------------------------------------------------------------------
#: A snapshot that has not succeeded for longer than this many calendar days is
#: flagged: the nightly runs Monday to Friday, so a long weekend is four days.
ATTRIBUTE_SNAPSHOT_STALE_DAYS = 4


def attribute_snapshot_exists(db: Database) -> bool:
    """Whether the snapshot table exists (migration 0054)."""
    return bool(
        db.fetchval(
            "SELECT to_regclass('core.security_attribute_snapshot') IS NOT NULL"
        )
    )


def detect_attribute_snapshot_stale() -> str:
    """The snapshot has begun and has not succeeded for more than
    ``ATTRIBUTE_SNAPSHOT_STALE_DAYS`` days (``warn``). A change made while it does
    not run is recorded when it next runs, dated that day: the history has a hole
    where the change could have been, which nothing can fill later. A warehouse
    where the snapshot has never recorded a row is not judged: the step has not
    been started (``fafnir ingest attribute-snapshot``), which its absence from the
    nightly's output says."""
    return f"""
        WITH last AS (
            SELECT max(started_at) AS last_success
              FROM ops.ingestion_run
             WHERE source = 'fafnir' AND endpoint = 'attribute-snapshot'
               AND status = 'success'
        ),
        began AS (
            SELECT min(snapshot_date) AS first_snapshot,
                   max(snapshot_date) AS last_change
              FROM core.security_attribute_snapshot
        )
        SELECT NULL::bigint AS security_id,
               'core.security_attribute_snapshot' AS table_name,
               jsonb_build_object('step', 'attribute-snapshot') AS record_key,
               'warn' AS severity,
               jsonb_build_object('last_success', l.last_success::text,
                                  'first_snapshot', b.first_snapshot::text,
                                  'last_change', b.last_change::text) AS detail
          FROM last l, began b
         WHERE b.first_snapshot IS NOT NULL
           AND (l.last_success IS NULL
                OR l.last_success < now() - interval '{ATTRIBUTE_SNAPSHOT_STALE_DAYS} days')
        """


def check_attribute_snapshot_stale(db: Database) -> int:
    return _write_flags(
        db,
        "attribute_snapshot_stale",
        detect_attribute_snapshot_stale(),
        what="a snapshot that has stopped",
    )


#: The attribute snapshot's check with its query, for ``dq recheck``.
ATTRIBUTE_DETECTORS = {
    "attribute_snapshot_stale": detect_attribute_snapshot_stale,
}

#: The attribute snapshot's checks, in the order ``run_all`` runs them: after the
#: classification checks, before the factor checks.
ATTRIBUTE_CHECKS = {
    "attribute_snapshot_stale": check_attribute_snapshot_stale,
}


# ---------------------------------------------------------------------------
# Factor data (the factor schema and store; ADR 0029 §5, milestone M6)
#
# The nine checks are written once, in fafnir.factor.checks (seven over a run's
# outputs) and fafnir.ingest.factors (the store against its register, and the
# production models' gaps). The loader runs the run-level seven on staged data
# before it promotes anything; here they run on what is stored. They read Parquet
# files as well as tables, so they are not queries `dq recheck` can re-run: a
# condition that no longer holds is closed by `dq resolve` once the corrected run
# is loaded (the playbooks say how).
# ---------------------------------------------------------------------------
#: The factor checks, in the order ``run_all`` reports them: its last keys.
FACTOR_CHECKS = (
    "factor_coverage",
    "factor_estu_size",
    "factor_standardization",
    "factor_industry_constraint",
    "factor_index_consistency",
    "factor_return_outlier",
    "factor_imputation_rate",
    "factor_store_register",
    "factor_run_gap",
)


def factor_tables_exist(db: Database) -> bool:
    """Whether the factor schema exists (migration 0049)."""
    return bool(db.fetchval("SELECT to_regclass('factor.run') IS NOT NULL"))


def run_factor_checks(db: Database, store_dir: Optional[str] = None) -> dict:
    """Every factor check on stored data, written as flags once per open
    condition; the number of new flags per check. Without ``store_dir`` the checks
    that read the store's files judge the tables alone, and
    ``factor_store_register`` does not run."""
    from fafnir.db import repository as repo
    from fafnir.factor.store import Store
    from fafnir.ingest.factors import stored_conditions

    store = Store(store_dir) if store_dir else None
    found = stored_conditions(db, store)
    out = {}
    for check in FACTOR_CHECKS:
        mine = [c.as_dict() for c in found if c.check == check]
        out[check] = repo.write_factor_flags(db, mine)
        logger.info(
            "%s check: %d condition(s), %d newly flagged", check, len(mine), out[check]
        )
    return out


# ---------------------------------------------------------------------------
# Forecast data (the forecast schema and store; ADR 0042 §3-§4, VM-A10)
#
# Nine checks after promotion, which flag and never block. Two are queries
# (``forecast_run_gap``, ``forecast_pending_age``), written here and closed by `dq
# recheck` when their query no longer selects them. The other seven read the
# store's Parquet files or ``duk`` (fafnir.forecast.stored), so a condition that no
# longer holds is closed by `dq resolve` once the corrected run is loaded, as the
# factor checks' are, except ``forecast_pending_resolvable``, which `dq recheck`
# closes once a rescoring run has resolved the target. They run whole here and
# scoped to a night's runs at the end of the forecast nightly
# (:func:`run_forecast_checks` with ``run_ids``).
# ---------------------------------------------------------------------------
#: The calendar the forecast checks count sessions on (as the forecast loader).
FORECAST_CALENDAR = "NYSE"
#: The forecast checks, in the order ``run_all`` reports them: its last keys
#: (``fafnir.forecast.stored.CHECKS``, held equal by a test).
FORECAST_CHECKS = (
    "forecast_bounds",
    "forecast_coverage",
    "forecast_ewma_floor_boundary",
    "forecast_store_register",
    "forecast_run_gap",
    "forecast_pending_resolvable",
    "forecast_pending_age",
    "forecast_stale_run",
    "forecast_missing_session",
)


def forecast_tables_exist(db: Database) -> bool:
    """Whether the forecast schema exists (migration 0059)."""
    return bool(
        db.fetchval("SELECT to_regclass('forecast.designated_run') IS NOT NULL")
    )


def detect_forecast_run_gap() -> str:
    """An origin of a production model version, from its ``start_date`` to its last
    designated origin, with no designated run (``warn``), keyed by the model
    (``name.version``) and the origin: every session for a model of daily series,
    every month-end session for one of month-end series only."""
    return f"""
        WITH models AS (
            SELECT m.model_id, m.name || '.' || m.version AS model, m.start_date,
                   (SELECT max(d.origin_date) FROM forecast.designated_run d
                     WHERE d.model_id = m.model_id) AS last_origin,
                   EXISTS (SELECT 1 FROM forecast.model_series ms
                             JOIN forecast.series_def s USING (series_id)
                            WHERE ms.model_id = m.model_id AND s.cadence = 'daily')
                       AS daily
              FROM forecast.model_def m
             WHERE m.status = 'production'
        ),
        sessions AS (
            SELECT c.trade_date,
                   lead(c.trade_date) OVER (ORDER BY c.trade_date) AS next_session
              FROM ref.trading_calendar c
             WHERE c.exchange_code = '{FORECAST_CALENDAR}' AND c.is_open
        )
        SELECT NULL::bigint AS security_id,
               'forecast.designated_run' AS table_name,
               jsonb_build_object('model', mo.model,
                                  'origin', s.trade_date::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object('start_date', mo.start_date,
                                  'last_origin', mo.last_origin,
                                  'cadence', CASE WHEN mo.daily THEN 'daily'
                                                  ELSE 'month_end' END) AS detail
          FROM models mo
          JOIN sessions s
            ON s.trade_date BETWEEN mo.start_date AND mo.last_origin
         WHERE (mo.daily OR s.next_session IS NULL
                OR date_trunc('month', s.next_session) <> date_trunc('month', s.trade_date))
           AND NOT EXISTS (SELECT 1 FROM forecast.designated_run d
                            WHERE d.model_id = mo.model_id
                              AND d.origin_date = s.trade_date)
        """


def detect_forecast_pending_age() -> str:
    """A pending target whose delisting was more than
    :data:`fafnir.forecast.stored.PENDING_AGE_SESSIONS` sessions before the date
    judged on (``info``): fu's delisting return has not arrived. Keyed by the
    security and the target's origin and horizon. Takes the date as its
    parameter."""
    from fafnir.forecast.stored import PENDING_AGE_SESSIONS

    return f"""
        SELECT p.security_id,
               'forecast.pending_target' AS table_name,
               jsonb_build_object('horizon', p.horizon_sessions,
                                  'origin', p.origin_date::text) AS record_key,
               'info' AS severity,
               jsonb_build_object('delisting_date', p.delisting_date,
                                  'reason', p.reason, 'sessions', n.sessions,
                                  'run_id', p.run_id) AS detail
          FROM forecast.pending_target p
          CROSS JOIN LATERAL (
                SELECT count(*) AS sessions FROM ref.trading_calendar c
                 WHERE c.exchange_code = '{FORECAST_CALENDAR}' AND c.is_open
                   AND c.trade_date > p.delisting_date
                   AND c.trade_date <= %s::date) n
         WHERE p.resolved_run_id IS NULL
           AND n.sessions > {PENDING_AGE_SESSIONS}
        """


def check_forecast_run_gap(db: Database) -> int:
    """:func:`detect_forecast_run_gap`, written once per open condition."""
    return _write_flags(
        db,
        "forecast_run_gap",
        detect_forecast_run_gap(),
        what="origins of production forecast models with no designated run",
    )


def check_forecast_pending_age(db: Database, today: Optional[_dt.date] = None) -> int:
    """:func:`detect_forecast_pending_age`, written once per open condition."""
    return _write_flags(
        db,
        "forecast_pending_age",
        detect_forecast_pending_age(),
        (today or indicator_today(),),
        what="pending targets whose delisting return is overdue",
    )


#: The forecast checks that are queries, for ``dq recheck``.
FORECAST_DETECTORS = {
    "forecast_run_gap": detect_forecast_run_gap,
    "forecast_pending_age": detect_forecast_pending_age,
}


def run_forecast_checks(
    db: Database,
    store_dir: Optional[str] = None,
    *,
    run_ids: Optional[Sequence[str]] = None,
    today: Optional[_dt.date] = None,
) -> dict:
    """Every forecast check, written as flags once per open condition; the number
    of new flags per check, in :data:`fafnir.forecast.stored.CHECKS` order.
    ``run_ids`` scopes the checks over files to the origins those runs are
    designated for (a night's); the queries and the pending read are whole either
    way. Without ``store_dir`` the checks over files do not run (logged)."""
    from fafnir.db import repository as repo
    from fafnir.forecast import stored
    from fafnir.forecast.store import Store

    found, notes = stored.stored_conditions(
        db,
        Store(store_dir) if store_dir else None,
        run_ids=run_ids,
        dsn=getattr(db, "dsn", None),
        today=today,
    )
    for name, note in notes.items():
        logger.info("forecast checks: %s not checked: %s", name, note)
    out = {}
    for check in FORECAST_CHECKS:
        if check == "forecast_run_gap":
            out[check] = check_forecast_run_gap(db)
            continue
        if check == "forecast_pending_age":
            out[check] = check_forecast_pending_age(db, today)
            continue
        mine = [
            {
                **c.as_dict(),
                "table": c.detail.get("dataset", stored.TABLE[check]),
            }
            for c in found
            if c.check == check
        ]
        out[check] = repo.write_forecast_flags(db, mine)
        logger.info(
            "%s check: %d condition(s), %d newly flagged", check, len(mine), out[check]
        )
    return out


# ---------------------------------------------------------------------------
# Cash dividends whose ex-date close does not drop (#490)
#
# fafnir's adjusted series multiplies every close before an ex-date by (P0 - D)/P0,
# P0 the raw close before it, so the ex-date's adjusted return is P1/(P0 - D) - 1.
# CRSP's is (P1 + D)/P0 - 1. The two differ by D(P1 - (P0 - D))/(P0(P0 - D)): nothing
# when the price falls by the dividend, and about the yield when it does not fall at
# all. A dividend the tape never went ex on is almost always misdated or spurious,
# and the adjusted series then shows a gain of about D/P on a day the holder made
# nothing: the 1999 phantom distributions (JEF, NRT, APT, ONIT, SHEN) were found by
# exactly those returns. The owner kept the convention (2026-12-22) because it keeps
# that signal; this check reads it.
#
# A pass over every cash dividend, as `outlier` is over every bar, but it reads far
# less: one bounded index probe per dividend for its prior close, a second only for
# a dividend of at least DIVIDEND_DROP_MIN_YIELD, and the noise window only for the
# few of those whose close did not fall. Each probe is bounded in dates, so it reads
# one or two of daily_price's yearly partitions.
# ---------------------------------------------------------------------------
DIVIDEND_DROP_CHECK = "dividend_no_drop"

#: The share of the dividend the ex-date close must fall by, net of the market,
#: for the dividend to have gone ex. The two readings it separates are "the whole
#: dividend" (1) and "none of it" (0), so the test is the midpoint between them, as
#: the fund NAV probe's is (``fmp_probe.NAV_DROP_MIN_SHARE``).
DIVIDEND_DROP_MAX_SHARE = 0.5

#: The smallest dividend judged, as a share of the prior close (the post-split
#: one). Below it noise dominates: half of a 1% dividend is a quarter of a 2% daily
#: move, and a stock moving 2% a day fails that midpoint on noise alone on about two
#: ex-dates in five. It is also the floor under a series whose closes barely move (a
#: stale or thinly traded one, whose measured noise is zero), where the next rule
#: cannot help: 3% is DIVIDEND_DROP_NOISE_MULTIPLE times a 0.5% daily move.
DIVIDEND_DROP_MIN_YIELD = 0.03

#: How many times the security's own daily noise the dividend must be before its
#: close can say anything. With the midpoint test the shortfall must then be at
#: least three standard deviations of an ordinary day. An ordinary dividend (a
#: fraction of a day's move) is never judged, and a special only when it is large
#: against the stock's own moves: 10% on a stock moving 1.5% a day, not 2%. Tuned
#: on the 1999 classification of 2026-12-21 (doc/operations.md, "A dividend the
#: close does not fall by").
DIVIDEND_DROP_NOISE_MULTIPLE = 6.0

#: The noise is 1.4826 x the median absolute raw close-to-close return over the
#: security's last DIVIDEND_DROP_NOISE_RETURNS returns up to the prior close: a
#: robust standard deviation that one bad print or one earlier event does not move.
#: Raw, so it carries the market's variance too, which only makes it larger.
DIVIDEND_DROP_NOISE_RETURNS = 20
#: Fewer returns than this (a new listing) and the noise is unknown: not judged.
DIVIDEND_DROP_MIN_RETURNS = 10
#: The calendar days before the prior close the noise's bars are read from: room
#: for DIVIDEND_DROP_NOISE_RETURNS sessions and some missing ones, and a bound on
#: the probe's partitions.
DIVIDEND_DROP_NOISE_WINDOW_DAYS = 60

#: The prior close and the ex-date's close are the security's bars within this
#: many calendar days before, and on or after, the ex-date. A bar further out
#: belongs to a halt, not to the dividend (as SPLIT_BASIS_OPEN_WITHIN_DAYS).
DIVIDEND_DROP_WITHIN_DAYS = 10


def market_security_id(db: Database, market: Optional[str] = None) -> Optional[int]:
    """The security the market move is read from: ``market`` (a ticker), by
    default dorq's reference (``fafnir.dq.dorq.DEFAULT_MARKET``, ``[dq]
    dorq_market``: SPY). ``""`` names none, and so does a ticker no security holds:
    the move is then taken as zero."""
    from fafnir.db import repository as repo

    if market is None:
        from fafnir.dq.dorq import DEFAULT_MARKET

        market = DEFAULT_MARKET
    if not market:
        return None
    return repo.resolve_security_id(db, market)


def detect_dividend_no_drop() -> str:
    """Cash dividends of equities whose ex-date close did not fall by at least
    :data:`DIVIDEND_DROP_MAX_SHARE` of the dividend, net of the market's move that
    session, where the dividend is large enough against both
    :data:`DIVIDEND_DROP_MIN_YIELD` and the security's own noise
    (:data:`DIVIDEND_DROP_NOISE_MULTIPLE`) for the close to tell.

    The arithmetic is the factor's (:mod:`fafnir.ingest.adjustments`): P0 is the raw
    close before the ex-date, put on the post-split basis by the den/num of the split
    rows on the ex-date. A spin factor's is included too, because the price falls by
    it as well (the factor values the dividend without it, so the yield here is a
    little larger on such a date). The close the dividend predicts is
    P0 x (1 + m) - D, m the market's raw close-to-close return over the same two
    dates, and the drop share is (P0 x (1 + m) - P1) / D. P1 is the first close on
    or after the ex-date that traded: a zero-volume bar carries the last trade's
    close, which cannot show a drop, so the next traded bar within
    :data:`DIVIDEND_DROP_WITHIN_DAYS` is read instead, and with none the dividend is
    not judged. A flat series that does trade is still judged from the floor.
    Funds and ETFs are skipped:
    their NAV distributions are another question (ADR 0006, ``source probe-fund``).

    Takes one parameter, the market's security_id (:func:`market_security_id`);
    NULL reads the move as zero. One flag per dividend, keyed by its ex-date, as
    `fafnir adjust` keys the dividend's own flags; ``warn``.
    """
    return f"""
        WITH mkt AS MATERIALIZED (
            SELECT p.trade_date, p.close::float8 AS close
              FROM core.daily_price p
             WHERE p.security_id = %s::bigint AND p.close > 0
        ),
        -- The price factor (den/num) of the split rows on each date: a share
        -- split and a spin factor can share one (0070).
        splits AS MATERIALIZED (
            SELECT sp.security_id, sp.ex_date,
                   exp(sum(ln(sp.split_denominator::float8
                              / sp.split_numerator::float8))) AS split_price
              FROM core.corporate_action sp
             WHERE sp.action_type = 'split'
             GROUP BY sp.security_id, sp.ex_date
        ),
        divs AS MATERIALIZED (
            SELECT ca.corporate_action_id, ca.security_id, ca.ex_date, ca.source,
                   ca.currency, ca.dividend_amount::float8 AS amount,
                   coalesce(sp.split_price, 1.0) AS split_price
              FROM core.corporate_action ca
              JOIN core.security s ON s.security_id = ca.security_id
              LEFT JOIN splits sp
                ON sp.security_id = ca.security_id AND sp.ex_date = ca.ex_date
             WHERE ca.action_type = 'dividend' AND ca.dividend_amount > 0
               AND NOT (s.asset_type IN ('etf', 'fund') OR s.is_etf OR s.is_fund)
        ),
        prior AS MATERIALIZED (
            SELECT d.*, b.trade_date AS prior_date, b.close::float8 AS prior_close
              FROM divs d
             CROSS JOIN LATERAL (
                    SELECT p.trade_date, p.close
                      FROM core.daily_price p
                     WHERE p.security_id = d.security_id
                       AND p.trade_date < d.ex_date
                       AND p.trade_date >= d.ex_date - {DIVIDEND_DROP_WITHIN_DAYS}
                     ORDER BY p.trade_date DESC
                     LIMIT 1) b
             WHERE b.close > 0
        ),
        sized AS MATERIALIZED (
            SELECT pr.*, pr.prior_close * pr.split_price AS basis,
                   pr.amount / (pr.prior_close * pr.split_price) AS yield
              FROM prior pr
             WHERE pr.amount / (pr.prior_close * pr.split_price)
                   >= {DIVIDEND_DROP_MIN_YIELD}
        ),
        moved AS MATERIALIZED (
            SELECT z.*, a.trade_date AS ex_close_date, a.close::float8 AS ex_close,
                   CASE WHEN m0.close IS NOT NULL AND m1.close IS NOT NULL
                        THEN m1.close / m0.close - 1 END AS market_move
              FROM sized z
             CROSS JOIN LATERAL (
                    SELECT p.trade_date, p.close
                      FROM core.daily_price p
                     WHERE p.security_id = z.security_id
                       AND p.trade_date >= z.ex_date
                       AND p.trade_date <= z.ex_date + {DIVIDEND_DROP_WITHIN_DAYS}
                       -- A zero-volume bar's close is a carry, not a trade: the
                       -- ex-date close is the first traded one (an unknown volume
                       -- counts as traded).
                       AND coalesce(p.volume, 1) > 0
                     ORDER BY p.trade_date
                     LIMIT 1) a
              LEFT JOIN mkt m0 ON m0.trade_date = z.prior_date
              LEFT JOIN mkt m1 ON m1.trade_date = a.trade_date
        ),
        shortfall AS MATERIALIZED (
            SELECT v.*,
                   v.basis * (1 + coalesce(v.market_move, 0)) - v.amount
                       AS expected_close,
                   (v.basis * (1 + coalesce(v.market_move, 0)) - v.ex_close)
                       / v.amount AS drop_share
              FROM moved v
             WHERE (v.basis * (1 + coalesce(v.market_move, 0)) - v.ex_close)
                   / v.amount < {DIVIDEND_DROP_MAX_SHARE}
        ),
        judged AS (
            SELECT f.*, n.returns, n.noise
              FROM shortfall f
             CROSS JOIN LATERAL (
                    SELECT count(x.r) AS returns,
                           1.4826 * percentile_cont(0.5)
                               WITHIN GROUP (ORDER BY abs(x.r)) AS noise
                      FROM (
                            SELECT w.close / nullif(lag(w.close)
                                       OVER (ORDER BY w.trade_date), 0) - 1 AS r
                              FROM (
                                    SELECT p.trade_date, p.close::float8 AS close
                                      FROM core.daily_price p
                                     WHERE p.security_id = f.security_id
                                       AND p.trade_date <= f.prior_date
                                       AND p.trade_date > f.prior_date
                                           - {DIVIDEND_DROP_NOISE_WINDOW_DAYS}
                                     ORDER BY p.trade_date DESC
                                     LIMIT {DIVIDEND_DROP_NOISE_RETURNS + 1}) w
                           ) x
                     WHERE x.r IS NOT NULL) n
             WHERE n.returns >= {DIVIDEND_DROP_MIN_RETURNS}
               AND f.yield >= {DIVIDEND_DROP_NOISE_MULTIPLE} * n.noise
        )
        SELECT j.security_id, 'core.corporate_action' AS table_name,
               jsonb_build_object('ex_date', j.ex_date::text) AS record_key,
               'warn' AS severity,
               jsonb_build_object(
                   'corporate_action_id', j.corporate_action_id,
                   'dividend', j.amount, 'currency', j.currency, 'source', j.source,
                   'prior_date', j.prior_date::text, 'prior_close', j.prior_close,
                   'ex_close_date', j.ex_close_date::text, 'ex_close', j.ex_close,
                   'market_move', j.market_move,
                   'expected_close', round(j.expected_close::numeric, 6)::float8,
                   'yield', round(j.yield::numeric, 6)::float8,
                   'drop_share', round(j.drop_share::numeric, 4)::float8,
                   'noise', round(j.noise::numeric, 6)::float8,
                   'noise_returns', j.returns)
               || CASE WHEN j.split_price = 1 THEN '{{}}'::jsonb
                       ELSE jsonb_build_object('split_price_factor', j.split_price)
                  END AS detail
          FROM judged j
        """


def check_dividend_no_drop(db: Database, market_id: Optional[int] = None) -> int:
    """:func:`detect_dividend_no_drop`, written once per open condition, against
    the market security ``market_id`` (:func:`market_security_id`)."""
    return _write_flags(
        db,
        DIVIDEND_DROP_CHECK,
        detect_dividend_no_drop(),
        (market_id,),
        what="cash dividends the ex-date close does not fall by",
    )


#: The corporate-action checks that are queries, for ``dq recheck``. Each takes the
#: market's security_id as its one parameter.
ACTION_DETECTORS = {DIVIDEND_DROP_CHECK: detect_dividend_no_drop}

#: The corporate-action checks, in the order ``run_all`` runs them: its last keys.
ACTION_CHECKS = {DIVIDEND_DROP_CHECK: check_dividend_no_drop}


# ---------------------------------------------------------------------------
# market_cap_jump (#515): a market cap that moves with no matching return
#
# mart.fn_daily_market_cap is the raw close x the shares of the balance sheet in
# force, in that day's share terms, x SF1's share factor. Between two sessions it
# moves with the price, and also on the days something else in it changes: a
# balance sheet becomes known or goes stale, a share factor changes, a split moves
# the count. On those days a wrong input shows as a jump the total return does not
# explain: Time Warner's 80,000,000,001 shares on 2004-03-15 (x17.7), a reverse
# split folded into a spin factor (Motorola Solutions 2011-01-04, x4.0), the
# fabricated splits Symantec's next filing undid (2011-2013).
# ---------------------------------------------------------------------------
MARKET_CAP_JUMP_CHECK = "market_cap_jump"

#: The day's market cap ratio, divided by the total return (the adjusted close's
#: ratio), at or beyond which, either way, the move is flagged. A real count rarely
#: changes this much from one filing to the next; when it does (a merger paid in
#: stock, a share class collapsed) the flag is accepted with the filing. Tuned on
#: 2026-12-27: the #515 cases are x2.05 to x17.7 on the day they begin and x3 to
#: x18 on the day they end, while 152,709 security-days of 400 securities in
#: 2025-26 and 88,234 of 119 in 2007-09 held 3 each beyond x2.
MARKET_CAP_JUMP_FACTOR = 2.0

#: The smallest market cap, on one side of the jump or the other, the check judges,
#: in the trading currency. Below it a micro-cap's real dilution (a SPAC's
#: redemptions, a reverse merger, an at-the-market issue) moves its count by this
#: much every few weeks: 17 of the 274 securities with a new input in the ten days
#: to 2026-12-24 jumped x2 or more, every one of them under $1bn either side, while
#: every #515 case is over it on one side (a wrong count that shrinks a large cap
#: is caught on its way down). This is the size that reaches a cap-weighted model.
MARKET_CAP_JUMP_MIN_CAP = 1_000_000_000

#: The nightly judges the sessions this many calendar days before the latest bar
#: and after: room for a filing SF1 delivers a few days after its known_from.
MARKET_CAP_JUMP_WINDOW_DAYS = 10

#: The bar before a judged session is read from this many calendar days before the
#: window: a longer gap is a halt, and its move is not this check's.
MARKET_CAP_JUMP_PRIOR_DAYS = 14


def market_cap_jump_window(
    db: Database, as_of: Optional[_dt.date] = None
) -> Optional[tuple[_dt.date, _dt.date]]:
    """The sessions the nightly judges: the ``MARKET_CAP_JUMP_WINDOW_DAYS`` up to
    ``as_of``, by default the latest bar of the last 30 days. None when there is
    no such bar (nothing loaded lately: nothing to judge)."""
    hi = as_of or db.fetchval(
        "SELECT max(trade_date) FROM core.daily_price "
        "WHERE trade_date >= current_date - 30"
    )
    if hi is None:
        return None
    return hi - _dt.timedelta(days=MARKET_CAP_JUMP_WINDOW_DAYS), hi


def _market_cap_moves_sql(ids: str, lo: str, hi: str) -> str:
    """Each session's market cap against the session before, for the securities
    ``ids`` (an SQL bigint[] expression) over ``lo``..``hi`` (SQL date
    expressions): ``security_id, trade_date, prev_date, prev_cap, market_cap,
    prev_shares, shares, prev_share_factor, share_factor, gross, fiscal_date,
    known_from, unexplained``, the last the cap's ratio over the total return."""
    return f"""
        SELECT c.security_id, c.trade_date,
               lag(c.trade_date) OVER ws AS prev_date,
               lag(c.market_cap) OVER ws AS prev_cap, c.market_cap,
               lag(c.shares_outstanding) OVER ws AS prev_shares,
               c.shares_outstanding AS shares,
               lag(c.share_factor) OVER ws AS prev_share_factor, c.share_factor,
               p.close / nullif(lag(p.close) OVER ws, 0) AS gross,
               c.fiscal_date, c.known_from, c.close_raw,
               lag(c.close_raw) OVER ws AS prev_close_raw
          FROM mart.fn_daily_market_cap({ids}, ({lo}) - {MARKET_CAP_JUMP_PRIOR_DAYS},
                                        {hi}) c
          JOIN mart.v_daily_price_adjusted p
            ON p.security_id = c.security_id AND p.trade_date = c.trade_date
           AND p.trade_date >= ({lo}) - {MARKET_CAP_JUMP_PRIOR_DAYS}
           AND p.trade_date <= {hi}
        WINDOW ws AS (PARTITION BY c.security_id ORDER BY c.trade_date)
    """


def _market_cap_jumped(m: str) -> str:
    """The test on a row of :func:`_market_cap_moves_sql` aliased ``m``."""
    return (
        f"{m}.prev_cap > 0 AND {m}.market_cap > 0 AND {m}.gross > 0 "
        f"AND greatest({m}.prev_cap, {m}.market_cap) >= {MARKET_CAP_JUMP_MIN_CAP} "
        f"AND {m}.prev_date >= {m}.trade_date - {MARKET_CAP_JUMP_PRIOR_DAYS} "
        f"AND abs(ln(({m}.market_cap / {m}.prev_cap) / {m}.gross)) "
        f">= ln({MARKET_CAP_JUMP_FACTOR})"
    )


def detect_market_cap_jump() -> str:
    """The sessions in the window (two parameters, its first and last date) on
    which a security's market cap moved by ``MARKET_CAP_JUMP_FACTOR`` or more
    beyond its total return, either way, and was ``MARKET_CAP_JUMP_MIN_CAP`` or
    more on one side. Only the securities on which something
    besides the price changed in the window are read (a balance sheet known, ended
    or gone stale, a share factor, a split), which are the only ones it can
    happen to, so the nightly reads a few hundred securities, not every one."""
    moves = _market_cap_moves_sql(
        "(SELECT a FROM ids)", "(SELECT lo FROM w)", "(SELECT hi FROM w)"
    )
    return f"""
        WITH w AS (SELECT %s::date AS lo, %s::date AS hi),
        cand AS (
            SELECT b.security_id FROM mart.v_balance_sheet_versions b, w
             WHERE b.superseded_at IS NULL AND b.shares_outstanding > 0
               AND (b.known_from BETWEEN w.lo AND w.hi
                    OR b.known_to BETWEEN w.lo AND w.hi
                    OR b.fiscal_date + 731 BETWEEN w.lo AND w.hi)
            UNION
            SELECT f.security_id FROM mart.v_share_factor_versions f, w
             WHERE f.superseded_at IS NULL
               AND (f.known_from BETWEEN w.lo AND w.hi
                    OR f.known_to BETWEEN w.lo AND w.hi)
            UNION
            SELECT a.security_id FROM mart.v_corporate_action a, w
             WHERE a.action_type = 'split' AND a.ex_date BETWEEN w.lo AND w.hi
        ),
        ids AS (SELECT coalesce(array_agg(security_id), '{{}}')::bigint[] AS a
                  FROM cand),
        m AS ({moves})
        SELECT m.security_id, 'core.daily_price' AS table_name,
               jsonb_build_object('trade_date', m.trade_date::text) AS record_key,
               'warn' AS severity,
               {_market_cap_detail("m")} AS detail
          FROM m, w
         WHERE m.trade_date BETWEEN w.lo AND w.hi AND {_market_cap_jumped("m")}
    """


def _market_cap_detail(m: str) -> str:
    return f"""jsonb_build_object(
                   'prev_date', {m}.prev_date::text,
                   'prev_market_cap', round({m}.prev_cap),
                   'market_cap', round({m}.market_cap),
                   'unexplained', round((({m}.market_cap / {m}.prev_cap)
                                         / {m}.gross)::numeric, 4)::float8,
                   'total_return', round(({m}.gross - 1)::numeric, 6)::float8,
                   'prev_close_raw', {m}.prev_close_raw, 'close_raw', {m}.close_raw,
                   'prev_shares', {m}.prev_shares, 'shares', {m}.shares,
                   'prev_share_factor', {m}.prev_share_factor,
                   'share_factor', {m}.share_factor,
                   'fiscal_date', {m}.fiscal_date::text,
                   'known_from', {m}.known_from::text)"""


def check_market_cap_jump(db: Database, as_of: Optional[_dt.date] = None) -> int:
    """:func:`detect_market_cap_jump` over :func:`market_cap_jump_window`, written
    once per open condition."""
    window = market_cap_jump_window(db, as_of)
    if window is None:
        logger.info("%s check: no recent bar, nothing judged", MARKET_CAP_JUMP_CHECK)
        return 0
    return _write_flags(
        db,
        MARKET_CAP_JUMP_CHECK,
        detect_market_cap_jump(),
        window,
        what="market caps that moved with no matching return",
    )


#: What ``dq recheck`` runs for an open market_cap_jump flag: the jump on its
#: session, judged again as the inputs stand now (a repaired count, share factor or
#: split, or a corrected bar, ends it). Selects the flags that no longer hold.
MARKET_CAP_JUMP_RECHECK_SQL = f"""
    SELECT f.dq_flag_id
      FROM ops.data_quality_flag f
     WHERE f.check_name = '{MARKET_CAP_JUMP_CHECK}' AND f.resolved_at IS NULL
       AND NOT EXISTS (
            SELECT 1 FROM ({_market_cap_moves_sql(
                "ARRAY[f.security_id]::bigint[]",
                "(f.record_key->>'trade_date')::date",
                "(f.record_key->>'trade_date')::date",
            )}) m
             WHERE m.trade_date = (f.record_key->>'trade_date')::date
               AND {_market_cap_jumped("m")})
"""

#: The market cap checks, in the order ``run_all`` runs them: its last keys.
CAP_CHECKS = {MARKET_CAP_JUMP_CHECK: check_market_cap_jump}


# ---------------------------------------------------------------------------
# FINRA short interest (landing.short_interest_file; migration 0077)
# ---------------------------------------------------------------------------
#: Calendar days after a file's scheduled publication before its absence is flagged:
#: FINRA uploads it up to a week later (``short_interest.FILE_LAG_DAYS``).
SHORT_INTEREST_GRACE_DAYS = 10


def short_interest_tables_exist(db: Database) -> bool:
    """Whether the short interest archive exists (migration 0077)."""
    return bool(
        db.fetchval("SELECT to_regclass('landing.short_interest_file') IS NOT NULL")
    )


def detect_short_interest_missing() -> str:
    """A settlement date with no file, more than ``SHORT_INTEREST_GRACE_DAYS`` days
    after FINRA's schedule expects it (``warn``), one flag per date.

    Judged from the first settlement date held on: what FINRA no longer served when
    the archive began is not a miss. An empty archive is not judged: loading it is a
    step not taken (``fafnir ingest short-interest``)."""
    return f"""
        SELECT NULL::bigint AS security_id,
               'landing.short_interest_file' AS table_name,
               jsonb_build_object('settlement_date', s.settlement_date::text)
                   AS record_key,
               'warn' AS severity,
               jsonb_build_object('expected_date', s.expected_date::text) AS detail
          FROM (SELECT min(settlement_date) AS first_d
                  FROM landing.short_interest_file) h
         CROSS JOIN LATERAL mart.fn_short_interest_schedule(h.first_d, CURRENT_DATE) s
         WHERE s.expected_date + {SHORT_INTEREST_GRACE_DAYS} < CURRENT_DATE
           AND NOT EXISTS (SELECT 1 FROM landing.short_interest_file f
                            WHERE f.settlement_date = s.settlement_date)
        """


def check_short_interest_missing(db: Database) -> int:
    """:func:`detect_short_interest_missing`, written once per open condition."""
    return _write_flags(
        db,
        "short_interest_missing",
        detect_short_interest_missing(),
        what="short interest files not received",
    )


#: The short interest check with its query, for ``dq recheck``.
SHORT_INTEREST_DETECTORS = {
    "short_interest_missing": detect_short_interest_missing,
}

#: The short interest check, as ``run_all`` runs it: its last key.
SHORT_INTEREST_CHECKS = {
    "short_interest_missing": check_short_interest_missing,
}


def run_all(
    db: Database,
    exchange_code: str = "NASDAQ",
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD,
    include_fundamentals: bool = True,
    include_rates: bool = True,
    include_classification: bool = True,
    include_attributes: bool = True,
    include_factors: bool = True,
    factor_store_dir: Optional[str] = None,
    include_indicators: bool = True,
    include_regime: bool = True,
    today: Optional[_dt.date] = None,
    include_forecasts: bool = True,
    forecast_store_dir: Optional[str] = None,
    include_actions: bool = True,
    market: Optional[str] = None,
    include_market_cap: bool = True,
    market_cap_as_of: Optional[_dt.date] = None,
    include_short_interest: bool = True,
    include_tips: bool = True,
) -> dict:
    """Run every check and return a summary dict of NEW flag counts.

    A run over data whose problems are all already in the queue reports zeros --
    that is the check working, not the check finding nothing. The standing totals
    are in ops.data_quality_flag (and `fafnir status`); the per-check detected
    counts are logged.

    The price and security checks' five keys come first and never change (#102);
    the fundamentals checks' keys follow, one per check. They are 0 without
    ``include_fundamentals`` or without the statement tables (a database
    mid-migration), and then nothing runs against them.
    The Treasury rate checks' keys follow, on the same terms (``include_rates``,
    the tables of migration 0050), the classification checks' after them
    (``include_classification``, migration 0052), the attribute snapshot's after
    those (``include_attributes``, migration 0054), and the factor checks' come last
    (``include_factors``, migration 0049; ``factor_store_dir`` is the store the
    checks that read files use). The indicator checks' keys follow them
    (``include_indicators``, migration 0057, ADR 0035 §4; ``today`` is the date
    they judge on, US Eastern today by default), and the regime check's is the last
    (``include_regime``, migration 0065, ADR 0036 §5; it needs the indicator tables
    too, and judges on the same date). The forecast checks' keys come after the
    regime check's (``include_forecasts``, migration 0059, ADR 0042 §3-§4;
    ``forecast_store_dir`` is the store the checks over files read). The
    corporate-action check's key is the last (``include_actions``, #490; ``market``
    is the ticker it reads the market's move from, dorq's ``[dq] dorq_market`` by
    default, and ``""`` none). The market cap check's key follows it
    (``include_market_cap``, #515; ``market_cap_as_of`` ends its window, the latest
    bar by default). The short interest check's key is after it
    (``include_short_interest``, migration 0077), and the TIPS check's
    is the last (``include_tips``, migration 0078).
    """
    out = {
        "gaps": check_gaps(db, exchange_code),
        "outliers": check_outliers(db, outlier_threshold),
        "stale": check_freshness(db, exchange_code),
        "duplicate_identity": check_duplicate_identity(db),
        "missing_classification": check_missing_classification(db),
    }
    run = include_fundamentals and statements_exist(db)
    if include_fundamentals and not run:
        logger.info("fundamentals checks skipped: no statement tables")
    for key, check in FUNDAMENTALS_CHECKS.items():
        out[key] = check(db) if run else 0
    # The rate checks' keys come last (0050). 0 without ``include_rates`` or the
    # tables, and then nothing runs against them.
    run_rates = include_rates and rate_tables_exist(db)
    for key, check in RATE_CHECKS.items():
        out[key] = check(db) if run_rates else 0
    # The classification checks' keys come after them (0052), on the same terms.
    run_cls = include_classification and classification_tables_exist(db)
    for key, check in CLASSIFICATION_CHECKS.items():
        out[key] = check(db) if run_cls else 0
    # The attribute snapshot's key comes after them (0054), on the same terms.
    run_attr = include_attributes and attribute_snapshot_exists(db)
    for key, check in ATTRIBUTE_CHECKS.items():
        out[key] = check(db) if run_attr else 0
    # The factor checks' keys come last (0049), on the same terms.
    run_factors = include_factors and factor_tables_exist(db)
    factor = run_factor_checks(db, factor_store_dir) if run_factors else {}
    for key in FACTOR_CHECKS:
        out[key] = factor.get(key, 0)
    # The indicator checks' keys come after them (0057), on the same terms.
    run_ind = include_indicators and indicator_tables_exist(db)
    day = (today or indicator_today()) if run_ind else None
    for key, check in INDICATOR_CHECKS.items():
        out[key] = check(db, day) if run_ind else 0
    # The regime check's key comes last (0065), on the same terms.
    run_regime = include_regime and run_ind and regime_tables_exist(db)
    for key, check in REGIME_CHECKS.items():
        out[key] = check(db, day) if run_regime else 0
    # The forecast checks' keys come last (0059), on the same terms.
    run_fc = include_forecasts and forecast_tables_exist(db)
    forecast = (
        run_forecast_checks(db, forecast_store_dir, today=today) if run_fc else {}
    )
    for key in FORECAST_CHECKS:
        out[key] = forecast.get(key, 0)
    # The corporate-action check's key comes last (#490): it needs no new table.
    market_id = market_security_id(db, market) if include_actions else None
    for key, check in ACTION_CHECKS.items():
        out[key] = check(db, market_id) if include_actions else 0
    # The market cap check's key comes last (#515), judged on the latest bars, or
    # on the window ending ``market_cap_as_of``.
    for key, check in CAP_CHECKS.items():
        out[key] = check(db, market_cap_as_of) if include_market_cap else 0
    # The short interest check's key comes next (0077).
    run_si = include_short_interest and short_interest_tables_exist(db)
    for key, check in SHORT_INTEREST_CHECKS.items():
        out[key] = check(db) if run_si else 0
    # The TIPS check's key comes last (0078). 0 without ``include_tips`` or the table.
    run_tips = include_tips and tips_tables_exist(db)
    for key, check in TIPS_CHECKS.items():
        out[key] = check(db) if run_tips else 0
    return out
