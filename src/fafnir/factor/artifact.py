"""A run artifact as `fu` writes it, read and checked without the database.

ADR 0026 §1 fixes the layout and §2 the manifest; this module holds the loader to
both before anything is staged (§3, step 1, the part that needs no registry):

- ``manifest.json`` parses and validates against the manifest schema
  (``doc/schemas/factor-manifest.schema.json``; the package carries a copy that a
  test holds equal), and its ``contract_version`` is one this fafnir reads (2;
  version 1 is retired);
- every file the manifest lists exists inside the artifact, matches its sha256, row
  count, column names and Arrow types, and the date range it claims;
- nothing else is in the directory, so a file the manifest does not vouch for is
  never staged;
- the small datasets are one file each, at the name the contract gives them, and
  an exposure file's ``model=`` token names the manifest's model
  (``<name>.<version>``, ADR 0026 amendment).

What needs the registry or the calendar (the model's hash, its factors, the
transformed-columns rule, the sessions) is checked by the loader
(:mod:`fafnir.ingest.factors`). Nothing here writes anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Optional

#: The manifest contract versions this fafnir loads (ADR 0026 §2). Version 1 is
#: retired (ADR 0026, amendment 2026-12-04): the shared schema still lists it, so
#: fu's vendored copy need not change, and the loader refuses it here.
CONTRACT_VERSIONS = (2,)
#: The fu release that first writes contract version 2.
FU_WRITES_V2 = "0.6.0"

#: The model-wide files: one each, at ``<dataset>.parquet`` (ADR 0026 §1).
SMALL_DATASETS = (
    "factor_return",
    "regression_stat",
    "factor_covariance",
    "index_level",
    "diagnostic",
)
#: The security-level datasets, one file per year (ADR 0024 §2).
LARGE_DATASETS = ("descriptor", "exposure")

_EXPOSURE_PATH = re.compile(
    r"^exposure/model=(?P<token>[^/]+)/year=(?P<year>[0-9]{4})/"
)
_DESCRIPTOR_PATH = re.compile(r"^descriptor/year=(?P<year>[0-9]{4})/")


class ArtifactInvalid(ValueError):
    """The artifact is not one this fafnir can load. The message says where.

    ``fafnir factor load`` exits 3 on it (ADR 0026 §3): nothing has been staged.
    """


def manifest_schema() -> dict:
    """The manifest's JSON Schema, from the package's copy of doc/schemas."""
    text = resources.files("fafnir.factor.schemas").joinpath(
        "factor-manifest.schema.json"
    )
    return json.loads(text.read_text("utf-8"))


def registry_schema() -> dict:
    """The registry file's JSON Schema, from the package's copy of doc/schemas."""
    text = resources.files("fafnir.factor.schemas").joinpath(
        "factor-registry.schema.json"
    )
    return json.loads(text.read_text("utf-8"))


def sha256_file(path: Path) -> str:
    """The file's sha256, as lower-case hex, read in 1 MiB blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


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
    columns: tuple[tuple[str, str], ...]  # (name, Arrow type) in file order
    year: Optional[int] = None  # the security-level datasets' partition year

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.columns)


@dataclass
class Artifact:
    """A verified run artifact. Build it with :func:`open_artifact`."""

    root: Path
    manifest: dict
    manifest_sha256: str
    outputs: list[OutputFile]

    @property
    def contract_version(self) -> int:
        return int(self.manifest["contract_version"])

    @property
    def run_id(self) -> str:
        return str(self.manifest["run_id"])

    @property
    def model(self) -> Optional[dict]:
        return self.manifest["model"]

    @property
    def date_from(self) -> date:
        return date.fromisoformat(self.manifest["date_from"])

    @property
    def date_to(self) -> date:
        return date.fromisoformat(self.manifest["date_to"])

    def files(self, dataset: str) -> list[OutputFile]:
        return [o for o in self.outputs if o.dataset == dataset]

    def small(self, dataset: str):
        """The dataset's one file as a pandas frame; None when the run has none."""
        import pyarrow.parquet as pq

        found = self.files(dataset)
        if not found:
            return None
        return pq.read_table(found[0].abspath).to_pandas()

    def large(self, dataset: str, columns: Optional[list[str]] = None):
        """Every file of a security-level dataset, as one pandas frame. A named
        column a file does not have is left out of that file's rows (a version 1
        exposure file has no market_cap)."""
        import pandas as pd
        import pyarrow.parquet as pq

        frames = []
        for o in self.files(dataset):
            have = set(o.column_names)
            wanted = None if columns is None else [c for c in columns if c in have]
            frames.append(pq.read_table(o.abspath, columns=wanted).to_pandas())
        if not frames:
            return None
        return pd.concat(frames, ignore_index=True)


