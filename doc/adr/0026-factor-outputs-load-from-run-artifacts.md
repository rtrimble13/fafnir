# ADR 0026: Factor outputs are loaded from `fu`'s run artifacts; model versions are immutable

- Status: Accepted
- Date: 2026-12-02
- Implemented by: migration 0049, `fafnir factor registry sync` and the manifest
  schema (fafnir 3.13.0); `fafnir factor load`, `runs`, `verify`, `promote` and
  `purge` (`fafnir.ingest.factors`, fafnir 3.19.0; amendment below); contract
  version 2 (fafnir 3.20.0; amendment below); migration 0055 and the reads of
  `duk factor` (fafnir 3.21.0; amendment below). Milestones M2, M6, M4b and M7 of the
  [factor platform roadmap](../plans/factor-platform-roadmap.md)
- Related: [ADR 0015](0015-multi-vendor-provenance-and-precedence.md) (provenance on
  every row), [ADR 0023](0023-factor-data-platform.md),
  [ADR 0024](0024-factor-storage-postgres-and-parquet.md) (the store these land in),
  [ADR 0025](0025-bulk-point-in-time-panel-reads.md) (the lineage blocks a manifest
  carries)
- R-IDs: R2, R3, R4, R6, R9, R11

## Context

`fu` computes the factor model and fafnir stores it (ADR 0023). Something has to
carry the outputs from one to the other. Two shapes were possible: `fu` writes to
the database itself, or `fu` writes files and a fafnir loader ingests them.

fafnir's loaders already share a pattern ([ingestion.md](../ingestion.md)): land
the input, validate at the boundary, stage with `COPY`, upsert on the natural key,
and record the run. Sharadar's files follow it with a ledger of files on disk.
Nothing outside `fafnir_ingest` writes to the warehouse.

A model also changes. A factor is added, a methodology is revised, source data is
restated. What happens to the stored outputs in each case has to be decided before
the first row is loaded, because it fixes the keys.

## Decision

### 1. `fu` writes a run artifact; fafnir loads it

A **run** is one execution of `fu` over a date range for one model version. Its
**artifact** is a directory:

```
<run_id>/
  manifest.json
  descriptor/year=YYYY/*.parquet
  exposure/model=<name>.<version>/year=YYYY/*.parquet   (see the amendment below)
  factor_return.parquet
  regression_stat.parquet
  factor_covariance.parquet
  index_level.parquet
  diagnostic.parquet
```

The file names and layout are the artifact contract, stated identically in `fu`'s
ADR 0006 ("Data comes in through duk; results go out as run artifacts"). The two
security-level datasets have the columns of ADR 0024 §2; the five small files map
one to one onto the `factor` tables of the same names.

`fu` has no write access to the database or the store. It writes the directory and
exits. `fafnir factor load <dir>` does the rest.

### 2. The manifest is the contract

`manifest.json` carries:

- `contract_version` (1 for this ADR), so the contract can change deliberately;
- `run_id` (a UUID `fu` generates), the run type (`daily`, `backfill` or
  `research`), and the date range;
- the model: `model_id`, name, version, `model_family`, and the hash of its full
  configuration;
- the code: `fu` version and git commit;
- the run's start and end times, and the host it ran on;
- the inputs: the lineage block of every bulk read the run made (ADR 0025);
- the outputs: for each file, its path, sha256, row count, date range and column
  list with types;
- summary counts the loader can check against the files: securities per day, the
  size of the estimation universe, imputation counts.

The loader and `fu` are tested against the same manifest schema, kept in this
repository and vendored by `fu` (the contract test of the
[test strategy](../plans/factor-platform-test-strategy.md)).

### 3. Validate, stage, check, promote

`fafnir factor load` runs four steps, and a failure in any of the first three
changes nothing a reader can see.

1. **Validate.** The manifest parses against its schema. Every file exists and
   matches its sha256, row count and columns. The model and every factor are in
   the registry with the same configuration hash. The date range holds only
   sessions.
2. **Stage.** Small outputs are `COPY`ed into temporary tables. Parquet files are
   copied into the store's staging directory.
3. **Check.** The factor DQ checks run against the staged data
   ([ADR 0029](0029-factor-pipeline-operations.md)): standardization moments, the
   industry constraint, coverage against the universe, index levels against factor
   returns, row counts against the manifest.
