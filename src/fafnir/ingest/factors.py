"""Load `fu`'s run artifacts into the factor tables and the store (ADR 0026 §3).

``fafnir factor load`` is four steps, and a failure in any of the first three
changes nothing a reader can see:

1. **Validate.** :func:`fafnir.factor.artifact.open_artifact` holds the directory
   to the contract (schema, checksums, rows, columns, dates, no stray files); then
   the registry: the model version exists with the manifest's hash, every factor and
   index the files name is the model's, the exposure files carry exactly the
   transformed columns the model's configuration says (``config.artifact``), and
   every date is a session.
2. **Stage.** The security-level files are copied into the store's staging
   directory and verified there (:mod:`fafnir.factor.store`).
3. **Check.** The run-level factor DQ checks (:mod:`fafnir.factor.checks`) run on
   the staged data. An ``error`` condition stops the load.
4. **Promote.** One transaction records the run, replaces the small tables' rows
   for its dates, registers its files, makes it current and marks superseded the
   runs it replaces (:func:`fafnir.db.repository.promote_factor_run`). After the
   commit the files are renamed into place.

Loading is idempotent by ``run_id`` (ADR 0026 §4): the same artifact again does
nothing (it only finishes renames a crash left), and the same ``run_id`` with a
different manifest is refused. Exit codes are ``fu``'s table (its ADR 0010; ADR
0029 §3): 0 loaded or already loaded, 1 unexpected (the store or the filesystem
included), 2 usage, 3 the artifact failed validation, 4 a DQ check failed.

:func:`verify_store`, :func:`purge_model_version` and :func:`promote_model_version`
are the commands around it: the store against its register, the retention rule,
and production (ADR 0024 §3, ADR 0026 §5 and §7).
"""

from __future__ import annotations

import math
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fafnir.db import repository as repo
from fafnir.db.connection import Database
from fafnir.factor import checks as fchecks
from fafnir.factor.artifact import (
    Artifact,
    ArtifactInvalid,
    open_artifact,
    sha256_file,
)
from fafnir.factor.store import (
    StagedFile,
    Store,
    StoreError,
    descriptor_path,
    exposure_path,
)
from fafnir.ingest.runlog import RunLog
from fafnir.logging_config import get_logger

logger = get_logger("ingest.factors")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INVALID = 3
EXIT_DQ = 4

#: The calendar a run's dates are sessions of (fafnir's NYSE calendar; ADR 0023).
CALENDAR = "NYSE"
#: A superseded run's security-level files are kept this long (ADR 0026 §7).
SUPERSEDED_RETENTION_DAYS = 30
#: The diagnostic scopes ``factor.diagnostic`` takes (migration 0049).
DIAGNOSTIC_SCOPES = ("exposure", "return", "risk", "research")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_RUN_DIR = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: The exposure file's columns that are not a style's exposure.
EXPOSURE_FIXED = (
    "security_id",
    "date",
    "industry_code",
    "in_estu",
    "imputed",
    "regression_weight",
    "covered",
    "run_id",
)

#: A descriptor file's columns that are not descriptors (fafnir ADR 0024 §2): the
#: first two are required, the rest are what fu writes beside the values. Every
#: other column is a descriptor, and must be one a registered model names.
DESCRIPTOR_FIXED = ("security_id", "date")
DESCRIPTOR_BESIDE = ("knowledge_date", "estimated_fundamentals", "run_id")


class DQFailed(RuntimeError):
    """An ``error`` factor DQ condition on the staged data (exit 4)."""

    def __init__(self, conditions: list[fchecks.Condition]):
        errors = [c for c in conditions if c.severity == "error"]
        super().__init__(
            f"{len(errors)} factor DQ error(s), first "
            f"{errors[0].check} {errors[0].key}"
        )
        self.conditions = conditions


@dataclass
class LoadResult:
    """What one load did. ``exit_code`` is the command's."""

    status: str  # loaded | already_loaded | dry_run | invalid | dq_failed | error
    exit_code: int
    run_id: Optional[str] = None
    model: Optional[str] = None
    message: str = ""
    conditions: list[dict] = field(default_factory=list)
    not_checked: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    superseded: list[str] = field(default_factory=list)
    published: int = 0
    ingestion_run_id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "run_id": self.run_id,
            "model": self.model,
            "message": self.message,
            "conditions": self.conditions,
            "not_checked": self.not_checked,
            "counts": self.counts,
            "superseded": self.superseded,
            "published": self.published,
            "ingestion_run_id": self.ingestion_run_id,
        }


# ---------------------------------------------------------------------------
# Validation against the registry and the calendar
# ---------------------------------------------------------------------------
@dataclass
class _Context:
    """What the registry says about the run's model, resolved once."""

    model_id: Optional[int]
    label: Optional[str]
    factor_ids: dict[str, int]
    styles: list[str]
    industries: set[str]
    index_defs: dict
    sessions: list[date]


def _nan(x: Any) -> Any:
    if x is None:
        return None
    try:
        return None if math.isnan(x) else x
    except TypeError:
        return x


