"""dorq as a data-quality engine: export, run, ingest (dorq plan §7, DR-0702).

dorq (https://github.com/rtrimble13/dorq) is a Bayesian linter for price series.
Where the SQL checks in :mod:`fafnir.dq.checks` ask "is this move larger than 50%?",
dorq weighs the explanations of each suspicious bar -- a bad print, a scale error,
an unreported split, a feed outage, or a real move -- and reports the probability
that it is a *data error*, with the evidence. See doc/dorq.md.

This module is the whole of the integration's moving parts:

  * **export** -- the bars (``core.daily_price``, raw, ``ORDER BY security_id,
    trade_date``) stream into dorq's stdin straight from ``COPY``; the trading
    calendar, the corporate actions and the security master go beside them as
    small CSV files.
  * **run** -- ``dorq check --format fafnir``: one JSON object per line, already
    shaped as an ``ops.data_quality_flag`` row, with ``check_name`` prefixed
    ``dorq_``. Stale-feed reports on securities that have stopped trading are left
    out, as the SQL ``stale`` check leaves them out.
  * **ingest** -- the rows land in a temporary table and are written with one
    set-based ``INSERT ... SELECT`` carrying **the same two NOT EXISTS guards**
    (open and accepted) as every check in :mod:`fafnir.dq.checks`, so dedupe and
    acceptance behave exactly as they do today.
  * **shadow** -- or, until the shadow period has met the plan's cutover criteria,
    the rows go to ``<dorq_shadow_dir>/<as-of>.jsonl`` and nothing touches the queue.

dorq is deterministic: the same bars, context and config give byte-identical
output whatever the thread count. That is what lets ``dq recheck`` close a dorq
flag by re-running dorq and observing that the flag is no longer emitted
(:func:`fafnir.dq.recheck.recheck_dorq`).
"""

from __future__ import annotations

import csv
import datetime as dt
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from psycopg import sql

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.dq.checks import NAV_LAGGING_ASSET_TYPES, NAV_PRICED_PREDICATE
from fafnir.logging_config import get_logger

logger = get_logger("dq")

#: Every check dorq writes is named ``dorq_<check-name>``, ``-`` as ``_``.
DORQ_PREFIX = "dorq_"

#: Sessions before the previous run's as-of date that a nightly run reports again.
#: dorq judges the newest bars provisionally (a spike has no "after" yet), so the
#: last few sessions of one night are judged again, with more evidence, the next.
SINCE_OVERLAP_SESSIONS = 5

#: dorq's checks whose judgement spans securities: a failed load across a cohort,
#: several series moving by one split ratio, a market-wide day, one load fault
#: across the bars loaded on one day (DQ306), and on the statements, many series
#: revised on one date (DQ951) or missing one quarter (DQ952). A re-run over the few
#: securities with open flags cannot reproduce them, so ``dq recheck`` leaves them
#: alone.
CROSS_SECTIONAL_CHECKS = frozenset(
    {
        "dorq_cohort_gap",
        "dorq_cohort_move",
        "dorq_market_day",
        "dorq_revision_cohort",
        "dorq_period_gap_cohort",
        "dorq_load_cohort",
    }
)

#: DQ306's check: many securities with one pattern in bars loaded on one day, one
#: load fault (dorq 0.19, from the bars' ``loaded_on``; DE-26).
LOAD_COHORT_CHECK = "dorq_load_cohort"

#: DQ951's check: a revision cohort on the statements (dorq 0.13).
REVISION_COHORT_CHECK = "dorq_revision_cohort"

#: DQ952's check: many statements series missing one quarter, a hole in the
#: vendor's data (dorq 0.25).
PERIOD_GAP_COHORT_CHECK = "dorq_period_gap_cohort"

#: dorq's stale-feed check (DQ304): bars that stop before the as-of date by more
#: sessions than the series' density explains. dorq cannot tell a delisting from a
#: feed outage, so every security that has stopped trading is stale to it, every
#: night. fafnir can tell, and :func:`fafnir.dq.checks.check_freshness` judges
#: only securities still actively trading; :func:`drop_not_trading` holds dorq's
#: reports to that same rule.
STALE_FEED_CHECK = "dorq_stale_feed"

#: dorq's cohort-gap check (DQ303): a session that many near-daily series miss at
#: once, read as a failed load. dorq counts a series that stops before the as-of
#: date as missing on the session after its last bar, and its ``--meta`` has no
#: field that says a series ends. :func:`adjust_ended_cohorts` takes out the
#: series fafnir knows have ended.
COHORT_GAP_CHECK = "dorq_cohort_gap"

#: DQ303's thresholds as dorq's defaults set them (``[coverage]``), used when the
#: run's own config cannot be read (:func:`cohort_thresholds`).
COHORT_MIN_SERIES = 3
COHORT_MAX_TAIL = 1e-6

#: A security counts as one of DQ303's expected series on a session when it had a
#: bar on at least this many of the :data:`ENDED_DENSITY_SESSIONS` open sessions
#: ending with its last bar: dorq's ``confident_density`` (0.95), read on the bars.
ENDED_DENSITY_SESSIONS = 20
ENDED_DENSITY_MIN_BARS = 19

#: The reports a backfill pass (:func:`backfill`) leaves out. A cohort of a few new
#: names means nothing, and the nightly window has already judged staleness.
BACKFILL_LEFT_OUT = CROSS_SECTIONAL_CHECKS | {STALE_FEED_CHECK}

# The watermark rows (ops.load_watermark) a run advances: the as-of date it judged
# up to. Separate for the queue and the shadow, so a shadow night does not move the
# window of the run that writes flags.
WATERMARK_SOURCE = "dorq"
WATERMARK_QUEUE = "dq-run"
WATERMARK_SHADOW = "dq-shadow"

#: The market reference dorq judges each move net of (``--market``; DE-25): SPDR's
#: S&P 500 ETF, the most traded US fund, listed since 1993 and never split, so its
#: raw closes are a level series back to the start of the warehouse. Its ex-dates
#: drop it by a quarterly dividend of about 0.3%, inside a day's ordinary move.
DEFAULT_MARKET = "SPY"

#: A fund's family (``peer_group`` in ``--meta``; DE-25) is the sponsor's brand
#: that starts its name (:func:`fund_family`). The brands of more than one word,
#: longest first, so "First Trust" is not "First".
FAMILY_BRANDS = (
    "abrdn",
    "allspring",
    "american century",
    "angel oak",
    "cohen & steers",
    "eaton vance",
    "first trust",
    "flaherty & crumrine",
    "franklin templeton",
    "global x",
    "goldman sachs",
    "john hancock",
    "kayne anderson",
    "leverage shares",
    "liberty all-star",
    "neuberger berman",
    "state street",
    "t. rowe price",
    "tuttle capital",
    "volatility shares",
    "western asset",
)

#: Brands named inside the name rather than at its start: "Financial Select
#: Sector SPDR Fund" is State Street's SPDR family, as "SPDR S&P 500 ETF Trust" is.
FAMILY_INSIDE = ("spdr",)

#: First words that name no sponsor: a name that starts with one has no family.
FAMILY_NOT_A_BRAND = frozenset(
    {
        "the", "a", "us", "u.s.", "usa", "s&p", "msci", "ftse", "dow", "nasdaq",
        "russell", "ultra", "ultrashort", "ultrapro", "daily", "short", "long",
        "inverse", "leveraged", "etf", "etn", "fund", "trust", "series", "index",
        "1x", "2x", "3x", "-1x", "-2x", "-3x", "gold", "silver", "oil", "bitcoin",
        "ether", "ethereum", "crypto", "global", "international", "emerging",
        "high", "low", "total", "core", "select", "first", "new", "american",
    }
)  # fmt: skip

#: A family with fewer members is none: DQ601's sibling evidence needs siblings,
#: and a pair sharing a first word is as often chance as a sponsor.
FAMILY_MIN_MEMBERS = 3


def fund_family(name: Optional[str]) -> Optional[str]:
    """The sponsor's brand a fund's name starts with, lower case: "ProShares
    UltraPro QQQ" is ``proshares``, "First Trust Dow Jones Internet Index Fund"
    ``first trust``, "Technology Select Sector SPDR Fund" ``spdr``, "The Gabelli
    Equity Trust" ``gabelli``. None for a name that starts with no brand
    (:data:`FAMILY_NOT_A_BRAND`).

    A derivation, since no vendor field holds the sponsor: core.security has the
    vendor's name and Sharadar's TICKERS no sponsor column. A family is passed
    only with :data:`FAMILY_MIN_MEMBERS` (:func:`fund_families`)."""
    if not name:
        return None
    text = " ".join(name.lower().replace(",", " ").split())
    if text.startswith("the "):
        text = text[4:]
    for brand in FAMILY_BRANDS:
        if text == brand or text.startswith(brand + " "):
            return brand
    words = text.split(" ")
    for brand in FAMILY_INSIDE:
        if brand in words:
            return brand
    first = words[0]
    if first in FAMILY_NOT_A_BRAND or len(first) < 3 or not first[0].isalpha():
        return None
    return first


def fund_families(rows: Iterable[dict]) -> dict[int, str]:
    """``{security_id: family}`` for the funds of ``rows`` (``security_id``,
    ``name``, ``is_fund_like``) whose family has :data:`FAMILY_MIN_MEMBERS` or more
    members among them."""
    named = {
        int(r["security_id"]): fund_family(r["name"]) for r in rows if r["is_fund_like"]
    }
    size: dict[str, int] = {}
    for fam in named.values():
        if fam:
            size[fam] = size.get(fam, 0) + 1
    return {
        sid: fam
        for sid, fam in named.items()
        if fam and size[fam] >= FAMILY_MIN_MEMBERS
    }


#: How a fund's name states its leverage (``leverage`` in ``--meta``; DE-32,
#: :func:`fund_leverage`). A multiple with its x: "Bull 3X Shares", "-1x Short",
#: "2xLeveraged", "2xMonthly". The sign is one written against the digit: in
#: "Volatility Shares Trust - 2x Ether ETF" the dash is punctuation.
_LEVERAGE_MULTIPLE = re.compile(
    r"(?<![\w.+-])([+-]?)(\d(?:\.\d+)?)\s?[x\u00d7]"
    r"(?=leveraged|lvg|monthly|shrs|m\b|\W|$)",
    re.IGNORECASE,
)
#: One whose x the vendor dropped: "MicroSectors FANG+ 3 Leveraged ETNs".
_LEVERAGE_NO_X = re.compile(
    r"(?<![\w.+-])(-?)(\d(?:\.\d+)?)\s+(?:inverse\s+)?leveraged\b", re.IGNORECASE
)
#: "Short" is a direction, but not in "Short-Term", "Short Duration" or "Short
#: Maturity".
_NOT_A_TERM = r"\b(?![\s-]+(?:term|duration|maturity)\b)"
_LEVERAGE_DOWN = re.compile(rf"\b(?:bear|inverse|short){_NOT_A_TERM}", re.IGNORECASE)
#: ProShares states its multiple in a word, by its own naming.
_LEVERAGE_PROSHARES = re.compile(
    r"\bproshares\b\W+(?:trust\W+(?:ii\W+)?)?"
    rf"(ultrapro short|ultrapro|ultrashort|ultra|short){_NOT_A_TERM}",
    re.IGNORECASE,
)
_PROSHARES_MULTIPLES = {
    "ultrapro": 3.0, "ultra": 2.0,
    "short": -1.0, "ultrashort": -2.0, "ultrapro short": -3.0,
}  # fmt: skip
#: Its two VIX futures funds are the exceptions, since 2018-02-28: Ultra VIX
#: Short-Term Futures (UVXY) is 1.5x and Short VIX Short-Term Futures (SVXY) -0.5x.
_PROSHARES_VIX_MULTIPLES = {"ultra": 1.5, "short": -0.5}
#: Deutsche Bank's and others' notes: "DB Gold Double Long ETN".
_LEVERAGE_DOUBLE = re.compile(r"\bdouble (long|short)\b", re.IGNORECASE)


