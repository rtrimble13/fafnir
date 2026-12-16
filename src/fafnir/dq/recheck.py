"""Close the flags whose condition is no longer true.

A DQ flag records that something *was* wrong. Nothing in the queue records that it
has since been put right: the checks only ever add (``add_dq_flag_once`` skips a
condition already open, and never retracts one), so a flag outlives the defect it
describes. After a repair the queue is left asserting things that are not so, and
the only way to correct it has been to reconstruct the repaired set by hand and
feed it back through ``dq resolve`` as a filter.

That reconstruction is where the danger is. It is done in a different language
from the check, against a different reading of the same rule, so the filter can be
subtly wider than the repair -- and a filter that is wider than the repair closes
flags whose condition still holds. Every such filter is also single-use.

This module removes the reconstruction. For each supported check it re-evaluates
that check's *own* predicate against the flags it wrote, and reports the ones the
predicate no longer selects. Resolving those is not a judgement about whether the
data is acceptable; it is the observation that the recorded condition is absent
from the warehouse now.

What is deliberately not here
-----------------------------
``price_*`` never appears. Those flags are quarantine records for bars that were
never stored, so there is nothing to re-evaluate, and their repeats are
load-bearing -- ``count_price_quarantines`` counts them to decide when a
persistently bad bar has held a watermark long enough.

:data:`~fafnir_mcp.tools.NEVER_AUTO_RESOLVE` never appears either, and
:func:`_assert_scope_is_safe` fails the import if it ever does. Those checks are
measurements or unrepresentable values rather than conditions that clear --
`corporate_action_drift` describes data that has *already* been repaired and is
telling you the sweep cannot be trusted, and closing it silently discards that.

A check absent from :data:`RECHECKABLE` is not an oversight to be fixed by adding
it. It is absent because its predicate is a judgement about vendor data
(`dividend_exceeds_price`, `split_invalid`, `security_company_name_drift`) rather
than a function of warehouse state, and re-running it would return exactly what it
returned the first time.
"""

from __future__ import annotations

import datetime as _dt
from typing import NamedTuple, Optional, Sequence

from fafnir.db.connection import Database
from fafnir.dq.checks import (
    ATTRIBUTE_DETECTORS,
    CLASSIFICATION_DETECTORS,
    DEFAULT_OUTLIER_THRESHOLD,
    FRESHNESS_CUTOFF_CTES,
    FUNDAMENTALS_DETECTORS,
    GAP_MIN_SESSION_DENSITY,
    GAP_MIN_SESSIONS_FOR_DENSITY,
    INDICATOR_DETECTORS,
    MARKET_LATEST,
    NAV_LAGGING_ASSET_TYPES,
    NAV_PRICED_PREDICATE,
    RATE_DETECTORS,
    REGIME_DETECTORS,
    STALE_PAST_LAG_PARAMS,
    delivery_lag_ctes,
    delivery_lag_params,
    gap_awaited_sql,
    gap_exit_density,
    indicator_today,
    known_sparse_sql,
    sparse_sql,
    stale_past_lag_sql,
    stale_sessions_required,
)
from fafnir.logging_config import get_logger

logger = get_logger("dq")


class RecheckResult(NamedTuple):
    """What one check's re-evaluation found. ``kind`` is ``rekeyed`` for the flags
    a dorq release reports under another key (:func:`recheck_dorq`): their
    condition holds, and the queue has it under the new key."""

    check_name: str
    open_flags: int
    stale_flag_ids: Sequence[int]
    reason: str
    kind: str = ""

    @property
    def stale(self) -> int:
        return len(self.stale_flag_ids)


# Each entry is the NEGATION of what the named check emits, so a flag is listed
# only when re-running that check today would not write it. The reason is what
# lands in the resolution note, and it names the predicate rather than the repair
# -- the repair is whatever the operator did, and the note should say what was
# *observed*, not what is assumed to have caused it.
# The delivery lag is check_gaps' own CTEs, verbatim (#285).
_GAP_SQL = (
    "WITH "
    + delivery_lag_ctes()
    + """,
f AS (
    SELECT dq_flag_id, security_id, (record_key->>'trade_date')::date AS d
      FROM ops.data_quality_flag
     WHERE check_name = 'gap' AND resolved_at IS NULL
),
bounds AS (
    SELECT security_id, min(trade_date) AS dmin, max(trade_date) AS dmax,
           count(*) AS bars
      FROM core.daily_price
     WHERE security_id IN (SELECT DISTINCT security_id FROM f)
     GROUP BY security_id
),
cov AS (
    SELECT b.*,
           (SELECT count(*) FROM ref.trading_calendar c
             WHERE c.exchange_code = %s AND c.is_open
               AND c.trade_date BETWEEN b.dmin AND b.dmax) AS sessions
      FROM bounds b
)
SELECT f.dq_flag_id
  FROM f
  LEFT JOIN cov ON cov.security_id = f.security_id
  LEFT JOIN delivery_lag dl ON dl.security_id = f.security_id
 WHERE
       -- the bar arrived
       EXISTS (SELECT 1 FROM core.daily_price p
                WHERE p.security_id = f.security_id AND p.trade_date = f.d)
       -- or the calendar no longer calls that day a session (migration 0022 is
       -- the case that produced 69,230 of these at once)
    OR NOT EXISTS (SELECT 1 FROM ref.trading_calendar c
                    WHERE c.exchange_code = %s AND c.is_open
                      AND c.trade_date = f.d)
       -- or the security lost every bar, so it has no window to have a gap in
    OR cov.security_id IS NULL
       -- or the day now falls outside the security's own window, which is the
       -- only range check_gaps ever looks at
    OR f.d < cov.dmin OR f.d > cov.dmax
       -- or the security is no longer dense enough to be checked per session, so
       -- check_gaps would write sparse_coverage for it instead (its own
       -- predicate, the known-sparse band included)
    OR """
    + sparse_sql(
        "cov.sessions",
        "cov.bars::numeric / nullif(cov.sessions, 0)",
        known_sparse_sql("f.security_id"),
    )
    + """
       -- or the session is within the security's delivery lag: its bar is still
       -- expected, and check_gaps waits for it (#285)
    OR """
    + gap_awaited_sql("f.d")
    + """
"""
)

