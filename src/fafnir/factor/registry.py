"""The factor registry file: reading it, hashing a model, planning a sync.

``fu`` owns the definitions of factors and models; fafnir stores them
(``factor.factor_def``, ``factor.model_def``, ``factor.model_factor``,
``factor.index_def``) so a run's manifest can be checked against them and a
reader can see what a model is. ``fu`` exports its registry as one JSON file,
and ``fafnir factor registry sync`` loads it. The file's shape is
``doc/schemas/factor-registry.schema.json``; :func:`parse_registry` enforces the
same rules without a JSON Schema library, plus the ones a schema cannot state
(a position sequence, a hash).

Nothing here touches the database: :func:`plan_sync` takes the stored state as
plain dicts (``fafnir.db.repository.factor_registry_state``) and returns the
writes, or the reasons the file is refused. A dry run prints that plan; a real
run applies exactly it.

The one rule that matters (ADR 0026 §5): a model version that has left ``draft``
never changes. A change that alters outputs is a new version.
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

FACTOR_FAMILIES = (
    "market",
    "industry",
    "style",
    "technical",
    "fundamental",
    "statistical",
)
FACTOR_STATUSES = ("research", "candidate", "active", "deprecated", "retired")
MODEL_FAMILIES = ("barra_xs", "statistical_pca")
#: What a file may say about a model. ``production`` and ``superseded`` are set by
#: fafnir's own commands, never by a sync.
FILE_MODEL_STATUSES = ("draft", "published")
FACTOR_ROLES = ("market", "industry", "style")

_CODE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

#: The factor_def columns a sync writes, in the order the repository binds them.
FACTOR_FIELDS = (
    "name",
    "description",
    "factor_family",
    "definition_ref",
    "definition_version",
    "inputs",
    "lookback_sessions",
    "first_observed_date",
    "status",
)


class RegistryRefused(ValueError):
    """The file is not a registry this fafnir can load. The message names where."""


# ---------------------------------------------------------------------------
# The model hash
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
    NaN and infinities refused. ``fu`` computes the same text: this function and
    its counterpart there are the contract, and each repository's fixture model
    carries a hash both must reproduce.
    """
    return json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def model_document(model: dict) -> dict:
    """What identifies a model version: everything that can change its outputs.

    The family, the start date, the configuration, and the factor list in
    position order with each factor's role, definition version,
    orthogonalization and descriptor weights. Not the name, the version label,
    the status or the index definitions: none of those changes a number.

    A factor's optional fields take their defaults here, so a model whose file
    leaves one out, or writes it as null, hashes as the model that spells the
    default: the hash does not depend on a caller having normalised first.
    """
    return {
        "model_family": model["model_family"],
        "start_date": model["start_date"],
        "config": model["config"],
        "factors": [
            {
                "code": f["code"],
                "role": f["role"],
                "position": f["position"],
                "definition_version": f.get("definition_version") or "",
                "orthogonalize_against": list(f.get("orthogonalize_against") or []),
                "descriptor_weights": f.get("descriptor_weights") or {},
            }
            for f in sorted(model["factors"], key=lambda f: f["position"])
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


def _iso_date(value: str, where: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise RegistryRefused(f"{where}: {value!r} is not a YYYY-MM-DD date") from exc


def _parse_factor(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("code", *FACTOR_FIELDS), where)
    code = _need(raw, "code", str, where)
    if not _CODE.match(code):
        raise RegistryRefused(
            f"{where}: code {code!r} must be lower case letters, digits and "
            "underscores, starting with a letter"
        )
    where = f"factor {code}"
    family = _need(raw, "factor_family", str, where)
    if family not in FACTOR_FAMILIES:
        raise RegistryRefused(
            f"{where}: factor_family {family!r} is not one of "
            f"{', '.join(FACTOR_FAMILIES)}"
        )
    status = _opt(raw, "status", str, "research", where)
    if status not in FACTOR_STATUSES:
        raise RegistryRefused(
            f"{where}: status {status!r} is not one of {', '.join(FACTOR_STATUSES)}"
        )
    lookback = _opt(raw, "lookback_sessions", int, None, where)
    if lookback is not None and lookback < 0:
        raise RegistryRefused(f"{where}: lookback_sessions must be 0 or more")
    first = _opt(raw, "first_observed_date", str, None, where)
    return {
        "code": code,
        "name": _need(raw, "name", str, where),
        "description": _opt(raw, "description", str, "", where),
        "factor_family": family,
        "definition_ref": _opt(raw, "definition_ref", str, "", where),
        "definition_version": _opt(raw, "definition_version", str, "", where),
        "inputs": _opt(raw, "inputs", dict, {}, where),
        "lookback_sessions": lookback,
        "first_observed_date": None if first is None else _iso_date(first, where),
        "status": status,
    }


def _parse_model_factor(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(
        raw,
        (
            "code",
            "role",
            "position",
            "definition_version",
            "orthogonalize_against",
            "descriptor_weights",
        ),
        where,
    )
    code = _need(raw, "code", str, where)
    where = f"{where} ({code})"
    role = _need(raw, "role", str, where)
    if role not in FACTOR_ROLES:
        raise RegistryRefused(
            f"{where}: role {role!r} is not one of {', '.join(FACTOR_ROLES)}"
        )
    against = _opt(raw, "orthogonalize_against", list, [], where)
    if any(not isinstance(c, str) for c in against):
        raise RegistryRefused(f"{where}: orthogonalize_against must list factor codes")
    weights = _opt(raw, "descriptor_weights", dict, {}, where)
    for key, weight in weights.items():
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise RegistryRefused(
                f"{where}: descriptor_weights[{key!r}] must be a number"
            )
    return {
        "code": code,
        "role": role,
        "position": _need(raw, "position", int, where),
        "definition_version": _opt(raw, "definition_version", str, "", where),
        "orthogonalize_against": against,
        "descriptor_weights": weights,
    }


def _parse_index(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise RegistryRefused(f"{where}: must be an object")
    _only(raw, ("factor", "method", "base_date", "base_level"), where)
    method = _need(raw, "method", str, where)
    if not _CODE.match(method):
        raise RegistryRefused(f"{where}: method {method!r} is not a valid name")
    level = _need(raw, "base_level", (int, float), where)
    if not level > 0:
        raise RegistryRefused(f"{where}: base_level must be positive")
    return {
        "factor": _need(raw, "factor", str, where),
        "method": method,
        "base_date": _iso_date(_need(raw, "base_date", str, where), where),
        "base_level": float(level),
    }


def _parse_model(raw: Any, where: str, factor_codes: set[str]) -> dict:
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
            "factors",
            "indices",
        ),
        where,
    )
    name = _need(raw, "name", str, where)
    version = _need(raw, "version", str, where)
    if not _CODE.match(name):
        raise RegistryRefused(f"{where}: name {name!r} is not a valid model name")
    if not _VERSION.match(version):
        raise RegistryRefused(f"{where}: version {version!r} is not a valid version")
    where = f"model {name} version {version}"
    family = _need(raw, "model_family", str, where)
    if family not in MODEL_FAMILIES:
        raise RegistryRefused(
            f"{where}: model_family {family!r} is not one of "
            f"{', '.join(MODEL_FAMILIES)}"
        )
    status = _opt(raw, "status", str, "draft", where)
    if status not in FILE_MODEL_STATUSES:
        raise RegistryRefused(
            f"{where}: status {status!r} is not one of "
            f"{', '.join(FILE_MODEL_STATUSES)} (production is set by fafnir, "
            "never by a registry file)"
        )
    factors = [
        _parse_model_factor(f, f"{where}, factors[{i}]")
        for i, f in enumerate(_need(raw, "factors", list, where))
    ]
    codes = [f["code"] for f in factors]
    if len(set(codes)) != len(codes):
        raise RegistryRefused(f"{where}: a factor is listed twice")
    unknown = sorted(set(codes) - factor_codes)
    if unknown:
        raise RegistryRefused(
            f"{where}: factor{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(unknown)} not in the file's factors"
        )
    # Positions are column numbers in the packed covariance and in Parquet, so
    # they are exactly 0..n-1.
    if sorted(f["position"] for f in factors) != list(range(len(factors))):
        raise RegistryRefused(
            f"{where}: factor positions must be 0 to {len(factors) - 1}, each once"
        )
    if sum(1 for f in factors if f["role"] == "market") > 1:
        raise RegistryRefused(f"{where}: more than one market factor")
    for f in factors:
        bad = [c for c in f["orthogonalize_against"] if c not in codes]
        if bad or f["code"] in f["orthogonalize_against"]:
            raise RegistryRefused(
                f"{where}: {f['code']} is orthogonalized against "
                f"{', '.join(bad) or 'itself'}, which is not another factor of the model"
            )
    indices = [
        _parse_index(x, f"{where}, indices[{i}]")
        for i, x in enumerate(_opt(raw, "indices", list, [], where))
    ]
    keys = [(x["factor"], x["method"]) for x in indices]
    if len(set(keys)) != len(keys):
        raise RegistryRefused(f"{where}: an index is listed twice")
    for x in indices:
        if x["factor"] not in codes:
            raise RegistryRefused(
                f"{where}: index on {x['factor']}, which is not a factor of the model"
            )
    model = {
        "name": name,
        "version": version,
        "model_family": family,
        "start_date": _iso_date(_need(raw, "start_date", str, where), where),
        "status": status,
        "config": _need(raw, "config", dict, where),
        "config_hash": _need(raw, "config_hash", str, where),
        "factors": sorted(factors, key=lambda f: f["position"]),
        "indices": indices,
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


def parse_registry(doc: Any) -> dict:
    """Validate a decoded registry file and return it normalised.

    Every optional field is filled in, dates are ISO strings, model factors are in
    position order. Raises :class:`RegistryRefused` naming the first thing wrong.
    """
    if not isinstance(doc, dict):
        raise RegistryRefused("the registry file must be a JSON object")
    _only(doc, ("registry_version", "generated_by", "factors", "models"), "registry")
    version = _need(doc, "registry_version", int, "registry")
    if version != REGISTRY_VERSION:
        raise RegistryRefused(
            f"registry_version is {version}; this fafnir reads version "
            f"{REGISTRY_VERSION}"
        )
    generated_by = _opt(doc, "generated_by", dict, {}, "registry")
    factors = [
        _parse_factor(f, f"factors[{i}]")
        for i, f in enumerate(_need(doc, "factors", list, "registry"))
    ]
    codes = [f["code"] for f in factors]
    if len(set(codes)) != len(codes):
        seen: set[str] = set()
        twice = sorted({c for c in codes if c in seen or seen.add(c)})
        raise RegistryRefused(f"factor listed twice: {', '.join(twice)}")
    models = [
        _parse_model(m, f"models[{i}]", set(codes))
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
        "factors": factors,
        "models": models,
    }


def load_registry(text: str) -> dict:
    """Decode and validate the text of a registry file."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RegistryRefused(f"not JSON: {exc}") from exc
    return parse_registry(doc)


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

    factors_add: list[dict] = field(default_factory=list)
    factors_update: list[dict] = field(default_factory=list)
    factors_unchanged: int = 0
    #: Stored factors the file does not mention. Left alone: a sync never deletes.
    factors_not_in_file: list[str] = field(default_factory=list)
    models_add: list[dict] = field(default_factory=list)
    #: Draft models whose definition the file changes.
    models_update: list[dict] = field(default_factory=list)
    #: Draft models the file publishes without changing them.
    models_publish: list[dict] = field(default_factory=list)
    models_unchanged: int = 0
    #: (model, index) pairs to insert, and draft models' indexes to re-base.
    indices_add: list[tuple[dict, dict]] = field(default_factory=list)
    indices_update: list[tuple[dict, dict]] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return (
            len(self.factors_add)
            + len(self.factors_update)
            + len(self.models_add)
            + len(self.models_update)
            + len(self.models_publish)
            + len(self.indices_add)
            + len(self.indices_update)
        )

    def summary(self) -> dict:
        """Counts and names, for the command's output."""
        label = "{name} {version}".format
        return {
            "factors": {
                "added": [f["code"] for f in self.factors_add],
                "updated": [f["code"] for f in self.factors_update],
                "unchanged": self.factors_unchanged,
                "not_in_file": list(self.factors_not_in_file),
            },
            "models": {
                "added": [label(**m) for m in self.models_add],
                "updated": [label(**m) for m in self.models_update],
                "published": [label(**m) for m in self.models_publish],
                "unchanged": self.models_unchanged,
            },
            "indices": {
                "added": len(self.indices_add),
                "updated": len(self.indices_update),
            },
            "refusals": list(self.refusals),
        }


def _same_factor(stored: dict, wanted: dict) -> bool:
    for key in FACTOR_FIELDS:
        have = stored.get(key)
        if key == "first_observed_date" and have is not None:
            have = have.isoformat() if hasattr(have, "isoformat") else str(have)
        if have != wanted[key]:
            return False
    return True


def _plan_indices(plan: SyncPlan, model: dict, stored: Optional[dict]) -> None:
    held = {} if stored is None else stored["indices"]
    frozen = stored is not None and stored["status"] != "draft"
    for index in model["indices"]:
        have = held.get((index["factor"], index["method"]))
        if have is None:
            plan.indices_add.append((model, index))
            continue
        base = have["base_date"]
        base = base.isoformat() if hasattr(base, "isoformat") else str(base)
        if base == index["base_date"] and float(have["base_level"]) == float(
            index["base_level"]
        ):
            continue
        if frozen:
            plan.refusals.append(
                f"model {model['name']} version {model['version']} is "
                f"{stored['status']}: its {index['method']} index on "
                f"{index['factor']} is based at {have['base_level']:g} on {base} "
                "and cannot be re-based. A different base is a different index "
                "method name."
            )
        else:
            plan.indices_update.append((model, index))


def plan_sync(registry: dict, state: dict) -> SyncPlan:
    """Compare a parsed registry with the stored one.

    ``state`` is ``{"factors": {code: row}, "models": {(name, version): row}}``
    where a model row carries ``status``, ``config_hash`` and ``indices``
    (``{(factor code, method): row}``), as
    ``fafnir.db.repository.factor_registry_state`` returns it.
    """
    plan = SyncPlan()
    stored_factors = state["factors"]
    for factor in registry["factors"]:
        have = stored_factors.get(factor["code"])
        if have is None:
            plan.factors_add.append(factor)
        elif _same_factor(have, factor):
            plan.factors_unchanged += 1
        else:
            plan.factors_update.append(factor)
    in_file = {f["code"] for f in registry["factors"]}
    plan.factors_not_in_file = sorted(set(stored_factors) - in_file)

    by_hash = {m["config_hash"]: key for key, m in state["models"].items()}
    for model in registry["models"]:
        key = (model["name"], model["version"])
        label = f"model {model['name']} version {model['version']}"
        have = state["models"].get(key)
        other = by_hash.get(model["config_hash"])
        if other is not None and other != key:
            plan.refusals.append(
                f"{label} has the configuration of {other[0]} version {other[1]} "
                f"(config_hash {model['config_hash'][:12]}): the same configuration "
                "is the same model version."
            )
            continue
        if have is None:
            plan.models_add.append(model)
            _plan_indices(plan, model, None)
            continue
        same = have["config_hash"] == model["config_hash"]
        if have["status"] == "draft":
            if not same:
                plan.models_update.append(model)
            elif model["status"] == "published":
                plan.models_publish.append(model)
            else:
                plan.models_unchanged += 1
            _plan_indices(plan, model, have)
            continue
        # The stored version has left draft: it is frozen.
        if not same:
            plan.refusals.append(
                f"{label} is {have['status']} and its configuration cannot change "
                f"(stored config_hash {have['config_hash'][:12]}, the file's "
                f"{model['config_hash'][:12]}). A change that alters outputs is a "
                "new model version (ADR 0026)."
            )
            continue
        if model["status"] == "draft":
            plan.refusals.append(
                f"{label} is {have['status']} here and draft in the file: a "
                "published version does not return to draft."
            )
            continue
        plan.models_unchanged += 1
        _plan_indices(plan, model, have)
    return plan