def fund_leverage(name: Optional[str]) -> Optional[float]:
    """How many times its index a fund moves in a day, as its name states it: 3 for
    "Direxion Daily Semiconductor Bull 3X Shares", -2 for "ProShares UltraShort QQQ",
    None for a name that states none.

    A derivation, since no vendor field holds the multiple. It reads only what the
    name says outright, so an inverse fund that names no multiple ("DB Gold Short
    ETN") has none, and dorq treats it as it did. The name is today's: a fund that
    changed its multiple carries the new one over its whole history."""
    if not name:
        return None
    text = " ".join(name.split())
    word = _LEVERAGE_PROSHARES.search(text)
    if word:
        kind = word[1].lower()
        if re.search(r"\bvix\b", text, re.IGNORECASE):
            return _PROSHARES_VIX_MULTIPLES.get(kind, _PROSHARES_MULTIPLES[kind])
        return _PROSHARES_MULTIPLES[kind]
    stated = _LEVERAGE_MULTIPLE.search(text) or _LEVERAGE_NO_X.search(text)
    if stated:
        size = float(stated[2])
        if not 0 < size <= 5:
            return None
        down = stated[1] == "-" or _LEVERAGE_DOWN.search(text)
        return -size if down else size
    double = _LEVERAGE_DOUBLE.search(text)
    if double:
        return 2.0 if double[1].lower() == "long" else -2.0
    return None


# Columns of the temporary table, in the order the fafnir format names them.
_FLAG_COLUMNS = ("security_id", "table_name", "record_key", "check_name", "severity")


class DorqError(RuntimeError):
    """dorq is missing, or refused to run (a usage, config or input error)."""


@dataclass(frozen=True)
class DorqSettings:
    """How to invoke dorq. Built from ``[dq]`` in fafnirrc by :func:`settings_from`."""

    path: str = "/opt/dorq/bin/dorq"
    config: str = ""
    threads: int = 0
    lookback_sessions: int = 260
    shadow_dir: str = "var/dorq-shadow"
    backfill_max: int = 500
    #: The statements run's config (``[dq] dorq_statements_config``); empty runs it
    #: ``--isolated``. See :mod:`fafnir.dq.dorq_statements`.
    statements_config: str = ""
    #: Where a run keeps its working files (``[dq] dorq_work_dir``); empty is
    #: ``dorq-work`` beside ``shadow_dir``. See :func:`work_root`.
    work_dir: str = ""
    #: Whether the statements nightly reports info too (``[dq]
    #: dorq_statements_info``; DE-15). See :mod:`fafnir.dq.dorq_statements`.
    statements_info: bool = False
    #: Where Sharadar's bulk files are (``[sharadar] bulk_dir``): the statements
    #: run reads the ACTIONS file SF1's share counts were stored by (DE-15).
    sharadar_bulk_dir: str = ""
    #: The ticker whose raw bars go to dorq as ``--market`` (``[dq] dorq_market``,
    #: DE-25); empty sends none. See :func:`write_market`.
    market: str = DEFAULT_MARKET

    def base_args(self, config: Optional[str] = None) -> list[str]:
        """``dorq check`` with ``config`` (the bars run's by default)."""
        config = self.config if config is None else config
        args = [self.path, "check"]
        args += ["--config", config] if config else ["--isolated"]
        if self.threads:
            args += ["--threads", str(self.threads)]
        return args


def settings_from(cfg) -> DorqSettings:
    """The ``[dq]`` keys of a :class:`fafnir.config.FafnirConfig` as settings."""
    return DorqSettings(
        path=cfg.dorq_path,
        config=cfg.dorq_config,
        threads=cfg.dorq_threads,
        lookback_sessions=cfg.dorq_lookback_sessions,
        shadow_dir=cfg.dorq_shadow_dir,
        backfill_max=cfg.dorq_backfill_max,
        statements_config=cfg.dorq_statements_config,
        work_dir=cfg.dorq_work_dir,
        statements_info=cfg.dorq_statements_info,
        sharadar_bulk_dir=cfg.sharadar_bulk_dir,
        market=cfg.dorq_market,
    )


#: The oldest dorq this code runs: 0.13.0, the first release with every check fafnir
#: reads (the statements' DQ901 to DQ951; doc/dorq.md, "Install"). It moves in the
#: pull request that first reads a newer release's output, in lockstep with that
#: release (dorq's CONTRIBUTING.md, "Callers move in lockstep"), and with the
#: version doc/dorq.md's install steps name: test_dorq_version.py holds the three
#: together. :func:`require_supported` refuses an older binary.
DORQ_MIN_VERSION = "0.13.0"

_DORQ_VERSION = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


@dataclass(frozen=True)
class DorqVersion:
    """A dorq version: ``0.14.0``, or a build that is not a release, ``0.15.0-dev``
    (dorq reports ``-dev`` from any build but its tagged release commit)."""

    release: tuple[int, int, int]
    prerelease: str = ""

    @classmethod
    def parse(cls, text: str) -> Optional["DorqVersion"]:
        m = _DORQ_VERSION.match(text.strip())
        if not m:
            return None
        return cls((int(m[1]), int(m[2]), int(m[3])), m[4] or "")

    @property
    def is_release(self) -> bool:
        return not self.prerelease

    def __str__(self) -> str:
        text = ".".join(str(n) for n in self.release)
        return f"{text}-{self.prerelease}" if self.prerelease else text


def supported(version: str) -> tuple[bool, str]:
    """Whether fafnir runs this dorq, and what to say about it: ``(True, "")`` for a
    release at or above :data:`DORQ_MIN_VERSION`; ``(True, warning)`` for a build
    that is not a release, whose own version meets it (``0.15.0-dev`` is main on its
    way to 0.15.0, and fafnir's lockstep change reads what main has); ``(False,
    reason)`` below it, or for a version that does not read as one."""
    parsed = DorqVersion.parse(version)
    minimum = DorqVersion.parse(DORQ_MIN_VERSION)
    assert minimum is not None
    if parsed is None:
        return (
            False,
            f"dorq reports its version as {version!r}, which fafnir cannot read",
        )
    if parsed.release < minimum.release:
        return False, (
            f"dorq {version} is older than the {DORQ_MIN_VERSION} fafnir needs "
            "(doc/dorq.md, Install)"
        )
    if not parsed.is_release:
        return True, (
            f"dorq {version} is a development build, not a release: its flags name a "
            "version no archive has (doc/dorq.md, Install)"
        )
    return True, ""


def require_supported(version: str) -> None:
    """Raise :class:`DorqError` for a dorq fafnir does not run (:func:`supported`);
    log a warning for a development build."""
    ok, message = supported(version)
    if not ok:
        raise DorqError(
            f"{message}. Install {DORQ_MIN_VERSION} or later, or set [dq] dorq_path."
        )
    if message:
        logger.warning("%s", message)


def fafnir_version() -> str:
    """The running fafnir's version, recorded on each shadow night's run: the audit
    pools only nights whose SQL checks it can say were the same (DE-06)."""
    from fafnir import __version__

    return __version__