def _validate_registry(db: Database, art: Artifact) -> _Context:
    """ADR 0026 §3 step 1, the part that needs the database. Raises
    :class:`ArtifactInvalid`."""
    m = art.manifest
    sessions = repo.factor_sessions(db, art.date_from, art.date_to, CALENDAR)
    session_set = set(sessions)
    for end in (art.date_from, art.date_to):
        if end not in session_set:
            raise ArtifactInvalid(f"{end} is not a {CALENDAR} session")
    import pyarrow.parquet as pq

    for out in art.outputs:
        dates = set(
            pq.read_table(out.abspath, columns=["date"]).column("date").to_pylist()
        )
        # A whole-run diagnostic has no date (the reader allows it there alone).
        dates.discard(None)
        stray = sorted(dates - session_set)
        if stray:
            raise ArtifactInvalid(
                f"{out.path}: {len(stray)} date(s) that are not {CALENDAR} sessions, "
                f"first {stray[0]}"
            )

    model = m["model"]
    if model is None:
        _validate_descriptor_columns(db, art, None, None)
        return _Context(None, None, {}, [], set(), {}, sessions)
    label = f"{model['name']}.{model['version']}"
    row = repo.factor_model_by_label(db, model["name"], model["version"])
    if row is None:
        raise ArtifactInvalid(
            f"model {label} is not in the registry (fafnir factor registry sync)"
        )
    _validate_descriptor_columns(db, art, row["model_id"], label)
    if row["config_hash"] != model["config_hash"]:
        raise ArtifactInvalid(
            f"model {label}: the manifest's config_hash {model['config_hash']} is not "
            f"the registered {row['config_hash']}"
        )
    if row["model_family"] != model["model_family"]:
        raise ArtifactInvalid(
            f"model {label}: family {model['model_family']} is not "
            f"the registered {row['model_family']}"
        )
    if row["status"] == "draft" and m["run_type"] != "research":
        raise ArtifactInvalid(
            f"model {label} is a draft: only a research run of it loads; publish it "
            "(registry status published) before a daily or backfill run"
        )
    factors = repo.factor_model_factors(db, row["model_id"])
    factor_ids = {f["code"]: f["factor_id"] for f in factors}
    styles = [f["code"] for f in factors if f["role"] == "style"]
    industries = {f["code"] for f in factors if f["role"] == "industry"}
    index_defs = repo.factor_index_defs(db, row["model_id"])

    def known(dataset: str, column: str, allowed, extra=()) -> None:
        frame = art.small(dataset)
        if frame is None or column not in frame.columns:
            return
        values = {v for v in frame[column].dropna().unique()}
        unknown = sorted(values - set(allowed) - set(extra))
        if unknown:
            raise ArtifactInvalid(
                f"{dataset}.parquet: {column} {unknown[0]!r} is not a factor of "
                f"model {label}"
            )

    known("factor_return", "factor_code", factor_ids)
    known("diagnostic", "factor_code", factor_ids)
    levels = art.small("index_level")
    if levels is not None:
        for pair in set(zip(levels["factor_code"], levels["method"])):
            if pair not in index_defs:
                raise ArtifactInvalid(
                    f"index_level.parquet: index {pair[0]}/{pair[1]} is not defined "
                    f"for model {label} (registry indices)"
                )
    cov = art.small("factor_covariance")
    if cov is not None and len(cov):
        n = set(int(x) for x in cov["n_factors"])
        if n != {len(factors)}:
            raise ArtifactInvalid(
                f"factor_covariance.parquet: n_factors {sorted(n)} for a model of "
                f"{len(factors)} factors"
            )
    diag = art.small("diagnostic")
    if diag is not None and len(diag):
        scopes = sorted(set(diag["scope"]) - set(DIAGNOSTIC_SCOPES))
        if scopes:
            raise ArtifactInvalid(f"diagnostic.parquet: scope {scopes[0]!r}")
        names = sorted(n for n in set(diag["name"]) if not _NAME.match(str(n)))
        if names:
            raise ArtifactInvalid(f"diagnostic.parquet: name {names[0]!r}")

    _validate_exposure_columns(art, row, styles, industries, diag)
    return _Context(
        row["model_id"], label, factor_ids, styles, industries, index_defs, sessions
    )


def _validate_descriptor_columns(
    db: Database, art: Artifact, model_id: Optional[int], label: Optional[str]
) -> None:
    """Every descriptor column is a descriptor the registry knows, stored as float32.

    A modelled run's descriptors are its model's (a key of a factor's
    ``descriptor_weights`` in that model version); a descriptor-only run's are any
    registered model version's. A column no registered definition names would be
    stored without lineage (R6) and served as if it were defined, so it is refused,
    as a factor code no model has is refused in ``factor_return``. A model may
    name a descriptor its run does not store (fu derives some from others), so the
    file's set is checked as a subset, not for equality."""
    files = art.files("descriptor")
    if not files:
        return
    known = repo.factor_descriptor_codes(db, model_id)
    whose = f"model {label}" if label is not None else "any registered model version"
    for out in files:
        kinds = dict(out.columns)
        for need in DESCRIPTOR_FIXED:
            if need not in kinds:
                raise ArtifactInvalid(f"{out.path}: no {need} column")
        values = [
            n
            for n in out.column_names
            if n not in DESCRIPTOR_FIXED and n not in DESCRIPTOR_BESIDE
        ]
        unknown = [n for n in values if n not in known]
        if unknown:
            raise ArtifactInvalid(
                f"{out.path}: descriptor {unknown[0]!r} is not one {whose} names "
                "(a factor's descriptor_weights in the registry); register the "
                "factor that uses it (fu registry export, fafnir factor registry "
                "sync) before loading a run that stores it"
            )
        wrong = [n for n in values if kinds[n] != "float"]
        if wrong:
            raise ArtifactInvalid(
                f"{out.path}: descriptor {wrong[0]!r} is {kinds[wrong[0]]}, "
                "not float (float32; fafnir ADR 0024 §2)"
            )


