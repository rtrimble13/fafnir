"""Variants of norn's golden run artifacts, for the forecast loader's tests.

norn's own artifacts (test/fixtures/forecast) are one backfill run of a model and one
of the realized set. The loader's rules need more runs over the same origins: a daily
run, a later backfill, a research run, a run whose files are broken one way or
another. :func:`variant` makes them from the golden ones by rewriting every file with
norn's encoding (no dictionary, BYTE_STREAM_SPLIT on floats, DELTA_BINARY_PACKED on
integers and dates, RLE on booleans, zstd) and a manifest that vouches for it, its
counts recomputed from the rewritten files, so each variant is an artifact the
contract accepts unless a test breaks it on purpose.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import uuid
from pathlib import Path
from typing import Callable, Iterable, Optional

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from fafnir.forecast import checks as fchecks
from fafnir.forecast.artifact import DATE_COLUMN, sha256_file

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "forecast"
MODEL_RUN = "134d562e-a247-5af1-9f0d-ca4efa48ffe4"
REALIZED_RUN = "4b498fb8-de19-5b8f-a2f7-9f6faa3e5c12"
SERIES = ("sec_vol_ewma", "sec_vol_garch_t", "sec_vol_gjr_skewt", "sec_vol_har_rv")

ENCODING = {
    "float": "BYTE_STREAM_SPLIT",
    "double": "BYTE_STREAM_SPLIT",
    "int32": "DELTA_BINARY_PACKED",
    "int64": "DELTA_BINARY_PACKED",
    "date32[day]": "DELTA_BINARY_PACKED",
    "bool": "RLE",
    "string": "PLAIN",
}


def write(table: pa.Table, path: Path, **options) -> list[dict]:
    """Write ``table`` as norn does (or with ``options`` overriding it); return the
    manifest's column list for it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encodings = {f.name: ENCODING[str(f.type)] for f in table.schema}
    kwargs = dict(
        compression="zstd",
        compression_level=3,
        use_dictionary=False,
        column_encoding=encodings,
    )
    kwargs.update(options)
    pq.write_table(table, path, **kwargs)
    return [
        {"name": f.name, "type": str(f.type), "encoding": encodings[f.name]}
        for f in table.schema
    ]


def vouch(art: Path, rel: str, columns: Optional[list[dict]] = None) -> None:
    """Make the manifest's entry for ``rel`` match the file now on disk."""
    path = art / rel
    manifest = json.loads((art / "manifest.json").read_text())
    for out in manifest["outputs"]:
        if out["path"] == rel:
            table = pq.read_table(path)
            dates = table.column(DATE_COLUMN[out["dataset"]]).drop_null()
            out["sha256"] = sha256_file(path)
            out["row_count"] = table.num_rows
            if len(dates):
                lo, hi = pc.min_max(dates).values()
                out["date_from"], out["date_to"] = str(lo.as_py()), str(hi.as_py())
            else:  # a whole-run diagnostic: the run's origins, as norn writes it
                out["date_from"] = manifest["origins"]["date_from"]
                out["date_to"] = manifest["origins"]["date_to"]
            if columns is not None:
                out["columns"] = columns
    (art / "manifest.json").write_text(json.dumps(manifest, indent=1))


def counts(art: Path) -> dict:
    """The manifest counts the files of ``art`` hold (what forecast_manifest_rows
    compares), keeping the manifest's refused and pending."""
    manifest = json.loads((art / "manifest.json").read_text())
    primary = "security_realized" if manifest["model"] is None else "security_state"
    tally = fchecks.Tally()
    for out in manifest["outputs"]:
        frame = pq.read_table(art / out["path"]).to_pandas(date_as_object=False)
        tally.add(out["dataset"], frame, primary=primary, series=SERIES)
    seen = tally.as_counts()
    return {
        **manifest["counts"],
        "universe": seen["universe"],
        "input_dq_rows": seen["input_dq_rows"],
        "fits": seen["fits"],
        "nonconverged": seen["nonconverged"],
        "fallback": seen["fallback"],
    }