def dorq_version(settings: DorqSettings) -> str:
    """The version the binary reports, e.g. ``0.6.0``. Raises :class:`DorqError`
    when it is missing or will not run."""
    try:
        done = subprocess.run(
            [settings.path, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DorqError(
            f"dorq not runnable at {settings.path}: {exc}. Install it (doc/dorq.md) "
            "or set [dq] dorq_path / FAFNIR_DORQ_PATH."
        ) from exc
    if done.returncode != 0:
        raise DorqError(f"{settings.path} --version exited {done.returncode}")
    return done.stdout.strip()


# ---------------------------------------------------------------------------
# Working files
# ---------------------------------------------------------------------------
#
# A run writes the files beside its input (the calendar, the actions, the meta,
# the items) and dorq's output to a directory of its own, removed when the run
# ends. That directory is on disk, under work_root(), and not the system temporary
# directory. The units run with PrivateTmp, and where /tmp is a tmpfs a file there
# is memory: on 2026-11-07 the first statements night on the host was OOM-killed
# with dorq's whole output in a tmpfs file and read whole into a list (#219).

#: The prefix of a run's working directory under :func:`work_root`.
WORK_PREFIX = "fafnir-dorq-"

#: A working directory older than this is one a run left when it was killed (the
#: OOM killer, a timeout), and the next run removes it. It is longer than any run
#: takes (fafnir-dq's TimeoutStartSec is 2 h), so it is never a running one's.
WORK_STALE_SECONDS = 6 * 3600


def work_root(settings: DorqSettings) -> Path:
    """Where runs keep their working directories: ``[dq] dorq_work_dir``, or
    ``dorq-work`` beside the shadow directory (``/var/lib/fafnir/dorq-work`` for
    the host's ``/var/lib/fafnir/dorq-shadow``). Beside it and not inside, so that
    nothing reading the shadow directory ever meets a half-written file."""
    if settings.work_dir:
        return Path(settings.work_dir)
    return Path(settings.shadow_dir).parent / "dorq-work"


def prune_work(
    root: Path,
    *,
    older_than: float = WORK_STALE_SECONDS,
    now: Optional[float] = None,
) -> int:
    """Remove the working directories under ``root`` that runs left behind: those
    named :data:`WORK_PREFIX` and older than ``older_than`` seconds. Returns how
    many it removed. A run that ends, failing or not, removes its own; only a
    killed one leaves it."""
    cutoff = (time.time() if now is None else now) - older_than
    removed = 0
    for path in sorted(root.glob(WORK_PREFIX + "*")):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    if removed:
        logger.info("dorq: removed %d working directories left by killed runs", removed)
    return removed


@contextmanager
def work_dir(settings: DorqSettings, prefix: str = WORK_PREFIX) -> Iterator[Path]:
    """A working directory for one run under :func:`work_root`, removed when the
    run ends. Leftovers of killed runs are pruned first (:func:`prune_work`)."""
    root = work_root(settings)
    root.mkdir(parents=True, exist_ok=True)
    prune_work(root)
    with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as tmp:
        yield Path(tmp)


# ---------------------------------------------------------------------------
# The window a run judges
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    """What one run reads and what it reports.

    ``bars_from`` is the first date of bars exported (None: the whole history).
    ``since`` is dorq's ``--since``: violations dated before it are not reported
    (None: everything). ``as_of`` is the market's latest open session, passed as
    dorq's ``--as-of`` so DQ304 (stale feed) judges against the market rather
    than the newest bar in whichever subset was exported.
    """

    as_of: Optional[dt.date]
    bars_from: Optional[dt.date] = None
    since: Optional[dt.date] = None


def market_latest(db: Database, exchange_code: str) -> Optional[dt.date]:
    """The newest date with a bar that is an open session on the venue calendar --
    the same reference date check_freshness uses, for the same reason (a weekend
    NAV must not move the market's latest date)."""
    return db.fetchval(
        """
        SELECT max(p.trade_date)
          FROM core.daily_price p
          JOIN ref.trading_calendar c
            ON c.trade_date = p.trade_date
           AND c.exchange_code = %s AND c.is_open
        """,
        (exchange_code,),
    )


def session_back(
    db: Database, exchange_code: str, from_date: dt.date, sessions: int
) -> Optional[dt.date]:
    """The ``sessions``-th open session counting back from ``from_date`` (itself
    the first), or the calendar's first session when there are fewer."""
    return db.fetchval(
        """
        SELECT min(trade_date) FROM (
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %s AND is_open AND trade_date <= %s
             ORDER BY trade_date DESC
             LIMIT %s) w
        """,
        (exchange_code, from_date, max(1, sessions)),
    )


def read_watermark(db: Database, endpoint: str) -> Optional[dt.date]:
    return db.fetchval(
        """
        SELECT last_loaded_date FROM ops.load_watermark
         WHERE source = %s AND endpoint = %s AND security_id = 0
        """,
        (WATERMARK_SOURCE, endpoint),
    )


def write_watermark(db: Database, endpoint: str, as_of: dt.date) -> None:
    db.execute(
        """
        INSERT INTO ops.load_watermark
            (source, endpoint, security_id, last_loaded_date, last_run_at, updated_at)
        VALUES (%s, %s, 0, %s, now(), now())
        ON CONFLICT (source, endpoint, security_id) DO UPDATE
           SET last_loaded_date = EXCLUDED.last_loaded_date,
               last_run_at = now(), updated_at = now()
        """,
        (WATERMARK_SOURCE, endpoint, as_of),
    )


def night_run(
    db: Database, endpoint: str, as_of: dt.date, *, nightly_only: bool = False
) -> Optional[dict]:
    """The newest successful run of ``endpoint`` for ``as_of``: the one whose shadow
    file stands for that night, since each run for a date replaces the file. None
    when there is none.

    ``nightly_only`` passes over ``--full`` runs. Those carry ``full`` in their
    params; a run from before that key was recorded is told by its window, since
    only a full run reads every bar (``window_from`` null).
    """
    return db.fetchone(
        """
        SELECT ingestion_run_id, started_at, window_from, params,
               params->>'since' AS since
          FROM ops.ingestion_run
         WHERE source = %s AND endpoint = %s AND window_to = %s AND status = 'success'
           AND (NOT %s
                OR NOT COALESCE((params->>'full')::boolean, window_from IS NULL))
         ORDER BY ingestion_run_id DESC
         LIMIT 1
        """,
        (WATERMARK_SOURCE, endpoint, as_of, nightly_only),
    )


def previous_night_start(
    db: Database, endpoint: str, as_of: dt.date
) -> Optional[dt.datetime]:
    """When the newest successful run of ``endpoint`` for a date before ``as_of``
    started: what a run for ``as_of`` -- the night's first, or a re-run of it --
    has had a chance to see. None before the first night."""
    return db.fetchval(
        """
        SELECT started_at FROM ops.ingestion_run
         WHERE source = %s AND endpoint = %s AND window_to < %s AND status = 'success'
         ORDER BY window_to DESC, ingestion_run_id DESC
         LIMIT 1
        """,
        (WATERMARK_SOURCE, endpoint, as_of),
    )


def nightly_window(
    db: Database,
    exchange_code: str,
    lookback_sessions: int,
    endpoint: str,
) -> Window:
    """The incremental window: ``lookback_sessions`` of bars, reporting from
    :data:`SINCE_OVERLAP_SESSIONS` before the previous run's as-of date.

    The first run has no previous as-of and reports the whole lookback -- which is
    what the SQL checks do on their first night too.

    A second run for a date already judged reports over the same span as that
    night's run did, not from five sessions before the night itself: its shadow
    file replaces the first's, so it has to be the same night's judgement. On
    unchanged data it is byte for byte the same file; after a repair, a fair
    re-judgement of the same span.
    """
    as_of = market_latest(db, exchange_code)
    if as_of is None:
        return Window(as_of=None)
    bars_from = session_back(db, exchange_code, as_of, lookback_sessions)
    previous = read_watermark(db, endpoint)
    if previous == as_of:
        first = night_run(db, endpoint, as_of, nightly_only=True)
        if first is not None:
            since = dt.date.fromisoformat(first["since"]) if first["since"] else None
            return Window(as_of=as_of, bars_from=bars_from, since=since)
    since = None
    if previous is not None:
        since = session_back(db, exchange_code, previous, SINCE_OVERLAP_SESSIONS + 1)
        if bars_from is not None and since is not None and since < bars_from:
            since = bars_from
    return Window(as_of=as_of, bars_from=bars_from, since=since)


def full_window(db: Database, exchange_code: str) -> Window:
    """Every bar of every security, every violation reported."""
    return Window(as_of=market_latest(db, exchange_code))


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence]) -> int:
    count = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if v is None else v for v in row])
            count += 1
    return count


def _scope(security_ids: Optional[Sequence[int]], alias: str) -> tuple[str, list]:
    if security_ids is None:
        return "", []
    return f" AND {alias}.security_id = ANY(%s)", [list(security_ids)]


def write_actions(
    db: Database, path: Path, security_ids: Optional[Sequence[int]] = None
) -> int:
    """``core.corporate_action``'s splits and dividends as stored, in the shape of
    dorq's ``--actions`` file: the bars run's and the statements run's alike."""
    where, params = _scope(security_ids, "a")
    actions = db.fetchall(
        f"""
        SELECT a.security_id, a.ex_date, a.action_type, a.split_numerator,
               a.split_denominator, a.dividend_amount
          FROM core.corporate_action a
         WHERE a.action_type IN ('split', 'dividend'){where}
         ORDER BY a.security_id, a.ex_date, a.action_type
        """,
        params,
    )
    return write_csv(
        path,
        (
            "security_id",
            "ex_date",
            "action_type",
            "split_numerator",
            "split_denominator",
            "dividend_amount",
        ),
        (
            (
                r["security_id"],
                r["ex_date"],
                r["action_type"],
                r["split_numerator"],
                r["split_denominator"],
                r["dividend_amount"],
            )
            for r in actions
        ),
    )


def export_context(
    db: Database,
    workdir: Path,
    exchange_code: str,
    security_ids: Optional[Sequence[int]] = None,
    market: str = DEFAULT_MARKET,
) -> dict[str, Path]:
    """Write the calendar, corporate actions, security metadata and market
    reference dorq reads.

    The calendar is ``ref.trading_calendar`` for the venue -- the same sessions
    `gap` judges against. Actions are ``core.corporate_action`` as stored: dorq
    expects raw bars with the splits on file beside them, which is what lets it
    tell a split that is right from one that is misdated, inverted or applied
    twice (DQ701-DQ704). The metadata carries ``nav_priced`` by the loader's own
    rule (:data:`fafnir.dq.checks.NAV_PRICED_PREDICATE`), which dorq's profiles
    match on, a fund's family as ``peer_group`` (:func:`fund_families`) and its
    ``leverage`` (:func:`fund_leverage`), which dorq reads from 0.29.0. The
    market is ``market``'s raw bars (:func:`write_market`), under ``"market"`` when a
    security holds the ticker; ``""`` writes none.
    """
    paths = {
        "calendar": workdir / "calendar.csv",
        "actions": workdir / "actions.csv",
        "meta": workdir / "meta.csv",
    }
    cal = db.fetchall(
        """
        SELECT exchange_code, trade_date, is_open FROM ref.trading_calendar
         WHERE exchange_code = %s ORDER BY trade_date
        """,
        (exchange_code,),
    )
    write_csv(
        paths["calendar"],
        ("exchange_code", "trade_date", "is_open"),
        ((r["exchange_code"], r["trade_date"], r["is_open"]) for r in cal),
    )

    write_actions(db, paths["actions"], security_ids)

    # Families over the whole security master, so a pass over a few securities
    # names the same family a night over every one does.
    named = db.fetchall("""
            SELECT s.security_id,
                   COALESCE(s.company_name, v.name) AS name,
                   (s.asset_type IN ('etf', 'fund') OR s.is_etf OR s.is_fund)
                       AS is_fund_like
              FROM core.security s
              LEFT JOIN LATERAL (
                  SELECT vs.name FROM core.security_vendor_xref x
                    JOIN core.vendor_security vs
                      ON vs.vendor = x.vendor AND vs.vendor_key = x.vendor_key
                   WHERE x.security_id = s.security_id AND vs.name IS NOT NULL
                   ORDER BY x.valid_to IS NULL DESC, x.valid_from DESC,
                            vs.vendor_table
                   LIMIT 1
              ) v ON TRUE
            """)
    families = fund_families(named)
    leverage = {
        int(r["security_id"]): fund_leverage(r["name"])
        for r in named
        if r["is_fund_like"]
    }
    where, params = _scope(security_ids, "s")
    meta = db.fetchall(
        f"""
        SELECT s.security_id, s.asset_type, s.exchange_code,
               {NAV_PRICED_PREDICATE} AS nav_priced
          FROM core.security s
         WHERE TRUE{where}
         ORDER BY s.security_id
        """,
        [list(NAV_LAGGING_ASSET_TYPES), *params],
    )
    write_csv(
        paths["meta"],
        META_COLUMNS,
        (
            (
                r["security_id"],
                r["asset_type"],
                "true" if r["nav_priced"] else "false",
                r["exchange_code"],
                families.get(int(r["security_id"])),
                _multiple(leverage.get(int(r["security_id"]))),
            )
            for r in meta
        ),
    )
    if market:
        market_id = repo.resolve_security_id(db, market)
        if market_id is None:
            logger.warning(
                "dorq: no security holds the market ticker %s ([dq] dorq_market); "
                "the run judges moves without the market",
                market,
            )
        elif write_market(db, workdir / "market.csv", market_id):
            paths["market"] = workdir / "market.csv"
    return paths


#: The ``--meta`` columns of a bars run, in dorq's names (doc/dorq.md, Export).
#: ``tick_size`` is not among them: fafnir holds no tick, and dorq's own, from the
#: date and price (Rule 612's grid), is the one a tick column would repeat.
#: An older dorq than 0.29.0 passes over ``leverage``, as over any column it does not
#: know, so the file is one for every version.
META_COLUMNS = (
    "security_id",
    "asset_type",
    "nav_priced",
    "exchange",
    "peer_group",
    "leverage",
)


