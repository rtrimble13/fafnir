"""``doc/indicators/inventory.toml``: reading it and checking it.

The inventory is the desired state of the indicator registry (ADR 0031 §2). It is
reviewed in a pull request like code; ``fafnir indicators sync`` applies it, and
``fafnir indicators catalogue`` renders the catalogue from it. This module turns
the file into :class:`Series` records, or refuses it with every problem it finds.
Nothing here touches the database, and nothing here imports outside the standard
library: the docs gate runs it from a bare checkout.

What the parser does not do is decide whether a series may be **active**. A series
with no lag rule or no bounds is a well-formed entry that the sync refuses to make
active (:mod:`fafnir.indicators.registry`), because the inventory legitimately
holds such series until ``fafnir indicators measure-lags`` (EI-3) has proposed
their lag rules and bounds and a reviewed change has set them.

Fields, and where each goes
---------------------------
Registry fields are written to ``core.indicator_series``; ``panel``,
``canonical`` and ``empirical`` become ``core.indicator_classification``
records; ``retired_from`` and ``active_from`` become
``core.indicator_lifecycle`` records. ``first_obs``, ``alfred_from`` and
``vintages_measured`` are Phase 0 measurements that the catalogue shows and the
registry does not store: ``measure-lags`` measures them again from the data. A key the
parser does not know refuses the file, so a misspelt ``lag_rule_day`` cannot be
silently ignored.

A composite (``[[composite]]``) is a derived series whose frequency (monthly),
tier (core) and licence (derived) ADR 0033 §5 and ADR 0034 §4 fix, and which is
the composite of the panel its code names (``EI_LEADING`` is the leading panel's).
"""

from __future__ import annotations

import datetime as dt
import re
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

#: The inventory format this fafnir reads.
SCHEMA_VERSION = 1

SOURCES = ("fred", "bls", "bea", "derived")
FREQUENCIES = ("D", "W", "M", "Q")
TIERS = ("core", "extended")
PANELS = ("leading", "coincident", "lagging", "none", "label")
COMPOSITE_PANELS = ("leading", "coincident", "lagging")
LICENCES = ("public", "third_party", "derived")
COMPOSITE_BASES = ("level", "yoy")
COMPOSITE_CHANGES = ("sym_pct", "diff")
INPUT_KINDS = ("treasury", "indicator")

#: The first record of a series holds over its whole history (migration 0057).
FROM_THE_START = "-infinity"

#: ADR 0033 §5: a composite is built month by month; ADR 0034 §4: its licence is
#: derived; the catalogue lists the three as v1, which is the core tier.
COMPOSITE_FREQUENCY = "M"
COMPOSITE_TIER = "core"
COMPOSITE_LICENCE = "derived"

_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_COMPOSITE_CODE = re.compile(r"^EI_(LEADING|COINCIDENT|LAGGING)$")
_GEOGRAPHY = re.compile(r"^[A-Z]{2}$")
_RELEASE_ID = re.compile(r"^[0-9]{1,9}$")
_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

_TOP_KEYS = ("schema_version", "geography_default", "composite", "series")

#: Keys a ``[[series]]`` entry may carry.
_SERIES_KEYS = (
    "code",
    "source",
    "source_code",
    "title",
    "units",
    "seasonal_adjustment",
    "frequency",
    "geography",
    "tier",
    "panel",
    "sign",
    "composite",
    "composite_basis",
    "composite_change",
    "licence",
    "licence_note",
    "canonical",
    "empirical",
    "derivation",
    "inputs",
    "derivation_version",
    "release_id",
    "release_time_et",
    "lag_rule_days",
    "published_within_period",
    "bounds",
    "retired_from",
    "active_from",
    "classification_from",
    "note",
    # Phase 0 measurements: the catalogue's, not the registry's.
    "first_obs",
    "alfred_from",
    "vintages_measured",
)

#: Keys a ``[[composite]]`` entry may carry.
_COMPOSITE_KEYS = (
    "code",
    "title",
    "derivation",
    "base_year",
    "min_member_share",
    "bounds",
    "retired_from",
    "active_from",
    "note",
)

