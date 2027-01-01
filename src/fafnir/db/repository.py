"""
Parameterized data-access functions over the fafnir schema.

Writes are key-based upserts (``ON CONFLICT ... DO UPDATE``) so every load is
idempotent. Reads return plain dicts/lists; the duk ``db`` datasource shapes
them into the DataFrame contracts the CLI expects.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, Iterable, Mapping, NamedTuple, Optional, Sequence

import psycopg

from fafnir.db.connection import Database
from fafnir.instruments import rename_changes_instrument

# ---------------------------------------------------------------------------
# Reference dimensions
# ---------------------------------------------------------------------------


def ensure_exchange(
    db: Database,
    code: str,
    name: str | None = None,
    country: str | None = None,
    timezone: str | None = None,
) -> None:
    """Create the venue's row if it is missing, and fill in any attribute it lacks.

    Never overwrites a value already held: the seed's names are the record, and a
    row created bare on first use (before its attributes were known) is completed
    the next time a caller knows them.
    """
    if not code:
        return
    db.execute(
        """
        INSERT INTO ref.exchange (exchange_code, exchange_name, country, timezone)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (exchange_code) DO UPDATE SET
            exchange_name = COALESCE(ref.exchange.exchange_name, EXCLUDED.exchange_name),
            country       = COALESCE(ref.exchange.country, EXCLUDED.country),
            timezone      = COALESCE(ref.exchange.timezone, EXCLUDED.timezone),
            updated_at    = now()
        WHERE (ref.exchange.exchange_name IS NULL AND EXCLUDED.exchange_name IS NOT NULL)
           OR (ref.exchange.country IS NULL AND EXCLUDED.country IS NOT NULL)
           OR (ref.exchange.timezone IS NULL AND EXCLUDED.timezone IS NOT NULL)
        """,
        (code, name, country, timezone),
    )


def get_or_create_sector(db: Database, name: Optional[str]) -> Optional[int]:
    if not name:
        return None
    db.execute(
        "INSERT INTO ref.sector (sector_name) VALUES (%s) ON CONFLICT (sector_name) DO NOTHING",
        (name,),
    )
    return db.fetchval(
        "SELECT sector_id FROM ref.sector WHERE sector_name = %s", (name,)
    )


def classification_names(db: Database) -> tuple[list[str], list[str]]:
    """Every sector and industry name fafnir's vocabulary holds."""
    return (
        [r["sector_name"] for r in db.fetchall("SELECT sector_name FROM ref.sector")],
        [
            r["industry_name"]
            for r in db.fetchall("SELECT industry_name FROM ref.industry")
        ],
    )


def get_or_create_industry(db: Database, name: Optional[str]) -> Optional[int]:
    if not name:
        return None
    db.execute(
        "INSERT INTO ref.industry (industry_name) VALUES (%s) "
        "ON CONFLICT (industry_name) DO NOTHING",
        (name,),
    )
    return db.fetchval(
        "SELECT industry_id FROM ref.industry WHERE industry_name = %s", (name,)
    )


# ---------------------------------------------------------------------------
# Security master
# ---------------------------------------------------------------------------


# Whether an operator's venue (0027) holds against what the vendor sent: it is set,
# and the vendor names no venue, or still the one the security left (ADR 0014).
_VENUE_OVERRIDE_HELD = (
    "(core.security.venue_override IS NOT NULL"
    " AND (EXCLUDED.exchange_code IS NULL"
    " OR EXCLUDED.exchange_code = core.security.venue_override_left))"
)

#: A CIK a person set (``fafnir security set-cik``, ops.security_cik_change, 0073):
#: the FMP security-master upsert and a cross-vendor merge's identity adoption keep
#: it rather than write the vendor's over it.
_CIK_OPERATOR_HELD = (
    "EXISTS (SELECT 1 FROM ops.security_cik_change h"
    " WHERE h.security_id = core.security.security_id)"
)


def _cik_held_sql(db: Database) -> str:
    """:data:`_CIK_OPERATOR_HELD`, or ``FALSE`` where 0073 is not applied (a deploy
    before its migrate, a test of an older schema), so the loaders write as they
    did. Only a table that exists is remembered, on the connection."""
    if getattr(db, "_cik_change_table", False):
        return _CIK_OPERATOR_HELD
    if db.fetchval("SELECT to_regclass('ops.security_cik_change') IS NOT NULL"):
        db._cik_change_table = True
        return _CIK_OPERATOR_HELD
    return "FALSE"


def upsert_security(
    db: Database,
    *,
    primary_symbol: str,
    company_name: Optional[str],
    asset_type: str = "equity",
    exchange_code: Optional[str] = None,
    sector_id: Optional[int] = None,
    industry_id: Optional[int] = None,
    currency: str = "USD",
    country: Optional[str] = None,
    is_actively_trading: bool = True,
    is_etf: bool = False,
    is_fund: bool = False,
    market_cap_usd: Optional[float] = None,
    beta: Optional[float] = None,
    ipo_date: Optional[date] = None,
    delisted_date: Optional[date] = None,
    cik: Optional[str] = None,
    isin: Optional[str] = None,
    cusip: Optional[str] = None,
    source: str = "fmp",
) -> int:
    """Insert/update a security by its (source, primary_symbol) soft key.

    The conflict arbiter is 0009's *partial* index, which covers only rows with
    ``delisted_date IS NULL``. A delisted security is therefore invisible here: a
    reused ticker inserts a new row and mints a new security_id rather than
    overwriting the dead issuer's identity and price history.

    The exchange is deliberately NOT in the key (0012). It is an attribute of the
    listing, not of the company: keying on it meant a venue transfer (NYSE ->
    NASDAQ) failed to match and inserted a second listed row for one ticker, which
    then captured the ticker's xref period and left the company's entire price
    history unreachable by symbol. A transfer now updates the security that holds
    the history, the same way a rename does.

    Returns the security_id.
    """
    row = db.fetchone(
        """
        INSERT INTO core.security
            (primary_symbol, company_name, asset_type, exchange_code, sector_id,
             industry_id, currency, country, is_actively_trading, is_etf, is_fund,
             market_cap_usd, beta, ipo_date, delisted_date, cik, isin, cusip,
             source, updated_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
        ON CONFLICT (source, primary_symbol)
            WHERE delisted_date IS NULL
        DO UPDATE SET
            company_name        = EXCLUDED.company_name,
            asset_type          = EXCLUDED.asset_type,
            -- COALESCE so a caller without the field (enrich_profiles on a profile
            -- that omits it) cannot blank the venue; otherwise this is what records
            -- a transfer onto the existing security. An operator's venue
            -- (`security venue-transfer`, 0027) holds while the vendor still names
            -- the venue the security left, or none: FMP had no code for TXSE and
            -- went on reporting ET on the NYSE, inactive, after it moved. Once the
            -- vendor names any other venue it has caught up, and the override clears.
            exchange_code       = CASE WHEN {held}
                                       THEN core.security.venue_override
                                       ELSE COALESCE(EXCLUDED.exchange_code,
                                                     core.security.exchange_code)
                                  END,
            venue_override      = CASE WHEN {held}
                                       THEN core.security.venue_override END,
            venue_override_left = CASE WHEN {held}
                                       THEN core.security.venue_override_left END,
            -- COALESCE for the same reason as the venue above, and it is the
            -- same class of bug: a caller that does not carry a classification
            -- must not blank the one already stored. Without this the nightly
            -- `ingest securities` -- which upserts the whole active universe and
            -- passed neither field -- erased sector and industry for every
            -- security it touched, every night. It emptied 75%% of the master in
            -- eight days, and read as "sector never populates" rather than as an
            -- overwrite, because the surviving rows were exactly the delisted ones
            -- the nightly load no longer touches.
            sector_id           = COALESCE(EXCLUDED.sector_id,
                                           core.security.sector_id),
            industry_id         = COALESCE(EXCLUDED.industry_id,
                                           core.security.industry_id),
            currency            = EXCLUDED.currency,
            country             = EXCLUDED.country,
            -- Held with the operator's venue: the vendor calling a moved security
            -- inactive on the venue it left is the same stale view.
            is_actively_trading = CASE WHEN {held}
                                       THEN core.security.is_actively_trading
                                       ELSE EXCLUDED.is_actively_trading
                                  END,
            is_etf              = EXCLUDED.is_etf,
            is_fund             = EXCLUDED.is_fund,
            -- COALESCE: a caller without screener fields (enrich_profiles, the
            -- bulk-list universes) must not blank out what the screener set.
            market_cap_usd      = COALESCE(EXCLUDED.market_cap_usd,
                                           core.security.market_cap_usd),
            beta                = COALESCE(EXCLUDED.beta, core.security.beta),
            ipo_date            = COALESCE(EXCLUDED.ipo_date, core.security.ipo_date),
            delisted_date       = EXCLUDED.delisted_date,
            -- Held where a person set it (security set-cik, 0073).
            cik                 = CASE WHEN {cik_held}
                                       THEN core.security.cik
                                       ELSE COALESCE(EXCLUDED.cik, core.security.cik)
                                  END,
            isin                = COALESCE(EXCLUDED.isin, core.security.isin),
            cusip               = COALESCE(EXCLUDED.cusip, core.security.cusip),
            updated_at          = now()
        RETURNING security_id
        """.format(held=_VENUE_OVERRIDE_HELD, cik_held=_cik_held_sql(db)),
        (
            primary_symbol,
            company_name,
            asset_type,
            exchange_code,
            sector_id,
            industry_id,
            currency,
            country,
            is_actively_trading,
            is_etf,
            is_fund,
            market_cap_usd,
            beta,
            ipo_date,
            delisted_date,
            cik,
            isin,
            cusip,
            source,
        ),
    )
    return int(row["security_id"])


def upsert_symbol_xref(
    db: Database,
    *,
    security_id: int,
    symbol: str,
    valid_from: date | str | None = None,
    is_primary: bool = True,
    source: str = "fmp",
) -> None:
    """Map a ticker to a security_id for a validity period.

    ``valid_from=None`` means "the period this ticker is serving now, or the next
    one if it is free". Resolved in that order:

      1. The ticker's own open period, if it has one -- this call is a re-assertion
         of the current mapping, so it updates that row. Without this branch the
         nightly `ingest securities` re-asserts every ticker at the 1900 fallback
         and opens a SECOND open period for any ticker whose open period does not
         start there -- which is every ticker `retarget_symbol` has just renamed,
         since that opens the new ticker's period at the change date. The rename
         boundary 0011 exists to record is then erased by the next security-master
         run, and the ticker resolves to a period claiming validity since 1900 for
         dates on which it did not yet exist.
      2. The day after the last period it served, if every one is closed. A reused
         ticker therefore opens a *new* period instead of hijacking the dead
         issuer's row -- which, since XREF_RESOLVE_SQL only reads open periods, is
         what keeps a delisted company's price history addressable and stops the
         new issuer from inheriting it.
      3. '1900-01-01' for a ticker seen for the first time.

    An explicit ``valid_from`` skips all of it and addresses that period directly.
    """
    db.execute(
        """
        INSERT INTO core.symbol_xref (security_id, symbol, valid_from, is_primary, source)
        VALUES (
            %s, %s,
            COALESCE(
                %s::date,
                (SELECT max(valid_from) FROM core.symbol_xref
                  WHERE symbol = %s AND valid_to IS NULL),
                (SELECT max(valid_to) + 1 FROM core.symbol_xref
                  WHERE symbol = %s AND valid_to IS NOT NULL),
                '1900-01-01'::date
            ),
            %s, %s
        )
        ON CONFLICT (symbol, valid_from) DO UPDATE SET
            security_id = EXCLUDED.security_id,
            is_primary  = EXCLUDED.is_primary
        WHERE core.symbol_xref.valid_to IS NULL
        """,
        (security_id, symbol, valid_from, symbol, symbol, is_primary, source),
    )


def mark_delisted(db: Database, *, security_id: int, delisted_date: date) -> bool:
    """Flip a listed security to delisted and close its open ticker period.

    One-way and idempotent: a row that already carries a ``delisted_date`` is
    left untouched, so re-running the loader can never rewrite a delisting or
    resurrect a dead issuer. Returns True only when this call did the delisting.
    """
    row = db.fetchone(
        """
        UPDATE core.security
           SET is_actively_trading = FALSE,
               delisted_date       = %s,
               updated_at          = now()
         WHERE security_id = %s AND delisted_date IS NULL
        RETURNING security_id
        """,
        (delisted_date, security_id),
    )
    if row is None:
        return False
    # GREATEST, not `AND valid_from <= delisted_date`. That guard skipped any period
    # starting after the delisting instead of closing it, which was unreachable while
    # every period began at '1900-01-01' -- but a renamed security's current period
    # begins on its rename date, so a delisting backdated before that rename would
    # leave the ticker OPEN on a dead issuer. The next company to list under it then
    # loses the resolution race: XREF_RESOLVE_SQL orders open periods by valid_from
    # DESC, so the dead issuer's later-starting period wins and the newcomer's bars
    # are attributed to a company that no longer exists. Clamping closes every open
    # period while still satisfying CHECK (valid_to >= valid_from).
    db.execute(
        """
        UPDATE core.symbol_xref
           SET valid_to = GREATEST(valid_from, %s::date)
         WHERE security_id = %s AND valid_to IS NULL
        """,
        (delisted_date, security_id),
    )
    return True


def sessions_apart(db: Database, a: date, b: date, exchange_code: str = "NYSE") -> int:
    """Open sessions after the earlier date, up to and including the later one.

    Counted on the venue's calendar (every US venue keeps the same holidays), or on
    weekdays where the calendar does not span the dates: outside its span, no row
    means unknown, not closed.
    """
    lo, hi = sorted((a, b))
    if lo == hi:
        return 0
    start = lo + timedelta(days=1)
    found = open_sessions(db, exchange_code, start, hi)
    if found is None or start < found[1] or hi > found[2]:
        days = (lo + timedelta(days=n) for n in range(1, (hi - lo).days + 1))
        return sum(1 for d in days if d.weekday() < 5)
    return len(found[0])


def median_volume_before(
    db: Database, security_id: int, on_or_before: date, bars: int = 20
) -> Optional[float]:
    """The median volume of the security's last ``bars`` stored bars up to a date."""
    val = db.fetchval(
        """
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY volume)
          FROM (SELECT volume FROM core.daily_price
                 WHERE security_id = %s AND trade_date <= %s AND volume IS NOT NULL
                 ORDER BY trade_date DESC LIMIT %s) recent
        """,
        (security_id, on_or_before, bars),
    )
    return float(val) if val is not None else None


def security_bar_span(
    db: Database, security_id: int
) -> tuple[Optional[date], Optional[date]]:
    """The security's first and last stored bar dates, or (None, None) with no bars.

    Two ORDER BY ... LIMIT 1 probes rather than min()/max(): each is an index scan
    per partition that stops at its first row, which is what keeps this cheap enough
    to ask once per delisting the nightly sweep considers.
    """
    row = db.fetchone(
        """
        SELECT
            (SELECT trade_date FROM core.daily_price
              WHERE security_id = %s ORDER BY trade_date ASC LIMIT 1)  AS first_bar,
            (SELECT trade_date FROM core.daily_price
              WHERE security_id = %s ORDER BY trade_date DESC LIMIT 1) AS last_bar
        """,
        (security_id, security_id),
    )
    if row is None:
        return None, None
    return row["first_bar"], row["last_bar"]


def upsert_company_profile(
    db: Database,
    *,
    security_id: int,
    description: Optional[str],
    source: str = "fmp",
) -> None:
    """Store the long-form description.

    Everything else 0003 kept here either moved to ``core.security`` (0010:
    market_cap_usd, beta -- the screener supplies both for free) or was dropped.
    Description is the one attribute that genuinely needs the per-symbol profile
    request, which is why ``--enrich`` is now optional.
    """
    db.execute(
        """
        INSERT INTO core.company_profile (security_id, description, loaded_at, source)
        VALUES (%s, %s, now(), %s)
        ON CONFLICT (security_id) DO UPDATE SET
            description = EXCLUDED.description,
            loaded_at = now()
        """,
        (security_id, description, source),
    )


# Canonical security-id resolution. The duk db datasource
# (duk/datasource/db.py::_resolve_security_id) MUST match these predicates and this
# ordering, so the loader and the read path always resolve the same ticker to the
# same id. It reads the equivalent `mart` views rather than these core relations --
# duk connects as a mart-only role (ADR 0008) -- so the relation names differ there
# and nothing else does. Change the ladder here and that copy needs the same change.
XREF_RESOLVE_SQL = (
    "SELECT security_id FROM core.symbol_xref "
    "WHERE symbol = %s AND valid_to IS NULL "
    "ORDER BY is_primary DESC, valid_from DESC LIMIT 1"
)
# Deterministic fallback: prefer the given source, then lowest id. Ordering (not a
# hard source filter) so a symbol that only exists under another source still
# resolves — and resolves identically in both code paths.
PRIMARY_RESOLVE_SQL = (
    "SELECT security_id FROM core.security WHERE primary_symbol = %s "
    "ORDER BY (source = %s) DESC, (delisted_date IS NULL) DESC, security_id ASC "
    "LIMIT 1"
)
# Last resort: a ticker whose period is CLOSED and which is nobody's current
# primary_symbol -- i.e. a name a company traded under before it was renamed. Once
# FB becomes META, "FB" is no longer open in the xref and no longer any security's
# primary_symbol, so without this a rename would make the old ticker address
# nothing at all and `duk ph FB` would answer "unknown symbol" about a company
# whose history is right there. Reached only after the two queries above fail, so
# a live owner of the ticker (reuse) and a delisted issuer still win over it.
HISTORICAL_XREF_RESOLVE_SQL = (
    "SELECT security_id FROM core.symbol_xref "
    "WHERE symbol = %s AND valid_to IS NOT NULL "
    "ORDER BY valid_to DESC, valid_from DESC LIMIT 1"
)

# Point in time (#80): the security that traded under the ticker ON a date, for a
# ticker reused across issuers (Circuit City and Chemours were both CC). A period
# contains the date when it started on or before it and has not ended before it
# (valid_to is the period's last day). A period starting 1900-01-01 is the
# "first seen" fallback of upsert_symbol_xref, whose real start is unknown, so it
# counts only from the security's first bar. Among several, the latest start wins
# -- the most specific claim on the ticker -- then the primary period, then the
# lowest id. Never a fallback to the ladder above: a caller who named a date asked
# who traded then, and "nobody" is the answer when nobody did.
AS_OF_RESOLVE_SQL = (
    "SELECT x.security_id FROM core.symbol_xref x "
    "WHERE x.symbol = %s AND x.valid_from <= %s "
    "AND (x.valid_to IS NULL OR x.valid_to >= %s) "
    "AND (x.valid_from > DATE '1900-01-01' OR EXISTS ("
    "SELECT 1 FROM core.daily_price p "
    "WHERE p.security_id = x.security_id AND p.trade_date <= %s)) "
    "ORDER BY x.valid_from DESC, x.is_primary DESC, x.security_id ASC LIMIT 1"
)


def resolve_security_id(
    db: Database,
    symbol: str,
    source: str = "fmp",
    as_of: Optional[date] = None,
) -> Optional[int]:
    """Resolve a ticker to a security_id: current xref, then primary_symbol, then a
    ticker the security used to trade under. With ``as_of``, the security that
    traded under the ticker on that date (AS_OF_RESOLVE_SQL) instead; loaders never
    pass it."""
    if as_of is not None:
        val = db.fetchval(AS_OF_RESOLVE_SQL, (symbol, as_of, as_of, as_of))
        return int(val) if val is not None else None
    val = db.fetchval(XREF_RESOLVE_SQL, (symbol,))
    if val is not None:
        return int(val)
    val = db.fetchval(PRIMARY_RESOLVE_SQL, (symbol, source))
    if val is not None:
        return int(val)
    val = db.fetchval(HISTORICAL_XREF_RESOLVE_SQL, (symbol,))
    return int(val) if val is not None else None


# ---------------------------------------------------------------------------
# Symbol changes (ticker renames)
# ---------------------------------------------------------------------------

# Outcomes of apply_symbol_change. These are the values stored in
# core.symbol_change.status (0011), plus UNKNOWN, which is deliberately *not*
# stored: the rename feed is global across every venue, so most of its rows are
# for tickers this warehouse has never tracked and recording them would grow an
# audit table of other people's renames.
CHANGE_APPLIED = "applied"
CHANGE_CONFLICT = "conflict"
CHANGE_IGNORED = "ignored"
CHANGE_DISMISSED = "dismissed"
CHANGE_UNKNOWN = "unknown"

# Statuses that need no further attempt. A conflict is NOT one of them: it is
# retried on every sweep because it usually means the rename feed lagged the
# screener, and the collision clears itself once the duplicate is resolved.
#
# `dismissed` (0018) is here because some conflicts never clear on their own -- a
# pre-launch ticker shuffle, or the same rename emitted in both directions, where
# both securities are live and neither ever gives up the ticker. The sweep would
# re-conflict those nightly forever. Membership here is what makes a dismissal
# stick: the sweep skips the row, and record_symbol_change refuses to downgrade it
# back to `conflict` on the next pass.
TERMINAL_CHANGE_STATUSES = (CHANGE_APPLIED, CHANGE_IGNORED, CHANGE_DISMISSED)


class SymbolChangeOutcome(NamedTuple):
    """What :func:`apply_symbol_change` did.

    ``folded_security_id`` is set when a duplicate security minted under the new
    ticker (by a security-master load that ran before the rename was known) was
    absorbed into the surviving one.

    ``old_company_name`` is the security's name as it stood before this rename
    overwrote it. It is the only record of the name the vendor keeps serving the
    *old* ticker under, which is what lets a later security-master load recognise
    that entry as an echo rather than a listing (:func:`renamed_away_securities`).

    ``reason`` says why a ``conflict`` was refused when it is not the usual one (the
    new ticker held by another listed security with history): a rename that would
    change what the instrument is (:func:`rename_instrument_refusal`).
    """

    status: str
    security_id: Optional[int]
    folded_security_id: Optional[int] = None
    old_company_name: Optional[str] = None
    reason: Optional[str] = None


def active_security_for_symbol(
    db: Database, symbol: str, source: str = "fmp"
) -> Optional[int]:
    """Resolve a ticker to a *currently listed* security_id, or None.

    Deliberately narrower than :func:`resolve_security_id`, which falls back to
    delisted rows so dead names stay addressable for research. A rename must never
    be applied to a delisted issuer: a ticker that reappears under a dead company's
    symbol is ticker *reuse*, and resurrecting that row is precisely what 0009
    exists to prevent.
    """
    val = db.fetchval(
        """
        SELECT x.security_id
          FROM core.symbol_xref x
          JOIN core.security s ON s.security_id = x.security_id
         WHERE x.symbol = %s AND x.valid_to IS NULL AND s.delisted_date IS NULL
         ORDER BY x.is_primary DESC, x.valid_from DESC
         LIMIT 1
        """,
        (symbol,),
    )
    if val is not None:
        return int(val)
    val = db.fetchval(
        """
        SELECT security_id FROM core.security
         WHERE primary_symbol = %s AND delisted_date IS NULL
         ORDER BY (source = %s) DESC, security_id ASC
         LIMIT 1
        """,
        (symbol, source),
    )
    return int(val) if val is not None else None


def security_has_history(db: Database, security_id: int) -> bool:
    """True if anything irreplaceable hangs off this security_id.

    "History" is the data a delete would destroy: bars, corporate actions, the
    factors derived from them, and statements (#90; the foreign key would refuse
    the delete anyway). Attributes (name, sector, market cap) do not count -- the
    next security-master load rewrites them from the source anyway.
    """
    return (
        bool(
            db.fetchval(
                """
            SELECT EXISTS (SELECT 1 FROM core.daily_price      WHERE security_id = %s)
                OR EXISTS (SELECT 1 FROM core.corporate_action WHERE security_id = %s)
                OR EXISTS (SELECT 1 FROM core.adjustment_factor WHERE security_id = %s)
            """,
                (security_id, security_id, security_id),
            )
        )
        or has_statements(db, security_id)
    )


def vendor_link_conflicts(db: Database, victim_id: int, survivor_id: int) -> list[str]:
    """Why ``victim_id``'s vendor links cannot move to ``survivor_id``, if they cannot.

    A security is one identity per vendor (core.security_vendor_xref allows one open
    link per security and vendor) and has one feeding vendor. Two securities that
    both hold an open link to the same vendor are two vendor identities, and one
    has to be closed by a person (#63) before they can become one security.
    """
    out = [
        f"both hold an open {r['vendor']} link ({r['victim_key']} and "
        f"{r['survivor_key']}): close one first"
        for r in db.fetchall(
            """
            SELECT v.vendor, v.vendor_key AS victim_key, s.vendor_key AS survivor_key
              FROM core.security_vendor_xref v
              JOIN core.security_vendor_xref s
                ON s.vendor = v.vendor AND s.security_id = %s AND s.valid_to IS NULL
             WHERE v.security_id = %s AND v.valid_to IS NULL
             ORDER BY v.vendor
            """,
            (survivor_id, victim_id),
        )
    ]
    feeds = db.fetchval(
        """
        SELECT count(DISTINCT security_id) FROM core.security_vendor_xref
         WHERE security_id IN (%s, %s) AND is_feed
        """,
        (victim_id, survivor_id),
    )
    if feeds == 2:
        out.append("both are fed by a linked vendor: one security has one feed")
    return out


def _move_vendor_links(db: Database, *, from_id: int, to_id: int) -> None:
    """Retarget every vendor link, open or closed, to the security that survives.
    :func:`vendor_link_conflicts` must have come back empty."""
    db.execute(
        "UPDATE core.security_vendor_xref SET security_id = %s WHERE security_id = %s",
        (to_id, from_id),
    )


#: Every table with a foreign key to core.security, and what deleting a security
#: does with its rows. :func:`merge_security` and :func:`fold_empty_security` delete
#: the victim row, so each of these must be emptied of it first or the delete fails
#: on the constraint; a test reads the catalog and fails on a table missing here.
#:
#: - moved / survivor wins: the rows follow the history to the survivor;
#: - dropped: the rows describe the victim row itself and are rewritten for the
#:   survivor by the load that owns them;
#: - refused: the forecast store names the security in runs that are immutable,
#:   so the merge stops for a person instead of repointing them;
#: - cascade: the constraint is ON DELETE CASCADE.
SECURITY_REFERENCES = {
    "core.daily_price": "moved, survivor wins",
    "core.corporate_action": "moved, survivor wins",
    "core.adjustment_factor": "dropped, recomputed",
    "core.symbol_change": "moved",
    "core.symbol_xref": "dropped, the caller opens the survivor's period",
    "core.company_profile": "dropped, rewritten by the security-master load",
    "core.security_vendor_xref": "moved (vendor_link_conflicts refuses a clash)",
    "core.income_statement": "moved by _move_statements",
    "core.balance_sheet": "moved by _move_statements",
    "core.cash_flow_statement": "moved by _move_statements",
    "core.security_classification_history": "moved, survivor's scheme wins",
    "core.security_attribute_snapshot": "dropped, the victim row's own history",
    "core.fund_identity": "moved, survivor's links win",
    "core.fund_holding": "moved",
    "ref.holdings_fund": "moved, survivor's entry wins",
    "ref.manual_fund": "moved, survivor's entry wins",
    "core.fund_mix": "moved",
    "forecast.pending_target": "refused",
    "forecast.asset_class_def": "refused (proxy_security_id)",
    "core.security_vendor_rejection": "cascade",
    "core.security_price_span": "cascade",
}


def forecast_references(db: Database, security_id: int) -> list[str]:
    """Why the forecast store stops a merge or fold of ``security_id``, if it does.

    A pending target is keyed by security in the register and in the run artifacts
    it mirrors (ADR 0040 §8), and an asset class built on a proxy security is a
    model's definition: repointing either would change what a stored run says. A
    person decides, with the forecast runbooks; empty means nothing stops it.
    """
    reasons = []
    pending = db.fetchval(
        "SELECT count(*) FROM forecast.pending_target WHERE security_id = %s",
        (security_id,),
    )
    if pending:
        reasons.append(
            f"security {security_id} has {pending} pending forecast target(s) "
            "(forecast.pending_target), which name it in stored runs"
        )
    codes = [
        r["code"]
        for r in db.fetchall(
            "SELECT code FROM forecast.asset_class_def WHERE proxy_security_id = %s "
            "ORDER BY code",
            (security_id,),
        )
    ]
    if codes:
        reasons.append(
            f"security {security_id} is the proxy of asset class "
            f"{', '.join(codes)} (forecast.asset_class_def)"
        )
    return reasons


def _fold_security_descriptions(db: Database, *, from_id: int, to_id: int) -> None:
    """Empty the victim of the rows that describe the security rather than its
    history, before its row is deleted.

    The classification history (ADR 0028) is one non-overlapping run of intervals
    per security and scheme, read from EDGAR by CIK: two runs cannot be interleaved
    without overlapping, so the survivor's wins for any scheme it already holds and
    the victim's moves only where the survivor has none. The attribute snapshot
    (ADR 0030) is the victim row's own change history -- its exchange, category and
    flags as recorded each night -- and is dropped like the company profile; the
    next nightly snapshot records the survivor's state.
    """
    db.execute(
        """
        DELETE FROM core.security_classification_history v
         WHERE v.security_id = %s
           AND EXISTS (SELECT 1 FROM core.security_classification_history s
                        WHERE s.security_id = %s AND s.scheme = v.scheme)
        """,
        (from_id, to_id),
    )
    db.execute(
        "UPDATE core.security_classification_history SET security_id = %s "
        "WHERE security_id = %s",
        (to_id, from_id),
    )
    db.execute(
        "DELETE FROM core.security_attribute_snapshot WHERE security_id = %s",
        (from_id,),
    )
    # Fund holdings (0076, ADR 0045): a position names the security it resolved to,
    # and a followed fund's links to the SEC are one run of intervals, so the
    # survivor's win where it has any.
    db.execute(
        "UPDATE core.fund_holding SET security_id = %s WHERE security_id = %s",
        (to_id, from_id),
    )
    # Its splits by asset class, geography and sector (0079, ADR 0047) follow too: for
    # a date both have, the newest load is current, whichever row it was for.
    db.execute(
        "UPDATE core.fund_mix SET security_id = %s WHERE security_id = %s",
        (to_id, from_id),
    )
    for table in ("core.fund_identity", "ref.holdings_fund", "ref.manual_fund"):
        db.execute(
            f"DELETE FROM {table} WHERE security_id = %s "
            f"AND EXISTS (SELECT 1 FROM {table} WHERE security_id = %s)",
            (from_id, to_id),
        )
        db.execute(
            f"UPDATE {table} SET security_id = %s WHERE security_id = %s",
            (to_id, from_id),
        )


def has_vendor_links(db: Database, security_id: int) -> bool:
    return bool(
        db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM core.security_vendor_xref "
            "WHERE security_id = %s)",
            (security_id,),
        )
    )


def fold_empty_security(db: Database, *, victim_id: int, survivor_id: int) -> bool:
    """Absorb a history-free duplicate security into the one that owns the history.

    The only thing this is for: the security-master load saw the new ticker before
    the rename feed reported it, so it minted a bare row -- no bars, no actions, no
    factors, nothing but attributes the next load rewrites. Two rows for one
    company is a data error, and the duplicate is the one with nothing in it.

    This is the *sole* place fafnir deletes a security, and it refuses unless
    :func:`security_has_history` says the row is empty. Retaining rows is about not
    losing history (survivorship bias); a stub has none to lose. Returns False --
    changing nothing -- when the guard rejects the fold.
    """
    if victim_id == survivor_id or security_has_history(db, victim_id):
        return False
    # A stub linked to a vendor identity the survivor also holds is two identities,
    # not a duplicate: leave it for a person rather than fail the load.
    if vendor_link_conflicts(db, victim_id, survivor_id):
        return False
    # Nor one the forecast store names: that is a person's call (forecast_references).
    if forecast_references(db, victim_id):
        return False
    # Soft references first (no FK, so nothing enforces this order but us).
    #
    # Drop the victim's open flags that the survivor already carries before
    # repointing the rest. Folding is the one moment two securities' flags become
    # one security's, so it is the one place a repoint can land a second open flag
    # on a condition that already has one -- which is both the inflation 0014 set
    # out to stop and, since 0016, a unique-index violation that would abort the
    # rename sweep. A redundant flag is not worth failing a load over, and the
    # survivor's row already says the same thing.
    #
    # price_* is excluded, as everywhere: a stub can carry those (a quarantined bar
    # writes a flag but no price row, so security_has_history still calls it empty)
    # and count_price_quarantines counts them to bound the watermark hold.
    db.execute(
        """
        DELETE FROM ops.data_quality_flag v
         WHERE v.security_id = %s
           AND v.resolved_at IS NULL
           AND v.check_name NOT LIKE 'price\\_%%'
           AND EXISTS (
                 SELECT 1 FROM ops.data_quality_flag s
                  WHERE s.security_id = %s
                    AND s.resolved_at IS NULL
                    AND s.check_name = v.check_name
                    AND s.record_key IS NOT DISTINCT FROM v.record_key
           )
        """,
        (victim_id, survivor_id),
    )
    db.execute(
        "UPDATE ops.data_quality_flag SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )
    db.execute("DELETE FROM ops.load_watermark WHERE security_id = %s", (victim_id,))
    # Then the real FKs.
    db.execute(
        "UPDATE core.symbol_change SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )
    _move_vendor_links(db, from_id=victim_id, to_id=survivor_id)
    _fold_security_descriptions(db, from_id=victim_id, to_id=survivor_id)
    db.execute("DELETE FROM core.symbol_xref WHERE security_id = %s", (victim_id,))
    db.execute("DELETE FROM core.company_profile WHERE security_id = %s", (victim_id,))
    db.execute("DELETE FROM core.security WHERE security_id = %s", (victim_id,))
    return True


class DuplicateRow(NamedTuple):
    """One ``core.security`` row competing for a ticker, and what hangs off it."""

    security_id: int
    first_seen_at: Optional[date]
    delisted_date: Optional[date]
    has_bars: bool
    has_actions: bool
    has_factors: bool
    company_name: Optional[str] = None

    @property
    def has_history(self) -> bool:
        """Mirrors :func:`security_has_history` -- what a delete would destroy."""
        return self.has_bars or self.has_actions or self.has_factors


class DuplicateGroup(NamedTuple):
    """Every ``core.security`` row holding one ticker.

    ``survivor_id`` is the row that owns the price history, and is None when the
    group cannot be resolved automatically -- see ``blocker``.
    """

    symbol: str
    rows: Sequence[DuplicateRow]
    survivor_id: Optional[int]
    blocker: Optional[str]

    @property
    def victims(self) -> list[DuplicateRow]:
        if self.survivor_id is None:
            return []
        return [r for r in self.rows if r.security_id != self.survivor_id]


def duplicate_symbol_groups(
    db: Database, *, symbol: Optional[str] = None, limit: int = 0
) -> list[DuplicateGroup]:
    """Tickers held by more than one ``core.security`` row, with a survivor chosen.

    The survivor is the row that holds the bars, and that is the whole rule. It is
    deliberately not "the oldest" or "the one with a CUSIP": bars are the thing a
    delete would destroy and attributes are rewritten by the next master load, so
    the row with history is the only defensible one to keep.

    A group is refused -- ``survivor_id`` None, ``blocker`` set -- when the rows
    name more than one company, or when that rule does not pick exactly one row:

    * the rows carry different company names. Same name and most rows empty is the
      re-mint this repairs; differing names is genuine ticker reuse, where two rows
      is *correct* (0009), or a rebrand. The bars rule cannot tell those apart --
      both look like one delisted row with the history and a newer empty one -- so
      the name is checked first and disagreement is always a refusal;
    * no row has bars, so there is no history to preserve and nothing to prefer;
    * more than one row has bars, which is either genuine ticker reuse (0009 says
      two rows is *correct* there) or a rename the sweep missed. Both need
      `security merge-rename` and a human reading the OHLC comparison.

    Set-based on purpose: the per-row ``EXISTS`` form of this question times out
    over 18,000 rows.
    """
    params: list[Any] = []
    # Grouped over FMP-fed securities only (ADR 0015). An operator-minted security
    # shares its ticker with the issuer it was split off by design, and a security
    # another vendor minted may share it with an unrelated issuer: neither is a
    # duplicate FMP minted.
    symbol_clause = f"WHERE s.{FMP_MINTED_SECURITY}"
    if symbol:
        symbol_clause += " AND s.primary_symbol = %s"
        params.append(symbol.upper())
    limit_clause = f"LIMIT {int(limit)}" if limit else ""

    rows = db.fetchall(
        f"""
        WITH dup AS (
            SELECT primary_symbol
              FROM core.security s
              {symbol_clause}
             GROUP BY primary_symbol
            HAVING count(*) > 1
             ORDER BY primary_symbol
             {limit_clause}
        ),
        r AS (
            SELECT s.security_id, s.primary_symbol, s.first_seen_at::date AS seen,
                   s.delisted_date, s.company_name
              FROM core.security s JOIN dup USING (primary_symbol)
             WHERE s.{FMP_MINTED_SECURITY}
        )
        SELECT r.security_id, r.primary_symbol, r.seen, r.delisted_date,
               r.company_name,
               (p.security_id IS NOT NULL) AS has_bars,
               (a.security_id IS NOT NULL) AS has_actions,
               (f.security_id IS NOT NULL) AS has_factors
          FROM r
          LEFT JOIN (SELECT DISTINCT security_id FROM core.daily_price
                      WHERE security_id IN (SELECT security_id FROM r)) p
                 ON p.security_id = r.security_id
          LEFT JOIN (SELECT DISTINCT security_id FROM core.corporate_action
                      WHERE security_id IN (SELECT security_id FROM r)) a
                 ON a.security_id = r.security_id
          LEFT JOIN (SELECT DISTINCT security_id FROM core.adjustment_factor
                      WHERE security_id IN (SELECT security_id FROM r)) f
                 ON f.security_id = r.security_id
         ORDER BY r.primary_symbol, r.security_id
        """,
        params,
    )

    grouped: dict[str, list[DuplicateRow]] = {}
    for row in rows:
        grouped.setdefault(row["primary_symbol"], []).append(
            DuplicateRow(
                security_id=int(row["security_id"]),
                first_seen_at=row["seen"],
                delisted_date=row["delisted_date"],
                has_bars=bool(row["has_bars"]),
                has_actions=bool(row["has_actions"]),
                has_factors=bool(row["has_factors"]),
                company_name=row["company_name"],
            )
        )

    out: list[DuplicateGroup] = []
    for sym, members in grouped.items():
        holders = [r for r in members if r.has_bars]
        # Names first, because a name disagreement outranks the bars rule. The bars
        # rule cannot tell a re-mint from genuine ticker reuse: both look like one
        # delisted row holding the history and a newer row holding none, and folding
        # the second case would delete a legitimately new issuer into a dead
        # company's identity -- exactly what 0009 mints a separate row to prevent.
        # `security_duplicate_identity` already reports distinct_company_names for
        # this reason, and the playbook reads it the same way: same name is a
        # repair, differing names are two companies and are nobody's to fold.
        names = {r.company_name.strip().casefold() for r in members if r.company_name}
        if len(names) > 1:
            out.append(
                DuplicateGroup(
                    sym,
                    members,
                    None,
                    f"{len(names)} distinct company names -- ticker reuse (two rows "
                    "is correct) or a rebrand; neither is this command's to fold",
                )
            )
        elif len(holders) == 1:
            out.append(DuplicateGroup(sym, members, holders[0].security_id, None))
        elif not holders:
            out.append(
                DuplicateGroup(
                    sym,
                    members,
                    None,
                    f"no row holds bars ({len(members)} rows) -- nothing to keep",
                )
            )
        else:
            out.append(
                DuplicateGroup(
                    sym,
                    members,
                    None,
                    f"{len(holders)} rows hold bars -- ticker reuse or a missed "
                    "rename; use `security merge-rename` after reading the OHLC "
                    "comparison",
                )
            )
    return out


def reopen_symbol_period(db: Database, *, security_id: int, symbol: str) -> bool:
    """Re-open the survivor's xref period after its usurpers are gone.

    Each mint closed the previous period (0012), so once the shells are deleted the
    survivor is left holding a *closed* period and the ticker resolves only as a
    former symbol -- `resolve_symbol` looks for `valid_to IS NULL` first. For a
    security that never stopped trading that is still the wrong answer, just a
    quieter one than before.

    Only re-opens when nothing else holds the ticker open and the security is not
    delisted; a delisted row keeps its closed period, which is what it means.
    """
    return bool(
        db.execute(
            """
            UPDATE core.symbol_xref x
               SET valid_to = NULL
             WHERE x.security_id = %s AND x.symbol = %s
               AND x.valid_to = (SELECT max(valid_to) FROM core.symbol_xref
                                  WHERE symbol = %s AND security_id = %s)
               AND NOT EXISTS (SELECT 1 FROM core.symbol_xref o
                                WHERE o.symbol = %s AND o.valid_to IS NULL)
               AND EXISTS (SELECT 1 FROM core.security s
                            WHERE s.security_id = %s AND s.delisted_date IS NULL)
            """,
            (security_id, symbol, symbol, security_id, symbol, security_id),
        )
    )


# ---------------------------------------------------------------------------
# Reversing a delisting that was a venue transfer (ADR 0014)
# ---------------------------------------------------------------------------


def open_ticker_holders(db: Database, symbol: str) -> list[int]:
    """Every security holding an open ``core.symbol_xref`` period on the ticker."""
    return [
        int(r["security_id"])
        for r in db.fetchall(
            """
            SELECT DISTINCT security_id FROM core.symbol_xref
             WHERE symbol = %s AND valid_to IS NULL ORDER BY 1
            """,
            (symbol,),
        )
    ]


def periods_closed_by_delisting(
    db: Database, *, security_id: int, delisted_date: date
) -> list[dict]:
    """The ticker periods :func:`mark_delisted` closed on this security.

    It closes every open period at ``GREATEST(valid_from, delisted_date)``, so a
    period ending there is one of them -- provided no period of the ticker starts
    on or after that end, which is what a later issuer re-listing the ticker (or
    this row taking it again) would leave.

    Not "the ticker's latest ``valid_from``" (#390): FMP's rows start their period at
    1900-01-01, so an older issuer's period on the same ticker -- a Sharadar-minted
    row ended years before -- starts later and would hide the period it closed.
    """
    return db.fetchall(
        """
        SELECT x.symbol, x.valid_from, x.valid_to
          FROM core.symbol_xref x
         WHERE x.security_id = %s
           AND x.valid_to = GREATEST(x.valid_from, %s::date)
           AND NOT EXISTS (SELECT 1 FROM core.symbol_xref y
                            WHERE y.symbol = x.symbol
                              AND y.valid_from >= x.valid_to
                              AND (y.security_id, y.valid_from)
                                  <> (x.security_id, x.valid_from))
         ORDER BY x.symbol, x.valid_from
        """,
        (security_id, delisted_date),
    )


class VenueTransferRefused(Exception):
    """The security changed between a venue transfer's plan and its write."""


def reverse_delisting(
    db: Database,
    *,
    security_id: int,
    delisted_date: date,
    periods: Sequence[dict],
    symbol: Optional[str] = None,
) -> None:
    """Undo :func:`mark_delisted` for a security that never stopped trading.

    The security is listed again, and the ticker periods the delisting closed
    (``periods``, from :func:`periods_closed_by_delisting`) are re-opened rather
    than a new one inserted: the ticker never changed hands. ``symbol`` lists it on
    another ticker in the same statement, for a relist under a rename: its old
    ticker may be another listed row's by now, and the listed rows of a source hold
    a ticker once (0009's index). Raises :class:`VenueTransferRefused` when the row
    or a period is not as planned; the caller's transaction then rolls back
    whatever was written.
    """
    row = db.fetchone(
        """
        UPDATE core.security
           SET is_actively_trading = TRUE, delisted_date = NULL,
               primary_symbol = COALESCE(%s, primary_symbol), updated_at = now()
         WHERE security_id = %s AND delisted_date = %s
        RETURNING security_id
        """,
        (symbol, security_id, delisted_date),
    )
    if row is None:
        raise VenueTransferRefused(
            f"security {security_id} is no longer delisted on {delisted_date}"
        )
    for p in periods:
        reopened = db.execute(
            """
            UPDATE core.symbol_xref x SET valid_to = NULL
             WHERE x.security_id = %s AND x.symbol = %s AND x.valid_from = %s
               AND x.valid_to = %s
               AND NOT EXISTS (SELECT 1 FROM core.symbol_xref o
                                WHERE o.symbol = x.symbol AND o.valid_to IS NULL)
            """,
            (security_id, p["symbol"], p["valid_from"], p["valid_to"]),
        )
        if reopened != 1:
            raise VenueTransferRefused(
                f"the {p['symbol']} period from {p['valid_from']} could not be "
                "re-opened: another security holds the ticker open"
            )


def record_venue_override(
    db: Database, *, security_id: int, venue: str, left: Optional[str]
) -> None:
    """Record the operator's venue, which the nightly upsert keeps (0027).

    The security is also marked actively trading: the vendor calling a moved
    security inactive on the venue it left is the stale view the override holds out
    against. ``left`` is that venue; once the vendor reports any other, the upsert
    clears the override. The venue's ``ref.exchange`` row must exist.
    """
    db.execute(
        """
        UPDATE core.security
           SET exchange_code = %s, venue_override = %s, venue_override_left = %s,
               is_actively_trading = TRUE, updated_at = now()
         WHERE security_id = %s
        """,
        (venue, venue, left, security_id),
    )


def clear_venue_override(db: Database, security_id: int) -> None:
    db.execute(
        """
        UPDATE core.security SET venue_override = NULL, venue_override_left = NULL
         WHERE security_id = %s AND venue_override IS NOT NULL
        """,
        (security_id,),
    )


# ---------------------------------------------------------------------------
# A fed security held inactive: `security relist` (#125)
# ---------------------------------------------------------------------------


def inactive_fed_securities(db: Database, vendor: str) -> list[dict]:
    """Every security held inactive although an open link to ``vendor`` feeds it,
    with that link's key. Operator-minted rows (`security split-history`) are never
    fed, so none is here."""
    return db.fetchall(
        """
        SELECT s.security_id, s.primary_symbol, s.exchange_code, s.delisted_date,
               x.vendor_key, x.valid_from AS link_from
          FROM core.security_vendor_xref x
          JOIN core.security s ON s.security_id = x.security_id
         WHERE x.vendor = %s AND x.is_feed AND x.valid_to IS NULL
           AND NOT s.is_actively_trading
         ORDER BY s.security_id
        """,
        (vendor,),
    )


def feeding_link(db: Database, security_id: int) -> Optional[dict]:
    """The security's open feeding link (one at most, ADR 0015), or None."""
    return db.fetchone(
        """
        SELECT vendor, vendor_key, valid_from FROM core.security_vendor_xref
         WHERE security_id = %s AND is_feed AND valid_to IS NULL
        """,
        (security_id,),
    )


def vendor_master_row(
    db: Database, vendor: str, vendor_key: str, tables: Sequence[str]
) -> Optional[dict]:
    """The vendor's master row for a key, from its priced ``tables``."""
    return db.fetchone(
        """
        SELECT vendor_key, vendor_table, ticker, name, exchange, is_delisted,
               first_price_date, last_price_date, cik, related_tickers
          FROM core.vendor_security
         WHERE vendor = %s AND vendor_key = %s AND vendor_table = ANY(%s)
         ORDER BY vendor_table
         LIMIT 1
        """,
        (vendor, vendor_key, list(tables)),
    )


def vendor_newest_price_date(
    db: Database, vendor: str, tables: Sequence[str]
) -> Optional[date]:
    """The newest price date the vendor's master names: its latest session."""
    return db.fetchval(
        """
        SELECT max(last_price_date) FROM core.vendor_security
         WHERE vendor = %s AND vendor_table = ANY(%s)
        """,
        (vendor, list(tables)),
    )


def vendor_events_for_keys(
    db: Database, vendor: str, actions: Sequence[str], keys: Sequence[str]
) -> list[dict]:
    """Every ``actions`` event of these keys, whatever its date, oldest first per
    key. :func:`vendor_events_since` is the nightly window; a rename the window
    never saw is found here."""
    return db.fetchall(
        """
        SELECT vendor_key, event_date, action, ticker, contra_ticker, contra_name
          FROM core.vendor_security_event
         WHERE vendor = %s AND action = ANY(%s) AND vendor_key = ANY(%s)
         ORDER BY vendor_key, event_date, action
        """,
        (vendor, list(actions), list(keys)),
    )


def last_traded_bar(db: Database, security_id: int, since: date) -> Optional[date]:
    """The security's latest bar on or after ``since`` that traded (volume > 0).

    A bar is not evidence of trading by itself: Sharadar keeps printing a flat,
    zero-volume row for a halted or wound-down listing it has not marked delisted
    (MAGH's every row after its 2026-08-12 delisting). ``since`` bounds the scan.
    """
    return db.fetchval(
        """
        SELECT max(trade_date) FROM core.daily_price
         WHERE security_id = %s AND trade_date >= %s AND volume > 0
        """,
        (security_id, since),
    )


def holds_earlier_issuer(
    *, first_bar: Optional[date], delisted_date: Optional[date], link_from: date
) -> bool:
    """True when a row's delisting and first bars both predate its vendor link.

    That is a reused ticker on one row: an earlier issuer's bars and its delisting,
    then the vendor's issuer from the link's start. Relisting it would revive the
    earlier issuer's row as the new one; `security split-history` separates them.
    A delisting with no bars before the link is not one: the earlier issuer left
    only its stamp (RVI holds Robinhood Ventures Fund I's bars from 2026 under
    Retail Value's 2022 delisting, from FMP's delisted feed), and that relists.
    """
    return (
        delisted_date is not None
        and first_bar is not None
        and delisted_date < link_from
        and first_bar < link_from
    )


def listed_on_ticker(
    db: Database, *, symbol: str, source: str, exclude: Sequence[int] = ()
) -> Optional[int]:
    """Another listed row of ``source`` on ``symbol``: the one 0009's index lets
    no second listed row of that source share the ticker with."""
    val = db.fetchval(
        """
        SELECT security_id FROM core.security
         WHERE source = %s AND primary_symbol = %s AND delisted_date IS NULL
           AND NOT (security_id = ANY(%s))
         ORDER BY security_id LIMIT 1
        """,
        (source, symbol, [int(i) for i in exclude]),
    )
    return int(val) if val is not None else None


def mark_trading(db: Database, security_id: int) -> bool:
    """List an inactive security that carries no delisting as trading again.
    Returns False when it was already trading or is stamped delisted (that is
    :func:`reverse_delisting`'s to undo)."""
    row = db.fetchone(
        """
        UPDATE core.security SET is_actively_trading = TRUE, updated_at = now()
         WHERE security_id = %s AND NOT is_actively_trading AND delisted_date IS NULL
        RETURNING security_id
        """,
        (security_id,),
    )
    return row is not None


def adopt_identity(
    db: Database,
    security_id: int,
    *,
    company_name: Optional[str],
    cusip: Optional[str],
    isin: Optional[str],
    cik: Optional[str],
) -> Optional[dict]:
    """Take another row's current name and instrument identifiers: the
    cross-vendor merge's survivor adopting its victim's, which describe the
    instrument as it trades today (a reverse split or redomicile issues a new
    CUSIP). The CIK too: the merge's guard lets one differ only where the vendor's
    master gives the fed key the victim's, a new registrant the vendor carries as
    one security. A CIK a person set (``security set-cik``) is kept. Returns the row
    as it was."""
    before = db.fetchone(
        "SELECT company_name, cusip, isin, cik FROM core.security "
        "WHERE security_id = %s",
        (security_id,),
    )
    db.execute(
        """
        UPDATE core.security
           SET company_name = COALESCE(%s, company_name),
               cusip = COALESCE(%s, cusip),
               isin = COALESCE(%s, isin),
               cik = CASE WHEN {cik_held} THEN cik ELSE COALESCE(%s, cik) END,
               updated_at = now()
         WHERE security_id = %s
        """.format(cik_held=_cik_held_sql(db)),
        (company_name, cusip, isin, cik, security_id),
    )
    return before


def end_periods_before_rename(
    db: Database,
    *,
    security_id: int,
    symbol: str,
    delisted_date: date,
    change_date: date,
) -> int:
    """End the ``symbol`` periods a stamped delisting closed at the day before a
    rename, where the rename came first.

    FMP's delisted feed reported many renames as delistings, so the old ticker's
    period was closed at that date by :func:`mark_delisted`. Relisting under the new
    ticker opens its period at the change date (:func:`retarget_symbol`); the old
    one ends the day before, as a rename applied in time would have left it. A
    delisting earlier than the rename keeps its earlier end. Returns the periods
    changed.
    """
    return db.execute(
        """
        UPDATE core.symbol_xref
           SET valid_to = GREATEST(valid_from, %s::date - 1)
         WHERE security_id = %s AND symbol = %s
           AND valid_to = GREATEST(valid_from, %s::date)
           AND valid_to > GREATEST(valid_from, %s::date - 1)
        """,
        (change_date, security_id, symbol, delisted_date, change_date),
    )


# ---------------------------------------------------------------------------
# Merging two securities that are one company
# ---------------------------------------------------------------------------
#
# fold_empty_security above is the automatic path and it handles the case the
# loader can reason about: a duplicate with nothing in it. Everything below is the
# manual path for the case it deliberately refuses -- both rows carry bars.
#
# That case is not hypothetical. It is what a security-master load produces when it
# runs BEFORE the rename sweep: the new ticker is minted as a fresh security, the
# price loader fills it (the vendor serves a renamed ticker's full continuous
# history, so the duplicate arrives with bars predating the rename), and from then
# on every sweep reports `conflict`. Six such duplicates were created on one day in
# 2026-08 by initial_backfill.sh, which had no rename step at all.
#
# Merging is destructive and irreversible, so the guards are the design. Identity
# has to be established from the vendor's own identifiers rather than inferred from
# a ticker, and the overlapping bars have to actually agree before one side is
# discarded.

# OHLC fields compared across the overlap. Volume is reported but does not block:
# a vendor restating volume across a rename is common and costs no price accuracy,
# while a restated *price* means the two rows disagree about what happened.
_MERGE_PRICE_FIELDS = ("open", "high", "low", "close")

# Identifiers that establish two rows are the same instrument. CIK identifies the
# SEC *registrant* and survives a rename, so it is necessary but not sufficient --
# a company's warrant and its common stock share a CIK. CUSIP and ISIN identify the
# instrument, which is the grain a merge operates on.
_MERGE_IDENTITY_FIELDS = ("cusip", "isin", "cik")


class MergeRefused(RuntimeError):
    """A merge failed a guard. Carries the plan so the caller can show the evidence."""

    def __init__(self, message: str, plan: "MergePlan") -> None:
        super().__init__(message)
        self.plan = plan


class MergePlan(NamedTuple):
    """What a merge would do, and every reason it should not happen.

    Produced by :func:`compare_securities`, which writes nothing. The same object
    backs `--dry-run` and the guard inside :func:`merge_security`, so the preview an
    operator approves is the check that runs.
    """

    survivor_id: int
    victim_id: int
    survivor_symbol: str
    victim_symbol: str
    # (field, survivor_value, victim_value) where both sides are known and differ.
    identity_mismatches: list[tuple[str, Any, Any]]
    survivor_bars: int
    victim_bars: int
    shared_days: int
    victim_only_bars: int
    disagreeing_days: int
    disagreement_sample: list[dict]
    volume_only_disagreements: int
    victim_actions: int
    colliding_actions: int
    victim_flags: int
    victim_name: Optional[str] = None
    # The applied renames, as (old, new), that moved the survivor off the ticker the
    # victim holds: the victim is the vendor's lingering entry for that old ticker,
    # re-minted. The merge records its name on each (:func:`record_rename_echo`).
    echo_of: tuple[tuple[str, str], ...] = ()

    @property
    def blockers(self) -> list[str]:
        """Why this merge must not proceed unforced, in the order worth reading."""
        out: list[str] = []
        for field, survivor, victim in self.identity_mismatches:
            out.append(
                f"{field} differs: survivor {survivor!r} vs victim {victim!r} -- "
                f"these are not the same instrument"
            )
        if self.disagreeing_days:
            out.append(
                f"{self.disagreeing_days} of {self.shared_days} overlapping days "
                f"disagree on OHLC -- the two rows do not tell the same story about "
                f"those sessions"
            )
        return out


def compare_securities(db: Database, *, survivor_id: int, victim_id: int) -> MergePlan:
    """Everything a merge decision needs, without touching a row.

    Split out from :func:`merge_security` so the evidence can be shown before any
    of it is acted on -- a merge deletes a security_id, and an operator approving
    that should be reading the same comparison the guard reads.
    """
    if survivor_id == victim_id:
        raise ValueError("survivor and victim are the same security")

    rows = {
        int(r["security_id"]): r
        for r in db.fetchall(
            """
            SELECT security_id, primary_symbol, company_name, cusip, isin, cik
              FROM core.security WHERE security_id = ANY(%s)
            """,
            ([survivor_id, victim_id],),
        )
    }
    for sid in (survivor_id, victim_id):
        if sid not in rows:
            raise ValueError(f"no such security: {sid}")
    survivor, victim = rows[survivor_id], rows[victim_id]

    # A victim on a ticker the survivor was renamed away from is a rename echo that
    # got minted. Found here rather than in the merge so --dry-run shows it.
    echo_of: tuple[tuple[str, str], ...] = ()
    if victim["primary_symbol"] != survivor["primary_symbol"]:
        echo_of = tuple(
            (r["old_symbol"], r["new_symbol"])
            for r in db.fetchall(
                """
                SELECT old_symbol, new_symbol FROM core.symbol_change
                 WHERE security_id = %s AND old_symbol = %s AND status = %s
                 ORDER BY change_date, symbol_change_id
                """,
                (survivor_id, victim["primary_symbol"], CHANGE_APPLIED),
            )
        )

    # A NULL on either side is missing data, not evidence of difference: FMP leaves
    # cik empty on most ETFs, and refusing on that would block the very merges this
    # exists for. Only a populated disagreement is a mismatch.
    mismatches = [
        (field, survivor[field], victim[field])
        for field in _MERGE_IDENTITY_FIELDS
        if survivor[field] is not None
        and victim[field] is not None
        and str(survivor[field]).strip() != str(victim[field]).strip()
    ]

    counts = db.fetchone(
        """
        SELECT (SELECT count(*) FROM core.daily_price
                 WHERE security_id = %s)          AS survivor_bars,
               (SELECT count(*) FROM core.daily_price
                 WHERE security_id = %s)          AS victim_bars,
               (SELECT count(*) FROM core.corporate_action
                 WHERE security_id = %s)          AS victim_actions,
               (SELECT count(*) FROM ops.data_quality_flag
                 WHERE security_id = %s)          AS victim_flags,
               (SELECT count(*) FROM core.corporate_action v
                 WHERE v.security_id = %s
                   AND EXISTS (SELECT 1 FROM core.corporate_action s
                                WHERE s.security_id = %s
                                  AND s.action_type = v.action_type
                                  AND s.ex_date = v.ex_date)) AS colliding_actions
        """,
        (survivor_id, victim_id, victim_id, victim_id, victim_id, survivor_id),
    )

    price_differs = " OR ".join(
        f"s.{f} IS DISTINCT FROM v.{f}" for f in _MERGE_PRICE_FIELDS
    )
    overlap = db.fetchone(
        f"""
        SELECT count(*)                                            AS shared_days,
               count(*) FILTER (WHERE {price_differs})             AS disagreeing_days,
               count(*) FILTER (WHERE NOT ({price_differs})
                                  AND s.volume IS DISTINCT FROM v.volume)
                                                                   AS volume_only
          FROM core.daily_price s
          JOIN core.daily_price v ON v.trade_date = s.trade_date
         WHERE s.security_id = %s AND v.security_id = %s
        """,
        (survivor_id, victim_id),
    )

    sample = db.fetchall(
        f"""
        SELECT s.trade_date,
               s.open AS survivor_open, v.open AS victim_open,
               s.high AS survivor_high, v.high AS victim_high,
               s.low  AS survivor_low,  v.low  AS victim_low,
               s.close AS survivor_close, v.close AS victim_close
          FROM core.daily_price s
          JOIN core.daily_price v ON v.trade_date = s.trade_date
         WHERE s.security_id = %s AND v.security_id = %s AND ({price_differs})
         ORDER BY s.trade_date
         LIMIT 10
        """,
        (survivor_id, victim_id),
    )

    shared = int(overlap["shared_days"])
    return MergePlan(
        survivor_id=survivor_id,
        victim_id=victim_id,
        survivor_symbol=survivor["primary_symbol"],
        victim_symbol=victim["primary_symbol"],
        identity_mismatches=mismatches,
        survivor_bars=int(counts["survivor_bars"]),
        victim_bars=int(counts["victim_bars"]),
        shared_days=shared,
        victim_only_bars=int(counts["victim_bars"]) - shared,
        disagreeing_days=int(overlap["disagreeing_days"]),
        disagreement_sample=sample,
        volume_only_disagreements=int(overlap["volume_only"]),
        victim_actions=int(counts["victim_actions"]),
        colliding_actions=int(counts["colliding_actions"]),
        victim_flags=int(counts["victim_flags"]),
        victim_name=victim["company_name"],
        echo_of=echo_of,
    )


#: The ``ops.ingestion_run`` endpoint (source ``operator``) of the record a merge
#: that moves bars leaves (:func:`record_bars_merged`).
MERGE_BARS_ENDPOINT = "security-merge-bars"


def record_bars_merged(
    db: Database,
    *,
    survivor_id: int,
    victim_id: int,
    bars: int,
    first_date: Optional[date],
) -> int:
    """Record that a merge moved ``bars`` of ``victim_id``'s bars, from
    ``first_date``, onto ``survivor_id``: an ``ops.ingestion_run`` row (source
    ``operator``, endpoint :data:`MERGE_BARS_ENDPOINT`), written in the merge's own
    transaction, so it stands or falls with it.

    The moved bars keep their ``loaded_at`` and ``ingestion_run_id``, which say when
    and by which load they were fetched. That leaves the merge itself undated, and
    dorq's nightly history pass (:func:`fafnir.dq.dorq.rewritten`) reads this row to
    judge the survivor's history again. Returns the run's id."""
    return int(
        db.fetchval(
            """
            INSERT INTO ops.ingestion_run
                (source, endpoint, params, window_from, rows_inserted, status,
                 started_at, finished_at)
            VALUES ('operator', %s, %s::jsonb, %s, %s, 'success', now(), now())
            RETURNING ingestion_run_id
            """,
            (
                MERGE_BARS_ENDPOINT,
                json.dumps(
                    {
                        "survivor_id": survivor_id,
                        "victim_id": victim_id,
                        "bars": bars,
                        "first_date": first_date.isoformat() if first_date else None,
                    }
                ),
                first_date,
                bars,
            ),
        )
    )


class MergeReport(NamedTuple):
    """What a completed merge actually moved."""

    plan: MergePlan
    bars_moved: int
    bars_dropped: int
    actions_moved: int
    actions_dropped: int
    flags_moved: int
    flags_dropped: int
    statements_moved: int = 0


def merge_security(
    db: Database,
    *,
    victim_id: int,
    survivor_id: int,
    force: bool = False,
    blockers: Optional[Sequence[str]] = None,
    victim_dates: Optional[Sequence[date]] = None,
    actions_before: Optional[date] = None,
) -> MergeReport:
    """Absorb one security into another when BOTH carry history.

    The survivor keeps its security_id and gains everything the victim held that it
    did not already have; the victim row is deleted. On the overlap the **survivor
    wins** -- it is the row with the long history, and preferring the newly minted
    duplicate's copy of a session both rows agree on would be a coin flip dressed up
    as a rule. The guard above is what makes that safe: the overlap has to agree
    before either copy is discarded.

    This does NOT move the ticker. The caller pairs it with
    :func:`retarget_symbol`, because the rename is a separate fact with its own
    effective date, and a merge triggered by something other than a rename should
    not silently move a symbol.

    Adjustment factors are dropped for the victim and left stale on the survivor:
    they are derived from the corporate actions this call just changed, so they must
    be recomputed (``fafnir adjust --symbol ...``) rather than merged. Leaving them
    stale is visible and fixable; merging two derived series would not be.

    ``force`` overrides the guards and is for the case an operator has looked at the
    evidence and decided anyway -- it is not a retry.

    The cross-vendor merge (:mod:`fafnir.ingest.cross_vendor_merge`) passes its own
    guard as ``blockers``, in place of the exact-OHLC one, and narrows what moves:
    only the victim's bars on ``victim_dates``, and none of its corporate actions
    dated on or after ``actions_before`` (the survivor's history is the vendor's,
    and the victim's copy of those actions is another vendor's view of the same
    events).
    """
    plan = compare_securities(db, survivor_id=survivor_id, victim_id=victim_id)
    guard = plan.blockers if blockers is None else list(blockers)
    if not force and guard:
        raise MergeRefused("refusing to merge: " + "; ".join(guard), plan)
    # Not a guard on the evidence, so force does not lift it: the merged security
    # could not hold both links (ADR 0015).
    links = vendor_link_conflicts(db, victim_id, survivor_id)
    if links:
        raise MergeRefused(
            "refusing to merge, even with force: " + "; ".join(links), plan
        )
    # Nor does it lift this one: the forecast store's runs are immutable (ADR 0039).
    forecast_refs = forecast_references(db, victim_id)
    if forecast_refs:
        raise MergeRefused(
            "refusing to merge, even with force: " + "; ".join(forecast_refs), plan
        )

    # Bars first. ON CONFLICT DO NOTHING is the survivor-wins rule: a session both
    # rows hold keeps the survivor's copy, and the guard has already established
    # the two copies say the same thing.
    only = "" if victim_dates is None else "AND trade_date = ANY(%s)"
    dates_arg = () if victim_dates is None else (list(victim_dates),)
    # The first session the survivor gains, for the record below.
    first_moved = db.fetchval(
        f"""
        SELECT min(v.trade_date) FROM core.daily_price v
         WHERE v.security_id = %s {only.replace("trade_date", "v.trade_date")}
           AND NOT EXISTS (SELECT 1 FROM core.daily_price s
                            WHERE s.security_id = %s
                              AND s.trade_date = v.trade_date)
        """,
        (victim_id,) + dates_arg + (survivor_id,),
    )
    bars_moved = db.execute(
        f"""
        INSERT INTO core.daily_price
            (security_id, trade_date, open, high, low, close, volume, vwap,
             source, ingestion_run_id, loaded_at)
        SELECT %s, trade_date, open, high, low, close, volume, vwap,
               source, ingestion_run_id, loaded_at
          FROM core.daily_price WHERE security_id = %s {only}
        ON CONFLICT (security_id, trade_date) DO NOTHING
        """,
        (survivor_id, victim_id) + dates_arg,
    )
    db.execute("DELETE FROM core.daily_price WHERE security_id = %s", (victim_id,))
    if bars_moved:
        record_bars_merged(
            db,
            survivor_id=survivor_id,
            victim_id=victim_id,
            bars=bars_moved,
            first_date=first_moved,
        )

    actions_dropped = 0
    if actions_before is not None:
        actions_dropped += db.execute(
            "DELETE FROM core.corporate_action WHERE security_id = %s "
            "AND ex_date >= %s",
            (victim_id, actions_before),
        )
    # The victim's actions on a date where the survivor already has one of that type
    # go before the repoint: the survivor's history wins on the date. Matched without
    # the kind (the key since 0070, #392): a victim's spin factor beside a survivor's
    # share split could be a second copy of a spin-off the survivor's row already
    # folds in, and that is an operator's call, not a merge's.
    actions_dropped += db.execute(
        """
        DELETE FROM core.corporate_action v
         WHERE v.security_id = %s
           AND EXISTS (SELECT 1 FROM core.corporate_action s
                        WHERE s.security_id = %s
                          AND s.action_type = v.action_type
                          AND s.ex_date = v.ex_date)
        """,
        (victim_id, survivor_id),
    )
    actions_moved = db.execute(
        "UPDATE core.corporate_action SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )

    # Derived from the actions just moved -- recomputed, never merged.
    db.execute(
        "DELETE FROM core.adjustment_factor WHERE security_id = %s", (victim_id,)
    )

    # Same rule as fold_empty_security: drop the victim's open flags the survivor
    # already carries before repointing the rest, or the repoint lands a second open
    # flag on a condition that already has one -- a ux_dq_flag_open_condition (0016)
    # violation that would abort the whole merge. price_* is excluded because its
    # repeats are load-bearing (count_price_quarantines bounds the watermark on
    # them).
    flags_dropped = db.execute(
        """
        DELETE FROM ops.data_quality_flag v
         WHERE v.security_id = %s
           AND v.resolved_at IS NULL
           AND v.check_name NOT LIKE 'price\\_%%'
           AND EXISTS (
                 SELECT 1 FROM ops.data_quality_flag s
                  WHERE s.security_id = %s
                    AND s.resolved_at IS NULL
                    AND s.check_name = v.check_name
                    AND s.record_key IS NOT DISTINCT FROM v.record_key
           )
        """,
        (victim_id, survivor_id),
    )
    flags_moved = db.execute(
        "UPDATE ops.data_quality_flag SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )

    # Operator overrides (0025) follow the rows they describe, or the loaders would
    # start re-inserting what an operator removed from the victim's history. Where
    # the survivor already carries an active edit of the same kind on the same key,
    # the survivor's wins, like everything else here: the victim's is revoked (kept
    # as a record) rather than colliding with ux_operator_override_active.
    db.execute(
        """
        UPDATE ops.operator_override v
           SET revoked_at = now(), revoked_by = 'merge',
               revoked_note = 'superseded by the same edit on security ' || %s
         WHERE v.security_id = %s AND v.revoked_at IS NULL
           AND EXISTS (SELECT 1 FROM ops.operator_override s
                        WHERE s.security_id = %s AND s.revoked_at IS NULL
                          AND s.target = v.target
                          AND s.action_type IS NOT DISTINCT FROM v.action_type
                          AND s.key_date = v.key_date
                          AND s.operation = v.operation)
        """,
        (survivor_id, victim_id, survivor_id),
    )
    db.execute(
        "UPDATE ops.operator_override SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )
    # The victim's vendor corrections follow its rows (ADR 0015). One whose key the
    # survivor already has an active correction for stays on the victim's id as a
    # record: two active corrections of one key would make revert ambiguous.
    db.execute(
        """
        UPDATE ops.vendor_correction v SET security_id = %s
         WHERE v.security_id = %s
           AND NOT (v.reverted_at IS NULL AND EXISTS (
                SELECT 1 FROM ops.vendor_correction s
                 WHERE s.security_id = %s AND s.reverted_at IS NULL
                   AND s.target = v.target
                   AND s.action_type IS NOT DISTINCT FROM v.action_type
                   AND s.key_date = v.key_date))
        """,
        (survivor_id, victim_id, survivor_id),
    )

    # The victim's watermark is usually the *fresher* of the two -- it is the row the
    # daily load has been feeding since the duplicate was minted. Taking the later
    # date per endpoint stops the next incremental load from re-fetching a tail the
    # survivor now already holds. GREATEST ignores NULLs, so an endpoint only one
    # side has is carried across intact.
    db.execute(
        """
        INSERT INTO ops.load_watermark
            (source, endpoint, security_id, last_loaded_date, last_run_at)
        SELECT source, endpoint, %s, last_loaded_date, last_run_at
          FROM ops.load_watermark WHERE security_id = %s
        ON CONFLICT (source, endpoint, security_id) DO UPDATE
           SET last_loaded_date = GREATEST(ops.load_watermark.last_loaded_date,
                                           EXCLUDED.last_loaded_date),
               last_run_at      = GREATEST(ops.load_watermark.last_run_at,
                                           EXCLUDED.last_run_at),
               updated_at       = now()
        """,
        (survivor_id, victim_id),
    )
    db.execute("DELETE FROM ops.load_watermark WHERE security_id = %s", (victim_id,))

    # Then the remaining real FKs. Statements follow the vendor links they were
    # resolved through (#90).
    db.execute(
        "UPDATE core.symbol_change SET security_id = %s WHERE security_id = %s",
        (survivor_id, victim_id),
    )
    statements_moved = _move_statements(db, from_id=victim_id, to_id=survivor_id)
    _move_vendor_links(db, from_id=victim_id, to_id=survivor_id)
    _fold_security_descriptions(db, from_id=victim_id, to_id=survivor_id)
    # The victim's xref rows are dropped rather than repointed: the ticker they name
    # is the one the caller is about to open a fresh period for against the
    # survivor, with the rename's own effective date. Keeping them would leave two
    # open periods for one symbol and make point-in-time resolution ambiguous.
    db.execute("DELETE FROM core.symbol_xref WHERE security_id = %s", (victim_id,))
    # Attributes only; the next security-master load rewrites the survivor's.
    db.execute("DELETE FROM core.company_profile WHERE security_id = %s", (victim_id,))
    db.execute("DELETE FROM core.security WHERE security_id = %s", (victim_id,))
    # Deleting a re-minted rename echo also deletes the only record of the name the
    # vendor served it under, and the vendor keeps serving it: without this, the next
    # security-master load mints the same row again.
    if plan.echo_of and plan.victim_name:
        record_rename_echo(
            db,
            security_id=survivor_id,
            old_symbol=plan.victim_symbol,
            company_name=plan.victim_name,
        )

    return MergeReport(
        plan=plan,
        bars_moved=bars_moved,
        bars_dropped=plan.victim_bars - bars_moved,
        actions_moved=actions_moved,
        actions_dropped=actions_dropped,
        flags_moved=flags_moved,
        flags_dropped=flags_dropped,
        statements_moved=statements_moved,
    )


#: The statement tables (#90; ADR 0018). Not in SECURITY_FOOTPRINT_TABLES: the
#: footprint lists them only where a security holds them.
STATEMENT_TABLES = (
    "core.income_statement",
    "core.balance_sheet",
    "core.cash_flow_statement",
)


#: Everything keyed to a security_id, in the order a purge clears it. The real FKs
#: on core.security are all NO ACTION, so every child goes before the parent; the
#: ops tables carry the id without an FK and would otherwise be left pointing at
#: nothing. core.symbol_change is detached rather than deleted -- see
#: :func:`purge_securities`.
SECURITY_FOOTPRINT_TABLES = (
    "core.daily_price",
    "core.adjustment_factor",
    "core.corporate_action",
    "core.company_profile",
    "core.symbol_xref",
    "core.symbol_change",
    "ops.load_watermark",
    "ops.operator_override",
    "ops.data_quality_flag",
    "core.security",
)


#: The key :func:`security_footprint` and :func:`purge_securities` count the
#: unresolved renames under. Not a table of its own: those rows stay in
#: core.symbol_change, closed as ``dismissed`` -- see :func:`purge_securities`.
UNRESOLVED_RENAMES = "core.symbol_change (unresolved renames)"


def unresolved_renames(db: Database, security_ids: list[int]) -> list[dict]:
    """The ``conflict`` renames that name one of these securities, on either side.

    A conflict row carries the id of the security being renamed, and names the
    listed security already holding the target ticker only by that ticker, so both
    are matched -- the ticker the way :func:`active_security_for_symbol` finds the
    holder that blocks the rename. These are the renames a purge has to close: see
    :func:`purge_securities`.
    """
    ids = list(security_ids)
    return db.fetchall(
        """
        WITH held AS (
            SELECT s.primary_symbol AS symbol FROM core.security s
             WHERE s.security_id = ANY(%s) AND s.delisted_date IS NULL
            UNION
            SELECT x.symbol FROM core.symbol_xref x
              JOIN core.security s ON s.security_id = x.security_id
             WHERE x.security_id = ANY(%s) AND x.valid_to IS NULL
               AND s.delisted_date IS NULL
        )
        SELECT c.old_symbol, c.new_symbol, c.change_date, c.security_id, c.source
          FROM core.symbol_change c
         WHERE c.status = %s
           AND (c.security_id = ANY(%s)
                OR c.new_symbol IN (SELECT symbol FROM held))
         ORDER BY c.change_date, c.old_symbol, c.new_symbol
        """,
        (ids, ids, CHANGE_CONFLICT, ids),
    )


def security_footprint(db: Database, security_ids: list[int]) -> dict[str, int]:
    """Rows each table holds for these securities -- what a purge would touch."""
    ids = list(security_ids)
    footprint = {UNRESOLVED_RENAMES: len(unresolved_renames(db, ids))}
    for table in SECURITY_FOOTPRINT_TABLES:
        footprint[table] = int(
            db.fetchval(
                f"SELECT count(*) FROM {table} WHERE security_id = ANY(%s)", (ids,)
            )
            or 0
        )
    # Statements (#90), listed only where held: SF1 covers none of the instruments a
    # descope removes, so they are there only by mistake, and then they are shown.
    for table in STATEMENT_TABLES:
        held = int(
            db.fetchval(
                f"SELECT count(*) FROM {table} WHERE security_id = ANY(%s)", (ids,)
            )
            or 0
        )
        if held:
            footprint[table] = held
    return footprint


def purge_securities(
    db: Database,
    security_ids: list[int],
    *,
    removed_by: str,
    note: Optional[str] = None,
) -> dict[str, int]:
    """Delete these securities and every row keyed to them. Returns rows per table.

    This is the one place fafnir deletes a security that holds history. It exists
    for a scope decision (ADR 0012) -- instruments the warehouse no longer carries --
    and NOT for a security that delisted: survivorship-free history is the point of
    this warehouse, and a delisting is a fact about the security, not a reason to
    forget it. The caller owns the transaction, so a failure part-way leaves
    nothing half-removed.

    ``core.symbol_change`` rows are detached (``security_id`` set NULL), not
    deleted. The rename sweep reads that table to know a change was already
    recorded; deleting the row would let the vendor's feed re-offer the rename
    against a ticker nothing holds any more, every night.

    Detaching is only safe for a rename that is already terminal. A ``conflict`` is
    retried every night, and the purge changes its answer. With the old ticker
    gone, a conflict whose two sides were both removed can never resolve, and stays
    in the review queue for good. When only the target's holder was removed, the
    holder that blocked the rename is gone: the sweep's instrument guard
    (:func:`rename_instrument_refusal`) still refuses the vendor's pre-launch
    shuffle (``ABCD -> ABCDU``), but a removal is no reason to carry any rename an
    operator had not decided on. So every :func:`unresolved_renames` row is
    dismissed first, as ``removed_by``, and its ``symbol_change_conflict`` flag
    resolved.
    """
    ids = list(security_ids)
    if not ids:
        return {UNRESOLVED_RENAMES: 0, **{t: 0 for t in SECURITY_FOOTPRINT_TABLES}}
    reason = "security descope: one side of this rename is out of scope (ADR 0012)"
    if note:
        reason = f"{reason}. {note}"
    renames = unresolved_renames(db, ids)
    for rename in renames:
        dismiss_symbol_change(
            db,
            old_symbol=rename["old_symbol"],
            new_symbol=rename["new_symbol"],
            change_date=rename["change_date"],
            note=reason,
            dismissed_by=removed_by,
            source=rename["source"],
        )
        flag_ids = open_dq_flag_ids_for_record(
            db,
            check_name="symbol_change_conflict",
            record_key={
                "old_symbol": rename["old_symbol"],
                "new_symbol": rename["new_symbol"],
            },
        )
        if flag_ids:
            resolve_dq_flags(
                db,
                DqFilter(flag_ids=tuple(flag_ids)),
                note=reason,
                resolved_by=removed_by,
            )
    removed: dict[str, int] = {UNRESOLVED_RENAMES: len(renames)}
    # Statements go before core.security, whose foreign key would refuse the
    # delete; listed only where held, as security_footprint lists them.
    for table in STATEMENT_TABLES:
        held = db.execute(f"DELETE FROM {table} WHERE security_id = ANY(%s)", (ids,))
        if held:
            removed[table] = held
    for table in SECURITY_FOOTPRINT_TABLES:
        if table == "core.symbol_change":
            removed[table] = db.execute(
                "UPDATE core.symbol_change SET security_id = NULL"
                " WHERE security_id = ANY(%s)",
                (ids,),
            )
        else:
            removed[table] = db.execute(
                f"DELETE FROM {table} WHERE security_id = ANY(%s)", (ids,)
            )
    return removed


def retarget_symbol(
    db: Database,
    *,
    security_id: int,
    old_symbol: str,
    new_symbol: str,
    change_date: date,
    company_name: Optional[str] = None,
    source: str = "fmp",
) -> None:
    """Move a listed security from one ticker to another, keeping its identity.

    Idempotent: re-running closes an already-closed period to the same date and
    re-opens the same xref row. The old ticker's period ends the day *before* the
    change so the two periods are contiguous and never both open -- point-in-time
    resolution (XREF_RESOLVE_SQL) reads only open periods, so an overlap would make
    the ticker ambiguous on the changeover day.
    """
    db.execute(
        """
        UPDATE core.symbol_xref
           SET valid_to = GREATEST(valid_from, %s::date - 1)
         WHERE security_id = %s AND symbol = %s AND valid_to IS NULL
        """,
        (change_date, security_id, old_symbol),
    )
    upsert_symbol_xref(
        db,
        security_id=security_id,
        symbol=new_symbol,
        valid_from=change_date,
        source=source,
    )
    db.execute(
        """
        UPDATE core.security
           SET primary_symbol = %s,
               company_name   = COALESCE(%s, company_name),
               updated_at     = now()
         WHERE security_id = %s AND delisted_date IS NULL
        """,
        (new_symbol, company_name, security_id),
    )


def rename_instrument_refusal(
    db: Database,
    *,
    security_id: int,
    old_symbol: str,
    new_symbol: str,
    new_name: Optional[str] = None,
) -> Optional[str]:
    """Why renaming this security from OLD to NEW would change what it is, or None.

    :func:`fafnir.instruments.rename_changes_instrument`, with the old ticker
    classified under the name the security is held under and ``new_name`` (the
    rename feed's, or the other row's) for the new one. Funds and ETFs are never
    refused. Shared by the nightly sweep (:func:`apply_symbol_change`) and
    `fafnir security merge-rename`, the two paths that move a held security to a
    new ticker.
    """
    row = db.fetchone(
        "SELECT company_name, is_etf, is_fund FROM core.security"
        " WHERE security_id = %s",
        (security_id,),
    )
    if row is None:
        return None
    return rename_changes_instrument(
        old_symbol,
        new_symbol,
        old_name=row["company_name"],
        new_name=new_name or row["company_name"],
        is_etf=bool(row["is_etf"]),
        is_fund=bool(row["is_fund"]),
    )


def apply_symbol_change(
    db: Database,
    *,
    old_symbol: str,
    new_symbol: str,
    change_date: date,
    company_name: Optional[str] = None,
    source: str = "fmp",
) -> SymbolChangeOutcome:
    """Carry one ticker rename onto the security that already exists.

    Without this, a rename reaches the warehouse as a *new listing*: the screener
    reports the new ticker, no active row matches it, and the upsert mints a second
    security_id -- stranding the company's bars, actions and price watermark on the
    old row, which no delisting sweep will ever close because a rename is not a
    delisting. Applying the rename to the existing security_id is what keeps one
    company one entity across the change.

    Outcomes:
      * ``applied``  -- the rename is now reflected in core.security and the xref.
      * ``conflict`` -- the new ticker already belongs to a different *listed*
        security that carries history. Merging two price histories is not a
        decision a loader should make silently, so nothing is changed. Also the
        outcome, with a ``reason``, for a rename that would change what the
        instrument is (:func:`rename_instrument_refusal`): checked before anything
        else, so no fold, no free ticker and no later sweep ever carries it.
      * ``ignored``  -- the old ticker belongs to a delisted issuer. That is ticker
        reuse, not a rename, and 0009 already handles it by minting a new id.
      * ``unknown``  -- the old ticker is not in the security master at all, and
        neither is the new one. Retryable: the security master may catch up. Also
        the outcome when only the new ticker is ours but the rename would change
        the instrument: that end state is not this rename's, so it is not claimed.
    """
    old_symbol = (old_symbol or "").strip().upper()
    new_symbol = (new_symbol or "").strip().upper()
    if not old_symbol or not new_symbol or old_symbol == new_symbol:
        return SymbolChangeOutcome(CHANGE_IGNORED, None)

    security_id = active_security_for_symbol(db, old_symbol, source)
    if security_id is None:
        # Tell "we track this name, but it is dead" apart from "never heard of it".
        # The first is ticker reuse and is terminal.
        if db.fetchval(
            "SELECT 1 FROM core.security WHERE primary_symbol = %s "
            "AND delisted_date IS NOT NULL LIMIT 1",
            (old_symbol,),
        ):
            return SymbolChangeOutcome(CHANGE_IGNORED, None)
        # The old ticker is gone but the new one is ours: the end state this rename
        # asks for already holds, however it got there -- an earlier sweep, or an
        # operator resolving a conflict by hand. Saying so (rather than "unknown")
        # is what lets a conflict leave the review queue: a non-terminal audit row
        # can only be closed by a later sweep reaching a terminal outcome.
        already = active_security_for_symbol(db, new_symbol, source)
        if already is not None and not rename_changes_instrument(
            old_symbol, new_symbol, old_name=company_name
        ):
            return SymbolChangeOutcome(CHANGE_APPLIED, already)
        # Neither ticker is ours, or only the new one is and it names a different
        # instrument (the vendor's ABCDU -> ABCD for a unit never minted): recording
        # that as applied would hand the unit's ticker to the share as a renamed-away
        # name. Retryable: the security master may catch up.
        return SymbolChangeOutcome(CHANGE_UNKNOWN, None)

    return apply_rename(
        db,
        security_id=security_id,
        old_symbol=old_symbol,
        new_symbol=new_symbol,
        change_date=change_date,
        company_name=company_name,
        source=source,
    )


def apply_rename(
    db: Database,
    *,
    security_id: int,
    old_symbol: str,
    new_symbol: str,
    change_date: date,
    company_name: Optional[str] = None,
    source: str = "fmp",
) -> SymbolChangeOutcome:
    """Move a security already resolved to its new ticker: the half of
    :func:`apply_symbol_change` after it found the security by the old ticker.

    Separate so a caller that resolves by another key can apply a rename the same
    way: `ingest sharadar-universe` (#93) resolves through the security's Sharadar
    link, not the ticker. ``applied`` or ``conflict``, with the reasons above.
    """
    # Before the fold and before the free-ticker path: the shuffle this refuses
    # (ABCD -> ABCDU) is usually unblocked, either because ADR 0012 never mints the
    # unit or because the unit is still empty and would be folded away.
    refusal = rename_instrument_refusal(
        db,
        security_id=security_id,
        old_symbol=old_symbol,
        new_symbol=new_symbol,
        new_name=company_name,
    )
    if refusal:
        return SymbolChangeOutcome(CHANGE_CONFLICT, security_id, reason=refusal)

    folded: Optional[int] = None
    holder = active_security_for_symbol(db, new_symbol, source)
    if holder is not None and holder != security_id:
        if not fold_empty_security(db, victim_id=holder, survivor_id=security_id):
            return SymbolChangeOutcome(CHANGE_CONFLICT, security_id)
        folded = holder

    # Read before retarget_symbol overwrites it: the vendor goes on serving the old
    # ticker under this name for weeks, and once the rename lands nothing else in
    # the warehouse remembers it.
    old_company_name = db.fetchval(
        "SELECT company_name FROM core.security WHERE security_id = %s",
        (security_id,),
    )
    retarget_symbol(
        db,
        security_id=security_id,
        old_symbol=old_symbol,
        new_symbol=new_symbol,
        change_date=change_date,
        company_name=company_name,
        source=source,
    )
    return SymbolChangeOutcome(CHANGE_APPLIED, security_id, folded, old_company_name)


def symbol_change_status(
    db: Database,
    *,
    old_symbol: str,
    new_symbol: str,
    change_date: date,
    source: str = "fmp",
) -> Optional[str]:
    """Status this rename was last recorded with, or None if it is new to us."""
    return db.fetchval(
        """
        SELECT status FROM core.symbol_change
         WHERE source = %s AND old_symbol = %s AND new_symbol = %s AND change_date = %s
        """,
        (source, old_symbol, new_symbol, change_date),
    )


def record_symbol_change(
    db: Database,
    *,
    old_symbol: str,
    new_symbol: str,
    change_date: date,
    status: str,
    security_id: Optional[int] = None,
    company_name: Optional[str] = None,
    detail: Optional[dict] = None,
    source: str = "fmp",
) -> None:
    """Write the audit row for one observed rename.

    The DO UPDATE is guarded so a terminal status can never be downgraded: once a
    rename is applied, a later sweep re-reading the same feed row must not rewrite
    it as a conflict because the ticker it now points at is legitimately taken.
    """
    import json

    db.execute(
        """
        INSERT INTO core.symbol_change
            (old_symbol, new_symbol, change_date, security_id, company_name,
             status, detail, source, first_seen_at, updated_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s, now(), now())
        ON CONFLICT (source, old_symbol, new_symbol, change_date) DO UPDATE SET
            security_id  = COALESCE(EXCLUDED.security_id, core.symbol_change.security_id),
            company_name = COALESCE(EXCLUDED.company_name, core.symbol_change.company_name),
            status       = EXCLUDED.status,
            detail       = EXCLUDED.detail,
            updated_at   = now()
        WHERE core.symbol_change.status <> ALL(%s)
        """,
        (
            old_symbol,
            new_symbol,
            change_date,
            security_id,
            company_name,
            status,
            json.dumps(detail, default=str) if detail is not None else None,
            source,
            # psycopg adapts a list to a PostgreSQL array; the public constant
            # stays a tuple so callers cannot mutate it.
            list(TERMINAL_CHANGE_STATUSES),
        ),
    )


def dismiss_symbol_change(
    db: Database,
    *,
    old_symbol: str,
    new_symbol: str,
    change_date: Optional[date] = None,
    note: str,
    dismissed_by: str,
    source: str = "fmp",
) -> list[dict]:
    """Record that a reported rename is not a rename, so the sweep stops retrying it.

    Some conflicts can never clear themselves. `apply_symbol_change` refuses when
    the target ticker is held by a live security with its own history, which is the
    right call -- but when the feed row is simply wrong, that refusal repeats every
    night and the rename sits in an `error`-severity queue forever. The two families
    seen in production: a pre-launch ticker shuffle among securities that all went
    on to trade concurrently, and the same rename emitted in both directions.

    This is a judgement about the *feed*, not about the data. A rename that is real
    but blocked by a duplicate needs :func:`merge_security` instead, which reaches
    `applied` -- the point of keeping the two paths separate is that `dismissed`
    must never become the convenient way to silence a rename that should have been
    carried out.

    Only a non-terminal row can be dismissed, so this cannot overwrite an `applied`
    or `ignored` decision. ``change_date`` narrows to one feed row; omitted, it
    dismisses every unapplied row for the pair, which is what an operator looking at
    one bad ticker actually means. Returns the rows dismissed -- empty when nothing
    matched, which the caller reports rather than treating as success.
    """
    import json

    old_symbol = (old_symbol or "").strip().upper()
    new_symbol = (new_symbol or "").strip().upper()
    provenance = json.dumps(
        {
            "dismissed_by": dismissed_by,
            "dismissed_note": note,
        }
    )
    return db.fetchall(
        """
        UPDATE core.symbol_change
           SET status     = %s,
               -- COALESCE, not `detail ||`: detail is nullable, and NULL || jsonb
               -- is NULL, which would silently drop the provenance this write
               -- exists to keep.
               detail     = COALESCE(detail, '{}'::jsonb)
                            || %s::jsonb
                            || jsonb_build_object('dismissed_at', now()::text),
               updated_at = now()
         WHERE source     = %s
           AND old_symbol = %s
           AND new_symbol = %s
           AND (%s::date IS NULL OR change_date = %s::date)
           AND status <> ALL(%s)
     RETURNING old_symbol, new_symbol, change_date, status, security_id
        """,
        (
            CHANGE_DISMISSED,
            provenance,
            source,
            old_symbol,
            new_symbol,
            change_date,
            change_date,
            list(TERMINAL_CHANGE_STATUSES),
        ),
    )


def count_unapplied_symbol_changes(db: Database) -> int:
    """How many renames are awaiting a decision.

    Separate from :func:`unapplied_symbol_changes` because that one returns a
    capped page for display: reporting its length as the queue size would pin the
    count at the limit and hide a growing backlog.
    """
    return (
        db.fetchval(
            "SELECT count(*) FROM core.symbol_change WHERE status = %s",
            (CHANGE_CONFLICT,),
        )
        or 0
    )


def unapplied_symbol_changes(db: Database, limit: int = 50) -> list[dict]:
    """A page of renames awaiting a decision -- the review queue for `fafnir status`."""
    return db.fetchall(
        """
        SELECT old_symbol, new_symbol, change_date, status, security_id
          FROM core.symbol_change
         WHERE status = %s
         ORDER BY change_date DESC
         LIMIT %s
        """,
        (CHANGE_CONFLICT, limit),
    )


def listed_securities(db: Database, source: str = "fmp") -> dict[str, dict]:
    """Every listed security, keyed by the symbol the upsert arbitrates on.

    The key matches the partial unique index exactly (0012), so a security-master
    load can tell a genuinely new listing from a refresh of one it already had --
    without a second round trip per symbol. The exchange is not part of it, which
    is what stops a venue transfer being reported (and stored) as a new listing.

    The value carries the identity attributes that the same load then needs in
    order to notice when an *update* looks like it landed on the wrong company --
    see :func:`fafnir.ingest.security_master.check_company_name_drift`. Both uses
    come out of this one query.
    """
    return {
        row["primary_symbol"]: {
            "security_id": row["security_id"],
            "company_name": row["company_name"],
            "is_actively_trading": row["is_actively_trading"],
            "venue_override": row["venue_override"],
        }
        for row in db.fetchall(
            """
            SELECT security_id, primary_symbol, company_name, is_actively_trading,
                   venue_override
              FROM core.security
             WHERE delisted_date IS NULL AND source = %s
            """,
            (source,),
        )
    }


def delisted_securities(db: Database, source: str = "fmp") -> dict[str, list[dict]]:
    """Every delisted security, grouped by the ticker it retired under.

    The mirror of :func:`listed_securities`, and needed for the same reason from
    the other side. The upsert arbitrates on the *partial* unique index over
    ``delisted_date IS NULL`` (0009), so a delisted row is invisible to it: a
    vendor list that still carries a retired name looks exactly like a brand-new
    listing, and inserting it mints a second security_id for a company already
    held. Only the caller can tell those two cases apart, and only if it can see
    what was retired -- which is what this returns.

    A list per symbol, not one row: a ticker can be retired more than once, and the
    caller weighs the incoming name against every retirement it has.
    """
    out: dict[str, list[dict]] = {}
    for row in db.fetchall(
        """
        SELECT security_id, primary_symbol, company_name, delisted_date
          FROM core.security
         WHERE delisted_date IS NOT NULL AND source = %s
        """,
        (source,),
    ):
        out.setdefault(row["primary_symbol"], []).append(
            {
                "security_id": row["security_id"],
                "company_name": row["company_name"],
                "delisted_date": row["delisted_date"],
            }
        )
    return out


def renamed_away_securities(db: Database, source: str = "fmp") -> dict[str, list[dict]]:
    """Every applied rename, grouped by the ticker the security was renamed AWAY from.

    The other way a ticker stops naming a listed security. A rename closes the old
    ticker's xref period on a security that stays listed under the new one, so the
    old ticker is in neither :func:`listed_securities` (no listed row carries it)
    nor :func:`delisted_securities` (the row that carried it is not delisted). The
    vendor nonetheless keeps serving the old ticker on the screener for weeks, and
    without this every such entry mints a second security_id -- a copy of the
    renamed company that the price step then backfills in full. In production,
    thirty-one were minted this way between 2026-08-29 and 2026-10-01, and nineteen
    of them took a vendor copy of the renamed company's price history.

    Shaped like :func:`delisted_securities` so the security-master load can weigh
    an incoming name against both with the same strict test. Each rename
    contributes one entry per name the echo may carry: the name the security had
    before the rename (recorded in ``detail.old_company_name`` by
    :func:`apply_symbol_change`; absent on renames applied before it was), any
    name an operator's merge of a re-minted echo recorded in ``detail.echo_names``
    (:func:`record_rename_echo`), its name now, and the name the rename feed
    reported. The vendor is inconsistent about which of these it leaves on the
    stale entry, and every one of them names the same company, so matching any is
    an echo.

    A rename the security has since reversed (it holds the old ticker again) is
    left out: that ticker is listed, and the caller never asks about it.
    """
    out: dict[str, list[dict]] = {}
    for row in db.fetchall(
        """
        SELECT c.old_symbol, c.new_symbol, c.change_date, s.security_id,
               s.company_name, c.company_name AS feed_name,
               c.detail->>'old_company_name' AS old_company_name,
               c.detail->'echo_names' AS echo_names
          FROM core.symbol_change c
          JOIN core.security s ON s.security_id = c.security_id
         WHERE c.status = 'applied' AND c.source = %s
           AND s.primary_symbol <> c.old_symbol
         ORDER BY c.change_date, c.symbol_change_id
        """,
        (source,),
    ):
        echoes = row["echo_names"] if isinstance(row["echo_names"], list) else []
        names = (
            row["old_company_name"],
            *echoes,
            row["company_name"],
            row["feed_name"],
        )
        for name in dict.fromkeys(n for n in names if n):
            out.setdefault(row["old_symbol"], []).append(
                {
                    "security_id": row["security_id"],
                    "company_name": name,
                    "renamed_to": row["new_symbol"],
                    "change_date": row["change_date"],
                }
            )
    return out


def record_rename_echo(
    db: Database, *, security_id: int, old_symbol: str, company_name: str
) -> int:
    """Remember a name the vendor served a renamed-away ticker under. Returns rows.

    Appends ``company_name`` to ``detail.echo_names`` on every applied rename that
    moved ``security_id`` off ``old_symbol``, unless it is already there. Called by
    :func:`merge_security` when the row it deletes is a re-minted echo, because
    that row's name is exactly the vendor string the load failed to match: a
    spelling variant ("Mattr Corp. (MAPP)"), or the pre-rename name of a rename
    applied before ``old_company_name`` was recorded. Once it is on the rename,
    :func:`renamed_away_securities` offers it and the next load declines the entry
    instead of minting it again.
    """
    return db.execute(
        """
        UPDATE core.symbol_change
           SET detail = jsonb_set(
                   COALESCE(detail, '{}'::jsonb), '{echo_names}',
                   COALESCE(detail->'echo_names', '[]'::jsonb)
                       || jsonb_build_array(%s::text)),
               updated_at = now()
         WHERE security_id = %s AND old_symbol = %s AND status = %s
           AND NOT COALESCE(detail->'echo_names', '[]'::jsonb) ? %s
        """,
        (company_name, security_id, old_symbol, CHANGE_APPLIED, company_name),
    )


def security_asset_type(db: Database, security_id: int) -> Optional[str]:
    """The asset_type of one security, or None if it does not exist.

    Exists because the price loader has to know whether it is reading exchange bars
    or a fund NAV *before* it validates them: a NAV payload carries a close and no
    open/high/low, which is a correct bar for a fund and a defect for an equity.
    See :func:`fafnir.ingest.daily_price.load_symbol_prices`.
    """
    val = db.fetchval(
        "SELECT asset_type FROM core.security WHERE security_id = %s", (security_id,)
    )
    return str(val) if val is not None else None


def security_price_profile(db: Database, security_id: int) -> Optional[dict]:
    """What the price loader needs to know about a security before reading its bars.

    ``asset_type`` and ``is_fund`` decide whether a bar is judged as an exchange
    session or a NAV strike; ``exchange_code`` picks the calendar that says which
    dates were sessions at all. One read per symbol, not per bar. None if the
    security does not exist.
    """
    row = db.fetchone(
        "SELECT asset_type, is_fund, exchange_code FROM core.security "
        "WHERE security_id = %s",
        (security_id,),
    )
    return dict(row) if row else None


def open_sessions(
    db: Database, exchange_code: str, start: date, end: date
) -> Optional[tuple[frozenset, date, date]]:
    """The open sessions of one venue's calendar between two dates, with its span.

    Returns ``(open_dates, first, last)`` where ``first``/``last`` bound everything
    ref.trading_calendar holds for the venue -- not just the requested window --
    because the seed writes open days only: a weekend has no row at all, so "no row"
    means *closed* inside the calendar's span and *unknown* outside it, and only the
    span can tell those apart. None when the venue has no calendar rows at all.
    """
    bounds = db.fetchone(
        "SELECT min(trade_date) AS first, max(trade_date) AS last "
        "FROM ref.trading_calendar WHERE exchange_code = %s",
        (exchange_code,),
    )
    if not bounds or bounds["first"] is None:
        return None
    rows = db.fetchall(
        """
        SELECT trade_date FROM ref.trading_calendar
         WHERE exchange_code = %s AND is_open AND trade_date BETWEEN %s AND %s
        """,
        (exchange_code, start, end),
    )
    return frozenset(r["trade_date"] for r in rows), bounds["first"], bounds["last"]


# ---------------------------------------------------------------------------
# Declared universe (ref.tracked_symbol, migration 0019 / ADR 0006)
# ---------------------------------------------------------------------------


def upsert_tracked_symbol(
    db: Database,
    *,
    symbol: str,
    asset_type: str = "fund",
    exchange_code: Optional[str] = None,
    note: Optional[str] = None,
    source: str = "fmp",
) -> bool:
    """Declare a symbol the security master must hold. Returns True if newly declared.

    Re-declaring a symbol that was untracked revives it -- ``is_tracked`` back to
    true and ``untracked_at`` cleared -- rather than erroring. Tracking is a
    statement about the present, not an append-only log; the retirement that
    matters (a fund that actually closed) is a ``delisted_date`` on core.security,
    and nothing here touches that.

    ``added_at`` is preserved on revival, so the row still answers "since when has
    this been of interest" rather than resetting to the date of the last edit.
    """
    row = db.fetchone(
        """
        INSERT INTO ref.tracked_symbol
            (source, symbol, asset_type, exchange_code, note, is_tracked, untracked_at)
        VALUES (%s, %s, %s, %s, %s, TRUE, NULL)
        ON CONFLICT (source, symbol) DO UPDATE SET
            asset_type    = EXCLUDED.asset_type,
            exchange_code = EXCLUDED.exchange_code,
            -- COALESCE: re-declaring without a note must not erase the reason the
            -- row was created for.
            note          = COALESCE(EXCLUDED.note, ref.tracked_symbol.note),
            is_tracked    = TRUE,
            untracked_at  = NULL
        RETURNING (xmax = 0) AS inserted
        """,
        (source, symbol, asset_type, exchange_code, note),
    )
    return bool(row and row["inserted"])


def list_tracked_symbols(
    db: Database, *, source: str = "fmp", tracked_only: bool = True
) -> list[dict]:
    """The declared universe, with each symbol's security_id once it has one.

    The LEFT JOIN is the point: a declaration with a NULL security_id has not been
    loaded yet, which is exactly what `fafnir track list` needs to show and what
    tells an operator that `fafnir ingest tracked` has not run since they added it.
    """
    where = "WHERE t.source = %s" + (" AND t.is_tracked" if tracked_only else "")
    return db.fetchall(
        f"""
        SELECT t.source, t.symbol, t.asset_type, t.exchange_code, t.note,
               t.is_tracked, t.added_at, t.untracked_at,
               s.security_id, s.company_name, s.is_actively_trading,
               s.delisted_date
          FROM ref.tracked_symbol t
          LEFT JOIN core.security s
                 ON s.source = t.source
                AND s.primary_symbol = t.symbol
                AND s.delisted_date IS NULL
         {where}
         ORDER BY t.symbol
        """,
        (source,),
    )


def listed_security_for_declaration(
    db: Database, *, symbol: str, source: str = "fmp"
) -> Optional[dict]:
    """The LISTED security a declaration should load into, following renames.

    Three cases, and the reason this is not just :func:`resolve_security_id`:

    * The obvious one -- a listed security already carries this ticker.
    * The ticker was renamed since it was declared. ``retarget_symbol`` closed this
      ticker's xref period and opened one under the new name, so the declaration now
      names a ticker no listed security carries. Minting on that would fork the
      company's identity into two security_ids, which is precisely the failure ADR
      0005 exists to prevent -- except that here the screener cannot rescue it,
      because ref.tracked_symbol goes on naming the old ticker forever. So the
      closed period is followed, and the caller renames the declaration.
    * The ticker was *reused* by a new issuer after the old one delisted. Delisted
      rows are excluded from both queries, so this returns nothing and the caller
      mints a fresh security_id -- what 0009 already guarantees for the screened
      universe.

    Returns ``{security_id, primary_symbol}`` or None.
    """
    row = db.fetchone(
        """
        SELECT security_id, primary_symbol FROM core.security
         WHERE source = %s AND primary_symbol = %s AND delisted_date IS NULL
         LIMIT 1
        """,
        (source, symbol),
    )
    if row is not None:
        return dict(row)
    # Most recently closed period first: if this ticker served several securities
    # over time, the one that had it last is the one that was renamed away from it.
    return db.fetchone(
        """
        SELECT s.security_id, s.primary_symbol
          FROM core.symbol_xref x
          JOIN core.security s ON s.security_id = x.security_id
         WHERE x.symbol = %s AND s.delisted_date IS NULL
         ORDER BY x.valid_to DESC NULLS FIRST, x.valid_from DESC
         LIMIT 1
        """,
        (symbol,),
    )


def delisted_rows_for_symbol(
    db: Database, symbol: str, source: str = "fmp"
) -> list[dict]:
    """The delisted securities that retired under ``symbol``, newest first, with what
    identifies them: the name and CUSIP a declaration's profile is weighed against
    before a row is minted over them (:func:`fafnir.ingest.tracked.load_tracked`)."""
    return db.fetchall(
        """
        SELECT security_id, primary_symbol, company_name, cusip, delisted_date
          FROM core.security
         WHERE source = %s AND primary_symbol = %s AND delisted_date IS NOT NULL
         ORDER BY delisted_date DESC, security_id DESC
        """,
        (source, symbol),
    )


def retarget_tracked_symbol(
    db: Database, *, old_symbol: str, new_symbol: str, source: str = "fmp"
) -> bool:
    """Move a declaration onto the ticker its security now trades under.

    Returns True when the declaration moved. When ``new_symbol`` is already
    declared, the old row is untracked instead of moved -- the destination
    declaration already says everything the moved one would have, and two rows
    pointing at one security would ask the loader to load it twice.
    """
    exists = db.fetchval(
        "SELECT 1 FROM ref.tracked_symbol WHERE source = %s AND symbol = %s",
        (source, new_symbol),
    )
    if exists:
        untrack_symbol(db, symbol=old_symbol, source=source)
        return False
    row = db.fetchone(
        """
        UPDATE ref.tracked_symbol SET symbol = %s
         WHERE source = %s AND symbol = %s
        RETURNING symbol
        """,
        (new_symbol, source, old_symbol),
    )
    return row is not None


def untrack_symbol(db: Database, *, symbol: str, source: str = "fmp") -> bool:
    """Stop declaring a symbol. Returns True only if this call did it.

    Idempotent and non-destructive: the row stays as the record of what was once
    declared, and the security keeps its security_id and every bar it has. Whether
    the security is also *retired* is a separate decision -- see
    :func:`mark_delisted`, which is what a fund closing or merging actually is.
    """
    row = db.fetchone(
        """
        UPDATE ref.tracked_symbol
           SET is_tracked = FALSE, untracked_at = now()
         WHERE source = %s AND symbol = %s AND is_tracked
        RETURNING symbol
        """,
        (source, symbol),
    )
    return row is not None


def count_recent_listings(db: Database, days: int = 7) -> int:
    """Securities that entered scope in the last ``days`` days."""
    return sum(recent_listings_by_source(db, days).values())


def recent_listings_by_source(db: Database, days: int = 7) -> dict[str, int]:
    """Securities that entered scope in the last ``days`` days, by the vendor that
    minted them (``core.security.source``): FMP's screener before the cutover,
    Sharadar's listings after it (#118)."""
    return {
        r["source"]: int(r["n"])
        for r in db.fetchall(
            "SELECT source, count(*) AS n FROM core.security "
            "WHERE first_seen_at >= now() - make_interval(days => %s) "
            "GROUP BY source ORDER BY source",
            (days,),
        )
    }


# ---------------------------------------------------------------------------
# Daily prices
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Vendor precedence (ADR 0015 §3)
# ---------------------------------------------------------------------------

#: Who wins when two parties hold a value for the same key. A writer revises its own
#: rows; it never writes over a higher-ranked row; it replaces a lower-ranked row only
#: when the caller asks for a correction (``correct=True``), and each replaced row is
#: kept in ``ops.vendor_correction`` first. Operator rows are written by the operator
#: commands and are never replaced by a vendor.
PRECEDENCE: dict[str, int] = {"operator": 4, "sharadar": 3, "tiingo": 2, "fmp": 1}

#: Why a correction was made; the CHECK on ops.vendor_correction.reason.
CORRECTION_REASONS = ("reconcile_divergence", "gap_fill", "restatement")

_BAR_VALUES = ("open", "high", "low", "close", "volume", "vwap")
_ACTION_VALUES = (
    "record_date",
    "payment_date",
    "declaration_date",
    "split_numerator",
    "split_denominator",
    "dividend_amount",
    "currency",
)


def _rank(source: str) -> int:
    """A source's precedence. One this module does not know outranks everyone: a row
    written by an unknown party is never replaced on a guess."""
    return PRECEDENCE.get(source, 1_000)


def _check_writer(source: str, correct: bool, reason: str) -> None:
    if source not in PRECEDENCE:
        raise ValueError(
            f"unknown source {source!r}: a writer must be one of {sorted(PRECEDENCE)}"
        )
    if correct:
        if source == "operator":
            raise ValueError(
                "an operator row is written by the operator commands, not as a "
                "correction"
            )
        if reason not in CORRECTION_REASONS:
            raise ValueError(
                f"unknown correction reason {reason!r}: expected one of "
                f"{', '.join(CORRECTION_REASONS)}"
            )


def _as_date(value) -> date:
    return date.fromisoformat(value) if isinstance(value, str) else value


def _json(value: dict) -> str:
    return json.dumps(value, default=str, sort_keys=True)


class UpsertResult(int):
    """What a bar upsert did. Its integer value is the rows written, which is what the
    callers of :func:`upsert_daily_prices` have always read; the attributes are the
    breakdown ADR 0015 needs.

    ``inserted``: keys nobody held. ``updated``: the writer's own rows revised.
    ``corrected``: rows a lower-ranked party held, replaced through the correction
    path and recorded in ``ops.vendor_correction``. ``skipped_foreign``: keys another
    party holds, left exactly as they were. ``skipped_suppressed``: keys an operator
    edited, which a correction never writes.
    """

    inserted: int
    updated: int
    corrected: int
    skipped_foreign: int
    skipped_suppressed: int

    def __new__(
        cls,
        *,
        inserted: int = 0,
        updated: int = 0,
        corrected: int = 0,
        skipped_foreign: int = 0,
        skipped_suppressed: int = 0,
    ) -> "UpsertResult":
        self = super().__new__(cls, inserted + updated + corrected)
        self.inserted = inserted
        self.updated = updated
        self.corrected = corrected
        self.skipped_foreign = skipped_foreign
        self.skipped_suppressed = skipped_suppressed
        return self

    def __repr__(self) -> str:
        return (
            f"UpsertResult(inserted={self.inserted}, updated={self.updated}, "
            f"corrected={self.corrected}, skipped_foreign={self.skipped_foreign}, "
            f"skipped_suppressed={self.skipped_suppressed})"
        )


def _held_bars(db: Database, rows: Sequence[dict]) -> dict[tuple[int, date], dict]:
    """The stored bars at the keys a write is about to touch, by key.

    Read by security and date range rather than by exact key, so the trade_date
    bound prunes the yearly partitions; the few extra rows are ignored.
    """
    dates = [_as_date(r["trade_date"]) for r in rows]
    found = db.fetchall(
        """
        SELECT security_id, trade_date, open, high, low, close, volume, vwap,
               source, ingestion_run_id, loaded_at
          FROM core.daily_price
         WHERE security_id = ANY(%s) AND trade_date BETWEEN %s AND %s
        """,
        (sorted({int(r["security_id"]) for r in rows}), min(dates), max(dates)),
    )
    return {(int(r["security_id"]), r["trade_date"]): r for r in found}


def _record_correction(
    db: Database,
    *,
    security_id: int,
    target: str,
    action_type: Optional[str],
    key_date: date,
    old: dict,
    old_fields: Sequence[str],
    new: dict,
    new_source: str,
    reason: str,
    ingestion_run_id: Optional[int],
) -> None:
    """Keep the row a correction is about to replace, as it stood (ADR 0015 §3)."""
    old_row = {f: old.get(f) for f in (*old_fields, "ingestion_run_id", "loaded_at")}
    db.execute(
        """
        INSERT INTO ops.vendor_correction
            (security_id, target, action_type, key_date, old_source, new_source,
             old_row, new_row, reason, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
        """,
        (
            security_id,
            target,
            action_type,
            key_date,
            old["source"],
            new_source,
            _json(old_row),
            _json({f: new.get(f) for f in old_fields}),
            reason,
            ingestion_run_id,
        ),
    )


def upsert_daily_prices(
    db: Database,
    rows: Sequence[dict],
    *,
    ingestion_run_id: Optional[int] = None,
    source: str = "fmp",
    correct: bool = False,
    reason: str = "reconcile_divergence",
) -> UpsertResult:
    """Upsert raw OHLCV rows under ADR 0015's precedence. Returns an
    :class:`UpsertResult`: the rows written, with the breakdown.

    Each row dict must have: security_id, trade_date, open, high, low, close,
    volume, and optionally vwap.

    ``source`` is the writer. It revises its own rows. A key another party holds is
    left exactly as it is (``skipped_foreign``), unless ``correct`` is set and the
    writer outranks that party: then the stored row is kept in
    ``ops.vendor_correction`` and replaced, relabelled as the writer's. A correction
    also never writes a key an operator edited (``ops.operator_override``); an
    ordinary load relies on the loader setting those aside first, as it always has.

    The conflict clause enforces the same rule, so a row another writer changed
    between the read and the write is still never overwritten by a lower rank.
    """
    _check_writer(source, correct, reason)
    if not rows:
        return UpsertResult()
    held = _held_bars(db, rows)
    suppressed: dict[int, frozenset] = {}
    write: list[dict] = []
    counts = {"inserted": 0, "updated": 0, "corrected": 0}
    skipped_foreign = skipped_suppressed = 0
    for r in rows:
        sid, day = int(r["security_id"]), _as_date(r["trade_date"])
        if correct:
            if sid not in suppressed:
                suppressed[sid] = suppressed_price_dates(db, sid)
            if day in suppressed[sid]:
                skipped_suppressed += 1
                continue
        existing = held.get((sid, day))
        if existing is None:
            counts["inserted"] += 1
        elif existing["source"] == source:
            counts["updated"] += 1
        elif correct and _rank(source) > _rank(existing["source"]):
            _record_correction(
                db,
                security_id=sid,
                target="daily_price",
                action_type=None,
                key_date=day,
                old=existing,
                old_fields=_BAR_VALUES,
                new=r,
                new_source=source,
                reason=reason,
                ingestion_run_id=ingestion_run_id,
            )
            counts["corrected"] += 1
        else:
            skipped_foreign += 1
            continue
        write.append(r)
    if write:
        db.executemany(
            f"""
            INSERT INTO core.daily_price
                (security_id, trade_date, open, high, low, close, volume, vwap,
                 source, ingestion_run_id, loaded_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
            ON CONFLICT (security_id, trade_date) DO UPDATE SET
                open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
                close = EXCLUDED.close, volume = EXCLUDED.volume, vwap = EXCLUDED.vwap,
                source = EXCLUDED.source, ingestion_run_id = EXCLUDED.ingestion_run_id,
                loaded_at = now()
            WHERE core.daily_price.source = EXCLUDED.source
               OR (%s AND {_rank_sql("core.daily_price.source")}
                          < {_rank_sql("EXCLUDED.source")})
            """,
            [
                (
                    r["security_id"],
                    r["trade_date"],
                    r["open"],
                    r["high"],
                    r["low"],
                    r["close"],
                    r.get("volume", 0),
                    r.get("vwap"),
                    source,
                    ingestion_run_id,
                    correct,
                )
                for r in write
            ],
        )
    return UpsertResult(
        **counts,
        skipped_foreign=skipped_foreign,
        skipped_suppressed=skipped_suppressed,
    )


def _rank_sql(column: str) -> str:
    """:data:`PRECEDENCE` as a SQL expression over ``column``; unknown ranks highest."""
    whens = " ".join(f"WHEN '{s}' THEN {r}" for s, r in PRECEDENCE.items())
    return f"(CASE {column} {whens} ELSE 1000 END)"


def stored_bars_on(
    db: Database, security_id: int, trade_dates: Sequence[date]
) -> dict[date, dict]:
    """The stored bars of one security on these dates, by date: what a load is about
    to overwrite. One query, so the price loader can read before it writes."""
    if not trade_dates:
        return {}
    return {
        r["trade_date"]: r
        for r in db.fetchall(
            """
            SELECT trade_date, open, high, low, close, volume, vwap, source,
                   ingestion_run_id
              FROM core.daily_price
             WHERE security_id = %s AND trade_date = ANY(%s)
            """,
            (security_id, list(trade_dates)),
        )
    }


def splits_near(db: Database, security_id: int, lo: date, hi: date) -> list[dict]:
    """The splits on file for one security with an ex-date from ``lo`` to ``hi``."""
    rows = db.fetchall(
        """
        SELECT ex_date, split_numerator, split_denominator
          FROM core.corporate_action
         WHERE security_id = %s AND action_type = 'split'
           AND ex_date BETWEEN %s AND %s
         ORDER BY ex_date
        """,
        (security_id, lo, hi),
    )

    def ratio(v) -> str:
        return format(Decimal(v).normalize(), "f") if v is not None else "?"

    return [
        {
            **r,
            "split": f"{ratio(r['split_numerator'])}:{ratio(r['split_denominator'])}",
        }
        for r in rows
    ]


def open_restatement_conflicts(
    db: Database, security_id: int, check_name: str, trade_dates: Sequence[date]
) -> list[dict]:
    """The open conflict flags (``record_key.date``) on these dates."""
    if not trade_dates:
        return []
    return db.fetchall(
        """
        SELECT dq_flag_id, record_key->>'date' AS d
          FROM ops.data_quality_flag
         WHERE check_name = %s AND security_id = %s AND resolved_at IS NULL
           AND record_key->>'date' = ANY(%s)
        """,
        (check_name, security_id, [d.isoformat() for d in trade_dates]),
    )


def max_price_date(db: Database, security_id: int) -> Optional[date]:
    return db.fetchval(
        "SELECT max(trade_date) FROM core.daily_price WHERE security_id = %s",
        (security_id,),
    )


# ---------------------------------------------------------------------------
# Corporate actions & adjustment factors
# ---------------------------------------------------------------------------


def upsert_corporate_action(
    db: Database,
    *,
    security_id: int,
    action_type: str,
    ex_date: date,
    split_numerator: Optional[float] = None,
    split_denominator: Optional[float] = None,
    dividend_amount: Optional[float] = None,
    currency: str = "USD",
    record_date: Optional[date] = None,
    payment_date: Optional[date] = None,
    declaration_date: Optional[date] = None,
    ingestion_run_id: Optional[int] = None,
    source: str = "fmp",
    correct: bool = False,
    reason: str = "reconcile_divergence",
    counts: Optional[dict] = None,
) -> bool:
    """Upsert one corporate action. Returns True if the row was new or CHANGED.

    The return value is not decoration: it is the changed-set that lets `fafnir
    adjust --changed` recompute the few securities whose actions actually moved
    instead of every security that has ever had one. So the DO UPDATE carries a
    WHERE that suppresses a no-op write -- re-loading an unchanged history now
    reports 0 rows and leaves `loaded_at` / `ingestion_run_id` alone, which is what
    makes "this run touched these securities" a true statement rather than "this
    run looked at these securities". A row is compared on its mutable columns only;
    the key columns cannot differ. An ex-date that holds a share split and a spin
    factor (0070, #392) is written on the writer's own row there, or else on the
    share split.

    ``ingestion_run_id`` is updated too (it was not before), so it names the run
    that last *changed* the row -- the question anyone reading lineage is asking.

    Writes follow ADR 0015's precedence. ``source`` is the writer and revises its own
    rows. A row another party holds is left exactly as it is -- an operator's row
    above all: the operator wrote it because the feed has this event wrong or
    missing, and a vendor copy arriving at the same key is the thing being
    corrected, not a correction. With ``correct`` set, a writer that outranks the
    holder replaces a row whose values differ, keeping it in
    ``ops.vendor_correction`` first; a correction never writes a key an operator
    deleted. ``counts``, when given, accumulates ``skipped_foreign``,
    ``skipped_suppressed`` and ``corrected``; the return value stays a plain bool,
    because callers test it with ``is``.
    """
    _check_writer(source, correct, reason)
    values = {
        "record_date": record_date,
        "payment_date": payment_date,
        "declaration_date": declaration_date,
        "split_numerator": split_numerator,
        "split_denominator": split_denominator,
        "dividend_amount": dividend_amount,
        "currency": currency,
    }

    def tally(key: str) -> None:
        if counts is not None:
            counts[key] = counts.get(key, 0) + 1

    if correct and (security_id, action_type, ex_date) in suppressed_action_keys(
        db, security_id
    ):
        tally("skipped_suppressed")
        return False
    # The row this write lands on. An ex-date can hold a share split and a spin
    # factor (0070, #392): a writer revises the row its own source holds there, and
    # otherwise meets the share split, never an operator's spin factor beside it.
    existing = db.fetchone(
        f"""
        SELECT corporate_action_id, source, ingestion_run_id, loaded_at,
               {", ".join(_ACTION_VALUES)}
          FROM core.corporate_action
         WHERE security_id = %s AND action_type = %s AND ex_date = %s
         ORDER BY source = %s DESC, split_kind = %s DESC
         LIMIT 1
        """,
        (security_id, action_type, ex_date, source, SPLIT_KIND_SHARES),
    )
    if existing is not None and existing["source"] != source:
        differs = db.fetchval(
            f"""
            SELECT ({", ".join(_ACTION_VALUES)}) IS DISTINCT FROM
                   ({", ".join(f"%s::{t}" for t in _ACTION_TYPES)})
              FROM core.corporate_action WHERE corporate_action_id = %s
            """,
            (*(values[f] for f in _ACTION_VALUES), existing["corporate_action_id"]),
        )
        if not (correct and _rank(source) > _rank(existing["source"]) and differs):
            if differs:
                tally("skipped_foreign")
            return False
        _record_correction(
            db,
            security_id=security_id,
            target="corporate_action",
            action_type=action_type,
            key_date=ex_date,
            old=existing,
            old_fields=_ACTION_VALUES,
            new=values,
            new_source=source,
            reason=reason,
            ingestion_run_id=ingestion_run_id,
        )
        replaced = db.execute(
            f"""
            UPDATE core.corporate_action
               SET {", ".join(f"{f} = %s" for f in _ACTION_VALUES)},
                   source = %s, ingestion_run_id = %s, loaded_at = now()
             WHERE corporate_action_id = %s AND source = %s
            """,
            (
                *(values[f] for f in _ACTION_VALUES),
                source,
                ingestion_run_id,
                existing["corporate_action_id"],
                existing["source"],
            ),
        )
        if replaced:
            tally("corrected")
        return replaced > 0
    if existing is not None:
        # The writer's own row: revised in place, whatever its kind (a vendor's
        # revision of a row marked spin_factor keeps the mark, 0048), and only when
        # a value moved, so an unchanged reload reports nothing.
        return (
            db.execute(
                f"""
            UPDATE core.corporate_action
               SET {", ".join(f"{f} = %s" for f in _ACTION_VALUES)},
                   ingestion_run_id = %s, loaded_at = now()
             WHERE corporate_action_id = %s
               AND ({", ".join(_ACTION_VALUES)}) IS DISTINCT FROM
                   ({", ".join(f"%s::{t}" for t in _ACTION_TYPES)})
            """,
                (
                    *(values[f] for f in _ACTION_VALUES),
                    ingestion_run_id,
                    existing["corporate_action_id"],
                    *(values[f] for f in _ACTION_VALUES),
                ),
            )
            > 0
        )
    return (
        db.execute(
            """
        INSERT INTO core.corporate_action
            (security_id, action_type, ex_date, record_date, payment_date,
             declaration_date, split_numerator, split_denominator, dividend_amount,
             currency, source, ingestion_run_id, loaded_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
        ON CONFLICT (security_id, action_type, ex_date, split_kind) DO NOTHING
        """,
            (
                security_id,
                action_type,
                ex_date,
                record_date,
                payment_date,
                declaration_date,
                split_numerator,
                split_denominator,
                dividend_amount,
                currency,
                source,
                ingestion_run_id,
            ),
        )
        > 0
    )


# The SQL types of _ACTION_VALUES, in order, for comparing typed parameters.
_ACTION_TYPES = ("date", "date", "date", "numeric", "numeric", "numeric", "text")
_BAR_TYPES = ("numeric", "numeric", "numeric", "numeric", "bigint", "numeric")


def list_vendor_corrections(
    db: Database,
    *,
    security_id: Optional[int] = None,
    include_reverted: bool = False,
    limit: int = 0,
) -> list[dict]:
    """The rows one vendor replaced in place of another's, newest first."""
    clauses, params = [], []
    if security_id is not None:
        clauses.append("security_id = %s")
        params.append(security_id)
    if not include_reverted:
        clauses.append("reverted_at IS NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = f"LIMIT {int(limit)}" if limit else ""
    return db.fetchall(
        f"""
        SELECT correction_id, security_id, target, action_type, key_date,
               old_source, new_source, old_row, new_row, reason, ingestion_run_id,
               corrected_at, reverted_at, reverted_by, revert_note
          FROM ops.vendor_correction
          {where}
         ORDER BY correction_id DESC
          {lim}
        """,
        params,
    )


class RevertRefused(Exception):
    """A correction that cannot be reverted, and why."""


def revert_vendor_correction(
    db: Database, correction_id: int, *, by: str, note: Optional[str] = None
) -> dict:
    """Write a correction's ``old_row`` back and mark it reverted (ADR 0015 §3).

    Refuses, changing nothing, when the correction does not exist or is already
    reverted, or when the corrected row no longer holds exactly what the correction
    wrote: a later load or correction changed it since, and writing the old values
    over that would lose it. Returns the correction as it was. The caller recomputes
    the security's adjustment factors.
    """
    c = db.fetchone(
        "SELECT * FROM ops.vendor_correction WHERE correction_id = %s FOR UPDATE",
        (correction_id,),
    )
    if c is None:
        raise RevertRefused(f"No correction {correction_id}.")
    if c["reverted_at"] is not None:
        raise RevertRefused(
            f"Correction {correction_id} was already reverted "
            f"({c['reverted_at']:%Y-%m-%d} by {c['reverted_by']})."
        )
    if c["target"] == "daily_price":
        table, fields, types = "core.daily_price", _BAR_VALUES, _BAR_TYPES
        key_sql, key = "security_id = %s AND trade_date = %s", (
            c["security_id"],
            c["key_date"],
        )
    else:
        table, fields, types = "core.corporate_action", _ACTION_VALUES, _ACTION_TYPES
        key_sql, key = "security_id = %s AND action_type = %s AND ex_date = %s", (
            c["security_id"],
            c["action_type"],
            c["key_date"],
        )
    old, new = c["old_row"], c["new_row"]
    restored = db.execute(
        f"""
        UPDATE {table}
           SET {", ".join(f"{f} = %s::{t}" for f, t in zip(fields, types))},
               source = %s, ingestion_run_id = %s,
               loaded_at = COALESCE(%s::timestamptz, now())
         WHERE {key_sql}
           AND source = %s
           AND ({", ".join(fields)}) IS NOT DISTINCT FROM
               ({", ".join(f"%s::{t}" for t in types)})
        """,
        (
            *(old.get(f) for f in fields),
            c["old_source"],
            old.get("ingestion_run_id"),
            old.get("loaded_at"),
            *key,
            c["new_source"],
            *(new.get(f) for f in fields),
        ),
    )
    if not restored:
        raise RevertRefused(
            f"Correction {correction_id}: the {c['target']} row on "
            f"{c['key_date']} no longer holds what the correction wrote "
            f"({c['new_source']}), so it was changed since. Nothing reverted."
        )
    db.execute(
        """
        UPDATE ops.vendor_correction
           SET reverted_at = now(), reverted_by = %s, revert_note = %s
         WHERE correction_id = %s
        """,
        (by, note, correction_id),
    )
    return c


def corporate_actions_for(db: Database, security_id: int) -> list[dict]:
    return db.fetchall(
        """
        SELECT action_type, ex_date, split_numerator, split_denominator,
               dividend_amount, source, split_kind
        FROM core.corporate_action
        WHERE security_id = %s
        ORDER BY ex_date ASC
        """,
        (security_id,),
    )


def delete_corporate_action(
    db: Database, *, security_id: int, action_type: str, ex_date: date
) -> bool:
    """Delete one corporate action. Returns True when a row was removed.

    The one caller is the reconciliation, and only for a dividend the per-symbol feed
    has *re-dated* (see ``fafnir.ingest.corporate_actions._redated_dividends``). Any
    other action the feed stops carrying is reported and kept: the feed can drop a
    real dividend, and a loader that deleted on every disagreement would be trusting
    the vendor on its worst day. Adjustment factors are derived from these rows and
    no row is left stamped with the run, so the caller recomputes them itself.
    """
    return (
        db.execute(
            """
        DELETE FROM core.corporate_action
        WHERE security_id = %s AND action_type = %s AND ex_date = %s
        """,
            (security_id, action_type, ex_date),
        )
        > 0
    )


# ---------------------------------------------------------------------------
# Operator overrides (migration 0025): corrections to vendor rows that the loaders
# must not undo
# ---------------------------------------------------------------------------

OPERATOR_SOURCE = "operator"

#: What a split row is (core.corporate_action.split_kind, migration 0048, #283): a
#: share split, or a spin-off's total-return factor stored as a split
#: (spin-as-split, #282), which the price factors read and the share counts and
#: adjusted volume do not.
SPLIT_KIND_SHARES = "shares"
SPLIT_KIND_SPIN = "spin_factor"
SPLIT_KINDS = (SPLIT_KIND_SHARES, SPLIT_KIND_SPIN)
#: Why a row's kind changed (ops.split_kind_change.basis): by hand; the operator's
#: add names a spin-off; Sharadar's ACTIONS has a spin-off on the ex-date.
SPLIT_KIND_BASES = ("operator", "operator_note", "sharadar_spinoff")

#: Why an operator edit was made (ops.operator_override.reason, migration 0028).
#: Only a ``data_error`` override is a statement that the vendor's row was wrong,
#: and so only those become labels (fafnir.dq.labels). ``out_of_scope`` is data
#: removed because the security does not belong (CELG-RI, 2026-10-14); ``cleanup``
#: is bookkeeping, such as a merge's leftovers.
OVERRIDE_REASONS = ("data_error", "out_of_scope", "cleanup")
DEFAULT_OVERRIDE_REASON = "data_error"


class OverrideRefused(RuntimeError):
    """An operator edit that would leave the rows, or their record, ambiguous."""


def _jsonable(row: dict) -> dict:
    """A row as JSON-safe scalars: exact decimals as strings, dates as ISO."""
    out = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            out[k] = str(v)
        elif isinstance(v, date):  # datetime is a date subclass
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _insert_override(
    db: Database,
    *,
    security_id: int,
    target: str,
    action_type: Optional[str],
    key_date: date,
    operation: str,
    detail: dict,
    note: str,
    created_by: str,
    reason: str = DEFAULT_OVERRIDE_REASON,
) -> int:
    import json

    _check_reason(reason)
    return int(
        db.fetchval(
            """
            INSERT INTO ops.operator_override
                (security_id, target, action_type, key_date, operation, detail,
                 note, created_by, reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING override_id
            """,
            (
                security_id,
                target,
                action_type,
                key_date,
                operation,
                json.dumps(detail, default=str),
                note,
                created_by,
                reason,
            ),
        )
    )


def _check_reason(reason: str) -> None:
    if reason not in OVERRIDE_REASONS:
        raise OverrideRefused(
            f"Unknown override reason {reason!r}: one of {', '.join(OVERRIDE_REASONS)}."
        )


def corporate_action_by_id(db: Database, corporate_action_id: int) -> Optional[dict]:
    return db.fetchone(
        """
        SELECT ca.corporate_action_id, ca.security_id, s.primary_symbol,
               ca.action_type, ca.ex_date, ca.record_date, ca.payment_date,
               ca.declaration_date, ca.split_numerator, ca.split_denominator,
               ca.dividend_amount, ca.currency, ca.source, ca.ingestion_run_id,
               ca.loaded_at, ca.split_kind
          FROM core.corporate_action ca
          JOIN core.security s USING (security_id)
         WHERE ca.corporate_action_id = %s
        """,
        (corporate_action_id,),
    )


def corporate_action_at(
    db: Database,
    *,
    security_id: int,
    action_type: str,
    ex_date: date,
    split_kind: Optional[str] = None,
) -> Optional[dict]:
    """The action at a key, or None. An ex-date can hold a share split and a spin
    factor (0070, #392): ``split_kind`` picks one, and without it the share split
    comes first."""
    return db.fetchone(
        """
        SELECT corporate_action_id, action_type, ex_date, split_numerator,
               split_denominator, dividend_amount, source, split_kind
          FROM core.corporate_action
         WHERE security_id = %s AND action_type = %s AND ex_date = %s
           AND (%s::text IS NULL OR split_kind = %s::text)
         ORDER BY split_kind = 'shares' DESC
         LIMIT 1
        """,
        (security_id, action_type, ex_date, split_kind, split_kind),
    )


def list_corporate_actions(
    db: Database,
    security_id: int,
    *,
    action_type: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> list[dict]:
    """A security's actions with the ids the operator commands take."""
    clauses, params = ["security_id = %s"], [security_id]
    if action_type:
        clauses.append("action_type = %s")
        params.append(action_type)
    if from_date:
        clauses.append("ex_date >= %s")
        params.append(from_date)
    if to_date:
        clauses.append("ex_date <= %s")
        params.append(to_date)
    return db.fetchall(
        f"""
        SELECT corporate_action_id, action_type, ex_date, split_numerator,
               split_denominator, dividend_amount, currency, source, loaded_at,
               split_kind
          FROM core.corporate_action
         WHERE {' AND '.join(clauses)}
         ORDER BY ex_date, action_type
        """,
        params,
    )


# A history split's key (`security split-history`: on the source, a key whose row
# moved to the destination, or one the destination already held), moved off the
# source from a vendor other than %s. The COALESCE keeps a row with no detail, no
# split marker or no moved row's source in the suppressed set: only a split that
# names the vendor whose row it moved is scoped.
_SPLIT_OF_ANOTHER_VENDOR = """
    COALESCE(
        detail->'split'->>'kind' IN ('moved', 'duplicate')
        AND detail->'row'->>'source' IS NOT NULL
        AND detail->'row'->>'source' <> %s,
        false
    )
"""


def set_split_kind(
    db: Database,
    *,
    corporate_action_id: int,
    kind: str,
    basis: str,
    note: str,
    created_by: str,
    evidence: Optional[dict] = None,
) -> Optional[int]:
    """Mark a split row a spin factor or a share split (#283), and record the change
    in ``ops.split_kind_change``. Returns the change id, or None when the row is
    already of that kind (nothing changes, nothing is recorded).

    Only the kind changes: the ratio, the source and the load lineage stay, so the
    reconciliation and the loaders see the row they wrote. Does not recompute the
    adjustment factors: the caller does, once per security.
    """
    import json

    if kind not in SPLIT_KINDS:
        raise OverrideRefused(f"Unknown split kind {kind!r}.")
    if basis not in SPLIT_KIND_BASES:
        raise OverrideRefused(f"Unknown basis {basis!r}.")
    if not (note or "").strip():
        raise OverrideRefused("A change of kind needs a note: it is the record.")
    row = corporate_action_by_id(db, corporate_action_id)
    if row is None:
        raise OverrideRefused(f"No corporate action {corporate_action_id}.")
    if row["action_type"] != "split":
        raise OverrideRefused(
            f"Corporate action {corporate_action_id} is a {row['action_type']}: only "
            "a split has a kind."
        )
    if row["split_kind"] == kind:
        return None
    db.execute(
        "UPDATE core.corporate_action SET split_kind = %s"
        " WHERE corporate_action_id = %s",
        (kind, corporate_action_id),
    )
    return int(
        db.fetchval(
            """
            INSERT INTO ops.split_kind_change
                (corporate_action_id, security_id, ex_date, split_numerator,
                 split_denominator, source, old_kind, new_kind, basis, evidence,
                 note, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING change_id
            """,
            (
                corporate_action_id,
                row["security_id"],
                row["ex_date"],
                row["split_numerator"],
                row["split_denominator"],
                row["source"],
                row["split_kind"],
                kind,
                basis,
                json.dumps(evidence or {}, default=str),
                note,
                created_by,
            ),
        )
    )


def split_kind_changes(
    db: Database, *, security_id: Optional[int] = None, limit: int = 0
) -> list[dict]:
    """The record of split kinds changed, newest first."""
    where = "WHERE security_id = %s" if security_id is not None else ""
    lim = f"LIMIT {int(limit)}" if limit else ""
    return db.fetchall(
        f"""
        SELECT change_id, corporate_action_id, security_id, ex_date, split_numerator,
               split_denominator, source, old_kind, new_kind, basis, evidence, note,
               created_by, created_at
          FROM ops.split_kind_change
          {where}
         ORDER BY change_id DESC
          {lim}
        """,
        [security_id] if security_id is not None else [],
    )


def normalize_cik(value: str) -> str:
    """A CIK as core.security stores it: ten digits, zero-padded. Raises
    :class:`OverrideRefused` on anything that is not one to ten digits (a leading
    ``CIK`` and grouping spaces are allowed)."""
    raw = (value or "").strip().upper().removeprefix("CIK").replace(" ", "")
    if not raw.isdigit() or not 1 <= len(raw) <= 10 or int(raw) == 0:
        raise OverrideRefused(f"Not a CIK: {value!r} (one to ten digits).")
    return raw.zfill(10)


def set_security_cik(
    db: Database,
    security_id: int,
    cik: str,
    *,
    note: str,
    created_by: str,
    ingestion_run_id: Optional[int] = None,
) -> Optional[int]:
    """Set a security's master CIK and record it in ``ops.security_cik_change``
    (0073). Returns the change id, or None when the security already has that CIK
    (nothing changes, nothing is recorded).

    The record is also the hold: from then on the FMP security-master load and a
    cross-vendor merge keep this CIK (``_CIK_OPERATOR_HELD``). Only the CIK changes;
    the name, CUSIP and ISIN stay as the vendor left them.
    """
    cik = normalize_cik(cik)
    if not (note or "").strip():
        raise OverrideRefused("A CIK change needs a note: it is the record.")
    if not (created_by or "").strip():
        raise OverrideRefused("A CIK change needs --by.")
    row = db.fetchone(
        "SELECT cik FROM core.security WHERE security_id = %s FOR UPDATE",
        (security_id,),
    )
    if row is None:
        raise OverrideRefused(f"No security {security_id}.")
    if row["cik"] is not None and row["cik"].strip().lstrip("0") == cik.lstrip("0"):
        return None
    db.execute(
        "UPDATE core.security SET cik = %s, updated_at = now() WHERE security_id = %s",
        (cik, security_id),
    )
    return int(
        db.fetchval(
            """
            INSERT INTO ops.security_cik_change
                (security_id, old_cik, new_cik, ingestion_run_id, note, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING change_id
            """,
            (security_id, row["cik"], cik, ingestion_run_id, note, created_by),
        )
    )


def security_cik_changes(
    db: Database, *, security_id: Optional[int] = None
) -> list[dict]:
    """The record of CIKs a person set, newest first."""
    where = "WHERE security_id = %s" if security_id is not None else ""
    return db.fetchall(
        f"""
        SELECT change_id, security_id, old_cik, new_cik, ingestion_run_id, note,
               created_by, created_at
          FROM ops.security_cik_change
          {where}
         ORDER BY change_id DESC
        """,
        [security_id] if security_id is not None else [],
    )


#: Sharadar's ACTIONS names for a spin-off on the parent's ticker. The spun-off
#: company's own row (``spunofffrom``) is not one: no split of the child is a spin
#: factor.
SPINOFF_ACTIONS = ("spinoff", "spinoffdividend")
#: An operator's add whose note matches this names a spin-off (#282's repairs: HON,
#: NVRI, CTVA, VHI).
SPIN_NOTE_PATTERN = r"spin|spun"
#: A spin-off event this many calendar days from a split's ex-date is shown beside
#: the split for the operator to judge; only the same date marks it.
SPIN_EVENT_NEAR_DAYS = 7
#: The shape #283 counted candidates by: a ratio with a side of 1,000 or more. An
#: upper bound on the spin factors: odd real splits and stock dividends have it too.
SPIN_SHAPE_MIN = 1000
#: A reverse ratio whose sides, in lowest terms, are both at most this is a round
#: share consolidation (1:2, 1:3, 2:5), not a vendor's arithmetic (#384).
SPIN_ROUND_SIDE_MAX = 10
#: Why a candidate on a spin-off's ex-date is not marked (#384). A spin factor's
#: ratio is (P_ex + value) / P_ex, above 1: the price falls by what was spun off.
#: A ratio below 1 is a share consolidation, so the row is the date's share split
#: (``reverse_split``: EXPE 1:2 and TripAdvisor, SBRA 1:3, ENOV 1:3 and ESAB), or a
#: vendor's product of a consolidation and the spin factor (``combined``: MSI
#: 400:1617, LDOS 81:200, HLT 250:513, DD 189:400), which an operator splits into a
#: share split and a spin factor on the same date (0070, #392).
SPIN_REASON_REVERSE = "reverse_split"
SPIN_REASON_COMBINED = "combined"


def _reverse_ratio_reason(numerator, denominator) -> Optional[str]:
    """:data:`SPIN_REASON_REVERSE` or :data:`SPIN_REASON_COMBINED` for a ratio
    below 1, None for any other."""
    try:
        ratio = Fraction(Decimal(numerator)) / Fraction(Decimal(denominator))
    except (TypeError, ArithmeticError, ValueError):
        return None
    if ratio <= 0 or ratio >= 1:
        return None
    if max(ratio.numerator, ratio.denominator) <= SPIN_ROUND_SIDE_MAX:
        return SPIN_REASON_REVERSE
    return SPIN_REASON_COMBINED


def spin_factor_candidates(
    db: Database, *, security_id: Optional[int] = None
) -> list[dict]:
    """The share splits that may be spin factors (#283), each with ``basis``: the
    rule that marks it, or None for one left for an operator to classify.

    - ``operator_note``: an operator row whose active add's note names a spin-off.
    - ``sharadar_spinoff``: an FMP row on the ex-date of a spin-off in Sharadar's
      ACTIONS (``core.vendor_security_event``, :data:`SPINOFF_ACTIONS`) of a key
      linked to the security, open or closed, whose ratio is above 1, as a spin
      factor's is. One below 1 is a share consolidation on the spin-off's date
      (#384) and is left for an operator, with ``reason`` saying which kind
      (:data:`SPIN_REASON_REVERSE`, :data:`SPIN_REASON_COMBINED`).
    - None: any other split with a side of :data:`SPIN_SHAPE_MIN` or more, or with a
      spin-off within :data:`SPIN_EVENT_NEAR_DAYS`: an odd split, a stock dividend,
      or a spin factor no rule can tell.

    Each row has ``event`` (the nearest spin-off event, or None), ``noted`` (the
    add override's id and note, or None), ``reason`` (above, or None) and
    ``dividend_same_day``: a cash dividend on the ex-date, the one case whose
    adjusted prices a marking moves (the dividend is no longer re-based by the
    ratio). Rows already marked are not candidates, and neither is a row whose kind
    an operator set (``actions kind``, basis ``operator``): that decision is final,
    so no later run undoes it (#384).
    """
    rows = db.fetchall(
        """
        WITH splits AS (
            SELECT ca.corporate_action_id, ca.security_id, s.primary_symbol,
                   ca.ex_date, ca.split_numerator, ca.split_denominator, ca.source
              FROM core.corporate_action ca
              JOIN core.security s USING (security_id)
             WHERE ca.action_type = 'split' AND ca.split_kind = %(shares)s
               AND (%(sid)s::bigint IS NULL OR ca.security_id = %(sid)s::bigint)
               -- An operator's `actions kind` is final (#384).
               AND NOT EXISTS (SELECT 1 FROM ops.split_kind_change k
                                WHERE k.corporate_action_id = ca.corporate_action_id
                                  AND k.basis = 'operator')
        ),
        spin AS (
            SELECT DISTINCT ON (x.corporate_action_id)
                   x.corporate_action_id, e.event_date, e.action, e.ticker,
                   e.contra_ticker, e.contra_name, e.value, e.vendor_key
              FROM splits x
              JOIN core.security_vendor_xref l
                ON l.security_id = x.security_id AND l.vendor = 'sharadar'
              JOIN core.vendor_security_event e
                ON e.vendor = 'sharadar' AND e.vendor_key = l.vendor_key
               AND e.action = ANY(%(actions)s::text[])
               AND e.event_date BETWEEN x.ex_date - %(near)s AND x.ex_date + %(near)s
             ORDER BY x.corporate_action_id, abs(e.event_date - x.ex_date),
                      e.event_date, e.action
        ),
        noted AS (
            SELECT DISTINCT ON (x.corporate_action_id)
                   x.corporate_action_id, o.override_id, o.note
              FROM splits x
              JOIN ops.operator_override o
                ON o.security_id = x.security_id AND o.target = 'corporate_action'
               AND o.action_type = 'split' AND o.key_date = x.ex_date
               AND o.operation = 'add' AND o.revoked_at IS NULL
             WHERE x.source = %(operator)s AND o.note ~* %(pattern)s
             ORDER BY x.corporate_action_id, o.override_id DESC
        )
        SELECT x.*,
               sp.event_date, sp.action AS event_action, sp.ticker AS event_ticker,
               sp.contra_ticker, sp.contra_name, sp.value AS event_value,
               sp.vendor_key AS event_vendor_key,
               n.override_id, n.note AS override_note,
               EXISTS (SELECT 1 FROM core.corporate_action d
                        WHERE d.security_id = x.security_id
                          AND d.action_type = 'dividend'
                          AND d.ex_date = x.ex_date) AS dividend_same_day
          FROM splits x
          LEFT JOIN spin sp USING (corporate_action_id)
          LEFT JOIN noted n USING (corporate_action_id)
         WHERE sp.corporate_action_id IS NOT NULL
            OR n.corporate_action_id IS NOT NULL
            OR x.split_numerator >= %(shape)s OR x.split_denominator >= %(shape)s
         ORDER BY x.security_id, x.ex_date
        """,
        {
            "shares": SPLIT_KIND_SHARES,
            "sid": security_id,
            "actions": list(SPINOFF_ACTIONS),
            "near": SPIN_EVENT_NEAR_DAYS,
            "operator": OPERATOR_SOURCE,
            "pattern": SPIN_NOTE_PATTERN,
            "shape": SPIN_SHAPE_MIN,
        },
    )
    out = []
    for r in rows:
        event = (
            {
                "event_date": r["event_date"],
                "action": r["event_action"],
                "ticker": r["event_ticker"],
                "contra_ticker": r["contra_ticker"],
                "contra_name": r["contra_name"],
                "value": r["event_value"],
                "vendor_key": r["event_vendor_key"],
            }
            if r["event_date"] is not None
            else None
        )
        noted = (
            {"override_id": r["override_id"], "note": r["override_note"]}
            if r["override_id"] is not None
            else None
        )
        reason = None
        if noted is not None:
            basis = "operator_note"
        elif (
            event is not None
            and event["event_date"] == r["ex_date"]
            and r["source"] == "fmp"
        ):
            reason = _reverse_ratio_reason(r["split_numerator"], r["split_denominator"])
            basis = "sharadar_spinoff" if reason is None else None
        else:
            basis = None
        out.append(
            {
                "corporate_action_id": r["corporate_action_id"],
                "security_id": r["security_id"],
                "primary_symbol": r["primary_symbol"],
                "ex_date": r["ex_date"],
                "split_numerator": r["split_numerator"],
                "split_denominator": r["split_denominator"],
                "source": r["source"],
                "basis": basis,
                "reason": reason,
                "event": event,
                "noted": noted,
                "dividend_same_day": bool(r["dividend_same_day"]),
            }
        )
    return out


def spin_factors_to_recheck(
    db: Database, *, security_id: Optional[int] = None
) -> list[dict]:
    """Rows ``actions mark-spins`` marked spin_factor (basis ``sharadar_spinoff``)
    whose ratio is below 1: a share consolidation on the spin-off's date, which the
    rule marks no longer (#384). Each has ``reason``
    (:data:`SPIN_REASON_REVERSE`, :data:`SPIN_REASON_COMBINED`) and ``change_id``,
    the marking's. A row an operator has since set by hand is not listed.

    The repair is an operator's: ``actions kind --shares`` for the row, and for a
    spin-off whose value the row does not carry, ``actions add --spin-factor`` on
    the same date (#392).
    """
    rows = db.fetchall(
        """
        SELECT DISTINCT ON (ca.corporate_action_id)
               ca.corporate_action_id, ca.security_id, s.primary_symbol, ca.ex_date,
               ca.split_numerator, ca.split_denominator, ca.source,
               k.change_id, k.basis
          FROM core.corporate_action ca
          JOIN core.security s USING (security_id)
          JOIN ops.split_kind_change k USING (corporate_action_id)
         WHERE ca.action_type = 'split' AND ca.split_kind = %(spin)s
           AND ca.split_numerator < ca.split_denominator
           AND (%(sid)s::bigint IS NULL OR ca.security_id = %(sid)s::bigint)
         ORDER BY ca.corporate_action_id, k.change_id DESC
        """,
        {"spin": SPLIT_KIND_SPIN, "sid": security_id},
    )
    out = []
    for r in rows:
        if r["basis"] != "sharadar_spinoff":
            continue  # the latest change is an operator's, or a note's
        reason = _reverse_ratio_reason(r["split_numerator"], r["split_denominator"])
        if reason is None:
            continue
        out.append(
            {
                k: r[k]
                for k in (
                    "corporate_action_id",
                    "security_id",
                    "primary_symbol",
                    "ex_date",
                    "split_numerator",
                    "split_denominator",
                    "source",
                    "change_id",
                )
            }
            | {"reason": reason}
        )
    return sorted(out, key=lambda r: (r["security_id"], r["ex_date"]))


def suppressed_action_keys(
    db: Database, security_id: Optional[int] = None, *, vendor: Optional[str] = None
) -> set[tuple[int, str, date]]:
    """``(security_id, action_type, ex_date)`` for every action an operator deleted.

    The loaders set a vendor row at one of these keys aside instead of upserting it.
    The table holds a handful of rows, so the calendar sweep reads it whole once and
    the per-symbol path reads one security's slice.

    ``vendor`` is the vendor about to write. A key a history split moved is then set
    aside only for the vendor whose row the split moved (see
    :func:`suppressed_price_dates`). Without it every deleted key counts.
    """
    sql = """
        SELECT security_id, action_type, key_date
          FROM ops.operator_override
         WHERE target = 'corporate_action' AND operation = 'delete'
           AND revoked_at IS NULL
    """
    params: list[Any] = []
    if security_id is not None:
        sql += " AND security_id = %s"
        params.append(security_id)
    if vendor is not None:
        sql += f" AND NOT {_SPLIT_OF_ANOTHER_VENDOR}"
        params.append(vendor)
    return {
        (int(r["security_id"]), r["action_type"], r["key_date"])
        for r in db.fetchall(sql, params)
    }


def suppressed_price_dates(
    db: Database, security_id: int, *, vendor: Optional[str] = None
) -> frozenset[date]:
    """Trade dates of this security's bars an operator edited. The price loader sets
    a vendor bar on one of these dates aside instead of upserting it.

    Both operations count. A 'delete' keeps a removed bar out. An 'add' is a bar an
    operator re-dated or re-scaled (`fafnir prices shift|rescale`, migration 0026):
    the vendor still serves its own copy of that date -- the wrong-scale original, or
    whatever it has on the date a bar was moved to -- and upserting it would silently
    undo the correction.

    ``vendor`` is the vendor about to write. A date a history split moved
    (`security split-history`: a 'delete' whose ``detail.split`` is moved or
    duplicate) is then set aside only for the vendor whose row the split moved,
    ``detail.row.source``. The split says that vendor's history for this ticker held
    another issuer on those dates; a vendor linked to the source by its own key
    serves the source issuer's bar for the date instead, which is the bar the split
    left missing. The FMP loaders read every key: FMP is the vendor such a split
    moved, and its full-history reload of the ticker would put the other issuer
    back. The NILE split of 2026-09-17 moved Blue Nile's 2004-2017 bars off the row
    Sharadar feeds as GPUS, which then could not take its own bars for those years.
    Without ``vendor`` every edited date counts.
    """
    sql = """
        SELECT DISTINCT key_date FROM ops.operator_override
         WHERE target = 'daily_price' AND revoked_at IS NULL AND security_id = %s
    """
    params: list[Any] = [security_id]
    if vendor is not None:
        sql += f" AND NOT {_SPLIT_OF_ANOTHER_VENDOR}"
        params.append(vendor)
    return frozenset(r["key_date"] for r in db.fetchall(sql, params))


def _active_override(
    db: Database,
    *,
    security_id: int,
    target: str,
    action_type: Optional[str],
    key_date: date,
    operation: str,
) -> Optional[dict]:
    return db.fetchone(
        """
        SELECT override_id, note, created_by, created_at
          FROM ops.operator_override
         WHERE security_id = %s AND target = %s
           AND action_type IS NOT DISTINCT FROM %s
           AND key_date = %s AND operation = %s AND revoked_at IS NULL
        """,
        (security_id, target, action_type, key_date, operation),
    )


def delete_operator_action(
    db: Database,
    *,
    corporate_action_id: int,
    note: str,
    created_by: str,
    detail_extra: Optional[dict] = None,
    reason: str = DEFAULT_OVERRIDE_REASON,
) -> int:
    """Remove a corporate action and suppress its key. Returns the override id.

    Does not recompute adjustment factors: the caller does, once per security, after
    every edit in the batch has landed.
    """
    row = corporate_action_by_id(db, corporate_action_id)
    if row is None:
        raise OverrideRefused(f"No corporate action {corporate_action_id}.")
    if row["source"] == OPERATOR_SOURCE:
        added = _active_override(
            db,
            security_id=row["security_id"],
            target="corporate_action",
            action_type=row["action_type"],
            key_date=row["ex_date"],
            operation="add",
        )
        if added is not None:
            # Deleting it here would also suppress the key against the vendor,
            # which is not what undoing an addition means.
            raise OverrideRefused(
                f"Corporate action {corporate_action_id} was written by an operator "
                f"(override {added['override_id']}). Undo it with "
                f"`fafnir override revoke {added['override_id']}`."
            )
    override_id = _insert_override(
        db,
        security_id=row["security_id"],
        target="corporate_action",
        action_type=row["action_type"],
        key_date=row["ex_date"],
        operation="delete",
        detail={"row": _jsonable(row), **(detail_extra or {})},
        note=note,
        created_by=created_by,
        reason=reason,
    )
    db.execute(
        "DELETE FROM core.corporate_action WHERE corporate_action_id = %s",
        (corporate_action_id,),
    )
    return override_id


def add_operator_action(
    db: Database,
    *,
    security_id: int,
    action_type: str,
    ex_date: date,
    split_numerator: Optional[Decimal] = None,
    split_denominator: Optional[Decimal] = None,
    dividend_amount: Optional[Decimal] = None,
    currency: str = "USD",
    note: str,
    created_by: str,
    detail_extra: Optional[dict] = None,
    reason: str = DEFAULT_OVERRIDE_REASON,
    split_kind: str = SPLIT_KIND_SHARES,
) -> tuple[int, int]:
    """Write a corporate action the feed has wrong or missing.

    Returns ``(corporate_action_id, override_id)``. Refuses a key that already holds
    a row of the same kind -- delete that one first, so the record says what was
    replaced; a spin factor beside the date's share split is no clash (#392) -- and a
    future ex-date, for the reason the loader refuses one (see the module docstring of
    fafnir.ingest.corporate_actions). ``split_kind`` is a split's
    (:data:`SPLIT_KINDS`): ``spin_factor`` for a spin-off stored as a split.
    """
    if split_kind not in SPLIT_KINDS:
        raise OverrideRefused(f"Unknown split kind {split_kind!r}.")
    if split_kind != SPLIT_KIND_SHARES and action_type != "split":
        raise OverrideRefused("Only a split can be a spin factor.")
    if action_type == "split":
        if not (
            split_numerator
            and split_denominator
            and split_numerator > 0
            and split_denominator > 0
        ):
            raise OverrideRefused("A split needs a positive numerator and denominator.")
        dividend_amount = None
    elif action_type == "dividend":
        if dividend_amount is None or dividend_amount <= 0:
            raise OverrideRefused("A dividend needs a positive amount.")
        split_numerator = split_denominator = None
    else:
        raise OverrideRefused(f"Unknown action type {action_type!r}.")
    if ex_date > date.today():
        raise OverrideRefused(
            f"{ex_date} is in the future. A future ex-date back-adjusts today's "
            "prices for an event that has not happened; add it once it has gone ex."
        )
    # A share split and a spin factor may share an ex-date (0070, #392): only a row
    # of the same kind is in the way.
    existing = corporate_action_at(
        db,
        security_id=security_id,
        action_type=action_type,
        ex_date=ex_date,
        split_kind=split_kind,
    )
    if existing is not None:
        what = "spin factor" if split_kind == SPLIT_KIND_SPIN else action_type
        raise OverrideRefused(
            f"Security {security_id} already has a {what} on {ex_date} "
            f"(corporate action {existing['corporate_action_id']}, source "
            f"{existing['source']}). Delete it first with `fafnir actions delete`"
            + (
                ", or mark it a share split with `fafnir actions kind --shares` if "
                "it is the date's share change."
                if split_kind == SPLIT_KIND_SPIN
                else "."
            )
        )
    action_id = int(
        db.fetchval(
            """
            INSERT INTO core.corporate_action
                (security_id, action_type, ex_date, split_numerator,
                 split_denominator, dividend_amount, currency, source, split_kind,
                 loaded_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
            RETURNING corporate_action_id
            """,
            (
                security_id,
                action_type,
                ex_date,
                split_numerator,
                split_denominator,
                dividend_amount,
                currency,
                OPERATOR_SOURCE,
                split_kind,
            ),
        )
    )
    override_id = _insert_override(
        db,
        security_id=security_id,
        target="corporate_action",
        action_type=action_type,
        key_date=ex_date,
        operation="add",
        detail={
            "row": _jsonable(
                {
                    "corporate_action_id": action_id,
                    "split_numerator": split_numerator,
                    "split_denominator": split_denominator,
                    "dividend_amount": dividend_amount,
                    "currency": currency,
                    "split_kind": split_kind,
                }
            ),
            **(detail_extra or {}),
        },
        note=note,
        created_by=created_by,
        reason=reason,
    )
    return action_id, override_id


def redate_operator_action(
    db: Database,
    *,
    corporate_action_id: int,
    new_ex_date: date,
    note: str,
    created_by: str,
    reason: str = DEFAULT_OVERRIDE_REASON,
) -> tuple[int, int, int]:
    """Move a corporate action to another ex-date.

    A delete of the old key (suppressed, so the feed's misdated copy cannot return)
    and an operator row at the new one, each naming the other. Returns
    ``(new_corporate_action_id, delete_override_id, add_override_id)``.
    """
    import json

    row = corporate_action_by_id(db, corporate_action_id)
    if row is None:
        raise OverrideRefused(f"No corporate action {corporate_action_id}.")
    if row["ex_date"] == new_ex_date:
        raise OverrideRefused(
            f"Corporate action {corporate_action_id} is already on {new_ex_date}."
        )
    # Checked before anything is written, so a refusal leaves no half of the pair.
    if new_ex_date > date.today():
        raise OverrideRefused(
            f"{new_ex_date} is in the future. A future ex-date back-adjusts today's "
            "prices for an event that has not happened."
        )
    clash = corporate_action_at(
        db,
        security_id=row["security_id"],
        action_type=row["action_type"],
        ex_date=new_ex_date,
        split_kind=row["split_kind"],
    )
    if clash is not None:
        raise OverrideRefused(
            f"Security {row['security_id']} already has a {row['action_type']} on "
            f"{new_ex_date} (corporate action {clash['corporate_action_id']}). If "
            f"{corporate_action_id} is a duplicate of it, delete {corporate_action_id} "
            "instead of re-dating it."
        )
    delete_id = delete_operator_action(
        db,
        corporate_action_id=corporate_action_id,
        note=note,
        created_by=created_by,
        detail_extra={"redated_to": new_ex_date.isoformat()},
        reason=reason,
    )
    new_id, add_id = add_operator_action(
        db,
        security_id=row["security_id"],
        action_type=row["action_type"],
        ex_date=new_ex_date,
        split_numerator=row["split_numerator"],
        split_denominator=row["split_denominator"],
        dividend_amount=row["dividend_amount"],
        currency=row["currency"],
        note=note,
        created_by=created_by,
        detail_extra={
            "redated_from": row["ex_date"].isoformat(),
            "redated_from_override": delete_id,
        },
        reason=reason,
        split_kind=row["split_kind"],
    )
    db.execute(
        "UPDATE ops.operator_override SET detail = detail || %s WHERE override_id = %s",
        (json.dumps({"redated_to_override": add_id}), delete_id),
    )
    return new_id, delete_id, add_id


def delete_operator_bars(
    db: Database,
    *,
    security_id: int,
    trade_dates: Sequence[date],
    note: str,
    created_by: str,
    reason: str = DEFAULT_OVERRIDE_REASON,
) -> list[int]:
    """Remove bars and suppress their dates. Returns one override id per bar removed.

    A date with no stored bar is skipped rather than suppressed: there is nothing to
    record the removal of, and suppressing a date the vendor has never sent would be
    a decision nobody made.

    A bar an operator wrote (`prices shift|rescale`) is refused, for the reason
    `delete_operator_action` refuses an operator action: deleting it here would leave
    its edit half-undone. `fafnir override revoke` undoes the edit instead.
    """
    written = active_price_adds(db, security_id, trade_dates)
    if written:
        first = min(written)
        raise OverrideRefused(
            f"{len(written)} bar(s) of security {security_id} "
            f"({', '.join(str(d) for d in sorted(written)[:5])}"
            f"{', ...' if len(written) > 5 else ''}) were written by an operator "
            f"(edit {written[first]['edit']}). Undo the edit with "
            f"`fafnir override revoke {written[first]['edit']}`."
        )
    ids: list[int] = []
    for d in sorted(set(trade_dates)):
        bar = db.fetchone(
            """
            SELECT trade_date, open, high, low, close, volume, vwap, source,
                   ingestion_run_id, loaded_at
              FROM core.daily_price WHERE security_id = %s AND trade_date = %s
            """,
            (security_id, d),
        )
        if bar is None:
            continue
        ids.append(
            _insert_override(
                db,
                security_id=security_id,
                target="daily_price",
                action_type=None,
                key_date=d,
                operation="delete",
                detail={"row": _jsonable(bar)},
                note=note,
                created_by=created_by,
                reason=reason,
            )
        )
        db.execute(
            "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = %s",
            (security_id, d),
        )
    return ids


# ---------------------------------------------------------------------------
# Bar transforms: `fafnir prices shift|rescale` (migration 0026)
# ---------------------------------------------------------------------------
#: `prices shift`, `prices rescale`, `prices set` (one bar replaced from a cited
#: source, #297), and `prices unadjust-fund` (a fund's raw NAV rebuilt before the
#: seam where FMP's distribution-adjusted NAV ends, #381).
PRICE_TRANSFORM_KINDS = ("shift", "rescale", "set", "unadjust")

_BAR_COLUMNS = (
    "trade_date, open, high, low, close, volume, vwap, source, ingestion_run_id, "
    "loaded_at"
)


def stored_bars(
    db: Database, security_id: int, from_date: date, to_date: date
) -> list[dict]:
    """A security's stored bars in ``[from_date, to_date]``, every column, by date."""
    return db.fetchall(
        f"""
        SELECT {_BAR_COLUMNS} FROM core.daily_price
         WHERE security_id = %s AND trade_date BETWEEN %s AND %s
         ORDER BY trade_date
        """,
        (security_id, from_date, to_date),
    )


def active_price_adds(
    db: Database, security_id: int, trade_dates: Iterable[date]
) -> dict[date, dict]:
    """``{trade_date: {"override_id", "edit", "kind"}}`` for the operator-written bars
    among these dates -- the ones a vendor load, a delete or a second transform must
    leave alone."""
    dates = sorted(set(trade_dates))
    if not dates:
        return {}
    rows = db.fetchall(
        """
        SELECT key_date, override_id,
               (detail->'transform'->>'edit')::bigint AS edit,
               detail->'transform'->>'kind' AS kind
          FROM ops.operator_override
         WHERE security_id = %s AND target = 'daily_price' AND operation = 'add'
           AND revoked_at IS NULL AND key_date = ANY(%s)
        """,
        (security_id, dates),
    )
    return {
        r["key_date"]: {
            "override_id": int(r["override_id"]),
            "edit": int(r["edit"]) if r["edit"] is not None else None,
            "kind": r["kind"],
        }
        for r in rows
    }


def active_price_overrides_on(
    db: Database, security_id: int, trade_dates: Iterable[date]
) -> dict[date, list[dict]]:
    """Every active bar override on these dates, of either operation."""
    dates = sorted(set(trade_dates))
    if not dates:
        return {}
    out: dict[date, list[dict]] = {}
    for r in db.fetchall(
        """
        SELECT key_date, override_id, operation
          FROM ops.operator_override
         WHERE security_id = %s AND target = 'daily_price' AND revoked_at IS NULL
           AND key_date = ANY(%s)
         ORDER BY override_id
        """,
        (security_id, dates),
    ):
        out.setdefault(r["key_date"], []).append(dict(r))
    return out


def replace_operator_bars(
    db: Database,
    *,
    security_id: int,
    kind: str,
    params: dict,
    changes: Sequence[tuple[dict, dict]],
    note: str,
    created_by: str,
    reason: str = DEFAULT_OVERRIDE_REASON,
) -> tuple[int, list[int]]:
    """Replace vendor bars with transformed copies, recorded as one edit.

    ``changes`` pairs each stored bar (as :func:`stored_bars` returns it) with the row
    to write in its place -- same date for a rescale, another date for a shift. Every
    pair becomes a 'delete' override at the old date (the row as it stood) and an
    'add' at the new one (the row written, ``source = operator``), both carrying
    ``detail.transform`` with ``kind``, ``params``, the other half's id and ``edit``:
    the id of the edit's first override, which is how `override revoke` finds the
    rest. Returns ``(edit_id, override_ids)``.

    Validation is the caller's (fafnir.ingest.price_edits plans and checks every
    row); this writes what it is given. All old rows are removed before any new one
    is written, so a shift whose targets overlap its sources does not collide with
    itself on the primary key.
    """
    import json

    if kind not in PRICE_TRANSFORM_KINDS:
        raise OverrideRefused(f"Unknown bar transform {kind!r}.")
    _check_reason(reason)
    if not changes:
        raise OverrideRefused("No bars to replace.")
    olds = [old for old, _ in changes]
    news = [new for _, new in changes]
    if len({o["trade_date"] for o in olds}) != len(olds) or len(
        {n["trade_date"] for n in news}
    ) != len(news):
        raise OverrideRefused("Two bars of one edit share a date.")

    transform = {"kind": kind, **params}
    delete_rows = db.fetchall(
        """
        INSERT INTO ops.operator_override
            (security_id, target, action_type, key_date, operation, detail, note,
             created_by, reason)
        SELECT %s, 'daily_price', NULL, x.key_date, 'delete', x.detail, %s, %s, %s
          FROM jsonb_to_recordset(%s::jsonb) AS x(key_date date, detail jsonb)
         ORDER BY x.key_date
        RETURNING override_id, key_date
        """,
        (
            security_id,
            note,
            created_by,
            reason,
            json.dumps(
                [
                    {
                        "key_date": o["trade_date"].isoformat(),
                        "detail": {"row": _jsonable(o), "transform": transform},
                    }
                    for o in olds
                ],
                default=str,
            ),
        ),
    )
    delete_ids = {r["key_date"]: int(r["override_id"]) for r in delete_rows}
    edit_id = min(delete_ids.values())

    db.execute(
        "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = ANY(%s)",
        (security_id, [o["trade_date"] for o in olds]),
    )
    db.executemany(
        """
        INSERT INTO core.daily_price
            (security_id, trade_date, open, high, low, close, volume, vwap, source,
             ingestion_run_id, loaded_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, NULL, now())
        """,
        [
            (
                security_id,
                n["trade_date"],
                n["open"],
                n["high"],
                n["low"],
                n["close"],
                n["volume"],
                n.get("vwap"),
                OPERATOR_SOURCE,
            )
            for n in news
        ],
    )

    add_rows = db.fetchall(
        """
        INSERT INTO ops.operator_override
            (security_id, target, action_type, key_date, operation, detail, note,
             created_by, reason)
        SELECT %s, 'daily_price', NULL, x.key_date, 'add', x.detail, %s, %s, %s
          FROM jsonb_to_recordset(%s::jsonb) AS x(key_date date, detail jsonb)
         ORDER BY x.key_date
        RETURNING override_id, key_date
        """,
        (
            security_id,
            note,
            created_by,
            reason,
            json.dumps(
                [
                    {
                        "key_date": new["trade_date"].isoformat(),
                        "detail": {
                            "row": _jsonable(
                                {k: v for k, v in new.items() if k != "security_id"}
                            ),
                            "transform": {
                                **transform,
                                "edit": edit_id,
                                "from_date": old["trade_date"].isoformat(),
                                "from_override": delete_ids[old["trade_date"]],
                            },
                        },
                    }
                    for old, new in changes
                ],
                default=str,
            ),
        ),
    )
    add_ids = {r["key_date"]: int(r["override_id"]) for r in add_rows}
    db.execute(
        """
        UPDATE ops.operator_override o
           SET detail = jsonb_set(o.detail, '{transform}',
                                  (o.detail->'transform') || x.extra)
          FROM jsonb_to_recordset(%s::jsonb) AS x(override_id bigint, extra jsonb)
         WHERE o.override_id = x.override_id
        """,
        (
            json.dumps(
                [
                    {
                        "override_id": delete_ids[old["trade_date"]],
                        "extra": {
                            "edit": edit_id,
                            "to_date": new["trade_date"].isoformat(),
                            "to_override": add_ids[new["trade_date"]],
                        },
                    }
                    for old, new in changes
                ]
            ),
        ),
    )
    return edit_id, sorted([*delete_ids.values(), *add_ids.values()])


def override_by_id(db: Database, override_id: int) -> Optional[dict]:
    return db.fetchone(
        "SELECT * FROM ops.operator_override WHERE override_id = %s", (override_id,)
    )


def price_edit_of(override: dict) -> Optional[int]:
    """The edit a bar-transform override belongs to, or None for any other override."""
    if override.get("target") != "daily_price":
        return None
    transform = (override.get("detail") or {}).get("transform")
    if not transform or transform.get("edit") is None:
        return None
    return int(transform["edit"])


def price_edit_overrides(
    db: Database, *, security_id: int, edit_id: int, include_revoked: bool = False
) -> list[dict]:
    """Every override of one bar-transform edit, oldest first."""
    return db.fetchall(
        f"""
        SELECT * FROM ops.operator_override
         WHERE security_id = %s AND target = 'daily_price'
           AND (detail->'transform'->>'edit')::bigint = %s
           {'' if include_revoked else 'AND revoked_at IS NULL'}
         ORDER BY override_id
        """,
        (security_id, edit_id),
    )


def mark_action_override_edit(
    db: Database,
    *,
    override_ids: Sequence[int],
    edit_id: int,
    kind: str,
    days: int,
) -> None:
    """Join a re-dated corporate action's override pair to the bar edit that moved it,
    so `override revoke` takes the action back with the bars."""
    import json

    db.execute(
        "UPDATE ops.operator_override SET detail = detail || %s "
        "WHERE override_id = ANY(%s)",
        (
            json.dumps({"transform": {"kind": kind, "edit": edit_id, "days": days}}),
            [int(o) for o in override_ids],
        ),
    )


def price_edit_action_overrides(
    db: Database, *, security_id: int, edit_id: int
) -> list[dict]:
    """The corporate-action overrides of one bar edit, oldest first."""
    return db.fetchall(
        """
        SELECT * FROM ops.operator_override
         WHERE security_id = %s AND target = 'corporate_action'
           AND (detail->'transform'->>'edit')::bigint = %s
           AND revoked_at IS NULL
         ORDER BY override_id
        """,
        (security_id, edit_id),
    )


def revoke_price_edit(
    db: Database, *, security_id: int, edit_id: int, note: str, revoked_by: str
) -> list[dict]:
    """Undo a whole `prices shift|rescale` edit, restoring the vendor bars it replaced.

    Unlike revoking a plain 'delete', this writes the removed rows back. A plain delete
    removed a bar the operator judged worthless, so leaving the key for the vendor to
    refill is the undo. A transform removed a bar only to put a corrected copy of it
    in its place; lifting the suppression without restoring the original would turn
    the undo into a deletion of the history, and the vendor overlap never re-reads an
    old window to refill it. The restored row is the vendor's own, as it stood, so a
    later load of that key writes the same values over it -- there is no second,
    competing version.

    The operator bars are removed first and the originals written after, so a shift
    whose targets overlap its sources restores cleanly. A key another edit has since
    written a bar onto is refused rather than overwritten. Returns the overrides
    revoked. Adjustment factors are the caller's to recompute.
    """
    rows = price_edit_overrides(db, security_id=security_id, edit_id=edit_id)
    if not rows:
        raise OverrideRefused(
            f"No active overrides of bar edit {edit_id} on security {security_id}."
        )
    adds = [r for r in rows if r["operation"] == "add"]
    deletes = [r for r in rows if r["operation"] == "delete"]
    db.execute(
        """
        DELETE FROM core.daily_price
         WHERE security_id = %s AND trade_date = ANY(%s) AND source = %s
        """,
        (security_id, [r["key_date"] for r in adds], OPERATOR_SOURCE),
    )
    restore_dates = [r["key_date"] for r in deletes]
    blocking = db.fetchall(
        """
        SELECT trade_date, source FROM core.daily_price
         WHERE security_id = %s AND trade_date = ANY(%s)
         ORDER BY trade_date
        """,
        (security_id, restore_dates),
    )
    if blocking:
        raise OverrideRefused(
            f"Cannot restore {len(blocking)} bar(s) of edit {edit_id}: security "
            f"{security_id} already has a bar on "
            f"{', '.join(str(b['trade_date']) for b in blocking[:5])}"
            f"{', ...' if len(blocking) > 5 else ''} (source "
            f"{blocking[0]['source']}). Revoke the edit that wrote it first."
        )
    db.executemany(
        """
        INSERT INTO core.daily_price
            (security_id, trade_date, open, high, low, close, volume, vwap, source,
             ingestion_run_id, loaded_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        [
            (
                security_id,
                r["detail"]["row"]["trade_date"],
                r["detail"]["row"]["open"],
                r["detail"]["row"]["high"],
                r["detail"]["row"]["low"],
                r["detail"]["row"]["close"],
                r["detail"]["row"].get("volume", 0),
                r["detail"]["row"].get("vwap"),
                r["detail"]["row"].get("source") or "fmp",
                r["detail"]["row"].get("ingestion_run_id"),
                r["detail"]["row"].get("loaded_at") or datetime.now().isoformat(),
            )
            for r in deletes
        ],
    )
    # A `--with-actions` shift re-dated corporate actions in the same command. They
    # are part of the edit, so they come back with it: leaving them behind put the
    # action a day away from the bars it adjusts, kept the true ex-date suppressed
    # against `ingest actions`, and left the wrong date baked into
    # core.adjustment_factor.
    action_rows = price_edit_action_overrides(
        db, security_id=security_id, edit_id=edit_id
    )
    for r in [a for a in action_rows if a["operation"] == "add"]:
        _delete_operator_add(
            db,
            security_id=security_id,
            action_type=r["action_type"],
            key_date=r["key_date"],
            detail=r["detail"],
        )
    for r in [a for a in action_rows if a["operation"] == "delete"]:
        row = (r["detail"] or {}).get("row") or {}
        db.execute(
            """
            INSERT INTO core.corporate_action
                (security_id, action_type, ex_date, record_date, payment_date,
                 declaration_date, split_numerator, split_denominator,
                 dividend_amount, currency, source, ingestion_run_id, loaded_at,
                 split_kind)
            VALUES (%s,%s,%s,%s,%s,%s,%s::numeric,%s::numeric,%s::numeric,%s,%s,%s,
                    COALESCE(%s::timestamptz, now()), %s)
            ON CONFLICT (security_id, action_type, ex_date, split_kind) DO NOTHING
            """,
            (
                security_id,
                r["action_type"],
                r["key_date"],
                row.get("record_date"),
                row.get("payment_date"),
                row.get("declaration_date"),
                row.get("split_numerator"),
                row.get("split_denominator"),
                row.get("dividend_amount"),
                row.get("currency") or "USD",
                row.get("source") or "fmp",
                row.get("ingestion_run_id"),
                row.get("loaded_at"),
                row.get("split_kind") or SPLIT_KIND_SHARES,
            ),
        )
    db.execute(
        """
        UPDATE ops.operator_override
           SET revoked_at = now(), revoked_by = %s, revoked_note = %s
         WHERE override_id = ANY(%s)
        """,
        (
            revoked_by,
            note,
            [int(r["override_id"]) for r in rows]
            + [int(r["override_id"]) for r in action_rows],
        ),
    )
    return rows + action_rows


def list_operator_overrides(
    db: Database,
    *,
    security_id: Optional[int] = None,
    include_revoked: bool = False,
) -> list[dict]:
    clauses, params = ["TRUE"], []
    if security_id is not None:
        clauses.append("o.security_id = %s")
        params.append(security_id)
    if not include_revoked:
        clauses.append("o.revoked_at IS NULL")
    return db.fetchall(
        f"""
        SELECT o.override_id, o.security_id, s.primary_symbol, o.target,
               o.action_type, o.key_date, o.operation, o.detail, o.note,
               o.reason, o.created_by, o.created_at, o.revoked_at, o.revoked_by,
               o.revoked_note
          FROM ops.operator_override o
          LEFT JOIN core.security s USING (security_id)
         WHERE {' AND '.join(clauses)}
         ORDER BY o.override_id
        """,
        params,
    )


def _delete_operator_add(
    db: Database, *, security_id: int, action_type: str, key_date: date, detail
) -> int:
    """Remove the operator's row an 'add' override wrote. Returns the rows removed.

    By the id the add recorded, when it still names a row at that key: an ex-date
    can hold two operator rows, a share split and a spin factor (0070, #392), and
    undoing one must leave the other. An add recorded without an id, or whose row
    has since been re-written under another, removes the operator's rows at the
    key, as before 0070.
    """
    row_id = ((detail or {}).get("row") or {}).get("corporate_action_id")
    if row_id is not None:
        removed = db.execute(
            """
            DELETE FROM core.corporate_action
             WHERE corporate_action_id = %s AND security_id = %s
               AND action_type = %s AND ex_date = %s AND source = %s
            """,
            (int(row_id), security_id, action_type, key_date, OPERATOR_SOURCE),
        )
        if removed:
            return removed
    return db.execute(
        """
        DELETE FROM core.corporate_action
         WHERE security_id = %s AND action_type = %s AND ex_date = %s
           AND source = %s
        """,
        (security_id, action_type, key_date, OPERATOR_SOURCE),
    )


def revoke_operator_override(
    db: Database, *, override_id: int, note: str, revoked_by: str
) -> dict:
    """Undo one edit, keeping its record. Returns the override as it stood.

    Revoking a 'delete' only lifts the suppression: the removed row is not written
    back, because the next load writes whatever the vendor serves for that key and a
    restored copy would be a second, competing version of it. Revoking an 'add'
    removes the operator's row. Adjustment factors are the caller's to recompute.
    """
    row = db.fetchone(
        "SELECT * FROM ops.operator_override WHERE override_id = %s", (override_id,)
    )
    if row is None:
        raise OverrideRefused(f"No override {override_id}.")
    if row["revoked_at"] is not None:
        raise OverrideRefused(
            f"Override {override_id} was already revoked by {row['revoked_by']} "
            f"at {row['revoked_at']}."
        )
    edit = price_edit_of(row)
    if edit is not None:
        # One half of a re-dated or re-scaled bar. Revoking it alone would either
        # strand the operator's bar without its record or lift the suppression under
        # it; the edit is undone whole, by revoke_price_edit.
        raise OverrideRefused(
            f"Override {override_id} is part of bar edit {edit} "
            f"({row['detail']['transform'].get('kind')}); it is undone as a whole with "
            "revoke_price_edit (`fafnir override revoke` does this for you)."
        )
    split = (row["detail"] or {}).get("split")
    if split:
        # One key of a history split. Revoking it alone lifts the suppression while
        # the destination keeps its copy, so the next load of the ticker's full
        # history puts the vendor's row back on the source and the same session is
        # then held by two securities. `--undo` reads the active split markers, so it
        # can no longer see this key to put it right either. A split is undone whole.
        src, dest = split.get("source_security_id"), split.get(
            "destination_security_id"
        )
        raise OverrideRefused(
            f"Override {override_id} is one key of the history split that moved "
            f"security {src}'s history to {dest}; revoking it alone would leave the "
            "same session on both securities. Undo the split as a whole: "
            f"`fafnir security split-history --security-id {src} "
            f"--into-security-id {dest} --undo -m '<why>'`."
        )
    if row["operation"] == "add":
        if row["target"] == "daily_price":
            # Only reachable from a row written before 0026 required an `edit`, or by
            # hand. The branch below deletes a corporate action, so taking it would
            # report the operator's bar removed, remove nothing, and then revoke the
            # override that was recording and protecting the bar.
            raise OverrideRefused(
                f"Override {override_id} adds a bar but names no edit, so there is "
                "nothing to undo it against. Remove the bar with `fafnir prices "
                "delete` if it should not be there, and report the override: a bar "
                "add is written only by `prices shift|rescale`, which always names "
                "its edit."
            )
        _delete_operator_add(
            db,
            security_id=row["security_id"],
            action_type=row["action_type"],
            key_date=row["key_date"],
            detail=row["detail"],
        )
    db.execute(
        """
        UPDATE ops.operator_override
           SET revoked_at = now(), revoked_by = %s, revoked_note = %s
         WHERE override_id = %s
        """,
        (revoked_by, note, override_id),
    )
    return row


def overrides_for_reason(
    db: Database,
    *,
    override_ids: Sequence[int] = (),
    security_id: Optional[int] = None,
    target: Optional[str] = None,
    created_on: Optional[date] = None,
) -> list[dict]:
    """The overrides `fafnir override set-reason` would touch, oldest first.

    By id (any state, so a revoked edit can still be re-described), or by security,
    narrowed by target and the day it was made (active ones only). A filter without
    a security is refused by the caller: re-describing every override in the
    warehouse is not a thing anyone means.
    """
    if override_ids:
        return db.fetchall(
            """
            SELECT override_id, security_id, target, action_type, key_date,
                   operation, reason, created_at, revoked_at
              FROM ops.operator_override
             WHERE override_id = ANY(%s)
             ORDER BY override_id
            """,
            ([int(i) for i in override_ids],),
        )
    if security_id is None:
        raise ValueError("select overrides by id, or by --security-id")
    return db.fetchall(
        """
        SELECT override_id, security_id, target, action_type, key_date,
               operation, reason, created_at, revoked_at
          FROM ops.operator_override
         WHERE security_id = %s AND revoked_at IS NULL
           AND (%s::text IS NULL OR target = %s::text)
           AND (%s::date IS NULL OR created_at::date = %s::date)
         ORDER BY override_id
        """,
        (security_id, target, target, created_on, created_on),
    )


def set_override_reason(
    db: Database,
    *,
    override_ids: Sequence[int],
    reason: str,
    note: str,
    set_by: str,
) -> list[int]:
    """Re-describe why overrides were made. Returns the ids whose reason changed.

    Only ``reason`` changes. The original note stays as it was, and the change is
    appended to ``detail.reason_history`` -- from, to, the note, who and when -- so
    the record still says what the operator thought at the time. A row already
    carrying ``reason`` is left alone.
    """
    _check_reason(reason)
    if not (note and note.strip()):
        raise OverrideRefused("A reason change needs a note: it is the whole record.")
    rows = db.fetchall(
        """
        UPDATE ops.operator_override
           SET detail = jsonb_set(
                   detail, '{reason_history}',
                   COALESCE(detail->'reason_history', '[]'::jsonb)
                   || jsonb_build_array(jsonb_build_object(
                          'from', reason, 'to', %s::text, 'note', %s::text,
                          'by', %s::text, 'at', now()))),
               reason = %s
         WHERE override_id = ANY(%s) AND reason <> %s
        RETURNING override_id
        """,
        (reason, note, set_by, reason, [int(i) for i in override_ids], reason),
    )
    return sorted(int(r["override_id"]) for r in rows)


# ---------------------------------------------------------------------------
# Splitting a security's history: two issuers on one row
# ---------------------------------------------------------------------------
#
# The vendor serves a ticker's whole history, so a ticker that has been reused
# arrives as one continuous series: Sotheby's 2003-2019 and a SPAC listed in 2026,
# both on BID. The price loader resolves the ticker to the one security that holds
# it and stores everything there. `security merge` is the repair for one instrument
# held on two rows; this is the opposite repair, for two instruments held on one.
#
# A split moves a date range of bars and corporate actions to another security and
# leaves an active 'delete' override (0025) on the source for every key it moved,
# so the next load of the ticker's full history sets the vendor's copy aside instead
# of putting it back. Each of those overrides carries a `split` marker in `detail`
# naming both securities, which is what the undo reads.
#
# The destination is either an existing security (the old issuer is already held
# elsewhere) or a row minted here with source = 'operator'. An operator-minted
# security is never fed by the FMP loaders -- see fmp_fed -- because the
# ticker it carries now belongs to someone else: a per-symbol pull for it would
# fetch the new issuer's history into the old issuer's row.

# Which securities the FMP loaders feed (ADR 0015 §2): the ones FMP minted, and only
# those. FMP keys its history by ticker and serves a ticker's whole history whoever
# used it (data-semantics §14), so a pull into any other security writes another
# issuer's bars into it: an operator-minted one holds a history split off a ticker
# FMP has since given to someone else, and one another vendor minted (a Sharadar dead
# issuer) shares a ticker with whoever trades under it today. Every FMP universe,
# per-symbol guard and FMP-only ticker check applies this predicate.
#
# And not once another vendor feeds it (#98): `fafnir vendor feed` gives a security
# a feeding link (is_feed) in core.security_vendor_xref, and from then that vendor
# loads its new rows, not FMP. ADR 0015 §2 allows one feeding vendor per security.
FMP_SOURCE = "fmp"
#: The securities FMP minted, fed or not: what the duplicate-identity check and
#: `security dedupe` look among, since FMP minting two rows for one ticker is a
#: duplicate whichever vendor feeds them now.
FMP_MINTED_SECURITY = f"source = '{FMP_SOURCE}'"


def fmp_fed(alias: str = "core.security.") -> str:
    """The predicate for the securities FMP feeds: minted by FMP, and with no
    feeding link to another vendor. ``alias`` qualifies ``core.security``'s columns
    (``"s."``); the default suits an unaliased ``FROM core.security``."""
    return (
        f"({alias}source = '{FMP_SOURCE}' AND NOT EXISTS ("
        "SELECT 1 FROM core.security_vendor_xref fx "
        f"WHERE fx.security_id = {alias}security_id "
        "AND fx.is_feed AND fx.valid_to IS NULL))"
    )


#: Vendors whose feed is an explicit link in core.security_vendor_xref (#55).
LINKED_VENDORS = ("sharadar", "tiingo")

# A security with a bar this recent stays in the nightly universe even when the
# vendor calls it inactive (ADR 0014).
RECENT_BAR_DAYS = 30


def nightly_universe(alias: str = "") -> str:
    """The securities a nightly load polls: listed, and either actively trading or
    with a bar in the last :data:`RECENT_BAR_DAYS` days.

    Not ``is_actively_trading`` alone. The nightly security-master load copies the
    vendor's ``isActivelyTrading`` onto every listed row, and FMP called ET, SUN and
    four others inactive on the NYSE the week they moved to TXSE, while quoting
    their prices. Polling only active rows would have frozen them even had the
    delisting sweep never fired. A security the vendor has served no bar for in
    thirty days drops out, so a real wind-down stops being polled. The
    ``trade_date`` bound also keeps the probe to the partitions it needs.

    ``alias`` qualifies the columns, e.g. ``"s."``.
    """
    return (
        f"{alias}delisted_date IS NULL AND ({alias}is_actively_trading"
        " OR EXISTS (SELECT 1 FROM core.daily_price recent_bar"
        f" WHERE recent_bar.security_id = {alias or 'core.security.'}security_id"
        f" AND recent_bar.trade_date >= current_date - {RECENT_BAR_DAYS}))"
    )


# What counts as the date a DQ flag is about. The per-session checks key on
# trade_date, stale on last_date, the price loader's quarantines on date.
_FLAG_DATE_SQL = (
    "(CASE WHEN COALESCE(f.record_key->>'trade_date', f.record_key->>'date', "
    "f.record_key->>'last_date') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' "
    "THEN COALESCE(f.record_key->>'trade_date', f.record_key->>'date', "
    "f.record_key->>'last_date')::date END)"
)

_SPLIT_PRICE_FIELDS = ("open", "high", "low", "close")
_SPLIT_VOLUME_FIELDS = ("volume", "vwap")


def _bar_field(value) -> Optional[Decimal]:
    """A bar field as a comparable number, NULL-safe. NULL is not zero: a vendor that
    sends no vwap and one that sends 0 disagree, and neither is the other's copy."""
    return None if value is None else Decimal(str(value))


_SPLIT_ACTION_FIELDS = (
    "split_numerator",
    "split_denominator",
    "dividend_amount",
    "currency",
)


def is_fed_by(db: Database, security_id: int, vendor: str) -> bool:
    """True when ``vendor``'s loaders may write this security's new rows (ADR 0015 §2).

    FMP feeds the securities it minted that no other vendor feeds
    (:func:`fmp_fed`). Any other vendor
    feeds the securities with an open link to it in ``core.security_vendor_xref``
    whose ``is_feed`` is true (#55); the table allows one such feeding link per
    security. An unknown ``security_id`` is fed by nobody, and so is an
    operator-minted one unless a link says otherwise.
    """
    if vendor == FMP_SOURCE:
        return bool(
            db.fetchval(
                f"SELECT {fmp_fed()} FROM core.security WHERE security_id = %s",
                (security_id,),
            )
        )
    if vendor not in LINKED_VENDORS:
        raise ValueError(f"unknown vendor {vendor!r}: expected one of {LINKED_VENDORS}")
    return bool(
        db.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM core.security_vendor_xref
                 WHERE security_id = %s AND vendor = %s
                   AND is_feed AND valid_to IS NULL)
            """,
            (security_id, vendor),
        )
    )


def fmp_price_universe(db: Database, *, include_inactive: bool = False) -> list[str]:
    """The tickers `fafnir ingest prices` pulls when no ``--symbols`` are given.

    Securities FMP feeds (:func:`fmp_fed`), in ``security_id`` order. The
    nightly run wants the trading names only (:func:`nightly_universe`, ADR 0014); a
    historical backfill passes ``include_inactive``, since a universe of survivors is
    what makes a history survivorship-biased. Even then a security another vendor
    minted stays out: FMP would fill it with whoever trades under its ticker today.
    """
    where = "" if include_inactive else f"AND {nightly_universe()} "
    return [
        r["primary_symbol"]
        for r in db.fetchall(
            f"SELECT primary_symbol FROM core.security WHERE {fmp_fed()} "
            f"{where}ORDER BY security_id"
        )
    ]


# The frozen-feed marker (ADR 0020, migration 0045). A security nothing feeds any
# more still trades; the warehouse's copy of it stops at feed_frozen_on. The
# freshness check, its recheck, `dq compare` and dorq's stale-feed drop all read the
# marker, so a frozen security is never stale. `security freeze --unfed` stamps the
# securities FMP alone fed once [general] fmp_secondary is false; `security thaw`,
# `vendor feed` and a feeding link clear it.
UNFED_FREEZE_NOTE = "fmp_secondary=false: no vendor feeds this security"


def unfed_securities(db: Database) -> list[dict]:
    """The securities nothing feeds that are not marked frozen yet: FMP's
    (:func:`fmp_fed`), in the nightly universe, with their last bar. What
    `security freeze --unfed` would stamp; empty once they are all marked."""
    return db.fetchall(f"""
        SELECT s.security_id, s.primary_symbol, s.company_name, s.is_fund,
               (SELECT max(p.trade_date) FROM core.daily_price p
                 WHERE p.security_id = s.security_id) AS last_bar
          FROM core.security s
         WHERE {fmp_fed("s.")} AND {nightly_universe("s.")}
           AND s.feed_frozen_on IS NULL
         ORDER BY s.security_id
        """)


def freeze_feed(db: Database, security_ids: Sequence[int], *, note: str) -> list[int]:
    """Mark ``security_ids`` frozen on their last bar's date (today, for one with no
    bars), with ``note``; those already marked are left as they are. Returns the
    ids marked."""
    if not security_ids:
        return []
    rows = db.fetchall(
        """
        UPDATE core.security s
           SET feed_frozen_on = COALESCE(
                   (SELECT max(p.trade_date) FROM core.daily_price p
                     WHERE p.security_id = s.security_id),
                   current_date),
               feed_frozen_note = %s
         WHERE s.security_id = ANY(%s) AND s.feed_frozen_on IS NULL
        RETURNING s.security_id
        """,
        (note, list(security_ids)),
    )
    return [int(r["security_id"]) for r in rows]


def frozen_securities(
    db: Database,
    *,
    note: Optional[str] = None,
    security_ids: Optional[Sequence[int]] = None,
) -> list[dict]:
    """The securities marked frozen: all of them, those with ``note``, or those
    among ``security_ids``."""
    return db.fetchall(
        """
        SELECT security_id, primary_symbol, company_name, is_fund,
               feed_frozen_on, feed_frozen_note
          FROM core.security
         WHERE feed_frozen_on IS NOT NULL
           AND (%s::text IS NULL OR feed_frozen_note = %s)
           AND (%s::bigint[] IS NULL OR security_id = ANY(%s::bigint[]))
         ORDER BY security_id
        """,
        (
            note,
            note,
            list(security_ids) if security_ids is not None else None,
            list(security_ids) if security_ids is not None else None,
        ),
    )


def thaw_feed(db: Database, security_ids: Sequence[int]) -> list[int]:
    """Clear the frozen-feed marker on ``security_ids``. Returns the ids that were
    marked."""
    if not security_ids:
        return []
    rows = db.fetchall(
        """
        UPDATE core.security
           SET feed_frozen_on = NULL, feed_frozen_note = NULL
         WHERE security_id = ANY(%s) AND feed_frozen_on IS NOT NULL
        RETURNING security_id
        """,
        (list(security_ids),),
    )
    return [int(r["security_id"]) for r in rows]


def is_operator_security(db: Database, security_id: int) -> bool:
    """True for a security minted by `security split-history`, which no loader feeds."""
    return bool(
        db.fetchval(
            "SELECT source = %s FROM core.security WHERE security_id = %s",
            (OPERATOR_SOURCE, security_id),
        )
    )


class SplitPlan(NamedTuple):
    """What a history split would move, read before anything is written.

    ``new_security`` is the identity to mint (a dict of core.security columns) when
    the destination does not exist yet; ``destination_id`` is None in that case.
    """

    source_id: int
    source_symbol: str
    destination_id: Optional[int]
    destination_symbol: str
    new_security: Optional[dict]
    first_date: date
    last_date: date
    bars: list[dict]
    restorable: list[dict]
    actions: list[dict]
    duplicate_bar_dates: list[date]
    duplicate_action_keys: list[tuple[str, date]]
    flags: int
    bars_kept_before: Optional[dict]
    bars_kept_after: Optional[dict]
    remaining_bars: int

    @property
    def moves_anything(self) -> bool:
        return bool(self.bars or self.restorable or self.actions)


class SplitReport(NamedTuple):
    plan: SplitPlan
    destination_id: int
    bars_moved: int
    bars_restored: int
    bars_duplicate: int
    actions_moved: int
    actions_duplicate: int
    flags_moved: int
    flags_dropped: int
    override_ids: list[int]


class UnsplitReport(NamedTuple):
    source_id: int
    destination_id: int
    bars_returned: int
    bars_unrestored: int
    actions_returned: int
    flags_returned: int
    destination_deleted: bool


def _split_marker(source_id: int, destination_id: int, kind: str) -> dict:
    return {
        "split": {
            "source_security_id": source_id,
            "destination_security_id": destination_id,
            "kind": kind,
        }
    }


def _refuse_keys_already_overridden(
    db: Database,
    *,
    source_id: int,
    bar_dates: Sequence[date],
    action_keys: Sequence[tuple[str, date]],
) -> None:
    """Refuse a split over a key that already holds an active 'delete' override.

    Named by date, and with the remedy that fits: a bar edit (0026) is revoked whole,
    anything else one override at a time.
    """
    rows = db.fetchall(
        """
        SELECT override_id, target, action_type, key_date,
               (detail ? 'transform') AS is_edit,
               detail->'transform'->>'edit' AS edit
          FROM ops.operator_override
         WHERE security_id = %s AND revoked_at IS NULL AND operation = 'delete'
           AND (
                (target = 'daily_price' AND key_date = ANY(%s))
             OR (target = 'corporate_action'
                 AND (action_type, key_date) IN (
                     SELECT t.a, t.d
                       FROM unnest(%s::text[], %s::date[]) AS t(a, d)))
               )
         ORDER BY key_date, target
        """,
        (
            source_id,
            list(bar_dates),
            [t for t, _ in action_keys],
            [d for _, d in action_keys],
        ),
    )
    if not rows:
        return
    edits = sorted({r["edit"] for r in rows if r["is_edit"] and r["edit"]})
    named = ", ".join(
        f"{r['key_date']}"
        + (f" ({r['action_type']})" if r["action_type"] else "")
        + f" [override {r['override_id']}]"
        for r in rows[:8]
    )
    more = "" if len(rows) <= 8 else f" (and {len(rows) - 8} more)"
    if edits:
        remedy = (
            "Those written by `prices shift|rescale` are revoked whole -- "
            f"`fafnir override revoke <any id of edit {', '.join(edits)}>`. "
        )
    else:
        remedy = ""
    raise OverrideRefused(
        f"{len(rows)} key(s) of security {source_id} in this range already carry an "
        f"active operator 'delete' while still holding a row: {named}{more}. Moving "
        "one would write a second suppression at the same key. "
        + remedy
        + "Revoke the override (`fafnir override revoke <id>`), or choose a range "
        "that does not cover these keys."
    )


def plan_history_split(
    db: Database,
    *,
    source_id: int,
    to_date: date,
    from_date: Optional[date] = None,
    destination_id: Optional[int] = None,
    new_symbol: Optional[str] = None,
    new_name: Optional[str] = None,
    exchange_code: Optional[str] = None,
    asset_type: str = "equity",
    delisted_date: Optional[date] = None,
    restore_deleted: bool = False,
) -> SplitPlan:
    """Everything a split would do, and every reason it must not happen.

    Writes nothing. Raises :class:`OverrideRefused` for a split that cannot be made
    safely; the collision checks against an existing destination are part of that,
    so the plan an operator approves is the check that runs.
    """
    src = db.fetchone(
        "SELECT security_id, primary_symbol, exchange_code, source "
        "FROM core.security WHERE security_id = %s",
        (source_id,),
    )
    if src is None:
        raise OverrideRefused(f"No such security: {source_id}")
    if (destination_id is None) == (new_symbol is None):
        raise OverrideRefused(
            "Give exactly one destination: an existing security, or a new symbol."
        )
    if destination_id is not None and destination_id == source_id:
        raise OverrideRefused("The destination is the source security.")
    if to_date >= date.today():
        raise OverrideRefused(
            f"{to_date} is not in the past. A split moves a finished history; the "
            "source keeps trading under its ticker."
        )
    if from_date is not None and from_date > to_date:
        raise OverrideRefused(f"--from {from_date} is after --to {to_date}.")
    lo = from_date or date(1900, 1, 1)

    dest_row = None
    if destination_id is not None:
        dest_row = db.fetchone(
            "SELECT security_id, primary_symbol FROM core.security "
            "WHERE security_id = %s",
            (destination_id,),
        )
        if dest_row is None:
            raise OverrideRefused(f"No such security: {destination_id}")
    else:
        new_symbol = (new_symbol or "").strip().upper()
        if not new_symbol:
            raise OverrideRefused("A new security needs a symbol.")
        if not (new_name or "").strip():
            raise OverrideRefused(
                "A new security needs a name: it is what tells the two issuers apart."
            )

    already = db.fetchval(
        """
        SELECT count(*) FROM ops.operator_override
         WHERE security_id = %s AND revoked_at IS NULL AND detail ? 'split'
           AND key_date BETWEEN %s AND %s
        """,
        (source_id, lo, to_date),
    )
    if already:
        raise OverrideRefused(
            f"{already} key(s) of security {source_id} in this range were already "
            "split off. Undo that split first, or choose a range that does not "
            "overlap it."
        )

    bars = db.fetchall(
        """
        SELECT trade_date, open, high, low, close, volume, vwap, source,
               ingestion_run_id, loaded_at
          FROM core.daily_price
         WHERE security_id = %s AND trade_date BETWEEN %s AND %s
         ORDER BY trade_date
        """,
        (source_id, lo, to_date),
    )
    actions = db.fetchall(
        """
        SELECT corporate_action_id, action_type, ex_date, record_date, payment_date,
               declaration_date, split_numerator, split_denominator,
               dividend_amount, currency, source, ingestion_run_id, loaded_at,
               split_kind
          FROM core.corporate_action
         WHERE security_id = %s AND ex_date BETWEEN %s AND %s
         ORDER BY ex_date, action_type
        """,
        (source_id, lo, to_date),
    )
    restorable: list[dict] = []
    if restore_deleted:
        stored = {b["trade_date"] for b in bars}
        for o in db.fetchall(
            """
            SELECT override_id, key_date, detail FROM ops.operator_override
             WHERE security_id = %s AND target = 'daily_price'
               AND operation = 'delete' AND revoked_at IS NULL
               AND key_date BETWEEN %s AND %s
             ORDER BY key_date
            """,
            (source_id, lo, to_date),
        ):
            row = (o["detail"] or {}).get("row")
            if row and o["key_date"] not in stored:
                restorable.append(
                    {"override_id": int(o["override_id"]), "row": row, **row}
                )

    remaining = int(
        db.fetchval(
            "SELECT count(*) FROM core.daily_price WHERE security_id = %s",
            (source_id,),
        )
    ) - len(bars)
    if bars and remaining == 0:
        raise OverrideRefused(
            f"Every bar security {source_id} holds is in this range. That is one "
            "instrument under the wrong row -- `security merge` -- or a rename, not "
            "two issuers to separate."
        )

    dates = [b["trade_date"] for b in bars] + [
        date.fromisoformat(str(r["trade_date"])[:10]) for r in restorable
    ]
    action_dates = [a["ex_date"] for a in actions]
    if not dates and not action_dates:
        raise OverrideRefused(
            f"Security {source_id} has nothing between {lo} and {to_date} to move."
        )
    first = min(dates + action_dates)
    last = max(dates + action_dates)

    # Every key the split moves gets a fresh 'delete' override on the source. A key
    # that already carries an active one collides with ux_operator_override_active,
    # and the split dies mid-transaction on a psycopg UniqueViolation rather than
    # refusing. Two routes reach that state, and both are ordinary:
    #   * `actions delete` then `actions add` -- the documented way to replace a wrong
    #     vendor row, which leaves a 'delete' override under a live operator row;
    #   * `prices shift|rescale` (0026), whose 'delete' of the vendor's bar sits under
    #     the operator's replacement.
    # A restorable key is not one of these: it reuses its own override rather than
    # writing a second, which is why only stored rows are checked here.
    _refuse_keys_already_overridden(
        db,
        source_id=source_id,
        bar_dates=[b["trade_date"] for b in bars],
        action_keys=[(a["action_type"], a["ex_date"]) for a in actions],
    )

    duplicate_bar_dates: list[date] = []
    duplicate_action_keys: list[tuple[str, date]] = []
    if destination_id is not None:
        theirs = {
            r["trade_date"]: r
            for r in db.fetchall(
                """
                SELECT trade_date, open, high, low, close, volume, vwap
                  FROM core.daily_price
                 WHERE security_id = %s AND trade_date = ANY(%s)
                """,
                (destination_id, dates),
            )
        }
        ours = {b["trade_date"]: b for b in bars}
        ours.update(
            {date.fromisoformat(str(r["trade_date"])[:10]): r for r in restorable}
        )
        clashes = []
        for d, t in sorted(theirs.items()):
            mine = ours[d]
            differs = [
                f
                for f in _SPLIT_PRICE_FIELDS
                if t[f] is None
                or mine.get(f) is None
                or Decimal(str(t[f])) != Decimal(str(mine[f]))
            ]
            # volume and vwap decide it too. A session the destination holds with a
            # different volume is not "already held identically": calling it a
            # duplicate deletes the source's row and keeps the destination's, so the
            # warehouse's only copy would silently become the worse one. `security
            # merge` surfaces exactly this as its volume_only bucket rather than
            # picking a side, and a split has no more right to pick one.
            differs += [
                f
                for f in _SPLIT_VOLUME_FIELDS
                if _bar_field(t.get(f)) != _bar_field(mine.get(f))
            ]
            if not differs:
                duplicate_bar_dates.append(d)
            else:
                shown = differs[0]
                clashes.append(
                    f"{d}: destination {shown} {t.get(shown)} vs source "
                    f"{mine.get(shown)}"
                )
        if clashes:
            raise OverrideRefused(
                f"{len(clashes)} session(s) are already held by security "
                f"{destination_id} with different values, so they are not the same "
                "bars: " + "; ".join(clashes[:5]) + ". Correct one side first, or "
                "narrow the range."
            )
        held = {
            (r["action_type"], r["ex_date"]): r
            for r in db.fetchall(
                """
                SELECT action_type, ex_date, split_numerator, split_denominator,
                       dividend_amount, currency
                  FROM core.corporate_action
                 WHERE security_id = %s AND ex_date BETWEEN %s AND %s
                """,
                (destination_id, first, last),
            )
        }
        action_clashes = []
        for a in actions:
            t = held.get((a["action_type"], a["ex_date"]))
            if t is None:
                continue
            if all(t[f] == a[f] for f in _SPLIT_ACTION_FIELDS):
                duplicate_action_keys.append((a["action_type"], a["ex_date"]))
            else:
                action_clashes.append(f"{a['action_type']} {a['ex_date']}")
        if action_clashes:
            raise OverrideRefused(
                f"Security {destination_id} already has a different "
                + ", ".join(action_clashes[:5])
                + ". Correct one side with `fafnir actions` first."
            )

    flags = int(
        db.fetchval(
            f"""
            SELECT count(*) FROM ops.data_quality_flag f
             WHERE f.security_id = %s AND {_FLAG_DATE_SQL} BETWEEN %s AND %s
            """,
            (source_id, first, last),
        )
    )
    before = db.fetchone(
        """
        SELECT trade_date, close FROM core.daily_price
         WHERE security_id = %s AND trade_date < %s
         ORDER BY trade_date DESC LIMIT 1
        """,
        (source_id, first),
    )
    after = db.fetchone(
        """
        SELECT trade_date, close FROM core.daily_price
         WHERE security_id = %s AND trade_date > %s
         ORDER BY trade_date LIMIT 1
        """,
        (source_id, last),
    )

    new_security = None
    if destination_id is None:
        exchange = exchange_code or src["exchange_code"]
        new_security = {
            "primary_symbol": new_symbol,
            "company_name": (new_name or "").strip(),
            "asset_type": asset_type,
            "exchange_code": exchange,
            "delisted_date": delisted_date or last,
        }
    return SplitPlan(
        source_id=source_id,
        source_symbol=src["primary_symbol"],
        destination_id=destination_id,
        destination_symbol=(
            dest_row["primary_symbol"] if dest_row is not None else new_symbol
        ),
        new_security=new_security,
        first_date=first,
        last_date=last,
        bars=bars,
        restorable=restorable,
        actions=actions,
        duplicate_bar_dates=duplicate_bar_dates,
        duplicate_action_keys=duplicate_action_keys,
        flags=flags,
        bars_kept_before=before,
        bars_kept_after=after,
        remaining_bars=remaining,
    )


def _mint_operator_security(db: Database, plan: SplitPlan) -> int:
    new = plan.new_security or {}
    ensure_exchange(db, new.get("exchange_code"))
    sid = int(
        db.fetchval(
            """
            INSERT INTO core.security
                (primary_symbol, company_name, asset_type, exchange_code,
                 is_actively_trading, is_etf, is_fund, delisted_date, source,
                 updated_at)
            VALUES (%s, %s, %s, %s, FALSE, %s, %s, %s, %s, now())
            RETURNING security_id
            """,
            (
                new["primary_symbol"],
                new["company_name"],
                new["asset_type"],
                new.get("exchange_code"),
                new["asset_type"] == "etf",
                new["asset_type"] == "fund",
                new["delisted_date"],
                OPERATOR_SOURCE,
            ),
        )
    )
    # A CLOSED period only. XREF_RESOLVE_SQL reads open periods, so the live ticker
    # keeps resolving to the source; this row records which ticker the old issuer
    # traded under and when. Skipped, not forced, if that (symbol, valid_from) is
    # already some other period's primary key.
    db.execute(
        """
        INSERT INTO core.symbol_xref
            (security_id, symbol, valid_from, valid_to, is_primary, source)
        VALUES (%s, %s, %s, %s, TRUE, %s)
        ON CONFLICT (symbol, valid_from) DO NOTHING
        """,
        (sid, new["primary_symbol"], plan.first_date, plan.last_date, OPERATOR_SOURCE),
    )
    return sid


def split_security_history(
    db: Database,
    *,
    source_id: int,
    to_date: date,
    note: str,
    created_by: str,
    from_date: Optional[date] = None,
    destination_id: Optional[int] = None,
    new_symbol: Optional[str] = None,
    new_name: Optional[str] = None,
    exchange_code: Optional[str] = None,
    asset_type: str = "equity",
    delisted_date: Optional[date] = None,
    restore_deleted: bool = False,
) -> SplitReport:
    """Move a date range of one security's history onto another security.

    Bars and corporate actions in the range move; every moved key is left suppressed
    on the source by an active 'delete' override that names the destination, so a
    load of the ticker's full history cannot re-insert them. A moved action is
    stored on the destination as an operator row (source = 'operator', with an 'add'
    override), so no reconciliation of the destination's own ticker treats it as
    withdrawn; the source's override keeps the vendor's row exactly as it stood.

    DQ flags about a date in the range follow the rows. Adjustment factors are the
    caller's to recompute, for both securities. Does not commit.
    """
    if not note or not note.strip():
        raise OverrideRefused("A split needs a note: it is the whole record.")
    plan = plan_history_split(
        db,
        source_id=source_id,
        to_date=to_date,
        from_date=from_date,
        destination_id=destination_id,
        new_symbol=new_symbol,
        new_name=new_name,
        exchange_code=exchange_code,
        asset_type=asset_type,
        delisted_date=delisted_date,
        restore_deleted=restore_deleted,
    )
    dest = (
        destination_id
        if destination_id is not None
        else _mint_operator_security(db, plan)
    )
    override_ids: list[int] = []
    restored_ids: list[int] = []
    duplicates = set(plan.duplicate_bar_dates)

    moved = 0
    for bar in plan.bars:
        d = bar["trade_date"]
        kind = "duplicate" if d in duplicates else "moved"
        if kind == "moved":
            db.execute(
                """
                INSERT INTO core.daily_price
                    (security_id, trade_date, open, high, low, close, volume, vwap,
                     source, ingestion_run_id, loaded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    dest,
                    d,
                    bar["open"],
                    bar["high"],
                    bar["low"],
                    bar["close"],
                    bar["volume"],
                    bar["vwap"],
                    bar["source"],
                    bar["ingestion_run_id"],
                    bar["loaded_at"],
                ),
            )
            moved += 1
        override_ids.append(
            _insert_override(
                db,
                security_id=source_id,
                target="daily_price",
                action_type=None,
                key_date=d,
                operation="delete",
                detail={"row": _jsonable(bar), **_split_marker(source_id, dest, kind)},
                note=note,
                created_by=created_by,
            )
        )
        db.execute(
            "DELETE FROM core.daily_price WHERE security_id = %s AND trade_date = %s",
            (source_id, d),
        )

    import json

    restored = 0
    for r in plan.restorable:
        d = date.fromisoformat(str(r["trade_date"])[:10])
        if d not in duplicates:
            db.execute(
                """
                INSERT INTO core.daily_price
                    (security_id, trade_date, open, high, low, close, volume, vwap,
                     source, ingestion_run_id, loaded_at)
                VALUES (%s,%s,%s::numeric,%s::numeric,%s::numeric,%s::numeric,%s,
                        %s::numeric,%s,%s,COALESCE(%s::timestamptz, now()))
                """,
                (
                    dest,
                    d,
                    r.get("open"),
                    r.get("high"),
                    r.get("low"),
                    r.get("close"),
                    r.get("volume"),
                    r.get("vwap"),
                    r.get("source") or "fmp",
                    r.get("ingestion_run_id"),
                    r.get("loaded_at"),
                ),
            )
            restored += 1
        kind = "duplicate-restored" if d in duplicates else "restored"
        db.execute(
            "UPDATE ops.operator_override SET detail = detail || %s "
            "WHERE override_id = %s",
            (json.dumps(_split_marker(source_id, dest, kind)), r["override_id"]),
        )
        restored_ids.append(int(r["override_id"]))

    dup_actions = set(plan.duplicate_action_keys)
    actions_moved = 0
    for a in plan.actions:
        key = (a["action_type"], a["ex_date"])
        kind = "duplicate" if key in dup_actions else "moved"
        override_ids.append(
            _insert_override(
                db,
                security_id=source_id,
                target="corporate_action",
                action_type=a["action_type"],
                key_date=a["ex_date"],
                operation="delete",
                detail={"row": _jsonable(a), **_split_marker(source_id, dest, kind)},
                note=note,
                created_by=created_by,
            )
        )
        db.execute(
            "DELETE FROM core.corporate_action WHERE corporate_action_id = %s",
            (a["corporate_action_id"],),
        )
        if kind == "duplicate":
            continue
        new_id = int(
            db.fetchval(
                """
                INSERT INTO core.corporate_action
                    (security_id, action_type, ex_date, record_date, payment_date,
                     declaration_date, split_numerator, split_denominator,
                     dividend_amount, currency, source, split_kind, loaded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
                RETURNING corporate_action_id
                """,
                (
                    dest,
                    a["action_type"],
                    a["ex_date"],
                    a["record_date"],
                    a["payment_date"],
                    a["declaration_date"],
                    a["split_numerator"],
                    a["split_denominator"],
                    a["dividend_amount"],
                    a["currency"],
                    OPERATOR_SOURCE,
                    a["split_kind"],
                ),
            )
        )
        override_ids.append(
            _insert_override(
                db,
                security_id=dest,
                target="corporate_action",
                action_type=a["action_type"],
                key_date=a["ex_date"],
                operation="add",
                detail={
                    "row": _jsonable({**a, "corporate_action_id": new_id}),
                    **_split_marker(source_id, dest, "moved"),
                },
                note=note,
                created_by=created_by,
            )
        )
        actions_moved += 1

    # Every override this split touched is stamped with one batch id, and the flags
    # it moves carry the same mark. Without it `--undo` keys only on the pair of
    # securities, so a second, disjoint split into the same destination is taken back
    # by an undo meant for the first; and it returns flags by the dates it happened to
    # put back, which both strands a flag about a date holding no row (a `gap` flag
    # keyed on the missing session) and hands over flags the destination raised
    # itself. `at` orders the batches: a restore-only split's ids are older than the
    # overrides it reuses, so ids alone do not say which split came last.
    batch = min(override_ids) if override_ids else min(restored_ids)
    db.execute(
        """
        UPDATE ops.operator_override
           SET detail = jsonb_set(
                   jsonb_set(detail, '{split,batch}', to_jsonb(%s::bigint)),
                   '{split,at}', to_jsonb(now()))
         WHERE override_id = ANY(%s)
        """,
        (batch, override_ids + restored_ids),
    )

    flags_dropped, flags_moved = _move_dated_flags(
        db,
        from_id=source_id,
        to_id=dest,
        stamp=batch,
        first=plan.first_date,
        last=plan.last_date,
    )
    return SplitReport(
        plan=plan,
        destination_id=dest,
        bars_moved=moved,
        bars_restored=restored,
        bars_duplicate=len(duplicates),
        actions_moved=actions_moved,
        actions_duplicate=len(dup_actions),
        flags_moved=flags_moved,
        flags_dropped=flags_dropped,
        override_ids=override_ids,
    )


def _move_dated_flags(
    db: Database,
    *,
    from_id: int,
    to_id: int,
    first: Optional[date] = None,
    last: Optional[date] = None,
    dates: Optional[Sequence[date]] = None,
    stamp: Optional[int] = None,
    stamped: Optional[int] = None,
) -> tuple[int, int]:
    """Repoint flags to another security. Returns ``(dropped, moved)``.

    Which flags: those about a date in [first, last], or in ``dates``, or -- with
    ``stamped`` -- exactly the ones a split batch moved, whatever their date. ``stamp``
    marks the moved flags with the batch that moved them, so the undo can ask for them
    back by name rather than by date: a `gap` flag is keyed on a session that holds no
    row, so it has no date among the rows an undo returns, and a flag the destination
    raised itself shares its dates with the ones it was handed.

    Same rule as :func:`merge_security`: an open flag the destination already
    carries for the same condition is dropped rather than repointed, or the repoint
    would violate ux_dq_flag_open_condition (0016). price_* is never dropped -- its
    repeats are counted.
    """
    if stamped is not None:
        where, params = "f.detail->>'split_batch' = %s", [str(stamped)]
    elif dates is not None:
        where, params = f"{_FLAG_DATE_SQL} = ANY(%s)", [list(dates)]
    else:
        where, params = f"{_FLAG_DATE_SQL} BETWEEN %s AND %s", [first, last]
    dropped = db.execute(
        f"""
        DELETE FROM ops.data_quality_flag f
         WHERE f.security_id = %s AND {where}
           AND f.resolved_at IS NULL
           AND f.check_name NOT LIKE 'price\\_%%'
           AND EXISTS (
                 SELECT 1 FROM ops.data_quality_flag s
                  WHERE s.security_id = %s AND s.resolved_at IS NULL
                    AND s.check_name = f.check_name
                    AND s.record_key IS NOT DISTINCT FROM f.record_key)
        """,
        [from_id, *params, to_id],
    )
    if stamp is not None:
        set_detail = (
            ", detail = jsonb_set(COALESCE(f.detail, '{}'::jsonb), "
            "'{split_batch}', to_jsonb(%s::bigint))"
        )
        set_params = [stamp]
    elif stamped is not None:
        set_detail = ", detail = COALESCE(f.detail, '{}'::jsonb) - 'split_batch'"
        set_params = []
    else:
        set_detail, set_params = "", []
    moved = db.execute(
        f"""
        UPDATE ops.data_quality_flag f SET security_id = %s{set_detail}
         WHERE f.security_id = %s AND {where}
        """,
        [to_id, *set_params, from_id, *params],
    )
    return dropped, moved


def undo_history_split(
    db: Database,
    *,
    source_id: int,
    destination_id: int,
    note: str,
    revoked_by: str,
) -> UnsplitReport:
    """Put back everything a split moved from ``source_id`` to ``destination_id``.

    Driven entirely by the active overrides carrying the split marker, so it undoes
    exactly what was moved and nothing the destination held before:

    * a moved bar or action returns to the source as it stood (from the override's
      ``detail.row``), the source's override is revoked, and the destination's copy
      is removed;
    * a key the destination already held identically ("duplicate") returns to the
      source and the destination keeps its own copy;
    * a bar restored from an earlier `prices delete` is removed from the destination
      and its original override is left active -- the split did not create it, so
      the undo does not lift it.

    Flags about a returned date go back. An operator-minted destination left with no
    history is deleted. Adjustment factors are the caller's to recompute. Does not
    commit.
    """
    if not note or not note.strip():
        raise OverrideRefused("An undo needs a note.")
    # One split, not every split between this pair. Two disjoint ranges may be moved
    # to the same destination -- the planner only refuses an overlapping one -- and an
    # undo of the second used to take the first back with it, silently and with no way
    # to ask for either alone. The newest batch is the one being taken back.
    batch = db.fetchval(
        """
        SELECT (detail->'split'->>'batch')::bigint
          FROM ops.operator_override
         WHERE revoked_at IS NULL
           AND detail->'split'->>'source_security_id' = %s
           AND detail->'split'->>'destination_security_id' = %s
         ORDER BY detail->'split'->>'at' DESC NULLS LAST,
                  (detail->'split'->>'batch')::bigint DESC NULLS LAST
         LIMIT 1
        """,
        (str(source_id), str(destination_id)),
    )
    rows = db.fetchall(
        """
        SELECT override_id, security_id, target, action_type, key_date, operation,
               detail
          FROM ops.operator_override
         WHERE revoked_at IS NULL
           AND detail->'split'->>'source_security_id' = %s
           AND detail->'split'->>'destination_security_id' = %s
           AND (detail->'split'->>'batch')::bigint IS NOT DISTINCT FROM %s
         ORDER BY override_id
        """,
        (str(source_id), str(destination_id), batch),
    )
    if not rows:
        raise OverrideRefused(
            f"No active split from security {source_id} to {destination_id}."
        )
    # A moved key the source has since taken a row on: another vendor's, which the
    # split's suppression lets through (suppressed_price_dates). The undo writes the
    # moved row back ON CONFLICT DO NOTHING and then removes the destination's copy,
    # so it would keep neither. Refused before anything changes, naming the keys.
    occupied = [
        o["key_date"]
        for o in rows
        if int(o["security_id"]) == source_id
        and o["operation"] == "delete"
        and o["detail"]["split"]["kind"] == "moved"
        and (
            db.fetchval(
                "SELECT 1 FROM core.daily_price "
                "WHERE security_id = %s AND trade_date = %s",
                (source_id, o["key_date"]),
            )
            if o["target"] == "daily_price"
            else db.fetchval(
                "SELECT 1 FROM core.corporate_action "
                "WHERE security_id = %s AND action_type = %s AND ex_date = %s",
                (source_id, o["action_type"], o["key_date"]),
            )
        )
    ]
    if occupied:
        raise OverrideRefused(
            f"Security {source_id} now holds its own row on {len(occupied)} of the "
            f"keys the split moved ({min(occupied)}..{max(occupied)}), written by "
            "another vendor after the split. Undoing would drop the moved rows from "
            "both securities. Delete those rows from the source first "
            "(`fafnir prices delete` / `fafnir actions delete`), then undo."
        )

    def _revoke(oid: int) -> None:
        db.execute(
            """
            UPDATE ops.operator_override
               SET revoked_at = now(), revoked_by = %s, revoked_note = %s
             WHERE override_id = %s
            """,
            (revoked_by, note, oid),
        )

    bars_returned = bars_unrestored = actions_returned = 0
    returned_dates: list[date] = []
    for o in rows:
        kind = o["detail"]["split"]["kind"]
        row = o["detail"].get("row") or {}
        d = o["key_date"]
        if o["target"] == "daily_price":
            if kind in ("restored", "duplicate-restored"):
                if kind == "restored":
                    db.execute(
                        "DELETE FROM core.daily_price "
                        "WHERE security_id = %s AND trade_date = %s",
                        (destination_id, d),
                    )
                    # Only a key the split materialised is taken off the destination.
                    # A duplicate-restored one was already the destination's own bar,
                    # which stays, so counting it overstated what the undo removed.
                    bars_unrestored += 1
                db.execute(
                    "UPDATE ops.operator_override SET detail = detail - 'split' "
                    "WHERE override_id = %s",
                    (o["override_id"],),
                )
                returned_dates.append(d)
                continue
            db.execute(
                """
                INSERT INTO core.daily_price
                    (security_id, trade_date, open, high, low, close, volume, vwap,
                     source, ingestion_run_id, loaded_at)
                VALUES (%s,%s,%s::numeric,%s::numeric,%s::numeric,%s::numeric,%s,
                        %s::numeric,%s,%s,COALESCE(%s::timestamptz, now()))
                ON CONFLICT (security_id, trade_date) DO NOTHING
                """,
                (
                    source_id,
                    d,
                    row.get("open"),
                    row.get("high"),
                    row.get("low"),
                    row.get("close"),
                    row.get("volume"),
                    row.get("vwap"),
                    row.get("source") or "fmp",
                    row.get("ingestion_run_id"),
                    row.get("loaded_at"),
                ),
            )
            if kind == "moved":
                db.execute(
                    "DELETE FROM core.daily_price "
                    "WHERE security_id = %s AND trade_date = %s",
                    (destination_id, d),
                )
            _revoke(o["override_id"])
            bars_returned += 1
            returned_dates.append(d)
        elif o["operation"] == "add":
            # The destination's operator copy of a moved action.
            _delete_operator_add(
                db,
                security_id=destination_id,
                action_type=o["action_type"],
                key_date=d,
                detail=o["detail"],
            )
            _revoke(o["override_id"])
        else:
            db.execute(
                """
                INSERT INTO core.corporate_action
                    (security_id, action_type, ex_date, record_date, payment_date,
                     declaration_date, split_numerator, split_denominator,
                     dividend_amount, currency, source, ingestion_run_id, loaded_at,
                     split_kind)
                VALUES (%s,%s,%s,%s,%s,%s,%s::numeric,%s::numeric,%s::numeric,%s,%s,
                        %s, COALESCE(%s::timestamptz, now()), %s)
                ON CONFLICT (security_id, action_type, ex_date, split_kind) DO NOTHING
                """,
                (
                    source_id,
                    o["action_type"],
                    d,
                    row.get("record_date"),
                    row.get("payment_date"),
                    row.get("declaration_date"),
                    row.get("split_numerator"),
                    row.get("split_denominator"),
                    row.get("dividend_amount"),
                    row.get("currency") or "USD",
                    row.get("source") or "fmp",
                    row.get("ingestion_run_id"),
                    row.get("loaded_at"),
                    row.get("split_kind") or SPLIT_KIND_SHARES,
                ),
            )
            _revoke(o["override_id"])
            actions_returned += 1
            returned_dates.append(d)

    _, flags_returned = _move_dated_flags(
        db, from_id=destination_id, to_id=source_id, stamped=batch
    )

    deleted = False
    still_edited = db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM ops.operator_override "
        "WHERE security_id = %s AND revoked_at IS NULL)",
        (destination_id,),
    )
    left = db.fetchone(
        """
        SELECT EXISTS (SELECT 1 FROM core.daily_price WHERE security_id = %s) AS bars,
               EXISTS (SELECT 1 FROM core.corporate_action WHERE security_id = %s)
                   AS actions
        """,
        (destination_id, destination_id),
    )
    if (
        is_operator_security(db, destination_id)
        and not still_edited
        and not left["bars"]
        and not left["actions"]
        and not has_statements(db, destination_id)
        # A vendor identity linked to the split-off history keeps the row: deleting
        # it would drop the link, which no rule rebuilds.
        and not has_vendor_links(db, destination_id)
    ):
        # What is left on it is about the split itself (a coverage flag on the moved
        # range); fold_empty_security's rule applies -- flags follow the survivor.
        # Its revoked overrides stay as they are: the record of what was undone.
        _move_remaining_flags(db, from_id=destination_id, to_id=source_id)
        # Derived from the actions just returned; nothing is lost with them.
        db.execute(
            "DELETE FROM core.adjustment_factor WHERE security_id = %s",
            (destination_id,),
        )
        db.execute(
            "DELETE FROM ops.load_watermark WHERE security_id = %s", (destination_id,)
        )
        db.execute(
            "DELETE FROM core.symbol_xref WHERE security_id = %s", (destination_id,)
        )
        db.execute(
            "DELETE FROM core.company_profile WHERE security_id = %s",
            (destination_id,),
        )
        db.execute(
            "DELETE FROM core.security WHERE security_id = %s", (destination_id,)
        )
        deleted = True
    return UnsplitReport(
        source_id=source_id,
        destination_id=destination_id,
        bars_returned=bars_returned,
        bars_unrestored=bars_unrestored,
        actions_returned=actions_returned,
        flags_returned=flags_returned,
        destination_deleted=deleted,
    )


def _move_remaining_flags(db: Database, *, from_id: int, to_id: int) -> None:
    db.execute(
        """
        DELETE FROM ops.data_quality_flag v
         WHERE v.security_id = %s AND v.resolved_at IS NULL
           AND v.check_name NOT LIKE 'price\\_%%'
           AND EXISTS (SELECT 1 FROM ops.data_quality_flag s
                        WHERE s.security_id = %s AND s.resolved_at IS NULL
                          AND s.check_name = v.check_name
                          AND s.record_key IS NOT DISTINCT FROM v.record_key)
        """,
        (from_id, to_id),
    )
    db.execute(
        "UPDATE ops.data_quality_flag SET security_id = %s WHERE security_id = %s",
        (to_id, from_id),
    )


def close_before(db: Database, security_id: int, d: date) -> Optional[Decimal]:
    """Raw close on the latest trade_date STRICTLY BEFORE ``d``.

    Used to value a dividend for adjustment: the reference price is the last close
    that still carried the dividend, i.e. the close before the ex-date, never the
    ex-date's own (already-lower) close. Returns NUMERIC as ``Decimal`` so the
    factor math stays exact. It is on the pre-split basis: when a split shares the
    ex-date, ``adjustments.compute_for_security`` multiplies it by the split's
    den/num before valuing the dividend (#286).
    """
    return db.fetchval(
        """
        SELECT close FROM core.daily_price
        WHERE security_id = %s AND trade_date < %s
        ORDER BY trade_date DESC LIMIT 1
        """,
        (security_id, d),
    )


def replace_adjustment_factors(
    db: Database, security_id: int, factors: Sequence[dict]
) -> int:
    """Replace all adjustment factors for a security. factors: effective_date,
    cumulative_price_factor, cumulative_volume_factor."""
    db.execute(
        "DELETE FROM core.adjustment_factor WHERE security_id = %s", (security_id,)
    )
    if not factors:
        return 0
    params = [
        (
            security_id,
            f["effective_date"],
            f["cumulative_price_factor"],
            f["cumulative_volume_factor"],
        )
        for f in factors
    ]
    return db.executemany(
        """
        INSERT INTO core.adjustment_factor
            (security_id, effective_date, cumulative_price_factor,
             cumulative_volume_factor, computed_at)
        VALUES (%s,%s,%s,%s, now())
        """,
        params,
    )


def securities_with_actions(db: Database) -> list[int]:
    rows = db.fetchall(
        "SELECT DISTINCT security_id FROM core.corporate_action ORDER BY security_id"
    )
    return [int(r["security_id"]) for r in rows]


def securities_changed_by_run(db: Database, ingestion_run_id: int) -> list[int]:
    """Securities whose corporate actions were inserted or changed by one run.

    Pairs with :func:`upsert_corporate_action`, which stamps ``ingestion_run_id``
    only on a row it actually wrote. This is what `fafnir adjust --changed`
    recomputes: on a normal night a few hundred securities instead of every
    security in the warehouse that has ever had an action.
    """
    rows = db.fetchall(
        """
        SELECT DISTINCT security_id FROM core.corporate_action
        WHERE ingestion_run_id = %s
        ORDER BY security_id
        """,
        (ingestion_run_id,),
    )
    return [int(r["security_id"]) for r in rows]


def latest_run_id(db: Database, source: str, endpoint: str) -> Optional[int]:
    """The most recent ingestion run for a source/endpoint, whatever its status.

    Deliberately not restricted to ``status = 'success'``: a run that ended
    'partial' (something was quarantined) still wrote the rows it validated, and
    those securities still need their factors recomputed.
    """
    val = db.fetchval(
        """
        SELECT ingestion_run_id FROM ops.ingestion_run
        WHERE source = %s AND endpoint = %s
        ORDER BY ingestion_run_id DESC LIMIT 1
        """,
        (source, endpoint),
    )
    return int(val) if val is not None else None


def securities_without_actions_watermark(
    db: Database, endpoint: str, *, source: str = "fmp", include_inactive: bool = False
) -> list[dict]:
    """Securities that have never had a full corporate-actions pull.

    The calendar sweep only ever looks forward from its own watermark, so a security
    minted after that watermark was set -- an IPO, or a fund declared under ADR 0006
    -- would carry no history at all. These are the ones that still need the
    per-symbol full pull, and the absence of a watermark row is the whole test. Same
    rule the price loader already uses: no watermark, full history, once.
    """
    where = "" if include_inactive else f"AND {nightly_universe('s.')} "
    rows = db.fetchall(
        f"""
        SELECT s.security_id, s.primary_symbol
          FROM core.security s
          LEFT JOIN ops.load_watermark w
                 ON w.security_id = s.security_id
                AND w.source = %s
                AND w.endpoint = %s
         WHERE w.security_id IS NULL
           AND {fmp_fed("s.")}
           {where}
         ORDER BY s.security_id
        """,
        (source, endpoint),
    )
    return [
        {"security_id": int(r["security_id"]), "symbol": r["primary_symbol"]}
        for r in rows
    ]


def universe_securities(db: Database, *, include_inactive: bool = False) -> list[dict]:
    """The securities a nightly load should touch, as {security_id, symbol}.

    Excludes delisted names by default, for the reason the price loader already
    excludes them (`fafnir ingest prices`): a security that has stopped trading will
    never have another bar -- and never another corporate action either -- so
    re-polling it spends requests forever on a history that cannot change. A backfill
    passes ``include_inactive`` because a universe of only the survivors is exactly
    what makes a history survivorship-biased.
    """
    where = f"AND {nightly_universe()} " if not include_inactive else ""
    rows = db.fetchall(f"""
        SELECT security_id, primary_symbol FROM core.security
         WHERE {fmp_fed()}
        {where}
        ORDER BY security_id
        """)
    return [
        {"security_id": int(r["security_id"]), "symbol": r["primary_symbol"]}
        for r in rows
    ]


def securities_by_asset_type(
    db: Database, asset_types: Sequence[str], *, include_inactive: bool = False
) -> list[dict]:
    """Active securities of the given asset types, as {security_id, symbol}.

    Used to keep the declared fund universe on the per-symbol pull: a fund has no
    listing venue, so an exchange-oriented calendar feed cannot be assumed to carry
    its distributions (ADR 0006, ADR 0007).
    """
    if not asset_types:
        return []
    where = "" if include_inactive else f"AND {nightly_universe()} "
    rows = db.fetchall(
        f"""
        SELECT security_id, primary_symbol FROM core.security
         WHERE asset_type = ANY(%s)
           AND {fmp_fed()}
           {where}
         ORDER BY security_id
        """,
        (list(asset_types),),
    )
    return [
        {"security_id": int(r["security_id"]), "symbol": r["primary_symbol"]}
        for r in rows
    ]


def actions_reconciliation_slice(
    db: Database, *, buckets: int, bucket: int, include_inactive: bool = False
) -> list[dict]:
    """One deterministic 1/``buckets`` slice of the universe, as {security_id, symbol}.

    Sliced on ``security_id % buckets`` rather than sampled at random so that every
    security is reached exactly once per full cycle. A random sample of the same size
    leaves a long tail that is never checked -- and the point of the reconciliation is
    a bound on how stale any security's actions can be, which randomness cannot give.
    """
    if buckets < 1:
        raise ValueError("buckets must be >= 1")
    where = "" if include_inactive else f"AND {nightly_universe()} "
    rows = db.fetchall(
        f"""
        SELECT security_id, primary_symbol FROM core.security
         WHERE security_id %% %s = %s
           AND {fmp_fed()}
           {where}
         ORDER BY security_id
        """,
        (buckets, bucket % buckets),
    )
    return [
        {"security_id": int(r["security_id"]), "symbol": r["primary_symbol"]}
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Watermarks & lineage
# ---------------------------------------------------------------------------


def get_watermark(
    db: Database, source: str, endpoint: str, security_id: int = 0
) -> Optional[date]:
    return db.fetchval(
        """
        SELECT last_loaded_date FROM ops.load_watermark
        WHERE source = %s AND endpoint = %s AND security_id = %s
        """,
        (source, endpoint, security_id),
    )


def count_watermarks(db: Database, source: str, endpoint: str) -> int:
    """How many per-security watermarks exist for a source/endpoint pair."""
    return (
        db.fetchval(
            """
            SELECT count(*) FROM ops.load_watermark
            WHERE source = %s AND endpoint = %s
            """,
            (source, endpoint),
        )
        or 0
    )


def set_watermark(
    db: Database,
    source: str,
    endpoint: str,
    last_loaded_date: date,
    security_id: int = 0,
) -> None:
    db.execute(
        """
        INSERT INTO ops.load_watermark
            (source, endpoint, security_id, last_loaded_date, last_run_at, updated_at)
        VALUES (%s,%s,%s,%s, now(), now())
        ON CONFLICT (source, endpoint, security_id) DO UPDATE SET
            last_loaded_date = GREATEST(
                ops.load_watermark.last_loaded_date, EXCLUDED.last_loaded_date),
            last_run_at = now(), updated_at = now()
        """,
        (source, endpoint, security_id, last_loaded_date),
    )


def land_payload(
    db: Database,
    *,
    endpoint: str,
    params: dict,
    symbol: Optional[str],
    http_status: Optional[int],
    payload: Any,
    payload_hash: str,
    nbytes: int,
    ingestion_run_id: Optional[int],
) -> None:
    import json

    db.execute(
        """
        INSERT INTO landing.fmp_raw
            (ingestion_run_id, endpoint, params, symbol, http_status, payload,
             payload_hash, bytes, fetched_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s, now())
        """,
        (
            ingestion_run_id,
            endpoint,
            json.dumps(params),
            symbol,
            http_status,
            json.dumps(payload),
            payload_hash,
            nbytes,
        ),
    )


def add_dq_flag(
    db: Database,
    *,
    check_name: str,
    severity: str = "warn",
    security_id: Optional[int] = None,
    table_name: Optional[str] = None,
    record_key: Optional[dict] = None,
    detail: Optional[dict] = None,
    ingestion_run_id: Optional[int] = None,
) -> None:
    """Record a data-quality flag. Every call inserts a row.

    That repetition is load-bearing only where each detection is itself the
    signal -- the price_* quarantines counted by `count_price_quarantines`.
    For a standing condition that a scheduled job re-detects over unchanged
    data, use `add_dq_flag_once` instead, or the open-DQ count inflates by one
    row per run per problem.
    """
    import json

    db.execute(
        """
        INSERT INTO ops.data_quality_flag
            (ingestion_run_id, security_id, table_name, record_key, check_name,
             severity, detail, detected_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s, now())
        """,
        (
            ingestion_run_id,
            security_id,
            table_name,
            json.dumps(record_key) if record_key else None,
            check_name,
            severity,
            json.dumps(detail) if detail else None,
        ),
    )


def condition_status(
    db: Database, *, security_id: int, check_name: str, record_key: dict
) -> Optional[str]:
    """``accepted`` if this exact condition was ever accepted (``dq accept``),
    ``open`` if it is flagged and unresolved, else None. Matched the way
    :func:`add_dq_flag_once` matches a condition: on the whole record_key."""
    import json

    return db.fetchval(
        """
        SELECT CASE WHEN bool_or(accepted_at IS NOT NULL) THEN 'accepted'
                    WHEN bool_or(resolved_at IS NULL) THEN 'open' END
          FROM ops.data_quality_flag
         WHERE security_id = %s AND check_name = %s AND record_key = %s::jsonb
        """,
        (security_id, check_name, json.dumps(record_key)),
    )


def add_dq_flag_once(
    db: Database,
    *,
    check_name: str,
    severity: str = "warn",
    security_id: Optional[int] = None,
    table_name: Optional[str] = None,
    record_key: Optional[dict] = None,
    detail: Optional[dict] = None,
    ingestion_run_id: Optional[int] = None,
) -> bool:
    """Flag a standing condition once per occurrence, not once per run.

    Skips the insert when an unresolved flag with the same
    (security_id, check_name, record_key) is already open. Returns True when a
    row was written.

    Use this for anything a scheduled job re-detects over unchanged data.
    `fafnir adjust` recomputes every security with actions on every nightly run
    and `fafnir dq run` re-scans the whole universe, so a plain insert turns one
    unresolved problem into one new unresolved flag per night -- and the open-DQ
    count `fafnir status` reports grows without bound while the number of actual
    problems stays flat, until the number an operator triages on says nothing.

    Use `add_dq_flag` where each detection is itself the signal rather than a
    restatement of the same one: `count_price_quarantines` counts the price_*
    flags for a (security_id, date) to decide when a persistently-bad bar stops
    holding the watermark, so deduplicating those would freeze that counter at 1
    and hold the watermark behind that bar forever.

    Matching is on the record_key as a whole (jsonb equality, so key order does
    not matter) with NULL treated as a value, not as unknown: a new gap date or a
    different ex-date is a different occurrence and is still recorded, while a
    keyless flag (`adjustment_failed`) dedupes per security.
    """
    import json

    key_json = json.dumps(record_key) if record_key else None

    # The nullable columns get `= %s` or `IS NULL` rather than one uniform
    # `IS NOT DISTINCT FROM`. Both forms of this are indexable and the tidier one
    # is not: IS NOT DISTINCT FROM cannot be an index condition, so the probe
    # degrades to a filter over every open flag of that check_name -- and this runs
    # once per candidate, 21,000 times on a universe-wide `fafnir adjust`. See
    # ix_dq_flag_open_condition (migration 0014), which this predicate matches.
    clauses = ["check_name = %s", "resolved_at IS NULL"]
    probe: list[Any] = [check_name]
    # The acceptance probe is the same lookup with the other predicate, so it is
    # built alongside and served by ix_dq_flag_accepted_condition (0024). Two
    # index-backed probes, rather than one `resolved_at IS NULL OR accepted_at IS
    # NOT NULL` that no partial index can serve -- see the note above.
    accepted_clauses = ["check_name = %s", "accepted_at IS NOT NULL"]
    if security_id is None:
        clauses.append("security_id IS NULL")
        accepted_clauses.append("security_id IS NULL")
    else:
        clauses.append("security_id = %s")
        accepted_clauses.append("security_id = %s")
        probe.append(security_id)
    if key_json is None:
        clauses.append("record_key IS NULL")
        accepted_clauses.append("record_key IS NULL")
    else:
        clauses.append("record_key = %s::jsonb")
        accepted_clauses.append("record_key = %s::jsonb")
        probe.append(key_json)

    return (
        db.execute(
            f"""
            INSERT INTO ops.data_quality_flag
                (ingestion_run_id, security_id, table_name, record_key, check_name,
                 severity, detail, detected_at)
            SELECT %s::bigint, %s::bigint, %s::text, %s::jsonb, %s::text,
                   %s::text, %s::jsonb, now()
            WHERE NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag
                WHERE {" AND ".join(clauses)}
            )
              AND NOT EXISTS (
                SELECT 1 FROM ops.data_quality_flag
                WHERE {" AND ".join(accepted_clauses)}
            )
            """,
            (
                ingestion_run_id,
                security_id,
                table_name,
                key_json,
                check_name,
                severity,
                json.dumps(detail) if detail else None,
                # Once per NOT EXISTS: the two probes take the same values in the
                # same order, differing only in the predicate they are matched on.
                *probe,
                *probe,
            ),
        )
        > 0
    )


# `price_*` is the family an operator globs for, not a promise that every member is
# a quarantine. These ones describe a bar that WAS stored, so they must not be
# counted as attempts to store it -- see count_price_quarantines, whose count is a
# budget that releases the watermark once it is spent. A stored-but-corrupted bar
# buying down a rejected bar's budget would let ingestion walk past a bar nobody had
# actually looked at.
NON_QUARANTINE_PRICE_CHECKS = ("price_scale_collapse", "price_restatement_conflict")


def count_price_quarantines(db: Database, security_id: int, date_iso: str) -> int:
    """How many times a given trade_date has been *quarantined* for this security.

    Used to bound the watermark hold on a persistently-bad bar, so it counts
    attempts to store a bar that failed -- the repeats of the `price_<reason>` flags
    the loader writes on rejection. :data:`NON_QUARANTINE_PRICE_CHECKS` is excluded:
    those share the prefix but describe a bar that was written, and one of those on
    the same date would otherwise spend a rejected bar's budget for it.
    """
    return int(
        db.fetchval(
            """
            SELECT count(*) FROM ops.data_quality_flag
            WHERE security_id = %s
              AND check_name LIKE 'price\\_%%'
              AND check_name <> ALL(%s)
              AND record_key->>'date' = %s
            """,
            (security_id, list(NON_QUARANTINE_PRICE_CHECKS), date_iso),
        )
        or 0
    )


# ---------------------------------------------------------------------------
# Data-quality review queue (read + resolve)
# ---------------------------------------------------------------------------
#
# `fafnir dq run` fills ops.data_quality_flag; this is how an operator gets back
# out of it. Every function here takes the same :class:`DqFilter` and turns it into
# SQL in one place, which is the point rather than a tidiness: `fafnir dq resolve
# --check gap --symbol AAPL` closes exactly the rows `fafnir dq list --check gap
# --symbol AAPL` shows. A filter that meant one thing when listing and another when
# resolving is how a triage session closes flags nobody ever looked at.

DQ_STATES = ("open", "resolved", "accepted", "all")

# Order severity by how much it wants attention. Alphabetically 'error' < 'info' <
# 'warn', which puts the worst first only by accident and 'info' above 'warn'.
_DQ_SEVERITY_RANK = "CASE severity WHEN 'error' THEN 3 WHEN 'warn' THEN 2 ELSE 1 END"


class DqFilter(NamedTuple):
    """Which flags a queue operation applies to.

    One object, passed to every function below, so that listing, counting,
    summarising and resolving cannot disagree about what a set of options selects.

    ``state`` is about resolution: ``open`` (the default -- the queue), ``resolved``
    (the triage record) or ``all``. ``checks`` entries are exact names or a `*` glob
    (`price_*`). ``until`` is inclusive of the whole day.

    ``security_ids`` is a set: empty means every security, and the CLI's `--symbol`
    resolves into a one-element form of it. ``since``/``until`` filter on
    ``detected_at`` -- when the check ran. ``trade_dates``
    filters on the session the flag is *about* (``record_key->>'trade_date'``), which
    is a different question and the one triage usually asks: "the gaps on these eleven
    days", not "the flags written on the night we happened to notice them".
    """

    state: str = "open"
    checks: Sequence[str] = ()
    severities: Sequence[str] = ()
    security_ids: Sequence[int] = ()
    since: Optional[date] = None
    until: Optional[date] = None
    trade_dates: Sequence[date] = ()
    flag_ids: Sequence[int] = ()

    @property
    def is_narrowed(self) -> bool:
        """True when something other than ``state`` restricts the set.

        `fafnir dq resolve` refuses to run without this: an UPDATE under a bare
        state filter closes the entire queue, problems nobody has looked at
        included, and `reopen` cannot put it back because it cannot know which
        rows were open a moment earlier.
        """
        return bool(
            self.checks
            or self.severities
            or self.flag_ids
            or self.security_ids
            or self.since is not None
            or self.until is not None
            or self.trade_dates
        )


def _dq_check_pattern(column: str, value: str) -> tuple[str, list[Any]]:
    """Render one ``--check`` value as a predicate: exact match, or a `*` glob.

    `price_*` is the category the docs talk about constantly (its repeats are
    load-bearing -- see :func:`count_price_quarantines`) and `security_*` covers the
    per-field range checks, so matching a prefix is worth supporting. The literal
    `_` in those names is itself a LIKE wildcard, so the value is escaped before
    `*` becomes `%`; otherwise `price_*` would also match a future `priceXfoo`.
    """
    if "*" not in value:
        return f"{column} = %s", [value]
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{column} LIKE %s ESCAPE '\\'", [escaped.replace("*", "%")]


def _dq_where(filt: DqFilter, alias: str = "") -> tuple[str, list[Any]]:
    """Compile a :class:`DqFilter` into a WHERE clause and its parameters.

    ``alias`` qualifies the column names for the one query that joins
    (:func:`list_dq_flags`), so the joined and unjoined forms are the same
    predicate rather than two that have to be kept in step by hand.
    """
    if filt.state not in DQ_STATES:
        raise ValueError(f"state must be one of {DQ_STATES}, got {filt.state!r}")
    q = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list[Any] = []
    if filt.state == "open":
        clauses.append(f"{q}resolved_at IS NULL")
    elif filt.state == "resolved":
        # Accepted rows are resolved too (0024's CHECK constraint), but they are a
        # different decision and asking for one should not return the other.
        clauses.append(f"{q}resolved_at IS NOT NULL")
        clauses.append(f"{q}accepted_at IS NULL")
    elif filt.state == "accepted":
        clauses.append(f"{q}accepted_at IS NOT NULL")
    if filt.checks:
        ors: list[str] = []
        for value in filt.checks:
            sql, args = _dq_check_pattern(f"{q}check_name", value)
            ors.append(sql)
            params.extend(args)
        clauses.append("(" + " OR ".join(ors) + ")")
    if filt.severities:
        clauses.append(f"{q}severity = ANY(%s)")
        params.append(list(filt.severities))
    if filt.security_ids:
        clauses.append(f"{q}security_id = ANY(%s)")
        params.append(list(filt.security_ids))
    if filt.since is not None:
        clauses.append(f"{q}detected_at >= %s")
        params.append(filt.since)
    if filt.until is not None:
        # Inclusive of the whole day: `--until 2024-08-28` has to include a flag
        # detected at 14:02 that day, which `detected_at <= %s` would drop -- the
        # date widens to midnight.
        clauses.append(f"{q}detected_at < (%s::date + 1)")
        params.append(filt.until)
    if filt.trade_dates:
        # The session the flag describes, not the night the check ran. Only the
        # checks keyed on a session carry this key (gap, outlier); a flag whose
        # record_key has no `trade_date` yields NULL and simply does not match,
        # which is the wanted behaviour -- `--trade-date` is a narrowing option
        # and must never widen a selection to a differently-keyed check.
        clauses.append(f"{q}record_key->>'trade_date' = ANY(%s)")
        params.append([d.isoformat() for d in filt.trade_dates])
    if filt.flag_ids:
        clauses.append(f"{q}dq_flag_id = ANY(%s)")
        params.append(list(filt.flag_ids))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def dq_flag_totals(db: Database, filt: DqFilter = DqFilter()) -> dict:
    """Headline numbers under a filter: flags, distinct securities and checks, and
    the detection window.

    Separate from :func:`summarize_dq_flags` because securities cannot be summed
    across its rows -- one security with a gap and an outlier is one security, and
    adding the per-check counts would report it as two.
    """
    where, params = _dq_where(filt)
    row = db.fetchone(
        f"""
        SELECT count(*)                        AS flags,
               count(DISTINCT security_id)     AS securities,
               count(DISTINCT check_name)      AS checks,
               min(detected_at)                AS first_detected,
               max(detected_at)                AS last_detected
          FROM ops.data_quality_flag
          {where}
        """,
        params,
    )
    return row or {}


def summarize_dq_flags(db: Database, filt: DqFilter = DqFilter()) -> list[dict]:
    """One row per (check_name, severity): how many, over how many securities, and
    when that condition was first and last seen.

    This is the triage view. 40,000 flags is not something anyone reads, but "gap:
    842 over 201 securities, oldest 2024-01-03" is a decision.
    """
    where, params = _dq_where(filt)
    return db.fetchall(
        f"""
        SELECT check_name,
               severity,
               count(*)                    AS flags,
               count(DISTINCT security_id) AS securities,
               min(detected_at)            AS first_detected,
               max(detected_at)            AS last_detected
          FROM ops.data_quality_flag
          {where}
         GROUP BY check_name, severity
         ORDER BY {_DQ_SEVERITY_RANK} DESC, flags DESC, check_name
        """,
        params,
    )


def list_dq_flags(
    db: Database,
    filt: DqFilter = DqFilter(),
    *,
    limit: int = 50,
    offset: int = 0,
    newest_first: bool = True,
) -> list[dict]:
    """A page of individual flags, with the security's current ticker attached.

    LEFT JOIN, not JOIN: ``security_id`` is a soft reference (nullable, no FK), so a
    flag that is not about one security has none, and a flag whose security was
    folded away has to stay listable rather than silently leaving the queue while
    still being counted by it.
    """
    where, params = _dq_where(filt, alias="f")
    direction = "DESC" if newest_first else "ASC"
    return db.fetchall(
        f"""
        SELECT f.dq_flag_id, f.check_name, f.severity, f.security_id,
               s.primary_symbol, f.table_name, f.record_key, f.detail,
               f.detected_at, f.resolved_at, f.resolved_by, f.resolution_note,
               -- Acceptance travels with the row: 0024's down migration tells the
               -- operator to keep `dq list --state accepted --detail --json` before
               -- dropping these columns, and that is the only copy there will be.
               f.accepted_at, f.accepted_by, f.accepted_note,
               f.ingestion_run_id
          FROM ops.data_quality_flag f
          LEFT JOIN core.security s ON s.security_id = f.security_id
          {where}
         ORDER BY f.detected_at {direction}, f.dq_flag_id {direction}
         LIMIT %s OFFSET %s
        """,
        [*params, limit, offset],
    )


def condition_open(db: Database, *, security_id: int, check_name: str) -> bool:
    """True when the security has any open ``check_name`` flag, whatever its key."""
    return bool(
        db.fetchval(
            """
            SELECT EXISTS (SELECT 1 FROM ops.data_quality_flag
                            WHERE security_id = %s AND check_name = %s
                              AND resolved_at IS NULL)
            """,
            (security_id, check_name),
        )
    )


def resolve_sourced_flags_except(
    db: Database,
    *,
    check_name: str,
    source: str,
    keep: Sequence[str],
    note: str,
    resolved_by: str,
) -> list[dict]:
    """Close the open ``check_name`` flags a vendor's step raised (``detail.source``)
    except those in ``keep``, each written ``"<security_id>|<record_key.symbol>"``.

    For a step that re-detects every condition still true on each run: what it did
    not re-detect has gone. Flags another path raised (no ``detail.source``, or a
    different one) are left alone. Returns the closed rows.
    """
    return db.fetchall(
        """
        UPDATE ops.data_quality_flag
           SET resolved_at = now(), resolved_by = %s, resolution_note = %s
         WHERE check_name = %s AND resolved_at IS NULL
           AND detail->>'source' = %s
           AND NOT (security_id::text || '|' || coalesce(record_key->>'symbol', '')
                    = ANY(%s))
        RETURNING dq_flag_id, security_id, record_key, detail, detected_at
        """,
        (resolved_by, note, check_name, source, list(keep)),
    )


def open_dq_flag_ids_for_record(
    db: Database, *, check_name: str, record_key: dict
) -> list[int]:
    """Open flags for one exact condition, by the key the check wrote.

    The DqFilter selection options (`--check`, `--symbol`, dates) cannot address a
    single condition, because a record_key is the check's own private shape. A
    command that has just repaired one specific condition needs to close that
    flag and no other, so it resolves by id and gets the ids from here.

    Matched on the record_key as a whole (jsonb equality, so key order does not
    matter), the same way :func:`add_dq_flag_once` decides a condition is already
    queued -- one predicate for "is this flagged" and "which flag is it".
    """
    import json

    rows = db.fetchall(
        """
        SELECT dq_flag_id FROM ops.data_quality_flag
         WHERE check_name = %s AND record_key = %s::jsonb AND resolved_at IS NULL
         ORDER BY dq_flag_id
        """,
        (check_name, json.dumps(record_key)),
    )
    return [int(r["dq_flag_id"]) for r in rows]


#: How a closure was judged (ops.data_quality_flag.judgement_basis, migration 0028):
#: ``per_flag`` -- the closer looked at this flag's own evidence; ``by_rule`` -- it
#: was closed as one of a class. Exported as a label's ``verified``.
JUDGEMENT_BASES = ("per_flag", "by_rule")


def _check_basis(judgement_basis: Optional[str]) -> None:
    if judgement_basis is not None and judgement_basis not in JUDGEMENT_BASES:
        raise ValueError(
            f"judgement_basis must be one of {', '.join(JUDGEMENT_BASES)} or None"
        )


def resolve_dq_flags(
    db: Database,
    filt: DqFilter,
    *,
    note: Optional[str] = None,
    resolved_by: Optional[str] = None,
    judgement_basis: Optional[str] = None,
) -> list[int]:
    """Close the flags the filter selects, stamping who and why. Returns the ids
    actually closed.

    Only open flags are touched, whatever ``filt.state`` says: resolving an already
    resolved flag would overwrite an earlier operator's note with this one's, and
    silently attribute their decision to you. It also lets a caller tell "already
    closed" from "closed by me" by diffing the ids it asked for against the ids
    returned.

    Refuses a filter that narrows nothing -- see :attr:`DqFilter.is_narrowed`.

    Resolving is a judgement about a condition, not a repair of it. The next
    `fafnir dq run` re-detects a problem that is still there and flags it again,
    because setting ``resolved_at`` frees the condition's slot in
    ux_dq_flag_open_condition. That is the intended behaviour: a flag that comes
    back is the check saying the problem never went away.
    """
    if not filt.is_narrowed:
        raise ValueError(
            "resolve_dq_flags needs flag ids or at least one filter; refusing to "
            "close the whole queue"
        )
    _check_basis(judgement_basis)
    where, params = _dq_where(filt._replace(state="open"))
    rows = db.fetchall(
        f"""
        UPDATE ops.data_quality_flag
           SET resolved_at = now(), resolved_by = %s, resolution_note = %s,
               judgement_basis = %s
         {where}
        RETURNING dq_flag_id
        """,
        [resolved_by, note, judgement_basis, *params],
    )
    return [int(r["dq_flag_id"]) for r in rows]


def accept_dq_flags(
    db: Database,
    filt: DqFilter,
    *,
    note: str,
    accepted_by: str,
    judgement_basis: Optional[str] = None,
) -> list[int]:
    """Accept conditions as real, permanent and unfixable. Returns the ids closed.

    The difference from :func:`resolve_dq_flags` is what happens next. A resolution
    is judged against the data, so it frees the condition's slot and the next
    `fafnir dq run` writes the flag again if the problem is still there -- which is
    the point, and why resolving a vendor's missing decade achieves nothing. An
    acceptance says the problem IS still there and always will be, so the checks
    skip it (see the guards in :mod:`fafnir.dq.checks` and the second probe in
    :func:`add_dq_flag_once`).

    ``note`` is required and has no default. Everything else about a flag can be
    re-derived from the data; the reason someone decided to stop asking cannot.
    """
    if not filt.is_narrowed:
        raise ValueError(
            "accept_dq_flags needs flag ids or at least one filter; refusing to "
            "accept the whole queue"
        )
    if not (note and note.strip()):
        raise ValueError(
            "accept_dq_flags needs a note: an accepted flag is a standing decision "
            "to stop looking, and the note is the whole record of why"
        )
    _check_basis(judgement_basis)
    where, params = _dq_where(filt._replace(state="open"))
    rows = db.fetchall(
        f"""
        UPDATE ops.data_quality_flag
           SET resolved_at = now(), resolved_by = %s, resolution_note = %s,
               accepted_at = now(), accepted_by = %s, accepted_note = %s,
               judgement_basis = %s
         {where}
        RETURNING dq_flag_id
        """,
        [accepted_by, note, accepted_by, note, judgement_basis, *params],
    )
    return [int(r["dq_flag_id"]) for r in rows]


def reopen_dq_flags(
    db: Database, flag_ids: Sequence[int], *, reopened_by: str = "unknown"
) -> tuple[list[int], list[int]]:
    """Undo a resolution: back to open, provenance cleared. Returns
    ``(reopened, conflicted)``.

    The note goes with it. A "resolved because the exchange was shut" sitting on a
    row that is open again is a decision that no longer stands, and migration 0017
    has the schema refuse it.

    Ids only, never a filter: reopening is for the resolve you regret, and a bulk
    reopen would have to guess which of the closed rows under a filter were closed
    by that mistake.

    Each id gets its own savepoint because one of them can legitimately fail:
    ux_dq_flag_open_condition (0016) allows one open row per condition, so a
    condition re-flagged since it was closed has no free slot. That is the queue
    telling you it already carries the problem -- reported as a conflict, and not
    a reason to abandon the other ids in the same command.
    """
    reopened: list[int] = []
    conflicted: list[int] = []
    for flag_id in flag_ids:
        try:
            with db.conn.transaction():
                row = db.fetchone(
                    """
                    UPDATE ops.data_quality_flag
                       SET resolved_at = NULL, resolved_by = NULL,
                           resolution_note = NULL, judgement_basis = NULL,
                           -- Acceptance goes with it. A row that is open again is
                           -- one nobody has decided about, and leaving accepted_at
                           -- set would keep the checks skipping the condition while
                           -- the queue showed it as unjudged.
                           accepted_at = NULL, accepted_by = NULL,
                           accepted_note = NULL
                     WHERE dq_flag_id = %s AND resolved_at IS NOT NULL
                    RETURNING dq_flag_id
                    """,
                    (flag_id,),
                )
        except psycopg.errors.UniqueViolation:
            conflicted.append(int(flag_id))
            continue
        if row is not None:
            reopened.append(int(row["dq_flag_id"]))
    # A label stated with the closure (`dq accept|resolve --label`) was that
    # decision, and goes with it.
    revoke_flag_labels(
        db, reopened, note="flag reopened (dq reopen)", revoked_by=reopened_by
    )
    return reopened, conflicted


# ---------------------------------------------------------------------------
# Stated labels (ops.dq_label, migration 0028)
# ---------------------------------------------------------------------------
#
# What a person said was true about a stretch of a series, for measuring dorq.
# fafnir.dq.labels merges these with the labels it derives from the repairs and
# judgements; this is only the storage.

LABEL_CLASSES = ("data_error", "context_gap", "market_fact")

_LABEL_COLUMNS = (
    "security_id",
    "members",
    "first_date",
    "last_date",
    "class",
    "kind",
    "expect",
    "codes",
    "note",
    "verified",
    "source",
    "decided_by",
    "decided_at",
    "applies_until",
    "statement",
    "period_type",
    "version_no",
    "item",
)


def insert_dq_labels(db: Database, rows: Sequence[dict]) -> list[int]:
    """Write stated labels; return their ids in order.

    Each row carries the columns of ops.dq_label. ``decided_at`` defaults to now;
    ``members``, ``applies_until`` and the statement scope (``statement``,
    ``period_type``, ``version_no``, ``item``, migration 0044) to NULL.
    """
    import json

    if not rows:
        return []
    payload = [
        {
            **{c: r.get(c) for c in _LABEL_COLUMNS},
            "first_date": _iso_date(r["first_date"]),
            "last_date": _iso_date(r.get("last_date") or r["first_date"]),
            "members": (
                sorted({int(m) for m in r["members"]}) if r.get("members") else None
            ),
            "verified": bool(r.get("verified")),
            "n": n,
        }
        for n, r in enumerate(rows)
    ]
    out = db.fetchall(
        """
        INSERT INTO ops.dq_label
            (security_id, members, first_date, last_date, class, kind, expect,
             codes, note, verified, source, decided_by, decided_at, applies_until,
             statement, period_type, version_no, item)
        SELECT x.security_id, x.members, x.first_date, x.last_date, x.class, x.kind,
               NULLIF(x.expect, ''), NULLIF(x.codes, ''), x.note, x.verified,
               x.source, x.decided_by, COALESCE(x.decided_at, now()), x.applies_until,
               NULLIF(x.statement, ''), NULLIF(x.period_type, ''), x.version_no,
               NULLIF(x.item, '')
          FROM jsonb_to_recordset(%s::jsonb) AS x(
                 security_id bigint, members bigint[], first_date date,
                 last_date date, class text, kind text, expect text, codes text,
                 note text, verified boolean, source text, decided_by text,
                 decided_at timestamptz, applies_until timestamptz, statement text,
                 period_type text, version_no integer, item text, n bigint)
         ORDER BY x.n
        RETURNING label_id
        """,
        (json.dumps(payload, default=str),),
    )
    return [int(r["label_id"]) for r in out]


def _iso_date(value) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)[:10]


def list_dq_labels(
    db: Database,
    *,
    security_id: Optional[int] = None,
    since: Optional[date] = None,
    kind: Optional[str] = None,
    include_revoked: bool = False,
    label_ids: Sequence[int] = (),
) -> list[dict]:
    """Stated labels, by security then date. ``since`` keeps the labels whose span
    reaches it."""
    clauses, params = ["TRUE"], []
    if security_id is not None:
        clauses.append("(l.security_id = %s OR %s = ANY(l.members))")
        params += [security_id, security_id]
    if since is not None:
        clauses.append("l.last_date >= %s")
        params.append(since)
    if kind:
        clauses.append("l.kind = %s")
        params.append(kind)
    if label_ids:
        clauses.append("l.label_id = ANY(%s)")
        params.append([int(i) for i in label_ids])
    if not include_revoked:
        clauses.append("l.revoked_at IS NULL")
    return db.fetchall(
        f"""
        SELECT l.label_id, l.security_id, s.primary_symbol, l.members, l.first_date,
               l.last_date, l.class, l.kind, l.expect, l.codes, l.note, l.verified,
               l.source, l.decided_by, l.decided_at, l.applies_until, l.revoked_at,
               l.revoked_by, l.revoked_note, l.statement, l.period_type,
               l.version_no, l.item, l.sample_id, l.sample_item, l.weight
          FROM ops.dq_label l
          LEFT JOIN core.security s ON s.security_id = l.security_id
         WHERE {' AND '.join(clauses)}
         ORDER BY l.security_id NULLS FIRST, l.first_date, l.label_id
        """,
        params,
    )


def revoke_dq_labels(
    db: Database, label_ids: Sequence[int], *, note: str, revoked_by: str
) -> list[int]:
    """Take stated labels back, keeping their record. Returns the ids revoked."""
    if not (note and note.strip()):
        raise ValueError("revoking a label needs a note")
    rows = db.fetchall(
        """
        UPDATE ops.dq_label
           SET revoked_at = now(), revoked_by = %s, revoked_note = %s
         WHERE label_id = ANY(%s) AND revoked_at IS NULL
        RETURNING label_id
        """,
        (revoked_by, note, [int(i) for i in label_ids]),
    )
    return sorted(int(r["label_id"]) for r in rows)


def revoke_flag_labels(
    db: Database, flag_ids: Sequence[int], *, note: str, revoked_by: str
) -> list[int]:
    """Revoke the labels stated with these flags' closures (source dq_flag:<id>)."""
    if not flag_ids:
        return []
    rows = db.fetchall(
        """
        UPDATE ops.dq_label
           SET revoked_at = now(), revoked_by = %s, revoked_note = %s
         WHERE source = ANY(%s) AND revoked_at IS NULL
        RETURNING label_id
        """,
        (revoked_by, note, [f"dq_flag:{int(i)}" for i in flag_ids]),
    )
    return sorted(int(r["label_id"]) for r in rows)


def flags_for_labels(db: Database, flag_ids: Sequence[int]) -> list[dict]:
    """What a label stated with a flag's closure needs: its security, the date it
    is about (and a dorq report's end date), its check and dorq code. A flag on a
    corporate action is about its ex-date. A flag on a
    statement (DR-0913) is about its fiscal date, and carries its statement, period
    type, version and item."""
    if not flag_ids:
        return []
    return db.fetchall(
        f"""
        SELECT f.dq_flag_id, f.security_id, f.check_name, f.table_name,
               COALESCE({_FLAG_DATE_SQL},
                        -- A corporate-action flag (dividend_no_drop, ...) is about
                        -- its ex-date.
                        CASE WHEN f.record_key->>'ex_date'
                                  ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
                             THEN (f.record_key->>'ex_date')::date END,
                        CASE WHEN f.record_key->>'fiscal_date'
                                  ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
                             THEN (f.record_key->>'fiscal_date')::date END) AS d,
               f.record_key->>'statement' AS statement,
               f.record_key->>'period_type' AS period_type,
               CASE WHEN f.record_key->>'version_no' ~ '^[0-9]+$'
                    THEN (f.record_key->>'version_no')::int END AS version_no,
               f.record_key->>'item' AS item,
               CASE WHEN f.detail->>'end_date' ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
                    THEN (f.detail->>'end_date')::date END AS end_date,
               f.detail->>'code' AS code,
               f.detail->'detail'->>'members' AS members
          FROM ops.data_quality_flag f
         WHERE f.dq_flag_id = ANY(%s)
         ORDER BY f.dq_flag_id
        """,
        ([int(i) for i in flag_ids],),
    )


# ---------------------------------------------------------------------------
# Read API (used by duk db datasource and `fafnir status`)
# ---------------------------------------------------------------------------


def read_price_history(
    db: Database,
    symbol: str,
    start_date: Optional[date],
    end_date: Optional[date],
    adjusted: bool,
) -> list[dict]:
    """Return raw or adjusted OHLCV rows for a symbol, ascending by date."""
    security_id = resolve_security_id(db, symbol)
    if security_id is None:
        return []
    relation = "mart.v_daily_price_adjusted" if adjusted else "core.daily_price"
    clauses = ["security_id = %s"]
    params: list[Any] = [security_id]
    if start_date is not None:
        clauses.append("trade_date >= %s")
        params.append(start_date)
    if end_date is not None:
        clauses.append("trade_date <= %s")
        params.append(end_date)
    where = " AND ".join(clauses)
    return db.fetchall(
        f"""
        SELECT trade_date AS date, open, high, low, close, volume
        FROM {relation}
        WHERE {where}
        ORDER BY trade_date ASC
        """,
        params,
    )


def read_security_count(db: Database) -> dict:
    return db.fetchone("""
        SELECT
            count(*)                                   AS securities,
            count(*) FILTER (WHERE is_actively_trading) AS active,
            count(*) FILTER (WHERE delisted_date IS NOT NULL) AS delisted
        FROM core.security
        """) or {}


# ---------------------------------------------------------------------------
# landing.sharadar_file -- the Sharadar file ledger (#50, #52)
# ---------------------------------------------------------------------------


def current_sharadar_full(db: Database, vendor_table: str) -> Optional[dict]:
    """The newest full file of ``vendor_table`` still on disk, or None."""
    return db.fetchone(
        """
        SELECT * FROM landing.sharadar_file
         WHERE vendor_table = %s AND kind = 'full' AND status = 'downloaded'
         ORDER BY fetched_at DESC, file_id DESC
         LIMIT 1
        """,
        (vendor_table,),
    )


def newest_sharadar_file(db: Database, vendor_table: str) -> Optional[dict]:
    """The file of ``vendor_table``, full or delta, fetched last, or None: where
    the next delta starts (#98)."""
    return db.fetchone(
        """
        SELECT * FROM landing.sharadar_file
         WHERE vendor_table = %s
         ORDER BY fetched_at DESC, file_id DESC
         LIMIT 1
        """,
        (vendor_table,),
    )


def sharadar_deltas_after(db: Database, vendor_table: str, file_id: int) -> list[dict]:
    """The delta files of ``vendor_table`` recorded after ``file_id`` and still on
    disk, oldest first: what the nightly price load has not applied (#98)."""
    return db.fetchall(
        """
        SELECT * FROM landing.sharadar_file
         WHERE vendor_table = %s AND kind = 'delta' AND status = 'downloaded'
           AND file_id > %s
         ORDER BY file_id
        """,
        (vendor_table, file_id),
    )


def record_sharadar_file(
    db: Database,
    *,
    vendor_table: str,
    kind: str,
    filters: dict,
    path: str,
    member: Optional[str],
    sha256: str,
    nbytes: int,
    rows: Optional[int],
    columns: Optional[list[str]],
    ingestion_run_id: Optional[int],
) -> tuple[dict, bool]:
    """Record a downloaded file; ``(row, created)``.

    A file whose content the ledger already holds is not recorded again: the
    existing row comes back with ``created`` False. If it had been marked
    superseded or deleted, it is current again -- the vendor is serving it.
    """
    row = db.fetchone(
        """
        INSERT INTO landing.sharadar_file
            (vendor_table, kind, filters, path, member, sha256, bytes, rows,
             columns, ingestion_run_id)
        VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (sha256) DO NOTHING
        RETURNING *
        """,
        (
            vendor_table,
            kind,
            json.dumps(filters, sort_keys=True),
            path,
            member,
            sha256,
            nbytes,
            rows,
            columns,
            ingestion_run_id,
        ),
    )
    if row is not None:
        return row, True
    existing = (
        db.fetchone(
            """
        UPDATE landing.sharadar_file
           SET status = 'downloaded', status_at = now()
         WHERE sha256 = %s AND status <> 'downloaded'
        RETURNING *
        """,
            (sha256,),
        )
        or db.fetchone(
            "SELECT * FROM landing.sharadar_file WHERE sha256 = %s", (sha256,)
        )
    )
    return existing, False


def supersede_sharadar_fulls(db: Database, vendor_table: str, keep_file_id: int) -> int:
    """Mark every other current full file of ``vendor_table`` superseded."""
    rows = db.fetchall(
        """
        UPDATE landing.sharadar_file
           SET status = 'superseded', status_at = now()
         WHERE vendor_table = %s AND kind = 'full' AND status = 'downloaded'
           AND file_id <> %s
        RETURNING file_id
        """,
        (vendor_table, keep_file_id),
    )
    return len(rows)


def sharadar_files_on_disk(db: Database) -> list[dict]:
    """Every ledger row whose file should be on disk (not ``deleted``), oldest
    first: what `sharadar-prune` decides about."""
    return db.fetchall(
        "SELECT * FROM landing.sharadar_file WHERE status <> 'deleted' "
        "ORDER BY file_id"
    )


def sharadar_deleted_paths(db: Database) -> set[str]:
    """The paths of the files the ledger marks deleted."""
    return {
        r["path"]
        for r in db.fetchall(
            "SELECT path FROM landing.sharadar_file WHERE status = 'deleted'"
        )
    }


def mark_sharadar_file_deleted(db: Database, file_id: int) -> None:
    """Mark a file deleted from disk. The row stays: it is the lineage of every
    load that read the file (``landing.sharadar_file.status``)."""
    db.execute(
        "UPDATE landing.sharadar_file SET status = 'deleted', status_at = now() "
        "WHERE file_id = %s",
        (file_id,),
    )


def sharadar_file(db: Database, file_id: int) -> Optional[dict]:
    return db.fetchone(
        "SELECT * FROM landing.sharadar_file WHERE file_id = %s", (file_id,)
    )


def pair_sharadar_tickers(db: Database, file_id: int, tickers_file_id: int) -> None:
    """Record the TICKERS file a full SEP, SFP or SF1 file was fetched with, as its
    ``filters.tickers_file_id`` (#238). Their rows carry the ticker of the day the
    file was fetched: the readers map a key to that ticker through this TICKERS
    file, and `sharadar-prune` keeps it while the full file is kept."""
    db.execute(
        """
        UPDATE landing.sharadar_file
           SET filters = filters || jsonb_build_object('tickers_file_id', %s::bigint)
         WHERE file_id = %s
        """,
        (tickers_file_id, file_id),
    )


# ---------------------------------------------------------------------------
# core.vendor_security / core.vendor_security_event -- a vendor's own view (#58)
# ---------------------------------------------------------------------------

#: core.vendor_security's loaded columns, in COPY order (the key first).
VENDOR_SECURITY_COLUMNS = (
    "vendor",
    "vendor_table",
    "vendor_key",
    "ticker",
    "name",
    "exchange",
    "category",
    "is_delisted",
    "cusips",
    "figi",
    "cik",
    "sic_code",
    "sector",
    "industry",
    "fama_industry",
    "currency",
    "location",
    "first_price_date",
    "last_price_date",
    "first_quarter",
    "last_quarter",
    "related_tickers",
    "attributes",
    "vendor_last_updated",
)
VENDOR_EVENT_COLUMNS = (
    "vendor",
    "vendor_key",
    "event_date",
    "action",
    "ticker",
    "value",
    "contra_ticker",
    "contra_name",
    "contra_vendor_key",
)


class UpsertCounts(NamedTuple):
    inserted: int
    updated: int
    unchanged: int


def _stage_and_upsert(
    db: Database,
    target: str,
    columns: Sequence[str],
    keys: Sequence[str],
    conflict: str,
    rows: Iterable[dict],
    ingestion_run_id: Optional[int],
) -> UpsertCounts:
    """COPY ``rows`` into a temporary table shaped like ``target``, then upsert
    them in one statement. A row whose values all match the stored row is not
    written, so a re-run of the same file changes nothing, ``loaded_at`` and
    ``ingestion_run_id`` included. ``keys`` are the columns of the conflict target
    ``conflict`` (which may wrap them in expressions); the others are updated."""
    cols = ", ".join(columns)
    data = [c for c in columns if c not in keys]
    changed = " OR ".join(f"t.{c} IS DISTINCT FROM EXCLUDED.{c}" for c in data)
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in data)
    n = 0
    # A transaction block, so the temporary table lives until the upsert on an
    # autocommit connection too (a savepoint inside the caller's transaction).
    with db.transaction():
        db.execute(
            f"CREATE TEMP TABLE _stage (LIKE {target} INCLUDING DEFAULTS) "
            "ON COMMIT DROP"
        )
        with db.conn.cursor() as cur:
            with cur.copy(f"COPY _stage ({cols}) FROM STDIN") as copy:
                for row in rows:
                    copy.write_row(
                        [
                            (
                                json.dumps(row[c], sort_keys=True)
                                if isinstance(row[c], dict)
                                else row[c]
                            )
                            for c in columns
                        ]
                    )
                    n += 1
        written = db.fetchall(
            f"""
            INSERT INTO {target} AS t ({cols}, ingestion_run_id)
            SELECT {cols}, %s FROM _stage
            ON CONFLICT ({conflict}) DO UPDATE
               SET {sets}, ingestion_run_id = EXCLUDED.ingestion_run_id,
                   loaded_at = now()
             WHERE {changed}
            RETURNING (xmax = 0) AS inserted
            """,
            (ingestion_run_id,),
        )
        db.execute("DROP TABLE _stage")
    inserted = sum(1 for r in written if r["inserted"])
    return UpsertCounts(inserted, len(written) - inserted, n - len(written))


def upsert_vendor_securities(
    db: Database, rows: Iterable[dict], ingestion_run_id: Optional[int]
) -> UpsertCounts:
    """Upsert a vendor's master rows on ``(vendor, vendor_table, vendor_key)``. The
    rows must be unique on that key."""
    return _stage_and_upsert(
        db,
        "core.vendor_security",
        VENDOR_SECURITY_COLUMNS,
        ("vendor", "vendor_table", "vendor_key"),
        "vendor, vendor_table, vendor_key",
        rows,
        ingestion_run_id,
    )


def upsert_vendor_events(
    db: Database, rows: Iterable[dict], ingestion_run_id: Optional[int]
) -> UpsertCounts:
    """Upsert a vendor's events on their grain, ``(vendor, vendor_key, event_date,
    action, contra_ticker)``. The rows must be unique on it."""
    return _stage_and_upsert(
        db,
        "core.vendor_security_event",
        VENDOR_EVENT_COLUMNS,
        ("vendor", "vendor_key", "event_date", "action", "contra_ticker"),
        "vendor, vendor_key, event_date, action, COALESCE(contra_ticker, '')",
        rows,
        ingestion_run_id,
    )


def vendor_keys_by_ticker(
    db: Database, vendor: str, tables: Sequence[str]
) -> dict[str, str]:
    """``ticker -> vendor_key`` from the vendor's master. A ticker in several of
    ``tables`` takes the key of the first, in the order given."""
    rows = db.fetchall(
        """
        SELECT DISTINCT ON (ticker) ticker, vendor_key
          FROM core.vendor_security
         WHERE vendor = %s AND vendor_table = ANY(%s)
         ORDER BY ticker, array_position(%s::text[], vendor_table)
        """,
        (vendor, list(tables), list(tables)),
    )
    return {r["ticker"]: r["vendor_key"] for r in rows}


def vendor_status(db: Database, vendor: str, order: Sequence[str] = ()) -> dict:
    """What ``fafnir status`` says about a vendor: master rows by table and
    delisted flag (tables in ``order`` first), the event count, and the newest
    master load."""
    tables = db.fetchall(
        """
        SELECT vendor_table,
               count(*) FILTER (WHERE is_delisted IS NOT TRUE) AS listed,
               count(*) FILTER (WHERE is_delisted)             AS delisted
          FROM core.vendor_security
         WHERE vendor = %s
         GROUP BY vendor_table
         ORDER BY array_position(%s::text[], vendor_table), vendor_table
        """,
        (vendor, list(order)),
    )
    events = db.fetchval(
        "SELECT count(*) FROM core.vendor_security_event WHERE vendor = %s", (vendor,)
    )
    last = db.fetchone(
        """
        SELECT ingestion_run_id, endpoint, status, started_at
          FROM ops.ingestion_run
         WHERE source = %s AND endpoint LIKE 'master:%%'
         ORDER BY ingestion_run_id DESC
         LIMIT 1
        """,
        (vendor,),
    )
    return {"tables": tables, "events": int(events or 0), "last_run": last}


def statements_loaded(db: Database) -> bool:
    """Whether the income statement holds a row: what the fundamentals nightly
    applies its deltas to (#106). A reset empties it and keeps the runs."""
    return bool(db.fetchval("SELECT EXISTS (SELECT 1 FROM core.income_statement)"))


def fundamentals_status(db: Database) -> dict:
    """What ``fafnir status`` says about the statements (#102): per table its rows,
    current versions, versions in force, restatements and the fiscal-date range,
    the knowledge sources of the current versions, and the factor panel's rows and
    latest date. Empty tables without the statements (a database mid-migration),
    and no panel until it is created and refreshed."""
    tables = []
    sources: dict[str, int] = {}
    labels = {
        "core.income_statement": "income",
        "core.balance_sheet": "balance",
        "core.cash_flow_statement": "cash",
    }
    for table in STATEMENT_TABLES:
        statement = labels[table]
        if db.fetchval("SELECT to_regclass(%s) IS NOT NULL", (table,)) is not True:
            return {"tables": [], "sources": {}, "panel": None}
        row = db.fetchone(f"""
            SELECT count(*) AS rows,
                   count(*) FILTER (WHERE superseded_at IS NULL) AS versions,
                   count(*) FILTER (WHERE superseded_at IS NULL AND known_to IS NULL)
                       AS in_force,
                   count(*) FILTER (WHERE superseded_at IS NULL AND version_no > 1)
                       AS restated,
                   min(fiscal_date) AS first_fiscal, max(fiscal_date) AS last_fiscal
              FROM {table}
            """)
        tables.append({"statement": statement, **row})
        by_source = db.fetchall(f"""
            SELECT knowledge_source, count(*) AS n FROM {table}
             WHERE superseded_at IS NULL GROUP BY 1
            """)
        for r in by_source:
            source = r["knowledge_source"]
            sources[source] = sources.get(source, 0) + int(r["n"])
    panel = None
    if db.fetchval(
        "SELECT ispopulated FROM pg_matviews"
        " WHERE schemaname = 'mart' AND matviewname = 'fundamental_panel'"
    ):
        panel = db.fetchone(
            "SELECT count(*) AS rows, max(as_of_date) AS latest"
            " FROM mart.fundamental_panel"
        )
    elif db.fetchval("SELECT to_regclass('mart.fundamental_panel') IS NOT NULL"):
        panel = {"rows": None, "latest": None}
    return {"tables": tables, "sources": sources, "panel": panel}


# ---------------------------------------------------------------------------
# core.security_vendor_xref -- the linking engine (#62)
# ---------------------------------------------------------------------------


def link_scope(
    db: Database,
    vendor: str,
    *,
    security_ids: Optional[Sequence[int]] = None,
    first_seen_since: Optional[datetime] = None,
    review: bool = False,
) -> list[dict]:
    """The FMP-minted securities with no open link to ``vendor``: identity, every
    ticker ``core.symbol_xref`` has held for it, and the span of its bars (None
    when it has none). ``security_ids`` and ``first_seen_since`` narrow it.
    ``review`` returns the securities named whatever minted them and whatever links
    they hold: what `vendor link show|accept|reject` (#63) look at."""
    return db.fetchall(
        """
        SELECT s.security_id, s.primary_symbol, s.company_name, s.asset_type,
               s.cik, s.cusip, s.isin, s.is_fund, s.is_etf, s.delisted_date,
               ARRAY(SELECT DISTINCT x.symbol FROM core.symbol_xref x
                      WHERE x.security_id = s.security_id) AS tickers,
               span.first_trade_date, span.last_trade_date
          FROM core.security s
          LEFT JOIN LATERAL (
                SELECT min(p.trade_date) AS first_trade_date,
                       max(p.trade_date) AS last_trade_date
                  FROM core.daily_price p
                 WHERE p.security_id = s.security_id) span ON true
         WHERE (%(review)s OR (s.source = 'fmp' AND NOT EXISTS (
                SELECT 1 FROM core.security_vendor_xref l
                 WHERE l.security_id = s.security_id AND l.vendor = %(vendor)s
                   AND l.valid_to IS NULL)))
           AND (%(ids)s::bigint[] IS NULL OR s.security_id = ANY(%(ids)s::bigint[]))
           AND (%(since)s::timestamptz IS NULL OR s.first_seen_at >= %(since)s)
         ORDER BY s.security_id
        """,
        {
            "vendor": vendor,
            "ids": list(security_ids) if security_ids is not None else None,
            "since": first_seen_since,
            "review": review,
        },
    )


def count_linked(db: Database, vendor: str) -> int:
    """FMP-minted securities that hold an open link to ``vendor``."""
    return int(
        db.fetchval(
            """
            SELECT count(DISTINCT l.security_id)
              FROM core.security_vendor_xref l
              JOIN core.security s USING (security_id)
             WHERE l.vendor = %s AND l.valid_to IS NULL AND s.source = 'fmp'
            """,
            (vendor,),
        )
        or 0
    )


def vendor_link_candidates(
    db: Database, vendor: str, tables: Sequence[str]
) -> list[dict]:
    """The vendor's master rows in ``tables``, each with every ticker it is known
    by (its own, ``related_tickers``, and the other side of its ticker changes)
    and whether an open link already holds its key (``taken``, and ``held_by``:
    the holding security)."""
    return db.fetchall(
        """
        SELECT v.vendor_key, v.vendor_table, v.ticker, v.name, v.cik, v.cusips,
               v.first_price_date, v.last_price_date, v.is_delisted, v.category,
               v.exchange, v.sector, v.industry,
               ARRAY(
                   SELECT DISTINCT t FROM unnest(
                       ARRAY[v.ticker] || COALESCE(v.related_tickers, '{}')
                       || ARRAY(SELECT e.contra_ticker
                                  FROM core.vendor_security_event e
                                 WHERE e.vendor = v.vendor
                                   AND e.vendor_key = v.vendor_key
                                   AND e.action IN ('tickerchangefrom',
                                                    'tickerchangeto')
                                   AND e.contra_ticker IS NOT NULL)) AS t
               ) AS aliases,
               h.security_id IS NOT NULL AS taken,
               h.security_id AS held_by
          FROM core.vendor_security v
          LEFT JOIN LATERAL (
                SELECT l.security_id FROM core.security_vendor_xref l
                 WHERE l.vendor = v.vendor AND l.vendor_key = v.vendor_key
                   AND l.valid_to IS NULL
                 ORDER BY l.security_id
                 LIMIT 1) h ON TRUE
         WHERE v.vendor = %s AND v.vendor_table = ANY(%s)
        """,
        (vendor, list(tables)),
    )


def overlap_scope(db: Database, vendor: str) -> list[dict]:
    """Every FMP-minted security, linked or not: every ticker ``core.symbol_xref``
    has held for it, the span of its bars, and the key of its open link to
    ``vendor`` (None without one). What `vendor overlap` (#68) compares the vendor's
    dead issuers with."""
    return db.fetchall(
        """
        SELECT s.security_id, s.primary_symbol, s.company_name, s.delisted_date,
               ARRAY(SELECT DISTINCT x.symbol FROM core.symbol_xref x
                      WHERE x.security_id = s.security_id) AS tickers,
               span.first_trade_date, span.last_trade_date,
               (SELECT l.vendor_key FROM core.security_vendor_xref l
                 WHERE l.security_id = s.security_id AND l.vendor = %s
                   AND l.valid_to IS NULL
                 ORDER BY l.valid_from DESC LIMIT 1) AS linked_key
          FROM core.security s
          LEFT JOIN LATERAL (
                SELECT min(p.trade_date) AS first_trade_date,
                       max(p.trade_date) AS last_trade_date
                  FROM core.daily_price p
                 WHERE p.security_id = s.security_id) span ON true
         WHERE s.source = 'fmp'
         ORDER BY s.security_id
        """,
        (vendor,),
    )


def count_bars_between(
    db: Database, probes: Sequence[tuple[int, int, date, date]]
) -> dict[int, int]:
    """For each probe ``(id, security_id, lo, hi)``, how many bars the security
    holds in ``lo..hi``: ``{id: count}``, every probe present."""
    out: dict[int, int] = {}
    for i in range(0, len(probes), 5000):
        chunk = probes[i : i + 5000]
        rows = db.fetchall(
            """
            SELECT t.probe,
                   (SELECT count(*) FROM core.daily_price p
                     WHERE p.security_id = t.sid
                       AND p.trade_date BETWEEN t.lo AND t.hi) AS bars
              FROM unnest(%s::int[], %s::bigint[], %s::date[], %s::date[])
                   AS t(probe, sid, lo, hi)
            """,
            [list(c) for c in zip(*chunk)],
        )
        out.update({r["probe"]: int(r["bars"]) for r in rows})
    return out


def first_bars_on_or_after(
    db: Database, probes: Sequence[tuple[int, int, date, date]]
) -> dict[int, tuple[date, Decimal]]:
    """For each probe ``(id, security_id, lo, hi)``, the first stored bar of the
    security in ``lo..hi``: ``{id: (trade_date, close)}``, probes with no bar left
    out. One index probe each, so sampling a few dates of a long history reads a
    few rows, not the history."""
    out: dict[int, tuple[date, Decimal]] = {}
    for i in range(0, len(probes), 5000):
        chunk = probes[i : i + 5000]
        rows = db.fetchall(
            """
            SELECT t.probe, b.trade_date, b.close
              FROM unnest(%s::int[], %s::bigint[], %s::date[], %s::date[])
                   AS t(probe, sid, lo, hi)
             CROSS JOIN LATERAL (
                   SELECT p.trade_date, p.close FROM core.daily_price p
                    WHERE p.security_id = t.sid
                      AND p.trade_date BETWEEN t.lo AND t.hi
                    ORDER BY p.trade_date
                    LIMIT 1) b
            """,
            [list(c) for c in zip(*chunk)],
        )
        out.update({r["probe"]: (r["trade_date"], r["close"]) for r in rows})
    return out


def insert_vendor_link(
    db: Database,
    *,
    security_id: int,
    vendor: str,
    vendor_key: str,
    valid_from: date,
    match_method: str,
    confidence: Optional[float],
    evidence: dict,
    created_by: str,
    note: Optional[str] = None,
    is_feed: bool = False,
) -> None:
    """Open a link from a security to a vendor key. Only a security the vendor
    minted (#71) is fed from the start; #98 assigns every other feed. A feeding
    link clears the frozen-feed marker (ADR 0020): a fed security is not frozen."""
    if is_feed:
        thaw_feed(db, [security_id])
    db.execute(
        """
        INSERT INTO core.security_vendor_xref
            (security_id, vendor, vendor_key, valid_from, match_method, confidence,
             evidence, created_by, note, is_feed)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
        """,
        (
            security_id,
            vendor,
            vendor_key,
            valid_from,
            match_method,
            confidence,
            json.dumps(evidence, default=str, sort_keys=True),
            created_by,
            note,
            is_feed,
        ),
    )


def vendor_action_targets(
    db: Database, vendor: str, security_ids: Optional[Sequence[int]] = None
) -> list[dict]:
    """Every security with an open link to ``vendor``: the key, the link's start,
    whether the vendor feeds it, who minted it, and the span of its bars (None
    without bars). What `ingest sharadar-actions` (#73) loads actions for."""
    return db.fetchall(
        """
        SELECT l.security_id, l.vendor_key, l.valid_from, l.is_feed, s.source,
               s.primary_symbol, span.first_trade_date, span.last_trade_date
          FROM core.security_vendor_xref l
          JOIN core.security s USING (security_id)
          LEFT JOIN LATERAL (
                SELECT min(p.trade_date) AS first_trade_date,
                       max(p.trade_date) AS last_trade_date
                  FROM core.daily_price p
                 WHERE p.security_id = l.security_id) span ON true
         WHERE l.vendor = %s AND l.valid_to IS NULL
           AND (%s::bigint[] IS NULL OR l.security_id = ANY(%s::bigint[]))
         ORDER BY l.security_id
        """,
        (
            vendor,
            list(security_ids) if security_ids is not None else None,
            list(security_ids) if security_ids is not None else None,
        ),
    )


def vendor_actions_outside_span(
    db: Database, vendor: str, security_ids: Optional[Sequence[int]] = None
) -> list[dict]:
    """The vendor's corporate actions on securities another vendor minted, dated on
    or before the open link's start: what `ingest sharadar-actions
    --prune-outside-span` removes. Each with the security's first bar (None without
    bars), which says whether the action reaches a stored price."""
    ids = list(security_ids) if security_ids is not None else None
    return db.fetchall(
        """
        SELECT ca.corporate_action_id, ca.security_id, s.primary_symbol,
               ca.action_type, ca.ex_date, l.valid_from, span.first_trade_date
          FROM core.corporate_action ca
          JOIN core.security s USING (security_id)
          JOIN core.security_vendor_xref l
            ON l.security_id = ca.security_id AND l.vendor = %s
           AND l.valid_to IS NULL
          LEFT JOIN LATERAL (
                SELECT min(p.trade_date) AS first_trade_date
                  FROM core.daily_price p
                 WHERE p.security_id = ca.security_id) span ON true
         WHERE ca.source = %s AND s.source <> %s AND ca.ex_date <= l.valid_from
           AND (%s::bigint[] IS NULL OR ca.security_id = ANY(%s::bigint[]))
         ORDER BY ca.security_id, ca.ex_date, ca.action_type
        """,
        (vendor, vendor, vendor, ids, ids),
    )


def open_flags_on_ex_dates(
    db: Database, checks: Sequence[str], keys: Sequence[tuple[int, date]]
) -> list[int]:
    """The open flags of ``checks`` keyed ``{"ex_date": ...}`` on these
    ``(security_id, ex_date)`` pairs: the flags an action's removal settles."""
    if not keys:
        return []
    rows = db.fetchall(
        """
        SELECT f.dq_flag_id
          FROM ops.data_quality_flag f
          JOIN unnest(%s::bigint[], %s::date[]) AS k(security_id, ex_date)
            ON f.security_id = k.security_id
           AND f.record_key->>'ex_date' = k.ex_date::text
         WHERE f.resolved_at IS NULL AND f.check_name = ANY(%s)
         ORDER BY f.dq_flag_id
        """,
        ([k[0] for k in keys], [k[1] for k in keys], list(checks)),
    )
    return [int(r["dq_flag_id"]) for r in rows]


def vendor_tickers(
    db: Database, vendor: str, keys: Sequence[str]
) -> dict[str, tuple[str, str]]:
    """``vendor_key -> (vendor_table, ticker)`` for the vendor's priced rows
    (``stocks``, ``funds``): which file and which ticker hold a key's prices."""
    rows = db.fetchall(
        """
        SELECT vendor_key, vendor_table, ticker FROM core.vendor_security
         WHERE vendor = %s AND vendor_key = ANY(%s)
           AND vendor_table IN ('stocks', 'funds')
        """,
        (vendor, list(keys)),
    )
    return {r["vendor_key"]: (r["vendor_table"], r["ticker"]) for r in rows}


def vendor_listing(db: Database, vendor: str, vendor_table: str) -> list[dict]:
    """The vendor master's rows for one of its tables, as TICKERS lists them:
    ``vendor_key, ticker, category, is_delisted, currency, first_quarter``, in
    key order. The SF1 probe (#83) draws its sample from ``fundamentals``."""
    return db.fetchall(
        """
        SELECT vendor_key, ticker, category, is_delisted, currency, first_quarter
          FROM core.vendor_security
         WHERE vendor = %s AND vendor_table = %s
         ORDER BY vendor_key
        """,
        (vendor, vendor_table),
    )


def price_dates(db: Database, security_id: int) -> set[date]:
    """Every date the security holds a bar for, whoever supplied it."""
    return {
        r["trade_date"]
        for r in db.fetchall(
            "SELECT trade_date FROM core.daily_price WHERE security_id = %s",
            (security_id,),
        )
    }


def action_dates(db: Database, security_ids: Sequence[int]) -> list[dict]:
    """``(security_id, action_type, ex_date, source)`` of every stored action of
    these securities."""
    out: list[dict] = []
    ids = list(security_ids)
    for i in range(0, len(ids), 5000):
        out.extend(
            db.fetchall(
                """
                SELECT security_id, action_type, ex_date, source
                  FROM core.corporate_action WHERE security_id = ANY(%s)
                """,
                (ids[i : i + 5000],),
            )
        )
    return out


def stored_split_values(
    db: Database, security_ids: Sequence[int], source: str
) -> dict[int, list[tuple[date, Decimal]]]:
    """``security_id -> [(ex_date, new shares per old)]`` of the stored splits one
    source wrote, in date order: on an FMP-minted security, Sharadar's are the
    splits FMP never listed (`vendor correct --split-bearing`)."""
    out: dict[int, list[tuple[date, Decimal]]] = {}
    ids = list(security_ids)
    for i in range(0, len(ids), 5000):
        for r in db.fetchall(
            """
            SELECT security_id, ex_date, split_numerator / split_denominator AS value
              FROM core.corporate_action
             WHERE security_id = ANY(%s) AND action_type = 'split' AND source = %s
               AND split_numerator > 0 AND split_denominator > 0
             ORDER BY security_id, ex_date
            """,
            (ids[i : i + 5000], source),
        ):
            out.setdefault(int(r["security_id"]), []).append(
                (r["ex_date"], Decimal(r["value"]))
            )
    return out


def source_dates(
    db: Database, security_id: int, source: str, start: date, end: date
) -> set[date]:
    """The dates in ``[start, end)`` on which ``source`` holds the bar."""
    return {
        r["trade_date"]
        for r in db.fetchall(
            """
            SELECT trade_date FROM core.daily_price
             WHERE security_id = %s AND source = %s
               AND trade_date >= %s AND trade_date < %s
            """,
            (security_id, source, start, end),
        )
    }


def vendor_events(
    db: Database, vendor: str, keys: Sequence[str], actions: Sequence[str]
) -> list[dict]:
    """The vendor's ``actions`` events for ``keys``, oldest first."""
    return db.fetchall(
        """
        SELECT vendor_key, event_date, action, ticker, contra_ticker
          FROM core.vendor_security_event
         WHERE vendor = %s AND vendor_key = ANY(%s) AND action = ANY(%s)
         ORDER BY vendor_key, event_date, action
        """,
        (vendor, list(keys), list(actions)),
    )


def vendor_renames_since(db: Database, vendor: str, since: date) -> list[dict]:
    """The vendor's ticker changes (``tickerchangefrom``, ``tickerchangeto``) dated
    on or after ``since``: the key, the ticker the event is filed under, and the
    other party's ticker (#238)."""
    return db.fetchall(
        """
        SELECT vendor_key, ticker, contra_ticker
          FROM core.vendor_security_event
         WHERE vendor = %s AND action IN ('tickerchangefrom', 'tickerchangeto')
           AND event_date >= %s
        """,
        (vendor, since),
    )


def vendor_events_since(
    db: Database, vendor: str, actions: Sequence[str], since: date
) -> list[dict]:
    """The vendor's ``actions`` events dated on or after ``since``, oldest first
    per key: what `ingest sharadar-universe` (#93) applies."""
    return db.fetchall(
        """
        SELECT vendor_key, event_date, action, ticker, contra_ticker, contra_name
          FROM core.vendor_security_event
         WHERE vendor = %s AND action = ANY(%s) AND event_date >= %s
         ORDER BY vendor_key, event_date, action
        """,
        (vendor, list(actions), since),
    )


def open_vendor_links(db: Database, vendor: str) -> dict[str, int]:
    """``{vendor_key: security_id}`` for every open link to ``vendor``."""
    return {
        r["vendor_key"]: int(r["security_id"])
        for r in db.fetchall(
            "SELECT vendor_key, security_id FROM core.security_vendor_xref "
            "WHERE vendor = %s AND valid_to IS NULL",
            (vendor,),
        )
    }


def insert_symbol_period(
    db: Database,
    *,
    security_id: int,
    symbol: str,
    valid_from: date,
    valid_to: Optional[date],
    source: str,
) -> bool:
    """One ticker period in ``core.symbol_xref``; False when another security's
    period already starts on that ticker and date (the primary key). A closed
    period never meets the open-period index."""
    return bool(
        db.execute(
            """
            INSERT INTO core.symbol_xref
                (security_id, symbol, valid_from, valid_to, source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (symbol, valid_from) DO NOTHING
            """,
            (security_id, symbol, valid_from, valid_to, source),
        )
    )


def last_successful_run(
    db: Database, source: str, endpoint: str, *, params: Optional[dict] = None
) -> Optional[dict]:
    """The newest successful ``ops.ingestion_run`` of ``source``/``endpoint``; with
    ``params``, the newest whose ``params`` hold those keys and values."""
    return _last_run(db, source, endpoint, ("success",), params)


def last_completed_run(
    db: Database, source: str, endpoint: str, *, params: Optional[dict] = None
) -> Optional[dict]:
    """As :func:`last_successful_run`, counting a 'partial' run too: it quarantined
    some rows and wrote every row it validated, so it finished. Only a run that
    failed, or has not finished, is left out."""
    return _last_run(db, source, endpoint, ("success", "partial"), params)


def _last_run(
    db: Database,
    source: str,
    endpoint: str,
    statuses: tuple[str, ...],
    params: Optional[dict],
) -> Optional[dict]:
    return db.fetchone(
        """
        SELECT ingestion_run_id, started_at, params FROM ops.ingestion_run
         WHERE source = %s AND endpoint = %s AND status = ANY(%s)
           AND (%s::jsonb IS NULL OR params @> %s::jsonb)
         ORDER BY ingestion_run_id DESC LIMIT 1
        """,
        (
            source,
            endpoint,
            list(statuses),
            *[json.dumps(params) if params is not None else None] * 2,
        ),
    )


# ---------------------------------------------------------------------------
# Manual link review (#63)
# ---------------------------------------------------------------------------


def vendor_links_of(db: Database, security_id: int, vendor: str) -> list[dict]:
    """Every link, open and closed, from a security to ``vendor``, newest first."""
    return db.fetchall(
        """
        SELECT * FROM core.security_vendor_xref
         WHERE security_id = %s AND vendor = %s
         ORDER BY valid_from DESC
        """,
        (security_id, vendor),
    )


def open_vendor_link_by_key(
    db: Database, vendor: str, vendor_key: str
) -> Optional[dict]:
    """The open link holding a vendor key, or None."""
    return db.fetchone(
        """
        SELECT * FROM core.security_vendor_xref
         WHERE vendor = %s AND vendor_key = %s AND valid_to IS NULL
        """,
        (vendor, vendor_key),
    )


def close_vendor_link(
    db: Database, vendor: str, vendor_key: str, valid_from: date, valid_to: date
) -> None:
    """Close one link (``valid_to``), which ends it and its feed with it."""
    db.execute(
        """
        UPDATE core.security_vendor_xref SET valid_to = %s
         WHERE vendor = %s AND vendor_key = %s AND valid_from = %s
        """,
        (valid_to, vendor, vendor_key, valid_from),
    )


def vendor_security_rows(db: Database, vendor: str, vendor_key: str) -> list[dict]:
    """A vendor key's master rows, one per vendor table."""
    return db.fetchall(
        """
        SELECT * FROM core.vendor_security
         WHERE vendor = %s AND vendor_key = %s
         ORDER BY vendor_table
        """,
        (vendor, vendor_key),
    )


def vendor_rejections(
    db: Database, vendor: str, security_id: Optional[int] = None
) -> list[dict]:
    """Recorded "not this key" decisions, for one security or all."""
    return db.fetchall(
        """
        SELECT * FROM core.security_vendor_rejection
         WHERE vendor = %s AND (%s::bigint IS NULL OR security_id = %s)
         ORDER BY security_id, vendor_key
        """,
        (vendor, security_id, security_id),
    )


def record_vendor_rejection(
    db: Database,
    *,
    security_id: int,
    vendor: str,
    vendor_key: str,
    rejected_by: str,
    note: str,
    evidence: dict,
) -> None:
    """Record (or restate) that a security is not a vendor key."""
    db.execute(
        """
        INSERT INTO core.security_vendor_rejection
            (security_id, vendor, vendor_key, rejected_by, note, evidence)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (security_id, vendor, vendor_key) DO UPDATE
           SET rejected_by = EXCLUDED.rejected_by, note = EXCLUDED.note,
               evidence = EXCLUDED.evidence, rejected_at = now()
        """,
        (
            security_id,
            vendor,
            vendor_key,
            rejected_by,
            note,
            json.dumps(evidence, default=str, sort_keys=True),
        ),
    )


def delete_vendor_rejection(
    db: Database, security_id: int, vendor: str, vendor_key: str
) -> int:
    """Withdraw a rejection (an accept of the same pair). Returns rows removed."""
    return db.execute(
        """
        DELETE FROM core.security_vendor_rejection
         WHERE security_id = %s AND vendor = %s AND vendor_key = %s
        """,
        (security_id, vendor, vendor_key),
    )


def vendor_link_at(
    db: Database, vendor: str, vendor_key: str, valid_from: date
) -> Optional[dict]:
    """The link, open or closed, that starts on ``valid_from`` for a key: the
    table's primary key, so at most one."""
    return db.fetchone(
        """
        SELECT * FROM core.security_vendor_xref
         WHERE vendor = %s AND vendor_key = %s AND valid_from = %s
        """,
        (vendor, vendor_key, valid_from),
    )


def refresh_open_flag_detail(
    db: Database, dq_flag_id: int, detail: dict, ingestion_run_id: Optional[int]
) -> int:
    """Replace an OPEN flag's ``detail`` with fresher evidence for the same
    condition, and point it at the run that found it. ``detected_at`` stays: the
    condition is the same one, first seen then. Returns rows changed (0 when the
    detail is already this, or the flag has been resolved meanwhile)."""
    return db.execute(
        """
        UPDATE ops.data_quality_flag
           SET detail = %s::jsonb, ingestion_run_id = %s
         WHERE dq_flag_id = %s AND resolved_at IS NULL
           AND detail IS DISTINCT FROM %s::jsonb
        """,
        (json.dumps(detail), ingestion_run_id, dq_flag_id, json.dumps(detail)),
    )


# ---------------------------------------------------------------------------
# Fundamentals (#90): the statement tables (ADR 0018)
# ---------------------------------------------------------------------------


def vendor_links(db: Database, vendor: str) -> list[dict]:
    """Every link to ``vendor``, open and closed: ``security_id, vendor_key,
    valid_from, valid_to``. What the SF1 loader resolves a period through (plan
    §6.2: the link covering the period, else the open one)."""
    return db.fetchall(
        """
        SELECT security_id, vendor_key, valid_from, valid_to
          FROM core.security_vendor_xref
         WHERE vendor = %s
         ORDER BY vendor_key, valid_from
        """,
        (vendor,),
    )


def vendor_table_rows(db: Database, vendor: str, vendor_table: str) -> dict[str, dict]:
    """``vendor_key -> {ticker, currency}`` for one of the vendor's tables: SF1's
    ticker for a permaticker, and the currency it reports in."""
    return {
        r["vendor_key"]: r
        for r in db.fetchall(
            """
            SELECT vendor_key, ticker, currency FROM core.vendor_security
             WHERE vendor = %s AND vendor_table = %s
            """,
            (vendor, vendor_table),
        )
    }


def statement_rows(db: Database, table: str, security_ids: Sequence[int]) -> list[dict]:
    """The current rows (``superseded_at IS NULL``) of a statement table for these
    securities, every version."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.fetchall(
        f"""
        SELECT * FROM {table}
         WHERE security_id = ANY(%s) AND superseded_at IS NULL
         ORDER BY security_id, period_type, fiscal_date, version_no
        """,
        (list(security_ids),),
    )


def insert_statement_rows(db: Database, table: str, rows: Sequence[dict]) -> int:
    """Insert versions of periods, one batch: every row has the first row's columns.
    ``loaded_at`` is the transaction's time; ``extra`` is JSON text (the loader writes
    SF1's numbers exactly). Returns rows inserted."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    if not rows:
        return 0
    cols = list(rows[0])
    marks = ", ".join("%s::jsonb" if c == "extra" else "%s" for c in cols)
    db.executemany(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})",
        [[r[c] for c in cols] for r in rows],
    )
    return len(rows)


def close_statement_version(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    fiscal_date: date,
    version_no: int,
    known_to: date,
) -> int:
    """Set the ``known_to`` of the version in force: the one update the knowledge
    timeline makes, once, with the next version's insert."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.execute(
        f"""
        UPDATE {table} SET known_to = %s
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND version_no = %s AND superseded_at IS NULL AND known_to IS NULL
        """,
        (known_to, security_id, period_type, fiscal_date, version_no),
    )


def supersede_statement_row(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    fiscal_date: date,
    version_no: int,
) -> int:
    """Mark a version's current row superseded: the one update the load timeline
    makes, once, before the corrected row is inserted."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.execute(
        f"""
        UPDATE {table} SET superseded_at = now()
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND version_no = %s AND superseded_at IS NULL
        """,
        (security_id, period_type, fiscal_date, version_no),
    )


def discard_statement_copy(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    fiscal_date: date,
    version_no: int,
) -> int:
    """Delete a version's current row when this transaction wrote it (``loaded_at``
    is the transaction's ``now()``): a re-dating's copy that the same load then
    corrects. Superseding it would leave it beside its correction under one key, both
    loaded at ``now()``. No reader ever saw it, so the load timeline loses nothing.
    Returns rows deleted (0 for a row an earlier load wrote)."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.execute(
        f"""
        DELETE FROM {table}
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND version_no = %s AND superseded_at IS NULL AND loaded_at = now()
        """,
        (security_id, period_type, fiscal_date, version_no),
    )


#: The columns a re-dating sets rather than copies.
_REDATE_SET = (
    "fiscal_date",
    "calendar_date",
    "loaded_at",
    "superseded_at",
    "ingestion_run_id",
)


def redate_statement_period(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    from_date: date,
    to_date: date,
    calendar_date: Optional[date],
    run_id: Optional[int],
) -> int:
    """Re-date a period SF1 moved: copy its current rows, every version, to
    ``to_date`` (values, versions and knowledge intervals as they are, ``extra``
    byte for byte), then supersede the originals, so a read on the load timeline
    before now still finds them. Returns rows copied."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    schema, name = table.split(".")
    cols = [
        r["column_name"]
        for r in db.fetchall(
            """
            SELECT column_name FROM information_schema.columns
             WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position
            """,
            (schema, name),
        )
        if r["column_name"] not in _REDATE_SET
    ]
    kept = ", ".join(cols)
    copied = db.execute(
        f"""
        INSERT INTO {table} ({kept}, fiscal_date, calendar_date, ingestion_run_id)
        SELECT {kept}, %s, coalesce(%s, calendar_date), %s FROM {table}
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND superseded_at IS NULL
        """,
        (to_date, calendar_date, run_id, security_id, period_type, from_date),
    )
    retire_statement_period(
        db,
        table,
        security_id=security_id,
        period_type=period_type,
        fiscal_date=from_date,
    )
    return copied


def redated_statement_pairs(
    db: Database,
    table: str,
    *,
    max_days: int,
    security_ids: Optional[Sequence[int]] = None,
) -> list[dict]:
    """Periods a load kept twice when SF1 re-dated them (``ingest.fundamentals``,
    *Re-dated periods*): two periods of one security and key with current rows, one
    period type and fiscal label, at most ``max_days`` apart, the same first filing
    (or neither filed), the newer first written after the older was last written.
    One row per pair: ``security_id``, ``vendor_key``, ``period_type``,
    ``old_date``, ``new_date``, ``old_runs``."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    ids = list(security_ids) if security_ids is not None else None
    return db.fetchall(
        f"""
        WITH p AS (
            SELECT security_id, vendor_key, period_type, fiscal_year, fiscal_period,
                   fiscal_date, min(loaded_at) AS first_load, max(loaded_at) AS last_load,
                   min(filing_date) FILTER (WHERE version_no = 1
                                              AND knowledge_source = 'filed') AS filing,
                   array_agg(DISTINCT ingestion_run_id) AS runs
              FROM {table}
             WHERE superseded_at IS NULL
               AND (%s::bigint[] IS NULL OR security_id = ANY(%s::bigint[]))
             GROUP BY security_id, vendor_key, period_type, fiscal_year, fiscal_period,
                      fiscal_date)
        SELECT o.security_id, o.vendor_key, o.period_type,
               o.fiscal_date AS old_date, n.fiscal_date AS new_date, o.runs AS old_runs
          FROM p o JOIN p n
            ON n.security_id = o.security_id AND n.vendor_key = o.vendor_key
           AND n.period_type = o.period_type AND n.fiscal_year = o.fiscal_year
           AND n.fiscal_period = o.fiscal_period AND n.fiscal_date <> o.fiscal_date
           AND abs(n.fiscal_date - o.fiscal_date) <= %s
           AND n.filing IS NOT DISTINCT FROM o.filing
           AND n.first_load > o.last_load
         ORDER BY o.security_id, o.period_type, o.fiscal_date, n.fiscal_date
        """,
        (ids, ids, max_days),
    )


def retire_statement_period(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    fiscal_date: date,
) -> int:
    """Supersede every current row of a period: one SF1 no longer files under this
    date. Returns rows superseded."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.execute(
        f"""
        UPDATE {table} SET superseded_at = now()
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND superseded_at IS NULL
        """,
        (security_id, period_type, fiscal_date),
    )


def zero_share_security_ids(
    db: Database,
    table: str,
    columns: Sequence[str],
    security_ids: Optional[Sequence[int]] = None,
) -> list[int]:
    """The securities with a current row of ``table`` holding 0 in any of ``columns``
    (share counts, #491)."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    if not columns:
        return []
    ids = list(security_ids) if security_ids is not None else None
    zero = " OR ".join(f"{c} = 0" for c in columns)
    return [
        int(r["security_id"])
        for r in db.fetchall(
            f"""
            SELECT DISTINCT security_id FROM {table}
             WHERE superseded_at IS NULL AND ({zero})
               AND (%s::bigint[] IS NULL OR security_id = ANY(%s::bigint[]))
             ORDER BY security_id
            """,
            (ids, ids),
        )
    ]


def statement_vendor_keys(
    db: Database, table: str, security_ids: Sequence[int]
) -> set[str]:
    """The vendor keys of these securities' current rows in a statement table."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return {
        r["vendor_key"]
        for r in db.fetchall(
            f"SELECT DISTINCT vendor_key FROM {table}"
            " WHERE security_id = ANY(%s) AND superseded_at IS NULL",
            (list(security_ids),),
        )
    }


def superseded_statement_rows(
    db: Database, table: str, security_ids: Sequence[int]
) -> list[dict]:
    """The superseded rows (the load timeline's history: what a vendor correction
    replaced) of a statement table for these securities, newest load first within a
    version."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    return db.fetchall(
        f"""
        SELECT * FROM {table}
         WHERE security_id = ANY(%s) AND superseded_at IS NOT NULL
         ORDER BY security_id, period_type, fiscal_date, version_no, loaded_at DESC
        """,
        (list(security_ids),),
    )


#: The columns :func:`replace_statement_row` sets rather than copies.
_REPLACE_SET = ("loaded_at", "superseded_at", "ingestion_run_id", "content_hash")


def replace_statement_row(
    db: Database,
    table: str,
    *,
    security_id: int,
    period_type: str,
    fiscal_date: date,
    version_no: int,
    loaded_at: datetime,
    values: dict,
    content_hash: str,
    run_id: Optional[int],
) -> int:
    """Correct a current row as a vendor correction does, for an operator repair:
    supersede it (the one load that wrote it, by ``loaded_at``) and insert a copy with
    ``values`` set and the rest as they were (``extra`` byte for byte), loaded now
    under ``run_id``. A value is never updated in place: the row replaced stays on the
    load timeline. Returns 1, or 0 when the row is no longer current."""
    if table not in STATEMENT_TABLES:
        raise ValueError(f"not a statement table: {table}")
    schema, name = table.split(".")
    cols = [
        r["column_name"]
        for r in db.fetchall(
            """
            SELECT column_name FROM information_schema.columns
             WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position
            """,
            (schema, name),
        )
        if r["column_name"] not in _REPLACE_SET and r["column_name"] not in values
    ]
    where = (security_id, period_type, fiscal_date, version_no, loaded_at)
    done = db.execute(
        f"""
        UPDATE {table} SET superseded_at = now()
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND version_no = %s AND loaded_at = %s AND superseded_at IS NULL
        """,
        where,
    )
    if not done:
        return 0
    kept = ", ".join(cols)
    set_cols = list(values)
    db.execute(
        f"""
        INSERT INTO {table}
               ({kept}, {", ".join(set_cols)}, content_hash, ingestion_run_id)
        SELECT {kept}, {", ".join("%s" for _ in set_cols)}, %s, %s FROM {table}
         WHERE security_id = %s AND period_type = %s AND fiscal_date = %s
           AND version_no = %s AND loaded_at = %s
        """,
        (*[values[c] for c in set_cols], content_hash, run_id, *where),
    )
    return 1


def _move_statements(db: Database, *, from_id: int, to_id: int) -> int:
    """Move a security's statements to the one that survives a merge. A period both
    hold keeps the survivor's versions, as bars do: the victim's are dropped, every
    row of the period, so no period is left with two vendors' version chains. They
    come from SF1's file, which still holds them. Returns rows moved."""
    moved = 0
    for table in STATEMENT_TABLES:
        db.execute(
            f"""
            DELETE FROM {table} v
             WHERE v.security_id = %s
               AND EXISTS (SELECT 1 FROM {table} s
                            WHERE s.security_id = %s
                              AND s.period_type = v.period_type
                              AND s.fiscal_date = v.fiscal_date)
            """,
            (from_id, to_id),
        )
        moved += db.execute(
            f"UPDATE {table} SET security_id = %s WHERE security_id = %s",
            (to_id, from_id),
        )
    return moved


def has_statements(db: Database, security_id: int) -> bool:
    """Whether any statement row hangs off the security."""
    return bool(
        db.fetchval(
            "SELECT "
            + " OR ".join(
                f"EXISTS (SELECT 1 FROM {t} WHERE security_id = %s)"
                for t in STATEMENT_TABLES
            ),
            (security_id,) * len(STATEMENT_TABLES),
        )
    )


# ---------------------------------------------------------------------------
# The factor registry (0049; ADR 0024, ADR 0026)
# ---------------------------------------------------------------------------
def lock_factor_registry(db: Database) -> None:
    """Serialise registry writers for the rest of the transaction.

    A sync reads the stored registry, plans, then writes. Two at once would each
    plan against a state the other is changing; the lock makes the second wait.
    Readers are not blocked.
    """
    db.execute(
        "LOCK TABLE factor.factor_def, factor.model_def, factor.index_def "
        "IN SHARE ROW EXCLUSIVE MODE"
    )


def factor_registry_state(db: Database) -> dict:
    """The stored registry, as :func:`fafnir.factor.registry.plan_sync` reads it:
    factors by code, and model versions by (name, version) with their status,
    hash and index definitions."""
    factors = {row["code"]: row for row in db.fetchall("""
            SELECT code, name, description, factor_family, definition_ref,
                   definition_version, inputs, lookback_sessions,
                   first_observed_date, status
              FROM factor.factor_def
            """)}
    models: dict = {}
    for row in db.fetchall(
        "SELECT model_id, name, version, status, config_hash FROM factor.model_def"
    ):
        models[(row["name"], row["version"])] = {**row, "indices": {}}
    indices = db.fetchall("""
        SELECT m.name, m.version, f.code AS factor, d.method, d.base_date,
               d.base_level
          FROM factor.index_def d
          JOIN factor.model_def m ON m.model_id = d.model_id
          JOIN factor.factor_def f ON f.factor_id = d.factor_id
        """)
    for row in indices:
        models[(row["name"], row["version"])]["indices"][
            (row["factor"], row["method"])
        ] = row
    return {"factors": factors, "models": models}


def _factor_def_params(factor: dict) -> tuple:
    return (
        factor["name"],
        factor["description"],
        factor["factor_family"],
        factor["definition_ref"],
        factor["definition_version"],
        json.dumps(factor["inputs"]),
        factor["lookback_sessions"],
        factor["first_observed_date"],
        factor["status"],
    )


def _factor_ids(db: Database) -> dict[str, int]:
    return {
        r["code"]: r["factor_id"]
        for r in db.fetchall("SELECT code, factor_id FROM factor.factor_def")
    }


def _write_model_factors(db: Database, model_id: int, model: dict) -> None:
    """Replace a draft model's factor rows with the file's. The model must be
    draft: factor.tg_model_factor_frozen refuses otherwise."""
    ids = _factor_ids(db)
    db.execute("DELETE FROM factor.model_factor WHERE model_id = %s", (model_id,))
    db.executemany(
        """
        INSERT INTO factor.model_factor
               (model_id, factor_id, role, position, definition_version,
                orthogonalize_against, descriptor_weights)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            (
                model_id,
                ids[f["code"]],
                f["role"],
                f["position"],
                f["definition_version"],
                [ids[c] for c in f["orthogonalize_against"]],
                json.dumps(f["descriptor_weights"]),
            )
            for f in model["factors"]
        ],
    )


def _publish_model(db: Database, model_id: int) -> None:
    db.execute(
        "UPDATE factor.model_def SET status = 'published', published_at = now() "
        "WHERE model_id = %s AND status = 'draft'",
        (model_id,),
    )


def _model_id(db: Database, model: dict) -> int:
    return db.fetchval(
        "SELECT model_id FROM factor.model_def WHERE name = %s AND version = %s",
        (model["name"], model["version"]),
    )


def apply_factor_registry_sync(db: Database, plan: Any) -> None:
    """Write a :class:`fafnir.factor.registry.SyncPlan`. The caller holds
    :func:`lock_factor_registry`, planned against the state read under it, and
    commits. A plan with refusals is never applied."""
    if plan.refusals:
        raise ValueError("a refused registry sync writes nothing")
    for factor in plan.factors_add:
        db.execute(
            """
            INSERT INTO factor.factor_def
                   (code, name, description, factor_family, definition_ref,
                    definition_version, inputs, lookback_sessions,
                    first_observed_date, status, retired_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s,
                    CASE WHEN %s = 'retired' THEN now() END)
            """,
            (factor["code"], *_factor_def_params(factor), factor["status"]),
        )
    for factor in plan.factors_update:
        db.execute(
            """
            UPDATE factor.factor_def
               SET name = %s, description = %s, factor_family = %s,
                   definition_ref = %s, definition_version = %s,
                   inputs = %s::jsonb, lookback_sessions = %s,
                   first_observed_date = %s, status = %s,
                   updated_at = now(),
                   retired_at = CASE WHEN %s = 'retired'
                                     THEN COALESCE(retired_at, now()) END
             WHERE code = %s
            """,
            (*_factor_def_params(factor), factor["status"], factor["code"]),
        )
    for model in plan.models_add:
        model_id = db.fetchval(
            """
            INSERT INTO factor.model_def
                   (name, version, model_family, config, config_hash, start_date)
            VALUES (%s, %s, %s, %s::jsonb, %s, %s)
            RETURNING model_id
            """,
            (
                model["name"],
                model["version"],
                model["model_family"],
                json.dumps(model["config"]),
                model["config_hash"],
                model["start_date"],
            ),
        )
        _write_model_factors(db, model_id, model)
        if model["status"] == "published":
            _publish_model(db, model_id)
    for model in plan.models_update:
        model_id = _model_id(db, model)
        db.execute(
            """
            UPDATE factor.model_def
               SET model_family = %s, config = %s::jsonb, config_hash = %s,
                   start_date = %s
             WHERE model_id = %s AND status = 'draft'
            """,
            (
                model["model_family"],
                json.dumps(model["config"]),
                model["config_hash"],
                model["start_date"],
                model_id,
            ),
        )
        _write_model_factors(db, model_id, model)
        if model["status"] == "published":
            _publish_model(db, model_id)
    for model in plan.models_publish:
        _publish_model(db, _model_id(db, model))
    ids = _factor_ids(db)
    for model, index in plan.indices_add:
        db.execute(
            """
            INSERT INTO factor.index_def
                   (model_id, factor_id, method, base_date, base_level)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                _model_id(db, model),
                ids[index["factor"]],
                index["method"],
                index["base_date"],
                index["base_level"],
            ),
        )
    for model, index in plan.indices_update:
        db.execute(
            """
            UPDATE factor.index_def
               SET base_date = %s, base_level = %s
             WHERE model_id = %s AND factor_id = %s AND method = %s
            """,
            (
                index["base_date"],
                index["base_level"],
                _model_id(db, model),
                ids[index["factor"]],
                index["method"],
            ),
        )


# ---------------------------------------------------------------------------
# Factor runs: the loader, the store register, retention (ADR 0024, ADR 0026,
# ADR 0029; milestone M6)
# ---------------------------------------------------------------------------
def factor_model_by_label(db: Database, name: str, version: str) -> Optional[dict]:
    """The model version named ``name`` and ``version``, or None."""
    return db.fetchone(
        """
        SELECT model_id, name, version, model_family, config, config_hash,
               start_date, status
          FROM factor.model_def
         WHERE name = %s AND version = %s
        """,
        (name, version),
    )


def factor_model_factors(db: Database, model_id: int) -> list[dict]:
    """The model's factors in position order: id, code, role and position."""
    return db.fetchall(
        """
        SELECT f.factor_id, f.code, mf.role, mf.position
          FROM factor.model_factor mf
          JOIN factor.factor_def f ON f.factor_id = mf.factor_id
         WHERE mf.model_id = %s
         ORDER BY mf.position
        """,
        (model_id,),
    )


def factor_descriptor_codes(db: Database, model_id: Optional[int] = None) -> set[str]:
    """The descriptors a model version names (the keys of its factors'
    ``descriptor_weights``), or, with no model, those any registered version names."""
    rows = db.fetchall(
        """
        SELECT DISTINCT jsonb_object_keys(descriptor_weights) AS code
          FROM factor.model_factor
         WHERE jsonb_typeof(descriptor_weights) = 'object'
           AND (%(model_id)s::bigint IS NULL OR model_id = %(model_id)s::bigint)
        """,
        {"model_id": model_id},
    )
    return {r["code"] for r in rows}


def factor_index_defs(db: Database, model_id: int) -> dict:
    """The model's indices by (factor code, method): id, base date and level."""
    return {
        (r["code"], r["method"]): r
        for r in db.fetchall(
            """
            SELECT d.index_id, f.code, d.method, d.base_date, d.base_level
              FROM factor.index_def d
              JOIN factor.factor_def f ON f.factor_id = d.factor_id
             WHERE d.model_id = %s
            """,
            (model_id,),
        )
    }


def factor_sessions(
    db: Database, date_from: date, date_to: date, exchange_code: str = "NYSE"
) -> list[date]:
    """The open sessions of the exchange's calendar from ``date_from`` to
    ``date_to``, in order."""
    return [
        r["trade_date"]
        for r in db.fetchall(
            """
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open
               AND trade_date BETWEEN %s AND %s
             ORDER BY trade_date
            """,
            (exchange_code, date_from, date_to),
        )
    ]


def factor_production_model(db: Database, name: str) -> Optional[dict]:
    """The production version of the named model, or None (the nightly's model)."""
    return db.fetchone(
        """
        SELECT model_id, name, version, config_hash, start_date
          FROM factor.model_def
         WHERE name = %s AND status = 'production'
        """,
        (name,),
    )


def factor_production_models(db: Database) -> list[dict]:
    """Every production model version with its last current session."""
    return db.fetchall("""
        SELECT m.model_id, m.name, m.version, m.config_hash,
               (SELECT max(c.trade_date) FROM factor.current_run c
                 WHERE c.model_id = m.model_id) AS last_session
          FROM factor.model_def m
         WHERE m.status = 'production'
         ORDER BY m.name
        """)


def factor_last_current_session(db: Database, model_id: int) -> Optional[date]:
    """The model's latest session with a current (promoted) run."""
    return db.fetchval(
        "SELECT max(trade_date) FROM factor.current_run WHERE model_id = %s",
        (model_id,),
    )


def recent_open_sessions(
    db: Database, on_or_before: date, n: int, exchange_code: str = "NYSE"
) -> list[date]:
    """The exchange's ``n`` latest open sessions on or before a date, newest first."""
    return [
        r["trade_date"]
        for r in db.fetchall(
            """
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open AND trade_date <= %s
             ORDER BY trade_date DESC LIMIT %s
            """,
            (exchange_code, on_or_before, n),
        )
    ]


def daily_bar_counts(db: Database, days: Sequence[date]) -> dict:
    """Raw bars held per trade date, for each of ``days`` (0 for a date with none).

    Bounded by the dates' range as well as the list, so the planner prunes
    ``core.daily_price``'s yearly partitions."""
    if not days:
        return {}
    counts = {d: 0 for d in days}
    for r in db.fetchall(
        """
        SELECT trade_date, count(*) AS bars FROM core.daily_price
         WHERE trade_date BETWEEN %s AND %s AND trade_date = ANY(%s)
         GROUP BY trade_date
        """,
        (min(days), max(days), list(days)),
    ):
        counts[r["trade_date"]] = r["bars"]
    return counts


def factor_open_flag_counts(db: Database) -> list[dict]:
    """Open factor flags (``factor_*`` checks) by check and severity."""
    return db.fetchall(r"""
        SELECT check_name, severity, count(*) AS flags
          FROM ops.data_quality_flag
         WHERE resolved_at IS NULL AND check_name LIKE 'factor\_%'
         GROUP BY check_name, severity
         ORDER BY check_name, severity
        """)


def factor_latest_breaches(db: Database, model_id: int) -> list[dict]:
    """The breached diagnostics of the model's most recently loaded promoted run."""
    return db.fetchall(
        """
        WITH latest AS (
            SELECT run_id FROM factor.run
             WHERE model_id = %s AND status = 'promoted'
             ORDER BY loaded_at DESC LIMIT 1)
        SELECT d.run_id::text AS run_id, d.trade_date, d.scope, d.name,
               f.code AS factor_code, d.value, d.threshold
          FROM factor.diagnostic d
          JOIN latest l ON l.run_id = d.run_id
          LEFT JOIN factor.factor_def f ON f.factor_id = d.factor_id
         WHERE d.breached
         ORDER BY d.trade_date NULLS FIRST, d.scope, d.name, f.code
        """,
        (model_id,),
    )


def factor_previous_session(
    db: Database, before: date, exchange_code: str = "NYSE"
) -> Optional[date]:
    """The last open session of the exchange's calendar before ``before``."""
    return db.fetchval(
        """
        SELECT max(trade_date) FROM ref.trading_calendar
         WHERE exchange_code = %s AND is_open AND trade_date < %s
        """,
        (exchange_code, before),
    )


def factor_run(db: Database, run_id: str) -> Optional[dict]:
    """A loaded run's record, or None."""
    return db.fetchone(
        """
        SELECT run_id::text AS run_id, model_id, run_type, date_from, date_to,
               artifact_sha256, status, loaded_at, superseded_at
          FROM factor.run WHERE run_id = %s
        """,
        (run_id,),
    )


def factor_index_levels_before(db: Database, model_id: int, before: date) -> dict:
    """Each of the model's indices' latest stored level before ``before``, by
    (factor code, method)."""
    return {
        (r["code"], r["method"]): r["level"]
        for r in db.fetchall(
            """
            SELECT DISTINCT ON (d.index_id) f.code, d.method, l.level
              FROM factor.index_def d
              JOIN factor.factor_def f ON f.factor_id = d.factor_id
              JOIN factor.index_level l ON l.index_id = d.index_id
             WHERE d.model_id = %s AND l.trade_date < %s
             ORDER BY d.index_id, l.trade_date DESC
            """,
            (model_id, before),
        )
    }


def factor_return_history(
    db: Database, model_id: int, before: date, sessions: int
) -> list[dict]:
    """The model's stored factor returns over the last ``sessions`` dates before
    ``before``: factor code, date, return."""
    return db.fetchall(
        """
        WITH dates AS (
            SELECT DISTINCT trade_date FROM factor.factor_return
             WHERE model_id = %s AND trade_date < %s
             ORDER BY trade_date DESC LIMIT %s)
        SELECT f.code AS factor_code, r.trade_date AS date, r.factor_return
          FROM factor.factor_return r
          JOIN factor.factor_def f ON f.factor_id = r.factor_id
         WHERE r.model_id = %s AND r.trade_date IN (SELECT trade_date FROM dates)
        """,
        (model_id, before, sessions, model_id),
    )


def factor_estu_history(
    db: Database, model_id: int, before: date, sessions: int
) -> list[dict]:
    """The model's stored ``n_estu`` over the last ``sessions`` dates before
    ``before``."""
    return db.fetchall(
        """
        SELECT trade_date AS date, n_estu FROM factor.regression_stat
         WHERE model_id = %s AND trade_date < %s
         ORDER BY trade_date DESC LIMIT %s
        """,
        (model_id, before, sessions),
    )


def factor_current_exposure_file(
    db: Database, model_id: int, trade_date: date
) -> Optional[dict]:
    """The registered exposure file holding the model's current row for the date:
    its path and run."""
    return db.fetchone(
        """
        SELECT p.path, p.run_id::text AS run_id, p.sha256
          FROM factor.current_run c
          JOIN factor.partition p
            ON p.run_id = c.run_id AND p.dataset = 'exposure'
           AND p.model_id = c.model_id
           AND %s BETWEEN p.date_from AND p.date_to
         WHERE c.model_id = %s AND c.trade_date = %s
        """,
        (trade_date, model_id, trade_date),
    )


def _copy_rows(db: Database, table: str, columns: Sequence[str], rows) -> int:
    """COPY ``rows`` into an existing (temporary) table; returns the count."""
    n = 0
    with db.conn.cursor() as cur:
        with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as copy:
            for row in rows:
                copy.write_row(row)
                n += 1
    return n


def promote_factor_run(
    db: Database,
    *,
    run: dict,
    model_id: Optional[int],
    model_sessions: Sequence[date],
    descriptor_sessions: Sequence[date],
    partitions: Sequence[dict],
    factor_returns: Iterable[tuple],
    regression_stats: Iterable[tuple],
    covariances: Iterable[tuple],
    index_levels: Iterable[tuple],
    diagnostics: Iterable[tuple],
) -> dict:
    """Step 4 of a load (ADR 0026 §3), inside the caller's transaction.

    Records the run; replaces the small tables' rows for its dates with its own
    (their natural keys are the model and date, so a later run's rows replace an
    earlier one's); registers its files; makes it current for its model's sessions
    and, where it carries descriptors, for the descriptor sessions; and marks
    superseded every earlier run left current for no session. Returns the counts
    and the superseded run ids. The caller commits, and renames the files only
    after the commit (ADR 0024 §3).
    """
    db.execute(
        """
        INSERT INTO factor.run
               (run_id, model_id, run_type, date_from, date_to, fu_version,
                fu_git_sha, config_hash, inputs, manifest, artifact_sha256,
                row_counts, status, host, started_at, finished_at,
                ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s,
                %s::jsonb, 'promoted', %s, %s, %s, %s)
        """,
        (
            run["run_id"],
            model_id,
            run["run_type"],
            run["date_from"],
            run["date_to"],
            run["fu_version"],
            run["fu_git_sha"],
            run["config_hash"],
            json.dumps(run["inputs"]),
            json.dumps(run["manifest"]),
            run["artifact_sha256"],
            json.dumps(run["row_counts"]),
            run["host"],
            run["started_at"],
            run["finished_at"],
            run["ingestion_run_id"],
        ),
    )
    run_id = run["run_id"]
    counts: dict[str, int] = {}

    db.execute(
        "CREATE TEMP TABLE _fr (factor_id bigint, trade_date date, "
        "factor_return double precision, std_error double precision, "
        "t_stat double precision) ON COMMIT DROP"
    )
    counts["factor_return"] = _copy_rows(
        db,
        "_fr",
        ("factor_id", "trade_date", "factor_return", "std_error", "t_stat"),
        factor_returns,
    )
    db.execute(
        """
        INSERT INTO factor.factor_return
               (model_id, factor_id, trade_date, factor_return, std_error, t_stat,
                run_id)
        SELECT %s, factor_id, trade_date, factor_return, std_error, t_stat, %s
          FROM _fr
        ON CONFLICT (model_id, factor_id, trade_date) DO UPDATE SET
               factor_return = EXCLUDED.factor_return,
               std_error = EXCLUDED.std_error, t_stat = EXCLUDED.t_stat,
               run_id = EXCLUDED.run_id
        """,
        (model_id, run_id),
    )

    db.execute(
        "CREATE TEMP TABLE _rs (trade_date date, n_obs integer, n_estu integer, "
        "r2 double precision, adj_r2 double precision, "
        "condition_number double precision) ON COMMIT DROP"
    )
    counts["regression_stat"] = _copy_rows(
        db,
        "_rs",
        ("trade_date", "n_obs", "n_estu", "r2", "adj_r2", "condition_number"),
        regression_stats,
    )
    db.execute(
        """
        INSERT INTO factor.regression_stat
               (model_id, trade_date, n_obs, n_estu, r2, adj_r2, condition_number,
                run_id)
        SELECT %s, trade_date, n_obs, n_estu, r2, adj_r2, condition_number, %s
          FROM _rs
        ON CONFLICT (model_id, trade_date) DO UPDATE SET
               n_obs = EXCLUDED.n_obs, n_estu = EXCLUDED.n_estu, r2 = EXCLUDED.r2,
               adj_r2 = EXCLUDED.adj_r2,
               condition_number = EXCLUDED.condition_number,
               run_id = EXCLUDED.run_id
        """,
        (model_id, run_id),
    )

    db.execute(
        "CREATE TEMP TABLE _cv (trade_date date, n_factors integer, "
        "packed_upper double precision[], half_life_sessions integer) "
        "ON COMMIT DROP"
    )
    counts["factor_covariance"] = _copy_rows(
        db,
        "_cv",
        ("trade_date", "n_factors", "packed_upper", "half_life_sessions"),
        covariances,
    )
    db.execute(
        """
        INSERT INTO factor.factor_covariance
               (model_id, trade_date, n_factors, packed_upper, half_life_sessions,
                run_id)
        SELECT %s, trade_date, n_factors, packed_upper, half_life_sessions, %s
          FROM _cv
        ON CONFLICT (model_id, trade_date) DO UPDATE SET
               n_factors = EXCLUDED.n_factors,
               packed_upper = EXCLUDED.packed_upper,
               half_life_sessions = EXCLUDED.half_life_sessions,
               run_id = EXCLUDED.run_id
        """,
        (model_id, run_id),
    )

    db.execute(
        "CREATE TEMP TABLE _il (index_id bigint, trade_date date, "
        "level double precision, index_return double precision) ON COMMIT DROP"
    )
    counts["index_level"] = _copy_rows(
        db, "_il", ("index_id", "trade_date", "level", "index_return"), index_levels
    )
    db.execute(
        """
        INSERT INTO factor.index_level (index_id, trade_date, level, index_return,
                                        run_id)
        SELECT index_id, trade_date, level, index_return, %s FROM _il
        ON CONFLICT (index_id, trade_date) DO UPDATE SET
               level = EXCLUDED.level, index_return = EXCLUDED.index_return,
               run_id = EXCLUDED.run_id
        """,
        (run_id,),
    )

    db.execute(
        "CREATE TEMP TABLE _dg (trade_date date, scope text, name text, "
        "factor_id bigint, value double precision, threshold double precision, "
        "breached boolean) ON COMMIT DROP"
    )
    counts["diagnostic"] = _copy_rows(
        db,
        "_dg",
        ("trade_date", "scope", "name", "factor_id", "value", "threshold", "breached"),
        diagnostics,
    )
    db.execute(
        """
        INSERT INTO factor.diagnostic
               (run_id, model_id, trade_date, scope, name, factor_id, value,
                threshold, breached)
        SELECT %s, %s, trade_date, scope, name, factor_id, value, threshold, breached
          FROM _dg
        """,
        (run_id, model_id),
    )

    db.executemany(
        """
        INSERT INTO factor.partition
               (run_id, dataset, model_id, year, path, sha256, row_count,
                date_from, date_to, columns, is_current)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, true)
        """,
        [
            (
                run_id,
                p["dataset"],
                p["model_id"],
                p["year"],
                p["path"],
                p["sha256"],
                p["row_count"],
                p["date_from"],
                p["date_to"],
                json.dumps(p["columns"]),
            )
            for p in partitions
        ],
    )
    counts["partition"] = len(partitions)

    current = [(model_id, d) for d in model_sessions] if model_id is not None else []
    current += [(None, d) for d in descriptor_sessions]
    db.executemany(
        """
        INSERT INTO factor.current_run (model_id, trade_date, run_id)
        VALUES (%s, %s, %s)
        ON CONFLICT ON CONSTRAINT ux_current_run_model_date
        DO UPDATE SET run_id = EXCLUDED.run_id
        """,
        [(m, d, run_id) for m, d in current],
    )
    counts["current_run"] = len(current)

    superseded = [
        r["run_id"]
        for r in db.fetchall(
            """
            UPDATE factor.run r SET status = 'superseded', superseded_at = now()
             WHERE r.status = 'promoted' AND r.run_id <> %s
               AND NOT EXISTS (SELECT 1 FROM factor.current_run c
                                WHERE c.run_id = r.run_id)
            RETURNING r.run_id::text AS run_id
            """,
            (run_id,),
        )
    ]
    if superseded:
        db.execute(
            "UPDATE factor.partition SET is_current = false "
            "WHERE run_id = ANY(%s::uuid[])",
            (superseded,),
        )
    return {"counts": counts, "superseded": superseded}


def factor_runs(
    db: Database,
    *,
    model: Optional[str] = None,
    since: Optional[date] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """Loaded runs, newest first: the model label, dates, status and counts."""
    where, params = ["true"], []
    if model is not None:
        where.append("(m.name = %s OR m.name || '.' || m.version = %s)")
        params += [model, model]
    if since is not None:
        where.append("r.date_to >= %s")
        params.append(since)
    sql = f"""
        SELECT r.run_id::text AS run_id, m.name AS model, m.version,
               r.run_type, r.date_from, r.date_to, r.status, r.fu_version,
               r.loaded_at, r.superseded_at, r.row_counts,
               (SELECT count(*) FROM factor.current_run c
                 WHERE c.run_id = r.run_id) AS current_sessions
          FROM factor.run r
          LEFT JOIN factor.model_def m ON m.model_id = r.model_id
         WHERE {' AND '.join(where)}
         ORDER BY r.loaded_at DESC, r.run_id
    """
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    return db.fetchall(sql, params)


def factor_partitions(db: Database) -> list[dict]:
    """Every registered file with its run's status and when it was superseded."""
    return db.fetchall("""
        SELECT p.partition_id, p.run_id::text AS run_id, p.dataset, p.model_id,
               p.year, p.path, p.sha256, p.row_count, p.is_current,
               r.status AS run_status, r.superseded_at
          FROM factor.partition p
          JOIN factor.run r ON r.run_id = p.run_id
         ORDER BY p.path
        """)


def factor_known_run_ids(db: Database, run_ids: Sequence[str]) -> set[str]:
    """Of ``run_ids``, those with a ``factor.run`` row."""
    if not run_ids:
        return set()
    return {
        r["run_id"]
        for r in db.fetchall(
            "SELECT run_id::text AS run_id FROM factor.run "
            "WHERE run_id::text = ANY(%s)",
            (list(run_ids),),
        )
    }


def delete_factor_partitions(db: Database, partition_ids: Sequence[int]) -> int:
    """Remove the register rows of files that were deleted from the store."""
    if not partition_ids:
        return 0
    return db.execute(
        "DELETE FROM factor.partition WHERE partition_id = ANY(%s)",
        (list(partition_ids),),
    )


def factor_model_versions(db: Database, name: str) -> list[dict]:
    """Every version of a model, newest published first."""
    return db.fetchall(
        """
        SELECT model_id, name, version, status, published_at, created_at,
               (SELECT count(*) FROM factor.run r
                 WHERE r.model_id = m.model_id) AS runs
          FROM factor.model_def m
         WHERE name = %s
         ORDER BY published_at DESC NULLS LAST, created_at DESC
        """,
        (name,),
    )


def factor_model_partitions(db: Database, model_id: int) -> list[dict]:
    """The model version's registered exposure files."""
    return db.fetchall(
        """
        SELECT partition_id, path, run_id::text AS run_id, row_count
          FROM factor.partition
         WHERE dataset = 'exposure' AND model_id = %s
         ORDER BY path
        """,
        (model_id,),
    )


def set_factor_model_production(db: Database, model_id: int, name: str) -> list[str]:
    """Make the model version production and its name's previous production
    version superseded, in the caller's transaction. Returns the versions that
    stopped being production."""
    demoted = [
        r["version"]
        for r in db.fetchall(
            """
            UPDATE factor.model_def SET status = 'superseded'
             WHERE name = %s AND status = 'production' AND model_id <> %s
            RETURNING version
            """,
            (name, model_id),
        )
    ]
    db.execute(
        "UPDATE factor.model_def SET status = 'production' WHERE model_id = %s",
        (model_id,),
    )
    return demoted


def factor_production_gaps(db: Database, exchange_code: str = "NYSE") -> list[dict]:
    """For each production model, the sessions between its first and last current
    session that have no current run (``factor_run_gap``)."""
    return db.fetchall(
        """
        WITH span AS (
            SELECT m.model_id, m.name, m.version,
                   min(c.trade_date) AS first_date, max(c.trade_date) AS last_date
              FROM factor.model_def m
              JOIN factor.current_run c ON c.model_id = m.model_id
             WHERE m.status = 'production'
             GROUP BY m.model_id, m.name, m.version)
        SELECT s.model_id, s.name, s.version, t.trade_date
          FROM span s
          JOIN ref.trading_calendar t
            ON t.exchange_code = %s AND t.is_open
           AND t.trade_date BETWEEN s.first_date AND s.last_date
         WHERE NOT EXISTS (SELECT 1 FROM factor.current_run c
                            WHERE c.model_id = s.model_id
                              AND c.trade_date = t.trade_date)
         ORDER BY s.model_id, t.trade_date
        """,
        (exchange_code,),
    )


def factor_runs_loaded_since(db: Database, days: int) -> list[dict]:
    """Promoted runs of a model loaded in the last ``days`` days: what the nightly
    re-checks on stored data."""
    return db.fetchall(
        """
        SELECT run_id::text AS run_id, model_id, date_from, date_to, manifest
          FROM factor.run
         WHERE status = 'promoted' AND model_id IS NOT NULL
           AND loaded_at >= now() - make_interval(days => %s)
         ORDER BY loaded_at
        """,
        (days,),
    )


def factor_model_labels(db: Database) -> dict[int, str]:
    """Every model version's ``name.version`` by id."""
    return {
        r["model_id"]: f"{r['name']}.{r['version']}"
        for r in db.fetchall("SELECT model_id, name, version FROM factor.model_def")
    }


def factor_current_runs(
    db: Database, model_id: int, date_from: date, date_to: date
) -> dict:
    """The model's current run for each session in the range, by date."""
    return {
        r["trade_date"]: r["run_id"]
        for r in db.fetchall(
            """
            SELECT trade_date, run_id::text AS run_id FROM factor.current_run
             WHERE model_id = %s AND trade_date BETWEEN %s AND %s
            """,
            (model_id, date_from, date_to),
        )
    }


def factor_current_exposure_files(
    db: Database, model_id: int, date_from: date, date_to: date
) -> list[dict]:
    """The registered, current exposure files of the model overlapping the range."""
    return db.fetchall(
        """
        SELECT path, run_id::text AS run_id FROM factor.partition
         WHERE dataset = 'exposure' AND model_id = %s AND is_current
           AND date_to >= %s AND date_from <= %s
         ORDER BY path
        """,
        (model_id, date_from, date_to),
    )


def factor_current_small_tables(
    db: Database, model_id: int, date_from: date, date_to: date
) -> dict:
    """The model's stored factor returns, regression statistics and index levels
    over the range, whichever run each row now belongs to."""
    return {
        "factor_return": db.fetchall(
            """
            SELECT f.code AS factor_code, r.trade_date AS date, r.factor_return
              FROM factor.factor_return r
              JOIN factor.factor_def f ON f.factor_id = r.factor_id
             WHERE r.model_id = %s AND r.trade_date BETWEEN %s AND %s
            """,
            (model_id, date_from, date_to),
        ),
        "regression_stat": db.fetchall(
            """
            SELECT trade_date AS date, n_estu FROM factor.regression_stat
             WHERE model_id = %s AND trade_date BETWEEN %s AND %s
            """,
            (model_id, date_from, date_to),
        ),
        "index_level": db.fetchall(
            """
            SELECT f.code AS factor_code, d.method, l.trade_date AS date, l.level,
                   l.index_return
              FROM factor.index_level l
              JOIN factor.index_def d ON d.index_id = l.index_id
              JOIN factor.factor_def f ON f.factor_id = d.factor_id
             WHERE d.model_id = %s AND l.trade_date BETWEEN %s AND %s
            """,
            (model_id, date_from, date_to),
        ),
    }


def write_factor_flags(db: Database, conditions: Sequence[dict]) -> int:
    """Insert factor DQ conditions as flags, once per open (or accepted) condition.

    Each condition is ``check``, ``severity``, ``key`` and ``detail``; the key is
    the flag's ``record_key`` and ``table_name`` is ``factor.run``. Returns the
    number of new flags.

    Before 3.90.1 the nightly's keys also held the span judged (``from``, ``to``)
    and no ``last_missing``. Such a flag, open or accepted, still answers for the
    same condition where its session is inside that span.
    """
    written = 0
    for c in conditions:
        row = db.fetchone(
            """
            INSERT INTO ops.data_quality_flag
                   (security_id, table_name, record_key, check_name, severity,
                    detail, detected_at)
            SELECT NULL, 'factor.run', %s::jsonb, %s, %s, %s::jsonb, now()
             WHERE NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = %s AND f.security_id IS NULL
                       AND (f.record_key = %s::jsonb
                            OR (f.record_key - 'from' - 'to'
                                    = %s::jsonb - 'last_missing'
                                AND %s::text BETWEEN f.record_key->>'from'
                                                 AND f.record_key->>'to'))
                       AND (f.resolved_at IS NULL OR f.accepted_at IS NOT NULL))
            RETURNING 1
            """,
            (
                json.dumps(c["key"], sort_keys=True),
                c["check"],
                c["severity"],
                json.dumps(c["detail"], default=str),
                c["check"],
                json.dumps(c["key"], sort_keys=True),
                json.dumps(c["key"], sort_keys=True),
                c["key"].get("last_missing", c["key"].get("date")),
            ),
        )
        written += row is not None
    return written


# ---------------------------------------------------------------------------
# Economic series: Treasury rates from FRED (ADR 0027, migration 0050)
# ---------------------------------------------------------------------------
def economic_series(
    db: Database, source: str, codes: Optional[Sequence[str]] = None
) -> list[dict]:
    """The series ``source`` supplies, in code order, each with the latest
    observation date stored for it (``last_obs_date``, None when it holds none).
    ``codes`` narrows the list; a code that is not a series is simply absent."""
    return db.fetchall(
        """
        SELECT s.series_id, s.series_code, s.title, s.units, s.frequency,
               s.quote_convention, s.tenor_months, s.yc_tenor, s.is_risk_free,
               (SELECT max(o.obs_date) FROM core.economic_observation o
                 WHERE o.series_id = s.series_id) AS last_obs_date
          FROM core.economic_series s
         WHERE s.source = %s
           AND (%s::text[] IS NULL OR s.series_code = ANY(%s::text[]))
         ORDER BY s.series_code
        """,
        (source, list(codes) if codes else None, list(codes) if codes else None),
    )


def set_economic_series_title(db: Database, series_id: int, title: str) -> bool:
    """Record the title the source gives a series. True when it changed."""
    row = db.fetchone(
        """
        UPDATE core.economic_series SET title = %s, updated_at = now()
         WHERE series_id = %s AND title IS DISTINCT FROM %s
        RETURNING series_id
        """,
        (title, series_id, title),
    )
    return row is not None


class ObservationCounts(NamedTuple):
    new: int  # an observation date the series did not hold
    revised: int  # a date it held, at a different value: a new vintage
    unchanged: int  # a date it held at this value: nothing written


def write_economic_observations(
    db: Database,
    series_id: int,
    source: str,
    rows: Iterable[tuple[date, Any, date, str]],
    *,
    seen_on: date,
    ingestion_run_id: Optional[int],
) -> ObservationCounts:
    """Store ``rows`` of ``(obs_date, value, vintage_date, vintage_source)`` for
    one series, as vintages.

    - A date the series does not hold is written with the vintage the row carries.
    - A date it holds at the same value (as numbers: 5.2 is 5.20) writes nothing,
      so loading the same answer twice changes nothing.
    - A date it holds at another value is a revision: a new row whose vintage is
      ``seen_on`` and ``observed``, whatever the row carried, because the day
      fafnir saw the change is the only date it has for it. The earlier vintage
      stays. Two revisions seen on one day leave that day's last value.
    """
    staged = 0
    with db.transaction():
        db.execute(
            "CREATE TEMP TABLE _obs_stage (obs_date date, value numeric, "
            "vintage_date date, vintage_source text) ON COMMIT DROP"
        )
        with db.conn.cursor() as cur:
            with cur.copy(
                "COPY _obs_stage (obs_date, value, vintage_date, vintage_source) "
                "FROM STDIN"
            ) as copy:
                for row in rows:
                    copy.write_row(row)
                    staged += 1
        written = db.fetchall(
            """
            WITH judged AS (
                SELECT st.obs_date, st.value, st.vintage_date, st.vintage_source,
                       cur.value AS stored
                  FROM _obs_stage st
                  LEFT JOIN LATERAL (
                        SELECT o.value FROM core.economic_observation o
                         WHERE o.series_id = %(series_id)s
                           AND o.obs_date = st.obs_date
                         ORDER BY o.vintage_date DESC LIMIT 1) cur ON TRUE
            )
            INSERT INTO core.economic_observation AS t
                   (series_id, obs_date, vintage_date, vintage_source, value,
                    source, ingestion_run_id)
            SELECT %(series_id)s, j.obs_date,
                   CASE WHEN j.stored IS NULL THEN j.vintage_date
                        ELSE %(seen_on)s END,
                   CASE WHEN j.stored IS NULL THEN j.vintage_source
                        ELSE 'observed' END,
                   j.value, %(source)s, %(run_id)s
              FROM judged j
             WHERE j.stored IS NULL OR j.stored <> j.value
            ON CONFLICT (series_id, obs_date, vintage_date) DO UPDATE
               SET value = EXCLUDED.value,
                   vintage_source = EXCLUDED.vintage_source,
                   ingestion_run_id = EXCLUDED.ingestion_run_id,
                   loaded_at = now()
            RETURNING (SELECT count(*) FROM core.economic_observation o
                        WHERE o.series_id = t.series_id
                          AND o.obs_date = t.obs_date) AS vintages_before
            """,
            {
                "series_id": series_id,
                "seen_on": seen_on,
                "source": source,
                "run_id": ingestion_run_id,
            },
        )
        db.execute("DROP TABLE _obs_stage")
    # The RETURNING subquery reads the statement's snapshot: 0 vintages before
    # means the date was new, anything else that it was revised.
    new = sum(1 for r in written if r["vintages_before"] == 0)
    return ObservationCounts(new, len(written) - new, staged - len(written))


# ---------------------------------------------------------------------------
# Treasury inflation-protected securities (ADR 0046, migration 0078)
# ---------------------------------------------------------------------------
def tips_reference_cpi_last(db: Database) -> Optional[date]:
    """The last day whose reference CPI is stored."""
    return db.fetchval("SELECT max(index_date) FROM core.tips_reference_cpi")


def tips_terms(db: Database) -> dict[str, dict]:
    """Each TIPS held, by CUSIP, with what a price file is checked against."""
    rows = db.fetchall(
        "SELECT cusip, coupon_pct, maturity_date, original_issue_date, "
        "first_known_on FROM core.tips_security"
    )
    return {r["cusip"]: r for r in rows}


def tips_price_file_day(db: Database, sha256: str) -> Optional[date]:
    """The day a price file with these bytes was loaded as."""
    return db.fetchval(
        "SELECT min(price_date) FROM core.tips_price WHERE source_sha256 = %s",
        (sha256,),
    )


def _write_once(
    db: Database,
    table: str,
    key: Sequence[str],
    values: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    source: str,
    ingestion_run_id: Optional[int],
) -> tuple[int, list[dict]]:
    """Insert the rows ``table`` does not hold, and return how many, with every row
    it holds at another value: its key, and both sides as JSON (``held``, ``sent``).
    A held row is never changed. ``table`` and the columns are the caller's literals."""
    columns = [*key, *values]
    names = ", ".join(columns)
    match = " AND ".join(f"t.{c} = s.{c}" for c in key)

    def side(alias: str) -> str:
        return "jsonb_build_object({})".format(
            ", ".join(f"'{c}', {alias}.{c}::text" for c in values)
        )

    with db.transaction():
        db.execute(f"""
            CREATE TEMP TABLE _tips_stage ON COMMIT DROP AS
            SELECT {names} FROM {table} WITH NO DATA
            """)
        with db.conn.cursor() as cur:
            with cur.copy(f"COPY _tips_stage ({names}) FROM STDIN") as copy:
                for row in rows:
                    copy.write_row(row)
        differ = db.fetchall(f"""
            SELECT {", ".join(f"s.{c}" for c in key)},
                   {side("t")} AS held, {side("s")} AS sent
              FROM _tips_stage s JOIN {table} t ON {match}
             WHERE ({", ".join(f"t.{c}" for c in values)})
                   IS DISTINCT FROM ({", ".join(f"s.{c}" for c in values)})
             ORDER BY {", ".join(f"s.{c}" for c in key)}
            """)
        written = db.fetchall(
            f"""
            INSERT INTO {table} ({names}, source, ingestion_run_id)
            SELECT {names}, %s, %s FROM _tips_stage
            ON CONFLICT ({", ".join(key)}) DO NOTHING
            RETURNING 1 AS one
            """,
            (source, ingestion_run_id),
        )
        db.execute("DROP TABLE _tips_stage")
    return len(written), differ


def write_tips_securities(
    db: Database, issues: Sequence[dict], **lineage
) -> tuple[int, list[dict]]:
    """Store the issues not held (:func:`_write_once`)."""
    values = (
        "security_type",
        "original_term",
        "coupon_pct",
        "dated_date",
        "original_issue_date",
        "maturity_date",
        "ref_cpi_dated_date",
        "first_known_on",
    )
    rows = [[i["cusip"], *(i[v] for v in values)] for i in issues]
    return _write_once(db, "core.tips_security", ("cusip",), values, rows, **lineage)


def write_tips_auctions(
    db: Database, auctions: Sequence[Any], **lineage
) -> tuple[int, list[dict]]:
    """Store the auctions not held (:func:`_write_once`)."""
    key = ("cusip", "issue_date")
    values = (
        "announced_on",
        "auction_date",
        "is_reopening",
        "high_yield_pct",
        "adjusted_price",
        "index_ratio",
        "par_awarded",
    )
    rows = [[getattr(a, c) for c in (*key, *values)] for a in auctions]
    return _write_once(db, "core.tips_auction", key, values, rows, **lineage)


def write_tips_reference_cpi(
    db: Database, days: Sequence[Any], **lineage
) -> tuple[int, list[dict]]:
    """Store the days not held (:func:`_write_once`)."""
    values = ("ref_cpi", "published_on", "source_file")
    rows = [[getattr(d, c) for c in ("index_date", *values)] for d in days]
    return _write_once(
        db, "core.tips_reference_cpi", ("index_date",), values, rows, **lineage
    )


class TipsPriceCounts(NamedTuple):
    new: int
    filled: int  # a price missing from an earlier file of the day
    unchanged: int
    differ: list[dict]  # held at another value: left as it is


def write_tips_prices(
    db: Database,
    price_date: date,
    rows: Sequence[Any],
    *,
    source: str,
    sha256: str,
    ingestion_run_id: Optional[int],
) -> TipsPriceCounts:
    """Store one day's prices. A held price is never changed; one that is NULL is
    filled when the file agrees with the rest of the row."""
    held = {
        r["cusip"]: r
        for r in db.fetchall(
            "SELECT cusip, buy, sell, end_of_day FROM core.tips_price "
            "WHERE price_date = %s",
            (price_date,),
        )
    }
    prices = ("buy", "sell", "end_of_day")
    new = filled = unchanged = 0
    differ = []
    for row in rows:
        now = held.get(row.cusip)
        sent = {p: getattr(row, p) for p in prices}
        if now is not None:
            if any(
                now[p] is not None and sent[p] is not None and now[p] != sent[p]
                for p in prices
            ):
                differ.append(
                    {
                        "cusip": row.cusip,
                        "held": {
                            p: None if now[p] is None else str(now[p]) for p in prices
                        },
                        "sent": {
                            p: None if sent[p] is None else str(sent[p]) for p in prices
                        },
                    }
                )
                continue
            if all(now[p] is not None or sent[p] is None for p in prices):
                unchanged += 1
                continue
            filled += 1
        else:
            new += 1
        db.execute(
            """
            INSERT INTO core.tips_price AS t
                (cusip, price_date, buy, sell, end_of_day, source, source_sha256,
                 ingestion_run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (cusip, price_date) DO UPDATE
               SET buy = coalesce(t.buy, EXCLUDED.buy),
                   sell = coalesce(t.sell, EXCLUDED.sell),
                   end_of_day = coalesce(t.end_of_day, EXCLUDED.end_of_day),
                   source_sha256 = EXCLUDED.source_sha256,
                   ingestion_run_id = EXCLUDED.ingestion_run_id,
                   loaded_at = now()
            """,
            (
                row.cusip,
                price_date,
                row.buy,
                row.sell,
                row.end_of_day,
                source,
                sha256,
                ingestion_run_id,
            ),
        )
    return TipsPriceCounts(new, filled, unchanged, differ)


def tips_estimates_exist(db: Database) -> bool:
    """Whether any TIPS price estimate is stored."""
    return db.fetchval("SELECT EXISTS (SELECT FROM core.tips_price_estimate)")


def real_yields_since(
    db: Database, series: Mapping[int, str], since: date
) -> dict[date, dict[int, Decimal]]:
    """The latest vintage of these indicator series, keyed as ``series`` is, on each
    day from ``since`` on which every one of them has a value."""
    keys = {code: key for key, code in series.items()}
    days: dict[date, dict[int, Decimal]] = {}
    for r in db.fetchall(
        """
        SELECT DISTINCT ON (s.code, v.obs_date) s.code, v.obs_date, v.value
          FROM core.indicator_series s
          JOIN core.indicator_vintage v USING (indicator_id)
         WHERE s.code = ANY(%s) AND v.obs_date >= %s
         ORDER BY s.code, v.obs_date, v.realtime_start DESC, v.vintage_id DESC
        """,
        (list(keys), since),
    ):
        if r["value"] is not None:
            days.setdefault(r["obs_date"], {})[keys[r["code"]]] = r["value"]
    return {d: v for d, v in days.items() if len(v) == len(keys)}


def _write_versions(
    db: Database,
    table: str,
    key: Sequence[str],
    values: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    extra: Mapping[str, Any],
) -> list[dict]:
    """Insert, under its ``known_on``, each row whose ``values`` are not those of the
    latest version ``table`` holds for ``key``, and return the keys written. A row
    whose ``known_on`` is not after the latest version's waits for a later run, so no
    version is ever replaced. ``table`` and the columns are the caller's literals."""
    columns = [*key, "known_on", "known_on_source", *values]
    names = ", ".join(columns)
    latest = " AND ".join(f"t.{c} = s.{c}" for c in key)
    with db.transaction():
        db.execute(f"""
            CREATE TEMP TABLE _tips_stage ON COMMIT DROP AS
            SELECT {names} FROM {table} WITH NO DATA
            """)
        with db.conn.cursor() as cur:
            with cur.copy(f"COPY _tips_stage ({names}) FROM STDIN") as copy:
                for row in rows:
                    copy.write_row(row)
        db.execute("ANALYZE _tips_stage")
        written = db.fetchall(
            f"""
            INSERT INTO {table} ({names}, {", ".join(extra)})
            SELECT {", ".join(f"s.{c}" for c in columns)}, {", ".join(["%s"] * len(extra))}
              FROM _tips_stage s
              LEFT JOIN LATERAL (
                    SELECT t.* FROM {table} t WHERE {latest}
                     ORDER BY t.known_on DESC LIMIT 1) h ON true
             WHERE h.known_on IS NULL
                OR (h.known_on < s.known_on
                    AND ({", ".join(f"h.{c}" for c in values)})
                        IS DISTINCT FROM ({", ".join(f"s.{c}" for c in values)}))
            RETURNING {", ".join(key)}
            """,
            tuple(extra.values()),
        )
        db.execute("DROP TABLE _tips_stage")
    return written


def write_tips_real_curve(
    db: Database,
    days: Iterable[tuple[Any, date, str]],
    *,
    source: str,
    ingestion_run_id: Optional[int],
) -> list[date]:
    """Store the curve days that are new or revised, each ``(day, known_on,
    known_on_source)``, and return their dates."""
    values = ("beta0", "beta1", "beta2", "beta3", "tau1", "tau2")
    rows = (
        (c.curve_date, known_on, how, *(getattr(c, v) for v in values))
        for c, known_on, how in days
    )
    written = _write_versions(
        db,
        "core.tips_real_curve",
        ("curve_date",),
        values,
        rows,
        extra={"source": source, "ingestion_run_id": ingestion_run_id},
    )
    return [r["curve_date"] for r in written]


def write_tips_price_estimates(
    db: Database, rows: Iterable[Sequence[Any]], *, ingestion_run_id: Optional[int]
) -> int:
    """Store the estimates that are new or differ from the latest version held, each
    ``(cusip, price_date, known_on, known_on_source, price, method, curve_date)``."""
    return len(
        _write_versions(
            db,
            "core.tips_price_estimate",
            ("cusip", "price_date"),
            ("price", "method", "curve_date"),
            rows,
            extra={"ingestion_run_id": ingestion_run_id},
        )
    )


# ---------------------------------------------------------------------------
# Classification history from SEC EDGAR (ADR 0028, migration 0052)
# ---------------------------------------------------------------------------
#: A CIK as fafnir stores it on the security master or a vendor row, made the
#: ten-digit, zero-padded form EDGAR writes; NULL when the text is not one.
_CIK10 = (
    "CASE WHEN btrim({c}) ~ '^[0-9]{{1,10}}$' "
    "THEN lpad(ltrim(btrim({c}), '0'), 10, '0') END"
)


#: A security's CIK as fafnir resolves it (#319): its Sharadar row's, through its
#: open link or else its latest (ADR 0016: Sharadar is the identity authority), or
#: the master's ``core.security.cik`` for a security Sharadar does not describe.
#: The master keeps the value it was minted with (FMP's, for an FMP-minted
#: security), which can name another registrant. One SELECT list over
#: ``core.security s``: ``master_cik``, ``vendor_cik`` (ten digits) and
#: ``vendor_name``, the name on the same Sharadar row.
_RESOLVED_CIK_COLUMNS = """
                   {master} AS master_cik,
                   sv.vendor_cik, sv.vendor_name
              FROM core.security s
              LEFT JOIN LATERAL (
                    SELECT {vendor} AS vendor_cik, v.name AS vendor_name
                      FROM core.security_vendor_xref x
                      JOIN core.vendor_security v
                        ON v.vendor = x.vendor AND v.vendor_key = x.vendor_key
                     WHERE x.security_id = s.security_id
                       AND x.vendor = 'sharadar'
                       AND {vendor} IS NOT NULL
                     ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC,
                              v.vendor_table
                     LIMIT 1) sv ON true
"""


def _resolved_cik_sql() -> str:
    return _RESOLVED_CIK_COLUMNS.format(
        master=_CIK10.format(c="s.cik"), vendor=_CIK10.format(c="v.cik")
    )


def classification_securities(db: Database) -> list[dict]:
    """Every security with a CIK, and which one: ``security_id``, ``cik`` (ten
    digits) and ``cik_conflict``.

    The CIK is the resolved one (:func:`security_identities`): the Sharadar row's,
    or the master's for a security Sharadar does not describe. ``cik_conflict`` is
    True where both exist and differ.
    """
    return db.fetchall(f"""
        SELECT security_id, coalesce(vendor_cik, master_cik) AS cik,
               (vendor_cik IS NOT NULL AND master_cik IS NOT NULL
                AND vendor_cik <> master_cik) AS cik_conflict
          FROM (
            SELECT s.security_id, {_resolved_cik_sql()}
          ) c
         WHERE coalesce(vendor_cik, master_cik) IS NOT NULL
         ORDER BY security_id
        """)


def security_identities(db: Database, security_ids: Sequence[int]) -> dict[int, dict]:
    """The CIK and company name of each security as fafnir resolves them (#319),
    for a reader that shows a person where to look: the audit worksheet, the
    statement sample, an EDGAR link.

    ``cik`` is the Sharadar row's CIK when it has one, else the master's, ten
    digits (None when neither is a CIK). ``company_name`` is the name on that
    Sharadar row, else the master's. ``master_cik`` and ``master_company_name`` are
    ``core.security``'s as stored, which keep the values the security was minted
    with; ``cik_conflict`` is True where the master's CIK and the Sharadar row's
    both exist and differ (XTER: the master names Karman Line Acquisition Corp.,
    Sharadar's row XTERAX CORP II). ``cik_source`` is ``sharadar``, ``master`` or
    None.
    """
    ids = sorted({int(i) for i in security_ids})
    if not ids:
        return {}
    rows = db.fetchall(
        f"""
        SELECT s.security_id, s.cik AS master_cik_raw,
               s.company_name AS master_company_name, {_resolved_cik_sql()}
         WHERE s.security_id = ANY(%s)
        """,
        (ids,),
    )
    out = {}
    for r in rows:
        vendor, master = r["vendor_cik"], r["master_cik"]
        out[int(r["security_id"])] = {
            "cik": vendor or master,
            "company_name": (r["vendor_name"] if vendor and r["vendor_name"] else None)
            or r["master_company_name"],
            "cik_source": "sharadar" if vendor else ("master" if master else None),
            "cik_conflict": bool(vendor and master and vendor != master),
            "master_cik": r["master_cik_raw"],
            "master_company_name": r["master_company_name"],
        }
    return out


def classification_vendor_ciks(db: Database) -> set[str]:
    """CIKs of Sharadar's common-stock and fundamentals rows, linked to a fafnir
    security or not: the filers whose headers are worth reading (ADR 0028 §1)."""
    rows = db.fetchall(f"""
        SELECT DISTINCT {_CIK10.format(c="cik")} AS cik
          FROM core.vendor_security
         WHERE vendor = 'sharadar' AND vendor_table IN ('stocks', 'fundamentals')
           AND {_CIK10.format(c="cik")} IS NOT NULL
        """)
    return {r["cik"] for r in rows}


def first_trade_dates(db: Database, security_ids: Sequence[int]) -> dict[int, date]:
    """Each security's first stored bar, where it has one. One index probe per
    security and partition (``min`` over ``core.daily_price``'s key)."""
    if not security_ids:
        return {}
    rows = db.fetchall(
        """
        SELECT ids.security_id,
               (SELECT min(p.trade_date) FROM core.daily_price p
                 WHERE p.security_id = ids.security_id) AS first_trade_date
          FROM unnest(%s::bigint[]) AS ids(security_id)
        """,
        (list(security_ids),),
    )
    return {
        r["security_id"]: r["first_trade_date"] for r in rows if r["first_trade_date"]
    }


def landed_edgar_accessions(db: Database, keys: Iterable[tuple[str, str]]) -> set:
    """Which ``(cik, accession_no)`` pairs are already in the landing table."""
    keys = list(keys)
    if not keys:
        return set()
    rows = db.fetchall(
        """
        SELECT h.cik, h.accession_no
          FROM landing.edgar_filing_header h
          JOIN unnest(%s::text[], %s::text[]) AS k(cik, accession_no)
            USING (cik, accession_no)
        """,
        ([k[0] for k in keys], [k[1] for k in keys]),
    )
    return {(r["cik"], r["accession_no"]) for r in rows}


def land_edgar_headers(
    db: Database, rows: Iterable[dict], *, ingestion_run_id: Optional[int]
) -> int:
    """Store read headers. A header is a fact about a filing that does not change,
    so one already landed is left as it is. Returns how many were new."""
    written = 0
    for row in rows:
        written += db.execute(
            """
            INSERT INTO landing.edgar_filing_header
                (cik, accession_no, form_type, filing_date, sic_code,
                 sic_description, header_layout, ingestion_run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (cik, accession_no) DO NOTHING
            """,
            (
                row["cik"],
                row["accession_no"],
                row["form_type"],
                row["filing_date"],
                row["sic_code"],
                row["sic_description"],
                row["header_layout"],
                ingestion_run_id,
            ),
        )
    return written


def edgar_headers(db: Database, ciks: Optional[Sequence[str]] = None) -> list[dict]:
    """The landed headers of ``ciks`` (every CIK when None), ordered by CIK,
    filing date and accession number."""
    return db.fetchall(
        """
        SELECT cik, accession_no, form_type, filing_date, sic_code,
               sic_description, header_layout
          FROM landing.edgar_filing_header
         WHERE %s::text[] IS NULL OR cik = ANY(%s::text[])
         ORDER BY cik, filing_date, accession_no
        """,
        (list(ciks) if ciks is not None else None,) * 2,
    )


def edgar_quarter_headers(
    db: Database, ciks: Sequence[str], quarter_start: date, quarter_end: date
) -> dict[str, list[str]]:
    """Per CIK, the form types of the headers landed for filings in a quarter."""
    if not ciks:
        return {}
    rows = db.fetchall(
        """
        SELECT cik, array_agg(form_type ORDER BY form_type) AS forms
          FROM landing.edgar_filing_header
         WHERE cik = ANY(%s::text[]) AND filing_date BETWEEN %s AND %s
         GROUP BY cik
        """,
        (list(ciks), quarter_start, quarter_end),
    )
    return {r["cik"]: list(r["forms"]) for r in rows}


def classification_rows(db: Database, security_ids: Sequence[int]) -> dict[int, list]:
    """The stored ``sic`` intervals of ``security_ids``, as comparable tuples
    ``(code, valid_from, valid_to, knowledge_source, source_ref)`` in date order."""
    out: dict[int, list] = {sid: [] for sid in security_ids}
    if not security_ids:
        return out
    rows = db.fetchall(
        """
        SELECT security_id, code, valid_from, valid_to, knowledge_source, source_ref
          FROM core.security_classification_history
         WHERE scheme = 'sic' AND security_id = ANY(%s::bigint[])
         ORDER BY security_id, valid_from
        """,
        (list(security_ids),),
    )
    for r in rows:
        out[r["security_id"]].append(
            (
                r["code"],
                r["valid_from"],
                r["valid_to"],
                r["knowledge_source"],
                r["source_ref"],
            )
        )
    return out


def replace_classification(
    db: Database,
    security_id: int,
    intervals: Sequence[tuple],
    *,
    ingestion_run_id: Optional[int],
) -> None:
    """Make ``intervals`` (as :func:`classification_rows` gives them) the
    security's ``sic`` history. The no-overlap rule is judged at commit."""
    db.execute(
        "DELETE FROM core.security_classification_history "
        "WHERE security_id = %s AND scheme = 'sic'",
        (security_id,),
    )
    for code, valid_from, valid_to, knowledge, source_ref in intervals:
        db.execute(
            """
            INSERT INTO core.security_classification_history
                (security_id, scheme, code, valid_from, valid_to, knowledge_source,
                 source, source_ref, ingestion_run_id)
            VALUES (%s, 'sic', %s, %s, %s, %s, 'edgar', %s, %s)
            """,
            (
                security_id,
                code,
                valid_from,
                valid_to,
                knowledge,
                source_ref,
                ingestion_run_id,
            ),
        )


def classification_intervals_for(db: Database, security_id: int) -> list[dict]:
    """One security's ``sic`` intervals with how each is known, for display."""
    return db.fetchall(
        """
        SELECT code, valid_from, valid_to, knowledge_source, source_ref,
               ingestion_run_id
          FROM core.security_classification_history
         WHERE security_id = %s AND scheme = 'sic'
         ORDER BY valid_from
        """,
        (security_id,),
    )


def industry_map_version(db: Database, map_version: str) -> Optional[dict]:
    return db.fetchone(
        "SELECT * FROM ref.industry_map_version WHERE map_version = %s",
        (map_version,),
    )


def write_industry_map(
    db: Database,
    *,
    map_version: str,
    provenance: str,
    source_file: str,
    source_sha256: str,
    description: str,
    rows: Sequence[tuple[str, int, str, str]],
    ingestion_run_id: Optional[int],
) -> None:
    """Store a new map version: ``rows`` of ``(code, ff49_code, ff49_name,
    model_industry)``, every code a SIC code."""
    db.execute(
        """
        INSERT INTO ref.industry_map_version
            (map_version, scheme, provenance, source_file, source_sha256,
             description, codes, ingestion_run_id)
        VALUES (%s, 'sic', %s, %s, %s, %s, %s, %s)
        """,
        (
            map_version,
            provenance,
            source_file,
            source_sha256,
            description,
            len(rows),
            ingestion_run_id,
        ),
    )
    db.executemany(
        """
        INSERT INTO ref.industry_map
            (map_version, scheme, code, ff49_code, ff49_name, model_industry)
        VALUES (%s, 'sic', %s, %s, %s, %s)
        """,
        [(map_version, *row) for row in rows],
    )


# ---------------------------------------------------------------------------
# The attribute snapshot (ADR 0030, migration 0054)
# ---------------------------------------------------------------------------
#: Each security's attributes as fafnir holds them now: exactly the
#: ``*_current`` columns of mart.v_security_universe (migration 0053), which fu's
#: estimation universe reads. A test holds the two equal.
_CURRENT_ATTRIBUTES = """
    SELECT s.security_id, s.exchange_code, v.category AS vendor_category,
           s.currency AS trading_currency, s.is_etf, s.is_fund
      FROM core.security s
      LEFT JOIN LATERAL (
        SELECT vs.category
          FROM core.security_vendor_xref x
          JOIN core.vendor_security vs
            ON vs.vendor = x.vendor AND vs.vendor_key = x.vendor_key
         WHERE x.security_id = s.security_id AND x.vendor = 'sharadar'
         ORDER BY (x.valid_to IS NULL) DESC, x.valid_from DESC,
                  (vs.vendor_table = 'stocks') DESC, (vs.vendor_table = 'funds') DESC
         LIMIT 1
      ) v ON TRUE
"""

#: The security's latest recorded row strictly before the snapshot date.
_LATEST_BEFORE = """
    SELECT DISTINCT ON (security_id)
           security_id, exchange_code, vendor_category, trading_currency,
           is_etf, is_fund
      FROM core.security_attribute_snapshot
     WHERE snapshot_date < %(day)s
     ORDER BY security_id, snapshot_date DESC
"""

_ATTRIBUTE_TUPLE = (
    "(c.exchange_code, c.vendor_category, c.trading_currency, c.is_etf, c.is_fund)"
)
_PRIOR_TUPLE = (
    "(p.exchange_code, p.vendor_category, p.trading_currency, p.is_etf, p.is_fund)"
)


def attribute_snapshot_plan(db: Database, day: date) -> dict:
    """What a snapshot on ``day`` would record, writing nothing: how many
    securities it judges, how many it records, and of those how many are first
    rows (no earlier row) and how many changes."""
    row = db.fetchone(
        f"""
        WITH c AS ({_CURRENT_ATTRIBUTES}),
             p AS ({_LATEST_BEFORE})
        SELECT count(*) AS securities,
               count(*) FILTER (WHERE p.security_id IS NULL) AS first_rows,
               count(*) FILTER (WHERE p.security_id IS NOT NULL
                                  AND {_ATTRIBUTE_TUPLE} IS DISTINCT FROM {_PRIOR_TUPLE})
                   AS changed
          FROM c LEFT JOIN p ON p.security_id = c.security_id
        """,
        {"day": day},
    )
    return {
        "securities": int(row["securities"]),
        "first_rows": int(row["first_rows"]),
        "changed": int(row["changed"]),
    }


def write_attribute_snapshot(
    db: Database, day: date, ingestion_run_id: Optional[int]
) -> int:
    """Record ``day``'s snapshot: a row for every security with no earlier row or
    whose attributes differ from its latest earlier row. A second run the same day
    replaces that day's rows with the state it finds, and removes a row that has
    become equal to the row before it, so the table stays a history of changes.
    Returns the number of rows the day holds afterwards."""
    db.execute(
        f"""
        WITH c AS ({_CURRENT_ATTRIBUTES}),
             p AS ({_LATEST_BEFORE})
        INSERT INTO core.security_attribute_snapshot
            (security_id, snapshot_date, exchange_code, vendor_category,
             trading_currency, is_etf, is_fund, ingestion_run_id)
        SELECT c.security_id, %(day)s, c.exchange_code, c.vendor_category,
               c.trading_currency, c.is_etf, c.is_fund, %(run)s
          FROM c LEFT JOIN p ON p.security_id = c.security_id
         WHERE p.security_id IS NULL
            OR {_ATTRIBUTE_TUPLE} IS DISTINCT FROM {_PRIOR_TUPLE}
        ON CONFLICT (security_id, snapshot_date) DO UPDATE SET
            exchange_code = EXCLUDED.exchange_code,
            vendor_category = EXCLUDED.vendor_category,
            trading_currency = EXCLUDED.trading_currency,
            is_etf = EXCLUDED.is_etf,
            is_fund = EXCLUDED.is_fund,
            ingestion_run_id = EXCLUDED.ingestion_run_id,
            recorded_at = now()
        """,
        {"day": day, "run": ingestion_run_id},
    )
    # A row an earlier run wrote today for a security whose state is now back to
    # its row before today (the change was undone the same day): not a change.
    db.execute(
        f"""
        WITH c AS ({_CURRENT_ATTRIBUTES}),
             p AS ({_LATEST_BEFORE})
        DELETE FROM core.security_attribute_snapshot t
         USING c JOIN p ON p.security_id = c.security_id
         WHERE t.snapshot_date = %(day)s
           AND t.security_id = c.security_id
           AND {_ATTRIBUTE_TUPLE} IS NOT DISTINCT FROM {_PRIOR_TUPLE}
        """,
        {"day": day},
    )
    return int(
        db.fetchval(
            "SELECT count(*) FROM core.security_attribute_snapshot "
            "WHERE snapshot_date = %s",
            (day,),
        )
    )


def attribute_snapshot_later_than(db: Database, day: date) -> Optional[date]:
    """The latest snapshot date after ``day``, if any: a snapshot is never written
    behind one already recorded."""
    return db.fetchval(
        "SELECT max(snapshot_date) FROM core.security_attribute_snapshot "
        "WHERE snapshot_date > %s",
        (day,),
    )


# ---------------------------------------------------------------------------
# The economic indicator registry (migration 0057, ADR 0031)
# ---------------------------------------------------------------------------
#: core.indicator_series' columns as the inventory names them; ``release`` is
#: the source's release id, held through core.indicator_release.
_INDICATOR_COLUMNS = {
    "source": "s.source",
    "source_code": "s.source_code",
    "title": "s.title",
    "units": "s.units",
    "frequency": "s.frequency",
    "seasonal_adjustment": "s.seasonal_adjustment",
    "geography": "s.geography",
    "tier": "s.tier",
    "licence": "s.licence",
    "licence_note": "s.licence_note",
    "release": "r.source_release_id",
    "release_time_et": "to_char(s.release_time_et, 'HH24:MI')",
    "lag_rule_days": "s.lag_rule_days",
    "published_within_period": "s.published_within_period",
    "bound_low": "s.bound_low",
    "bound_high": "s.bound_high",
    "derivation": "s.derivation",
    "derivation_version": "s.derivation_version",
    "inputs": "s.inputs",
    "composite_of": "s.composite_of",
    "base_year": "s.base_year",
    "min_member_share": "s.min_member_share",
    "composite": "s.composite",
    "composite_basis": "s.composite_basis",
    "composite_change": "s.composite_change",
    "sign": "s.sign",
    "note": "s.note",
}


def lock_indicator_registry(db: Database) -> None:
    """Serialise registry writers for the rest of the transaction: a sync reads
    the registry, plans, then writes, and two at once would each plan against a
    state the other is changing. Readers are not blocked."""
    db.execute(
        "LOCK TABLE core.indicator_series, core.indicator_lifecycle, "
        "core.indicator_classification, core.indicator_event "
        "IN SHARE ROW EXCLUSIVE MODE"
    )


def indicator_registry_state(db: Database) -> Any:
    """The registry as :func:`fafnir.indicators.registry.plan_sync` reads it:
    each series' fields, its current lifecycle record and its current
    classification record of each basis, and the codes purged. Dates are text, so
    that ``-infinity`` reads back as itself."""
    from fafnir.indicators import registry as reg

    columns = ", ".join(f"{sql} AS {name}" for name, sql in _INDICATOR_COLUMNS.items())
    rows = db.fetchall(f"""
        SELECT s.indicator_id, s.code, {columns}
          FROM core.indicator_series s
          LEFT JOIN core.indicator_release r ON r.release_id = s.release_id
         ORDER BY s.code
        """)
    # ORDER BY names the qualified date column: an unqualified effective_from
    # would match the ::text output alias and sort by collation, under which
    # en_US puts '-infinity' after '2027-01-01'.
    states = {row["indicator_id"]: row for row in db.fetchall("""
            SELECT DISTINCT ON (l.indicator_id) l.indicator_id, l.state,
                   l.effective_from::text AS effective_from
              FROM core.indicator_lifecycle l
             ORDER BY l.indicator_id, l.effective_from DESC
            """)}
    records: dict = {}
    classified = db.fetchall("""
        SELECT DISTINCT ON (c.indicator_id, c.basis) c.indicator_id, c.basis, c.panel,
               c.source, c.method, c.evidence, c.is_record_of_use,
               c.effective_from::text AS effective_from
          FROM core.indicator_classification c
         ORDER BY c.indicator_id, c.basis, c.effective_from DESC
        """)
    for row in classified:
        records.setdefault(row["indicator_id"], {})[row["basis"]] = row
    series = {}
    for row in rows:
        sid = row["indicator_id"]
        life = states.get(sid)
        if life is None:
            raise ValueError(
                f"indicator series {row['code']} has no lifecycle record; the "
                "registry is not one a sync wrote"
            )
        series[row["code"]] = reg.Stored(
            indicator_id=sid,
            fields={name: row[name] for name in _INDICATOR_COLUMNS},
            state=life["state"],
            state_from=life["effective_from"],
            canonical=records.get(sid, {}).get("canonical"),
            empirical=records.get(sid, {}).get("empirical"),
        )
    purged = {row["code"]: row["occurred_at"].isoformat() for row in db.fetchall("""
            SELECT code, max(occurred_at) AS occurred_at
              FROM core.indicator_event
             WHERE action = 'purge'
             GROUP BY code
            """) if row["code"] not in series}
    return reg.State(series=series, purged=purged)


def _indicator_release_id(db: Database, source: str, release: Optional[str]) -> Any:
    """core.indicator_release's id for a source's release, adding the row (with
    nothing but its ids: the loader reads its name and link) where it is new."""
    if release is None:
        return None
    db.execute(
        "INSERT INTO core.indicator_release (source, source_release_id) "
        "VALUES (%s, %s) ON CONFLICT (source, source_release_id) DO NOTHING",
        (source, release),
    )
    return db.fetchval(
        "SELECT release_id FROM core.indicator_release "
        "WHERE source = %s AND source_release_id = %s",
        (source, release),
    )


def _indicator_value(db: Database, name: str, value: Any, source: str) -> Any:
    if name == "release":
        return _indicator_release_id(db, source, value)
    if name == "inputs" and value is not None:
        return list(value)
    return value


def apply_indicator_changes(
    db: Database,
    changes: Sequence[Any],
    *,
    actor: str,
    command: str,
    reason: str,
    authorisation: Optional[str] = None,
    pull_request: Optional[int] = None,
    inventory_commit: Optional[str] = None,
) -> list[int]:
    """Write :class:`fafnir.indicators.registry.Change` s in order, one
    ``core.indicator_event`` each, with the records it makes. The caller holds
    :func:`lock_indicator_registry`, planned under it, and commits. Returns the
    event ids."""
    from fafnir.indicators import registry as reg

    ids = {
        row["code"]: row["indicator_id"]
        for row in db.fetchall("SELECT code, indicator_id FROM core.indicator_series")
    }
    events = []
    for change in changes:
        if change.action == "add":
            fields = change.fields
            names = list(_INDICATOR_COLUMNS)
            values = [
                _indicator_value(db, n, fields[n], fields["source"]) for n in names
            ]
            columns = ["release_id" if n == "release" else n for n in names]
            ids[change.code] = db.fetchval(
                f"INSERT INTO core.indicator_series (code, {', '.join(columns)}) "
                f"VALUES (%s, {', '.join(['%s'] * len(columns))}) "
                "RETURNING indicator_id",
                (change.code, *values),
            )
        indicator_id = ids.get(change.code)
        if indicator_id is None:
            raise ValueError(f"{change.code} is not registered")
        event_id = db.fetchval(
            """
            INSERT INTO core.indicator_event
                   (actor, authorisation, command, action, code, indicator_id,
                    change, reason, pull_request, inventory_commit)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
            RETURNING event_id
            """,
            (
                actor,
                authorisation,
                command,
                change.action,
                change.code,
                indicator_id,
                json.dumps(change.event_change(), sort_keys=True),
                reason,
                pull_request,
                inventory_commit,
            ),
        )
        events.append(event_id)
        if change.action == "update":
            source = db.fetchval(
                "SELECT source FROM core.indicator_series WHERE indicator_id = %s",
                (indicator_id,),
            )
            sets, params = [], []
            for name, value in change.fields.items():
                sets.append(("release_id" if name == "release" else name) + " = %s")
                params.append(_indicator_value(db, name, value, source))
            db.execute(
                f"UPDATE core.indicator_series SET {', '.join(sets)}, "
                "updated_at = now() WHERE indicator_id = %s",
                (*params, indicator_id),
            )
        for record in change.lifecycle:
            db.execute(
                "INSERT INTO core.indicator_lifecycle "
                "(indicator_id, state, effective_from, event_id) "
                "VALUES (%s, %s, %s::date, %s)",
                (indicator_id, record["state"], record["effective_from"], event_id),
            )
        for record in change.classifications:
            db.execute(
                """
                INSERT INTO core.indicator_classification
                       (indicator_id, basis, panel, source, method, evidence,
                        is_record_of_use, effective_from, event_id)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::date, %s)
                """,
                (
                    indicator_id,
                    record["basis"],
                    record["panel"],
                    record["source"],
                    record["method"],
                    (
                        None
                        if record["evidence"] is None
                        else json.dumps(
                            reg.jsonable(record["evidence"]), sort_keys=True
                        )
                    ),
                    record["is_record_of_use"],
                    record["effective_from"],
                    event_id,
                ),
            )
    return events


def indicator_last_write(db: Database, code: str) -> Optional[datetime]:
    """The last time anything about a series was written: its events, its
    lifecycle and classification records, its vintages and its landed documents.
    A purge needs a dump taken after it. None for an unknown code."""
    return db.fetchval(
        """
        WITH s AS (SELECT indicator_id FROM core.indicator_series WHERE code = %s)
        SELECT greatest(
            (SELECT max(occurred_at) FROM core.indicator_event WHERE code = %s),
            (SELECT max(recorded_at) FROM core.indicator_lifecycle
              WHERE indicator_id = (SELECT indicator_id FROM s)),
            (SELECT max(recorded_at) FROM core.indicator_classification
              WHERE indicator_id = (SELECT indicator_id FROM s)),
            (SELECT max(loaded_at) FROM core.indicator_vintage
              WHERE indicator_id = (SELECT indicator_id FROM s)),
            (SELECT max(landed_at) FROM landing.economic_payload
              WHERE indicator_id = (SELECT indicator_id FROM s)))
         WHERE EXISTS (SELECT 1 FROM s)
        """,
        (code, code),
    )


def indicator_purge_counts(db: Database, code: str) -> dict:
    """The rows a purge of ``code`` would delete, per table, as the purge
    function reports them: what ``purge --dry-run`` prints."""
    row = db.fetchone(
        """
        SELECT
          (SELECT count(*) FROM core.indicator_vintage v
            WHERE v.indicator_id = s.indicator_id) AS vintage,
          (SELECT count(*) FROM landing.economic_payload p
            WHERE p.indicator_id = s.indicator_id) AS landing,
          (SELECT count(*) FROM core.indicator_classification c
            WHERE c.indicator_id = s.indicator_id) AS classification,
          (SELECT count(*) FROM core.indicator_lifecycle l
            WHERE l.indicator_id = s.indicator_id) AS lifecycle
          FROM core.indicator_series s
         WHERE s.code = %s
        """,
        (code,),
    )
    if row is None:
        return {}
    return {
        "core.indicator_vintage": row["vintage"],
        "landing.economic_payload": row["landing"],
        "core.indicator_classification": row["classification"],
        "core.indicator_lifecycle": row["lifecycle"],
        "core.indicator_series": 1,
    }


def purge_indicator(
    db: Database,
    code: str,
    *,
    actor: str,
    reason: str,
    authorisation: Optional[str] = None,
) -> dict:
    """``core.fn_indicator_purge``: delete a retired series and everything below
    it, and write the purge event. Returns the rows deleted per table. The
    function's refusals (unknown, not retired, an input of another series) raise
    as the database raises them."""
    return db.fetchval(
        "SELECT core.fn_indicator_purge(%s, %s, %s, %s)",
        (code, actor, reason, authorisation),
    )


def indicator_registry_rows(db: Database) -> list[dict]:
    """One row per registered series for ``fafnir indicators status``: its tier,
    source, current state and panel of use, how many vintages are stored and when
    the last was loaded, and its last event."""
    return db.fetchall("""
        SELECT s.code, s.tier, s.source, s.frequency,
               l.state, l.effective_from::text AS state_from,
               coalesce('composite:' || s.composite_of, c.panel) AS panel,
               (SELECT count(*) FROM core.indicator_vintage v
                 WHERE v.indicator_id = s.indicator_id) AS vintages,
               (SELECT max(loaded_at) FROM core.indicator_vintage v
                 WHERE v.indicator_id = s.indicator_id) AS last_loaded_at,
               (SELECT max(occurred_at) FROM core.indicator_event e
                 WHERE e.code = s.code) AS last_event_at
          FROM core.indicator_series s
          JOIN LATERAL (
                SELECT state, effective_from FROM core.indicator_lifecycle
                 WHERE indicator_id = s.indicator_id
                 ORDER BY effective_from DESC LIMIT 1) l ON true
          LEFT JOIN LATERAL (
                SELECT panel FROM core.indicator_classification
                 WHERE indicator_id = s.indicator_id AND is_record_of_use
                 ORDER BY effective_from DESC LIMIT 1) c ON true
         ORDER BY s.code
        """)


# ---------------------------------------------------------------------------
# NBER's turn announcements (migrations 0058 and 0060, #383)
# ---------------------------------------------------------------------------
def lock_nber_turns(db: Database) -> None:
    """Serialise ``nber-sync`` writers for the rest of the transaction: a sync
    reads the table, plans, then writes."""
    db.execute(
        "LOCK TABLE core.nber_turn_announcement, core.nber_turn_event "
        "IN SHARE ROW EXCLUSIVE MODE"
    )


def nber_turn_state(db: Database) -> list:
    """The turns loaded, as :func:`fafnir.indicators.nber.plan` reads them."""
    from fafnir.indicators import nber

    return [
        nber.Turn(
            r["turn_month"],
            r["turn_type"],
            r["announced_on"],
            r["source_ref"],
            r["basis"],
        )
        for r in db.fetchall(
            "SELECT turn_month, turn_type, announced_on, source_ref, basis "
            "FROM core.nber_turn_announcement "
            'ORDER BY turn_month, turn_type COLLATE "C"'
        )
    ]


def apply_nber_turns(
    db: Database,
    turns: list,
    *,
    actor: str,
    reason: str,
    source_commit: str,
    pull_request: Optional[int] = None,
    authorisation: Optional[str] = None,
) -> list[int]:
    """Insert each turn and its ``add`` event; the caller holds
    :func:`lock_nber_turns`, planned under it, and commits. Returns the event
    ids, in order."""
    events = []
    for turn in turns:
        row = turn.row()
        db.execute(
            "INSERT INTO core.nber_turn_announcement "
            "(turn_month, turn_type, announced_on, basis, source_ref, source_commit) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                turn.turn_month,
                turn.turn_type,
                turn.announced_on,
                turn.basis,
                turn.source_ref,
                source_commit,
            ),
        )
        events.append(
            db.fetchval(
                """
                INSERT INTO core.nber_turn_event
                       (actor, authorisation, action, turn_month, turn_type, change,
                        reason, pull_request, source_commit)
                VALUES (%s, %s, 'add', %s, %s, %s::jsonb, %s, %s, %s)
                RETURNING event_id
                """,
                (
                    actor,
                    authorisation,
                    turn.turn_month,
                    turn.turn_type,
                    json.dumps(
                        {**row, "evidence": turn.evidence, "note": turn.note},
                        sort_keys=True,
                    ),
                    reason,
                    pull_request,
                    source_commit,
                ),
            )
        )
    return events


# ---------------------------------------------------------------------------
# Indicator loading (EI-3: ADR 0032 §1-§2, ADR 0035 §1-§2)
# ---------------------------------------------------------------------------
def indicator_load_targets(db: Database, on: date) -> list[dict]:
    """Every registered series with what the loader needs of it, and its
    lifecycle state on ``on`` (NULL before its first record). Ordered by code."""
    return db.fetchall(
        """
        SELECT s.indicator_id, s.code, s.source, s.source_code, s.title, s.units,
               s.frequency, s.seasonal_adjustment, s.tier, s.lag_rule_days,
               s.release_time_et, s.release_id, r.source_release_id,
               r.name AS release_name,
               l.state, l.effective_from::text AS state_from
          FROM core.indicator_series s
          LEFT JOIN core.indicator_release r ON r.release_id = s.release_id
          LEFT JOIN LATERAL (
                SELECT state, effective_from FROM core.indicator_lifecycle
                 WHERE indicator_id = s.indicator_id AND effective_from <= %s
                 ORDER BY effective_from DESC LIMIT 1) l ON true
         ORDER BY s.code COLLATE "C"
        """,
        (on,),
    )


def indicator_stored_vintages(db: Database, indicator_id: int) -> list[dict]:
    """A fetched series' stored vintages (not derived rows), by observation and
    start."""
    return db.fetchall(
        """
        SELECT vintage_id, obs_date, realtime_start, value_text
          FROM core.indicator_vintage
         WHERE indicator_id = %s AND derivation_version IS NULL
         ORDER BY obs_date, realtime_start
        """,
        (indicator_id,),
    )


def indicator_release_dates(
    db: Database, release_id: Optional[int], *, landed_before: Optional[int] = None
) -> dict[date, int]:
    """A release's calendar, date -> release_date_id. ``landed_before`` keeps the
    dates landed by a document before that landing id (a replay's view of the
    calendar as the load saw it)."""
    if release_id is None:
        return {}
    rows = db.fetchall(
        """
        SELECT release_date, release_date_id FROM core.indicator_release_date
         WHERE release_id = %s
           AND (%s::bigint IS NULL OR landing_id < %s::bigint)
        """,
        (release_id, landed_before, landed_before),
    )
    return {r["release_date"]: r["release_date_id"] for r in rows}


def land_economic_payload(
    db: Database,
    *,
    source: str,
    document: Any,
    subject: str,
    ingestion_run_id: int,
    indicator_id: Optional[int] = None,
    release_id: Optional[int] = None,
) -> int:
    """Land one dismal contract document (``fafnir.sources.dismal.Document``) in
    ``landing.economic_payload``; returns its landing_id."""
    return db.fetchval(
        """
        INSERT INTO landing.economic_payload
               (source, contract, contract_version, dismal_version, indicator_id,
                release_id, subject, payload, payload_sha256, bytes, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
        RETURNING landing_id
        """,
        (
            source,
            document.contract,
            document.contract_version,
            document.dismal_version,
            indicator_id,
            release_id,
            subject,
            document.text,
            document.sha256,
            document.nbytes,
            ingestion_run_id,
        ),
    )


def economic_payload(db: Database, landing_id: int) -> dict:
    """A landed document's payload, as stored: what core rows are parsed from."""
    return db.fetchval(
        "SELECT payload FROM landing.economic_payload WHERE landing_id = %s",
        (landing_id,),
    )


def landed_indicator_documents(
    db: Database, indicator_id: int, contract: str
) -> list[dict]:
    """A series' landed documents of one contract, in landing order, each with the
    load date its run recorded (``params.seen_on``)."""
    return db.fetchall(
        """
        SELECT p.landing_id, p.payload, r.params->>'seen_on' AS seen_on
          FROM landing.economic_payload p
          JOIN ops.ingestion_run r ON r.ingestion_run_id = p.ingestion_run_id
         WHERE p.indicator_id = %s AND p.contract = %s
         ORDER BY p.landing_id
        """,
        (indicator_id, contract),
    )


def insert_indicator_vintages(
    db: Database,
    indicator_id: int,
    rows: Sequence[Any],
    *,
    landing_id: int,
    ingestion_run_id: int,
    release_date_ids: dict,
) -> int:
    """Write planned ``fafnir.indicators.vintages.NewVintage`` rows. The key is
    unique: a row already stored would raise, never be overwritten (the planner
    leaves stored keys out)."""
    if not rows:
        return 0
    db.executemany(
        """
        INSERT INTO core.indicator_vintage
               (indicator_id, obs_date, period_end, realtime_start, value_text, value,
                vintage_source, available_on, available_at, release_date_id,
                landing_id, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                indicator_id,
                r.obs_date,
                r.period_end,
                r.realtime_start,
                r.value_text,
                r.value,
                r.vintage_source,
                r.available_on,
                r.available_at,
                release_date_ids.get(r.release_date) if r.release_date else None,
                landing_id,
                ingestion_run_id,
            )
            for r in rows
        ],
    )
    return len(rows)


def update_indicator_release(
    db: Database,
    release_id: int,
    *,
    name: str,
    link: Optional[str],
    press_release: bool,
) -> bool:
    """Record a release's name, link and press-release flag as FRED states them
    (reference data the loader keeps current). True when anything changed."""
    return (
        db.execute(
            """
            UPDATE core.indicator_release
               SET name = %s, link = %s, press_release = %s, updated_at = now()
             WHERE release_id = %s
               AND (name, link, press_release) IS DISTINCT FROM (%s, %s, %s)
            """,
            (name, link, press_release, release_id, name, link, press_release),
        )
        > 0
    )


def indicator_releases(db: Database, source: str = "fred") -> list[dict]:
    """The releases the registry knows of a source, with how many registered
    series each publishes."""
    return db.fetchall(
        """
        SELECT r.release_id, r.source_release_id, r.name,
               (SELECT count(*) FROM core.indicator_series s
                 WHERE s.release_id = r.release_id) AS series
          FROM core.indicator_release r
         WHERE r.source = %s
         ORDER BY r.source_release_id::bigint
        """,
        (source,),
    )


def insert_indicator_release_dates(
    db: Database,
    release_id: int,
    dates: Sequence[date],
    *,
    landing_id: int,
    ingestion_run_id: int,
) -> int:
    """Add a release's dates; a date already held is left as it is (its kind,
    from a reviewed file, included). Returns how many were new."""
    if not dates:
        return 0
    return (
        db.fetchval(
            """
            WITH ins AS (
                INSERT INTO core.indicator_release_date
                       (release_id, release_date, landing_id, ingestion_run_id)
                SELECT %s, d, %s, %s FROM unnest(%s::date[]) AS d
                ON CONFLICT (release_id, release_date) DO NOTHING
                RETURNING 1)
            SELECT count(*) FROM ins
            """,
            (release_id, landing_id, ingestion_run_id, list(dates)),
        )
        or 0
    )


# ---------------------------------------------------------------------------
# The forecast registry (0059; ADR 0038, ADR 0039 §7)
# ---------------------------------------------------------------------------
def lock_forecast_registry(db: Database) -> None:
    """Serialise forecast registry writers for the rest of the transaction.

    A sync reads the stored registry, plans, then writes; the lock makes a second
    sync wait for the first. Readers are not blocked. ``model_series`` is locked
    with its models, so a promote cannot change which version is production
    between the plan and the write.
    """
    db.execute(
        "LOCK TABLE forecast.series_def, forecast.aggregate_def, "
        "forecast.asset_class_def, forecast.model_def, forecast.model_series "
        "IN SHARE ROW EXCLUSIVE MODE"
    )


def forecast_registry_state(db: Database) -> dict:
    """The stored registry, as :func:`fafnir.forecast.registry.plan_sync` reads
    it: series, aggregates and asset classes by code with the file's field names,
    and model versions by (name, version) with their status, hash and series
    codes. The caller adds ``fu_model_refs`` and ``security_ids``."""
    series = {row["code"]: row for row in db.fetchall("""
            SELECT s.code, s.name, s.description, s.target, s.level, s.method,
                   s.unit, s.horizons, s.stored_horizons, s.cadence,
                   s.definition_ref, s.definition_version, s.inputs,
                   s.min_history_sessions, b.code AS benchmark, s.fu_model_ref,
                   s.first_origin, s.status
              FROM forecast.series_def s
              LEFT JOIN forecast.series_def b
                ON b.series_id = s.benchmark_series_id
            """)}
    aggregates = {row["code"]: row for row in db.fetchall("""
            SELECT code, name, kind, universe, weighting, definition,
                   definition_version, first_date, status, gate
              FROM forecast.aggregate_def
            """)}
    classes = {row["code"]: row for row in db.fetchall("""
            SELECT c.code, c.name, c.construction, a.code AS proxy_aggregate,
                   c.proxy_security_id, c.curve_series, c.duration_bucket,
                   c.inception_date, c.first_origin, c.gap_note, c.status
              FROM forecast.asset_class_def c
              LEFT JOIN forecast.aggregate_def a
                ON a.aggregate_id = c.proxy_aggregate_id
            """)}
    models: dict = {}
    for row in db.fetchall(
        "SELECT model_id, name, version, status, config_hash FROM forecast.model_def"
    ):
        models[(row["name"], row["version"])] = {**row, "series": []}
    named = db.fetchall("""
        SELECT m.name, m.version, s.code
          FROM forecast.model_series ms
          JOIN forecast.model_def m ON m.model_id = ms.model_id
          JOIN forecast.series_def s ON s.series_id = ms.series_id
         ORDER BY m.name, m.version, ms.position
        """)
    for row in named:
        models[(row["name"], row["version"])]["series"].append(row["code"])
    return {
        "series": series,
        "aggregates": aggregates,
        "asset_classes": classes,
        "models": models,
    }


def factor_model_refs(db: Database, refs: Sequence[str]) -> set[str]:
    """Which of ``refs`` (``NAME@VERSION``) name a fu model version fafnir holds,
    read through ``mart.v_factor_model`` as the forecast contract states."""
    if not refs:
        return set()
    rows = db.fetchall(
        """
        SELECT DISTINCT model_name || '@' || model_version AS ref
          FROM mart.v_factor_model
         WHERE model_name || '@' || model_version = ANY(%s)
        """,
        (list(refs),),
    )
    return {r["ref"] for r in rows}


def existing_security_ids(db: Database, ids: Sequence[int]) -> set[int]:
    """Which of ``ids`` are rows of ``core.security``."""
    if not ids:
        return set()
    rows = db.fetchall(
        "SELECT security_id FROM core.security WHERE security_id = ANY(%s)",
        (list(ids),),
    )
    return {r["security_id"] for r in rows}


def _forecast_ids(db: Database, table: str, key: str) -> dict[str, int]:
    return {
        r["code"]: r[key]
        for r in db.fetchall(f"SELECT code, {key} FROM forecast.{table}")
    }


def _write_aggregate(db: Database, agg: dict, insert: bool) -> None:
    params = (
        agg["name"],
        agg["kind"],
        agg["universe"],
        agg["weighting"],
        json.dumps(agg["definition"]),
        agg["definition_version"],
        agg["first_date"],
        agg["status"],
        agg["gate"],
        agg["code"],
    )
    if insert:
        db.execute(
            """
            INSERT INTO forecast.aggregate_def
                   (name, kind, universe, weighting, definition, definition_version,
                    first_date, status, gate, code)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
            """,
            params,
        )
    else:
        db.execute(
            """
            UPDATE forecast.aggregate_def
               SET name = %s, kind = %s, universe = %s, weighting = %s,
                   definition = %s::jsonb, definition_version = %s,
                   first_date = %s, status = %s, gate = %s, updated_at = now()
             WHERE code = %s
            """,
            params,
        )


def _write_asset_class(
    db: Database, ac: dict, aggregate_ids: dict[str, int], insert: bool
) -> None:
    params = (
        ac["name"],
        ac["construction"],
        None if ac["proxy_aggregate"] is None else aggregate_ids[ac["proxy_aggregate"]],
        ac["proxy_security_id"],
        ac["curve_series"],
        ac["duration_bucket"],
        ac["inception_date"],
        ac["first_origin"],
        ac["gap_note"],
        ac["status"],
        ac["code"],
    )
    if insert:
        db.execute(
            """
            INSERT INTO forecast.asset_class_def
                   (name, construction, proxy_aggregate_id, proxy_security_id,
                    curve_series, duration_bucket, inception_date, first_origin,
                    gap_note, status, code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            params,
        )
    else:
        db.execute(
            """
            UPDATE forecast.asset_class_def
               SET name = %s, construction = %s, proxy_aggregate_id = %s,
                   proxy_security_id = %s, curve_series = %s,
                   duration_bucket = %s, inception_date = %s, first_origin = %s,
                   gap_note = %s, status = %s, updated_at = now()
             WHERE code = %s
            """,
            params,
        )


def _write_series(db: Database, series: dict, insert: bool) -> None:
    """Write a series without its benchmark, which may be a series written after
    it; :func:`_link_benchmarks` sets it once every series exists."""
    params = (
        series["name"],
        series["description"],
        series["target"],
        series["level"],
        series["method"],
        series["unit"],
        series["horizons"],
        series["stored_horizons"],
        series["cadence"],
        series["definition_ref"],
        series["definition_version"],
        json.dumps(series["inputs"]),
        series["min_history_sessions"],
        series["fu_model_ref"],
        series["first_origin"],
        series["status"],
        series["status"],
        series["code"],
    )
    if insert:
        db.execute(
            """
            INSERT INTO forecast.series_def
                   (name, description, target, level, method, unit, horizons,
                    stored_horizons, cadence, definition_ref, definition_version,
                    inputs, min_history_sessions, fu_model_ref, first_origin,
                    status, retired_at, code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s,
                    %s, %s, CASE WHEN %s = 'retired' THEN now() END, %s)
            """,
            params,
        )
    else:
        db.execute(
            """
            UPDATE forecast.series_def
               SET name = %s, description = %s, target = %s, level = %s,
                   method = %s, unit = %s, horizons = %s, stored_horizons = %s,
                   cadence = %s, definition_ref = %s, definition_version = %s,
                   inputs = %s::jsonb, min_history_sessions = %s,
                   fu_model_ref = %s, first_origin = %s, status = %s,
                   retired_at = CASE WHEN %s = 'retired'
                                     THEN COALESCE(retired_at, now()) END,
                   updated_at = now()
             WHERE code = %s
            """,
            params,
        )


def _link_benchmarks(db: Database, written: list[dict]) -> None:
    ids = _forecast_ids(db, "series_def", "series_id")
    for series in written:
        bench = series["benchmark"]
        db.execute(
            "UPDATE forecast.series_def SET benchmark_series_id = %s "
            "WHERE code = %s AND benchmark_series_id IS DISTINCT FROM %s",
            (
                None if bench is None else ids[bench],
                series["code"],
                None if bench is None else ids[bench],
            ),
        )


def _forecast_model_id(db: Database, model: dict) -> int:
    return db.fetchval(
        "SELECT model_id FROM forecast.model_def WHERE name = %s AND version = %s",
        (model["name"], model["version"]),
    )


def _write_model_series(db: Database, model_id: int, model: dict) -> None:
    """Replace a draft model's series rows with the file's. The model must be
    draft: forecast.tg_model_series_frozen refuses otherwise."""
    ids = _forecast_ids(db, "series_def", "series_id")
    db.execute("DELETE FROM forecast.model_series WHERE model_id = %s", (model_id,))
    db.executemany(
        """
        INSERT INTO forecast.model_series
               (model_id, series_id, position, role, definition_version)
        VALUES (%s, %s, %s, %s, %s)
        """,
        [
            (
                model_id,
                ids[s["code"]],
                s["position"],
                s["role"],
                s["definition_version"],
            )
            for s in model["series"]
        ],
    )


def _publish_forecast_model(db: Database, model_id: int) -> None:
    db.execute(
        "UPDATE forecast.model_def SET status = 'published', published_at = now() "
        "WHERE model_id = %s AND status = 'draft'",
        (model_id,),
    )


def apply_forecast_registry_sync(db: Database, plan: Any) -> None:
    """Write a :class:`fafnir.forecast.registry.SyncPlan`. The caller holds
    :func:`lock_forecast_registry`, planned against the state read under it, and
    commits. A plan with refusals is never applied."""
    if plan.refusals:
        raise ValueError("a refused registry sync writes nothing")
    for agg in plan.aggregates_add:
        _write_aggregate(db, agg, insert=True)
    for agg in plan.aggregates_update:
        _write_aggregate(db, agg, insert=False)
    aggregate_ids = _forecast_ids(db, "aggregate_def", "aggregate_id")
    for ac in plan.asset_classes_add:
        _write_asset_class(db, ac, aggregate_ids, insert=True)
    for ac in plan.asset_classes_update:
        _write_asset_class(db, ac, aggregate_ids, insert=False)
    for series in plan.series_add:
        _write_series(db, series, insert=True)
    for series in plan.series_update:
        _write_series(db, series, insert=False)
    _link_benchmarks(db, plan.series_add + plan.series_update)
    for model in plan.models_add:
        model_id = db.fetchval(
            """
            INSERT INTO forecast.model_def
                   (name, version, model_family, config, config_hash, start_date)
            VALUES (%s, %s, %s, %s::jsonb, %s, %s)
            RETURNING model_id
            """,
            (
                model["name"],
                model["version"],
                model["model_family"],
                json.dumps(model["config"]),
                model["config_hash"],
                model["start_date"],
            ),
        )
        _write_model_series(db, model_id, model)
        if model["status"] == "published":
            _publish_forecast_model(db, model_id)
    for model in plan.models_update:
        model_id = _forecast_model_id(db, model)
        db.execute(
            """
            UPDATE forecast.model_def
               SET model_family = %s, config = %s::jsonb, config_hash = %s,
                   start_date = %s
             WHERE model_id = %s AND status = 'draft'
            """,
            (
                model["model_family"],
                json.dumps(model["config"]),
                model["config_hash"],
                model["start_date"],
                model_id,
            ),
        )
        _write_model_series(db, model_id, model)
        if model["status"] == "published":
            _publish_forecast_model(db, model_id)
    for model in plan.models_publish:
        _publish_forecast_model(db, _forecast_model_id(db, model))


# ---------------------------------------------------------------------------
# Forecast runs (0059; ADR 0039 §3, ADR 0040 §3 and §4): what `fafnir forecast
# load|runs|verify` read and write. Copied from the factor run functions, not
# shared with them (ADR 0039 §6).
# ---------------------------------------------------------------------------
def forecast_sessions(
    db: Database, date_from: date, date_to: date, exchange_code: str = "NYSE"
) -> list[date]:
    """The open sessions of the exchange's calendar from ``date_from`` to
    ``date_to``, in order."""
    return [
        r["trade_date"]
        for r in db.fetchall(
            """
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open
               AND trade_date BETWEEN %s AND %s
             ORDER BY trade_date
            """,
            (exchange_code, date_from, date_to),
        )
    ]


def forecast_model_by_label(db: Database, name: str, version: str) -> Optional[dict]:
    """A forecast model version by name and version, or None."""
    return db.fetchone(
        """
        SELECT model_id, name, version, model_family, config, config_hash,
               start_date, status
          FROM forecast.model_def
         WHERE name = %s AND version = %s
        """,
        (name, version),
    )


def forecast_model_series(db: Database, model_id: int) -> list[dict]:
    """A model version's series in position order, with their definitions."""
    return db.fetchall(
        """
        SELECT s.series_id, s.code, s.target, s.level, s.method, s.status,
               ms.role, ms.position
          FROM forecast.model_series ms
          JOIN forecast.series_def s USING (series_id)
         WHERE ms.model_id = %s
         ORDER BY ms.position
        """,
        (model_id,),
    )


def forecast_realized_series(db: Database) -> dict[str, dict]:
    """The registered realized series (target ``realized``), by code: what a
    realized-set run's columns may be."""
    return {r["code"]: r for r in db.fetchall("""
            SELECT series_id, code, level, method, status
              FROM forecast.series_def
             WHERE target = 'realized'
            """)}


def forecast_run(db: Database, run_id: str) -> Optional[dict]:
    """A loaded forecast run's record, or None."""
    return db.fetchone(
        """
        SELECT run_id::text AS run_id, model_id, run_type, claimed_provenance,
               provenance, date_from, date_to, artifact_sha256, status, loaded_at,
               superseded_at
          FROM forecast.run WHERE run_id = %s
        """,
        (run_id,),
    )


def _insert_forecast_run(db: Database, run: dict, model_id: Optional[int]) -> None:
    """The run's ``forecast.run`` row, as a load promotes it."""
    db.execute(
        """
        INSERT INTO forecast.run
               (run_id, model_id, run_type, claimed_provenance, provenance,
                date_from, date_to, norn_version, norn_git_sha, arch_version,
                config_hash, inputs, manifest, artifact_sha256, row_counts, status,
                host, started_at, finished_at, loaded_at, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb,
                %s, %s::jsonb, 'promoted', %s, %s, %s, %s, %s)
        """,
        (
            run["run_id"],
            model_id,
            run["run_type"],
            run["claimed_provenance"],
            run["provenance"],
            run["date_from"],
            run["date_to"],
            run["norn_version"],
            run["norn_git_sha"],
            run["arch_version"],
            run["config_hash"],
            json.dumps(run["inputs"]),
            json.dumps(run["manifest"]),
            run["artifact_sha256"],
            json.dumps(run["row_counts"], default=str),
            run["host"],
            run["started_at"],
            run["finished_at"],
            run["loaded_at"],
            run["ingestion_run_id"],
        ),
    )


def _insert_forecast_partitions(
    db: Database, run_id: str, partitions: Sequence[dict]
) -> None:
    """The run's files in ``forecast.partition``, not current until the promotion
    says which are."""
    db.executemany(
        """
        INSERT INTO forecast.partition
               (run_id, dataset, model_id, year, path, sha256, row_count,
                date_from, date_to, columns, is_current)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, false)
        """,
        [
            (
                run_id,
                p["dataset"],
                p["model_id"],
                p["year"],
                p["path"],
                p["sha256"],
                p["row_count"],
                p["date_from"],
                p["date_to"],
                json.dumps(p["columns"]),
            )
            for p in partitions
        ],
    )


def _insert_forecast_diagnostics(
    db: Database, run_id: str, model_id: Optional[int], diagnostics: Sequence[tuple]
) -> int:
    """A run's diagnostic rows, (series_id, origin_date, scope, name, level,
    entity_id, value, threshold, breached) each; returns how many breached."""
    if not diagnostics:
        return 0
    db.executemany(
        """
        INSERT INTO forecast.diagnostic
               (run_id, model_id, series_id, origin_date, scope, name, level,
                entity_id, value, threshold, breached)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [(run_id, model_id, *d) for d in diagnostics],
    )
    return sum(1 for d in diagnostics if d[-1])


#: A compute run's small tables (migrations 0059 and 0068): the columns the loader
#: supplies each row in, with their temporary types. ``model_id``, ``run_id`` and
#: ``provenance`` are added on insert. A JSON column is copied as text and cast.
FORECAST_SMALL_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "aggregate_forecast": (
        ("series_id", "bigint"),
        ("level", "text"),
        ("entity_id", "bigint"),
        ("origin_date", "date"),
        ("horizon_sessions", "integer"),
        ("variance", "float8"),
        ("long_run_variance", "float8"),
        ("blend_weight", "float8"),
        ("input_dq", "boolean"),
        ("flags", "integer"),
    ),
    "cma": (
        ("series_id", "bigint"),
        ("asset_class_id", "bigint"),
        ("origin_date", "date"),
        ("horizon_sessions", "integer"),
        ("statistic", "text"),
        ("value", "float8"),
        ("assumptions", "jsonb"),
    ),
    "cma_implied": (
        ("series_id", "bigint"),
        ("asset_class_id", "bigint"),
        ("origin_date", "date"),
        ("reference_weight", "float8"),
        ("in_matrix", "boolean"),
        ("weight", "float8"),
        ("implied_excess", "float8"),
        ("delta", "float8"),
    ),
    "asset_class_covariance": (
        ("series_id", "bigint"),
        ("method", "text"),
        ("origin_date", "date"),
        ("n_classes", "integer"),
        ("classes", "bigint[]"),
        ("packed_upper", "float8[]"),
        ("n_months", "integer"),
        ("shrinkage", "float8"),
        ("psd_min_eig", "float8"),
    ),
}


def _replace_forecast_small(
    db: Database, model_id: Optional[int], run_id: str, small: dict
) -> dict[str, int]:
    """Replace the model's small-table rows at the origins in ``_fd`` (the
    designation just made) with this run's, each with its origin's provenance.
    Returns the rows inserted per table."""
    unknown = sorted(set(small) - set(FORECAST_SMALL_COLUMNS))
    if unknown:
        raise ValueError(f"not a forecast small table: {unknown[0]}")
    counts = {}
    for name, columns in FORECAST_SMALL_COLUMNS.items():
        db.execute(
            f"DELETE FROM forecast.{name} WHERE model_id IS NOT DISTINCT FROM %s "
            "AND origin_date IN (SELECT origin_date FROM _fd)",
            (model_id,),
        )
        rows = small.get(name) or []
        if not rows:
            counts[name] = 0
            continue
        temp = f"_fs_{name}"
        db.execute(
            f"CREATE TEMP TABLE {temp} ("
            + ", ".join(f"{c} {'text' if t == 'jsonb' else t}" for c, t in columns)
            + ") ON COMMIT DROP"
        )
        _copy_rows(db, temp, [c for c, _ in columns], rows)
        names = ", ".join(c for c, _ in columns)
        values = ", ".join(
            f"s.{c}::jsonb" if t == "jsonb" else f"s.{c}" for c, t in columns
        )
        counts[name] = db.execute(
            f"""
            INSERT INTO forecast.{name} (model_id, {names}, run_id, provenance)
            SELECT %s, {values}, %s, d.provenance
              FROM {temp} s JOIN _fd d USING (origin_date)
            """,
            (model_id, run_id),
        )
    return counts


def promote_forecast_run(
    db: Database,
    *,
    run: dict,
    model_id: Optional[int],
    origins: Sequence[tuple[date, str]],
    partitions: Sequence[dict],
    diagnostics: Sequence[tuple] = (),
    small: Optional[dict[str, Sequence[tuple]]] = None,
) -> dict:
    """Step 4 of a forecast load (ADR 0039 §3), inside the caller's transaction,
    which holds the load's advisory lock.

    Records the run with the provenance the loader assigned (``run["provenance"]``,
    from ``run["loaded_at"]``, the promotion time), registers its files, and
    designates it origin by origin by ADR 0040 §4, ``origins`` being each origin
    with the run's provenance there:

    - an origin no run holds yet: this run (``first``);
    - an origin whose designated row is live: this run only if its row is live too
      (``later_live``: a re-run the same night); a backfilled row leaves it;
    - an origin whose designated row is backfilled: this run (``live_over_backfill``
      or ``later_backfill``: the latest-promoted backfill is current).

    A research run is designated nowhere. A file is current while its run is
    designated for an origin it holds (for parameters, an origin on or after the
    file's first refit, which they may serve). Every run this one displaced, and
    this run itself, is superseded once it is designated for no origin; a research
    run never is. Returns the counts, the reasons and the superseded runs. The
    caller commits, and renames the files only after the commit (ADR 0024 §3).
    ``diagnostics`` are the run's own (:func:`promote_forecast_score_run` states
    their columns).

    ``small`` holds the run's small tables by name, each row in
    :data:`FORECAST_SMALL_COLUMNS`' order. They hold the designated run's rows
    only: for every origin this run is now designated for, the model's rows of
    every small table are replaced by this run's, with the provenance the origin
    was designated with. An origin it is not designated for (a live row kept, or
    a research run) takes none of its rows.
    """
    _insert_forecast_run(db, run, model_id)
    _insert_forecast_partitions(db, run["run_id"], partitions)
    run_id = run["run_id"]
    loaded_at = run["loaded_at"]
    _insert_forecast_diagnostics(db, run_id, model_id, diagnostics)

    reasons: dict[str, int] = {}
    kept: list[date] = []
    replaced: set[str] = set()
    if run["run_type"] != "research":
        held = {
            r["origin_date"]: r
            for r in db.fetchall(
                """
                SELECT origin_date, run_id::text AS run_id, provenance
                  FROM forecast.designated_run
                 WHERE model_id IS NOT DISTINCT FROM %s
                   AND origin_date = ANY(%s::date[])
                   FOR UPDATE
                """,
                (model_id, [d for d, _ in origins]),
            )
        }
        rows = []
        for origin, provenance in origins:
            old = held.get(origin)
            if old is None:
                reason = "first"
            elif old["provenance"] == "live":
                if provenance != "live":
                    kept.append(origin)
                    continue
                reason = "later_live"
            else:
                reason = (
                    "live_over_backfill" if provenance == "live" else "later_backfill"
                )
            if old is not None:
                replaced.add(old["run_id"])
            reasons[reason] = reasons.get(reason, 0) + 1
            rows.append(
                (
                    origin,
                    provenance,
                    reason,
                    None if old is None else old["run_id"],
                )
            )
        db.execute(
            "CREATE TEMP TABLE _fd (origin_date date, provenance text, reason text, "
            "replaced_run_id uuid) ON COMMIT DROP"
        )
        _copy_rows(
            db, "_fd", ("origin_date", "provenance", "reason", "replaced_run_id"), rows
        )
        db.execute(
            """
            INSERT INTO forecast.designated_run
                   (model_id, origin_date, run_id, provenance, designated_at,
                    replaced_run_id, reason)
            SELECT %s, origin_date, %s, provenance, %s, replaced_run_id, reason
              FROM _fd
            ON CONFLICT ON CONSTRAINT ux_designated_run_model_origin DO UPDATE SET
                   run_id = EXCLUDED.run_id, provenance = EXCLUDED.provenance,
                   designated_at = EXCLUDED.designated_at,
                   replaced_run_id = EXCLUDED.replaced_run_id,
                   reason = EXCLUDED.reason
            """,
            (model_id, run_id, loaded_at),
        )
        small_counts = _replace_forecast_small(db, model_id, run_id, small or {})
    else:
        small_counts = {name: 0 for name in FORECAST_SMALL_COLUMNS}

    affected = sorted(replaced | {run_id})
    db.execute(
        """
        UPDATE forecast.partition p SET is_current = EXISTS (
               SELECT 1 FROM forecast.designated_run d
                WHERE d.run_id = p.run_id
                  AND d.origin_date >= p.date_from
                  AND (p.dataset = 'security_param' OR d.origin_date <= p.date_to))
         WHERE p.run_id = ANY(%s::uuid[]) AND p.removed_at IS NULL
        """,
        (affected,),
    )
    superseded = [
        r["run_id"]
        for r in db.fetchall(
            """
            UPDATE forecast.run r SET status = 'superseded', superseded_at = %s
             WHERE r.run_id = ANY(%s::uuid[]) AND r.status = 'promoted'
               AND r.run_type <> 'research'
               AND NOT EXISTS (SELECT 1 FROM forecast.designated_run d
                                WHERE d.run_id = r.run_id)
            RETURNING r.run_id::text AS run_id
            """,
            (loaded_at, affected),
        )
    ]
    return {
        "counts": {
            "partition": len(partitions),
            "designated": sum(reasons.values()),
            "kept_live": len(kept),
            **small_counts,
        },
        "reasons": dict(sorted(reasons.items())),
        "kept_live": kept,
        "replaced": sorted(replaced),
        "superseded": sorted(superseded),
    }


def forecast_scored_runs(db: Database, run_ids: Sequence[str]) -> dict[str, dict]:
    """The loaded runs a score run names (its ``norn_run`` inputs), by run id: the
    manifest's checksum, the model (name, version, hash) and the provenance."""
    if not run_ids:
        return {}
    return {
        r["run_id"]: r
        for r in db.fetchall(
            """
            SELECT r.run_id::text AS run_id, r.artifact_sha256, r.provenance,
                   r.config_hash, r.status, m.name, m.version
              FROM forecast.run r
              LEFT JOIN forecast.model_def m ON m.model_id = r.model_id
             WHERE r.run_id::text = ANY(%s)
            """,
            (list(run_ids),),
        )
    }


def forecast_entity_ids(
    db: Database, wanted: dict[str, set[str]]
) -> dict[tuple[str, str], int]:
    """``(level, code) -> entity_id`` for the codes named: an aggregate's
    ``aggregate_def`` id, an asset class's ``asset_class_def`` id, and a security's
    own id (its code is the id written out) where ``core.security`` holds it. A code
    the registry does not hold is absent."""
    out: dict[tuple[str, str], int] = {}
    tables = {
        "aggregate": ("aggregate_def", "aggregate_id"),
        "asset_class": ("asset_class_def", "asset_class_id"),
    }
    for level, codes in sorted(wanted.items()):
        if not codes:
            continue
        if level in tables:
            table, key = tables[level]
            for r in db.fetchall(
                f"SELECT code, {key} AS id FROM forecast.{table} "
                "WHERE code = ANY(%s)",
                (sorted(codes),),
            ):
                out[(level, r["code"])] = int(r["id"])
        elif level == "security":
            ids = {c: int(c) for c in codes if c.isdigit()}
            for sid in existing_security_ids(db, sorted(set(ids.values()))):
                out[(level, str(sid))] = sid
    return out


def forecast_open_pending(
    db: Database, security_ids: Sequence[int], date_from: date, date_to: date
) -> set[tuple[int, date, int]]:
    """The unresolved ``forecast.pending_target`` keys (security, origin, horizon)
    of ``security_ids`` with origins in the range, locked for the promotion that
    may resolve them."""
    if not security_ids:
        return set()
    return {
        (r["security_id"], r["origin_date"], r["horizon_sessions"])
        for r in db.fetchall(
            """
            SELECT security_id, origin_date, horizon_sessions
              FROM forecast.pending_target
             WHERE resolved_run_id IS NULL AND security_id = ANY(%s)
               AND origin_date BETWEEN %s AND %s
               FOR UPDATE
            """,
            (list(security_ids), date_from, date_to),
        )
    }


def promote_forecast_score_run(
    db: Database,
    *,
    run: dict,
    model_id: Optional[int],
    purpose: str,
    partitions: Sequence[dict],
    pending: Sequence[tuple],
    resolved: Sequence[tuple],
    aggregate_targets: Sequence[tuple],
    accuracy: Sequence[tuple],
    diagnostics: Sequence[tuple],
) -> dict:
    """Step 4 of a score run's load (``purpose`` score or rescore_pending; fafnir
    ADR 0039's amendment of 2026-12-16, ADR 0040 §8), inside the caller's
    transaction, which holds the load's advisory lock.

    A score run is designated for no origin and supersedes no compute run: its
    rows are another kind of output. It records the run and:

    - its ``security_target`` files, current at once (a reader keeps the
      latest-loaded row per key). A ``score`` run's file retires an earlier score
      run's file of the same year whose origins it covers; a ``rescore_pending``
      run retires nothing. A targets run left with no current file is superseded,
      so retention may remove its files.
    - ``pending``: (security_id, origin_date, horizon_sessions, delisting_date,
      reason) rows into the register; a key already registered keeps its row.
    - ``resolved``: the registered keys this run's targets score, (security_id,
      origin_date, horizon_sessions), marked resolved by it at the promotion time.
    - ``aggregate_targets``: (level, entity_id, origin_date, horizon_sessions,
      matured_on, realized_log_return, realized_variance, pending, pending_reason,
      n_members, n_members_pending) rows, replacing by key.
    - ``accuracy``: (series_id, horizon_sessions, level, entity_id, slice,
      origin_month, measure, provenance, value, n, n_pending, n_refused,
      n_flagged_input, complete_through) rows of ``model_id``, current values: a row
      replaces the stored one of its natural key unless that one was computed later
      (``computed_at``, the run's ``finished_at``), so a late load of an older run
      never undoes a recomputation.
    - ``diagnostics``: (series_id, origin_date, scope, name, level, entity_id,
      value, threshold, breached) rows of this run.
    """
    _insert_forecast_run(db, run, model_id)
    run_id = run["run_id"]
    loaded_at = run["loaded_at"]
    _insert_forecast_partitions(db, run_id, partitions)
    db.execute(
        "UPDATE forecast.partition SET is_current = true WHERE run_id = %s",
        (run_id,),
    )
    retired: list[str] = []
    superseded: list[str] = []
    if purpose == "score" and partitions:
        retired = [
            r["path"]
            for r in db.fetchall(
                """
                UPDATE forecast.partition old SET is_current = false
                  FROM forecast.partition new
                 WHERE new.run_id = %s AND new.dataset = 'security_target'
                   AND old.dataset = 'security_target' AND old.run_id <> new.run_id
                   AND old.is_current AND old.removed_at IS NULL
                   AND old.year = new.year
                   AND old.date_from >= new.date_from AND old.date_to <= new.date_to
                RETURNING old.path
                """,
                (run_id,),
            )
        ]
        superseded = [
            r["run_id"]
            for r in db.fetchall(
                """
                UPDATE forecast.run r SET status = 'superseded', superseded_at = %s
                 WHERE r.status = 'promoted' AND r.model_id IS NULL
                   AND r.run_id <> %s
                   AND r.manifest ? 'purpose'
                   AND EXISTS (SELECT 1 FROM forecast.partition p
                                WHERE p.run_id = r.run_id
                                  AND p.dataset = 'security_target')
                   AND NOT EXISTS (SELECT 1 FROM forecast.partition p
                                    WHERE p.run_id = r.run_id AND p.is_current)
                RETURNING r.run_id::text AS run_id
                """,
                (loaded_at, run_id),
            )
        ]

    registered = 0
    if pending:
        db.execute(
            "CREATE TEMP TABLE _fp (security_id bigint, origin_date date, "
            "horizon_sessions integer, delisting_date date, reason text) "
            "ON COMMIT DROP"
        )
        _copy_rows(
            db,
            "_fp",
            (
                "security_id",
                "origin_date",
                "horizon_sessions",
                "delisting_date",
                "reason",
            ),
            pending,
        )
        registered = len(
            db.fetchall(
                """
                INSERT INTO forecast.pending_target
                       (security_id, origin_date, horizon_sessions, delisting_date,
                        reason, run_id)
                SELECT security_id, origin_date, horizon_sessions, delisting_date,
                       reason, %s FROM _fp
                ON CONFLICT (security_id, origin_date, horizon_sessions) DO NOTHING
                RETURNING security_id
                """,
                (run_id,),
            )
        )
    n_resolved = 0
    if resolved:
        db.execute(
            "CREATE TEMP TABLE _fr (security_id bigint, origin_date date, "
            "horizon_sessions integer) ON COMMIT DROP"
        )
        _copy_rows(
            db, "_fr", ("security_id", "origin_date", "horizon_sessions"), resolved
        )
        n_resolved = len(
            db.fetchall(
                """
                UPDATE forecast.pending_target p
                   SET resolved_run_id = %s, resolved_at = %s
                  FROM _fr
                 WHERE p.security_id = _fr.security_id
                   AND p.origin_date = _fr.origin_date
                   AND p.horizon_sessions = _fr.horizon_sessions
                   AND p.resolved_run_id IS NULL
                RETURNING p.security_id
                """,
                (run_id, loaded_at),
            )
        )

    aggregate_columns = (
        "level",
        "entity_id",
        "origin_date",
        "horizon_sessions",
        "matured_on",
        "realized_log_return",
        "realized_variance",
        "pending",
        "pending_reason",
        "n_members",
        "n_members_pending",
    )
    if aggregate_targets:
        db.execute(
            "CREATE TEMP TABLE _fa (level text, entity_id bigint, origin_date date, "
            "horizon_sessions integer, matured_on date, realized_log_return float8, "
            "realized_variance float8, pending boolean, pending_reason text, "
            "n_members integer, n_members_pending integer) ON COMMIT DROP"
        )
        _copy_rows(db, "_fa", aggregate_columns, aggregate_targets)
        cols = ", ".join(aggregate_columns)
        updates = ", ".join(
            f"{c} = EXCLUDED.{c}" for c in aggregate_columns[4:] + ("run_id",)
        )
        db.execute(
            f"""
            INSERT INTO forecast.aggregate_target ({cols}, run_id)
            SELECT {cols}, %s FROM _fa
            ON CONFLICT (level, entity_id, origin_date, horizon_sessions)
            DO UPDATE SET {updates}
            """,
            (run_id,),
        )

    accuracy_columns = (
        "series_id",
        "horizon_sessions",
        "level",
        "entity_id",
        "slice",
        "origin_month",
        "measure",
        "provenance",
        "value",
        "n",
        "n_pending",
        "n_refused",
        "n_flagged_input",
        "complete_through",
    )
    written = {"inserted": 0, "replaced": 0, "kept": 0}
    if accuracy:
        db.execute(
            "CREATE TEMP TABLE _fx (series_id bigint, horizon_sessions integer, "
            "level text, entity_id bigint, slice text, origin_month date, "
            "measure text, provenance text, value float8, n integer, "
            "n_pending integer, n_refused integer, n_flagged_input integer, "
            "complete_through date) ON COMMIT DROP"
        )
        _copy_rows(db, "_fx", accuracy_columns, accuracy)
        cols = ", ".join(accuracy_columns)
        updates = ", ".join(
            f"{c} = EXCLUDED.{c}"
            for c in accuracy_columns[8:] + ("run_id", "computed_at")
        )
        rows = db.fetchall(
            f"""
            INSERT INTO forecast.accuracy (model_id, {cols}, run_id, computed_at)
            SELECT %s, {cols}, %s, %s FROM _fx
            ON CONFLICT ON CONSTRAINT ux_accuracy DO UPDATE SET {updates}
             WHERE forecast.accuracy.computed_at <= EXCLUDED.computed_at
            RETURNING (xmax = 0) AS inserted
            """,
            (model_id, run_id, run["finished_at"]),
        )
        written["inserted"] = sum(1 for r in rows if r["inserted"])
        written["replaced"] = len(rows) - written["inserted"]
        written["kept"] = len(accuracy) - len(rows)

    breached = _insert_forecast_diagnostics(db, run_id, model_id, diagnostics)

    return {
        "counts": {
            "partition": len(partitions),
            "designated": 0,
            "kept_live": 0,
            "pending_registered": registered,
            "pending_resolved": n_resolved,
            "aggregate_target": len(aggregate_targets),
            "accuracy": written,
            "diagnostic": len(diagnostics),
            "breached": breached,
        },
        "retired": sorted(retired),
        "reasons": {},
        "kept_live": [],
        "replaced": [],
        "superseded": sorted(superseded),
    }


def forecast_pending_targets(db: Database) -> list[dict]:
    """The pending register: every unresolved row, oldest delisting first, and the
    count of resolved ones."""
    return db.fetchall("""
        SELECT security_id, origin_date, horizon_sessions, delisting_date, reason,
               run_id::text AS run_id
          FROM forecast.pending_target
         WHERE resolved_run_id IS NULL
         ORDER BY delisting_date, security_id, origin_date, horizon_sessions
        """)


def forecast_designated_models(db: Database) -> list[dict]:
    """The model versions with a designated origin, in id order: what the stored
    forecast checks judge (VM-A10)."""
    return db.fetchall("""
        SELECT m.model_id, m.name, m.version, m.model_family, m.config, m.status,
               m.start_date
          FROM forecast.model_def m
         WHERE EXISTS (SELECT 1 FROM forecast.designated_run d
                        WHERE d.model_id = m.model_id)
         ORDER BY m.model_id
        """)


def forecast_designated(db: Database, model_id: int) -> dict:
    """A model version's designated run per origin, ``{origin_date: run_id}``."""
    return {
        r["origin_date"]: r["run_id"]
        for r in db.fetchall(
            """
            SELECT origin_date, run_id::text AS run_id
              FROM forecast.designated_run WHERE model_id = %s
             ORDER BY origin_date
            """,
            (model_id,),
        )
    }


def forecast_traded(
    db: Database, security_ids: Sequence[int], days: Sequence[date]
) -> set[tuple[int, date]]:
    """Which of the (security, session) pairs have a price bar
    (``forecast_missing_session``)."""
    if not security_ids:
        return set()
    rows = db.fetchall(
        """
        SELECT k.security_id, k.trade_date
          FROM unnest(%s::bigint[], %s::date[]) AS k (security_id, trade_date)
         WHERE EXISTS (SELECT 1 FROM core.daily_price p
                        WHERE p.security_id = k.security_id
                          AND p.trade_date = k.trade_date)
        """,
        (list(security_ids), list(days)),
    )
    return {(int(r["security_id"]), r["trade_date"]) for r in rows}


def write_forecast_flags(db: Database, conditions: Sequence[dict]) -> int:
    """Insert stored forecast conditions as flags, once per open (or accepted)
    condition (VM-A10). Each condition is ``check``, ``severity``, ``key``,
    ``detail`` and ``table``; a ``security_id`` in the key is the flag's own
    column, and the rest of the key is its ``record_key``. Returns the number of
    new flags."""
    written = 0
    for c in conditions:
        key = dict(c["key"])
        sid = key.pop("security_id", None)
        record_key = json.dumps(key, sort_keys=True)
        row = db.fetchone(
            """
            INSERT INTO ops.data_quality_flag
                   (security_id, table_name, record_key, check_name, severity,
                    detail, detected_at)
            SELECT %s, %s, %s::jsonb, %s, %s, %s::jsonb, now()
             WHERE NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = %s
                       AND f.security_id IS NOT DISTINCT FROM %s::bigint
                       AND f.record_key = %s::jsonb
                       AND (f.resolved_at IS NULL OR f.accepted_at IS NOT NULL))
            RETURNING 1
            """,
            (
                sid,
                c["table"],
                record_key,
                c["check"],
                c["severity"],
                json.dumps(c["detail"], default=str),
                c["check"],
                sid,
                record_key,
            ),
        )
        written += row is not None
    return written


def forecast_pending_resolved_count(db: Database) -> int:
    """Pending targets a rescoring run has scored."""
    return int(
        db.fetchval(
            "SELECT count(*) FROM forecast.pending_target "
            "WHERE resolved_run_id IS NOT NULL"
        )
        or 0
    )


def forecast_runs(
    db: Database,
    *,
    model: Optional[str] = None,
    since: Optional[date] = None,
    provenance: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """Loaded forecast runs, newest first. ``model`` is a name or ``NAME@VERSION``;
    ``realized`` names the realized set (model null)."""
    where, params = ["true"], []
    if model == "realized":
        where.append("r.model_id IS NULL")
    elif model is not None:
        where.append("(m.name = %s OR m.name || '@' || m.version = %s)")
        params += [model, model]
    if since is not None:
        where.append("r.date_to >= %s")
        params.append(since)
    if provenance is not None:
        where.append("r.provenance = %s")
        params.append(provenance)
    sql = f"""
        SELECT r.run_id::text AS run_id, m.name AS model, m.version, r.run_type,
               r.claimed_provenance, r.provenance, r.date_from, r.date_to,
               r.status, r.norn_version, r.loaded_at, r.superseded_at,
               r.row_counts, r.ingestion_run_id, r.manifest->>'purpose' AS purpose,
               (SELECT count(*) FROM forecast.designated_run d
                 WHERE d.run_id = r.run_id) AS designated_origins
          FROM forecast.run r
          LEFT JOIN forecast.model_def m ON m.model_id = r.model_id
         WHERE {' AND '.join(where)}
         ORDER BY r.loaded_at DESC, r.run_id
    """
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    return db.fetchall(sql, params)


def forecast_partitions(db: Database, model_id: Optional[int] = None) -> list[dict]:
    """Every registered forecast file (or only a model version's) with its run's
    status and its model version's name."""
    return db.fetchall(
        """
        SELECT p.partition_id, p.run_id::text AS run_id, p.dataset, p.model_id,
               m.name AS model_name, m.version AS model_version,
               p.year, p.path, p.sha256, p.row_count, p.date_from, p.date_to,
               p.is_current, p.removed_at,
               r.status AS run_status, r.superseded_at, r.loaded_at
          FROM forecast.partition p
          JOIN forecast.run r ON r.run_id = p.run_id
          LEFT JOIN forecast.model_def m ON m.model_id = p.model_id
         WHERE %(model_id)s::bigint IS NULL OR p.model_id = %(model_id)s::bigint
         ORDER BY p.path
        """,
        {"model_id": model_id},
    )


def forecast_mark_removed(
    db: Database, partition_ids: Sequence[int], removed_at: datetime
) -> int:
    """Record that files were removed from the store (retention or purge): the
    register rows stay, not current, with when they went (ADR 0038 §5)."""
    if not partition_ids:
        return 0
    return db.execute(
        """
        UPDATE forecast.partition SET is_current = false, removed_at = %s
         WHERE partition_id = ANY(%s) AND removed_at IS NULL
        """,
        (removed_at, list(partition_ids)),
    )


def forecast_runs_loaded_at(
    db: Database, run_ids: Sequence[str]
) -> dict[str, datetime]:
    """Of ``run_ids``, those with a ``forecast.run`` row, with when each was
    promoted."""
    if not run_ids:
        return {}
    return {
        r["run_id"]: r["loaded_at"]
        for r in db.fetchall(
            "SELECT run_id::text AS run_id, loaded_at FROM forecast.run "
            "WHERE run_id::text = ANY(%s)",
            (list(run_ids),),
        )
    }


def forecast_model_versions(db: Database, name: str) -> list[dict]:
    """Every version of a forecast model, the most recently promoted first, then
    the rest by version."""
    return db.fetchall(
        """
        SELECT model_id, name, version, model_family, status, published_at,
               promoted_at
          FROM forecast.model_def
         WHERE name = %s
         ORDER BY promoted_at DESC NULLS LAST, version
        """,
        (name,),
    )


def forecast_challengers(db: Database, model_id: int) -> list[dict]:
    """A model version's challenger series."""
    return db.fetchall(
        """
        SELECT s.series_id, s.code
          FROM forecast.model_series ms
          JOIN forecast.series_def s USING (series_id)
         WHERE ms.model_id = %s AND ms.role = 'challenger'
         ORDER BY ms.position
        """,
        (model_id,),
    )


def forecast_accuracy_rows(
    db: Database, run_id: str, model_id: int, series_id: int
) -> int:
    """How many accuracy rows ``run_id`` stored for a series of a model version:
    the evaluation report a challenger's promotion rests on (norn ADR 0003 §6)."""
    return int(
        db.fetchval(
            """
            SELECT count(*) FROM forecast.accuracy
             WHERE run_id::text = %s AND model_id = %s AND series_id = %s
            """,
            (run_id, model_id, series_id),
        )
        or 0
    )


def forecast_promoted_run_count(db: Database, model_id: int) -> int:
    """A model version's promoted daily and backfill runs."""
    return int(
        db.fetchval(
            """
            SELECT count(*) FROM forecast.run
             WHERE model_id = %s AND run_type <> 'research'
            """,
            (model_id,),
        )
        or 0
    )


def set_forecast_model_production(
    db: Database, model_id: int, name: str, promoted_at: datetime
) -> list[str]:
    """Make a version production and the name's previous production version
    superseded, in the caller's transaction; returns the superseded versions. The
    one-production index holds the rule; this only orders the two writes."""
    demoted = [
        r["version"]
        for r in db.fetchall(
            """
            UPDATE forecast.model_def SET status = 'superseded'
             WHERE name = %s AND status = 'production' AND model_id <> %s
            RETURNING version
            """,
            (name, model_id),
        )
    ]
    db.execute(
        """
        UPDATE forecast.model_def SET status = 'production', promoted_at = %s
         WHERE model_id = %s
        """,
        (promoted_at, model_id),
    )
    return demoted


def record_forecast_promotion(db: Database, params: dict) -> int:
    """Record a ``fafnir forecast promote`` and its evidence (the evaluation report
    run ids, or the owner's review) in ``ops.ingestion_run``, in the caller's
    transaction; returns its id."""
    return int(
        db.fetchval(
            """
            INSERT INTO ops.ingestion_run
                (source, endpoint, params, status, started_at, finished_at)
            VALUES ('fafnir', 'forecast_promote', %s::jsonb, 'success', now(), now())
            RETURNING ingestion_run_id
            """,
            (json.dumps(params, default=str),),
        )
    )


def forecast_live_origins(db: Database, model_id: int) -> list[date]:
    """The origins a model version holds a live designation for: what a purge
    would take that no backfill can recreate (ADR 0040 §3)."""
    return [
        r["origin_date"]
        for r in db.fetchall(
            """
            SELECT origin_date FROM forecast.designated_run
             WHERE model_id = %s AND provenance = 'live'
             ORDER BY origin_date
            """,
            (model_id,),
        )
    ]


def forecast_known_run_ids(db: Database, run_ids: Sequence[str]) -> set[str]:
    """Of ``run_ids``, those with a ``forecast.run`` row."""
    if not run_ids:
        return set()
    return {
        r["run_id"]
        for r in db.fetchall(
            "SELECT run_id::text AS run_id FROM forecast.run "
            "WHERE run_id::text = ANY(%s)",
            (list(run_ids),),
        )
    }


# ---------------------------------------------------------------------------
# Composites (EI-13, migration 0062): what `fafnir indicators composite` reads
# and writes. The arithmetic is fafnir.indicators.composite's; the run is
# fafnir.indicators.composite_run's.
# ---------------------------------------------------------------------------
_COMPOSITE_SERIES_COLUMNS = """
    s.indicator_id, s.code, s.source, s.units, s.frequency, s.derivation,
    s.derivation_version, s.inputs, s.composite_of, s.base_year, s.min_member_share,
    s.composite, s.composite_basis, s.composite_change, s.sign
"""


def composite_series(db: Database) -> list[dict]:
    """Every registered composite and every registered member of one, in byte order
    of code (``composite_of`` marks a composite; ``composite`` a member)."""
    return db.fetchall(f"""
        SELECT {_COMPOSITE_SERIES_COLUMNS}
          FROM core.indicator_series s
         WHERE s.composite_of IS NOT NULL OR s.composite IS NOT NULL
         ORDER BY s.code COLLATE "C"
        """)


def composite_input_ids(db: Database, codes: Sequence[str]) -> dict[str, int]:
    """The indicator ids of stored inputs, by code (an unregistered one is absent)."""
    rows = db.fetchall(
        "SELECT code, indicator_id FROM core.indicator_series WHERE code = ANY(%s)",
        (list(codes),),
    )
    return {r["code"]: int(r["indicator_id"]) for r in rows}


def composite_high_water(
    db: Database, indicator_ids: Sequence[int], treasury: Sequence[str]
) -> tuple[int, Optional[datetime]]:
    """The highest vintage id of the inputs, and the latest load of their Treasury
    rates, once every insert begun before this call has committed.

    ``LOCK ... IN SHARE MODE`` waits for every transaction inserting into the
    vintage table (and the Treasury observations) to finish, and the caller commits
    straight after: a vintage written later is given a higher id than this, so no
    computation ever reads a set that a late commit could still change under it.
    """
    db.execute("LOCK TABLE core.indicator_vintage IN SHARE MODE")
    if treasury:
        db.execute("LOCK TABLE core.economic_observation IN SHARE MODE")
    high = db.fetchval(
        "SELECT coalesce(max(vintage_id), 0) FROM core.indicator_vintage "
        "WHERE indicator_id = ANY(%s) AND derivation_version IS NULL",
        (list(indicator_ids),),
    )
    loaded = None
    if treasury:
        loaded = db.fetchval(
            """
            SELECT max(o.loaded_at)
              FROM core.economic_observation o
              JOIN core.economic_series s USING (series_id)
             WHERE s.series_code = ANY(%s)
            """,
            (list(treasury),),
        )
    return int(high), loaded


_COMPOSITE_INPUTS = """
    SELECT 'indicator:' || s.code AS leg, v.obs_date, v.value, v.available_on,
           v.realtime_start, v.vintage_id, v.vintage_source, NULL::timestamptz AS loaded_at
      FROM core.indicator_vintage v
      JOIN core.indicator_series s USING (indicator_id)
     WHERE s.code = ANY(%(indicators)s) AND v.derivation_version IS NULL
       AND v.vintage_id <= %(high)s
    UNION ALL
    SELECT 'treasury:' || s.series_code, o.obs_date, o.value, o.vintage_date,
           o.vintage_date, NULL::bigint, 'treasury', o.loaded_at
      FROM core.economic_observation o
      JOIN core.economic_series s USING (series_id)
     WHERE s.series_code = ANY(%(treasury)s)
       AND s.quote_convention IN ('bank_discount_act360', 'cmt_bond_equivalent')
       AND o.loaded_at <= %(loaded)s
"""


def stream_composite_inputs(
    db: Database,
    indicators: Sequence[str],
    treasury: Sequence[str],
    high: int,
    loaded: Optional[datetime],
) -> Iterable[dict]:
    """Every vintage of the inputs a computation up to these high-water marks may
    read, in availability order, a row at a time (the connection serves nothing
    else until the iteration ends)."""
    from psycopg.rows import dict_row

    sql = f"""
        SELECT * FROM ({_COMPOSITE_INPUTS}) i
         ORDER BY i.available_on, i.realtime_start, i.vintage_id NULLS FIRST, i.leg,
                  i.obs_date
        """
    with db.conn.cursor(row_factory=dict_row) as cur:
        yield from cur.stream(
            sql,
            {
                "indicators": list(indicators),
                "treasury": list(treasury),
                "high": high,
                "loaded": loaded or datetime(1900, 1, 1),
            },
        )


def stream_composite_inputs_scheduled(
    db: Database,
    indicator_id: int,
    version: int,
    indicators: Sequence[str],
    treasury: Sequence[str],
) -> Iterable[dict]:
    """Every vintage the stored computations of a composite read, each with the
    as-of date of the first computation that read it (``included``), in that
    order: the set each one read, rebuilt by its rule (migration 0062).

    A vintage is read from the first computation dated after its availability
    (``by_date``) whose high-water mark reaches it (``by_load``, the first by its
    mark); the marks rise with the date, so that is the later of the two (a mark
    that falls is a mismatch of its own). ``previous_high`` is the
    high-water mark of the last computation dated on or before its availability:
    when that already reached it, a computation should exist the day after its
    availability.
    """
    from psycopg.rows import dict_row

    # Each lookup is one probe of an index on the computations (0062), never a scan:
    # the vintages number about a million at the core load's scale.
    c = (
        "core.indicator_composite_computation c WHERE c.indicator_id = %(id)s "
        "AND c.derivation_version = %(version)s"
    )
    sql = f"""
        WITH i AS ({_COMPOSITE_INPUTS})
        SELECT i.*, t.by_date, t.by_load, t.previous_high,
               greatest(t.by_date, t.by_load) AS included
          FROM i
         CROSS JOIN LATERAL (
                SELECT (SELECT c.as_of FROM {c} AND c.as_of > i.available_on
                         ORDER BY c.as_of LIMIT 1) AS by_date,
                       CASE WHEN i.vintage_id IS NOT NULL
                            THEN (SELECT c.as_of FROM {c}
                                     AND c.vintage_high_water >= i.vintage_id
                                   ORDER BY c.vintage_high_water, c.as_of LIMIT 1)
                            ELSE (SELECT c.as_of FROM {c}
                                     AND c.treasury_loaded_through >= i.loaded_at
                                   ORDER BY c.treasury_loaded_through, c.as_of LIMIT 1)
                       END AS by_load,
                       (SELECT CASE WHEN i.vintage_id IS NOT NULL
                                    THEN c.vintage_high_water >= i.vintage_id
                                    ELSE c.treasury_loaded_through >= i.loaded_at END
                          FROM {c} AND c.as_of <= i.available_on
                         ORDER BY c.as_of DESC LIMIT 1) AS previous_high
               ) t
         WHERE t.by_date IS NOT NULL AND t.by_load IS NOT NULL
         ORDER BY included, i.available_on, i.realtime_start, i.vintage_id NULLS FIRST,
                  i.leg, i.obs_date
        """
    with db.conn.cursor(row_factory=dict_row) as cur:
        yield from cur.stream(
            sql,
            {
                "id": indicator_id,
                "version": version,
                "indicators": list(indicators),
                "treasury": list(treasury),
                "high": 2**62,
                "loaded": datetime(9999, 1, 1),
            },
        )


def composite_computations(db: Database, indicator_id: int, version: int) -> list[dict]:
    """A composite's computations of one method version, by as-of date."""
    return db.fetchall(
        """
        SELECT computation_id, as_of, vintage_high_water, treasury_loaded_through,
               members, base, base_month, rows_stored
          FROM core.indicator_composite_computation
         WHERE indicator_id = %s AND derivation_version = %s
         ORDER BY as_of
        """,
        (indicator_id, version),
    )


def composite_last_computation(
    db: Database, indicator_id: int, version: int
) -> Optional[dict]:
    return db.fetchone(
        """
        SELECT as_of, vintage_high_water, treasury_loaded_through, members
          FROM core.indicator_composite_computation
         WHERE indicator_id = %s AND derivation_version = %s
         ORDER BY as_of DESC LIMIT 1
        """,
        (indicator_id, version),
    )


def composite_stored_latest(
    db: Database, indicator_id: int, version: int
) -> list[dict]:
    """Each month's latest stored composite row: what a new computation is compared
    with to decide whether it stores a row."""
    return db.fetchall(
        """
        SELECT DISTINCT ON (v.obs_date)
               v.obs_date, v.value_text, x.members_present, x.null_reason
          FROM core.indicator_vintage v
          JOIN core.indicator_composite_value x USING (vintage_id)
         WHERE v.indicator_id = %s AND v.derivation_version = %s
         ORDER BY v.obs_date, v.realtime_start DESC
        """,
        (indicator_id, version),
    )


def stream_composite_stored(
    db: Database, indicator_id: int, version: int
) -> Iterable[dict]:
    """Every stored composite row of one method version, by realtime_start."""
    from psycopg.rows import dict_row

    with db.conn.cursor(row_factory=dict_row) as cur:
        yield from cur.stream(
            """
            SELECT v.vintage_id, v.obs_date, v.realtime_start, v.available_on,
                   v.value_text, x.members_present, x.members_total, x.null_reason
              FROM core.indicator_vintage v
              JOIN core.indicator_composite_value x USING (vintage_id)
             WHERE v.indicator_id = %s AND v.derivation_version = %s
             ORDER BY v.realtime_start, v.obs_date
            """,
            (indicator_id, version),
        )


def stream_composite_reads(
    db: Database, indicator_id: int, version: int
) -> Iterable[dict]:
    """Every recorded read of a composite's computations, by as-of date and input."""
    from psycopg.rows import dict_row

    with db.conn.cursor(row_factory=dict_row) as cur:
        yield from cur.stream(
            """
            SELECT c.as_of, r.input, r.vintages_read, r.observations, r.max_vintage_id,
                   r.last_available_on, r.dated_by_rule, r.dated_until
              FROM core.indicator_composite_read r
              JOIN core.indicator_composite_computation c USING (computation_id)
             WHERE c.indicator_id = %s AND c.derivation_version = %s
             ORDER BY c.as_of, r.input COLLATE "C"
            """,
            (indicator_id, version),
        )


def insert_composite_computation(
    db: Database,
    *,
    indicator_id: int,
    version: int,
    as_of: date,
    high: int,
    loaded: Optional[datetime],
    members: Sequence[str],
    base: str,
    base_month: Optional[date],
    rows: Sequence[Any],
    reads: Sequence[Any],
    ingestion_run_id: Optional[int],
) -> int:
    """One computation, the composite rows it stores (``MonthValue``\\ s), their
    members present, and what it read (``Read``\\ s). Returns its id."""
    computation_id = db.fetchval(
        """
        INSERT INTO core.indicator_composite_computation
               (indicator_id, derivation_version, as_of, vintage_high_water,
                treasury_loaded_through, members, base, base_month, rows_stored,
                ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING computation_id
        """,
        (
            indicator_id,
            version,
            as_of,
            high,
            loaded,
            list(members),
            base,
            base_month,
            len(rows),
            ingestion_run_id,
        ),
    )
    if rows:
        stored = db.fetchall(
            """
            INSERT INTO core.indicator_vintage
                   (indicator_id, obs_date, period_end, realtime_start, value_text,
                    value, vintage_source, available_on, derivation_version,
                    ingestion_run_id)
            SELECT %s, t.obs_date, t.period_end, %s, t.value_text, t.value, 'derived',
                   %s, %s, %s
              FROM unnest(%s::date[], %s::date[], %s::text[], %s::numeric[])
                   AS t(obs_date, period_end, value_text, value)
            RETURNING vintage_id, obs_date
            """,
            (
                indicator_id,
                as_of,
                as_of - timedelta(days=1),
                version,
                ingestion_run_id,
                [r.obs_date for r in rows],
                [r.period_end for r in rows],
                [r.value_text for r in rows],
                [r.value for r in rows],
            ),
        )
        ids = {s["obs_date"]: int(s["vintage_id"]) for s in stored}
        db.execute(
            """
            INSERT INTO core.indicator_composite_value
                   (vintage_id, indicator_id, computation_id, members_present,
                    members_total, null_reason)
            SELECT t.vintage_id, %s, %s, t.present, t.total, t.reason
              FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::text[])
                   AS t(vintage_id, present, total, reason)
            """,
            (
                indicator_id,
                computation_id,
                [ids[r.obs_date] for r in rows],
                [r.present for r in rows],
                [r.total for r in rows],
                [r.null_reason for r in rows],
            ),
        )
    if reads:
        db.execute(
            """
            INSERT INTO core.indicator_composite_read
                   (computation_id, indicator_id, input, vintages_read, observations,
                    max_vintage_id, last_available_on, dated_by_rule, dated_until)
            SELECT %s, %s, t.input, t.n, t.obs, t.max_id, t.last_on, t.dated, t.until
              FROM unnest(%s::text[], %s::int[], %s::int[], %s::bigint[], %s::date[],
                          %s::int[], %s::date[])
                   AS t(input, n, obs, max_id, last_on, dated, until)
            """,
            (
                computation_id,
                indicator_id,
                [r.leg for r in reads],
                [r.vintages_read for r in reads],
                [r.observations for r in reads],
                [r.max_vintage_id for r in reads],
                [r.last_available_on for r in reads],
                [r.dated_by_rule for r in reads],
                [r.dated_until for r in reads],
            ),
        )
    return int(computation_id)


# ---------------------------------------------------------------------------
# The nightly forecast step (ADR 0043, VM-A12)
# ---------------------------------------------------------------------------
def forecast_production_models(
    db: Database, names: Optional[Sequence[str]]
) -> list[dict]:
    """The production versions of ``names`` (None: of every model), in the order
    the names are given, else by name."""
    rows = db.fetchall(
        """
        SELECT model_id, name, version, model_family, config_hash, config,
               start_date, promoted_at
          FROM forecast.model_def
         WHERE status = 'production'
           AND (%(names)s::text[] IS NULL OR name = ANY(%(names)s))
         ORDER BY name, version
        """,
        {"names": None if names is None else list(names)},
    )
    if names is None:
        return rows
    order = {n: i for i, n in enumerate(names)}
    return sorted(rows, key=lambda r: order[r["name"]])


def forecast_last_designated(db: Database, model_id: Optional[int]) -> Optional[date]:
    """The model version's latest designated origin (None: the realized set's),
    or None when it has none."""
    return db.fetchval(
        """
        SELECT max(origin_date) FROM forecast.designated_run
         WHERE model_id IS NOT DISTINCT FROM %s
        """,
        (model_id,),
    )


def forecast_latest_breaches(db: Database, model_id: int) -> list[dict]:
    """The breached diagnostics of the model version's most recently loaded
    promoted run that stored any diagnostic."""
    return db.fetchall(
        """
        WITH latest AS (
            SELECT r.run_id FROM forecast.run r
             WHERE r.model_id = %s AND r.status = 'promoted'
               AND EXISTS (SELECT 1 FROM forecast.diagnostic d
                            WHERE d.run_id = r.run_id)
             ORDER BY r.loaded_at DESC LIMIT 1)
        SELECT d.run_id::text AS run_id, d.origin_date, d.scope, d.name,
               s.code AS series_code, d.value, d.threshold
          FROM forecast.diagnostic d
          JOIN latest l ON l.run_id = d.run_id
          LEFT JOIN forecast.series_def s ON s.series_id = d.series_id
         WHERE d.breached
         ORDER BY d.origin_date NULLS FIRST, d.scope, d.name, s.code
        """,
        (model_id,),
    )


def forecast_open_flag_counts(db: Database) -> list[dict]:
    """Open forecast flags (``forecast_*`` checks, ``forecast_dorq_*`` among them)
    by check and severity."""
    return db.fetchall(r"""
        SELECT check_name, severity, count(*) AS flags
          FROM ops.data_quality_flag
         WHERE resolved_at IS NULL AND check_name LIKE 'forecast\_%'
         GROUP BY check_name, severity
         ORDER BY check_name, severity
        """)


def forecast_score_runs(
    db: Database, model_id: int, date_from: date, date_to: date
) -> list[dict]:
    """The runs of the model version designated for an origin from ``date_from`` to
    ``date_to``, with their stored provenance: what one night's ``norn score``
    reads (the months scored, and the runs whose refits their first origins use)."""
    return db.fetchall(
        """
        SELECT r.run_id::text AS run_id, r.provenance, r.date_from, r.date_to
          FROM forecast.run r
         WHERE r.run_id IN (
                 SELECT d.run_id FROM forecast.designated_run d
                  WHERE d.model_id = %s AND d.origin_date BETWEEN %s AND %s)
         ORDER BY r.date_from, r.run_id
        """,
        (model_id, date_from, date_to),
    )


def forecast_runs_still_scored(
    db: Database, run_ids: Sequence[str], since: date, lookback_days: int
) -> set[str]:
    """Of ``run_ids``, the forecast runs ``norn score`` may still read from their
    artifacts (ADR 0038 §5, amended): a run of a model, not itself a score run,
    whose last origin is on or after ``since``, or whose origins reach a month an
    open pending target's rescoring scores (its origin's month, and the
    ``lookback_days`` before it for the refits)."""
    if not run_ids:
        return set()
    return {
        r["run_id"]
        for r in db.fetchall(
            """
            SELECT r.run_id::text AS run_id FROM forecast.run r
             WHERE r.run_id::text = ANY(%(ids)s)
               AND r.model_id IS NOT NULL
               AND r.manifest->>'purpose' IS NULL
               AND (r.date_to >= %(since)s
                    OR EXISTS (
                        SELECT 1 FROM forecast.pending_target p
                         WHERE p.resolved_run_id IS NULL
                           AND r.date_to >= p.origin_date - %(lookback)s
                           AND r.date_from < (date_trunc('month', p.origin_date)
                                              + interval '1 month')::date))
            """,
            {"ids": list(run_ids), "since": since, "lookback": lookback_days},
        )
    }


# ---------------------------------------------------------------------------
# Fund holdings from Form N-PORT (ADR 0045, migration 0076)
# ---------------------------------------------------------------------------
def holdings_funds(db: Database) -> list[dict]:
    """The funds whose holdings are loaded, and the stated exceptions, with each
    one's symbol, name and resolved CIK (:func:`security_identities`)."""
    rows = db.fetchall("""
        SELECT f.security_id, s.primary_symbol AS symbol, f.purpose, f.files_nport,
               f.note, f.added_by, f.added_at
          FROM ref.holdings_fund f
          JOIN core.security s USING (security_id)
         ORDER BY f.purpose, s.primary_symbol, f.security_id
        """)
    who = security_identities(db, [r["security_id"] for r in rows])
    for r in rows:
        found = who.get(r["security_id"], {})
        r["cik"] = found.get("cik")
        r["name"] = found.get("company_name")
    return rows


def set_holdings_fund(
    db: Database,
    security_id: int,
    *,
    purpose: str,
    files_nport: bool,
    note: Optional[str],
    added_by: str,
) -> bool:
    """Add a fund to the list, or change its entry. True when it was not there."""
    row = db.fetchone(
        """
        INSERT INTO ref.holdings_fund
            (security_id, purpose, files_nport, note, added_by)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (security_id) DO UPDATE
           SET purpose = EXCLUDED.purpose, files_nport = EXCLUDED.files_nport,
               note = EXCLUDED.note, added_by = EXCLUDED.added_by, added_at = now()
        RETURNING (xmax = 0) AS inserted
        """,
        (security_id, purpose, files_nport, note, added_by),
    )
    return bool(row["inserted"])


def remove_holdings_fund(db: Database, security_id: int) -> bool:
    """Stop loading a fund. What was loaded for it stays."""
    return bool(
        db.execute(
            "DELETE FROM ref.holdings_fund WHERE security_id = %s", (security_id,)
        )
    )


def symbol_periods(db: Database, security_id: int) -> list[dict]:
    """Every ticker a security traded under, ``symbol``, ``valid_from`` and
    ``valid_to`` (inclusive; None while open)."""
    return db.fetchall(
        "SELECT symbol, valid_from, valid_to FROM core.symbol_xref "
        "WHERE security_id = %s ORDER BY valid_from, symbol",
        (security_id,),
    )


_NPORT_HEADER_COLUMNS = (
    "accession_no, cik, form_type, filing_date, path, accepted_at, period_end, "
    "series_id, series_name, classes"
)


def nport_filings(
    db: Database,
    *,
    ciks: Optional[Sequence[str]] = None,
    accessions: Optional[Sequence[str]] = None,
    with_document: bool = False,
) -> list[dict]:
    """Landed N-PORT headers in filing order; ``has_document`` says whether the
    report was landed too, and ``with_document`` keeps only those."""
    return db.fetchall(
        f"""
        SELECT {_NPORT_HEADER_COLUMNS}, document_gz IS NOT NULL AS has_document
          FROM landing.nport_filing
         WHERE (%(ciks)s::text[] IS NULL OR cik = ANY(%(ciks)s::text[]))
           AND (%(acc)s::text[] IS NULL OR accession_no = ANY(%(acc)s::text[]))
           AND (NOT %(doc)s OR document_gz IS NOT NULL)
         ORDER BY filing_date, accepted_at, accession_no
        """,
        {
            "ciks": list(ciks) if ciks is not None else None,
            "acc": list(accessions) if accessions is not None else None,
            "doc": with_document,
        },
    )


def land_nport_header(
    db: Database, row: dict, *, ingestion_run_id: Optional[int]
) -> bool:
    """Store one N-PORT header; one already landed is left as it is."""
    import json

    return bool(
        db.execute(
            f"""
            INSERT INTO landing.nport_filing
                ({_NPORT_HEADER_COLUMNS}, ingestion_run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (accession_no) DO NOTHING
            """,
            (
                row["accession_no"],
                row["cik"],
                row["form_type"],
                row["filing_date"],
                row["path"],
                row["accepted_at"],
                row["period_end"],
                row["series_id"],
                row["series_name"],
                json.dumps(row["classes"]),
                ingestion_run_id,
            ),
        )
    )


def land_nport_document(
    db: Database, accession_no: str, *, compressed: bytes, size: int, sha256: str
) -> None:
    db.execute(
        "UPDATE landing.nport_filing SET document_gz = %s, document_bytes = %s, "
        "document_sha256 = %s WHERE accession_no = %s",
        (compressed, size, sha256, accession_no),
    )


def nport_document(db: Database, accession_no: str) -> Optional[bytes]:
    """The landed report of a filing, still compressed."""
    value = db.fetchval(
        "SELECT document_gz FROM landing.nport_filing WHERE accession_no = %s",
        (accession_no,),
    )
    return None if value is None else bytes(value)


def fund_identity_rows(db: Database, security_id: int) -> list[dict]:
    return db.fetchall(
        """
        SELECT security_id, valid_from, valid_to, fund_key, cik, series_id, class_id,
               match_method, source_ref
          FROM core.fund_identity WHERE security_id = %s ORDER BY valid_from
        """,
        (security_id,),
    )


def replace_fund_identity(
    db: Database,
    security_id: int,
    rows: Sequence[dict],
    *,
    ingestion_run_id: Optional[int],
) -> None:
    """Write a security's whole run of links, in the caller's transaction."""
    db.execute("DELETE FROM core.fund_identity WHERE security_id = %s", (security_id,))
    db.executemany(
        """
        INSERT INTO core.fund_identity
            (security_id, valid_from, valid_to, fund_key, cik, series_id, class_id,
             match_method, source_ref, ingestion_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                security_id,
                r["valid_from"],
                r["valid_to"],
                r["fund_key"],
                r["cik"],
                r["series_id"],
                r["class_id"],
                r["match_method"],
                r["source_ref"],
                ingestion_run_id,
            )
            for r in rows
        ],
    )


def holding_candidates(
    db: Database, *, cusips: Sequence[str], isins: Sequence[str]
) -> dict[tuple[str, str], list[dict]]:
    """The securities each identifier could be, by ``(how, identifier)``: ``cusip``
    and ``isin`` against ``core.security``, ``vendor_cusip`` against the CUSIPs
    Sharadar lists for a linked security (former ones included). Each candidate
    carries its first and last trade date."""
    rows = db.fetchall(
        """
        WITH hits AS (
            SELECT 'cusip' AS how, upper(left(btrim(s.cusip), 9)) AS id, s.security_id
              FROM core.security s
             WHERE upper(left(btrim(s.cusip), 9)) = ANY(%(cusips)s::text[])
            UNION
            SELECT 'isin', upper(btrim(s.isin)), s.security_id
              FROM core.security s
             WHERE upper(btrim(s.isin)) = ANY(%(isins)s::text[])
            UNION
            SELECT 'vendor_cusip', upper(left(btrim(c.cusip), 9)), x.security_id
              FROM core.vendor_security v
             CROSS JOIN LATERAL unnest(v.cusips) AS c(cusip)
              JOIN core.security_vendor_xref x
                ON x.vendor = v.vendor AND x.vendor_key = v.vendor_key
             WHERE upper(left(btrim(c.cusip), 9)) = ANY(%(cusips)s::text[])
        )
        SELECT h.how, h.id, h.security_id, p.first_trade_date, p.last_trade_date
          FROM hits h
          LEFT JOIN core.security_price_span p USING (security_id)
         ORDER BY h.how, h.id, h.security_id
        """,
        {"cusips": list(cusips), "isins": list(isins)},
    )
    out: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        out.setdefault((r["how"], r["id"]), []).append(r)
    return out


def loaded_fund_reports(db: Database, accessions: Sequence[str]) -> set[str]:
    return {
        r["accession_no"]
        for r in db.fetchall(
            "SELECT accession_no FROM core.fund_report "
            "WHERE accession_no = ANY(%s::text[])",
            (list(accessions),),
        )
    }


FUND_REPORT_COLUMNS = (
    "accession_no",
    "fund_key",
    "cik",
    "series_id",
    "series_name",
    "report_date",
    "fiscal_year_end",
    "is_amendment",
    "filing_date",
    "accepted_at",
    "total_assets",
    "total_liabilities",
    "net_assets",
    "positions",
)

FUND_HOLDING_COLUMNS = (
    "line_no",
    "security_id",
    "resolution",
    "name",
    "title",
    "lei",
    "cusip",
    "isin",
    "ticker",
    "other_id",
    "balance",
    "units",
    "currency",
    "exchange_rate",
    "value_usd",
    "weight_pct",
    "payoff_profile",
    "asset_category",
    "issuer_category",
    "country",
    "is_restricted",
    "fair_value_level",
    "maturity_date",
    "coupon_kind",
    "coupon_rate",
)


def replace_fund_report(
    db: Database,
    report: dict,
    holdings: Sequence[dict],
    *,
    ingestion_run_id: Optional[int],
) -> None:
    """Write one report and its positions whole, in the caller's transaction."""
    accession = report["accession_no"]
    db.execute("DELETE FROM core.fund_report WHERE accession_no = %s", (accession,))
    db.execute(
        f"INSERT INTO core.fund_report ({', '.join(FUND_REPORT_COLUMNS)}, "
        f"ingestion_run_id) VALUES ({', '.join(['%s'] * len(FUND_REPORT_COLUMNS))}, "
        "%s)",
        [report[c] for c in FUND_REPORT_COLUMNS] + [ingestion_run_id],
    )
    with db.conn.cursor() as cur:
        with cur.copy(
            f"COPY core.fund_holding (accession_no, {', '.join(FUND_HOLDING_COLUMNS)}) "
            "FROM STDIN"
        ) as copy:
            for h in holdings:
                copy.write_row([accession] + [h[c] for c in FUND_HOLDING_COLUMNS])


#: Below this share of agreeing positions an LEI is not linked to a CIK: one filer's
#: slip must not break a link hundreds of positions show, nor make one.
ISSUER_AGREEMENT_MIN = 0.9

#: N-PORT's derivative asset categories. Such a position's identifiers are the
#: contract's: it has no issuer, and shows none.
_DERIVATIVE_CATEGORIES_SQL = "('DCO', 'DCR', 'DE', 'DFE', 'DIR', 'DO')"


def refresh_issuers(db: Database, *, ingestion_run_id: Optional[int]) -> dict:
    """Derive ``core.issuer_identifier`` again and set every position's
    ``issuer_cik`` (ADR 0045 §5), in the caller's transaction.

    A position's issuer is its security's CIK; else the CIK its LEI has on
    positions that resolved; else that of the securities whose CUSIP starts with the
    same six characters. A derivative has none. Returns the links and the positions
    changed.

    An LEI that no resolved position shows takes the CIK its positions get by CUSIP,
    so that a foreign company's shares (an LEI, no CUSIP) and its dollar bonds (both)
    are one issuer. Only a company that still trades counts there: the old bonds of
    one that was bought can carry the buyer's LEI, and would name the buyer's
    positions after it.
    """
    # The rule of mart.v_security_cik, read from core: fafnir_ingest has no grant on
    # a mart view it does not own.
    db.execute(f"""
        CREATE TEMP TABLE _security_cik ON COMMIT DROP AS
        SELECT security_id, coalesce(vendor_cik, master_cik) AS cik, trading
          FROM (SELECT s.security_id, s.is_actively_trading AS trading,
                       {_resolved_cik_sql()}) c
         WHERE coalesce(vendor_cik, master_cik) IS NOT NULL
        """)
    db.execute("ANALYZE _security_cik")
    db.execute("DELETE FROM core.issuer_identifier")
    links = db.execute(
        """
        INSERT INTO core.issuer_identifier
            (scheme, identifier, cik, agreeing, observed, ingestion_run_id)
        SELECT 'cusip6', identifier, min(cik), count(*), count(*), %s
          FROM (
            SELECT upper(left(btrim(s.cusip), 6)) AS identifier, k.cik
              FROM core.security s JOIN _security_cik k USING (security_id)
             WHERE btrim(s.cusip) ~ '^[0-9A-Za-z]{9}$'
               AND btrim(s.cusip) !~ '^0+$'
          ) e
         GROUP BY identifier
        HAVING min(cik) = max(cik)
        """,
        (ingestion_run_id,),
    )
    links += db.execute(
        f"""
        INSERT INTO core.issuer_identifier
            (scheme, identifier, cik, agreeing, observed, ingestion_run_id)
        WITH resolved AS (
            SELECT h.lei, k.cik
              FROM core.fund_holding h JOIN _security_cik k USING (security_id)
             WHERE h.lei IS NOT NULL
        ), by_cusip AS (
            SELECT h.lei, c.cik
              FROM core.fund_holding h
              JOIN core.issuer_identifier c
                ON c.scheme = 'cusip6' AND c.identifier = left(h.cusip, 6)
             WHERE h.lei IS NOT NULL
               AND coalesce(h.asset_category, '') NOT IN {_DERIVATIVE_CATEGORIES_SQL}
               AND c.cik IN (SELECT cik FROM _security_cik WHERE trading)
               AND NOT EXISTS (SELECT 1 FROM resolved r WHERE r.lei = h.lei)
        )
        SELECT 'lei', lei, cik, agreeing, observed, %(run)s
          FROM (
            SELECT lei, cik, count(*) AS agreeing,
                   sum(count(*)) OVER (PARTITION BY lei) AS observed
              FROM (SELECT lei, cik FROM resolved
                    UNION ALL
                    SELECT lei, cik FROM by_cusip) e
             GROUP BY lei, cik
          ) c
         WHERE agreeing >= %(least)s * observed
        """,
        {"run": ingestion_run_id, "least": ISSUER_AGREEMENT_MIN},
    )
    changed = db.execute(f"""
        UPDATE core.fund_holding t
           SET issuer_cik = w.cik, issuer_method = w.method
          FROM (
            SELECT h.accession_no, h.line_no,
                   coalesce(k.cik, l.cik, c.cik) AS cik,
                   CASE WHEN k.cik IS NOT NULL THEN 'security'
                        WHEN l.cik IS NOT NULL THEN 'lei'
                        WHEN c.cik IS NOT NULL THEN 'cusip6' END AS method
              FROM core.fund_holding h
              LEFT JOIN _security_cik k ON k.security_id = h.security_id
              LEFT JOIN core.issuer_identifier l
                ON l.scheme = 'lei' AND l.identifier = h.lei
               AND coalesce(h.asset_category, '') NOT IN
                   {_DERIVATIVE_CATEGORIES_SQL}
              LEFT JOIN core.issuer_identifier c
                ON c.scheme = 'cusip6' AND c.identifier = left(h.cusip, 6)
               AND coalesce(h.asset_category, '') NOT IN
                   {_DERIVATIVE_CATEGORIES_SQL}
          ) w
         WHERE t.accession_no = w.accession_no AND t.line_no = w.line_no
           AND (t.issuer_cik, t.issuer_method) IS DISTINCT FROM (w.cik, w.method)
        """)
    db.execute("DROP TABLE _security_cik")
    return {"issuer_links": links, "positions_changed": changed}


def fund_reports_filed(db: Database, start: date, end: date) -> list[dict]:
    """The loaded reports filed in ``[start, end]``, each with what the trial
    measures (ADR 0045 §7): weights in percent of net assets, long less short."""
    return db.fetchall(
        """
        SELECT r.accession_no, r.fund_key, r.report_date, r.filing_date,
               r.accepted_at, r.is_amendment, r.net_assets, r.positions,
               n.document_bytes, octet_length(n.document_gz) AS stored_bytes,
               h.weight, h.weight_resolved, h.us_equity_weight,
               h.us_equity_resolved, h.unresolved, h.ambiguous,
               h.corporate_weight, h.corporate_issuer_cik, h.corporate_issuer_any
          FROM core.fund_report r
          JOIN landing.nport_filing n USING (accession_no)
         CROSS JOIN LATERAL (
            SELECT coalesce(sum(x.weight_pct), 0) AS weight,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.security_id IS NOT NULL), 0) AS weight_resolved,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.asset_category = 'EC' AND x.country = 'US'), 0)
                       AS us_equity_weight,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.asset_category = 'EC' AND x.country = 'US'
                                 AND x.security_id IS NOT NULL), 0)
                       AS us_equity_resolved,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.issuer_category = 'CORP'), 0)
                       AS corporate_weight,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.issuer_category = 'CORP'
                                 AND x.issuer_cik IS NOT NULL), 0)
                       AS corporate_issuer_cik,
                   coalesce(sum(x.weight_pct)
                       FILTER (WHERE x.issuer_category = 'CORP'
                                 AND x.issuer_key IS NOT NULL), 0)
                       AS corporate_issuer_any,
                   count(*) FILTER (WHERE x.security_id IS NULL) AS unresolved,
                   count(*) FILTER (WHERE x.resolution = 'ambiguous') AS ambiguous
              FROM core.fund_holding x WHERE x.accession_no = r.accession_no
         ) h
         WHERE r.filing_date BETWEEN %s AND %s
         ORDER BY r.fund_key, r.accepted_at
        """,
        (start, end),
    )


def fund_store_size(db: Database) -> dict:
    """Rows and bytes of the holdings tables, indexes included."""
    return db.fetchone("""
        SELECT (SELECT count(*) FROM landing.nport_filing) AS filings_landed,
               (SELECT count(*) FROM landing.nport_filing
                 WHERE document_gz IS NOT NULL) AS documents_landed,
               (SELECT count(*) FROM core.fund_report) AS reports,
               (SELECT count(*) FROM core.fund_holding) AS holdings,
               pg_total_relation_size('landing.nport_filing') AS landing_bytes,
               pg_total_relation_size('core.fund_report')
                 + pg_total_relation_size('core.fund_holding')
                 + pg_total_relation_size('core.issuer_identifier') AS core_bytes
        """)


def fund_report_as_of(
    db: Database,
    security_id: int,
    *,
    report_date: Optional[date] = None,
    known_by: Optional[datetime] = None,
) -> Optional[dict]:
    """A fund's report: the latest ``report_date`` (or the one named), as its last
    filing accepted by ``known_by`` states it (now when None)."""
    return db.fetchone(
        """
        SELECT r.accession_no, r.fund_key, r.series_name, r.report_date,
               r.filing_date, r.accepted_at, r.is_amendment, r.net_assets, r.positions
          FROM core.fund_report r
         WHERE r.fund_key IN (SELECT i.fund_key FROM core.fund_identity i
                               WHERE i.security_id = %(sid)s
                                 AND r.filing_date >= i.valid_from
                                 AND (i.valid_to IS NULL OR r.filing_date <= i.valid_to))
           AND (%(day)s::date IS NULL OR r.report_date = %(day)s::date)
           AND (%(known)s::timestamptz IS NULL
                OR r.accepted_at <= %(known)s::timestamptz)
         ORDER BY r.report_date DESC, r.accepted_at DESC, r.accession_no DESC
         LIMIT 1
        """,
        {"sid": security_id, "day": report_date, "known": known_by},
    )


def fund_holdings_of(
    db: Database, accession_no: str, *, limit: Optional[int] = None
) -> list[dict]:
    """A report's positions, largest weight first."""
    return db.fetchall(
        """
        SELECT h.*, s.primary_symbol AS symbol
          FROM core.fund_holding h
          LEFT JOIN core.security s USING (security_id)
         WHERE h.accession_no = %s
         ORDER BY h.weight_pct DESC NULLS LAST, h.line_no
         LIMIT %s
        """,
        (accession_no, limit),
    )


def fund_issuers_of(
    db: Database, accession_no: str, *, limit: Optional[int] = None
) -> list[dict]:
    """A report's positions added up per issuer (``issuer_key``), largest weight
    first. A position with no issuer (a derivative, cash) is left out."""
    return db.fetchall(
        """
        SELECT h.issuer_key,
               (array_agg(h.name ORDER BY h.weight_pct DESC NULLS LAST))[1] AS name,
               count(*) AS positions,
               count(*) FILTER (WHERE h.asset_category = 'DBT') AS bonds,
               array_agg(DISTINCT s.primary_symbol)
                   FILTER (WHERE s.primary_symbol IS NOT NULL) AS symbols,
               sum(h.value_usd) AS value_usd, sum(h.weight_pct) AS weight_pct
          FROM core.fund_holding h
          LEFT JOIN core.security s USING (security_id)
         WHERE h.accession_no = %s AND h.issuer_key IS NOT NULL
         GROUP BY h.issuer_key
         ORDER BY sum(h.weight_pct) DESC NULLS LAST, h.issuer_key
         LIMIT %s
        """,
        (accession_no, limit),
    )


# ---------------------------------------------------------------------------
# FINRA short interest (0077)
# ---------------------------------------------------------------------------
def short_interest_schedule(db: Database, start: date, end: date) -> dict[date, date]:
    """The settlement dates FINRA collects short interest for in a range, each with
    the day its file is expected (``mart.fn_short_interest_schedule``)."""
    return {
        r["settlement_date"]: r["expected_date"]
        for r in db.fetchall(
            "SELECT * FROM mart.fn_short_interest_schedule(%s, %s)", (start, end)
        )
    }


class ShortInterestVersion(NamedTuple):
    """One version held of a settlement date's file."""

    sha256: str
    last_modified: Optional[datetime]


def short_interest_held(db: Database) -> dict[date, list[ShortInterestVersion]]:
    """Every short interest file held, by settlement date, the version in force
    last."""
    out: dict[date, list[ShortInterestVersion]] = {}
    for r in db.fetchall(
        "SELECT settlement_date, sha256, last_modified "
        "FROM landing.short_interest_file "
        "ORDER BY settlement_date, published_date, file_id"
    ):
        out.setdefault(r["settlement_date"], []).append(
            ShortInterestVersion(r["sha256"], r["last_modified"])
        )
    return out


SHORT_INTEREST_COLUMNS = (
    "line_no",
    "symbol",
    "issue_name",
    "exchange_code",
    "market_class",
    "short_position",
    "previous_short_position",
    "average_daily_volume",
    "days_to_cover",
    "is_split",
    "is_revised",
)


def write_short_interest_file(
    db: Database,
    *,
    settlement_date: date,
    published_date: date,
    published_source: str,
    file_name: str,
    sha256: str,
    nbytes: int,
    content_gz: bytes,
    rows: Sequence[tuple],
    rows_rejected: int,
    columns: Sequence[str],
    last_modified: Optional[datetime],
    ingestion_run_id: Optional[int],
) -> int:
    """Store one short interest file and its rows (tuples in the order of
    ``SHORT_INTEREST_COLUMNS``), whole or not at all; returns its ``file_id``."""
    with db.transaction():
        file_id = int(
            db.fetchval(
                """
                INSERT INTO landing.short_interest_file
                    (settlement_date, published_date, published_source, file_name,
                     sha256, bytes, content, rows, rows_rejected, columns,
                     last_modified, ingestion_run_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING file_id
                """,
                (
                    settlement_date,
                    published_date,
                    published_source,
                    file_name,
                    sha256,
                    nbytes,
                    content_gz,
                    len(rows),
                    rows_rejected,
                    list(columns),
                    last_modified,
                    ingestion_run_id,
                ),
            )
        )
        with db.conn.cursor() as cur:
            with cur.copy(
                "COPY landing.short_interest (file_id, "
                + ", ".join(SHORT_INTEREST_COLUMNS)
                + ") FROM STDIN"
            ) as copy:
                for row in rows:
                    copy.write_row((file_id, *row))
    return file_id


# ---------------------------------------------------------------------------
# Funds the operator loads by hand (ADR 0047, migration 0079)
# ---------------------------------------------------------------------------
#: feed_frozen_note on a fund whose prices come from files (ADR 0020's marker: the
#: freshness check asks nothing of a security no feed serves).
MANUAL_FUND_FREEZE_NOTE = "loaded by hand: fafnir fund prices"


def manual_funds(db: Database) -> list[dict]:
    """The funds loaded by hand, each with its last NAV, its last distribution and
    the newest date of each split."""
    rows = db.fetchall("""
        SELECT f.security_id, s.primary_symbol AS symbol, s.company_name AS name,
               s.currency, s.delisted_date, f.note, f.added_by, f.added_at,
               p.trade_date AS last_nav_date, p.close AS last_nav,
               (SELECT max(a.ex_date) FROM core.corporate_action a
                 WHERE a.security_id = f.security_id
                   AND a.action_type = 'dividend') AS last_distribution
          FROM ref.manual_fund f
          JOIN core.security s USING (security_id)
          LEFT JOIN LATERAL (
                SELECT trade_date, close FROM core.daily_price d
                 WHERE d.security_id = f.security_id
                 ORDER BY trade_date DESC LIMIT 1) p ON true
         ORDER BY s.primary_symbol, f.security_id
        """)
    dates: dict[int, dict] = {}
    newest = db.fetchall(
        "SELECT security_id, dimension, max(as_of_date) AS as_of_date "
        "FROM core.fund_mix GROUP BY 1, 2 ORDER BY 1, 2"
    )
    for m in newest:
        dates.setdefault(int(m["security_id"]), {})[m["dimension"]] = m["as_of_date"]
    for r in rows:
        r["mix"] = dates.get(int(r["security_id"]), {})
    return rows


def is_manual_fund(db: Database, security_id: int) -> bool:
    return bool(
        db.fetchval(
            "SELECT 1 FROM ref.manual_fund WHERE security_id = %s", (security_id,)
        )
    )


def set_manual_fund(
    db: Database, security_id: int, *, note: Optional[str], added_by: str
) -> bool:
    """Put a fund on the list, or change its note. True when it was not there."""
    row = db.fetchone(
        """
        INSERT INTO ref.manual_fund (security_id, note, added_by) VALUES (%s, %s, %s)
        ON CONFLICT (security_id) DO UPDATE
           SET note = COALESCE(EXCLUDED.note, ref.manual_fund.note)
        RETURNING (xmax = 0) AS inserted
        """,
        (security_id, note, added_by),
    )
    return bool(row["inserted"])


def remove_manual_fund(db: Database, security_id: int) -> bool:
    """Take a fund off the list. The security and its history stay."""
    return bool(
        db.execute("DELETE FROM ref.manual_fund WHERE security_id = %s", (security_id,))
    )


def fund_security(db: Database, security_id: int) -> dict:
    """What the hand loads need to know of a security: what it is, who minted it,
    whether a vendor feeds it and whether its feed is frozen."""
    return db.fetchone(
        f"""
        SELECT s.security_id, s.primary_symbol AS symbol, s.company_name AS name,
               s.asset_type, s.is_fund, s.is_etf, s.exchange_code, s.currency,
               s.source, s.cik, s.isin, s.cusip, s.delisted_date, s.feed_frozen_on,
               ({fmp_fed("s.")} OR EXISTS (
                   SELECT 1 FROM core.security_vendor_xref x
                    WHERE x.security_id = s.security_id
                      AND x.is_feed AND x.valid_to IS NULL)) AS vendor_fed
          FROM core.security s
         WHERE s.security_id = %s
        """,
        (security_id,),
    )


def adopt_manual_fund(
    db: Database,
    security_id: int,
    *,
    name: Optional[str],
    cik: Optional[str],
    isin: Optional[str],
    cusip: Optional[str],
) -> None:
    """Describe a security that is already there as the fund the operator loads: a
    fund by type, the name if one is given, and the identifiers it lacks."""
    db.execute(
        """
        UPDATE core.security
           SET asset_type = 'fund', is_fund = TRUE,
               company_name = COALESCE(%s, company_name),
               cik = COALESCE(cik, %s), isin = COALESCE(isin, %s),
               cusip = COALESCE(cusip, %s), updated_at = now()
         WHERE security_id = %s
        """,
        (name, cik, isin, cusip, security_id),
    )


def mark_manual_feed(db: Database, security_id: int) -> None:
    """Record that no feed serves this fund, up to its last bar (ADR 0020). A note
    already there stays: it says why the vendor's feed ended."""
    db.execute(
        """
        UPDATE core.security s
           SET feed_frozen_on = COALESCE(
                   (SELECT max(p.trade_date) FROM core.daily_price p
                     WHERE p.security_id = s.security_id), s.feed_frozen_on,
                   current_date),
               feed_frozen_note = COALESCE(s.feed_frozen_note, %s)
         WHERE s.security_id = %s
        """,
        (MANUAL_FUND_FREEZE_NOTE, security_id),
    )


def last_nav_before(db: Database, security_id: int, day: date) -> Optional[dict]:
    return db.fetchone(
        "SELECT trade_date, close FROM core.daily_price "
        "WHERE security_id = %s AND trade_date < %s ORDER BY trade_date DESC LIMIT 1",
        (security_id, day),
    )


def current_fund_mix(
    db: Database, security_id: int, dimension: str, as_of_date: date
) -> Optional[dict]:
    """The current split of a fund for a dimension and date, with its ``weights``
    ({label: (label_given, weight)}), or None."""
    mix = db.fetchone(
        """
        SELECT fund_mix_id, published_on, source FROM core.fund_mix
         WHERE security_id = %s AND dimension = %s AND as_of_date = %s
         ORDER BY fund_mix_id DESC LIMIT 1
        """,
        (security_id, dimension, as_of_date),
    )
    if mix is not None:
        mix["weights"] = {
            r["label"]: (r["label_given"], r["weight"])
            for r in db.fetchall(
                "SELECT label, label_given, weight FROM core.fund_mix_weight "
                "WHERE fund_mix_id = %s",
                (mix["fund_mix_id"],),
            )
        }
    return mix


def add_fund_mix(
    db: Database,
    security_id: int,
    *,
    dimension: str,
    as_of_date: date,
    published_on: Optional[date],
    source: str,
    source_sha256: str,
    loaded_by: str,
    weights: Mapping[str, tuple[str, Decimal]],
    ingestion_run_id: Optional[int],
) -> int:
    """Store one split. The newest for its fund, dimension and date is current."""
    mix_id = int(
        db.fetchval(
            """
            INSERT INTO core.fund_mix
                (security_id, dimension, as_of_date, published_on, source,
                 source_sha256, loaded_by, ingestion_run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING fund_mix_id
            """,
            (
                security_id,
                dimension,
                as_of_date,
                published_on,
                source,
                source_sha256,
                loaded_by,
                ingestion_run_id,
            ),
        )
    )
    db.executemany(
        "INSERT INTO core.fund_mix_weight (fund_mix_id, label, label_given, weight) "
        "VALUES (%s, %s, %s, %s)",
        [(mix_id, label, given, w) for label, (given, w) in weights.items()],
    )
    return mix_id


def delete_fund_mix(
    db: Database, security_id: int, as_of_date: date, dimension: Optional[str] = None
) -> list[dict]:
    """Delete a fund's splits of a date, every version of them. Returns them."""
    return db.fetchall(
        """
        DELETE FROM core.fund_mix
         WHERE security_id = %s AND as_of_date = %s
           AND (%s::text IS NULL OR dimension = %s)
        RETURNING fund_mix_id, dimension, as_of_date, source
        """,
        (security_id, as_of_date, dimension, dimension),
    )