def _multiple(leverage: Optional[float]) -> Optional[str]:
    return None if leverage is None else f"{leverage:g}"


def write_market(db: Database, path: Path, security_id: int) -> int:
    """The market reference's raw bars, all of them, in the shape of the bars
    input: what ``--market`` reads (DE-25). Returns the rows written."""
    rows = db.fetchall(
        """
        SELECT security_id, trade_date, open, high, low, close, volume
          FROM core.daily_price WHERE security_id = %s ORDER BY trade_date
        """,
        (security_id,),
    )
    return write_csv(
        path,
        ("security_id", "trade_date", "open", "high", "low", "close", "volume"),
        (
            (
                r["security_id"],
                r["trade_date"],
                r["open"],
                r["high"],
                r["low"],
                r["close"],
                r["volume"],
            )
            for r in rows
        ),
    )


def bars_copy_statement(
    bars_from: Optional[dt.date],
    security_ids: Optional[Sequence[int]],
    *,
    provenance: bool = False,
) -> sql.Composed:
    """``COPY (SELECT ... FROM core.daily_price ...) TO STDOUT`` for one run.

    Ordered by security and date: dorq checks a large input as it streams, which
    needs every row of a series together. COPY takes no bind parameters, so the
    values are composed as literals.

    With ``provenance`` (a dorq that reads them, :func:`reads_provenance`), each bar
    also carries its ``source`` and ``loaded_on``, the UTC date of its
    ``loaded_at`` (DE-26): dorq weighs a level shift where the vendor changes, and
    groups the bars loaded on one day into one load (DQ205, DQ306). UTC, not the
    exchange's day: the nightly load starts at 23:15 New York time, so its rows
    can straddle New York's midnight, and never UTC's.
    """
    clauses = [sql.SQL("TRUE")]
    if bars_from is not None:
        clauses.append(sql.SQL("trade_date >= {}").format(sql.Literal(bars_from)))
    if security_ids is not None:
        clauses.append(
            sql.SQL("security_id = ANY({}::bigint[])").format(
                sql.Literal(list(security_ids))
            )
        )
    columns = "security_id, trade_date, open, high, low, close, volume"
    if provenance:
        columns += PROVENANCE_COLUMNS
    return sql.SQL(
        "COPY (SELECT " + columns + " FROM core.daily_price WHERE {}"
        " ORDER BY security_id, trade_date) TO STDOUT (FORMAT csv, HEADER)"
    ).format(sql.SQL(" AND ").join(clauses))


#: The bars' provenance columns, as dorq 0.19 reads them (DE-22): who supplied the
#: bar, and the day it was written (:func:`bars_copy_statement`).
PROVENANCE_COLUMNS = ", source, (loaded_at AT TIME ZONE 'UTC')::date AS loaded_on"

#: The first dorq that reads a bar's ``source`` and ``loaded_on`` (DE-22). An
#: older one is sent the bars without them: its output stays as it was.
DORQ_PROVENANCE_VERSION = "0.19.0"


def reads_provenance(version: str) -> bool:
    """Whether this dorq reads the bars' provenance columns: a release, or a build
    on its way to one, at or above :data:`DORQ_PROVENANCE_VERSION`."""
    parsed = DorqVersion.parse(version)
    first = DorqVersion.parse(DORQ_PROVENANCE_VERSION)
    assert first is not None
    return parsed is not None and parsed.release >= first.release


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    """What one dorq run produced.

    ``records`` are dorq's reports less those fafnir leaves out, which ``dropped``
    counts per check. ``config_hash`` is the hash dorq stamped on its reports
    (None when it reported nothing): it covers the config file, the command-line
    options and the calendar's content, so ``dorq config show`` cannot give it.
    """

    version: str
    window: Window
    records: list[dict] = field(default_factory=list)
    bytes_sent: int = 0
    config_hash: Optional[str] = None
    dropped: dict[str, int] = field(default_factory=dict)

    def by_check(self) -> dict[str, int]:
        return count_by_check(self.records)


def count_by_check(records: Iterable[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in records:
        out[r["check_name"]] = out.get(r["check_name"], 0) + 1
    return dict(sorted(out.items()))


def run_dorq(
    db: Database,
    settings: DorqSettings,
    exchange_code: str,
    window: Window,
    *,
    security_ids: Optional[Sequence[int]] = None,
) -> RunResult:
    """Export, run dorq, and parse its output, less the stale-feed reports on
    securities not actively trading (:func:`drop_not_trading`), and with the
    universe's cohort gaps judged without the series that end
    (:func:`adjust_ended_cohorts`). Writes nothing to the warehouse.

    The bars go from ``COPY`` straight into dorq's stdin, so the 150M-row history
    never lands on disk. dorq's stdout goes to a file in the run's working
    directory (:func:`work_dir`) rather than a pipe -- reading a pipe while writing
    another invites a deadlock -- and is parsed once dorq has exited. A bars
    night's reports are few, so they are parsed into a list.

    The filter is applied here rather than by each caller, so the nightly run,
    ``--full`` and ``dq recheck`` all see the same reports.
    """
    version = dorq_version(settings)
    require_supported(version)
    with work_dir(settings) as workdir:
        paths = export_context(
            db, workdir, exchange_code, security_ids, market=settings.market
        )
        args = settings.base_args() + [
            "-",
            "--format",
            "fafnir",
            "--exit-zero",
            "--calendar-file",
            str(paths["calendar"]),
            "--calendar-exchange",
            exchange_code,
            "--actions",
            str(paths["actions"]),
            "--meta",
            str(paths["meta"]),
        ]
        if "market" in paths:
            args += ["--market", str(paths["market"])]
        if window.as_of is not None:
            args += ["--as-of", window.as_of.isoformat()]
        if window.since is not None:
            args += ["--since", window.since.isoformat()]
        records, sent = invoke(
            db,
            args,
            bars_copy_statement(
                window.bars_from, security_ids, provenance=reads_provenance(version)
            ),
            workdir,
            version,
        )
    logger.info(
        "dorq %s: %d violations from %.1f MB of bars", version, len(records), sent / 1e6
    )
    # Read before the filter: the hash is dorq's, whatever fafnir then leaves out.
    config_hash = config_hash_of(records)
    records, dropped = drop_not_trading(db, records)
    if security_ids is None:
        # A subset's cohort is not judged (CROSS_SECTIONAL_CHECKS); the universe's is.
        records, cohorts_left_out = adjust_ended_cohorts(
            db, settings, exchange_code, records
        )
        dropped = {**dropped, **cohorts_left_out}
    return RunResult(
        version=version,
        window=window,
        records=records,
        bytes_sent=sent,
        config_hash=config_hash,
        dropped=dropped,
    )


@dataclass(frozen=True)
class Invocation:
    """One finished dorq process: where its output is, and what the run cost.

    ``max_rss_kb`` is dorq's peak resident memory, from the kernel's accounting
    of the child (``wait4``), or None where the platform does not give it.
    """

    out_path: Path
    bytes_sent: int
    bytes_out: int
    max_rss_kb: Optional[int] = None
    #: What the run was sent beside its rows, for its ``params``: the statements
    #: run's ``split_basis`` (:func:`fafnir.dq.dorq_statements.share_basis`).
    sent: dict = field(default_factory=dict)

    def usage(self) -> dict:
        """The figures a run records in its ``ops.ingestion_run.params``: the bytes
        sent to dorq and read back, and the peak memory of dorq and of this
        process, in MB. This process's figure is its peak so far, the export and
        anything run before it included."""
        return {
            "bytes": self.bytes_sent,
            "bytes_out": self.bytes_out,
            "dorq_max_rss_mb": (
                round(self.max_rss_kb / 1024, 1)
                if self.max_rss_kb is not None
                else None
            ),
            "fafnir_max_rss_mb": self_max_rss_mb(),
        }


def run_to_file(
    db: Database,
    args: Sequence[str],
    copy_statement: sql.Composed,
    workdir: Path,
    version: str,
) -> Invocation:
    """Run ``args`` with ``copy_statement``'s rows on its stdin, its output to
    ``out.jsonl`` in ``workdir``. Raises :class:`DorqError` when dorq exits
    non-zero (or is killed), with the tail of its message.

    dorq's stdout goes to a file rather than a pipe -- reading a pipe while writing
    another invites a deadlock. The file is left for the caller to read, a row at a
    time if need be (:func:`read_records`): nothing here holds it in memory.
    """
    out_path = workdir / "out.jsonl"
    err_path = workdir / "err.txt"
    logger.info("dorq: %s", " ".join(args))
    with out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.Popen(
            list(args), stdin=subprocess.PIPE, stdout=out, stderr=err
        )
        sent = stream_copy(db, proc, copy_statement)
        status, max_rss_kb = _wait(proc)
    if status != 0:
        tail = _tail(err_path).strip()
        raise DorqError(f"dorq {version} exited {status}: {tail or 'no message'}")
    return Invocation(
        out_path=out_path,
        bytes_sent=sent,
        bytes_out=out_path.stat().st_size,
        max_rss_kb=max_rss_kb,
    )


def read_records(path: Path) -> Iterator[dict]:
    """dorq's rows from its output file, one at a time: the file is never read
    whole, so a large night costs one row of memory, not the night."""
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def invoke(
    db: Database,
    args: Sequence[str],
    copy_statement: sql.Composed,
    workdir: Path,
    version: str,
) -> tuple[list[dict], int]:
    """:func:`run_to_file`, then its rows as a list, and the bytes sent. For a run
    whose reports are few (a bars night, a recheck); the statements night streams
    them instead (:func:`fafnir.dq.dorq_statements.run`)."""
    done = run_to_file(db, args, copy_statement, workdir, version)
    return list(read_records(done.out_path)), done.bytes_sent


def _wait(proc: subprocess.Popen) -> tuple[int, Optional[int]]:
    """Wait for dorq; return its exit status (negative for a signal, as
    ``Popen.returncode`` is) and its peak resident memory in KiB, or None where the
    platform does not give it."""
    try:
        _, wstatus, usage = os.wait4(proc.pid, 0)
    except (AttributeError, ChildProcessError):
        return proc.wait(), None
    proc.returncode = os.waitstatus_to_exitcode(wstatus)
    rss = int(usage.ru_maxrss)
    # Linux counts ru_maxrss in KiB, macOS in bytes.
    return proc.returncode, rss // 1024 if sys.platform == "darwin" else rss


def self_max_rss_mb() -> Optional[float]:
    """This process's peak resident memory so far, in MB (None where the platform
    has no ``resource`` module)."""
    try:
        import resource
    except ImportError:  # pragma: no cover - not on POSIX
        return None
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    kib = rss // 1024 if sys.platform == "darwin" else rss
    return round(kib / 1024, 1)


def _tail(path: Path, limit: int = 2000) -> str:
    """The last ``limit`` characters of a text file, read from its end."""
    with Path(path).open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 4 * limit))
        return fh.read().decode("utf-8", errors="replace")[-limit:]


