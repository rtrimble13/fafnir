"""SYNTHETIC regime run artifacts for the loader tests (EI-14, #349).

An artifact here is what fu's ``fu regime compute`` writes (its ``fu.regime.run``):
the manifest under the regime contract, ``probability.parquet`` and
``parameter.parquet``. Every probability, parameter and digest is invented; the
manifest starts from the contract's example and is rewritten to the run asked for,
with its file checksums and its model hash computed, so it is valid unless a test
breaks it on purpose.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Optional

import pyarrow as pa
import pyarrow.parquet as pq

from fafnir.regime.artifact import PARAMETERS, STATES, regime_config_hash

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "doc" / "schemas" / "examples" / "regime-manifest.example.json"


def example() -> dict:
    return json.loads(EXAMPLE.read_text("utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _months(earlier: dt.date, later: dt.date) -> int:
    return (later.year - earlier.year) * 12 + later.month - earlier.month


def write(
    directory: Path,
    *,
    as_of: str = "2026-12-14",
    run_type: str = "daily",
    run_id: Optional[str] = None,
    name: str = "us_cycle_v1",
    version: str = "1",
    code: str = "EI_COINCIDENT",
    input_record: Optional[dict] = None,
    start_month: str = "1960-01-01",
    probabilities: tuple[float, float] = (0.125, 0.875),
    prob_rows: Optional[list[dict]] = None,
    parameters: Optional[list[tuple[str, float, Optional[float]]]] = None,
    document_changes: Optional[dict] = None,
    manifest_changes: Optional[dict] = None,
) -> Path:
    """Write one converged artifact to ``directory`` and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    m = example()
    doc = copy.deepcopy(m["model"]["document"])
    doc["name"] = name
    doc["input"]["code"] = code
    doc["window"]["start_month"] = start_month
    for key, value in (document_changes or {}).items():
        doc[key] = value
    rec = copy.deepcopy(m["input"])
    rec["code"] = code
    rec["first_month"] = start_month
    rec.update(input_record or {})
    reference = dt.date.fromisoformat(rec["last_month"])
    as_of_d = dt.date.fromisoformat(as_of)

    rows = prob_rows or [
        {
            "as_of": as_of_d,
            "reference_month": reference,
            "state": s,
            "probability": p,
        }
        for s, p in zip(STATES, probabilities)
    ]
    prob = pa.table(
        {
            "as_of": pa.array([r["as_of"] for r in rows], pa.date32()),
            "reference_month": pa.array(
                [r["reference_month"] for r in rows], pa.date32()
            ),
            "state": pa.array([r["state"] for r in rows], pa.string()),
            "probability": pa.array([r["probability"] for r in rows], pa.float64()),
        }
    )
    params = parameters or [
        (p, v, 0.01)
        for p, v in zip(PARAMETERS, (-0.004, 0.002, 0.006, 0.003, 0.8, 0.97))
    ]
    par = pa.table(
        {
            "parameter": pa.array([p[0] for p in params], pa.string()),
            "estimate": pa.array([p[1] for p in params], pa.float64()),
            "standard_error": pa.array([p[2] for p in params], pa.float64()),
        }
    )
    pq.write_table(prob, directory / "probability.parquet")
    pq.write_table(par, directory / "parameter.parquet")

    m["run_id"] = run_id or str(uuid.uuid4())
    m["run_type"] = run_type
    m["as_of"] = as_of
    m["reference_month"] = rec["last_month"]
    m["reference_age_months"] = _months(reference, as_of_d.replace(day=1))
    m["model"] = {
        "name": name,
        "version": version,
        "config_hash": regime_config_hash(doc),
        "document": doc,
    }
    m["input"] = rec
    m["window"] = {
        "rule": "expanding",
        "first_month": rec["first_month"],
        "last_month": rec["last_month"],
        "months": rec["months"],
    }
    block = m["inputs"][0]
    block["as_of"] = as_of
    block["real_time"] = rec["real_time"]
    block["args"] = {
        "as_of": as_of,
        "codes": [code],
        "panel": None,
        "real_time": rec["real_time"],
        "grid": "native",
        "transform": rec["transform"],
        "start_date": start_month,
        "end_date": None,
    }
    m["outputs"] = [
        {
            "path": "probability.parquet",
            "dataset": "probability",
            "sha256": _sha(directory / "probability.parquet"),
            "row_count": prob.num_rows,
            "columns": [{"name": f.name, "type": str(f.type)} for f in prob.schema],
        },
        {
            "path": "parameter.parquet",
            "dataset": "parameter",
            "sha256": _sha(directory / "parameter.parquet"),
            "row_count": par.num_rows,
            "columns": [{"name": f.name, "type": str(f.type)} for f in par.schema],
        },
    ]
    for key, value in (manifest_changes or {}).items():
        m[key] = value
    (directory / "manifest.json").write_text(json.dumps(m, indent=2), "utf-8")
    return directory


def rewrite(directory: Path, change) -> None:
    """Apply ``change`` to the manifest in place (a test breaking it on purpose)."""
    path = directory / "manifest.json"
    m: Any = json.loads(path.read_text("utf-8"))
    change(m)
    path.write_text(json.dumps(m, indent=2), "utf-8")


#: The runs :func:`seed` stores: (as_of, reference_month, run_type, contraction).
SEEDED_RUNS = (
    ("2024-02-05", "2023-12-01", "backfill", 0.25),
    ("2024-03-11", "2024-01-01", "backfill", 0.375),
    ("2024-03-11", "2024-01-01", "daily", 0.5),
    ("2024-03-11", "2024-01-01", "research", 0.875),
    ("2024-04-08", "2024-02-01", "daily", 0.625),
)


def seed(db, *, name: str = "us_cycle_v1", version: str = "1") -> dict[str, str]:
    """Store a model version and :data:`SEEDED_RUNS` straight into the regime tables,
    as `fafnir regime load` would, for the read tests. Returns the run ids by
    ``as_of/run_type``."""
    m = example()
    doc = dict(m["model"]["document"], name=name)
    # Another version is another document (one document is one version).
    starts = doc["starts"]
    doc["starts"] = dict(starts, seed=starts["seed"] + sum(map(ord, version)) - 49)
    model_id = db.fetchval(
        "INSERT INTO core.regime_model (name, version, config_hash, document, "
        "input_code) VALUES (%s, %s, %s, %s::jsonb, %s) RETURNING model_id",
        (name, version, regime_config_hash(doc), json.dumps(doc), "EI_COINCIDENT"),
    )
    ids = {}
    for as_of, month, kind, p in SEEDED_RUNS:
        run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{name}@{version}/{as_of}/{kind}"))
        age = _months(dt.date.fromisoformat(month), dt.date.fromisoformat(as_of))
        db.execute(
            "INSERT INTO core.regime_run (run_id, model_id, run_type, as_of, "
            "reference_month, reference_age_months, real_time, dated_by_rule, input, "
            "estimation_window, convergence, parameters, fu_version, fu_git_sha, "
            "inputs, manifest, artifact_sha256) VALUES (%s, %s, %s, %s, %s, %s, "
            "'strict', 0, '{}', '{}', '{}', '{}', '0.18.0', 'abc1234', '[]', '{}', %s)",
            (run_id, model_id, kind, as_of, month, age, "0" * 64),
        )
        db.execute(
            "INSERT INTO core.regime_probability (run_id, state, probability) "
            "VALUES (%s, 'contraction', %s), (%s, 'expansion', %s)",
            (run_id, p, run_id, 1 - p),
        )
        ids[f"{as_of}/{kind}"] = run_id
    return ids