def variant(
    where: Path,
    *,
    source: str = "golden_vol.1",
    run_id: Optional[str] = None,
    run_type: str = "backfill",
    origins: Optional[Iterable[dt.date]] = None,
    mutate: Optional[Callable[[str, pa.Table], pa.Table]] = None,
) -> Path:
    """A copy of a golden artifact as another run: its id, type, origins (a subset of
    the golden ones) and, through ``mutate(dataset, table)``, its rows. Returns the
    artifact directory, named by the run."""
    src = FIXTURES / source
    manifest = json.loads((src / "manifest.json").read_text())
    old = manifest["run_id"]
    run_id = run_id or str(uuid.uuid4())
    keep = None if origins is None else {d for d in origins}
    art = where / run_id
    if art.exists():
        shutil.rmtree(art)
    art.mkdir(parents=True)
    outputs = []
    for out in manifest["outputs"]:
        table = pq.read_table(src / out["path"])
        if keep is not None:
            dates = table.column(DATE_COLUMN[out["dataset"]]).to_pylist()
            table = table.filter(pa.array([d in keep for d in dates]))
        if table.num_rows == 0:
            continue
        idx = table.schema.get_field_index("run_id")
        table = table.set_column(
            idx, "run_id", pa.array([run_id] * table.num_rows, pa.string())
        )
        if mutate is not None:
            table = mutate(out["dataset"], table)
        rel = out["path"].replace(old, run_id)
        entry = dict(out, path=rel)
        entry["columns"] = write(table, art / rel)
        outputs.append(entry)
    dates = [d for d in manifest["origins"]["dates"]]
    if keep is not None:
        dates = [d for d in dates if dt.date.fromisoformat(d) in keep]
    manifest.update(
        run_id=run_id,
        run_type=run_type,
        provenance="live" if run_type == "daily" else "backfilled",
        origins={"date_from": dates[0], "date_to": dates[-1], "dates": dates},
        outputs=outputs,
    )
    (art / "manifest.json").write_text(json.dumps(manifest, indent=1))
    for entry in outputs:
        vouch(art, entry["path"])
    manifest = json.loads((art / "manifest.json").read_text())
    manifest["counts"] = counts(art)
    (art / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return art


def origins(source: str = "golden_vol.1") -> list[dt.date]:
    manifest = json.loads((FIXTURES / source / "manifest.json").read_text())
    return [dt.date.fromisoformat(d) for d in manifest["origins"]["dates"]]


#: norn score's runs of golden_vol.1 (test/fixtures/forecast/README.md): the targets
#: (model null) and the model's accuracy, scored, and again after fu's delisting
#: return for 1006 arrived (rescore_pending).
SCORE_TARGETS = "score.targets"
SCORE_ACCURACY = "score.golden_vol.1"
RESCORE_TARGETS = "rescore.targets"
RESCORE_ACCURACY = "rescore.golden_vol.1"


def rerun(
    where: Path,
    source: str,
    *,
    run_id: Optional[str] = None,
    mutate: Optional[Callable[[str, pa.Table], pa.Table]] = None,
    manifest: Optional[Callable[[dict], None]] = None,
) -> Path:
    """A copy of a fixture artifact (a score run's, whose counts :func:`variant`
    cannot recompute) as another run: every row and path carries ``run_id``, and
    ``mutate(dataset, table)`` and ``manifest(doc)`` change what a test breaks or
    adds. The files are rewritten with norn's encoding and vouched for; the
    counts are the source's."""
    src = FIXTURES / source
    doc = json.loads((src / "manifest.json").read_text())
    old = doc["run_id"]
    run_id = run_id or str(uuid.uuid4())
    art = where / run_id
    if art.exists():
        shutil.rmtree(art)
    art.mkdir(parents=True)
    outputs = []
    for out in doc["outputs"]:
        table = pq.read_table(src / out["path"])
        idx = table.schema.get_field_index("run_id")
        table = table.set_column(
            idx, "run_id", pa.array([run_id] * table.num_rows, pa.string())
        )
        if mutate is not None:
            table = mutate(out["dataset"], table)
        rel = out["path"].replace(old, run_id)
        entry = dict(out, path=rel)
        entry["columns"] = write(table, art / rel)
        outputs.append(entry)
    doc.update(run_id=run_id, outputs=outputs)
    if manifest is not None:
        manifest(doc)
    (art / "manifest.json").write_text(json.dumps(doc, indent=1))
    for entry in doc["outputs"]:
        vouch(art, entry["path"])
    return art


def add_output(art: Path, dataset: str, table: pa.Table) -> None:
    """Write ``table`` as the run's small table ``dataset`` and list it."""
    doc = json.loads((art / "manifest.json").read_text())
    rel = f"{dataset}.parquet"
    columns = write(table, art / rel)
    doc["outputs"].append(
        {
            "path": rel,
            "dataset": dataset,
            "sha256": "0" * 64,
            "row_count": 0,
            "year": None,
            "date_from": doc["origins"]["date_from"],
            "date_to": doc["origins"]["date_to"],
            "columns": columns,
        }
    )
    (art / "manifest.json").write_text(json.dumps(doc, indent=1))
    vouch(art, rel)