#: How a style's transformed exposure is found, in a version 2 model's
#: ``config.artifact.transformed_rule`` (ADR 0026, amendment 2026-12-03):
#: ``stored`` in its own ``<style>__transformed`` column; ``equal`` to the final
#: exposure (no column); ``recovered`` from the run's ``restandardize_shift`` and
#: ``restandardize_scale`` diagnostics (no column).
TRANSFORMED_RULES = ("stored", "equal", "recovered")
_RESTANDARDIZE = ("restandardize_shift", "restandardize_scale")


def _transformed_rule(art, label: str, artifact_cfg: dict, styles) -> dict:
    """Each style's transformed-value rule: ``config.artifact.transformed_rule``
    naming every style and nothing else (contract version 2; version 1, which had
    ``transformed_stored_for`` alone, is retired)."""
    stored_for = artifact_cfg.get("transformed_stored_for")
    rule = artifact_cfg.get("transformed_rule")
    if not isinstance(rule, dict):
        raise ArtifactInvalid(
            f"model {label}: contract version 2 needs config.artifact.transformed_rule, "
            "a style -> stored | equal | recovered map naming every style"
        )
    missing = [s for s in styles if s not in rule]
    extra = sorted(set(rule) - set(styles))
    bad = sorted(s for s, r in rule.items() if r not in TRANSFORMED_RULES)
    if missing or extra or bad:
        what = (
            f"no rule for style {missing[0]!r}"
            if missing
            else (
                f"{extra[0]!r} is not a style of the model"
                if extra
                else f"style {bad[0]!r} has rule {rule[bad[0]]!r}"
            )
        )
        raise ArtifactInvalid(
            f"model {label}: config.artifact.transformed_rule: {what} "
            f"(each style is one of {', '.join(TRANSFORMED_RULES)})"
        )
    if stored_for is not None and set(stored_for) != {
        s for s, r in rule.items() if r == "stored"
    }:
        raise ArtifactInvalid(
            f"model {label}: config.artifact.transformed_stored_for "
            f"{sorted(stored_for)} disagrees with transformed_rule"
        )
    return dict(rule)


def _validate_exposure_columns(art, row, styles, industries, diag) -> None:
    """The exposure files carry every style and exactly the transformed columns
    the model's configuration names (fu ADR 0006, amendment item 4); a style
    whose transformed value is recovered from the run's ``restandardize_*``
    diagnostics has them on every date it has exposures. Contract version 2 adds
    a ``market_cap`` column (double) and a declared rule for every style
    (:data:`TRANSFORMED_RULES`), so a recovered style that lost its diagnostics is
    refused rather than missed. Version 1 is retired."""
    label = f"{row['name']}.{row['version']}"
    artifact_cfg = (row["config"] or {}).get("artifact") or {}
    stored = set(artifact_cfg.get("transformed_stored_for") or [])
    unknown = sorted(stored - set(styles))
    if unknown:
        raise ArtifactInvalid(
            f"model {label}: config.artifact.transformed_stored_for names "
            f"{unknown[0]!r}, not a style of the model"
        )
    rules = _transformed_rule(art, label, artifact_cfg, styles)
    stored = {s for s, r in rules.items() if r == "stored"}
    for out in art.files("exposure"):
        names = out.column_names
        missing = [s for s in styles if s not in names]
        if missing:
            raise ArtifactInvalid(f"{out.path}: no column for style {missing[0]!r}")
        transformed = {
            n[: -len("__transformed")] for n in names if n.endswith("__transformed")
        }
        if transformed != stored:
            raise ArtifactInvalid(
                f"{out.path}: transformed columns for {sorted(transformed)}, the "
                f"model's configuration stores them for {sorted(stored)} "
                "(config.artifact.transformed_stored_for)"
            )
        # fu's further per-row columns (fu ADR 0006, amendment) are kept as they
        # are; only the columns the loader reads have to be there.
        for need in EXPOSURE_FIXED:
            if need not in names:
                raise ArtifactInvalid(f"{out.path}: no {need} column")
        kinds = dict(out.columns)
        if kinds.get("market_cap") != "double":
            raise ArtifactInvalid(
                f"{out.path}: contract version 2 needs a market_cap column of "
                "type double"
            )
    if not art.files("exposure"):
        return
    recovered = {s for s, r in rules.items() if r == "recovered"}
    import pyarrow.parquet as pq

    if diag is None:
        diag_rows = set()
    else:
        sub = diag[(diag["scope"] == "exposure") & diag["name"].isin(_RESTANDARDIZE)]
        diag_rows = set(zip(sub["name"], sub["factor_code"], sub["date"]))
    for out in art.files("exposure"):
        frame = pq.read_table(out.abspath, columns=["date", *sorted(recovered)])
        frame = frame.to_pandas()
        for style in sorted(recovered):
            for d in sorted(set(frame.loc[frame[style].notna(), "date"])):
                for name in _RESTANDARDIZE:
                    if (name, style, d) not in diag_rows:
                        raise ArtifactInvalid(
                            f"diagnostic.parquet: no {name} for {style} on {d}, "
                            "which its transformed exposure is recovered from"
                        )


