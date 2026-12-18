"""A run artifact as norn writes it, read and checked without the database.

ADR 0039 §1 fixes the layout and §2 the manifest; this module holds the loader to
both before anything is staged (§3, step 1, the part that needs no registry):

- ``manifest.json`` parses and validates against the manifest schema
  (``doc/schemas/forecast-manifest.schema.json``; the package carries a copy that a
  test holds equal), and its ``contract_version`` is one this fafnir reads (1);
- the origins are ascending and span exactly ``date_from`` to ``date_to``;
- every file the manifest lists exists inside the artifact and matches its sha256,
  row count, column names, Arrow types and Parquet encodings (dictionary encoding
  off in every column, BYTE_STREAM_SPLIT on every float, zstd; ADR 0038 §4), and the
  origins it claims, each of which is one of the run's;
- a security-level file sits under its dataset, its ``year=`` and, for a model's
  dataset, ``model=<name>.<version>`` of the manifest's model, and is named
  ``<run_id>.parquet``, so two runs' files can never collide in the store; a small
  table is ``<dataset>.parquet`` at the top; every row carries the run's id;
- nothing else is in the directory, so a file the manifest does not vouch for is
  never staged.

What needs the registry or the calendar (the model's hash and status, its series,
the securities, the sessions) is checked by the loader
(:mod:`fafnir.ingest.forecasts`). Nothing here writes anything.

Copied from :mod:`fafnir.factor.artifact`, not shared with it (ADR 0039 §6): only
:func:`fafnir.factor.artifact.sha256_file` is imported.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Optional

from fafnir.factor.artifact import sha256_file

__all__ = [
    "Artifact",
    "ArtifactInvalid",
    "OutputFile",
    "open_artifact",
    "manifest_schema",
    "sha256_file",
]

#: The manifest contract versions this fafnir loads (ADR 0039 §2).
CONTRACT_VERSIONS = (1,)

#: The security-level datasets this fafnir loads into the store (ADR 0038 §2).
#: ``security_realized`` and ``security_target`` are the realized set's (model
#: null); the other three are a model version's.
STORE_DATASETS = (
    "security_realized",
    "security_target",
    "security_state",
    "security_monthend",
    "security_param",
)
MODEL_DATASETS = ("security_state", "security_monthend", "security_param")

#: The scoring outputs norn score writes (VM-A8, fafnir#363): the security targets
#: go to the store, the rest are small tables loaded into ``forecast.<dataset>``.
TARGET_DATASETS = ("security_target", "aggregate_target", "pending_target")
#: The small tables a compute run writes (a CMA model's run, norn methodology §8),
#: loaded into ``forecast.<dataset>`` for the origins the run is designated for.
COMPUTE_SMALL_DATASETS = (
    "aggregate_forecast",
    "cma",
    "cma_implied",
    "asset_class_covariance",
)
SMALL_DATASETS = (
    "aggregate_target",
    "pending_target",
    "accuracy",
    "diagnostic",
    *COMPUTE_SMALL_DATASETS,
)
#: What only a score run (a manifest with a ``purpose``) may write. ``diagnostic``
#: is not here: a compute run may carry its own.
SCORE_DATASETS = ("security_target", "aggregate_target", "pending_target", "accuracy")

#: The datasets whose dates must each be one of the run's origins. A target, a
#: pending target or an accuracy row is dated by the origin it scores, which an
#: earlier run made (norn's datasets.py, ``origins=False``).
ORIGIN_DATED = (
    "security_realized",
    "security_state",
    "security_monthend",
    "security_param",
    "diagnostic",
    *COMPUTE_SMALL_DATASETS,
)
#: The datasets whose date may be null: a whole-run diagnostic has no origin. A
#: file with no dated row spans the run's origins, as norn writes it.
NULLABLE_DATE = ("diagnostic",)

#: Datasets the contract defines that this fafnir does not load yet: the daily state
#: and the fits of the aggregates, which only a volatility run that walks the
#: aggregates writes (norn ADR 0008's decision 3). norn writes neither, so there is
#: no artifact of theirs to test a load against. A manifest that lists one is
#: refused whole (exit 3), never loaded in part.
NOT_LOADED_YET = {
    "param": "a us_vol_v1 run that walks the aggregates (norn ADR 0008)",
    "aggregate_state": "a us_vol_v1 run that walks the aggregates (norn ADR 0008)",
}

#: The column a dataset's rows are dated by: the origin, or for parameters the
#: refit (the origin the fit was made at).
DATE_COLUMN = {
    "security_realized": "origin_date",
    "security_target": "origin_date",
    "security_state": "origin_date",
    "security_monthend": "origin_date",
    "security_param": "refit_date",
    "aggregate_target": "origin_date",
    "pending_target": "origin_date",
    "accuracy": "origin_month",
    "diagnostic": "origin_date",
    "aggregate_forecast": "origin_date",
    "cma": "origin_date",
    "cma_implied": "origin_date",
    "asset_class_covariance": "origin_date",
}

#: The columns every row of a dataset must have, non-null. Every other column may
#: be null: a value norn refused, or one a method does not have, is null by contract.
KEY_COLUMNS = {
    "security_realized": ("security_id", "origin_date", "run_id"),
    "security_state": ("security_id", "origin_date", "input_dq", "run_id"),
    "security_monthend": (
        "security_id",
        "origin_date",
        "series_code",
        "horizon_sessions",
        "run_id",
    ),
    "security_param": (
        "security_id",
        "series_code",
        "refit_date",
        "training_end",
        "run_id",
    ),
    "security_target": (
        "security_id",
        "origin_date",
        "horizon_sessions",
        "matured_on",
        "pending",
        "run_id",
    ),
    "aggregate_target": (
        "level",
        "entity_code",
        "origin_date",
        "horizon_sessions",
        "matured_on",
        "pending",
        "run_id",
    ),
    "pending_target": (
        "security_id",
        "origin_date",
        "horizon_sessions",
        "delisting_date",
        "reason",
        "run_id",
    ),
    "accuracy": (
        "series_code",
        "horizon_sessions",
        "level",
        "slice",
        "origin_month",
        "measure",
        "provenance",
        "n",
        "n_pending",
        "n_refused",
        "n_flagged_input",
        "complete_through",
        "run_id",
    ),
    "diagnostic": ("scope", "name", "breached", "run_id"),
    # The compute run's small tables (norn's datasets.py: each key, and the columns
    # it holds non-null).
    "aggregate_forecast": (
        "series_code",
        "level",
        "entity_code",
        "origin_date",
        "horizon_sessions",
        "variance",
        "input_dq",
        "flags",
        "run_id",
    ),
    "cma": (
        "series_code",
        "asset_class_code",
        "origin_date",
        "horizon_sessions",
        "statistic",
        "value",
        "assumptions",
        "run_id",
    ),
    "cma_implied": (
        "series_code",
        "asset_class_code",
        "origin_date",
        "reference_weight",
        "in_matrix",
        "delta",
        "run_id",
    ),
    "asset_class_covariance": (
        "series_code",
        "origin_date",
        "position",
        "row_class_code",
        "col_class_code",
        "value",
        "n_classes",
        "n_months",
        "psd_min_eig",
        "run_id",
    ),
}

#: The columns a dataset's rows may hold, beside its key columns, which the loader
#: reads by name. A small table's columns are its ``forecast.<dataset>`` table's.
OTHER_COLUMNS = {
    "security_target": (
        "realized_log_return",
        "realized_variance",
        "pending_reason",
        "delisting_return_source",
    ),
    "aggregate_target": (
        "realized_log_return",
        "realized_variance",
        "pending_reason",
        "n_members",
        "n_members_pending",
    ),
    "pending_target": (),
    "accuracy": ("entity_code", "value"),
    "diagnostic": (
        "series_code",
        "origin_date",
        "level",
        "entity_code",
        "value",
        "threshold",
    ),
    "aggregate_forecast": ("long_run_variance", "blend_weight"),
    "cma": (),
    "cma_implied": ("weight", "implied_excess"),
    "asset_class_covariance": ("shrinkage",),
}

#: Parquet's dictionary encodings, refused in every column (ADR 0038 §4).
DICTIONARY_ENCODINGS = frozenset({"PLAIN_DICTIONARY", "RLE_DICTIONARY"})
#: The Arrow types of a float column, which must be BYTE_STREAM_SPLIT.
FLOAT_TYPES = ("float", "double", "halffloat")

_MODEL_PATH = re.compile(
    r"^(?P<dataset>[a-z_]+)/model=(?P<token>[^/]+)/year=(?P<year>[0-9]{4})/"
    r"(?P<name>[^/]+)$"
)
_REALIZED_PATH = re.compile(
    r"^(?P<dataset>[a-z_]+)/year=(?P<year>[0-9]{4})/(?P<name>[^/]+)$"
)
_SMALL_PATH = re.compile(r"^(?P<dataset>[a-z_]+)\.parquet$")


class ArtifactInvalid(ValueError):
    """The artifact is not one this fafnir can load. The message says where.

    ``fafnir forecast load`` exits 3 on it (ADR 0039 §3): nothing has been staged.
    """


def manifest_schema() -> dict:
    """The manifest's JSON Schema, from the package's copy of doc/schemas."""
    text = resources.files("fafnir.forecast.schemas").joinpath(
        "forecast-manifest.schema.json"
    )
    return json.loads(text.read_text("utf-8"))


@dataclass(frozen=True)
class OutputFile:
    """One file the manifest lists, as it was verified on disk."""

    dataset: str
    path: str  # relative to the artifact directory, as the manifest writes it
    abspath: Path
    sha256: str
    row_count: int
    date_from: date
    date_to: date
    columns: tuple[tuple[str, str, str], ...]  # (name, Arrow type, encoding)
    year: Optional[int]  # None for a small table

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c[0] for c in self.columns)

    @property
    def basename(self) -> str:
        return Path(self.path).name


@dataclass
class Artifact:
    """A verified run artifact. Build it with :func:`open_artifact`."""

    root: Path
    manifest: dict
    manifest_sha256: str
    outputs: list[OutputFile]

    @property
    def run_id(self) -> str:
        return str(self.manifest["run_id"])

    @property
    def run_type(self) -> str:
        return str(self.manifest["run_type"])

    @property
    def model(self) -> Optional[dict]:
        return self.manifest["model"]

    @property
    def purpose(self) -> Optional[str]:
        """``score`` or ``rescore_pending`` for a run of norn score; None for a
        compute run (contract 1's amendment of 2026-12-16)."""
        return self.manifest.get("purpose")

    @property
    def label(self) -> Optional[str]:
        """``<name>.<version>``, as the file paths write the model; None for the
        realized set."""
        m = self.model
        return None if m is None else f"{m['name']}.{m['version']}"

    @property
    def origins(self) -> list[date]:
        return [date.fromisoformat(d) for d in self.manifest["origins"]["dates"]]

    @property
    def date_from(self) -> date:
        return date.fromisoformat(self.manifest["origins"]["date_from"])

    @property
    def date_to(self) -> date:
        return date.fromisoformat(self.manifest["origins"]["date_to"])

    def files(self, dataset: str) -> list[OutputFile]:
        """The dataset's files, in year order."""
        return sorted(
            (o for o in self.outputs if o.dataset == dataset), key=lambda o: o.year
        )


def _validate_schema(manifest) -> None:
    import jsonschema

    validator = jsonschema.Draft202012Validator(manifest_schema())
    errors = sorted(validator.iter_errors(manifest), key=lambda e: list(e.path))
    if errors:
        shown = "; ".join(
            f"{'/'.join(str(p) for p in e.path) or '(top)'}: {e.message}"
            for e in errors[:5]
        )
        more = f" (and {len(errors) - 5} more)" if len(errors) > 5 else ""
        raise ArtifactInvalid(f"manifest.json does not match the schema: {shown}{more}")


def _encodings(path: Path, where: str) -> list[str]:
    """Each column's data encoding as written, read from every row group's metadata.

    Refused: a dictionary encoding in any column (ADR 0038 §4), a column written
    with more than one data encoding, a float column that is not BYTE_STREAM_SPLIT,
    and a compression other than zstd. ``RLE`` alone is a boolean's data encoding;
    beside another it is the definition levels' and is not the data's.
    """
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(path)
    schema = pf.schema_arrow
    meta = pf.metadata
    out = []
    for i, field in enumerate(schema):
        seen: set[str] = set()
        for g in range(meta.num_row_groups):
            col = meta.row_group(g).column(i)
            used = set(col.encodings)
            if used & DICTIONARY_ENCODINGS:
                raise ArtifactInvalid(
                    f"{where}: column {field.name} is dictionary-encoded "
                    f"({', '.join(sorted(used))}); dictionary encoding is off in "
                    "every column (fafnir ADR 0038 §4)"
                )
            if col.compression != "ZSTD":
                raise ArtifactInvalid(
                    f"{where}: column {field.name} is compressed {col.compression}, "
                    "not ZSTD (fafnir ADR 0038 §4)"
                )
            data = used - {"RLE"} if used != {"RLE"} else used
            seen |= data
        if len(seen) > 1:
            raise ArtifactInvalid(
                f"{where}: column {field.name} is written {sorted(seen)}, more than "
                "one encoding"
            )
        encoding = next(iter(seen)) if seen else "PLAIN"
        if str(field.type) in FLOAT_TYPES and encoding != "BYTE_STREAM_SPLIT":
            raise ArtifactInvalid(
                f"{where}: float column {field.name} is {encoding}, not "
                "BYTE_STREAM_SPLIT (fafnir ADR 0038 §4)"
            )
        out.append(encoding)
    return out


def _read_file(
    path: Path,
    dataset: str,
    run_id: str,
    where: str,
    span: tuple[date, date],
) -> tuple[int, tuple[tuple[str, str, str], ...], date, date, set[date]]:
    """Rows, (name, type, encoding) columns, the date range and the dates of one
    file, read from the data itself: the footer's statistics are optional, and a
    range the loader trusts has to be the data's. Every key column is present, no
    column is one the dataset does not have, and every row carries the run's id and
    is dated (a whole-run diagnostic excepted: a file with no dated row spans the
    run's origins, ``span``)."""
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(path)
    schema = pf.schema_arrow
    encodings = _encodings(path, where)
    columns = tuple(
        (f.name, str(f.type), e) for f, e in zip(schema, encodings, strict=True)
    )
    rows = pf.metadata.num_rows
    missing = [c for c in KEY_COLUMNS[dataset] if c not in schema.names]
    if missing:
        raise ArtifactInvalid(f"{where}: no {missing[0]} column")
    if dataset in OTHER_COLUMNS:
        known = set(KEY_COLUMNS[dataset]) | set(OTHER_COLUMNS[dataset])
        extra = [c for c in schema.names if c not in known]
        if extra:
            raise ArtifactInvalid(
                f"{where}: column {extra[0]!r} is not one of {dataset}'s"
            )
    if rows == 0:
        raise ArtifactInvalid(f"{where}: no rows")
    datecol = DATE_COLUMN[dataset]
    table = pq.read_table(path, columns=[datecol, "run_id"])
    dates = table.column(datecol)
    if dates.null_count and dataset not in NULLABLE_DATE:
        raise ArtifactInvalid(f"{where}: {dates.null_count} row(s) with no {datecol}")
    ids = pc.unique(table.column("run_id")).to_pylist()
    if ids != [run_id]:
        other = next((i for i in ids if i != run_id), None)
        raise ArtifactInvalid(
            f"{where}: rows carry run_id {other!r}, not the manifest's {run_id}"
        )
    distinct = {d for d in pc.unique(dates).to_pylist() if d is not None}
    if not distinct:
        return rows, columns, span[0], span[1], distinct
    lo, hi = pc.min_max(dates).values()
    return rows, columns, lo.as_py(), hi.as_py(), distinct


def _store_name(
    entry: dict, run_id: str, token: Optional[str], where: str
) -> Optional[int]:
    """The year of a file's path, which must be its dataset's layout under the
    model's token (a model's dataset) and named after the run; None for a small
    table, which is ``<dataset>.parquet``."""
    rel, dataset = entry["path"], entry["dataset"]
    if dataset in SMALL_DATASETS:
        m = _SMALL_PATH.match(rel)
        if m is None or m.group("dataset") != dataset:
            raise ArtifactInvalid(f"{where}: a {dataset} table is {dataset}.parquet")
        if entry["year"] is not None:
            raise ArtifactInvalid(f"{where}: a small table has no year")
        return None
    if dataset in MODEL_DATASETS:
        m = _MODEL_PATH.match(rel)
        if m is None or m.group("token") != token:
            raise ArtifactInvalid(
                f"{where}: a {dataset} file of this run is under "
                f"{dataset}/model={token}/year=YYYY/"
            )
    else:
        m = _REALIZED_PATH.match(rel)
        if m is None:
            raise ArtifactInvalid(f"{where}: not {dataset}/year=YYYY/<run_id>.parquet")
    if m.group("dataset") != dataset:
        raise ArtifactInvalid(f"{where}: not under {dataset}/")
    if m.group("name") != f"{run_id}.parquet":
        # Its store path keeps the name (ADR 0038 §2), so two runs' files of one
        # year can never collide.
        raise ArtifactInvalid(
            f"{where}: a security-level file is named after its run, {run_id}.parquet"
        )
    year = int(m.group("year"))
    if entry["year"] != year:
        raise ArtifactInvalid(f"{where}: year {entry['year']}, the path says {year}")
    return year


def _check_purpose(manifest: dict, outputs: list[OutputFile]) -> None:
    """A scoring output comes from norn score, whose manifest states its purpose;
    a score run's model run names the runs it scored (contract 1's amendment of
    2026-12-16). The schema already holds a run with a purpose to the scoring
    datasets, and a model's run away from the target datasets."""
    purpose = manifest.get("purpose")
    scored = sorted({o.dataset for o in outputs if o.dataset in SCORE_DATASETS})
    if purpose is None and scored:
        raise ArtifactInvalid(
            f"outputs: {scored[0]} is a scoring output, and the manifest states no "
            "purpose; only norn score writes it, with purpose score or "
            "rescore_pending"
        )
    if purpose is None:
        return
    if not outputs:
        raise ArtifactInvalid("outputs: a score run with no output")
    runs = [i for i in manifest["inputs"] if i.get("read") == "norn_run"]
    if manifest["model"] is None and runs:
        raise ArtifactInvalid(
            "inputs: a score run's targets are model-independent and name no "
            "norn_run; the model's accuracy run does"
        )
    if manifest["model"] is not None:
        if any(o.dataset == "accuracy" for o in outputs) and not runs:
            raise ArtifactInvalid(
                "inputs: a score run's accuracy names the runs it scored (norn_run)"
            )
        ids = [r["run_id"] for r in runs]
        if len(ids) != len(set(ids)):
            raise ArtifactInvalid("inputs: a norn_run is named twice")


def open_artifact(directory: Path | str) -> Artifact:
    """Read and verify the artifact at ``directory``; raise :class:`ArtifactInvalid`.

    Every check here is about the artifact alone. A file is read once for its
    checksum and once for its dates and run ids.
    """
    root = Path(directory).resolve()
    if not root.is_dir():
        raise ArtifactInvalid(f"{directory}: not a directory")
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise ArtifactInvalid(f"{root.name}: no manifest.json")
    raw = manifest_path.read_bytes()
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArtifactInvalid(f"manifest.json is not JSON: {exc}") from exc
    _validate_schema(manifest)
    if manifest["contract_version"] not in CONTRACT_VERSIONS:
        raise ArtifactInvalid(
            f"contract_version {manifest['contract_version']} is not one this "
            f"fafnir loads ({', '.join(map(str, CONTRACT_VERSIONS))})"
        )
    run_id = str(manifest["run_id"])
    origins = manifest["origins"]
    dates = [date.fromisoformat(d) for d in origins["dates"]]
    if dates != sorted(dates):
        raise ArtifactInvalid("origins.dates: not in ascending order")
    if (str(dates[0]), str(dates[-1])) != (origins["date_from"], origins["date_to"]):
        raise ArtifactInvalid(
            f"origins: dates run {dates[0]}..{dates[-1]}, not date_from..date_to "
            f"{origins['date_from']}..{origins['date_to']}"
        )
    origin_set = set(dates)
    model = manifest["model"]
    token = None if model is None else f"{model['name']}.{model['version']}"

    for entry in manifest["outputs"]:
        if entry["dataset"] in NOT_LOADED_YET:
            raise ArtifactInvalid(
                f"outputs[{entry['path']}]: this fafnir does not load "
                f"{entry['dataset']} yet; it arrives with "
                f"{NOT_LOADED_YET[entry['dataset']]}. Nothing of the run was loaded."
            )

    outputs: list[OutputFile] = []
    seen: set[str] = set()
    for entry in manifest["outputs"]:
        rel = entry["path"]
        where = f"outputs[{rel}]"
        if rel in seen:
            raise ArtifactInvalid(f"{where}: listed twice")
        seen.add(rel)
        candidate = (root / rel).resolve()
        if root not in candidate.parents:
            raise ArtifactInvalid(f"{where}: outside the artifact")
        dataset = entry["dataset"]
        year = _store_name(entry, run_id, token, where)
        if not candidate.is_file():
            raise ArtifactInvalid(f"{where}: no such file")
        digest = sha256_file(candidate)
        if digest != entry["sha256"]:
            raise ArtifactInvalid(f"{where}: sha256 {digest} is not the manifest's")
        rows, columns, lo, hi, distinct = _read_file(
            candidate, dataset, run_id, where, (dates[0], dates[-1])
        )
        if rows != entry["row_count"]:
            raise ArtifactInvalid(
                f"{where}: {rows} rows, the manifest says {entry['row_count']}"
            )
        declared = tuple(
            (c["name"], c["type"], c["encoding"]) for c in entry["columns"]
        )
        if columns != declared:
            diff = next(
                (
                    f"{a[0]} is {a[1]} {a[2]}, the manifest says {b[0]} {b[1]} {b[2]}"
                    for a, b in zip(columns, declared)
                    if a != b
                ),
                f"{len(columns)} columns, the manifest lists {len(declared)}",
            )
            raise ArtifactInvalid(f"{where}: the columns differ: {diff}")
        claimed = (
            date.fromisoformat(entry["date_from"]),
            date.fromisoformat(entry["date_to"]),
        )
        if (lo, hi) != claimed:
            raise ArtifactInvalid(
                f"{where}: dates {lo}..{hi}, the manifest says "
                f"{claimed[0]}..{claimed[1]}"
            )
        if year is not None and (lo.year != year or hi.year != year):
            raise ArtifactInvalid(f"{where}: dates {lo}..{hi} outside year={year}")
        stray = sorted(distinct - origin_set) if dataset in ORIGIN_DATED else []
        if stray:
            raise ArtifactInvalid(
                f"{where}: {len(stray)} {DATE_COLUMN[dataset]}(s) that are not "
                f"origins of the run, first {stray[0]}"
            )
        outputs.append(
            OutputFile(dataset, rel, candidate, digest, rows, lo, hi, columns, year)
        )

    for dataset in STORE_DATASETS + SMALL_DATASETS:
        years = [o.year for o in outputs if o.dataset == dataset]
        if len(years) != len(set(years)):
            raise ArtifactInvalid(f"{dataset}: more than one file for a year")
    _check_purpose(manifest, outputs)

    on_disk = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p != manifest_path
    }
    stray_files = sorted(on_disk - seen)
    if stray_files:
        raise ArtifactInvalid(
            f"{len(stray_files)} file(s) the manifest does not list, "
            f"e.g. {stray_files[0]}"
        )
    return Artifact(root, manifest, hashlib.sha256(raw).hexdigest(), outputs)