class Tally:
    """dorq's rows counted as they pass through: per check, in all, and the config
    hash stamped on the first. Lets a run that streams its rows (to the shadow file
    or the queue) report what it saw without holding them."""

    def __init__(self, records: Iterable[dict]):
        self._records = records
        self.count = 0
        self.config_hash: Optional[str] = None
        self._by_check: dict[str, int] = {}

    def __iter__(self) -> Iterator[dict]:
        for r in self._records:
            if self.count == 0:
                self.config_hash = config_hash_of([r])
            self.count += 1
            self._by_check[r["check_name"]] = self._by_check.get(r["check_name"], 0) + 1
            yield r

    def by_check(self) -> dict[str, int]:
        return dict(sorted(self._by_check.items()))


def config_hash_of(records: Sequence[dict]) -> Optional[str]:
    """The hash dorq stamped on its reports (None when it reported nothing)."""
    if not records:
        return None
    return ((records[0].get("detail") or {}).get("dorq") or {}).get("config_hash")


def drop_not_trading(
    db: Database, records: Sequence[dict]
) -> tuple[list[dict], dict[str, int]]:
    """Leave out the :data:`STALE_FEED_CHECK` reports on securities not actively
    trading; return the rows kept and the count left out per check.

    The rule is the SQL ``stale`` check's own (``WHERE s.is_actively_trading AND
    s.feed_frozen_on IS NULL``: trading, and fed by someone -- ADR 0020), read when
    the run is made. Nothing else is touched: a delisted security's bars
    still go to dorq, and its history is judged for bad prints, splits and the
    rest as before, so the judgement carries no survivorship bias. A row with no
    security (a cross-sectional report) is kept.
    """

    def stale_feed(r: dict) -> bool:
        return r["check_name"] == STALE_FEED_CHECK and r.get("security_id") is not None

    ids = sorted({int(r["security_id"]) for r in records if stale_feed(r)})
    if not ids:
        return list(records), {}
    inactive = {
        int(r["security_id"])
        for r in db.fetchall(
            """
            SELECT security_id FROM core.security
             WHERE security_id = ANY(%s)
               AND (NOT is_actively_trading OR feed_frozen_on IS NOT NULL)
            """,
            (ids,),
        )
    }
    kept = [
        r for r in records if not (stale_feed(r) and int(r["security_id"]) in inactive)
    ]
    left_out = len(records) - len(kept)
    if not left_out:
        return kept, {}
    logger.info(
        "dorq: left out %d stale-feed reports on securities not actively trading "
        "or not fed",
        left_out,
    )
    return kept, {STALE_FEED_CHECK: left_out}


def cohort_thresholds(settings: DorqSettings) -> tuple[int, float]:
    """DQ303's ``cohort_min_series`` and ``cohort_max_tail`` in the bars run's
    config, from ``dorq config show``; dorq's defaults when it cannot say."""
    import tomllib

    args = [settings.path, "config", "show"]
    args += ["--config", settings.config] if settings.config else ["--isolated"]
    try:
        done = subprocess.run(
            args, capture_output=True, text=True, timeout=30, check=False
        )
        if done.returncode != 0:
            raise subprocess.SubprocessError(
                f"exit {done.returncode}: {done.stderr.strip()[:200]}"
            )
        coverage = tomllib.loads(done.stdout).get("coverage") or {}
        if not isinstance(coverage, dict):
            raise TypeError(f"[coverage] is {type(coverage).__name__}")
        return (
            int(coverage.get("cohort_min_series", COHORT_MIN_SERIES)),
            float(coverage.get("cohort_max_tail", COHORT_MAX_TAIL)),
        )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.warning("dorq: config show failed (%s); DQ303's defaults used", exc)
        return COHORT_MIN_SERIES, COHORT_MAX_TAIL


def poisson_tail(k: int, lam: float) -> float:
    """P(X >= k) for X ~ Poisson(lam): DQ303's test of a session's missing count."""
    if k <= 0:
        return 1.0
    if lam <= 0:
        return 0.0
    if k <= lam:
        # The upper tail holds at least the median: far above any cohort threshold.
        lower, term = 0.0, math.exp(-lam)
        for i in range(k):
            lower += term
            term *= lam / (i + 1)
        return max(0.0, 1.0 - lower)
    # Above the mean the terms fall from the first: sum them in log space.
    log_term = -lam + k * math.log(lam) - math.lgamma(k + 1)
    total, i = 0.0, k
    while True:
        term = math.exp(log_term)
        total += term
        i += 1
        log_term += math.log(lam / i)
        if term < total * 1e-16 or i > k + 100_000:
            return min(1.0, total)


def ended_on(db: Database, exchange_code: str, day: dt.date) -> int:
    """The near-daily securities that end on the session before ``day``: fafnir knows
    their series stop there, and dorq counts each as missing on ``day``.

    *Ended* is :func:`drop_not_trading`'s rule -- not actively trading, or nothing
    feeds it (``feed_frozen_on``, ADR 0020) -- with the last bar on the open session
    before ``day`` and none after. *Near-daily* is a bar on at least
    :data:`ENDED_DENSITY_MIN_BARS` of the :data:`ENDED_DENSITY_SESSIONS` sessions
    ending there, as DQ303 counts only the series it expected that day.
    """
    return int(
        db.fetchval(
            """
            WITH sessions AS (
                SELECT trade_date FROM ref.trading_calendar
                 WHERE exchange_code = %(exchange)s AND is_open
                   AND trade_date < %(day)s
                 ORDER BY trade_date DESC
                 LIMIT %(sessions)s
            ), recent AS (
                SELECT p.security_id, max(p.trade_date) AS last_bar,
                       count(*) FILTER (
                           WHERE p.trade_date IN (SELECT trade_date FROM sessions)
                       ) AS bars
                  FROM core.daily_price p
                 WHERE p.trade_date >= (SELECT min(trade_date) FROM sessions)
                 GROUP BY p.security_id
            )
            SELECT count(*)
              FROM recent r
              JOIN core.security s ON s.security_id = r.security_id
             WHERE r.last_bar = (SELECT max(trade_date) FROM sessions)
               AND r.bars >= %(min_bars)s
               AND (NOT s.is_actively_trading OR s.feed_frozen_on IS NOT NULL)
            """,
            {
                "exchange": exchange_code,
                "day": day,
                "sessions": ENDED_DENSITY_SESSIONS,
                "min_bars": ENDED_DENSITY_MIN_BARS,
            },
        )
        or 0
    )


def fed_missing_on(db: Database, exchange_code: str, day: dt.date) -> list[int]:
    """fafnir's estimate of a cohort gap's members once the ended series are out:
    the near-daily securities (as :func:`ended_on` reads it) with no bar on ``day``
    and either a bar on the session before it or one after it, that have not
    ended. DQ303 names no members, and its downgrade of each one's stale tail to
    info hides them: on 2026-11-09, 37 thinly traded SFP ETFs that
    Sharadar stopped sending after 11-06 had no DQ304 at warn and above."""
    rows = db.fetchall(
        """
        WITH sessions AS (
            SELECT trade_date FROM ref.trading_calendar
             WHERE exchange_code = %(exchange)s AND is_open
               AND trade_date < %(day)s
             ORDER BY trade_date DESC
             LIMIT %(sessions)s
        ), recent AS (
            SELECT p.security_id, max(p.trade_date) AS last_bar,
                   count(*) FILTER (
                       WHERE p.trade_date IN (SELECT trade_date FROM sessions)
                   ) AS bars,
                   bool_or(p.trade_date = %(day)s) AS on_day
              FROM core.daily_price p
             WHERE p.trade_date >= (SELECT min(trade_date) FROM sessions)
             GROUP BY p.security_id
        )
        SELECT r.security_id
          FROM recent r
          JOIN core.security s ON s.security_id = r.security_id
         WHERE r.bars >= %(min_bars)s AND NOT r.on_day
           -- A series that stopped is counted once, on the session after its last
           -- bar: one that stopped earlier was missing a session before this one.
           AND (r.last_bar = (SELECT max(trade_date) FROM sessions)
                OR r.last_bar > %(day)s)
           AND NOT (r.last_bar = (SELECT max(trade_date) FROM sessions)
                    AND (NOT s.is_actively_trading
                         OR s.feed_frozen_on IS NOT NULL))
         ORDER BY r.security_id
        """,
        {
            "exchange": exchange_code,
            "day": day,
            "sessions": ENDED_DENSITY_SESSIONS,
            "min_bars": ENDED_DENSITY_MIN_BARS,
        },
    )
    return [int(r["security_id"]) for r in rows]


def adjust_ended_cohorts(
    db: Database,
    settings: DorqSettings,
    exchange_code: str,
    records: Sequence[dict],
) -> tuple[list[dict], dict[str, int]]:
    """Judge each :data:`COHORT_GAP_CHECK` report again without the series that end
    the session before its date (:func:`ended_on`); return the rows kept and the
    count left out per check.

    dorq counts a series that stops before the as-of date as missing on the session
    after its last bar, and fafnir cannot tell it which series end. On 2026-11-10
    3,946 funds nothing feeds were frozen at their 11-06 bar (ADR 0020), and every
    night with 11-09 in its window DQ303 reported "4,008 of 15,837 series ... have
    none on this one ... a failed load". 3,944 of them were the frozen funds; with
    the 3,954 ended series out, 54 of 11,883 remain against about 24.1 expected,
    still a cohort (tail 1.1e-7). The 11-02 cohort (66 of 15,838) had 11 delisted
    series in it, and without them is not one (55 against 32.0, tail 1.4e-4).

    The ended series come out of the session's expected count and its missing
    count, and its expected misses shrink in proportion (dorq's per-series
    miss rate, read off its own figures). The Poisson test is DQ303's own, at the
    run's thresholds (:func:`cohort_thresholds`). A cohort that no longer passes is
    left out. One that still passes is kept with its figures and message restated
    on the fed series, and dorq's own figures under ``detail.fafnir``.

    A kept cohort also names its members, fafnir's estimate
    (:func:`fed_missing_on`), as ``detail.detail.members``: DQ303 names none, and it
    downgrades each member's stale tail to info, below what the run reports. That is
    what the frozen funds' cohort cost beyond a false error: on 11-09 it hid the
    stale feeds of 37 SFP ETFs Sharadar stopped sending after 11-06, which the SQL
    ``stale`` check flagged on 11-11. Those ETFs are a cohort on their own, so dorq
    would downgrade their DQ304s even without the funds; restated, the cohort says
    so at error and names them.

    The ended series' bars still go to dorq, so their history is judged for bad
    prints and the rest. Not undone: the downgrade itself. The stale tails dorq
    reports at info are not in the run's output to restore, so a cohort that is
    left out leaves its members' stale feeds unreported by dorq.
    """
    cohorts = [
        i
        for i, r in enumerate(records)
        if r["check_name"] == COHORT_GAP_CHECK and r.get("security_id") is None
    ]
    if not cohorts:
        return list(records), {}
    min_series, max_tail = cohort_thresholds(settings)
    out = list(records)
    left_out: set[int] = set()
    for i in cohorts:
        record = out[i]
        day = report_date(record)
        detail = record.get("detail") or {}
        inner = detail.get("detail") if isinstance(detail.get("detail"), dict) else {}
        try:
            expected = int(inner["series_expected"])
            missing = int(inner["series_missing"])
            explained = float(inner["expected_missing"])
        except (KeyError, TypeError, ValueError):
            continue
        if day is None or expected <= 0:
            continue
        ended = min(ended_on(db, exchange_code, day), missing)
        if not ended:
            continue
        fed_expected = expected - ended
        fed_missing = missing - ended
        fed_explained = explained * fed_expected / expected
        tail = poisson_tail(fed_missing, fed_explained)
        if fed_missing < min_series or tail > max_tail:
            left_out.add(i)
            logger.info(
                "dorq: left out the cohort gap of %s: %d of its %d missing series "
                "end the session before (not fed, or not trading)",
                day,
                ended,
                missing,
            )
            continue
        members = fed_missing_on(db, exchange_code, day)
        new_detail = dict(detail)
        new_detail["detail"] = {
            **inner,
            "series_expected": fed_expected,
            "series_missing": fed_missing,
            "expected_missing": fed_explained,
            "tail_probability": tail,
            # As dorq writes a cohort's members (a scalar: dq compare and the
            # queue read it so), unless dorq named them itself.
            **(
                {"members": ",".join(str(m) for m in members)}
                if members and "members" not in inner
                else {}
            ),
        }
        new_detail["fafnir"] = {
            "series_ended": ended,
            "members_estimated": bool(members) and "members" not in inner,
            "dorq": {
                k: inner.get(k)
                for k in (
                    "series_expected",
                    "series_missing",
                    "expected_missing",
                    "tail_probability",
                )
            },
            "message": detail.get("message"),
        }
        if "p_error" in detail:
            new_detail["p_error"] = 1.0 - tail
        new_detail["message"] = (
            f"{fed_missing:,} of {fed_expected:,} series that have a bar on nearly "
            "every session have none on this one, where healthy feeds would "
            f"explain about {fed_explained:.1f}; a failed load, not {fed_missing:,} "
            f"separate gaps ({ended:,} more stop the session before: not fed, or "
            "not trading)"
        )
        out[i] = {**record, "detail": new_detail}
    kept = [r for i, r in enumerate(out) if i not in left_out]
    return kept, ({COHORT_GAP_CHECK: len(left_out)} if left_out else {})


