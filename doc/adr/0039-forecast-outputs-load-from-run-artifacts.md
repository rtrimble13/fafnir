# ADR 0039: Forecast outputs are loaded from norn's run artifacts; series are registry definitions

- Status: Accepted (G1, 2026-12-06)
- Status note (2026-12-14, #361): **§3, §4 and §6 built** in fafnir 3.43.0 (VM-A7,
  A7.1): `fafnir forecast load|runs|verify` for the security-level files. Small tables
  are refused whole until they load; `promote` and `purge` (§5) are A7.2 (#362). The
  only import from `fafnir.factor` is `sha256_file`.
- Status note (2026-12-14, #362): **§5 built** in fafnir 3.45.0 (VM-A7, A7.2; merged as 3.44.0, which #430 had released):
  `fafnir forecast promote` (with the evaluation report per challenger, or a CMA's
  owner review, recorded in `ops.ingestion_run`) and `purge`.
- Status note (2026-12-15, norn#23): the manifest's datasets gain `cma_implied`
  (fafnir , migration 0068), a small table refused whole until the small-table load
  of VM-A7, as `cma` is. The change is additive, every manifest valid before is valid
  after, so it stays `contract_version` 1 under decision 2 ("a breaking change is a new
  version"); norn vendors the new copy byte for byte.
- Status note (2026-12-18): **the CMA run's small tables load** in fafnir 3.70.0
  (VM-A7): `cma`, `cma_implied`, `asset_class_covariance` (gathered from norn's
  flat cells) and `aggregate_forecast`, at the origins the run is designated for,
  replacing the model's rows there (§3 step 4; ADR 0040 §4). `param` and
  `aggregate_state` stay refused whole until a run writes them.
- Status note (2026-12-29, norn#107): §7's rule that a challenger becomes `active` only
  after beating its benchmark has one exception, a CMA version's. Its series are
  reported and not tested, so the owner's recorded review names the one each class
  serves, and those are `active` in the registry file of the published version (norn
  ADR 0008, amendment of 2026-12-29). The contract does not change.
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q3 (c), (d) and (e), and Q10)
- To be implemented by: milestones VM-A2 (the contract, the registry and
  `fafnir forecast registry sync`), VM-A6 (norn's writer and lifecycle commands) and
  VM-A7 (`fafnir forecast load|runs|verify|promote|purge`) of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md) (the factor
  loader, whose pattern this copies), [ADR 0038](0038-forecast-storage.md) (where
  the outputs land), [ADR 0040](0040-forecast-point-in-time-rules.md) (what a run
  may contain), norn ADR 0006 (in norn's
  [docs/adr/](https://github.com/rtrimble13/norn/tree/main/docs/adr)), fu's CLAUDE.md invariant 10
  (how fu vendors the factor contract)
- RV-IDs: RV3, RV4, RV7, RV17

## Context

norn computes and fafnir stores ([ADR 0037](0037-forecast-platform.md)). The factor
platform already answered how a computation outside fafnir hands over its outputs:
a run artifact, a manifest that is a contract, and a loader that validates, stages,
checks and promotes (ADR 0026). That path is built, and fu's M9 depends on it.

Two constraints are specific to this project. The factor loader may not be
refactored while M9 is open (RV14). And forecasts are added and removed more often
than factors are: the catalog grows by series (a target at a level and horizons,
from one method), and the owner wants that without a schema change (RV7).

## Decision

1. **norn writes a run artifact; fafnir loads it.** A run is one execution of norn
   for one model version over a range of origins. Its artifact is a directory,
   `<run_id>/`, holding `manifest.json` and the Parquet files of ADR 0038 §2. norn
   has no write access to the database or the store.

2. **The manifest is the contract.** `doc/schemas/forecast-manifest.schema.json`
   and `doc/schemas/forecast-registry.schema.json`, `contract_version` 1 and
   `registry_version` 1, are fafnir's. norn vendors them byte for byte and validates
   the same example documents, as fu does the factor contract; a test in each
   repository holds the copies equal. A breaking change is a new version of either,
   released in step. The manifest carries what ADR 0026 §2 lists, adapted:
   - `contract_version`, `run_id` (a UUID norn generates), run type (`daily`,
     `backfill` or `research`), and the range of origins;
   - the model by `name`, `version` and `config_hash`, never by fafnir's id;
   - norn's version and git commit, and the pinned `arch` version;
   - start and end times and the host;
   - the inputs: the lineage block of every `duk` read (ADR 0025), including the fu
     run each delisting return was read from;
   - the outputs: per file, its path, sha256, rows, origins and columns with types;
   - counts the loader checks: rows per origin and level, fits, fallbacks,
     non-convergence, refusals, rows flagged `input_dq`, and pending targets.

   The manifest states the provenance norn claims (`live` for a `daily` run,
   `backfilled` otherwise; norn ADR 0006). The loader decides it, per origin, by
   [ADR 0040](0040-forecast-point-in-time-rules.md) §3: a `live` claim that fails
   the rule is stored as `backfilled` and the load says so; a `backfilled` claim is
   never upgraded. The run id is derived by norn from everything that determines
   the output, so an identical re-run is the same run.

3. **`fafnir forecast load` copies the factor loader's steps**, and a failure in any
   of the first three changes nothing a reader can see:
   1. **Validate.** The manifest parses against its schema; every file exists and
      matches its sha256, rows, columns and origins; no file is present that the
      manifest does not list; the model version and every series are registered
      with the same hash; origins are sessions.
   2. **Stage.** Small outputs are `COPY`ed into temporary tables; Parquet files are
      copied into the store's staging directory and their checksums verified.
   3. **Check.** The structural checks of [ADR 0042](0042-forecast-data-quality.md)
      run against the staged data. An error refuses the load (exit 4).
   4. **Promote.** One transaction writes the run record, inserts the small tables,
      registers the files, and updates the designation of ADR 0040; the files are
      then renamed into place.

   The load is recorded in `ops.ingestion_run`. Promotions are serialized by an
   advisory lock. Exit codes are the factor loader's: 0, 1, 2, 3 (input refused),
   4 (a check failed).

4. **Idempotent by `run_id`; tampering refused.** Loading a promoted `run_id` again
   changes nothing and says so, and finishes any rename a crash left. The same
   `run_id` with different content (a manifest or file checksum that differs from
   the record) is refused: a run is immutable, and a different result is a
   different run. A file whose bytes do not match the manifest is refused.

5. **The other commands.** `fafnir forecast runs` lists runs with their record;
   `verify` compares the store with its register and repairs an unfinished rename
   (`--repair`) or prunes superseded files past retention (`--prune-superseded`);
   `promote --model NAME --version V` makes a published version production; `purge`
   removes a version's security-level files under ADR 0038 §5. `promote` and `purge`
   are operator commands with `--dry-run` and `--yes`.

6. **Sharing code with the factor loader.** The forecast loader is its own module
   (`fafnir.forecast`, beside `fafnir.factor`) and imports only helpers M9 does not
   change and that are already generic, such as `fafnir.factor.artifact.sha256_file`.
   Which others qualify is confirmed at VM-A7 against `fafnir.factor` as it then
   stands; anything factor-specific (`Store.published_files` names the factor
   datasets, for example) is copied, not imported. Generalizing the two loaders into
   one is a later item, after the factor platform's M12.

7. **The registry** (RV7), synced by `fafnir forecast registry sync <file>` from the
   file norn writes (`norn registry export`), with `--dry-run`:
   - **Model definitions and versions.** A version carries its configuration and
     `config_hash` (the sha256 of its canonical model document, computed in one place
     in norn, `norn.artifacts.registry.config_hash`, by fafnir's rule, which this
     contract states: the model name, family, start date, full configuration and
     series list, as canonical JSON). Statuses `draft`, `published`,
     `production`, `superseded`; exactly one production version per model name.
     Once a version leaves `draft` its definition is frozen by trigger, as
     `factor.model_def` is. Only a `research` run loads for a draft version, as for the factor
     platform; a candidate is evaluated on those runs.
   - **Series definitions.** **A series is target × model × horizon set × level**,
     where the model is a method of a model version (for example the GJR-skew-t
     method of `us_vol_v1@1`), with a role, `benchmark` or `challenger` (norn ADR
     0008). Instruments are never registered: they enter and leave a series by the
     coverage rule of ADR 0037. A series' lifecycle status is `research`,
     `candidate` (in a model version, draft or published, computed, stored and
     scored against its benchmark, never served as the default), `active` (in a
     published version and eligible to be served: the benchmark, or a challenger that
     beat it), `deprecated` or `retired`.
   - **Promotion.** A challenger becomes `active` only in a model version published
     after it beat its benchmark out of sample, by the owner's decision at G3 or G6
     (ADR 0037 §3), with the evaluation report it rests on. The benchmark series
     stays active beside it. `production` and `superseded` are set only by
     `fafnir forecast promote`.
   - **Retire and purge.** Retirement is soft. A series of the production version
     is first removed in a new version (`norn model new --remove`), held
     `deprecated` until that version is production, then `retired` by `norn series
     retire` and a sync: production stops computing it and its history stays
     readable.
     Removing its files is a separate operator act, `fafnir forecast purge`.
   - **Phase B.** A series that reads fu's outputs names the fu model version
     (name, version, `config_hash`) it reads, and a run of it is refused if its
     manifest's fu lineage names another.

## Consequences

- Compute and storage stay separated: norn runs anywhere that reads through `duk`,
  and only the loader holds a writable role.
- Two loaders with one pattern exist until the factor platform's M12 is done. A
  fix to one is checked against the other by hand; the generalization item says so.
- Adding a forecast is a registry change and, where the method is new, a new model
  version. It is never a schema change.
- The contract is an interface between two repositories, released in step.

## Alternatives considered

- **Extend `fafnir factor load` and its contract** (Q3 option 2). Less code, but it
  changes what fu's M9 depends on.
- **norn writes to the database through `duk`, or directly.** No staging gate, a
  writable role outside fafnir, and `duk` would stop being read-only.
- **Register instruments as series.** Thousands of rows that follow the coverage
  rule anyway, and a registry change every time a security lists or delists.
- **A series lifecycle without a separate purge.** Retiring would destroy history
  a backtest may still need.

## What this does not decide

- Column lists and the canonical model document: the schemas at VM-A2.
- norn's commands and run state: norn's ADRs and roadmap.

## Amendment (2026-12-16): a score run names the runs it scored

A `norn score` run reads earlier forecast runs' artifacts from disk, not through
`duk`, so its inputs were neither a lineage block nor a `norn_state`. Contract 1 gains
a third kind of input, additively: `norn_run`, with the scored run's `run_id`, the
sha256 of its `manifest.json`, its model (name, version, `config_hash`) and the
provenance its forecasts were scored as. A score run's accuracy artifact lists every
run it scored this way, beside its reads' lineage blocks
([schemas README](../schemas/README.md)). `contract_version` stays 1: every manifest
valid before is valid now, and the loader stores the inputs as it stores the others.

The same amendment adds an optional top-level `purpose`, `score` or `rescore_pending`,
which only a score run carries. The loader keys the pending rescoring of ADR 0040 §8 off
`rescore_pending` rather than inferring it from the rows. A run with a purpose writes
only `security_target`, `aggregate_target`, `pending_target`, `accuracy` and
`diagnostic`. The contract keeps accuracy out of a realized-set run, so a score run is
two runs: its targets with model null, and its accuracy per model, each with the same
purpose.

## Amendment (2026-12-25): a compute run names the runs it read

norn's `us_ret_v1` (its ADR 0006, amendment of 2026-12-25) forecasts returns from another
model's variance and another's equity premium, read from those runs' artifacts. Its
manifest names both runs as `norn_run` inputs, the entry a score run already uses, so a
return traces to the volatility and the premium behind it.

The schema does not change: it allows a `norn_run` input on any run. The loader's rule
does. Each run named must be loaded, from the manifest named, of the model named, and
stored under the provenance named (or mixed), as before. Only a run with a `purpose` must
also name runs of its **own** model; a compute run's are other models'. It follows that
the runs load in order: volatility and CMAs, then returns.