_DIVIDEND_SQL = """
SELECT f.dq_flag_id
  FROM ops.data_quality_flag f
 WHERE f.check_name = 'dividend_no_prior_close' AND f.resolved_at IS NULL
   AND EXISTS (SELECT 1 FROM core.daily_price p
                WHERE p.security_id = f.security_id
                  AND p.trade_date < (f.record_key->>'ex_date')::date)
"""

_OUTLIER_SQL = """
WITH f AS (
    SELECT dq_flag_id, security_id, (record_key->>'trade_date')::date AS d
      FROM ops.data_quality_flag
     WHERE check_name = 'outlier' AND resolved_at IS NULL
),
m AS (
    SELECT f.*,
           (SELECT p.close FROM core.daily_price p
             WHERE p.security_id = f.security_id AND p.trade_date = f.d) AS close,
           (SELECT p.close FROM core.daily_price p
             WHERE p.security_id = f.security_id AND p.trade_date < f.d
             ORDER BY p.trade_date DESC LIMIT 1) AS prev_close
      FROM f
)
SELECT m.dq_flag_id
  FROM m
 WHERE m.close IS NULL OR m.prev_close IS NULL OR m.prev_close <= 0
       -- the move is no longer over the threshold, because a bar on either side
       -- was corrected or backfilled
    OR abs(m.close - m.prev_close) / m.prev_close <= %s
       -- or the split that explains it has since been loaded, which is the
       -- playbook's repair for this check
    OR EXISTS (SELECT 1 FROM core.corporate_action ca
                WHERE ca.security_id = m.security_id
                  AND ca.action_type = 'split' AND ca.ex_date = m.d)
"""

# The reference dates are check_freshness's own CTEs, verbatim, so the negation
# cannot drift from the check when the threshold moves.
_STALE_SQL = (
    "WITH "
    + FRESHNESS_CUTOFF_CTES
    + ","
    + delivery_lag_ctes(MARKET_LATEST)
    + """
SELECT f.dq_flag_id
  FROM ops.data_quality_flag f
  LEFT JOIN core.security s ON s.security_id = f.security_id
  LEFT JOIN delivery_lag dl ON dl.security_id = f.security_id
 CROSS JOIN cutoff co
 CROSS JOIN LATERAL (
     SELECT max(p.trade_date) AS d FROM core.daily_price p
      WHERE p.security_id = f.security_id) lb
 CROSS JOIN LATERAL (SELECT """
    + NAV_PRICED_PREDICATE
    + """ AS nav) nv
 WHERE f.check_name = 'stale' AND f.resolved_at IS NULL
   AND (
        -- the security stopped trading, so check_freshness no longer considers it
        NOT COALESCE(s.is_actively_trading, FALSE)
        -- or nothing feeds it any more (ADR 0020): frozen, not stale
     OR s.feed_frozen_on IS NOT NULL
        -- or it has taken a bar since. The flag is keyed on the last_date it had
        -- when written, so a later bar ends THAT occurrence: a security that falls
        -- behind again is a new record_key and a new flag.
     OR COALESCE(lb.d, DATE '1900-01-01') > (f.record_key->>'last_date')::date
        -- or it is no longer far enough behind the market to be called stale: the
        -- flag was written under an earlier, one-session threshold, or it is a fund
        -- that has only now been recognised as NAV-priced
     OR COALESCE(lb.d, DATE '1900-01-01') >= CASE
            WHEN nv.nav THEN co.nav_d
            ELSE co.listed_d
        END
        -- or it is within its own delivery lag: its vendor delivers its bars that
        -- late (#285)
     OR NOT """
    + stale_past_lag_sql("COALESCE(lb.d, DATE '1900-01-01')", "nv.nav")
    + """
   )
"""
)