# ---------------------------------------------------------------------------
# The checks' data
# ---------------------------------------------------------------------------
def _exposure_columns(styles: list[str]) -> list[str]:
    """The exposure columns the checks read (contract version 2: ``market_cap``
    is in every exposure file)."""
    return [
        "security_id",
        "date",
        "industry_code",
        "in_estu",
        "imputed",
        "regression_weight",
        "return_imputed",
        "covered",
        "market_cap",
        *styles,
    ]


def _prev_industry(db, store: Optional[Store], model_id, first: date):
    """Industries before the run's first session, from the stored current exposure
    file of the session before it: (each security's industry on that session, what
    the first regression's constraint was built from; each security's industry on
    its last row with one in that file, for a delisting return carried into the run
    after its security departed, fu ADR 0003 C1). (None, None) when there is no
    such file."""
    import pyarrow.parquet as pq

    if store is None:
        return None, None
    prev = repo.factor_previous_session(db, first, CALENDAR)
    if prev is None:
        return None, None
    found = repo.factor_current_exposure_file(db, model_id, prev)
    if found is None:
        return None, None
    path = store.published(found["path"])
    if not path.exists():
        return None, None
    table = pq.read_table(
        path,
        columns=["security_id", "date", "industry_code"],
        filters=[("date", "<=", prev)],
    ).to_pandas()
    on_prev = table[table["date"] == prev].set_index("security_id")["industry_code"]
    known = table[table["industry_code"].notna()].sort_values("date")
    last = known.groupby("security_id")["industry_code"].last()
    return on_prev, last


def _run_data(db, store, art: Artifact, ctx: _Context):
    import pandas as pd

    exposure = art.large("exposure", columns=_exposure_columns(ctx.styles))
    data = fchecks.RunData(
        run_id=art.run_id,
        sessions=ctx.sessions,
        styles=ctx.styles,
        exposure=exposure,
        factor_return=art.small("factor_return"),
        regression_stat=art.small("regression_stat"),
        index_level=art.small("index_level"),
        index_defs={
            k: (v["base_date"], v["base_level"]) for k, v in ctx.index_defs.items()
        },
        summary=art.manifest.get("summary"),
    )
    if ctx.model_id is not None:
        data.prev_levels = repo.factor_index_levels_before(
            db, ctx.model_id, art.date_from
        )
        history = repo.factor_return_history(
            db, ctx.model_id, art.date_from, fchecks.RETURN_OUTLIER_WINDOW
        )
        data.return_history = pd.DataFrame(
            history, columns=["factor_code", "date", "factor_return"]
        )
        estu = repo.factor_estu_history(
            db, ctx.model_id, art.date_from, fchecks.ESTU_SIZE_WINDOW
        )
        data.estu_history = pd.Series(
            {r["date"]: r["n_estu"] for r in estu}, dtype="float64"
        )
        data.prev_industry, data.prev_last_industry = _prev_industry(
            db, store, ctx.model_id, art.date_from
        )
    return data


# ---------------------------------------------------------------------------
# Promotion rows
# ---------------------------------------------------------------------------
def _rows(art: Artifact, ctx: _Context) -> dict:
    fid = ctx.factor_ids

    def frame(name):
        f = art.small(name)
        return [] if f is None else list(f.itertuples(index=False))

    fr = [
        (
            fid[r.factor_code],
            r.date,
            float(r.factor_return),
            _nan(r.std_error),
            _nan(r.t_stat),
        )
        for r in frame("factor_return")
    ]
    rs = [
        (
            r.date,
            int(r.n_obs),
            int(r.n_estu),
            _nan(r.r2),
            _nan(r.adj_r2),
            _nan(r.condition_number),
        )
        for r in frame("regression_stat")
    ]
    cv = [
        (
            r.date,
            int(r.n_factors),
            [float(x) for x in r.packed_upper],
            int(r.half_life_sessions),
        )
        for r in frame("factor_covariance")
    ]
    il = [
        (
            ctx.index_defs[(r.factor_code, r.method)]["index_id"],
            r.date,
            float(r.level),
            _nan(r.index_return),
        )
        for r in frame("index_level")
    ]
    # fu writes no breached flag where a diagnostic has no threshold; the table's
    # column is NOT NULL, and a value with no threshold has breached nothing.
    dg = [
        (
            r.date,
            r.scope,
            r.name,
            None if _nan(r.factor_code) is None else fid[r.factor_code],
            _nan(r.value),
            _nan(r.threshold),
            bool(r.breached) if _nan(r.breached) is not None else False,
        )
        for r in frame("diagnostic")
    ]
    return {
        "factor_returns": fr,
        "regression_stats": rs,
        "covariances": cv,
        "index_levels": il,
        "diagnostics": dg,
    }


def _store_files(art: Artifact, ctx: _Context) -> list[tuple[Any, str]]:
    out = []
    for o in art.outputs:
        if o.dataset == "exposure":
            out.append((o, exposure_path(ctx.model_id, o.year, Path(o.path).name)))
        elif o.dataset == "descriptor":
            out.append((o, descriptor_path(o.year, Path(o.path).name)))
    return out