4. **Promote.** One transaction writes `factor.run`, upserts the small tables on
   their natural keys, registers the Parquet files in `factor.partition`, and marks
   this run current for its model and dates. The files are then renamed into place
   (ADR 0024 §3).

The run is recorded in `ops.ingestion_run` like any other load, with the
`run_id` in its parameters.

### 4. Loading is idempotent by `run_id`

Loading an artifact whose `run_id` is already promoted does nothing and says so.
Loading the same `run_id` with different content (a checksum that differs from the
register) is refused: a run is immutable, and a different result is a different
run.

### 5. A model version is immutable

Any change that alters a model's outputs creates a new model version: a change to
its factor set, its methodology, its estimation-universe rule or its parameters.
The configuration hash in `factor.model_def` is the test; two configurations with
different hashes are different versions. A published version's definition is never
edited.

Exactly one version of a model is **production** at a time. Promoting a new
version to production is an explicit command, after its backfill is loaded and its
diagnostics reviewed.

### 6. Revised source data: the latest run is current

When a restatement or a vendor correction changes an input, the affected dates are
recomputed as a new run under the same model version. The new run becomes current
for those dates. `factor.run` keeps every run, with its manifest, so what was
current when is always answerable. The superseded run's security-level files are
removed after the retention period of §7; its small-table rows are replaced.

fafnir does not keep a full bitemporal history of factor values. A report issued
last quarter can be explained from the run record and reproduced from the
manifest, given the inputs as they were. It cannot be re-read from the store after
the dates are recomputed.

### 7. Retention

| What | Kept |
|---|---|
| `factor.run` rows and manifests | always |
| Small tables (factor returns, covariance, indices, statistics, diagnostics) | every model version |
| Security-level Parquet for the production version and the one before it | always |
| Security-level Parquet for older versions | removed by `fafnir factor purge`, an explicit command with a dry run |
| Security-level Parquet of a superseded run (its dates were recomputed under the same model version) | 30 days after it was superseded, then removed by the nightly; its `factor.run` row and manifest stay |
| Run artifact directories after a successful load | 30 days, then deleted; the store holds the data |
| Raw descriptors | one current set; they are model-independent |

### 8. Reproducing a run

`fu run reproduce <manifest>` recomputes a run from its manifest. The tolerance is
`fu`'s (its ADR 0006) and is repeated here because the loader's tests and the
Phase 4 validation use it: flags, counts and identifiers must be identical, and
floating-point values must agree within 1e-9 relative, on the same library
versions. A re-run whose input lineage differs from the manifest's reports the
difference first; inputs that have changed are a different computation, not a
failed reproduction.

## Consequences

- Compute and storage are separated. `fu` can run anywhere that can read through
  `duk` and hand over a directory; only the loader holds a writable role.
- A failed or interrupted load leaves the previous state intact, and the artifact
  can be loaded again.
- The artifact is an audit trail: what was computed is on disk before anything is
  stored, and the manifest says from what.
- Comparing a new model version with the current one is possible from the store,
  because two versions are kept. Comparing with a version older than that means
  recomputing it from its manifest.
- The manifest schema is an interface between two repositories. A change to it is
  a coordinated release of both, and `contract_version` is how each knows.

## Alternatives considered

- **`fu` writes through `duk`, or directly.** Fewer moving parts. `fu` would need
  a writable role, there would be no staging gate between a computation and the
  warehouse, and `duk` would stop being read-only.
- **Full bitemporal factor history.** Every superseded value kept, so any past
  report can be re-read exactly. It multiplies the largest dataset and complicates
  every read, for a need (reproducing historical reports as issued) the owner does
  not have.
- **Keep security-level data for the production version only.** The smallest
  footprint, about 4 to 6 GB less. A regression in a new version could then be
  examined only by recomputing the old one.
- **Edit a model version in place for "small" changes.** There is no small change:
  one more factor in a multivariate regression moves every factor return.

## Amendment (2026-12-02): how a run names its model

Found while building M2. `fu` cannot know fafnir's `model_id` when it writes a
run: the id is assigned by `fafnir factor registry sync`. So:

- The manifest identifies the model by `name`, `version` and `config_hash`;
  `model.model_id` is optional (`doc/schemas/factor-manifest.schema.json`).