_SPARSE_SQL = """
WITH f AS (
    SELECT dq_flag_id, security_id
      FROM ops.data_quality_flag
     WHERE check_name = 'sparse_coverage' AND resolved_at IS NULL
),
b AS (
    SELECT f.dq_flag_id, f.security_id, min(p.trade_date) AS dmin,
           max(p.trade_date) AS dmax, count(*) AS bars
      FROM f JOIN core.daily_price p USING (security_id)
     GROUP BY f.dq_flag_id, f.security_id
)
SELECT b.dq_flag_id
  FROM b
 CROSS JOIN LATERAL (
     SELECT count(*) AS sessions FROM ref.trading_calendar c
      WHERE c.exchange_code = %s AND c.is_open
        AND c.trade_date BETWEEN b.dmin AND b.dmax) s
 -- The security trades densely enough to be checked per session again, so
 -- check_gaps no longer describes it this way. Without this the flag outlives the
 -- classification: a security that crosses back over the line keeps an open flag
 -- asserting a density it no longer has, while also accruing gap flags. An open
 -- flag makes the security known-sparse, so the line is the band's exit,
 -- GAP_SPARSE_EXIT_DENSITY, not GAP_MIN_SESSION_DENSITY.
 WHERE s.sessions < %s
    OR b.bars::numeric / nullif(s.sessions, 0) >= %s
"""

_CLASSIFICATION_SQL = """
SELECT f.dq_flag_id
  FROM ops.data_quality_flag f
 WHERE f.check_name = 'security_missing_classification' AND f.resolved_at IS NULL
   AND NOT EXISTS (SELECT 1 FROM core.security s
                      JOIN core.v_security_classification c
                        ON c.security_id = s.security_id
                    WHERE s.security_id = f.security_id
                      AND s.is_actively_trading AND s.delisted_date IS NULL
                      AND (c.sector_id IS NULL OR c.industry_id IS NULL))
"""


# The fundamentals checks whose condition is a function of the statements as they
# stand (checks.FUNDAMENTALS_DETECTORS): a flag is stale when the check's own query,
# run today, no longer selects its security and record_key at its severity. The
# security has filed since, the vendor fixed a row, a restated version balances, or
# the check was recalibrated (2026-10-28: per-period keys retire the per-version
# ones, and a condition judged at another severity is closed for the next run to
# write again at that one). The query is the check's, not a copy, so the two cannot
# drift.
def _redetect_sql(check: str) -> str:
    detect = {
        **FUNDAMENTALS_DETECTORS,
        **RATE_DETECTORS,
        **CLASSIFICATION_DETECTORS,
        **ATTRIBUTE_DETECTORS,
        **INDICATOR_DETECTORS,
        **REGIME_DETECTORS,
    }[check]
    return f"""
WITH detected AS ({detect()})
SELECT f.dq_flag_id
  FROM ops.data_quality_flag f
 WHERE f.check_name = '{check}' AND f.resolved_at IS NULL
   AND NOT EXISTS (SELECT 1 FROM detected d
                    WHERE d.security_id IS NOT DISTINCT FROM f.security_id
                      AND d.record_key = f.record_key
                      AND d.severity = f.severity)
"""


# fundamentals_coverage: the security's statements have loaded since.
_FUNDAMENTALS_COVERAGE_SQL = """
SELECT f.dq_flag_id
  FROM ops.data_quality_flag f
 WHERE f.check_name = 'fundamentals_coverage' AND f.resolved_at IS NULL
   AND (EXISTS (SELECT 1 FROM core.income_statement i
                 WHERE i.security_id = f.security_id
                   AND i.superseded_at IS NULL AND i.known_to IS NULL)
        OR NOT EXISTS (
            SELECT 1 FROM core.security s
              JOIN core.security_vendor_xref x
                ON x.security_id = s.security_id AND x.vendor = 'sharadar'
               AND x.valid_to IS NULL
              JOIN core.vendor_security v
                ON v.vendor = 'sharadar' AND v.vendor_table = 'fundamentals'
               AND v.vendor_key = x.vendor_key AND v.first_quarter IS NOT NULL
             WHERE s.security_id = f.security_id
               AND s.is_actively_trading AND s.delisted_date IS NULL))
"""


class _Rule(NamedTuple):
    sql: str
    # Which settings the SQL takes, in the order its placeholders appear. Named
    # rather than positional in the table so a reordered query cannot silently
    # bind a density where an exchange belongs.
    params: tuple[str, ...]
    reason: str