def _dates_of(art: Artifact, dataset: str) -> list[date]:
    import pyarrow.parquet as pq

    found: set[date] = set()
    for o in art.files(dataset):
        found.update(
            pq.read_table(o.abspath, columns=["date"]).column("date").to_pylist()
        )
    return sorted(found)


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def _finish_renames(db, store: Store, run_id: str) -> int:
    """Publish whatever of an already promoted run is still in staging."""
    done = 0
    for p in repo.factor_partitions(db):
        if p["run_id"] != run_id:
            continue
        if store.publish(run_id, p["path"], p["sha256"]) == "published":
            done += 1
    store.finish(run_id)
    return done


def load_artifact(
    dsn: str, store: Store, directory: Path | str, *, dry_run: bool = False
) -> LoadResult:
    """``fafnir factor load``: validate, stage, check and promote one artifact."""
    try:
        art = open_artifact(directory)
    except ArtifactInvalid as exc:
        return LoadResult("invalid", EXIT_INVALID, message=str(exc))
    model = art.model
    label = None if model is None else f"{model['name']}.{model['version']}"
    result = LoadResult("error", EXIT_ERROR, run_id=art.run_id, model=label)

    with Database(dsn) as db:
        existing = repo.factor_run(db, art.run_id)
        if existing is not None:
            if existing["artifact_sha256"] != art.manifest_sha256:
                result.status, result.exit_code = "invalid", EXIT_INVALID
                result.message = (
                    f"run {art.run_id} is already loaded from a different manifest "
                    f"(sha256 {existing['artifact_sha256']}); a run is immutable, and "
                    "a different result is a different run"
                )
                return result
            result.status, result.exit_code = "already_loaded", EXIT_OK
            if not dry_run:
                result.published = _finish_renames(db, store, art.run_id)
            result.message = f"run {art.run_id} is already loaded" + (
                f"; finished {result.published} rename(s)" if result.published else ""
            )
            return result
        try:
            ctx = _validate_registry(db, art)
        except ArtifactInvalid as exc:
            result.status, result.exit_code = "invalid", EXIT_INVALID
            result.message = str(exc)
            return result

        data = _run_data(db, store, art, ctx)
        conditions = fchecks.run_checks(data)
        result.conditions = [c.as_dict() for c in conditions]
        result.not_checked = fchecks.not_checked()
        errors = [c for c in conditions if c.severity == "error"]
        if dry_run:
            result.status = "dry_run"
            result.exit_code = EXIT_DQ if errors else EXIT_OK
            result.message = (
                f"would refuse run {art.run_id}: {len(errors)} DQ error(s)"
                if errors
                else f"would load run {art.run_id}"
            )
            db.rollback()
            return result

        params = {"run_id": art.run_id, "model": label, "artifact": str(art.root)}
        try:
            with RunLog(
                db,
                source="fu",
                endpoint="factor_load",
                params=params,
                window_from=art.date_from,
                window_to=art.date_to,
            ) as log:
                result.ingestion_run_id = log.run_id
                if errors:
                    params["conditions"] = result.conditions[:50]
                    raise DQFailed(conditions)
                files = _store_files(art, ctx)
                store.stage(
                    art.run_id,
                    [StagedFile(o.abspath, rel, o.sha256) for o, rel in files],
                )
                try:
                    promoted = _promote(db, art, ctx, files, log.run_id)
                    db.commit()
                except BaseException:
                    db.rollback()
                    store.discard_staging(art.run_id)
                    raise
                result.counts = promoted["counts"]
                result.superseded = promoted["superseded"]
                for o, rel in files:
                    if store.publish(art.run_id, rel, o.sha256) == "published":
                        result.published += 1
                store.finish(art.run_id)
                log.rows_inserted = sum(result.counts.values())
                params["counts"] = result.counts
                params["superseded"] = result.superseded
                if conditions:
                    params["conditions"] = result.conditions[:50]
                    repo.write_factor_flags(db, result.conditions)
        except DQFailed:
            result.status, result.exit_code = "dq_failed", EXIT_DQ
            result.message = (
                f"run {art.run_id} refused: {len(errors)} factor DQ error(s) on the "
                "staged data; nothing was promoted"
            )
            return result
        except StoreError as exc:
            result.status, result.exit_code = "error", EXIT_ERROR
            result.message = (
                f"{exc}. If the run was committed, `fafnir factor verify --repair` "
                "finishes its renames."
            )
            return result
        db.commit()
    result.status, result.exit_code = "loaded", EXIT_OK
    result.message = (
        f"loaded run {art.run_id}"
        + (f" ({label})" if label else "")
        + f": {result.published} file(s) published"
        + (f", {len(result.superseded)} run(s) superseded" if result.superseded else "")
    )
    return result