- `config_hash` is the sha256 of the model document (family, start date,
  configuration and the factor list with each factor's role, position, definition
  version, orthogonalization and weights), in the canonical form
  [operations.md](../operations.md#the-factor-registry) states. A changed factor
  set is therefore a changed hash.
- In a run artifact the exposure path is `exposure/model=<name>.<version>/year=YYYY/`
  (for example `model=us_equity_v1.1`). The loader resolves name, version and hash
  to `model_id`, refuses a run whose hash is not a registered model version, and
  stores the files in the warehouse's store under `model=<model_id>`, as ADR 0024
  lays out.
- `doc/schemas/` is the authoritative home of the manifest and registry schemas;
  `fu` vendors copies and both repositories validate the same example documents.

## Amendment (2026-12-03): what M6 built

The loader is `fafnir.ingest.factors`, the artifact reader `fafnir.factor.artifact`
and the store `fafnir.factor.store`. It follows §1 to §8. Where it decides
something this ADR left open, or departs from it:

1. **Validation is stricter than §3 lists.** A file in the artifact the manifest
   does not list is refused, so nothing unvouched-for is staged. A security-level
   file's name starts with its `run_id`, and keeps it in the store, so two runs'
   files of one year never collide. Each file's dates are read from its `date`
   column, not its footer. "Sessions" are fafnir's NYSE calendar.
2. **A draft model's runs.** Only a `research` run of a draft model loads; a
   `daily` or `backfill` run needs the version published, so nothing the nightly
   relies on can sit on a definition that may still change.
3. **The transformed columns** (`fu`'s ADR 0006, amendment item 4). An exposure file
   whose `<style>__transformed` columns are not exactly the model's
   `config.artifact.transformed_stored_for` is refused; where
   `transformed_recovered_from` names the `restandardize_*` diagnostics, a style
   that has them must have them on every date it has exposures. Those rows are in
   `factor.diagnostic`, which is never pruned, so they outlive any exposure file.
4. **`diagnostic.breached`.** `fu` writes it NULL for a statistic with no
   threshold; the column is NOT NULL, and the loader stores false. A statistic with
   no threshold has breached nothing.
5. **Errors and warnings.** An `error` condition on staged data refuses the load
   (exit 4) and is recorded on the load's `ops.ingestion_run` (`params.conditions`),
   not as a flag: there is no stored row for a flag to describe. A loaded run's
   warnings are written as flags.
6. **Idempotency and repair.** Loading a run already loaded also finishes any rename
   a crash after its commit left, the same repair `fafnir factor verify --repair`
   makes. Promotions are serialized by an advisory lock.
7. **Retention.** The 30 days of §7 for a superseded run's files are
   `[factor] artifact_retention_days`, the setting that already governs the
   artifacts. The nightly applies both (`fafnir factor verify --prune-superseded`).
8. **The schema at run time.** The loader validates manifests with `jsonschema`, now
   a runtime dependency. The package carries copies of `doc/schemas/*.schema.json`
   (`fafnir/factor/schemas/`), and a test holds them byte-equal: `doc/schemas`
   stays the authoritative home `fu` vendors from.


## Amendment (2026-12-03): contract version 2, and what fu's diagnostics write

Found by M6, decided with M4b ([ADR 0030](0030-estimation-universe-attributes-point-in-time.md));
fafnir 3.20.0. `doc/schemas/factor-manifest.schema.json` is now version 2.

**What version 2 adds**, field by field (`fu` copies the schema and examples):

1. **`contract_version`**: `1` or `2` (was `const: 1`). `fu` writes 2.
2. **`market_cap`** (`double`) in every exposure file, required by the schema when
   `contract_version` is 2: the market cap the row's exposures were standardized
   with, so `factor_standardization` checks the cap-weighted mean of each style
   over the estimation universe (0 within `1e-4`) as well as the equal-weighted
   standard deviation. Null rules: every estimation-universe row has a cap; a row
   outside it may have none. A date on which some estimation-universe rows have a
   cap and others none is a DQ error (`factor_standardization`, factor
   `market_cap`), and its mean is not judged.
3. **The `imputed` bit order**, stated in the schema: bit *i* (value 2^*i*) is the
   model's *i*-th style in factor position order (the registry's `position`,
   styles only).
4. **`config.artifact.transformed_rule`** in the model's registry configuration (so
   in its hash): a map from every style to `stored` (its own
   `<style>__transformed` column), `equal` (no column; the transformed value is the
   final one) or `recovered` (no column; recovered from the run's
   `restandardize_shift` and `restandardize_scale` diagnostics). A version 2 run of
   a model without it, or with a style missing or unknown, is refused (exit 3), as
   is one whose `transformed_stored_for`, where given, disagrees with it. Every
   `recovered` style must have both rows on every date it has exposures: a style
   that lost them is refused, where version 1 could not tell it from an `equal`
   style.