RECHECKABLE: dict[str, _Rule] = {
    "gap": _Rule(
        _GAP_SQL,
        (
            "delivery_lag",
            "exch",
            "exch",
            "min_sessions",
            "min_density",
            "exit_density",
        ),
        "a bar now exists for that session, or the calendar no longer calls it a "
        "session, or the security is no longer checked per session, or the session "
        "is within the security's delivery lag (its bar is still expected)",
    ),
    "dividend_no_prior_close": _Rule(
        _DIVIDEND_SQL,
        (),
        "a prior raw close now exists on this security, so the dividend factor can "
        "be valued",
    ),
    "outlier": _Rule(
        _OUTLIER_SQL,
        ("threshold",),
        "the close-to-close move is no longer over the threshold, or a split "
        "explaining it has since been loaded",
    ),
    "stale": _Rule(
        _STALE_SQL,
        (
            "exch",
            "exch",
            "stale_listed",
            "exch",
            "stale_nav",
            "delivery_lag_after_market",
            "nav_types",
            "stale_past_lag",
        ),
        "the security has taken a bar later than the last_date this flag records, "
        "or is no longer far enough behind the market to be stale (its vendor's "
        "delivery lag included), or is no longer actively trading, or no vendor "
        "feeds it any more (frozen, ADR 0020)",
    ),
    "sparse_coverage": _Rule(
        _SPARSE_SQL,
        ("exch", "min_sessions", "exit_density"),
        "the security now holds bars for enough of its own sessions to be checked "
        "per session again",
    ),
    "security_missing_classification": _Rule(
        _CLASSIFICATION_SQL,
        (),
        "the security now carries a sector and industry, or is no longer a listed "
        "security",
    ),
    "fundamentals_stale": _Rule(
        _redetect_sql("fundamentals_stale"),
        (),
        "the security has a later period in force than the one this flag records, "
        "or its reporting cycle allows the age, or it is no longer actively trading",
    ),
    "balance_sheet_identity": _Rule(
        _redetect_sql("balance_sheet_identity"),
        (),
        "no current version of the period fails the identity as the check judges it "
        "now (a vendor fix, or a gap it explains: NCI, minority interest before SFAS "
        "160), or it is judged at another severity (temporary equity is info), or "
        "the flag is keyed per version, which the check no longer writes",
    ),
    "cash_flow_tie": _Rule(
        _redetect_sql("cash_flow_tie"),
        (),
        "no current version of the period fails the tie, or the flag is keyed per "
        "version, which the check no longer writes",
    ),
    "cash_balance_tie": _Rule(
        _redetect_sql("cash_balance_tie"),
        (),
        "the change in cash meets the cash flow as the check judges it now (a vendor "
        "fix, the restricted-cash allowance from 2018), or the gap is one of an "
        "offsetting pair now flagged once on the balance sheet",
    ),
    "fundamentals_ttm_incomplete": _Rule(
        _redetect_sql("fundamentals_ttm_incomplete"),
        (),
        "the trailing four quarters are contiguous now, or the year is a half-yearly "
        "reporter's (Q2 and Q4 alone), which the check does not judge",
    ),
    "fundamentals_negative_impossible": _Rule(
        _redetect_sql("fundamentals_negative_impossible"),
        (),
        "the version no longer holds the negative, or it is a financial company's "
        "negative revenue, which the check now judges info (the next run writes it "
        "again at that severity)",
    ),
    "rate_gap": _Rule(
        _redetect_sql("rate_gap"),
        (),
        "the series now holds an observation in the stretch (the flag was keyed by "
        "the stretch as it was), or the stretch is judged at another severity",
    ),
    "rate_out_of_range": _Rule(
        _redetect_sql("rate_out_of_range"),
        (),
        "the observation's latest vintage is inside the band and within the daily "
        "move of the one before it: the source revised it",
    ),
    "rate_stale": _Rule(
        _redetect_sql("rate_stale"),
        (),
        "the series has an observation within the allowed sessions again",
    ),
    "classification_missing": _Rule(
        _redetect_sql("classification_missing"),
        (),
        "the security has an interval covering today, or has left the coverage "
        "universe",
    ),
    "classification_coverage_low": _Rule(
        _redetect_sql("classification_coverage_low"),
        (),
        "coverage is at the minimum again (the flag was keyed by the universe, "
        "so the next run writes a new one if it falls again)",
    ),
    "classification_unmapped": _Rule(
        _redetect_sql("classification_unmapped"),
        (),
        "a later map version maps the code, or no interval holds it any more",
    ),
    "classification_flip": _Rule(
        _redetect_sql("classification_flip"),
        (),
        "the intervals no longer change and change back there: a rebuild after "
        "further headers landed",
    ),
    "classification_stale": _Rule(
        _redetect_sql("classification_stale"),
        (),
        "a header filed within the allowed days has landed, or the security no "
        "longer trades",
    ),
    "classification_disagrees": _Rule(
        _redetect_sql("classification_disagrees"),
        (),
        "the codes agree now (a new header, or the vendor's row changed)",
    ),
    "security_cik_conflict": _Rule(
        _redetect_sql("security_cik_conflict"),
        (),
        "the master's CIK and the Sharadar row's agree now, or one of them is gone",
    ),
    "attribute_snapshot_stale": _Rule(
        _redetect_sql("attribute_snapshot_stale"),
        (),
        "the snapshot has succeeded within the allowed days",
    ),
    "fundamentals_gap": _Rule(
        _redetect_sql("fundamentals_gap"),
        (),
        "a period in force now ends within the stretch, or the security's bars no "
        "longer reach into it as the check reads them",
    ),
    "fundamentals_currency_mismatch": _Rule(
        _redetect_sql("fundamentals_currency_mismatch"),
        (),
        "no statement in force is reported in that currency now, or it is the "
        "security's trading currency",
    ),
    "fundamentals_suspicious_zero": _Rule(
        _redetect_sql("fundamentals_suspicious_zero"),
        (),
        "no item of the period in force reads zero between two neighbours that "
        "report it (a vendor fix, or a neighbour that no longer reports it)",
    ),
    "fundamentals_implausible_filing_lag": _Rule(
        _redetect_sql("fundamentals_implausible_filing_lag"),
        (),
        "the version is known long enough after its period ended now (a vendor's "
        "correction of the filing date), or it is no longer a current filed version",
    ),
    "fundamentals_ytd_suspect": _Rule(
        _redetect_sql("fundamentals_ytd_suspect"),
        (),
        "the year's four quarters in force no longer sum to more than the ratio "
        "times the year (a vendor fix), or the year has two annual periods in "
        "force, which the check does not judge",
    ),
    "fundamentals_version_chain": _Rule(
        _redetect_sql("fundamentals_version_chain"),
        (),
        "the period's current versions chain now: each known_to the next "
        "known_from, only the last open (the repair on the host)",
    ),
    "indicator_release_missed": _Rule(
        _redetect_sql("indicator_release_missed"),
        ("indicator_today",),
        "the series now holds a vintage current from the release date and before "
        "the release's next date (a late load: ALFRED dates it by its release), or "
        "the date is no longer the one expected for it (the calendar changed, or "
        "the series is not active on it)",
    ),
    "regime_run_missing": _Rule(
        _redetect_sql("regime_run_missing"),
        ("indicator_today",),
        "a daily or backfill run after the vintage has loaded (the loader closes it "
        "too), or the model has no daily run any more",
    ),
    "indicator_stale": _Rule(
        _redetect_sql("indicator_stale"),
        ("indicator_today",),
        "the series holds a later observation, or is no longer overdue by its lag "
        "rule (the rule was widened), or is no longer active",
    ),
    "indicator_out_of_range": _Rule(
        _redetect_sql("indicator_out_of_range"),
        (),
        "the series' bounds now hold the value (the registry's bounds were synced "
        "wider): the vintage itself is append-only and never changes",
    ),
    "indicator_rebased": _Rule(
        _redetect_sql("indicator_rebased"),
        (),
        "the vintage no longer restates the history by one ratio as the check "
        "judges it (a recalibration of the check, or a purge)",
    ),
    "indicator_vintage_chain": _Rule(
        _redetect_sql("indicator_vintage_chain"),
        (),
        "the vintage is no longer known before its period's end or out of order "
        "(only a purge and reload changes stored vintages)",
    ),
    "indicator_revision_outlier": _Rule(
        _redetect_sql("indicator_revision_outlier"),
        (),
        "the revision is within the series' revision history as it now stands "
        "(more revisions widened it), or its release date is now marked annual or "
        "benchmark",
    ),
    "fundamentals_coverage": _Rule(
        _FUNDAMENTALS_COVERAGE_SQL,
        (),
        "the security now has a statement in force, or is no longer an actively "
        "trading security SF1 covers",
    ),
}