#: The one dataset whose rows may have no date: ``diagnostic`` holds whole-run
#: statistics (fu's M8, its ADR 0008 amendment), which describe no single session.
UNDATED_ROWS_ALLOWED = ("diagnostic",)
#: The one dataset that may hold no rows at all: ``factor_covariance``. fu's risk
#: model gives its first matrix once ``factor_cov_min_sessions`` (252) sessions of
#: factor returns are held, so a run that starts the model (its first year, 1999 for
#: ``us_equity_v1``) has none to give. Its rows begin in the next run.
EMPTY_ALLOWED = ("factor_covariance",)


def _arrow_meta(
    path: Path, *, undated_allowed: bool = False, empty_allowed: bool = False
) -> tuple[int, tuple[tuple[str, str], ...], Optional[date], Optional[date]]:
    """Rows, (name, type) columns, and the min and max of ``date`` from the file.

    The rows and columns come from the Parquet footer. The dates are read from the
    column itself: the footer's statistics are optional, and a range the loader
    trusts has to be the data's. With ``undated_allowed`` (a diagnostic file) a
    row without a date is a whole-run statistic, and a file of nothing else has no
    date range: (None, None). With ``empty_allowed`` (``factor_covariance`` while the
    risk model warms up) a file of no rows has none either; a file with rows is held
    to the ordinary rule.
    """
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(path)
    schema = pf.schema_arrow
    columns = tuple((f.name, str(f.type)) for f in schema)
    rows = pf.metadata.num_rows
    if "date" not in schema.names:
        raise ArtifactInvalid(f"{path.name}: no date column")
    dates = pq.read_table(path, columns=["date"]).column("date")
    if empty_allowed and rows == 0:
        return rows, columns, None, None
    if undated_allowed:
        if rows == 0:
            raise ArtifactInvalid(f"{path.name}: no rows")
        if dates.null_count == rows:
            return rows, columns, None, None
    else:
        if rows == 0 or dates.null_count == rows:
            raise ArtifactInvalid(f"{path.name}: no dated rows")
        if dates.null_count:
            raise ArtifactInvalid(f"{path.name}: {dates.null_count} rows have no date")
    lo, hi = pc.min_max(dates).values()
    return rows, columns, lo.as_py(), hi.as_py()


def _plain_contract_errors(manifest: Any) -> None:
    """The contract rules whose schema error reads poorly, said plainly first."""
    if not isinstance(manifest, dict) or manifest.get("contract_version") != 2:
        return
    for out in manifest.get("outputs") or []:
        if not isinstance(out, dict) or out.get("dataset") != "exposure":
            continue
        kinds = {
            c.get("name"): c.get("type")
            for c in out.get("columns") or []
            if isinstance(c, dict)
        }
        if kinds.get("market_cap") != "double":
            raise ArtifactInvalid(
                f"{out.get('path')}: contract version 2 needs a market_cap column of "
                "type double in every exposure file (ADR 0026, amendment 2026-12-03)"
            )


def _validate_schema(manifest: Any) -> None:
    import jsonschema

    _plain_contract_errors(manifest)

    validator = jsonschema.Draft202012Validator(manifest_schema())
    errors = sorted(validator.iter_errors(manifest), key=lambda e: list(e.path))
    if errors:
        shown = "; ".join(
            f"{'/'.join(str(p) for p in e.path) or '(top)'}: {e.message}"
            for e in errors[:5]
        )
        more = f" (and {len(errors) - 5} more)" if len(errors) > 5 else ""
        raise ArtifactInvalid(f"manifest.json does not match the schema: {shown}{more}")