**Version 1 was still read** until fu wrote version 2; it is retired by the
amendment of 2026-12-04 below.

**`fu_diagnostics`.** `fu`'s diagnostics (its M8, ADR 0008 amendment) record the
thresholds configuration a run used as a manifest input shaped like `fu_state`:
`read` `fu_diagnostics`, `fafnir_version` `"none"`, one source with
`relation` `fu_diagnostics`, `max_ingestion_run_id` and `latest_loaded_at` null,
`sha256`, and `configuration` (the thresholds; outside the model hash, part of the
run's identity). The lineage block allows extra keys on the block and its sources,
so it loads exactly as `fu_state` does, and is stored in `factor.run.inputs`.

**The diagnostic rows `fu` writes, stored as written:** `date` null for a whole-run
statistic (`factor.diagnostic.trade_date` NULL; the reader allows undated rows in
`diagnostic.parquet` alone, and a file of nothing but whole-run rows takes its date
range from the manifest); `factor_code` null for a model-wide statistic
(`factor_id` NULL); `value` null, never NaN, where a statistic is undefined (a NaN
is stored NULL too); `breached` always written; and for a bias statistic, `threshold` is the band's
half-width around 1. The natural key treats NULLs as equal (migration 0049).

## Amendment (2026-12-04): reading what was loaded (M7)

`duk factor` and the reads behind it (`duk.datasource.factors`) are the read side of
this decision. Five points the plan did not settle:

1. **A reader applies the declared rule, so it needs the configuration.**
   `mart.v_factor_model` deliberately left the configuration out. A reader of the
   exposure files cannot serve a style's transformed exposure correctly without
   `config.artifact`: guessing the rule from which columns and `restandardize_*`
   rows happen to exist would read a recovered style that lost its diagnostics as
   "equal", a silently wrong number. Migration 0055 adds
   `mart.v_factor_model_config`, the configuration as published. A model that
   declares no `transformed_rule` (a contract version 1 model) has only its
   `transformed_stored_for` styles served; the others' transformed values are null,
   and the read says so.
2. **Only the current run is read.** Every security-level read keeps only the rows
   whose `(date, run_id)` is the session's current run, and every small read joins
   `mart.v_factor_current_run` likewise, so a superseded run never reaches a reader,
   even through a file still registered for the dates the later run did not cover.
3. **Missing is null.** fu writes a missing float as NaN; the reads serve null, as
   every other read and JSON carry a missing value.
4. **The store is the serving host's.** A security-level read opens files under
   `FAFNIR_FACTOR_STORE`, else `[factor] store_dir` of the reading process's
   configuration. Over the HTTP API that is the API service's environment; a client
   never names a path.
5. **Run lineage on the read seam is the code's and the configuration's.** `duk
   factor runs` reads `mart.v_factor_run` (fu version and commit, configuration
   hash, row counts, status). The input lineage of a run, `factor.run.inputs`,
   stays on the operations tier (`fafnir factor runs`), as migration 0049 placed it.

## Amendment (2026-12-04): contract version 1 retired; version 2 verified end to end

fu 0.6.0 (rtrimble13/fu#7) writes contract version 2, and `test/fixtures/factor/` is
now three version 2 runs it produced (its README names the commit). With them:

1. **The loader refuses version 1** (exit 3), with a message naming version 2 and
   the fu release that writes it (`fafnir.factor.artifact.FU_WRITES_V2`, 0.6.0).
   Nothing was ever produced in production under version 1, so nothing stored needs
   it. The checks no longer have a version 1 path: `factor_standardization` always
   judges the cap-weighted mean, and an exposure file without `market_cap` is an
   error, never a mean left unjudged. `not_checked` reports only coverage's limit.
2. **The schema still lists 1** in `contract_version`'s enum. The schema is shared:
   fu vendors it byte for byte (fu's CLAUDE.md, invariant 10) and still validates
   older artifacts it reads back. Taking 1 out would force a re-vendoring for no gain
   in safety, because the loader is where a version is accepted or refused, and it
   refuses 1. A future contract version that drops 1 from the schema does so with
   fu in step.
3. **The reads keep their rule for a model that declares none** (amendment
   2026-12-04, M7, item 1): only its `transformed_stored_for` styles' transformed
   values are served, the others null with a note. No such model has runs in
   production, and none can now load one; the rule stays so a registry entry
   without `transformed_rule` never has one guessed.
4. **Verified end to end on fu's output:** all three runs load; a second load
   changes nothing; every factor DQ check passes, with the cap-weighted mean judged
   (`factor_standardization` is not in `not_checked`); run2b supersedes run2; and
   `duk factor exposures` serves `market_cap` exactly as written and every style's
   transformed value by its declared rule (stored columns as written, Size equal to
   the final exposure, the others recovered from the run's `restandardize_*`
   diagnostics), matching the artifacts. fu's own whole-run diagnostic rows and its
   `fu_diagnostics` block load as written.
5. **The tests' calendar.** fu's golden fixture keeps only NYSE sessions since fu
   0.4.0, so the tests add 2020's NYSE sessions (fafnir's own calendar rules), not
   every weekday.

## Amendment (2026-12-05): a descriptor column is a registered descriptor

The loader checked every factor code a small table names against the model, but
read a descriptor file's columns only for their names and types as the manifest
declared them. A run could therefore store a descriptor nothing in the registry
defines (a research signal written beside the model's own) and the store would
serve it as if it were defined, with no definition behind it (R6).

Step 1 now holds each descriptor file to the registry. Its columns other than
`security_id`, `date` (both required), `knowledge_date`, `estimated_fundamentals`
and `run_id` are descriptors; each must be a key of some factor's
`descriptor_weights` in the run's model version, or, for a descriptor-only run, in
any registered model version, and must be float32 (ADR 0024 §2). The check is a
subset, not equality: a model may weight a descriptor fu derives and does not store
(`nonlinear_size` on `size_cubed`). A run that stores a new descriptor loads once
the factor that uses it is registered (`fu registry export`, then
`fafnir factor registry sync`). fu's runs already satisfy it; the three fixture
runs load unchanged.


## Amendment (2026-12-19): a run that starts a model has no covariance (M9)

fu gives its first factor covariance matrix once `factor_cov_min_sessions` (252)
sessions of factor returns are held, so the run that starts a model has none to give.
For `us_equity_v1` that is the 1999 pilot, the first chunk of the backfill. fu writes
`factor_covariance.parquet` with no rows and the run's range in the manifest, and the
reader refused it ("no dated rows"), so the backfill's first year could never load
(found 2026-12-19 on the pilot's dry run; the 2025 timing artifact, started at its own
first date, has the same shape).

`factor_covariance.parquet` alone may now hold no rows (`EMPTY_ALLOWED` in
`fafnir.factor.artifact`). An empty file takes its date range from the manifest, as a
diagnostic file of whole-run rows does; a file with rows is held to the ordinary rule.
Every other small file, and every security-level file, still needs dated rows. fu
carries the factor returns forward in its state, so the next run gives matrices
once 252 sessions are held, and `factor.factor_covariance` starts early in the
model's second year.

## Amendment (2026-12-19): the per-day coverage counts are of covered rows (M9)

fu's manifest summary counts two things: `security_dates`, every exposure row, and
`securities_per_day`, the size of each day's cross-section. An exit row (`covered`
false: a security that left the coverage universe on a day it had a return, fu's ADR
0002) is in the first and not the second. `factor_coverage` counted every exposure row
per day, so any run with exit rows was refused: the 1999 pilot's dry run (manifest
6,622–6,771 a day, files 6,627–6,774) and, checked afterwards, the 2025 timing
artifact (5,320–5,430 against 5,322–5,432, from 348 exit rows on 180 days). The
fixture runs have none, which is why it was not caught.

The check now counts covered rows per day, and every row for `security_dates`, as fu
does. A session with no covered rows is still an error, and a hole in a security's
covered sessions is still a warning.