def _assert_scope_is_safe() -> None:
    """Fail loudly at import if this module ever grows a check it must not touch.

    The two exclusions are not stylistic. A ``price_*`` flag describes a bar that
    was never stored, so re-evaluating it against stored data would find the
    condition "gone" for every one of them; NEVER_AUTO_RESOLVE checks are
    measurements whose value is the record itself. Either would be closed in bulk
    by a command whose whole promise is that it only closes what it verified.
    """
    from fafnir_mcp.tools import NEVER_AUTO_RESOLVE

    overlap = set(RECHECKABLE) & set(NEVER_AUTO_RESOLVE)
    if overlap:
        raise AssertionError(f"recheck must not touch NEVER_AUTO_RESOLVE: {overlap}")
    price = {c for c in RECHECKABLE if c.startswith("price_")}
    if price:
        raise AssertionError(f"recheck must not touch price_* quarantines: {price}")


_assert_scope_is_safe()


def recheck(
    db: Database,
    *,
    checks: Optional[Sequence[str]] = None,
    exchange_code: str = "NASDAQ",
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD,
    min_density: float = GAP_MIN_SESSION_DENSITY,
    min_sessions: int = GAP_MIN_SESSIONS_FOR_DENSITY,
    exit_density: Optional[float] = None,
    today: Optional[_dt.date] = None,
) -> list[RecheckResult]:
    """Re-evaluate each supported check against its own open flags.

    Returns one result per check, in a stable order, including checks with nothing
    stale -- "0 of 39,475 no longer hold" is an answer, and a caller that only sees
    the non-empty rows cannot tell it apart from a check that was skipped.

    Reads only. Closing what this finds is :func:`fafnir.db.repository.resolve_dq_flags`.
    """
    wanted = list(checks) if checks else list(RECHECKABLE)
    unknown = [c for c in wanted if c not in RECHECKABLE]
    if unknown:
        raise ValueError(
            f"not re-evaluable: {', '.join(sorted(unknown))}. "
            f"Supported: {', '.join(sorted(RECHECKABLE))}"
        )

    settings = {
        "exch": exchange_code,
        "threshold": outlier_threshold,
        "min_density": min_density,
        "min_sessions": min_sessions,
        "exit_density": gap_exit_density(min_density, exit_density),
        # Not caller settings: check_freshness takes none, so its negation must
        # not either, or a recheck could judge against a threshold the check never
        # used.
        "stale_listed": stale_sessions_required(False),
        "stale_nav": stale_sessions_required(True),
        "nav_types": list(NAV_LAGGING_ASSET_TYPES),
        # Several values each: the delivery lag's CTEs and the stale test on it
        # (#285), both check_freshness's and check_gaps' own.
        "delivery_lag": delivery_lag_params(exchange_code),
        "delivery_lag_after_market": delivery_lag_params(
            exchange_code, own_reference=False
        ),
        "stale_past_lag": STALE_PAST_LAG_PARAMS,
        # The date the dated indicator checks judge on: the check's own default,
        # US Eastern today (checks.indicator_today).
        "indicator_today": today or indicator_today(),
    }
    out: list[RecheckResult] = []
    for name in wanted:
        rule = RECHECKABLE[name]
        sql, reason = rule.sql, rule.reason
        params = tuple(
            v
            for k in rule.params
            for v in (settings[k] if isinstance(settings[k], tuple) else (settings[k],))
        )
        open_flags = int(
            db.fetchval(
                """
                SELECT count(*) FROM ops.data_quality_flag
                 WHERE check_name = %s AND resolved_at IS NULL
                """,
                (name,),
            )
            or 0
        )
        ids = [int(r["dq_flag_id"]) for r in db.fetchall(sql, params)]
        logger.info(
            "recheck %s: %d of %d open flags no longer hold", name, len(ids), open_flags
        )
        out.append(RecheckResult(name, open_flags, ids, reason))
    return out