def stream_copy(
    db: Database, proc: subprocess.Popen, copy_statement: sql.Composed
) -> int:
    """Copy ``copy_statement``'s rows (the bars, or the statements) into dorq's
    stdin; return the bytes sent.

    COPY hands rows over one at a time, so they are gathered into blocks before
    each write: one system call per row would cost more than dorq's whole run on
    the full history. A broken pipe means dorq stopped reading -- it exited on an
    error -- so the copy stops and the caller reports dorq's own message.
    """
    block_size = 1 << 20
    sent = 0
    stdin = proc.stdin
    assert stdin is not None
    block = bytearray()
    try:
        with db.conn.cursor() as cur:
            with cur.copy(copy_statement) as copy:
                for chunk in copy:
                    block += chunk
                    if len(block) >= block_size:
                        stdin.write(block)
                        sent += len(block)
                        block.clear()
        if block:
            stdin.write(block)
            sent += len(block)
    except BrokenPipeError:
        logger.warning("dorq closed its input early")
    finally:
        try:
            stdin.close()
        except BrokenPipeError:
            pass
    return sent


# ---------------------------------------------------------------------------
# Backfill: history the nightly window never reads
# ---------------------------------------------------------------------------
#
# The nightly window reads ``dorq_lookback_sessions`` of bars and reports from
# ``since``, so a bar is judged on the nights whose window it falls in. History
# that arrives, or changes, *behind* the window falls in none: a security minted
# tonight with years of bars (CELG-RI, minted 2026-10-13 with bars back to 2022),
# or an era an operator rescaled. The SQL ``outlier`` and ``gap`` checks have no
# window and rescan every security's whole history each night, so they judge it on
# its first night. Without this pass dorq never would.


#: Why a security's history before the window is judged again (:func:`rewritten`).
#: The first four are deliberate writes, an operator's or a vendor correction's;
#: ``loaded`` is any other write of an older bar, a vendor's own revision or a
#: re-pull. Over ``[dq] dorq_backfill_max`` the deliberate ones go first
#: (:data:`BACKFILL_FIRST`).
BACKFILL_REASONS = ("new", "override", "correction", "merge", "loaded")
BACKFILL_FIRST = frozenset({"new", "override", "correction", "merge"})

#: The ``ops.ingestion_run`` endpoint a merge that moves bars records
#: (:func:`fafnir.db.repository.merge_security`): the only dated trace a merge
#: leaves, since the bars it moves keep their own ``loaded_at``.
MERGE_ENDPOINT = repo.MERGE_BARS_ENDPOINT


@dataclass(frozen=True)
class Rewritten:
    """A security whose history before a night's window is new or was rewritten
    since the previous night started, and why (:data:`BACKFILL_REASONS`).
    ``bars`` counts its bars before the window written since (reason ``loaded``)."""

    security_id: int
    reasons: frozenset
    bars: int = 0

    @property
    def deliberate(self) -> bool:
        return bool(self.reasons & BACKFILL_FIRST)


def rewritten(db: Database, endpoint: str, window: Window) -> list[Rewritten]:
    """The securities whose history before ``window`` is new or was rewritten since
    the run for the previous night started (:func:`previous_night_start`), in the
    order a capped pass takes them (:func:`backfill`).

    * **new:** minted since (``core.security.first_seen_at``), with bars before the
      window. A listing with no older bars is the window's alone.
    * **override:** an operator override made or revoked since, on a date before
      the window: ``prices delete|shift|rescale``, ``actions add|delete|redate``,
      ``security split-history`` -- the source, and the destination its overrides
      name.
    * **correction:** a ``vendor correct`` of a bar before the window made or
      reverted since (``ops.vendor_correction``). A revert puts the old row back
      with its old ``loaded_at``, so only this record dates it.
    * **merge:** a ``security merge``, ``merge-rename``, ``dedupe`` or merge across
      vendors that moved bars onto it since (the run :func:`merge_security
      <fafnir.db.repository.merge_security>` records). The bars it moves keep their
      ``loaded_at``.
    * **loaded:** any bar before the window written since
      (``core.daily_price.loaded_at``): a vendor revising its own history, a
      re-pull, a gap fill, a correction's new rows.

    Deliberate rewrites come first, then the rest by how many older bars were
    written, most first; ties by security. Empty on the first night, and on a
    ``--full`` window: there is no "before".
    """
    horizon = window.since or window.bars_from
    if window.as_of is None or horizon is None:
        return []
    after = previous_night_start(db, endpoint, window.as_of)
    if after is None:
        return []
    rows = db.fetchall(
        """
        WITH touched AS (
            SELECT security_id, detail FROM ops.operator_override
             WHERE (created_at > %(after)s OR revoked_at > %(after)s)
               AND key_date < %(horizon)s
        ),
        why AS (
            SELECT s.security_id, 'new' AS reason, 0::bigint AS bars
              FROM core.security s
             WHERE s.first_seen_at > %(after)s
               AND EXISTS (SELECT 1 FROM core.daily_price p
                            WHERE p.security_id = s.security_id
                              AND p.trade_date < %(horizon)s)
            UNION ALL
            SELECT security_id, 'override', 0 FROM touched
            UNION ALL
            SELECT (detail->'split'->>'destination_security_id')::bigint,
                   'override', 0
              FROM touched
             WHERE detail->'split'->>'destination_security_id' IS NOT NULL
            UNION ALL
            SELECT security_id, 'correction', 0 FROM ops.vendor_correction
             WHERE target = 'daily_price' AND key_date < %(horizon)s
               AND (corrected_at > %(after)s OR reverted_at > %(after)s)
            UNION ALL
            SELECT (params->>'survivor_id')::bigint, 'merge', 0
              FROM ops.ingestion_run
             WHERE source = 'operator' AND endpoint = %(merge)s
               AND status = 'success' AND started_at > %(after)s
               AND (params->>'first_date')::date < %(horizon)s
            UNION ALL
            SELECT security_id, 'loaded', count(*)
              FROM core.daily_price
             WHERE trade_date < %(horizon)s AND loaded_at > %(after)s
             GROUP BY security_id
        )
        SELECT w.security_id, array_agg(DISTINCT w.reason) AS reasons,
               max(w.bars) AS bars
          FROM why w
          JOIN core.security s ON s.security_id = w.security_id
         GROUP BY w.security_id
        """,
        {"after": after, "horizon": horizon, "merge": MERGE_ENDPOINT},
    )
    out = [
        Rewritten(
            security_id=int(r["security_id"]),
            reasons=frozenset(r["reasons"]),
            bars=int(r["bars"] or 0),
        )
        for r in rows
    ]
    return sorted(out, key=lambda c: (not c.deliberate, -c.bars, c.security_id))


def backfill_securities(db: Database, endpoint: str, window: Window) -> list[int]:
    """The securities :func:`rewritten` names, in order of security."""
    return sorted(c.security_id for c in rewritten(db, endpoint, window))


def report_date(record: dict) -> Optional[dt.date]:
    """The date a fafnir-format row is about: its ``record_key``'s ``trade_date``,
    else dorq's ``date``. None when it has neither."""
    text = (record.get("record_key") or {}).get("trade_date") or (
        record.get("detail") or {}
    ).get("date")
    try:
        return dt.date.fromisoformat(str(text)[:10])
    except (TypeError, ValueError):
        return None


def member_ids(values) -> list[int]:
    """The securities a cross-sectional row names (``detail.detail.members``).

    dorq 0.9 writes them as a comma-separated string (``"9161,10640"``): every value
    in a report's ``detail.detail`` is a scalar. A list is read too. dorq up to
    0.8.1 writes none.
    """
    if isinstance(values, str):
        values = values.split(",")
    out = set()
    for v in values if isinstance(values, (list, tuple)) else ():
        try:
            out.add(int(v))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def condition_record_key(record: dict) -> dict:
    """The record_key that tells one of dorq's conditions from another.

    A row about one security is keyed as dorq keys it. A cross-sectional row (no
    security) is not: dorq up to 0.9 keys a cohort row on its date alone, so a 2:1
    group and a 3:2 group on one date (DQ601, 2026-10-06) share a key, and any
    (check, security, record_key) dedupe merges them -- in the compare's sets, in
    the backfill's, and in the queue, where the second is never written. The
    group's ``ratio`` is added, unless dorq has put one in the key itself (dorq
    0.10 does).

    Not its ``members``: a cohort's membership changes from night to night as
    evidence arrives (the 3:2 group of 2026-10-06 named six series on the 10-12
    night and five on 10-13), and dorq up to 0.8.1 writes none, so keying on it
    would make the same cohort a new condition every time it was re-judged. The
    members are used only for a row that carries no ratio at all.
    """
    key = dict(record.get("record_key") or {})
    if record.get("security_id") is not None:
        return key
    inner = (record.get("detail") or {}).get("detail")
    inner = inner if isinstance(inner, dict) else {}
    if record.get("check_name") in (
        COHORT_GAP_CHECK,
        LOAD_COHORT_CHECK,
        PERIOD_GAP_COHORT_CHECK,
    ):
        # One cohort gap per session, one load cohort per load day, one vendor's
        # hole per quarter: its date is the condition. A gap's members, which
        # fafnir estimates when it restates the gap (:func:`adjust_ended_cohorts`),
        # change as series end or come back, and must not make it a new one.
        return key
    if record.get("check_name") == REVISION_COHORT_CHECK and "cohort" not in key:
        # DQ951 keys a cohort on its date alone, and a date can have two: the
        # series revised that day (info), and those carrying one finding in rows
        # loaded that day (warn, with the finding's ``codes``). Their members
        # change as they are re-judged, so the kind tells them apart.
        key["cohort"] = "findings" if inner.get("codes") else "revisions"
        return key
    if "ratio" in key or "members" in key:
        return key
    if inner.get("ratio") not in (None, ""):
        key["ratio"] = inner["ratio"]
    else:
        members = member_ids(inner.get("members"))
        if members:
            key["members"] = members
    return key