_EMPIRICAL_KEYS = ("method", "peaks_median", "peaks_n", "troughs_median", "troughs_n")

#: The ``core.indicator_series`` columns a sync writes from the file, in order.
SERIES_FIELDS = (
    "source",
    "source_code",
    "title",
    "units",
    "frequency",
    "seasonal_adjustment",
    "geography",
    "tier",
    "licence",
    "licence_note",
    "release",
    "release_time_et",
    "lag_rule_days",
    "published_within_period",
    "bound_low",
    "bound_high",
    "derivation",
    "derivation_version",
    "inputs",
    "composite_of",
    "base_year",
    "min_member_share",
    "composite",
    "composite_basis",
    "composite_change",
    "sign",
    "note",
)

#: Fields that never change once a series is registered (a different series is a
#: new code). The database holds the same rule by trigger.
IMMUTABLE_FIELDS = ("source", "source_code", "frequency", "geography", "composite_of")

#: Fields the source states (ADR 0031: "as the source states them").
#: ``fafnir indicators measure-lags`` prints FRED's for the file; the loader never
#: writes them and checks FRED's against them on every load (EI-3). The file sets
#: them only where it states them, so a file that leaves one out leaves the
#: registry's value alone.
SOURCE_STATED_FIELDS = ("units", "seasonal_adjustment", "release", "release_time_et")