# ---------------------------------------------------------------------------
# The statements cutover (DR-0914): the retired checks' flags dorq carries
# ---------------------------------------------------------------------------
#
# The cutover retired the thirteen SQL fundamentals checks (checks.
# RETIRED_FUNDAMENTALS_CHECKS), and their open flags are closed by recheck, not by
# a bulk resolve. A flag whose condition is gone closes by its check's own query
# (RECHECKABLE). A flag whose condition still holds closes when dorq's successor
# carries it: a dorq flag in the queue, open or accepted, on the same security and
# of a successor code that agrees with what the flag's key names. That is the rule
# `dq compare --statements` measured the overlap by (compare_statements.covers),
# so the queue keeps one record of each condition. A flag that names several items
# of its period (the zero and negative checks) is carried only when dorq carries
# every item. A flag dorq does not carry stays open, for a person to judge, and the
# note of one it does (CARRIED_BY_DORQ) tells the label export that the closure
# was no verdict.


#: In the note of a flag :func:`recheck_successors` closed: its condition still held
#: when it closed, carried by dorq's flag, so `dq export-labels` reads no verdict
#: from the closure (:func:`fafnir.dq.labels._statement_flags`).
CARRIED_BY_DORQ = "a dorq successor flag carries the condition (DR-0914)"

#: The retired checks one flag of which names several items of its period, in its
#: ``detail``: dorq carries such a flag only when it carries every item.
_ITEMIZED = {
    # {"items": [column, ...]}
    "fundamentals_suspicious_zero": lambda d: set(d.get("items") or ()),
    # {column: the negative value, ...}
    "fundamentals_negative_impossible": lambda d: set(d),
}


def _carried(name: str, rule, flag: dict, reports) -> bool:
    """Whether dorq's ``reports`` on the flag's security carry it: one covers it
    (:func:`fafnir.dq.compare_statements.covers`), and for an itemized check, the
    covering reports name every item of its detail, or one names none (the row)."""
    from fafnir.dq import compare_statements as cst

    covering = [r for r in reports if cst.covers(rule, flag, r)]
    if not covering:
        return False
    items_of = _ITEMIZED.get(name)
    if items_of is None:
        return True
    items = items_of(flag.get("detail") or {})
    if any(r.item is None for r in covering):
        return True
    return items <= {r.item for r in covering}


def recheck_successors(
    db: Database,
    *,
    checks: Optional[Sequence[str]] = None,
    exclude: Sequence[int] = (),
) -> list[RecheckResult]:
    """The open flags of the retired SQL fundamentals checks that a dorq successor
    flag carries, one result per check (:func:`_carried`). ``exclude``: flags
    another rule already closes. Reads only, like :func:`recheck`."""
    from fafnir.dq import compare_statements as cst
    from fafnir.dq.checks import RETIRED_FUNDAMENTALS_CHECKS
    from fafnir.ingest import fundamentals_map as fm

    wanted = list(checks) if checks else list(RETIRED_FUNDAMENTALS_CHECKS)
    unknown = [c for c in wanted if c not in RETIRED_FUNDAMENTALS_CHECKS]
    if unknown:
        raise ValueError(
            f"not a retired fundamentals check: {', '.join(sorted(unknown))}"
        )
    flags = db.fetchall(
        """
        SELECT dq_flag_id, check_name, security_id, table_name, record_key, detail
          FROM ops.data_quality_flag
         WHERE check_name = ANY(%s) AND resolved_at IS NULL
         ORDER BY dq_flag_id
        """,
        (wanted,),
    )
    securities = sorted(
        {int(f["security_id"]) for f in flags if f["security_id"] is not None}
    )
    carried: dict[int, list] = {}
    if securities:
        rows = db.fetchall(
            r"""
            SELECT security_id, table_name, record_key, check_name, severity, detail
              FROM ops.data_quality_flag
             WHERE check_name LIKE 'dorq\_%%' AND security_id = ANY(%s)
               AND table_name = ANY(%s)
               AND (resolved_at IS NULL OR accepted_at IS NOT NULL)
            """,
            (securities, list(fm.TABLES.values())),
        )
        for row in rows:
            report = cst.StatementReport.of(dict(row))
            if report is not None and report.security_id is not None:
                carried.setdefault(report.security_id, []).append(report)
    skip = set(exclude)
    out: list[RecheckResult] = []
    for name in wanted:
        rule = cst.SUCCESSORS[name]
        mine = [f for f in flags if f["check_name"] == name]
        ids = [
            int(f["dq_flag_id"])
            for f in mine
            if int(f["dq_flag_id"]) not in skip
            and f["security_id"] is not None
            and _carried(name, rule, f, carried.get(int(f["security_id"]), ()))
        ]
        reason = (
            f"the statements cutover retired the check: {CARRIED_BY_DORQ}, a "
            f"{'/'.join(rule.codes)} flag open or accepted"
        )
        logger.info(
            "recheck %s: %d of %d open flags carried by dorq", name, len(ids), len(mine)
        )
        out.append(RecheckResult(name, len(mine), ids, reason))
    return out