def condition_key(record: dict) -> tuple:
    """One condition, as (check_name, security_id, record_key as canonical JSON):
    what the compare counts, the backfill dedupes and the queue writes once."""
    sid = record.get("security_id")
    return (
        record["check_name"],
        int(sid) if sid is not None else None,
        record_key_json(condition_record_key(record)),
    )


#: dorq 0.18.0 reports one condition once (its DE-12): a period's versions that
#: carry the same value or gap fold into the first's report, the identities one
#: wrong field breaks into one report on the field, a period's basic and diluted
#: share counts into one, and a series' restatements of one day into one. These
#: are the checks whose record keys that changed; dorq's doc/output.md, "Record
#: keys in 0.18.0", maps each old key to the report that now holds it.
FOLDED_KEYS_VERSION = "0.18.0"
IMPOSSIBLE_VALUE_CHECK = "dorq_impossible_value"
IDENTITY_BREAK_CHECK = "dorq_identity_break"
SHARE_COUNT_MISMATCH_CHECK = "dorq_share_count_mismatch"
RESTATEMENT_CHECK = "dorq_restatement_implausible"
REKEYED_CHECKS = frozenset(
    {
        IMPOSSIBLE_VALUE_CHECK,
        IDENTITY_BREAK_CHECK,
        SHARE_COUNT_MISMATCH_CHECK,
        RESTATEMENT_CHECK,
    }
)

#: A period's version as DQ932 lists it (``detail.restated``): "income quarter
#: 2014-06-30 v2".
_RESTATED = re.compile(r"^(\S+) (\S+) (\d{4}-\d{2}-\d{2})(?: v(\d+))?$")


def _names(text) -> list[str]:
    """A comma-separated list in a report's detail, as dorq writes one."""
    if not isinstance(text, str) or not text:
        return []
    return [part for part in text.split(",") if part]


def _versions(key: dict, inner: dict) -> list[Optional[int]]:
    """The versions a report stands for: ``detail.version_nos`` where it folds
    several (dorq 0.18.0), else its key's own (None on a whole period)."""
    out = []
    for part in _names(inner.get("version_nos")):
        try:
            out.append(int(part))
        except ValueError:
            continue
    if out:
        return out
    version = key.get("version_no")
    return [int(version) if version is not None else None]


def _with_version(key: dict, version: Optional[int]) -> dict:
    out = {k: v for k, v in key.items() if k != "version_no"}
    if version is not None:
        out["version_no"] = version
    return out


def condition_atoms(record: dict) -> frozenset:
    """The conditions a report stands for, each keyed as dorq before 0.18.0 keyed
    one: what lets a night on either side of :data:`FOLDED_KEYS_VERSION` be
    compared with one on the other, and an earlier flag be matched to the report
    that now holds it (fafnir DE-16).

    Each atom is a :func:`condition_key`. For every check but
    :data:`REKEYED_CHECKS` a report is one atom, its own key, whichever dorq wrote
    it. For those four, an earlier key and a later report reduce to the same atoms:

    * a version each: every one of ``detail.version_nos`` (DQ902, DQ903, DQ922);
    * DQ903 an identity each, of ``detail.identities`` where one field breaks
      several, and no ``item`` (an identity's report named the term its gap
      matched, its condition is the identity's);
    * DQ922 no ``item``: a period's basic and diluted counts are one condition;
    * DQ932 a period each, of ``detail.restated`` where a day's restatements are
      one report, and no ``known_from``.
    """
    check = record.get("check_name")
    if check not in REKEYED_CHECKS or record.get("security_id") is None:
        return frozenset({condition_key(record)})
    sid = int(record["security_id"])
    key = dict(record.get("record_key") or {})
    inner = (record.get("detail") or {}).get("detail")
    inner = inner if isinstance(inner, dict) else {}

    def atom(k: dict) -> tuple:
        return (check, sid, record_key_json(k))

    if check == RESTATEMENT_CHECK:
        key.pop("known_from", None)
        out = {atom(key)}
        for text in _names(inner.get("restated")):
            m = _RESTATED.match(text.strip())
            if m is None:
                continue
            member = {
                "statement": m.group(1),
                "period_type": m.group(2),
                "fiscal_date": m.group(3),
            }
            if m.group(4):
                member["version_no"] = int(m.group(4))
            out.add(atom(member))
        return frozenset(out)
    if check in (IDENTITY_BREAK_CHECK, SHARE_COUNT_MISMATCH_CHECK):
        key.pop("item", None)
    identities = [None]
    if check == IDENTITY_BREAK_CHECK:
        identities = _names(inner.get("identities")) or [key.get("identity")]
        key.pop("identity", None)
    out = set()
    for version in _versions(key, inner):
        for identity in identities:
            k = _with_version(key, version)
            if identity is not None:
                k["identity"] = identity
            out.add(atom(k))
    return frozenset(out)


def backfill(
    db: Database,
    settings: DorqSettings,
    exchange_code: str,
    window: Window,
    candidates: Sequence,
    records: Sequence[dict],
) -> tuple[list[dict], dict]:
    """Judge the whole history of ``candidates`` (:class:`Rewritten`, or bare
    security ids) and add what it finds before the window to the night's
    ``records``. Returns the records and what the pass did, for the run's
    ``params``.

    It is the call ``dq recheck`` makes: every bar of those securities, no
    ``--since``. Of its reports it keeps those dated before the window -- the
    window's own dates are the nightly run's to judge, with the context it had --
    less :data:`BACKFILL_LEFT_OUT`, and less any the night already holds.

    It judges at most ``settings.backfill_max`` securities, the first in the order
    given (:func:`rewritten`'s: deliberate rewrites, then the most bars written),
    logs a warning naming how many it left out, and records them in ``left_out``.
    """
    before = window.since or window.bars_from
    rewrites = [
        c if isinstance(c, Rewritten) else Rewritten(int(c), frozenset())
        for c in candidates
    ]
    reasons: dict[str, int] = {}
    for c in rewrites:
        for why in c.reasons:
            reasons[why] = reasons.get(why, 0) + 1
    taken = rewrites[: max(settings.backfill_max, 0)]
    left = rewrites[len(taken) :]
    security_ids = [c.security_id for c in taken]
    info: dict = {
        "securities": len(rewrites),
        "security_ids": security_ids,
        "before": before.isoformat() if before else None,
        "reports": 0,
        "reasons": {k: reasons[k] for k in BACKFILL_REASONS if k in reasons},
        "deliberate": sum(1 for c in rewrites if c.deliberate),
    }
    if left:
        info["left_out"] = [c.security_id for c in left]
        logger.warning(
            "dorq: %d securities have new or rewritten history before %s, over "
            "[dq] dorq_backfill_max (%d): the history of %d is not judged tonight. "
            "A universe rebuild wants `fafnir dq run --engine dorq --full`.",
            len(rewrites),
            before,
            settings.backfill_max,
            len(left),
        )
    if not security_ids or before is None:
        return list(records), info
    result = run_dorq(
        db,
        settings,
        exchange_code,
        Window(as_of=window.as_of),
        security_ids=security_ids,
    )
    seen = {condition_key(r) for r in records}
    added = []
    for r in result.records:
        if r["check_name"] in BACKFILL_LEFT_OUT:
            continue
        day = report_date(r)
        if day is not None and day >= before:
            continue
        if condition_key(r) in seen:
            continue
        seen.add(condition_key(r))
        added.append(r)
    info["reports"] = len(added)
    logger.info(
        "dorq: backfill judged the whole history of %d securities, %d reports "
        "before %s",
        len(security_ids),
        len(added),
        before,
    )
    return list(records) + added, info


# ---------------------------------------------------------------------------
# Ingest and shadow
# ---------------------------------------------------------------------------


