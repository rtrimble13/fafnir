"""A regime run artifact as `fu` writes it, read and checked without the database.

ADR 0036 §1 and §3; the contract is ``doc/schemas/regime-manifest.schema.json``,
whose copy the package carries (a test holds the two equal). This module holds an
artifact to everything that needs no database:

- ``manifest.json`` parses and validates against the contract (version 1);
- the run converged: a refused run (``convergence.status`` ``refused``) is never
  loaded (ADR 0036 §1), and carries no file to load;
- the model document hashes to the manifest's ``config_hash`` (the rule in
  ``doc/schemas/README.md``, "The regime model hash"), and names the input the run
  read;
- ``probability.parquet`` and ``parameter.parquet`` exist, match their sha256, row
  counts, column names and Arrow types, and nothing else is in the directory, so a
  smoothed probability, an in-sample path or a projected probability can never come
  in beside them (EI-R15);
- the probability rows are the run's: one per state, each dated with the manifest's
  as-of date and reference month; the parameter rows are the six of the
  specification, in its order.

Whether the probabilities are valid (in [0, 1], summing to 1) is a DQ check, which
the loader runs (``regime_probability_invalid``); whether the input is the one
fafnir would serve as of the run's date is the loader's too
(``regime_input_mismatch``). Nothing here writes anything.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Optional

from fafnir.factor.artifact import sha256_file
from fafnir.factor.registry import canonical_json

#: The regime manifest contract versions this fafnir loads.
CONTRACT_VERSIONS = (1, 2)
#: The model's states, in the order the contract fixes (fu ADR 0012, decision 5).
STATES = ("contraction", "expansion")
#: The estimated parameters, in the order parameter.parquet holds them.
PARAMETERS = (
    "mu_contraction",
    "mu_expansion",
    "sigma_contraction",
    "sigma_expansion",
    "p_contraction_stay",
    "p_expansion_stay",
)
#: The two files of a converged run (the contract's ``$defs/output``).
DATASETS = ("probability", "parameter")
#: What every read of these rows says about them (ADR 0036 §6).
LABEL = "filtered probability; not a forecast"


class RegimeArtifactInvalid(ValueError):
    """The artifact is not one this fafnir loads. The message says where.

    ``fafnir regime load`` exits 3 on it: nothing has been written."""


def manifest_schema() -> dict:
    """The regime manifest's JSON Schema, from the package's copy of doc/schemas."""
    text = resources.files("fafnir.regime.schemas").joinpath(
        "regime-manifest.schema.json"
    )
    return json.loads(text.read_text("utf-8"))


def regime_config_hash(document: dict) -> str:
    """The regime model hash: the sha256 of the canonical JSON of the model document
    (``doc/schemas/README.md``; fu's ``fu.artifacts.registry.regime_config_hash``)."""
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def input_digest(rows: list[tuple[date, Optional[str]]]) -> str:
    """The input digest (``doc/schemas/README.md``, "The input digest"): the sha256
    of the canonical JSON of ``[[obs_date, value_exact], ...]`` in date order, the
    value as fafnir's decimal text (``None`` where a row has none)."""
    body = [[d.isoformat(), text] for d, text in sorted(rows, key=lambda r: r[0])]
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Probability:
    state: str
    probability: float


@dataclass(frozen=True)
class Parameter:
    parameter: str
    estimate: float
    standard_error: Optional[float]


@dataclass
class RegimeArtifact:
    """A verified regime run artifact. Build it with :func:`open_regime_artifact`."""

    root: Path
    manifest: dict
    manifest_sha256: str
    probabilities: list[Probability]
    parameters: list[Parameter]

    @property
    def run_id(self) -> str:
        return str(self.manifest["run_id"])

    @property
    def run_type(self) -> str:
        return str(self.manifest["run_type"])

    @property
    def as_of(self) -> date:
        return date.fromisoformat(self.manifest["as_of"])

    @property
    def reference_month(self) -> date:
        return date.fromisoformat(self.manifest["reference_month"])

    @property
    def model(self) -> dict:
        return self.manifest["model"]

    @property
    def label(self) -> str:
        return f"{self.model['name']}@{self.model['version']}"

    @property
    def input(self) -> dict:
        return self.manifest["input"]

    def parameters_record(self) -> dict:
        """The parameters as stored in ``core.regime_run.parameters``."""
        return {
            p.parameter: {"estimate": p.estimate, "standard_error": p.standard_error}
            for p in self.parameters
        }


def _validate_schema(manifest: Any) -> None:
    import jsonschema

    validator = jsonschema.Draft202012Validator(manifest_schema())
    errors = sorted(validator.iter_errors(manifest), key=lambda e: list(e.path))
    if errors:
        shown = "; ".join(
            f"{'/'.join(str(p) for p in e.path) or '(top)'}: {e.message}"
            for e in errors[:5]
        )
        more = f" (and {len(errors) - 5} more)" if len(errors) > 5 else ""
        raise RegimeArtifactInvalid(
            f"manifest.json does not match the regime contract: {shown}{more}"
        )


def _months_between(earlier: date, later: date) -> int:
    return (later.year - earlier.year) * 12 + later.month - earlier.month


def _check_manifest(m: dict) -> None:
    """The rules the schema cannot say, said plainly."""
    status = m["convergence"]["status"]
    if status != "converged":
        conv = m["convergence"]
        raise RegimeArtifactInvalid(
            f"run {m['run_id']} did not converge ({conv.get('reason')}: "
            f"{conv.get('detail')}); a refused run is never loaded (ADR 0036 §1)"
        )
    document = m["model"]["document"]
    recomputed = regime_config_hash(document)
    if recomputed != m["model"]["config_hash"]:
        raise RegimeArtifactInvalid(
            f"model {m['model']['name']}@{m['model']['version']}: the document hashes "
            f"to {recomputed}, not the manifest's config_hash "
            f"{m['model']['config_hash']}"
        )
    if document["name"] != m["model"]["name"]:
        raise RegimeArtifactInvalid(
            f"the model document names {document['name']!r}, the manifest "
            f"{m['model']['name']!r}"
        )
    want = document["input"]
    got = m["input"]
    for key in ("code", "derivation_version", "transform"):
        if want[key] != got[key]:
            raise RegimeArtifactInvalid(
                f"input.{key} is {got[key]!r}, the model document's is {want[key]!r}"
            )
    as_of = date.fromisoformat(m["as_of"])
    reference = date.fromisoformat(m["reference_month"])
    if reference >= as_of:
        raise RegimeArtifactInvalid(
            f"reference_month {reference} is not before as_of {as_of}"
        )
    if m["input"]["last_month"] != m["reference_month"]:
        raise RegimeArtifactInvalid(
            f"reference_month {m['reference_month']} is not the input's last month "
            f"{m['input']['last_month']}"
        )
    if m["window"]["last_month"] != m["reference_month"]:
        raise RegimeArtifactInvalid(
            f"the window ends {m['window']['last_month']}, not at the reference month "
            f"{m['reference_month']} (an expanding window ends at T)"
        )
    age = _months_between(reference, as_of.replace(day=1))
    if m["reference_age_months"] != age:
        raise RegimeArtifactInvalid(
            f"reference_age_months is {m['reference_age_months']}; {reference} is "
            f"{age} month(s) before {as_of}"
        )
    first = m["inputs"][0] if m["inputs"] else None
    if first is None or first.get("read") != "panel_indicators":
        raise RegimeArtifactInvalid(
            "inputs[0] is not the input's panel_indicators read (the contract puts "
            "it first)"
        )


def _read_rows(path: Path, columns: list[str]) -> list[dict]:
    import pyarrow.parquet as pq

    return pq.read_table(path, columns=columns).to_pylist()


def _check_files(root: Path, m: dict) -> dict[str, Path]:
    import pyarrow.parquet as pq

    found: dict[str, Path] = {}
    for entry in m["outputs"]:
        rel, dataset = entry["path"], entry["dataset"]
        where = f"outputs[{rel}]"
        if rel != f"{dataset}.parquet" or dataset in found:
            raise RegimeArtifactInvalid(f"{where}: {dataset} is one {dataset}.parquet")
        path = root / rel
        if not path.is_file():
            raise RegimeArtifactInvalid(f"{where}: no such file")
        digest = sha256_file(path)
        if digest != entry["sha256"]:
            raise RegimeArtifactInvalid(
                f"{where}: sha256 {digest} is not the manifest's"
            )
        pf = pq.ParquetFile(path)
        columns = [(f.name, str(f.type)) for f in pf.schema_arrow]
        declared = [(c["name"], c["type"]) for c in entry["columns"]]
        if columns != declared:
            raise RegimeArtifactInvalid(
                f"{where}: the columns are {columns}, the manifest says {declared}"
            )
        if pf.metadata.num_rows != entry["row_count"]:
            raise RegimeArtifactInvalid(
                f"{where}: {pf.metadata.num_rows} rows, the manifest says "
                f"{entry['row_count']}"
            )
        found[dataset] = path
    if set(found) != set(DATASETS):
        raise RegimeArtifactInvalid(
            f"a converged run has {' and '.join(DATASETS)}; this one lists "
            f"{sorted(found) or 'none'}"
        )
    expected = {"manifest.json", *(p.name for p in found.values())}
    stray = sorted(
        rel
        for rel in (p.relative_to(root).as_posix() for p in root.rglob("*"))
        if rel not in expected
    )
    if stray:
        raise RegimeArtifactInvalid(
            f"{stray[0]}: not a file the manifest lists ({len(stray)} such); a "
            "regime artifact holds its two files and the manifest, never a smoothed, "
            "in-sample or projected probability (ADR 0036 §3, EI-R15)"
        )
    return found


def _probabilities(path: Path, m: dict) -> list[Probability]:
    rows = _read_rows(path, ["as_of", "reference_month", "state", "probability"])
    as_of = date.fromisoformat(m["as_of"])
    reference = date.fromisoformat(m["reference_month"])
    for r in rows:
        if r["as_of"] != as_of or r["reference_month"] != reference:
            raise RegimeArtifactInvalid(
                f"probability.parquet: a row for {r['reference_month']} as of "
                f"{r['as_of']}; a run carries its reference month {reference} as of "
                f"{as_of} alone, never an in-sample path (ADR 0036 §2)"
            )
    states = tuple(r["state"] for r in rows)
    if states != STATES:
        raise RegimeArtifactInvalid(
            f"probability.parquet: states {list(states)}, the contract's are "
            f"{list(STATES)} in that order"
        )
    return [Probability(r["state"], r["probability"]) for r in rows]


def _parameters(path: Path) -> list[Parameter]:
    rows = _read_rows(path, ["parameter", "estimate", "standard_error"])
    names = tuple(r["parameter"] for r in rows)
    if names != PARAMETERS:
        raise RegimeArtifactInvalid(
            f"parameter.parquet: parameters {list(names)}, the contract's are "
            f"{list(PARAMETERS)} in that order"
        )
    out = []
    for r in rows:
        estimate = r["estimate"]
        if estimate is None or not math.isfinite(estimate):
            raise RegimeArtifactInvalid(
                f"parameter.parquet: {r['parameter']} has no finite estimate"
            )
        se = r["standard_error"]
        if se is not None and not (math.isfinite(se) and se >= 0):
            raise RegimeArtifactInvalid(
                f"parameter.parquet: {r['parameter']}'s standard error is {se}"
            )
        out.append(Parameter(r["parameter"], float(estimate), se))
    return out


def open_regime_artifact(directory: Path | str) -> RegimeArtifact:
    """Read and verify the artifact at ``directory``; raise
    :class:`RegimeArtifactInvalid`."""
    root = Path(directory).resolve()
    if not root.is_dir():
        raise RegimeArtifactInvalid(f"{directory}: not a directory")
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise RegimeArtifactInvalid(f"{root.name}: no manifest.json")
    raw = manifest_path.read_bytes()
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegimeArtifactInvalid(f"manifest.json is not JSON: {exc}") from exc
    if isinstance(manifest, dict) and manifest.get("kind") not in (None, "regime"):
        raise RegimeArtifactInvalid(
            f"manifest.json is a {manifest.get('kind')!r} manifest; a factor run "
            "loads with `fafnir factor load`"
        )
    _validate_schema(manifest)
    if manifest["contract_version"] not in CONTRACT_VERSIONS:
        raise RegimeArtifactInvalid(
            f"contract_version {manifest['contract_version']} is not one this fafnir "
            f"loads ({', '.join(map(str, CONTRACT_VERSIONS))})"
        )
    _check_manifest(manifest)
    files = _check_files(root, manifest)
    return RegimeArtifact(
        root=root,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        probabilities=_probabilities(files["probability"], manifest),
        parameters=_parameters(files["parameter"]),
    )