# ---------------------------------------------------------------------------
# dorq: rerun and negate (dorq plan §7.5, DR-0705)
# ---------------------------------------------------------------------------
#
# A dorq flag has no SQL predicate to negate: it is the output of a model. But the
# model is deterministic -- the same bars, context and settings give the same
# output, byte for byte -- so the negation is to run it again. dorq is re-run over
# the full history of every security with an open dorq flag, and a flag is closed
# when that run no longer emits its (check_name, security_id, record_key).
#
# Two kinds are never closed this way. The NEVER_AUTO_RESOLVE dorq checks name a
# repair that a resolve would skip (an era at the wrong scale, a split on file
# that is wrong, a version chain broken around the loader). The cross-sectional
# ones (a failed load across a cohort, a family split, a revision cohort) are
# judged across securities, and a re-run over the few with open flags cannot
# reproduce the cohort they were found in.
#
# A flag on a statement table (DR-0912) is re-run as the statements run makes it:
# the whole statements history of its securities, as of the market's latest
# session (:func:`fafnir.dq.dorq_statements.run_statements`). Every other is re-run
# on the bars. A flag is judged only by a run of its own kind, so a bars re-run
# never closes a statement flag it could not have emitted.
#
# dorq 0.18.0 reports one condition once (its DE-12), and four statement checks'
# keys changed with it (fafnir.dq.dorq.REKEYED_CHECKS). A flag an earlier dorq
# wrote may not be emitted under its own key while its condition holds, folded
# into a report under another: the re-run emits a report whose atoms
# (fafnir.dq.dorq.condition_atoms) cover the flag's. Such a flag is not stale. It
# stays open while the queue has no flag under the new key -- the statements
# ingest withholds the report, the queue holding its condition already
# (compare_statements.HeldUnderEarlierKeys) -- and once the new key's flag is
# open, it is closed as re-keyed, its note naming the release.


def dorq_recheck_excluded() -> frozenset[str]:
    """The dorq checks rerun-and-negate must never close."""
    from fafnir.dq.dorq import CROSS_SECTIONAL_CHECKS
    from fafnir_mcp.tools import NEVER_AUTO_RESOLVE

    return (
        frozenset(c for c in NEVER_AUTO_RESOLVE if c.startswith("dorq_"))
        | CROSS_SECTIONAL_CHECKS
    )


def open_dorq_checks(db: Database) -> list[str]:
    """The dorq checks with open flags that rerun-and-negate may close."""
    rows = db.fetchall(r"""
        SELECT DISTINCT check_name FROM ops.data_quality_flag
         WHERE check_name LIKE 'dorq\_%' AND resolved_at IS NULL
         ORDER BY 1
        """)
    excluded = dorq_recheck_excluded()
    return [r["check_name"] for r in rows if r["check_name"] not in excluded]