def _promote(db, art: Artifact, ctx: _Context, files, ingestion_run_id) -> dict:
    m = art.manifest
    db.execute("SELECT pg_advisory_xact_lock(hashtext('fafnir.factor.load'))")
    partitions = [
        {
            "dataset": o.dataset,
            "model_id": ctx.model_id if o.dataset == "exposure" else None,
            "year": o.year,
            "path": rel,
            "sha256": o.sha256,
            "row_count": o.row_count,
            "date_from": o.date_from,
            "date_to": o.date_to,
            "columns": [{"name": n, "type": t} for n, t in o.columns],
        }
        for o, rel in files
    ]
    run = {
        "run_id": art.run_id,
        "run_type": m["run_type"],
        "date_from": art.date_from,
        "date_to": art.date_to,
        "fu_version": m["code"]["fu_version"],
        "fu_git_sha": m["code"]["fu_git_sha"],
        "config_hash": None if m["model"] is None else m["model"]["config_hash"],
        "inputs": m["inputs"],
        "manifest": m,
        "artifact_sha256": art.manifest_sha256,
        "row_counts": {o.path: o.row_count for o in art.outputs},
        "host": m["host"],
        "started_at": _ts(m["started_at"]),
        "finished_at": _ts(m["finished_at"]),
        "ingestion_run_id": ingestion_run_id,
    }
    model_sessions = (
        _dates_of(art, "exposure")
        if art.files("exposure")
        else (ctx.sessions if ctx.model_id is not None else [])
    )
    return repo.promote_factor_run(
        db,
        run=run,
        model_id=ctx.model_id,
        model_sessions=model_sessions,
        descriptor_sessions=_dates_of(art, "descriptor"),
        partitions=partitions,
        **_rows(art, ctx),
    )


# ---------------------------------------------------------------------------
# The store against its register
# ---------------------------------------------------------------------------
@dataclass
class VerifyReport:
    problems: list[dict] = field(default_factory=list)
    repaired: list[dict] = field(default_factory=list)
    pruned: list[dict] = field(default_factory=list)
    checked: int = 0

    @property
    def exit_code(self) -> int:
        return EXIT_DQ if self.problems else EXIT_OK

    def as_dict(self) -> dict:
        return {
            "checked": self.checked,
            "problems": self.problems,
            "repaired": self.repaired,
            "pruned": self.pruned,
            "exit_code": self.exit_code,
        }