class InventoryRefused(ValueError):
    """The file is not an inventory this fafnir can read. ``problems`` lists every
    reason, each naming the entry and the key."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class Series:
    """One series as the inventory states it."""

    code: str
    source: str
    title: str
    frequency: str
    geography: str
    tier: str
    licence: str
    source_code: Optional[str] = None
    units: Optional[str] = None
    seasonal_adjustment: Optional[str] = None
    licence_note: Optional[str] = None
    release: Optional[str] = None
    release_time_et: Optional[str] = None
    lag_rule_days: Optional[int] = None
    #: The source publishes an observation before its period ends (a survey):
    #: indicator_vintage_chain accepts such a vintage from the observation's own
    #: date (ADR 0035, amendments of 2026-12-09 and 2026-12-15 (surveys)).
    published_within_period: bool = False
    bound_low: Optional[Decimal] = None
    bound_high: Optional[Decimal] = None
    derivation: Optional[str] = None
    derivation_version: Optional[int] = None
    inputs: Optional[tuple[str, ...]] = None
    composite_of: Optional[str] = None
    base_year: Optional[int] = None
    min_member_share: Optional[Decimal] = None
    composite: Optional[str] = None
    composite_basis: Optional[str] = None
    composite_change: Optional[str] = None
    sign: Optional[int] = None
    note: Optional[str] = None
    # Classification (core.indicator_classification). None for a composite.
    panel: Optional[str] = None
    canonical: Optional[str] = None
    empirical: Optional[dict] = None
    # Effective dates, ISO text; None where the file states none.
    retired_from: Optional[str] = None
    active_from: Optional[str] = None
    classification_from: Optional[str] = None

    @property
    def is_composite(self) -> bool:
        return self.composite_of is not None

    @property
    def is_derived(self) -> bool:
        return self.source == "derived"

    def fields(self) -> dict[str, Any]:
        """The registry columns, as :data:`SERIES_FIELDS` names them."""
        return {name: getattr(self, name) for name in SERIES_FIELDS}

    def activation_gaps(self) -> list[str]:
        """What the series lacks to be active (ADR 0031, ADR 0032 §2).

        Every series needs hard bounds. A fetched series needs a lag rule; a derived
        one does not, because its availability is its inputs' (ADR 0032 §2,
        ``derived``) and a lag rule would never be read.
        """
        gaps = []
        if not self.is_derived and self.lag_rule_days is None:
            gaps.append("no lag_rule_days")
        if self.bound_low is None:
            gaps.append("no bounds")
        return gaps


@dataclass(frozen=True)
class Inventory:
    """The parsed file: every series and composite, by code, in file order."""

    series: dict[str, Series]
    path: Optional[str] = None
    composites: tuple[str, ...] = field(default=())


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def find_inventory() -> Path:
    """Locate ``doc/indicators/inventory.toml``.

    ``FAFNIR_INVENTORY`` first, then a walk up from this file and from the current
    directory, as :func:`fafnir.db.migrate.find_sql_dir` finds ``sql/``: the host
    runs fafnir from an editable install in a checkout.
    """
    import os

    env = os.environ.get("FAFNIR_INVENTORY")
    if env:
        path = Path(env)
        if not path.is_file():
            raise FileNotFoundError(f"FAFNIR_INVENTORY is set, but {env} is not a file")
        return path
    for base in [*Path(__file__).resolve().parents, Path.cwd()]:
        candidate = base / "doc" / "indicators" / "inventory.toml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "Could not locate doc/indicators/inventory.toml. Give --inventory, set "
        "FAFNIR_INVENTORY, or run from the repository."
    )


def read_toml(path: Path) -> dict:
    """The file as TOML, or :class:`InventoryRefused` naming the syntax error."""
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise InventoryRefused([f"{path.name}: not TOML: {exc}"]) from exc


def load(path: Path) -> Inventory:
    """Read and check the inventory at ``path``."""
    inventory = parse(read_toml(path))
    return Inventory(inventory.series, str(path), inventory.composites)


def parse(doc: Any) -> Inventory:
    """Check a parsed inventory document and return its series.

    Raises :class:`InventoryRefused` with every problem found, not just the first:
    a reviewer fixing a file wants the whole list at once.
    """
    problems: list[str] = []
    if not isinstance(doc, dict):
        raise InventoryRefused(["the inventory is not a table"])
    for key in doc:
        if key not in _TOP_KEYS:
            problems.append(f"unknown top-level key {key!r}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        problems.append(
            f"schema_version is {doc.get('schema_version')!r}; this fafnir reads "
            f"{SCHEMA_VERSION}"
        )
    geography = doc.get("geography_default")
    if not isinstance(geography, str) or not _GEOGRAPHY.match(geography):
        problems.append("geography_default must be a two-letter code, such as US")
        geography = None

    series: dict[str, Series] = {}
    composites: list[str] = []
    raw_composites = doc.get("composite", [])
    raw_series = doc.get("series", [])
    if not isinstance(raw_composites, list) or not isinstance(raw_series, list):
        raise InventoryRefused(problems + ["composite and series must be arrays"])

    for i, raw in enumerate(raw_composites):
        entry = _parse_composite(raw, f"composite[{i}]", problems)
        if entry is not None:
            if entry.code in series:
                problems.append(f"{entry.code}: listed twice")
            series[entry.code] = entry
            composites.append(entry.code)
    for i, raw in enumerate(raw_series):
        entry = _parse_series(raw, f"series[{i}]", geography, problems)
        if entry is not None:
            if entry.code in series:
                problems.append(f"{entry.code}: listed twice")
            series[entry.code] = entry

    # References between entries.
    composite_panels = {s.composite_of for s in series.values() if s.is_composite}
    for s in series.values():
        if s.composite and s.composite not in composite_panels:
            problems.append(
                f"{s.code}: composite = {s.composite!r}, but no [[composite]] "
                f"EI_{s.composite.upper()} is listed"
            )
        for item in s.inputs or ():
            kind, code = item.split(":", 1)
            if kind == "indicator" and code not in series:
                problems.append(
                    f"{s.code}: input {item!r} is not a series in the inventory"
                )
            if kind == "indicator" and code == s.code:
                problems.append(f"{s.code}: a series cannot be its own input")

    if problems:
        raise InventoryRefused(problems)
    return Inventory(series, None, tuple(composites))


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------
def _parse_series(
    raw: Any, where: str, geography: Optional[str], problems: list[str]
) -> Optional[Series]:
    if not isinstance(raw, dict):
        problems.append(f"{where}: not a table")
        return None
    code = raw.get("code")
    if not isinstance(code, str) or not _CODE.match(code):
        problems.append(f"{where}: code must be upper case letters, digits and _")
        return None
    where = code
    before = len(problems)
    _only(raw, _SERIES_KEYS, where, problems)

    source = _choice(raw, "source", SOURCES, where, problems, required=True)
    derived = source == "derived"
    source_code = _text(raw, "source_code", where, problems)
    if derived and source_code is not None:
        problems.append(f"{where}: a derived series has no source_code")
    if source is not None and not derived and source_code is None:
        problems.append(f"{where}: a {source} series needs source_code")

    derivation = _text(raw, "derivation", where, problems)
    derivation_version = _integer(raw, "derivation_version", where, problems, low=1)
    inputs = _inputs(raw, where, problems)
    if derived:
        for key, value in (
            ("derivation", derivation),
            ("derivation_version", derivation_version),
            ("inputs", inputs),
        ):
            if value is None:
                problems.append(f"{where}: a derived series needs {key}")
    else:
        for key in ("derivation", "derivation_version", "inputs"):
            if key in raw:
                problems.append(f"{where}: {key} is for a derived series only")

    licence = _choice(raw, "licence", LICENCES, where, problems, required=True)
    if licence is not None and source is not None and derived != (licence == "derived"):
        problems.append(
            f"{where}: licence {licence!r} does not fit source {source!r}: a derived "
            "series has licence derived, and only it (ADR 0034 §4)"
        )

    composite = _choice(raw, "composite", COMPOSITE_PANELS, where, problems)
    composite_basis = _choice(raw, "composite_basis", COMPOSITE_BASES, where, problems)
    composite_change = _choice(
        raw, "composite_change", COMPOSITE_CHANGES, where, problems
    )
    sign = raw.get("sign")
    if sign is not None and (isinstance(sign, bool) or sign not in (1, -1)):
        problems.append(f"{where}: sign must be 1 or -1")
        sign = None
    if composite is not None:
        for key, value in (
            ("composite_basis", composite_basis),
            ("composite_change", composite_change),
            ("sign", sign),
        ):
            if value is None:
                problems.append(f"{where}: a composite member needs {key}")
    elif composite_basis is not None or composite_change is not None:
        problems.append(
            f"{where}: composite_basis and composite_change go with composite"
        )

    entry_geography = _text(raw, "geography", where, problems) or geography
    if entry_geography is not None and not _GEOGRAPHY.match(entry_geography):
        problems.append(f"{where}: geography must be a two-letter code")

    bounds = _bounds(raw, where, problems)
    release = _release(raw, where, problems)
    release_time = _release_time(raw, where, problems)
    if release_time is not None and release is None:
        problems.append(f"{where}: release_time_et needs release_id")
    lag = _integer(raw, "lag_rule_days", where, problems, low=1)
    if lag is not None and lag % 7:
        problems.append(
            f"{where}: lag_rule_days is {lag}; ADR 0032 §2 rounds it up to a week, "
            "so it is a multiple of 7"
        )
    within = raw.get("published_within_period", False)
    if not isinstance(within, bool):
        problems.append(f"{where}: published_within_period must be true or false")
        within = False
    elif within and source == "derived":
        problems.append(
            f"{where}: published_within_period is for a fetched series; a derived "
            "one is available when its inputs are"
        )
    empirical = _empirical(raw, where, problems)
    dates = _dates(raw, where, problems)
    for key in ("first_obs", "alfred_from"):
        if key in raw:
            _date(raw[key], key, where, problems)
    if "vintages_measured" in raw:
        _integer(raw, "vintages_measured", where, problems, low=0)

    title = _text(raw, "title", where, problems, required=True)
    units = _text(raw, "units", where, problems)
    seasonal = _text(raw, "seasonal_adjustment", where, problems)
    frequency = _choice(raw, "frequency", FREQUENCIES, where, problems, required=True)
    tier = _choice(raw, "tier", TIERS, where, problems, required=True)
    licence_note = _text(raw, "licence_note", where, problems)
    note = _text(raw, "note", where, problems)
    panel = _choice(raw, "panel", PANELS, where, problems, required=True)
    canonical = _text(raw, "canonical", where, problems, required=True)
    if len(problems) > before:
        return None
    return Series(
        code=code,
        source=source,
        source_code=source_code,
        title=title,
        units=units,
        seasonal_adjustment=seasonal,
        frequency=frequency,
        geography=entry_geography,
        tier=tier,
        licence=licence,
        licence_note=licence_note,
        release=release,
        release_time_et=release_time,
        lag_rule_days=lag,
        published_within_period=within,
        bound_low=bounds[0] if bounds else None,
        bound_high=bounds[1] if bounds else None,
        derivation=derivation,
        derivation_version=derivation_version,
        inputs=inputs,
        composite=composite,
        composite_basis=composite_basis,
        composite_change=composite_change,
        sign=sign,
        note=note,
        panel=panel,
        canonical=canonical,
        empirical=empirical,
        **dates,
    )


def _parse_composite(raw: Any, where: str, problems: list[str]) -> Optional[Series]:
    if not isinstance(raw, dict):
        problems.append(f"{where}: not a table")
        return None
    code = raw.get("code")
    match = _COMPOSITE_CODE.match(code) if isinstance(code, str) else None
    if match is None:
        problems.append(
            f"{where}: a composite's code is EI_LEADING, EI_COINCIDENT or EI_LAGGING: "
            "it names the panel it is the composite of"
        )
        return None
    where = code
    before = len(problems)
    _only(raw, _COMPOSITE_KEYS, where, problems)
    title = _text(raw, "title", where, problems, required=True)
    derivation = _text(raw, "derivation", where, problems, required=True)
    base_year = _integer(raw, "base_year", where, problems, low=1900, required=True)
    share = _decimal(raw.get("min_member_share"), "min_member_share", where, problems)
    if share is None:
        problems.append(f"{where}: min_member_share is required")
    elif not (Decimal(0) < share <= Decimal(1)):
        problems.append(f"{where}: min_member_share must be above 0 and at most 1")
    bounds = _bounds(raw, where, problems)
    dates = _dates(raw, where, problems)
    note = _text(raw, "note", where, problems)
    if len(problems) > before:
        return None
    return Series(
        code=code,
        source="derived",
        title=title,
        frequency=COMPOSITE_FREQUENCY,
        geography="US",
        tier=COMPOSITE_TIER,
        licence=COMPOSITE_LICENCE,
        derivation=derivation,
        composite_of=match.group(1).lower(),
        base_year=base_year,
        min_member_share=share,
        bound_low=bounds[0] if bounds else None,
        bound_high=bounds[1] if bounds else None,
        note=note,
        **{k: v for k, v in dates.items() if k != "classification_from"},
    )


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------
def _only(raw: dict, allowed: tuple[str, ...], where: str, problems: list[str]) -> None:
    for key in raw:
        if key not in allowed:
            problems.append(f"{where}: unknown key {key!r}")


def _text(
    raw: dict, key: str, where: str, problems: list[str], *, required: bool = False
) -> Optional[str]:
    value = raw.get(key)
    if value is None:
        if required:
            problems.append(f"{where}: {key} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where}: {key} must be non-empty text")
        return None
    return value


def _choice(
    raw: dict,
    key: str,
    allowed: tuple[str, ...],
    where: str,
    problems: list[str],
    *,
    required: bool = False,
) -> Optional[str]:
    value = raw.get(key)
    if value is None:
        if required:
            problems.append(f"{where}: {key} is required")
        return None
    if value not in allowed:
        problems.append(f"{where}: {key} is {value!r}; one of {', '.join(allowed)}")
        return None
    return value


def _integer(
    raw: dict,
    key: str,
    where: str,
    problems: list[str],
    *,
    low: int,
    required: bool = False,
) -> Optional[int]:
    value = raw.get(key)
    if value is None:
        if required:
            problems.append(f"{where}: {key} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        problems.append(f"{where}: {key} must be a whole number of at least {low}")
        return None
    return value


def _decimal(
    value: Any, key: str, where: str, problems: list[str]
) -> Optional[Decimal]:
    """A number from the file as an exact decimal.

    Text is read as written ("0.25"); a TOML number by its shortest decimal
    spelling (0.1 is 0.1, not the binary fraction nearest it). Write bounds as text
    when exactness matters.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        problems.append(f"{where}: {key} must be a number")
        return None
    try:
        if isinstance(value, str):
            number = Decimal(value.strip())
        elif isinstance(value, (int, float)):
            number = Decimal(repr(value))
        else:
            raise InvalidOperation
    except InvalidOperation:
        problems.append(f"{where}: {key} must be a number")
        return None
    if not number.is_finite():
        problems.append(f"{where}: {key} must be finite")
        return None
    return number