def recheck_dorq(
    db: Database,
    settings,
    *,
    checks: Optional[Sequence[str]] = None,
    exchange_code: str = "NASDAQ",
) -> list[RecheckResult]:
    """Re-run dorq over the securities with open dorq flags; list the flags it no
    longer emits. Reads only, like :func:`recheck`.

    ``settings`` is a :class:`fafnir.dq.dorq.DorqSettings`. Raises
    :class:`fafnir.dq.dorq.DorqError` when dorq cannot run, and ``ValueError`` for
    a check this may not close.
    """
    from fafnir.dq import dorq as dorq_engine
    from fafnir.dq import dorq_statements

    excluded = dorq_recheck_excluded()
    wanted = list(checks) if checks else open_dorq_checks(db)
    refused = [
        c for c in wanted if c in excluded or not c.startswith(dorq_engine.DORQ_PREFIX)
    ]
    if refused:
        raise ValueError(
            f"not re-evaluable by re-running dorq: {', '.join(sorted(refused))}. "
            "The NEVER_AUTO_RESOLVE dorq checks name a repair, and the cross-sectional "
            "ones cannot be reproduced over a subset of securities."
        )
    if not wanted:
        return []
    flags = db.fetchall(
        """
        SELECT dq_flag_id, check_name, security_id, table_name, record_key,
               detail->'dorq'->>'version' AS version,
               jsonb_build_object('detail', jsonb_build_object(
                   'version_nos', detail->'detail'->'version_nos',
                   'identities', detail->'detail'->'identities',
                   'restated', detail->'detail'->'restated')) AS detail
          FROM ops.data_quality_flag
         WHERE check_name = ANY(%s) AND resolved_at IS NULL
           AND security_id IS NOT NULL
         ORDER BY dq_flag_id
        """,
        (wanted,),
    )
    if not flags:
        return [RecheckResult(name, 0, [], "") for name in sorted(wanted)]

    def ids(kind: list[dict]) -> list[int]:
        return sorted({int(f["security_id"]) for f in kind})

    def keys(records: list[dict]) -> set[tuple]:
        return {
            (
                r["check_name"],
                int(r["security_id"]),
                dorq_engine.record_key_json(r["record_key"]),
            )
            for r in records
            if r.get("security_id") is not None
        }

    on_statements = [
        f for f in flags if dorq_statements.is_statement_flag(f["table_name"])
    ]
    on_bars = [
        f for f in flags if not dorq_statements.is_statement_flag(f["table_name"])
    ]
    run = None
    emitted: set[tuple] = set()
    if on_bars:
        run = dorq_engine.run_dorq(
            db,
            settings,
            exchange_code,
            dorq_engine.full_window(db, exchange_code),
            security_ids=ids(on_bars),
        )
        emitted |= keys(run.records)
    statements_run = None
    if on_statements:
        statements_run = dorq_statements.run_statements(
            db,
            settings,
            dorq_engine.market_latest(db, exchange_code),
            security_ids=ids(on_statements),
        )
        emitted |= keys(statements_run.records)
    version = (run or statements_run).version
    statement_flags = {f["dq_flag_id"] for f in on_statements}
    # The re-keyed checks' emitted reports by atom: what covers a flag an earlier
    # dorq keyed otherwise.
    covering: dict[tuple, set[tuple]] = {}
    if statements_run is not None:
        for r in statements_run.records:
            if (
                r.get("check_name") in dorq_engine.REKEYED_CHECKS
                and r.get("security_id") is not None
            ):
                key = dorq_engine.condition_key(r)
                for atom in dorq_engine.condition_atoms(r):
                    covering.setdefault(atom, set()).add(key)
    open_keys = {dorq_engine.condition_key(f) for f in flags}

    def covered_by(f: dict) -> set[tuple]:
        """The emitted reports whose atoms cover flag ``f``'s, if a re-keyed
        check's statement flag."""
        if f["check_name"] not in dorq_engine.REKEYED_CHECKS or (
            f["dq_flag_id"] not in statement_flags
        ):
            return set()
        found: Optional[set[tuple]] = None
        for atom in dorq_engine.condition_atoms(f):
            keys = covering.get(atom, set())
            found = set(keys) if found is None else found & keys
            if not found:
                return set()
        return found or set()

    out: list[RecheckResult] = []
    for name in sorted(wanted):
        mine = [f for f in flags if f["check_name"] == name]
        unemitted = [
            f
            for f in mine
            if (
                name,
                int(f["security_id"]),
                dorq_engine.record_key_json(f["record_key"]),
            )
            not in emitted
        ]
        stale = []
        rekeyed = []
        for f in unemitted:
            by = covered_by(f)
            if not by:
                stale.append(f)
            elif by & open_keys:
                rekeyed.append(f)
            # else: its condition holds under a key the queue does not have yet;
            # the flag stays open and holds it.
        history = (
            "statements history"
            if mine and all(f["dq_flag_id"] in statement_flags for f in mine)
            else "full history"
        )
        reason = (
            f"re-running dorq {version} over the security's {history} no longer "
            "reports it"
        )
        if run is not None and run.dropped.get(name):
            reason += (
                ", or reports it on a security no longer actively trading, which "
                "fafnir leaves out"
            )
        older = sorted(
            {f["version"] for f in stale if f["version"] and f["version"] != version}
        )
        if older:
            reason += (
                f"; written by dorq {', '.join(older)}, so a model change rather than a "
                "repair may be what cleared it"
            )
        logger.info(
            "recheck %s: %d of %d open flags no longer hold",
            name,
            len(stale),
            len(mine),
        )
        out.append(
            RecheckResult(
                name, len(mine), [int(f["dq_flag_id"]) for f in stale], reason
            )
        )
        if rekeyed:
            written_by = sorted({f["version"] for f in rekeyed if f["version"]})
            logger.info(
                "recheck %s: %d of %d open flags re-keyed by dorq %s",
                name,
                len(rekeyed),
                len(mine),
                version,
            )
            out.append(
                RecheckResult(
                    name,
                    len(mine),
                    [int(f["dq_flag_id"]) for f in rekeyed],
                    f"re-running dorq {version} still reports the condition, as one "
                    "report under another record_key, which the queue holds open: "
                    f"dorq {dorq_engine.FOLDED_KEYS_VERSION} reports one condition "
                    "once (its DE-12)"
                    + (
                        f"; written by dorq {', '.join(written_by)}"
                        if written_by
                        else ""
                    ),
                    kind="rekeyed",
                )
            )
    return out