def open_artifact(directory: Path | str) -> Artifact:
    """Read and verify the artifact at ``directory``; raise :class:`ArtifactInvalid`.

    Every check here is about the artifact alone. A file is read once for its
    checksum and once for its dates; a year of the full universe is a few hundred
    megabytes, which is the price of loading only what was verified.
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
    if manifest["contract_version"] == 1:
        raise ArtifactInvalid(
            "contract_version 1 is retired: fafnir loads contract version 2, which "
            f"fu {FU_WRITES_V2} and later writes (its exposure files carry market_cap "
            "and its model declares every style's transformed_rule; fafnir ADR 0026, "
            "amendment 2026-12-04). Recompute the run with a current fu."
        )
    if manifest["contract_version"] not in CONTRACT_VERSIONS:
        raise ArtifactInvalid(
            f"contract_version {manifest['contract_version']} is not one this "
            f"fafnir loads ({', '.join(map(str, CONTRACT_VERSIONS))})"
        )
    run_from = date.fromisoformat(manifest["date_from"])
    run_to = date.fromisoformat(manifest["date_to"])
    model = manifest["model"]
    token = None if model is None else f"{model['name']}.{model['version']}"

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
        year: Optional[int] = None
        if dataset in SMALL_DATASETS:
            if rel != f"{dataset}.parquet":
                raise ArtifactInvalid(f"{where}: {dataset} must be {dataset}.parquet")
        elif dataset == "exposure":
            m = _EXPOSURE_PATH.match(rel)
            if m is None or token is None or m.group("token") != token:
                raise ArtifactInvalid(
                    f"{where}: an exposure file of this run is under "
                    f"exposure/model={token}/year=YYYY/"
                )
            year = int(m.group("year"))
        else:  # descriptor
            m = _DESCRIPTOR_PATH.match(rel)
            assert m is not None  # the schema's pattern
            year = int(m.group("year"))
        if dataset in LARGE_DATASETS and not Path(rel).name.startswith(
            str(manifest["run_id"])
        ):
            # Its store path keeps the name (ADR 0024 §2), so two runs' files of
            # one year can never collide.
            raise ArtifactInvalid(
                f"{where}: a security-level file is named after its run, "
                f"<run_id>*.parquet"
            )
        if not candidate.is_file():
            raise ArtifactInvalid(f"{where}: no such file")
        digest = sha256_file(candidate)
        if digest != entry["sha256"]:
            raise ArtifactInvalid(f"{where}: sha256 {digest} is not the manifest's")
        rows, columns, lo, hi = _arrow_meta(
            candidate,
            undated_allowed=entry["dataset"] in UNDATED_ROWS_ALLOWED,
            empty_allowed=entry["dataset"] in EMPTY_ALLOWED,
        )
        if rows != entry["row_count"]:
            raise ArtifactInvalid(
                f"{where}: {rows} rows, the manifest says {entry['row_count']}"
            )
        declared = tuple((c["name"], c["type"]) for c in entry["columns"])
        if columns != declared:
            raise ArtifactInvalid(
                f"{where}: the columns are {list(columns)}, the manifest says "
                f"{list(declared)}"
            )
        claimed = (
            date.fromisoformat(entry["date_from"]),
            date.fromisoformat(entry["date_to"]),
        )
        if lo is None:
            # A diagnostic file of whole-run statistics only, or a covariance file
            # of no rows: no date in it, so the manifest's range is the run's to
            # hold it to.
            lo, hi = claimed
        elif (lo, hi) != claimed:
            raise ArtifactInvalid(
                f"{where}: dates {lo}..{hi}, the manifest says {claimed[0]}..{claimed[1]}"
            )
        if lo < run_from or hi > run_to:
            raise ArtifactInvalid(
                f"{where}: dates {lo}..{hi} outside the run's {run_from}..{run_to}"
            )
        if year is not None and (lo.year != year or hi.year != year):
            raise ArtifactInvalid(f"{where}: dates {lo}..{hi} outside year={year}")
        outputs.append(
            OutputFile(dataset, rel, candidate, digest, rows, lo, hi, columns, year)
        )

    for dataset in SMALL_DATASETS:
        if sum(1 for o in outputs if o.dataset == dataset) > 1:
            raise ArtifactInvalid(f"{dataset}: more than one file")
    if model is None:
        modelled = [o.path for o in outputs if o.dataset != "descriptor"]
        if modelled:
            raise ArtifactInvalid(
                f"a run with no model carries descriptors only, not {modelled[0]}"
            )

    on_disk = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p != manifest_path
    }
    stray = sorted(on_disk - seen)
    if stray:
        raise ArtifactInvalid(
            f"{len(stray)} file(s) the manifest does not list, e.g. {stray[0]}"
        )
    return Artifact(root, manifest, hashlib.sha256(raw).hexdigest(), outputs)