def verify_store(
    db: Database,
    store: Store,
    *,
    repair: bool = False,
    deep: bool = True,
    prune_superseded: bool = False,
    retention_days: int = SUPERSEDED_RETENTION_DAYS,
    artifact_dir: Optional[Path] = None,
    artifact_retention_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> VerifyReport:
    """``fafnir factor verify``: every registered file is published with its
    checksum and rows; nothing outside staging is unregistered; no staging is left
    over. ``repair`` finishes an unfinished rename and removes staging of runs the
    database never recorded (or whose files are all published); it never deletes a
    published file. ``prune_superseded`` removes the files of runs superseded more
    than ``retention_days`` ago, with their register rows (ADR 0026 §7), and, with
    an ``artifact_dir``, the loaded run artifacts older than
    ``artifact_retention_days``. The caller commits."""
    import pyarrow.parquet as pq

    report = VerifyReport()
    now = now or datetime.now(timezone.utc)
    rows = repo.factor_partitions(db)
    registered = {r["path"] for r in rows}
    by_run: dict[str, list[dict]] = {}
    for r in rows:
        by_run.setdefault(r["run_id"], []).append(r)

    cutoff = now - timedelta(days=retention_days)
    prunable = []
    finished: set[str] = set()  # runs whose renames this repair completed
    for r in rows:
        report.checked += 1
        published = store.published(r["path"])
        if (
            prune_superseded
            and r["run_status"] == "superseded"
            and r["superseded_at"] is not None
            and r["superseded_at"] < cutoff
        ):
            prunable.append(r)
            continue
        if not published.exists():
            staged = store.staged(r["run_id"], r["path"])
            if staged.exists():
                problem = {
                    "problem": "unfinished_rename",
                    "path": r["path"],
                    "run_id": r["run_id"],
                }
                if repair:
                    store.publish(r["run_id"], r["path"], r["sha256"])
                    report.repaired.append(problem)
                    finished.add(r["run_id"])
                else:
                    report.problems.append(problem)
            else:
                report.problems.append(
                    {"problem": "missing", "path": r["path"], "run_id": r["run_id"]}
                )
            continue
        rows_on_disk = pq.ParquetFile(published).metadata.num_rows
        if rows_on_disk != r["row_count"]:
            report.problems.append(
                {
                    "problem": "row_count",
                    "path": r["path"],
                    "registered": r["row_count"],
                    "on_disk": rows_on_disk,
                }
            )
        elif deep and sha256_file(published) != r["sha256"]:
            report.problems.append({"problem": "checksum", "path": r["path"]})

    for r in prunable:
        store.remove(r["path"])
        report.pruned.append({"path": r["path"], "run_id": r["run_id"]})
    repo.delete_factor_partitions(db, [r["partition_id"] for r in prunable])

    pruned = {p["path"] for p in report.pruned}
    for rel in sorted(store.published_files() - registered - pruned):
        report.problems.append({"problem": "unregistered", "path": rel})

    staging = store.staging_runs()
    known = repo.factor_known_run_ids(db, staging)
    for run_id in staging:
        if run_id in finished:
            store.finish(run_id)  # its renames were just completed above
            continue
        if run_id in known:
            pending = [
                r
                for r in by_run.get(run_id, [])
                if not store.published(r["path"]).exists()
            ]
            if pending:
                continue  # an unfinished rename, reported above
        problem = {"problem": "staging_leftover", "run_id": run_id}
        if repair:
            store.discard_staging(run_id)
            report.repaired.append(problem)
        else:
            report.problems.append(problem)

    if (
        prune_superseded
        and artifact_dir is not None
        and artifact_retention_days is not None
    ):
        report.pruned.extend(
            _prune_artifacts(db, Path(artifact_dir), artifact_retention_days, now)
        )
    return report


def _prune_artifacts(db, artifact_dir: Path, days: int, now: datetime) -> list[dict]:
    """Delete loaded run artifacts older than ``days`` (ADR 0026 §7): a directory
    named for a run the database holds, with a manifest, untouched that long."""
    if not artifact_dir.is_dir():
        return []
    candidates = [
        p
        for p in artifact_dir.iterdir()
        if p.is_dir() and _RUN_DIR.match(p.name) and (p / "manifest.json").is_file()
    ]
    known = repo.factor_known_run_ids(db, [p.name for p in candidates])
    cutoff = now.timestamp() - days * 86400
    out = []
    for p in candidates:
        if p.name in known and (p / "manifest.json").stat().st_mtime < cutoff:
            shutil.rmtree(p)
            out.append({"artifact": str(p), "run_id": p.name})
    return out


# ---------------------------------------------------------------------------
# Model versions: purge and production
# ---------------------------------------------------------------------------
class VersionRefused(ValueError):
    """A purge or promotion the retention rule or the registry does not allow."""


def _version(db, name: str, version: str) -> dict:
    row = repo.factor_model_by_label(db, name, version)
    if row is None:
        raise VersionRefused(f"model {name}.{version} is not in the registry")
    return row


def purge_model_version(
    db: Database, store: Store, name: str, version: str, *, dry_run: bool
) -> dict:
    """``fafnir factor purge``: remove a model version's security-level files.

    Refused for the production version and for the one before it, which the
    retention rule keeps (ADR 0026 §7). The run records, manifests and small
    tables stay. The caller commits.
    """
    row = _version(db, name, version)
    if row["status"] == "production":
        raise VersionRefused(f"{name}.{version} is production; its files are kept")
    versions = repo.factor_model_versions(db, name)
    prior = next((v for v in versions if v["status"] == "superseded"), None)
    if prior is not None and prior["model_id"] == row["model_id"]:
        raise VersionRefused(
            f"{name}.{version} is the version before production; the retention rule "
            "keeps its files (ADR 0026 §7)"
        )
    parts = repo.factor_model_partitions(db, row["model_id"])
    if not dry_run:
        for p in parts:
            store.remove(p["path"])
        repo.delete_factor_partitions(db, [p["partition_id"] for p in parts])
    return {
        "model": f"{name}.{version}",
        "files": [p["path"] for p in parts],
        "rows": sum(p["row_count"] for p in parts),
        "dry_run": dry_run,
    }


def promote_model_version(
    db: Database, name: str, version: str, *, dry_run: bool
) -> dict:
    """``fafnir factor promote``: make a published version production (ADR 0026
    §5). It must have left draft and have a promoted run. The caller commits."""
    row = _version(db, name, version)
    if row["status"] == "draft":
        raise VersionRefused(f"{name}.{version} is a draft; publish it first")
    if row["status"] == "production":
        return {
            "model": f"{name}.{version}",
            "changed": False,
            "demoted": [],
            "dry_run": dry_run,
        }
    runs = [
        r
        for r in repo.factor_runs(db, model=f"{name}.{version}")
        if r["version"] == version and r["status"] == "promoted"
    ]
    if not runs:
        raise VersionRefused(
            f"{name}.{version} has no loaded run; load its backfill and review its "
            "diagnostics before it becomes production"
        )
    current = [
        v["version"]
        for v in repo.factor_model_versions(db, name)
        if v["status"] == "production"
    ]
    demoted = current
    if not dry_run:
        demoted = repo.set_factor_model_production(db, row["model_id"], name)
    return {
        "model": f"{name}.{version}",
        "changed": True,
        "demoted": demoted,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------------------
# The checks on stored data (`fafnir dq run`; ADR 0029 §5)
# ---------------------------------------------------------------------------
#: The nightly re-checks the models whose runs loaded in the last this many days,
#: over those runs' dates.
STORED_RECHECK_DAYS = 7


def _stored_run_data(
    db,
    store: Optional[Store],
    model_id: int,
    label: str,
    date_from: date,
    date_to: date,
):
    """A model's current, stored series over ``date_from``..``date_to`` as one
    :class:`fafnir.factor.checks.RunData`: what the run-level checks judge on
    the nightly, whichever runs the rows now belong to."""
    import pandas as pd
    import pyarrow.parquet as pq

    sessions = repo.factor_sessions(db, date_from, date_to, CALENDAR)
    factors = repo.factor_model_factors(db, model_id)
    styles = [f["code"] for f in factors if f["role"] == "style"]
    small = repo.factor_current_small_tables(db, model_id, date_from, date_to)
    data = fchecks.RunData(
        run_id=label,
        sessions=sessions,
        styles=styles,
        factor_return=pd.DataFrame(
            small["factor_return"], columns=["factor_code", "date", "factor_return"]
        ),
        regression_stat=pd.DataFrame(
            small["regression_stat"], columns=["date", "n_estu"]
        ),
        index_level=pd.DataFrame(
            small["index_level"],
            columns=["factor_code", "method", "date", "level", "index_return"],
        ),
        index_defs={
            k: (v["base_date"], v["base_level"])
            for k, v in repo.factor_index_defs(db, model_id).items()
        },
        key_base={"model": label, "from": str(date_from), "to": str(date_to)},
    )
    data.prev_levels = repo.factor_index_levels_before(db, model_id, date_from)
    data.return_history = pd.DataFrame(
        repo.factor_return_history(
            db, model_id, date_from, fchecks.RETURN_OUTLIER_WINDOW
        ),
        columns=["factor_code", "date", "factor_return"],
    )
    data.estu_history = pd.Series(
        {
            r["date"]: r["n_estu"]
            for r in repo.factor_estu_history(
                db, model_id, date_from, fchecks.ESTU_SIZE_WINDOW
            )
        },
        dtype="float64",
    )
    if store is None:
        return data
    current = repo.factor_current_runs(db, model_id, date_from, date_to)
    frames = []
    for f in repo.factor_current_exposure_files(db, model_id, date_from, date_to):
        path = store.published(f["path"])
        if not path.exists():
            continue  # factor_store_register reports it
        have = set(pq.read_schema(path).names)
        table = pq.read_table(
            path,
            columns=[c for c in (*_exposure_columns(styles), "run_id") if c in have],
            filters=[("date", ">=", date_from), ("date", "<=", date_to)],
        ).to_pandas()
        mine = table["date"].map(current) == table["run_id"]
        frames.append(table[mine])
    if frames:
        data.exposure = pd.concat(frames, ignore_index=True)
        data.prev_industry, data.prev_last_industry = _prev_industry(
            db, store, model_id, date_from
        )
    return data


def recheck_spans(runs: list[dict]) -> list[tuple[int, date, date]]:
    """The spans the nightly re-checks, as ``(model_id, date_from, date_to)``: per
    model and calendar year a recently loaded run reaches, from the first date
    those runs hold in the year to the last.

    The cut bounds what one span holds in memory. The checks read a span's whole
    exposure series at once, and a full history loaded in one week is 28 years of
    it: 38 million rows, which the DQ unit's memory limit stopped on 2026-12-26.
    A year is what fu's ``backfill --chunk year`` writes as one run, so each is
    judged as its loader judged it; and what crosses a cut is still judged, as at
    any run's first session, from the stored series before it (``prev_*``, the
    return and estimation-universe histories). A span within one year is the span
    the nightly always used, so the conditions of an ordinary night keep their
    keys."""
    reach: dict[int, list[tuple[date, date]]] = {}
    for r in runs:
        reach.setdefault(r["model_id"], []).append((r["date_from"], r["date_to"]))
    out: list[tuple[int, date, date]] = []
    for model_id in sorted(reach):
        ranges = reach[model_id]
        lo = min(f for f, _ in ranges)
        hi = max(t for _, t in ranges)
        for year in range(lo.year, hi.year + 1):
            start, end = date(year, 1, 1), date(year, 12, 31)
            inside = [(f, t) for f, t in ranges if f <= end and t >= start]
            if inside:
                first = max(start, min(f for f, _ in inside))
                last = min(end, max(t for _, t in inside))
                out.append((model_id, first, last))
    return out


def stored_conditions(db: Database, store: Optional[Store]) -> list[fchecks.Condition]:
    """Every factor DQ condition on what is stored now: the run-level checks over
    each model whose runs loaded recently (:data:`STORED_RECHECK_DAYS`), the store
    against its register (``factor_store_register``, without checksums: the
    nightly reads row counts from the footers, and ``fafnir factor verify`` reads
    every byte), and the production models' gaps (``factor_run_gap``)."""
    import gc

    import pyarrow as pa

    out: list[fchecks.Condition] = []
    runs = repo.factor_runs_loaded_since(db, STORED_RECHECK_DAYS)
    labels = repo.factor_model_labels(db) if runs else {}
    for model_id, lo, hi in recheck_spans(runs):
        data = _stored_run_data(db, store, model_id, labels[model_id], lo, hi)
        out.extend(c for c in fchecks.run_checks(data))
        # One span's exposures at a time: a full history's are tens of millions
        # of rows, more than the nightly unit's memory (2026-12-26). Freed is not
        # returned: Arrow's pool keeps what it freed, some 550 MB after a year's
        # exposures, and dorq starts beside this process under the same limit,
        # which stopped the unit on 2026-12-29.
        del data
        gc.collect()
        pa.default_memory_pool().release_unused()
    if store is not None:
        report = verify_store(db, store, deep=False)
        for p in report.problems:
            key = {k: str(v) for k, v in p.items() if k in ("path", "run_id")}
            out.append(
                fchecks.Condition(
                    "factor_store_register",
                    "error",
                    {"problem": p["problem"], **key},
                    p,
                )
            )
    for g in repo.factor_production_gaps(db, CALENDAR):
        out.append(
            fchecks.Condition(
                "factor_run_gap",
                "error",
                {"model": f"{g['name']}.{g['version']}", "date": str(g["trade_date"])},
                {"reason": "no current run for a session of the production model"},
            )
        )
    return out