def _bounds(
    raw: dict, where: str, problems: list[str]
) -> Optional[tuple[Decimal, Decimal]]:
    value = raw.get("bounds")
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        problems.append(f"{where}: bounds must be [low, high]")
        return None
    low = _decimal(value[0], "bounds low", where, problems)
    high = _decimal(value[1], "bounds high", where, problems)
    if low is None or high is None:
        return None
    if not low < high:
        problems.append(f"{where}: bounds low must be below high")
        return None
    return low, high


def _inputs(raw: dict, where: str, problems: list[str]) -> Optional[tuple[str, ...]]:
    value = raw.get("inputs")
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        problems.append(f"{where}: inputs must be a non-empty array")
        return None
    out = []
    for item in value:
        kind, _, code = item.partition(":") if isinstance(item, str) else ("", "", "")
        if kind not in INPUT_KINDS or not _CODE.match(code):
            problems.append(
                f"{where}: input {item!r} is not treasury:CODE or indicator:CODE"
            )
            return None
        out.append(item)
    return tuple(out)


def _release(raw: dict, where: str, problems: list[str]) -> Optional[str]:
    value = raw.get("release_id")
    if value is None:
        return None
    text = (
        str(value) if isinstance(value, int) and not isinstance(value, bool) else value
    )
    if not isinstance(text, str) or not _RELEASE_ID.match(text):
        problems.append(f"{where}: release_id must be the source's numeric release id")
        return None
    return text