def ingest(
    db: Database, records: Iterable[dict], *, ingestion_run_id: Optional[int] = None
) -> dict[str, int]:
    """Write dorq's rows to ``ops.data_quality_flag``; return new flags per check.

    ``records`` may be a list or a stream (:func:`read_records`): they are read
    once, straight into the ``COPY``.

    One set-based insert, guarded exactly as the SQL checks are: a condition
    already open, or accepted, is not written again (two NOT EXISTS probes, each
    matched to its partial index -- see the module docstring of
    :mod:`fafnir.dq.checks`). ``security_id`` is NULL on a cross-sectional row (a
    failed load across a cohort belongs to no one security), so the probes match
    it as a value, the way ``ux_dq_flag_open_condition`` does.

    Within one run, two rows for the same condition (two missing fields on one
    bar) become one flag, the more severe.
    """
    stream = iter(records)
    first = next(stream, None)
    if first is None:
        return {}
    stream = itertools.chain([first], stream)
    # One transaction, so the ON COMMIT DROP table lives exactly as long as the
    # insert that reads it -- under autocommit too, where it would otherwise be
    # dropped after the CREATE.
    with db.transaction():
        with db.conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE IF NOT EXISTS tmp_dorq_flag (
                    security_id bigint, table_name text, record_key jsonb,
                    check_name text, severity text, detail jsonb
                ) ON COMMIT DROP
                """)
            cur.execute("TRUNCATE tmp_dorq_flag")
            with cur.copy(
                "COPY tmp_dorq_flag (security_id, table_name, record_key, check_name,"
                " severity, detail) FROM STDIN"
            ) as copy:
                for r in stream:
                    sid = r.get("security_id")
                    copy.write_row(
                        (
                            int(sid) if sid is not None else None,
                            r.get("table_name") or "core.daily_price",
                            # The condition's key, not dorq's alone: two cohorts on
                            # one date are two conditions (condition_record_key).
                            json.dumps(condition_record_key(r)),
                            r["check_name"],
                            r.get("severity") or "warn",
                            json.dumps(r.get("detail") or {}),
                        )
                    )
        rows = db.fetchall(
            """
            WITH candidates AS (
                SELECT DISTINCT ON (check_name, COALESCE(security_id, -1), record_key)
                       security_id, table_name, record_key, check_name, severity, detail
                  FROM tmp_dorq_flag
                 ORDER BY check_name, COALESCE(security_id, -1), record_key,
                          CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END
            ),
            written AS (
                INSERT INTO ops.data_quality_flag
                    (ingestion_run_id, security_id, table_name, record_key, check_name,
                     severity, detail, detected_at)
                SELECT %s, c.security_id, c.table_name, c.record_key, c.check_name,
                       c.severity, c.detail, now()
                  FROM candidates c
                 WHERE NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = c.check_name
                       AND (f.security_id = c.security_id
                            OR (f.security_id IS NULL AND c.security_id IS NULL))
                       AND f.record_key = c.record_key
                       AND f.resolved_at IS NULL
                 )
                   AND NOT EXISTS (
                    SELECT 1 FROM ops.data_quality_flag f
                     WHERE f.check_name = c.check_name
                       AND (f.security_id = c.security_id
                            OR (f.security_id IS NULL AND c.security_id IS NULL))
                       AND f.record_key = c.record_key
                       AND f.accepted_at IS NOT NULL
                 )
                RETURNING check_name
            )
            SELECT check_name, count(*) AS n FROM written GROUP BY check_name ORDER BY 1
            """,
            (ingestion_run_id,),
        )
    return {r["check_name"]: int(r["n"]) for r in rows}


def shadow_path(shadow_dir: str, as_of: Optional[dt.date]) -> Path:
    stamp = as_of.isoformat() if as_of else dt.date.today().isoformat()
    return Path(shadow_dir) / f"{stamp}.jsonl"


def write_shadow(records: Iterable[dict], path: Path) -> Path:
    """Write one shadow night: the rows dorq would have queued, as it emitted them.

    ``records`` may be a list or a stream (:func:`read_records`). Written to a
    temporary name and renamed, so `dq compare` never reads half a night; a night
    that fails part way (a row that does not parse) leaves no file at all, and the
    previous one in place.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r, sort_keys=True, separators=(",", ":")))
                fh.write("\n")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    return path


def read_shadow(path: Path) -> list[dict]:
    with Path(path).open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def start_run(
    db: Database,
    window: Window,
    shadow: bool,
    full: bool = False,
    *,
    endpoint: Optional[str] = None,
    params: Optional[dict] = None,
) -> int:
    """An ``ops.ingestion_run`` row for the run: lineage for every flag it writes.

    Opened before dorq runs, so a run that fails still has a row. The version is
    known only once dorq has answered, so :func:`finish_run` fills it in.
    ``endpoint`` is the bars run's (``dq-shadow`` or ``dq-run``) unless given;
    ``params`` are added to those it opens with.
    """
    return int(
        db.fetchval(
            """
            INSERT INTO ops.ingestion_run
                (source, endpoint, params, window_from, window_to, status)
            VALUES (%s, %s, %s::jsonb, %s, %s, 'started')
            RETURNING ingestion_run_id
            """,
            (
                WATERMARK_SOURCE,
                endpoint or (WATERMARK_SHADOW if shadow else WATERMARK_QUEUE),
                json.dumps(
                    {
                        "dorq_version": None,
                        "since": window.since.isoformat() if window.since else None,
                        "shadow": shadow,
                        "full": full,
                        **(params or {}),
                    }
                ),
                window.bars_from,
                window.as_of,
            ),
        )
    )


def finish_run(
    db: Database,
    run_id: int,
    *,
    status: str,
    flagged: int = 0,
    error: str = "",
    params: Optional[dict] = None,
) -> None:
    """Close the run's row, merging ``params`` into those it opened with.

    ``finished_at`` is ``clock_timestamp()``, not ``now()``: ``now()`` is when the
    transaction began, which is before dorq ran.
    """
    db.execute(
        """
        UPDATE ops.ingestion_run
           SET status = %s, rows_inserted = %s, error_message = NULLIF(%s, ''),
               params = params || %s::jsonb, finished_at = clock_timestamp()
         WHERE ingestion_run_id = %s
        """,
        (status, flagged, error[:2000], json.dumps(params or {}), run_id),
    )


@dataclass
class DqRunOutcome:
    """What `fafnir dq run --engine dorq` did, for the CLI to report."""

    version: str
    window: Window
    detected: dict[str, int]
    flagged: dict[str, int]
    shadow_file: Optional[Path] = None
    backfill: Optional[dict] = None
    #: Set when the run judged nothing because the night was judged already: the
    #: run that did (``ingestion_run_id``, ``started_at``). See :func:`run`.
    judged_by: Optional[dict] = None
    #: What the run cost (:meth:`Invocation.usage`), where it records it: the
    #: statements run.
    usage: Optional[dict] = None


def judged_night(db: Database, endpoint: str, as_of: dt.date) -> Optional[dict]:
    """The run that already judged ``as_of`` on ``endpoint``, or None.

    A night counts as judged once a run for it succeeded: the watermark only moves
    on success, so ``watermark == as_of`` says one did, and :func:`night_run`
    (nightly or ``--full``) names it.
    """
    if read_watermark(db, endpoint) != as_of:
        return None
    return night_run(db, endpoint, as_of)


def run(
    db: Database,
    settings: DorqSettings,
    exchange_code: str,
    *,
    shadow: bool,
    full: bool = False,
    rerun: bool = False,
) -> DqRunOutcome:
    """One dorq pass over the warehouse: the nightly window, or ``full`` history.

    **A nightly run judges a night once.** When the market's latest session is a
    date a run has already judged -- no new session loaded since, because the load
    failed (2026-10-31: Sharadar's SFP answered 503), it was a holiday, or `dq run`
    is run again by hand -- it judges nothing, writes nothing and returns with
    ``judged_by`` set. Re-judging it would replace that night's shadow file with one
    that also carries the day's repairs, and the next night's `dq compare` would
    count "new" against it. Nothing is lost by skipping: the next night's history
    pass starts from the last run that judged a night (:func:`previous_night_start`),
    so it takes whatever was rewritten in between. ``rerun`` judges the night again
    over the span that night's run used, replacing its file: the deliberate re-run
    after a repair. ``full`` always runs.

    In shadow mode nothing is written to the queue; the rows go to the shadow file
    for `fafnir dq compare`. Either way the run is recorded in ops.ingestion_run
    and its watermark advanced, so the next night reports from where this one
    stopped.

    A nightly run then judges the history before its window that is new or was
    rewritten (:func:`rewritten`, :func:`backfill`), and records which
    securities in ``params.backfill``. A failure there fails the run, so the
    watermark stays and the next night takes the same securities again.

    The run's row is committed before dorq starts, and its outcome when it ends,
    failure included: ``ops.ingestion_run`` is the only record of a run an agent
    without the journal can read. A failed run is re-raised, so the CLI still
    exits non-zero, and leaves the watermark where it was.
    """
    endpoint = WATERMARK_SHADOW if shadow else WATERMARK_QUEUE
    window = (
        full_window(db, exchange_code)
        if full
        else nightly_window(db, exchange_code, settings.lookback_sessions, endpoint)
    )
    if window.as_of is None:
        logger.info("dorq: no bars on an open session yet; nothing to check")
        return DqRunOutcome(version="", window=window, detected={}, flagged={})
    if not full and not rerun:
        judged = judged_night(db, endpoint, window.as_of)
        if judged is not None:
            logger.info(
                "dorq: %s was judged by run %s; no newer session to judge",
                window.as_of,
                judged["ingestion_run_id"],
            )
            return DqRunOutcome(
                version="",
                window=window,
                detected={},
                flagged={},
                judged_by={
                    "ingestion_run_id": judged["ingestion_run_id"],
                    "started_at": judged["started_at"],
                },
            )
    run_id = start_run(db, window, shadow, full=full)
    db.commit()
    try:
        result = run_dorq(db, settings, exchange_code, window)
        records = result.records
        backfilled = None
        if not full:
            records, backfilled = backfill(
                db,
                settings,
                exchange_code,
                window,
                rewritten(db, endpoint, window),
                records,
            )
        shadow_file = None
        flagged: dict[str, int] = {}
        if shadow:
            shadow_file = write_shadow(
                records, shadow_path(settings.shadow_dir, window.as_of)
            )
        else:
            flagged = ingest(db, records, ingestion_run_id=run_id)
        holding = _holding_snapshot(db, run_id, window, backfilled)
    except BaseException as exc:
        # As RunLog does: a COPY cut short when dorq exits can leave the
        # transaction aborted, so discard the uncommitted tail before recording
        # the failure.
        db.rollback()
        finish_run(db, run_id, status="failed", error=f"{type(exc).__name__}: {exc}")
        db.commit()
        raise
    finish_run(
        db,
        run_id,
        status="success",
        flagged=sum(flagged.values()),
        params={
            "dorq_version": result.version,
            # The fafnir whose SQL checks the night is compared with (DE-06).
            "fafnir_version": fafnir_version(),
            "dorq_config_hash": result.config_hash,
            "dropped": result.dropped,
            **({"backfill": backfilled} if backfilled is not None else {}),
            **({"holding": holding} if holding is not None else {}),
        },
    )
    write_watermark(db, endpoint, window.as_of)
    db.commit()
    return DqRunOutcome(
        version=result.version,
        window=window,
        detected=count_by_check(records),
        flagged=flagged,
        shadow_file=shadow_file,
        backfill=backfilled,
    )


def _holding_snapshot(
    db: Database, run_id: int, window: Window, backfilled: Optional[dict]
) -> Optional[dict]:
    """The SQL flags' state as the run found them, for `dq compare` (C3).

    ``core.daily_price`` as it stands later is not what the night read: the vendor
    delivers missing bars late, so a stale flag that held when dorq ran reads as
    "traded since" a day later, and the re-read overwrites ``loaded_at`` and
    ``ingestion_run_id``, so the run-time state cannot be rebuilt from the bars.
    Computed by the comparison's own rule, as of the run's start.
    """
    from fafnir.dq import compare as cmp

    started_at = db.fetchval(
        "SELECT started_at FROM ops.ingestion_run WHERE ingestion_run_id = %s",
        (run_id,),
    )
    snapshot = cmp.holding_snapshot(
        db,
        window_from=window.since or window.bars_from,
        as_of=window.as_of,
        started_at=started_at,
        backfilled=(backfilled or {}).get("security_ids") or [],
    )
    if snapshot is None:
        logger.warning(
            "dorq: more than %d open SQL flags to snapshot; `dq compare` will "
            "recompute this run's holding states instead",
            cmp.SNAPSHOT_MAX_FLAGS,
        )
    return snapshot


def record_key_json(record_key: Optional[dict]) -> str:
    """A record_key as canonical JSON, for comparing keys across sources."""
    return json.dumps(record_key or {}, sort_keys=True, separators=(",", ":"))


def code_of(record: dict) -> str:
    """The dorq check code (``DQ201``) of a fafnir-format row."""
    return str((record.get("detail") or {}).get("code") or "")
