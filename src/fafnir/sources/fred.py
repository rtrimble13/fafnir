"""
FRED, read through the ``dismal`` command (ADR 0027).

fafnir keeps no FRED client of its own: the owner's ``dismal`` tool
(rtrimble13/dismal) already speaks to FRED, and this module runs it as a
subprocess and reads its JSON, the way ``portable`` runs ``duk``. One command is
used::

    dismal fred data <CODE> --format json --raw [--start D] [--end D] [--meta]

``--raw`` is the API-shaped document, in which a value is the text FRED sent
(``"5.24"``, or ``"."`` for a day with no value), so a rate reaches the warehouse
as the decimal it was published as and never through a float.

What this cannot tell you: the day a value was first published. FRED's
observations endpoint answers with the values as they stand today; ``dismal``'s
``--as-of`` asks for the values as known on one date, not for every vintage. The
loader therefore dates a backfilled value by rule and a nightly one by the day it
saw it (``fafnir.ingest.rates``).

The FRED API key is ``dismal``'s business: it reads ``FRED_API_KEY`` from the
environment, and this module never sees it. Nothing here imports the warehouse
(ADR 0017).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional, Sequence

from fafnir.logging_config import get_logger
from fafnir.sources.base import SourceError, TransientSourceError

logger = get_logger("sources.fred")

#: ``dismal``'s exit codes (``dismal.core.errors.ExitCode``), by what they mean here.
EXIT_USAGE = 2
EXIT_API = 3
EXIT_QUOTA = 4
EXIT_NETWORK = 5
EXIT_CONFIG = 7

#: What FRED writes for a day with no value (a holiday inside a daily series).
MISSING = (".", "")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Observation:
    """One published value: the day it describes and the number, exactly."""

    obs_date: date
    value: Decimal


@dataclass(frozen=True)
class SeriesInfo:
    """What FRED says a series is (``--meta``)."""

    title: str
    units: str
    frequency: str
    observation_start: Optional[date]
    observation_end: Optional[date]


@dataclass
class SeriesData:
    """One series' answer: its values, and what was left out and why."""

    series_code: str
    observations: list[Observation] = field(default_factory=list)
    info: Optional[SeriesInfo] = None
    #: Days FRED lists with no value (``"."``): not errors, and not stored.
    missing_dates: list[date] = field(default_factory=list)
    #: Rows that are neither a value nor a stated gap: ``(date text, value text)``.
    rejected: list[tuple[str, str]] = field(default_factory=list)


def _iso_date(text: Any) -> Optional[date]:
    if not text:
        return None
    try:
        return datetime.strptime(str(text)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_series(document: Any, series_code: str) -> SeriesData:
    """Read one series out of ``dismal fred data --raw``'s document.

    Raises :class:`SourceError` when the document is not that shape, or does not
    hold the series (FRED does not know the id; ``dismal`` says so in
    ``messages``).
    """
    if not isinstance(document, dict) or not isinstance(document.get("series"), list):
        raise SourceError(
            "dismal's answer is not the document `fred data --raw` writes "
            "(an object with a `series` list)"
        )
    wanted = [
        s
        for s in document["series"]
        if isinstance(s, dict) and s.get("series_id") == series_code
    ]
    if not wanted:
        said = "; ".join(str(m) for m in document.get("messages") or [])
        raise SourceError(
            f"dismal returned no series {series_code}" + (f": {said}" if said else "")
        )
    raw = wanted[0]
    data = SeriesData(series_code=series_code)
    info = raw.get("info")
    if isinstance(info, dict):
        data.info = SeriesInfo(
            title=str(info.get("title") or ""),
            units=str(info.get("units") or ""),
            frequency=str(info.get("frequency") or ""),
            observation_start=_iso_date(info.get("observation_start")),
            observation_end=_iso_date(info.get("observation_end")),
        )
    for row in raw.get("observations") or []:
        if not isinstance(row, dict):
            data.rejected.append(("", repr(row)))
            continue
        when = _iso_date(row.get("date"))
        text = "" if row.get("value") is None else str(row.get("value")).strip()
        if when is None:
            data.rejected.append((str(row.get("date")), text))
            continue
        if text in MISSING:
            data.missing_dates.append(when)
            continue
        try:
            value = Decimal(text)
        except InvalidOperation:
            data.rejected.append((when.isoformat(), text))
            continue
        if not value.is_finite():
            data.rejected.append((when.isoformat(), text))
            continue
        data.observations.append(Observation(when, value))
    data.observations.sort(key=lambda o: o.obs_date)
    return data


class FredClient:
    """Runs ``dismal`` and returns what it read.

    ``dismal_path`` is the command (a name on PATH or an absolute path).
    ``runner`` is ``subprocess.run`` unless a test supplies a stand-in.
    """

    def __init__(
        self,
        dismal_path: str = "dismal",
        *,
        runner: Optional[Runner] = None,
        timeout: float = 600.0,
    ) -> None:
        self.dismal_path = dismal_path
        self._run = runner or subprocess.run
        self.timeout = timeout
        self.requests = 0

    def _invoke(self, args: Sequence[str]) -> str:
        command = [self.dismal_path, *args]
        try:
            done = self._run(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SourceError(
                f"the dismal command was not found ({self.dismal_path!r}). The FRED "
                "loader runs rtrimble13/dismal: install it on this host, or set "
                "[fred] dismal_path (FAFNIR_DISMAL_PATH) to where it is"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TransientSourceError(
                f"dismal did not answer within {self.timeout:.0f}s: "
                f"{' '.join(command)}"
            ) from exc
        except OSError as exc:
            raise SourceError(f"could not run {self.dismal_path!r}: {exc}") from exc
        self.requests += 1
        if done.returncode == 0:
            return done.stdout
        said = (done.stderr or "").strip().splitlines()
        detail = said[0] if said else f"exit status {done.returncode}"
        if done.returncode == EXIT_CONFIG:
            raise SourceError(
                f"dismal has no usable FRED API key ({detail}). It reads "
                "FRED_API_KEY from the environment: on the host that is "
                "/etc/fafnir/fafnir.env"
            )
        if done.returncode in (EXIT_NETWORK, EXIT_QUOTA):
            raise TransientSourceError(f"dismal could not reach FRED: {detail}")
        raise SourceError(f"dismal failed (exit {done.returncode}): {detail}")

    def version(self) -> str:
        """What ``dismal --version`` prints, for the run record."""
        return self._invoke(["--version"]).strip()

    def fetch(
        self,
        series_code: str,
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
        meta: bool = False,
    ) -> SeriesData:
        """One series' observations from ``start`` to ``end`` (each inclusive;
        without them, its whole history). ``meta`` adds FRED's description of the
        series, at the cost of one more request to FRED."""
        args = ["fred", "data", series_code, "--format", "json", "--raw"]
        if start is not None:
            args += ["--start", start.isoformat()]
        if end is not None:
            args += ["--end", end.isoformat()]
        if meta:
            args.append("--meta")
        text = self._invoke(args)
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise SourceError(
                f"dismal's answer for {series_code} is not JSON: {exc}"
            ) from exc
        data = parse_series(document, series_code)
        logger.info(
            "fred %s: %d observations, %d days without a value, %d rejected",
            series_code,
            len(data.observations),
            len(data.missing_dates),
            len(data.rejected),
        )
        return data
