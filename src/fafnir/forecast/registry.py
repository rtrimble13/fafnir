"""The forecast registry file: reading it, hashing a model, planning a sync.

norn owns the definitions of series, aggregates, asset classes and model versions;
fafnir stores them (``forecast.series_def``, ``forecast.aggregate_def``,
``forecast.asset_class_def``, ``forecast.model_def``, ``forecast.model_series``) so
a run's manifest can be checked against them and a reader can see what a forecast
is. norn exports its registry as one JSON file (``norn registry export``), and
``fafnir forecast registry sync`` loads it. The file's shape is
``doc/schemas/forecast-registry.schema.json``; :func:`parse_registry` enforces the
same rules without a JSON Schema library, plus the ones a schema cannot state
(ascending horizons, a position sequence, a hash).

Nothing here touches the database: :func:`plan_sync` takes the stored state as
plain dicts (``fafnir.db.repository.forecast_registry_state``) and returns the
writes, or the reasons the file is refused. A dry run prints that plan; a real run
applies exactly it. A sync is all or nothing.

The rules that keep a wrong number out (ADR 0039 §7):

- a model version that has left ``draft`` never changes; a change that alters
  outputs is a new version;
- a status never moves backward (a series from ``active`` to ``candidate``, a
  model from ``published`` to ``draft``, anything out of ``retired``);
- a series that reads fu's outputs names a fu model version fafnir holds;
- a series that the production version of a model names is not retired: it is
  removed in a new version first, and retired once that version is production.

This module copies the factor registry's canonical JSON rather than importing it
(RV14): a change to the factor rule must not move a forecast hash.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

#: The registry file format this fafnir reads.
REGISTRY_VERSION = 1

MODEL_FAMILIES = ("volatility", "return", "cma", "factor_risk", "factor_return")
#: What a file may say about a model. ``production`` and ``superseded`` are set by
#: ``fafnir forecast promote``, never by a sync.
FILE_MODEL_STATUSES = ("draft", "published")
SERIES_ROLES = ("benchmark", "challenger")
TARGETS = ("variance", "return", "quantile", "cma", "covariance", "realized")
LEVELS = ("security", "aggregate", "asset_class", "factor")
UNITS = ("log_return", "variance_per_session", "annual_rate", "monthly_covariance")
CADENCES = ("daily", "month_end")
#: Series statuses in lifecycle order: a status may move only forward along it.
SERIES_STATUSES = ("research", "candidate", "active", "deprecated", "retired")
AGGREGATE_KINDS = ("market", "size_bucket", "sector")
AGGREGATE_WEIGHTINGS = ("cap_prior_close",)
#: Aggregate statuses in lifecycle order: gated until its gate is met, then
#: active, then retired.
AGGREGATE_STATUSES = ("gated", "active", "retired")
CONSTRUCTIONS = ("aggregate", "treasury_curve", "risk_free", "proxy_security")
DURATION_BUCKETS = ("short", "intermediate", "long")
ASSET_CLASS_STATUSES = ("active", "retired")

_CODE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FU_MODEL_REF = re.compile(r"^[a-z][a-z0-9_]{0,62}@[A-Za-z0-9._-]{1,32}$")

#: The series_def columns a sync writes, in the order the repository binds them.
#: ``benchmark`` is the benchmark series' code; the repository resolves its id.
SERIES_FIELDS = (
    "name",
    "description",
    "target",
    "level",
    "method",
    "unit",
    "horizons",
    "stored_horizons",
    "cadence",
    "definition_ref",
    "definition_version",
    "inputs",
    "min_history_sessions",
    "benchmark",
    "fu_model_ref",
    "first_origin",
    "status",
)
#: What a stored row of a series means. Once a published model version names the
#: series, these cannot change: its stored values would then say something else.
SERIES_MEANING = (
    "target",
    "level",
    "method",
    "unit",
    "horizons",
    "stored_horizons",
    "cadence",
)
AGGREGATE_FIELDS = (
    "name",
    "kind",
    "universe",
    "weighting",
    "definition",
    "definition_version",
    "first_date",
    "status",
    "gate",
)
ASSET_CLASS_FIELDS = (
    "name",
    "construction",
    "proxy_aggregate",
    "proxy_security_id",
    "curve_series",
    "duration_bucket",
    "inception_date",
    "first_origin",
    "gap_note",
    "status",
)


class RegistryRefused(ValueError):
    """The file is not a registry this fafnir can load. The message names where."""


# ---------------------------------------------------------------------------
# The model hash (copied from fafnir.factor.registry, not imported: RV14)
# ---------------------------------------------------------------------------
def _canonical_number(value: Any) -> Any:
    """One spelling per number: ``5.0`` and ``5`` are the same number.

    A float with an integral value becomes an int, so a configuration that passes
    through a tool that drops or adds a trailing ``.0`` (JSONB, a YAML reader,
    another language's JSON writer) keeps its hash. Other floats are left for
    ``json`` to write in their shortest round-trip form. Booleans are not numbers.
    """
    if isinstance(value, bool) or not isinstance(value, float):
        return value
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("NaN and infinities have no canonical JSON form")
    return int(value) if value.is_integer() else value


def _canonical_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _canonical_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    return _canonical_number(value)


def canonical_json(value: Any) -> str:
    """``value`` as the one JSON text its hash is taken over.

    Keys sorted, no insignificant whitespace, non-ASCII characters as themselves,
    a number with an integral value written without a fraction (``5.0`` as ``5``),
    NaN and infinities refused. norn computes the same text
    (``norn.artifacts.registry``): this function and its counterpart there are the
    contract, and the example registry's model carries a hash both must reproduce.
    """
    return json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def model_document(model: dict) -> dict:
    """What identifies a model version (ADR 0039 §7; norn ADR 0008 §4).

    The model's name, family, start date, full configuration, and the series
    list in position order with each series' role and the definition version the
    model uses. Not the version label or the status: neither changes a number. A
    series' optional ``definition_version`` hashes as ``""`` whether the file
    leaves it out or writes null.
    """
    return {
        "name": model["name"],
        "model_family": model["model_family"],
        "start_date": model["start_date"],
        "config": model["config"],
        "series": [
            {
                "code": s["code"],
                "role": s["role"],
                "position": s["position"],
                "definition_version": s.get("definition_version") or "",
            }
            for s in sorted(model["series"], key=lambda s: s["position"])
        ],
    }


def config_hash(model: dict) -> str:
    """sha256 of :func:`canonical_json` of :func:`model_document`, UTF-8, hex."""
    text = canonical_json(model_document(model))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------
def _need(obj: dict, key: str, kind: type | tuple, where: str) -> Any:
    if key not in obj:
        raise RegistryRefused(f"{where}: missing {key!r}")
    value = obj[key]
    # bool is an int in Python and never one here.
    if isinstance(value, bool) or not isinstance(value, kind):
        names = kind if isinstance(kind, tuple) else (kind,)
        expected = " or ".join(k.__name__ for k in names)
        raise RegistryRefused(f"{where}: {key!r} must be {expected}")
    return value


def _opt(obj: dict, key: str, kind: type | tuple, default: Any, where: str) -> Any:
    if obj.get(key) is None:
        return default
    return _need(obj, key, kind, where)


def _only(obj: dict, allowed: tuple[str, ...], where: str) -> None:
    extra = sorted(set(obj) - set(allowed))
    if extra:
        raise RegistryRefused(
            f"{where}: unknown key{'s' if len(extra) > 1 else ''} "
            f"{', '.join(repr(k) for k in extra)}"
        )


def _one_of(value: str, allowed: tuple, key: str, where: str) -> str:
    if value not in allowed:
        raise RegistryRefused(
            f"{where}: {key} {value!r} is not one of {', '.join(allowed)}"
        )
    return value


def _code(value: str, key: str, where: str) -> str:
    if not _CODE.match(value):
        raise RegistryRefused(
            f"{where}: {key} {value!r} must be lower case letters, digits and "
            "underscores, starting with a letter"
        )
    return value


def _iso_date(value: str, where: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise RegistryRefused(f"{where}: {value!r} is not a YYYY-MM-DD date") from exc


def _opt_date(obj: dict, key: str, where: str) -> Optional[str]:
    value = _opt(obj, key, str, None, where)
    return None if value is None else _iso_date(value, where)


def _sessions(obj: dict, key: str, where: str) -> list[int]:
    values = _opt(obj, key, list, [], where)
    if any(isinstance(h, bool) or not isinstance(h, int) or h <= 0 for h in values):
        raise RegistryRefused(f"{where}: {key} must list positive session counts")
    if any(a >= b for a, b in zip(values, values[1:])):
        raise RegistryRefused(f"{where}: {key} must be ascending, each once")
    return list(values)


def _parse_series(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("code", *SERIES_FIELDS), where)
    code = _code(_need(raw, "code", str, where), "code", where)
    where = f"series {code}"
    target = _one_of(_need(raw, "target", str, where), TARGETS, "target", where)
    horizons = _sessions(raw, "horizons", where)
    stored = _sessions(raw, "stored_horizons", where)
    if not set(stored) <= set(horizons):
        raise RegistryRefused(
            f"{where}: stored_horizons {stored} are not all among the horizons "
            f"served, {horizons}"
        )
    if target == "realized" and horizons:
        raise RegistryRefused(
            f"{where}: a realized series has no horizons (its window is in its "
            "definition)"
        )
    history = _opt(raw, "min_history_sessions", int, None, where)
    if history is not None and history < 0:
        raise RegistryRefused(f"{where}: min_history_sessions must be 0 or more")
    benchmark = _opt(raw, "benchmark", str, None, where)
    if benchmark is not None:
        _code(benchmark, "benchmark", where)
        if benchmark == code:
            raise RegistryRefused(f"{where}: a series is not its own benchmark")
    fu_ref = _opt(raw, "fu_model_ref", str, None, where)
    if fu_ref is not None and not _FU_MODEL_REF.match(fu_ref):
        raise RegistryRefused(
            f"{where}: fu_model_ref {fu_ref!r} must be NAME@VERSION (us_equity_v1@1)"
        )
    return {
        "code": code,
        "name": _need(raw, "name", str, where),
        "description": _opt(raw, "description", str, "", where),
        "target": target,
        "level": _one_of(_need(raw, "level", str, where), LEVELS, "level", where),
        "method": _code(_need(raw, "method", str, where), "method", where),
        "unit": _one_of(_need(raw, "unit", str, where), UNITS, "unit", where),
        "horizons": horizons,
        "stored_horizons": stored,
        "cadence": _one_of(
            _need(raw, "cadence", str, where), CADENCES, "cadence", where
        ),
        "definition_ref": _opt(raw, "definition_ref", str, "", where),
        "definition_version": _opt(raw, "definition_version", str, "", where),
        "inputs": _opt(raw, "inputs", dict, {}, where),
        "min_history_sessions": history,
        "benchmark": benchmark,
        "fu_model_ref": fu_ref,
        "first_origin": _opt_date(raw, "first_origin", where),
        "status": _one_of(
            _opt(raw, "status", str, "research", where),
            SERIES_STATUSES,
            "status",
            where,
        ),
    }


def _parse_aggregate(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("code", *AGGREGATE_FIELDS), where)
    code = _code(_need(raw, "code", str, where), "code", where)
    where = f"aggregate {code}"
    status = _one_of(
        _opt(raw, "status", str, "active", where),
        AGGREGATE_STATUSES,
        "status",
        where,
    )
    gate = _opt(raw, "gate", str, "", where)
    if status == "gated" and not gate:
        raise RegistryRefused(f"{where}: a gated aggregate says what it waits on")
    return {
        "code": code,
        "name": _need(raw, "name", str, where),
        "kind": _one_of(_need(raw, "kind", str, where), AGGREGATE_KINDS, "kind", where),
        "universe": _need(raw, "universe", str, where),
        "weighting": _one_of(
            _need(raw, "weighting", str, where),
            AGGREGATE_WEIGHTINGS,
            "weighting",
            where,
        ),
        "definition": _need(raw, "definition", dict, where),
        "definition_version": _opt(raw, "definition_version", str, "", where),
        "first_date": _opt_date(raw, "first_date", where),
        "status": status,
        "gate": gate,
    }


def _parse_asset_class(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("code", *ASSET_CLASS_FIELDS), where)
    code = _code(_need(raw, "code", str, where), "code", where)
    where = f"asset class {code}"
    construction = _one_of(
        _need(raw, "construction", str, where),
        CONSTRUCTIONS,
        "construction",
        where,
    )
    aggregate = _opt(raw, "proxy_aggregate", str, None, where)
    security = _opt(raw, "proxy_security_id", int, None, where)
    curve = _opt(raw, "curve_series", list, [], where)
    bucket = _opt(raw, "duration_bucket", str, None, where)
    if any(not isinstance(c, str) or not c for c in curve):
        raise RegistryRefused(f"{where}: curve_series must list series codes")
    if (construction == "aggregate") != (aggregate is not None):
        raise RegistryRefused(
            f"{where}: proxy_aggregate is set exactly when construction is aggregate"
        )
    if (construction == "proxy_security") != (security is not None):
        raise RegistryRefused(
            f"{where}: proxy_security_id is set exactly when construction is "
            "proxy_security"
        )
    if (construction in ("treasury_curve", "risk_free")) != bool(curve):
        raise RegistryRefused(
            f"{where}: curve_series is listed exactly when construction is "
            "treasury_curve or risk_free"
        )
    if (construction == "treasury_curve") != (bucket is not None):
        raise RegistryRefused(
            f"{where}: duration_bucket is set exactly when construction is "
            "treasury_curve"
        )
    if bucket is not None:
        _one_of(bucket, DURATION_BUCKETS, "duration_bucket", where)
    if security is not None and security < 1:
        raise RegistryRefused(f"{where}: proxy_security_id must be a security_id")
    return {
        "code": code,
        "name": _need(raw, "name", str, where),
        "construction": construction,
        "proxy_aggregate": (
            None if aggregate is None else _code(aggregate, "proxy_aggregate", where)
        ),
        "proxy_security_id": security,
        "curve_series": list(curve),
        "duration_bucket": bucket,
        "inception_date": _opt_date(raw, "inception_date", where),
        "first_origin": _opt_date(raw, "first_origin", where),
        "gap_note": _opt(raw, "gap_note", str, "", where),
        "status": _one_of(
            _opt(raw, "status", str, "active", where),
            ASSET_CLASS_STATUSES,
            "status",
            where,
        ),
    }


def _parse_model_series(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("code", "role", "position", "definition_version"), where)
    code = _code(_need(raw, "code", str, where), "code", where)
    where = f"{where} ({code})"
    position = _need(raw, "position", int, where)
    return {
        "code": code,
        "role": _one_of(_need(raw, "role", str, where), SERIES_ROLES, "role", where),
        "position": position,
        "definition_version": _opt(raw, "definition_version", str, "", where),
    }


def _parse_model(raw: Any, where: str, series_codes: set[str]) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(
        raw,
        (
            "name",
            "version",
            "model_family",
            "start_date",
            "status",
            "config",
            "config_hash",
            "series",
        ),
        where,
    )
    name = _need(raw, "name", str, where)
    version = _need(raw, "version", str, where)
    if not _CODE.match(name):
        raise RegistryRefused(f"{where}: name {name!r} is not a valid model name")
    if not _VERSION.match(version):
        raise RegistryRefused(f"{where}: version {version!r} is not a valid version")
    where = f"model {name}@{version}"
    family = _one_of(
        _need(raw, "model_family", str, where),
        MODEL_FAMILIES,
        "model_family",
        where,
    )
    status = _opt(raw, "status", str, "draft", where)
    if status not in FILE_MODEL_STATUSES:
        raise RegistryRefused(
            f"{where}: status {status!r} is not one of "
            f"{', '.join(FILE_MODEL_STATUSES)} (production is set by fafnir "
            "forecast promote, never by a registry file)"
        )
    series = [
        _parse_model_series(s, f"{where}, series[{i}]")
        for i, s in enumerate(_need(raw, "series", list, where))
    ]
    codes = [s["code"] for s in series]
    if len(set(codes)) != len(codes):
        raise RegistryRefused(f"{where}: a series is listed twice")
    unknown = sorted(set(codes) - series_codes)
    if unknown:
        raise RegistryRefused(
            f"{where}: series {', '.join(unknown)} not in the file's series"
        )
    # Positions order the column groups of the wide Parquet files: exactly 0..n-1.
    if sorted(s["position"] for s in series) != list(range(len(series))):
        raise RegistryRefused(
            f"{where}: series positions must be 0 to {len(series) - 1}, each once"
        )
    model = {
        "name": name,
        "version": version,
        "model_family": family,
        "start_date": _iso_date(_need(raw, "start_date", str, where), where),
        "status": status,
        "config": _need(raw, "config", dict, where),
        "config_hash": _need(raw, "config_hash", str, where),
        "series": sorted(series, key=lambda s: s["position"]),
    }
    if not _SHA256.match(model["config_hash"]):
        raise RegistryRefused(f"{where}: config_hash is not a sha256 in lower-case hex")
    try:
        computed = config_hash(model)
    except ValueError as exc:  # NaN or infinity in the configuration
        raise RegistryRefused(f"{where}: {exc}") from exc
    if computed != model["config_hash"]:
        raise RegistryRefused(
            f"{where}: config_hash is {model['config_hash']}, and the model "
            f"document hashes to {computed}. The file and its hash disagree; "
            "export the registry again."
        )
    return model


def _unique(items: list[dict], what: str) -> None:
    codes = [i["code"] for i in items]
    if len(set(codes)) != len(codes):
        seen: set[str] = set()
        twice = sorted({c for c in codes if c in seen or seen.add(c)})
        raise RegistryRefused(f"{what} listed twice: {', '.join(twice)}")


def parse_registry(doc: Any) -> dict:
    """Validate a decoded registry file and return it normalised.

    Every optional field is filled in, dates are ISO strings, model series are in
    position order. Raises :class:`RegistryRefused` naming the first thing wrong.
    References to stored rows (a benchmark, a proxy aggregate, a fu model, a
    security) are checked by :func:`plan_sync`, which sees the database's state.
    """
    if not isinstance(doc, dict):
        raise RegistryRefused("the registry file must be a JSON object")
    _only(
        doc,
        (
            "registry_version",
            "generated_by",
            "series",
            "aggregates",
            "asset_classes",
            "models",
        ),
        "registry",
    )
    version = _need(doc, "registry_version", int, "registry")
    if version != REGISTRY_VERSION:
        raise RegistryRefused(
            f"registry_version is {version}; this fafnir reads version "
            f"{REGISTRY_VERSION}"
        )
    generated_by = _opt(doc, "generated_by", dict, {}, "registry")
    series = [
        _parse_series(s, f"series[{i}]")
        for i, s in enumerate(_need(doc, "series", list, "registry"))
    ]
    _unique(series, "series")
    aggregates = [
        _parse_aggregate(a, f"aggregates[{i}]")
        for i, a in enumerate(_opt(doc, "aggregates", list, [], "registry"))
    ]
    _unique(aggregates, "aggregate")
    classes = [
        _parse_asset_class(a, f"asset_classes[{i}]")
        for i, a in enumerate(_opt(doc, "asset_classes", list, [], "registry"))
    ]
    _unique(classes, "asset class")
    models = [
        _parse_model(m, f"models[{i}]", {s["code"] for s in series})
        for i, m in enumerate(_opt(doc, "models", list, [], "registry"))
    ]
    keys = [(m["name"], m["version"]) for m in models]
    if len(set(keys)) != len(keys):
        raise RegistryRefused("a model version is listed twice")
    hashes = [m["config_hash"] for m in models]
    if len(set(hashes)) != len(hashes):
        raise RegistryRefused(
            "two model versions in the file have the same config_hash: they are "
            "the same model"
        )
    return {
        "registry_version": version,
        "generated_by": generated_by,
        "series": series,
        "aggregates": aggregates,
        "asset_classes": classes,
        "models": models,
    }


def load_registry(text: str) -> dict:
    """Decode and validate the text of a registry file."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RegistryRefused(f"not JSON: {exc}") from exc
    return parse_registry(doc)


def references(registry: dict) -> dict:
    """What the file names outside itself, for the caller to look up before
    :func:`plan_sync`: fu model versions and proxy securities."""
    return {
        "fu_model_refs": sorted(
            {s["fu_model_ref"] for s in registry["series"] if s["fu_model_ref"]}
        ),
        "security_ids": sorted(
            {
                a["proxy_security_id"]
                for a in registry["asset_classes"]
                if a["proxy_security_id"] is not None
            }
        ),
    }


# ---------------------------------------------------------------------------
# Planning a sync
# ---------------------------------------------------------------------------
@dataclass
class SyncPlan:
    """What a sync would write, or why the file is refused.

    ``refusals`` non-empty means nothing is written: a sync is all or nothing.
    Each list holds the normalised file entries to write, so applying the plan
    needs nothing but the plan.
    """

    series_add: list[dict] = field(default_factory=list)
    series_update: list[dict] = field(default_factory=list)
    series_unchanged: int = 0
    #: Stored entries the file does not mention. Left alone: a sync never deletes.
    series_not_in_file: list[str] = field(default_factory=list)
    aggregates_add: list[dict] = field(default_factory=list)
    aggregates_update: list[dict] = field(default_factory=list)
    aggregates_unchanged: int = 0
    asset_classes_add: list[dict] = field(default_factory=list)
    asset_classes_update: list[dict] = field(default_factory=list)
    asset_classes_unchanged: int = 0
    models_add: list[dict] = field(default_factory=list)
    #: Draft models whose definition the file changes.
    models_update: list[dict] = field(default_factory=list)
    #: Draft models the file publishes without changing them.
    models_publish: list[dict] = field(default_factory=list)
    models_unchanged: int = 0
    refusals: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return (
            len(self.series_add)
            + len(self.series_update)
            + len(self.aggregates_add)
            + len(self.aggregates_update)
            + len(self.asset_classes_add)
            + len(self.asset_classes_update)
            + len(self.models_add)
            + len(self.models_update)
            + len(self.models_publish)
        )

    def summary(self) -> dict:
        """Counts and names, for the command's output."""

        def label(m: dict) -> str:
            return f"{m['name']}@{m['version']}"

        return {
            "series": {
                "added": [s["code"] for s in self.series_add],
                "updated": [s["code"] for s in self.series_update],
                "unchanged": self.series_unchanged,
                "not_in_file": list(self.series_not_in_file),
            },
            "aggregates": {
                "added": [a["code"] for a in self.aggregates_add],
                "updated": [a["code"] for a in self.aggregates_update],
                "unchanged": self.aggregates_unchanged,
            },
            "asset_classes": {
                "added": [a["code"] for a in self.asset_classes_add],
                "updated": [a["code"] for a in self.asset_classes_update],
                "unchanged": self.asset_classes_unchanged,
            },
            "models": {
                "added": [label(m) for m in self.models_add],
                "updated": [label(m) for m in self.models_update],
                "published": [label(m) for m in self.models_publish],
                "unchanged": self.models_unchanged,
            },
            "refusals": list(self.refusals),
        }


def _plain(value: Any) -> Any:
    """A stored value as the file spells it: dates as ISO strings."""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    return value


def _differs(stored: dict, wanted: dict, keys: tuple[str, ...]) -> list[str]:
    return [k for k in keys if _plain(stored.get(k)) != wanted[k]]


def _backward(order: tuple, have: str, want: str) -> bool:
    return order.index(want) < order.index(have)


def _plan_series(plan: SyncPlan, registry: dict, state: dict) -> None:
    stored = state["series"]
    in_file = {s["code"] for s in registry["series"]}
    known_refs = set(state["fu_model_refs"])
    # Which non-draft model versions name each stored series.
    named_by: dict[str, list[tuple[str, str, str]]] = {}
    for (name, version), model in state["models"].items():
        if model["status"] == "draft":
            continue
        for code in model["series"]:
            named_by.setdefault(code, []).append((name, version, model["status"]))
    for series in registry["series"]:
        code = series["code"]
        where = f"series {code}"
        bench = series["benchmark"]
        if bench is not None and bench not in in_file and bench not in stored:
            plan.refusals.append(
                f"{where}: its benchmark {bench} is neither in the file nor stored"
            )
            continue
        ref = series["fu_model_ref"]
        if ref is not None and ref not in known_refs:
            plan.refusals.append(
                f"{where}: fu_model_ref {ref} is not a fu model version fafnir "
                "holds (mart.v_factor_model). Sync fu's registry first, or correct "
                "the reference."
            )
            continue
        have = stored.get(code)
        if have is None:
            plan.series_add.append(series)
            continue
        if _backward(SERIES_STATUSES, have["status"], series["status"]):
            plan.refusals.append(
                f"{where} is {have['status']} here and {series['status']} in the "
                "file: a series' status moves only forward "
                f"({' -> '.join(SERIES_STATUSES)})."
            )
            continue
        if series["status"] == "retired" and have["status"] != "retired":
            production = [
                f"{n}@{v}" for n, v, st in named_by.get(code, []) if st == "production"
            ]
            if production:
                plan.refusals.append(
                    f"{where} is named by the production version "
                    f"{', '.join(production)} and cannot be retired: remove it in a "
                    "new model version, promote that version, then retire it "
                    "(ADR 0039 §7)."
                )
                continue
        changed = _differs(have, series, SERIES_FIELDS)
        if not changed:
            plan.series_unchanged += 1
            continue
        frozen = [k for k in changed if k in SERIES_MEANING]
        published = [f"{n}@{v}" for n, v, _ in named_by.get(code, [])]
        if frozen and published:
            plan.refusals.append(
                f"{where} is named by {', '.join(published)}, which left draft, and "
                f"its {', '.join(frozen)} cannot change: stored values would then "
                "mean something else. A different series is a new code."
            )
            continue
        plan.series_update.append(series)
    plan.series_not_in_file = sorted(set(stored) - in_file)


def _plan_aggregates(plan: SyncPlan, registry: dict, state: dict) -> None:
    stored = state["aggregates"]
    for agg in registry["aggregates"]:
        have = stored.get(agg["code"])
        if have is None:
            plan.aggregates_add.append(agg)
            continue
        if _backward(AGGREGATE_STATUSES, have["status"], agg["status"]):
            plan.refusals.append(
                f"aggregate {agg['code']} is {have['status']} here and "
                f"{agg['status']} in the file: an aggregate's status moves only "
                f"forward ({' -> '.join(AGGREGATE_STATUSES)})."
            )
            continue
        if _differs(have, agg, AGGREGATE_FIELDS):
            plan.aggregates_update.append(agg)
        else:
            plan.aggregates_unchanged += 1


def _plan_asset_classes(plan: SyncPlan, registry: dict, state: dict) -> None:
    stored = state["asset_classes"]
    aggregates = {a["code"] for a in registry["aggregates"]} | set(state["aggregates"])
    securities = set(state["security_ids"])
    for ac in registry["asset_classes"]:
        where = f"asset class {ac['code']}"
        if (
            ac["proxy_aggregate"] is not None
            and ac["proxy_aggregate"] not in aggregates
        ):
            plan.refusals.append(
                f"{where}: its proxy aggregate {ac['proxy_aggregate']} is neither "
                "in the file nor stored"
            )
            continue
        if (
            ac["proxy_security_id"] is not None
            and ac["proxy_security_id"] not in securities
        ):
            plan.refusals.append(
                f"{where}: proxy_security_id {ac['proxy_security_id']} is not a "
                "security in core.security"
            )
            continue
        have = stored.get(ac["code"])
        if have is None:
            plan.asset_classes_add.append(ac)
            continue
        if _backward(ASSET_CLASS_STATUSES, have["status"], ac["status"]):
            plan.refusals.append(
                f"{where} is {have['status']} here and {ac['status']} in the file: "
                "a retired asset class stays retired."
            )
            continue
        if _differs(have, ac, ASSET_CLASS_FIELDS):
            plan.asset_classes_update.append(ac)
        else:
            plan.asset_classes_unchanged += 1


def _plan_models(plan: SyncPlan, registry: dict, state: dict) -> None:
    by_hash = {m["config_hash"]: key for key, m in state["models"].items()}
    for model in registry["models"]:
        key = (model["name"], model["version"])
        label = f"model {model['name']}@{model['version']}"
        have = state["models"].get(key)
        other = by_hash.get(model["config_hash"])
        if other is not None and other != key:
            plan.refusals.append(
                f"{label} has the configuration of {other[0]}@{other[1]} "
                f"(config_hash {model['config_hash'][:12]}): the same configuration "
                "is the same model version."
            )
            continue
        if have is None:
            plan.models_add.append(model)
            continue
        same = have["config_hash"] == model["config_hash"]
        if have["status"] == "draft":
            if not same:
                plan.models_update.append(model)
            elif model["status"] == "published":
                plan.models_publish.append(model)
            else:
                plan.models_unchanged += 1
            continue
        # The stored version has left draft: it is frozen.
        if not same:
            plan.refusals.append(
                f"{label} is {have['status']} and cannot change (stored "
                f"config_hash {have['config_hash'][:12]}, the file's "
                f"{model['config_hash'][:12]}). A change that alters outputs is a "
                "new model version (ADR 0039 §7)."
            )
            continue
        # A file says draft or published; production and superseded are fafnir's,
        # and a file that says published of either is the same version.
        if model["status"] == "draft":
            plan.refusals.append(
                f"{label} is {have['status']} here and {model['status']} in the "
                "file: a version that left draft does not return to it."
            )
            continue
        plan.models_unchanged += 1


def plan_sync(registry: dict, state: dict) -> SyncPlan:
    """Compare a parsed registry with the stored one.

    ``state`` is, as ``fafnir.db.repository.forecast_registry_state`` returns it
    with the caller's lookups of :func:`references` added:

    - ``series``, ``aggregates``, ``asset_classes``: stored rows by code, with the
      file's field names (``benchmark`` and ``proxy_aggregate`` as codes);
    - ``models``: by (name, version), each with ``status``, ``config_hash`` and
      ``series`` (the codes it names);
    - ``fu_model_refs``: the fu model versions fafnir holds, ``NAME@VERSION``;
    - ``security_ids``: the referenced proxy securities that exist.
    """
    plan = SyncPlan()
    _plan_aggregates(plan, registry, state)
    _plan_asset_classes(plan, registry, state)
    _plan_series(plan, registry, state)
    _plan_models(plan, registry, state)
    return plan