def _release_time(raw: dict, where: str, problems: list[str]) -> Optional[str]:
    value = raw.get("release_time_et")
    if value is None:
        return None
    if isinstance(value, dt.time) and value.second == 0 and value.tzinfo is None:
        return value.strftime("%H:%M")
    if isinstance(value, str) and _TIME.match(value):
        return value
    problems.append(f'{where}: release_time_et must be "HH:MM", US Eastern')
    return None


def _date(value: Any, key: str, where: str, problems: list[str]) -> Optional[str]:
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    problems.append(f"{where}: {key} must be a date, YYYY-MM-DD")
    return None


def _dates(raw: dict, where: str, problems: list[str]) -> dict[str, Optional[str]]:
    out: dict[str, Optional[str]] = {}
    for key in ("retired_from", "active_from", "classification_from"):
        out[key] = _date(raw[key], key, where, problems) if key in raw else None
    if out["retired_from"] and out["active_from"]:
        if out["retired_from"] <= out["active_from"]:
            problems.append(f"{where}: retired_from must be after active_from")
    return out


def _empirical(raw: dict, where: str, problems: list[str]) -> Optional[dict]:
    value = raw.get("empirical")
    if value is None:
        return None
    if not isinstance(value, dict):
        problems.append(f"{where}: empirical must be a table")
        return None
    _only(value, _EMPIRICAL_KEYS, f"{where}: empirical", problems)
    method = value.get("method")
    if not isinstance(method, str) or not method.strip():
        problems.append(f"{where}: empirical needs its method")
        return None
    for key in ("peaks_median", "troughs_median"):
        number = value.get(key)
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, (int, float))
        ):
            problems.append(f"{where}: empirical {key} must be a number")
    for key in ("peaks_n", "troughs_n"):
        number = value.get(key)
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, int) or number < 0
        ):
            problems.append(f"{where}: empirical {key} must be a count")
    return dict(value)


def evidence_of(empirical: dict) -> dict:
    """An empirical record's evidence: everything but its method."""
    return {k: v for k, v in empirical.items() if k != "method"}
