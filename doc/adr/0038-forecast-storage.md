# ADR 0038: Forecast storage: a `forecast` schema in Postgres, a `forecast/` area of the Parquet store, state stored and horizons derived on read

- Status: Accepted (G1, 2026-12-06)
- Status note (2026-12-14, #361): **§2 and §4 built for the security-level files** in
  fafnir 3.43.0 (VM-A7, A7.1): the forecast store, its register and the encoding the
  loader refuses to depart from. Retention (§5) and the backup mirror (§6) are A7.2
  (#362).
- Amended (2026-12-17, #373): **§5 keeps a run's artifact while `norn score` may
  read it**, below ([the amendment](#amendment-2026-12-17-an-artifact-is-kept-while-norn-scores-it)).
- Status note (2026-12-14, #362): **§5 and §6 built** in fafnir 3.45.0 (merged as 3.44.0, which #430 had released; VM-A7,
  A7.2): `fafnir forecast promote` and `purge`, `verify --prune-superseded`, and the
  register-driven backup mirror in `scripts/backup_dump.sh`.
- Status note (2026-12-15, norn#21, norn#23): **`forecast.cma` reshaped and
  `forecast.cma_implied` added** in fafnir  (migration 0068; the owner's decision of
  2026-12-15): `series_id` joins the CMA key, so US equity's full and ex-valuation
  totals are two series; `band_low` and `band_high` give way to the outcome quantiles
  (`outcome_p05` … `outcome_p95`) and equity's assumption band (`assumption_low`,
  `assumption_high`), never merged (norn methodology §8.6); and the reverse-optimization
  cross-check has a table of its own, beside the CMAs and never in their place (§8.8).
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q3 (a), (b) and (f), Q5 and Q8)
- To be implemented by: milestones VM-A2 (the schema, the store area, the
  configuration) and VM-A7 (the store's writer, retention and the backup copy) of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0024](0024-factor-storage-postgres-and-parquet.md) (the factor
  store, whose design this copies), [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md)
  §7 (retention), [ADR 0029](0029-factor-pipeline-operations.md) amendment item 6
  (the factor store's backup), [ADR 0037](0037-forecast-platform.md),
  [ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md),
  [ADR 0044](0044-duk-forecast-reads.md) (the derivation on read), the
  [sizing report](../plans/forecast-platform-sizing.md)
- RV-IDs: RV3, RV4, RV16, RV17

## Context

The forecast outputs have the factor model's two shapes. A few are small: registry,
runs, aggregate and asset-class series, CMAs, covariance, accuracy aggregates and
diagnostics. Most are security-level: one row per security per session. ADR 0024
measured the same split and chose Postgres for the first and Parquet for the
second. Nothing here changes that reasoning.

Two questions were new. **What to store.** Every horizon of every model for every
security and session is several times the storage (Q3 option 3, Q5). For the GARCH
family and EWMA, every horizon follows in closed form from the next session's
variance and the parameters. **How to back it up.** The factor store's copy
(`scripts/backup_dump.sh`) uses `rsync --ignore-existing`: it never follows a purge,
so every version ever published stays on the backup volume. At about 6.6 GB per
forecast model version, copying that unchanged would grow the backup by each
version (memo, Q5).

Spike S4 (2024, 500 securities, real `arch` fits) measured the bytes:

| Set, float32, zstd | fu's writer defaults | Dictionary off, BYTE_STREAM_SPLIT |
|---|---|---|
| LEAN: 26 daily values, plus month-end rows and parameters | 142 B per security-date | **84 B** |
| FULL: 74 daily values, plus the same | 398 B | 225 B |

zstd level 9 gained nothing over level 3. Dictionary encoding on float columns cost
about 40%.

## Decision

1. **Small outputs in a new `forecast` schema** (Q3 a). Its role split is
   `factor`'s (migration 0049): `fafnir_ingest` writes, `fafnir_ops` reads, and every
   other reader gets definer-rights `mart.v_forecast_*` views (ADR 0009), each a
   deliberate grant. Its tables, named in migration 0059:
   - the registry: model definitions, model versions and series definitions
     (ADR 0039);
   - the run record, the designation of runs per model and origin (ADR 0040), and
     `forecast.partition`, the register of Parquet files;
   - aggregate and asset-class daily state and month-end horizons;
   - CMAs with their bands and stated assumptions; the asset-class covariance, one
     row per model and date with its upper triangle packed, as
     `factor.factor_covariance` is;
   - accuracy aggregates and fit diagnostics.

   Model outputs are `double precision`. Every row carries `run_id`.

2. **Security-level panels in a `forecast/` area of the store** (Q3 b), at
   `[forecast] store_dir` (default `/mnt/fafnir-data/forecast`), with its own
   partition register and the same rules as ADR 0024 §2–§3: fafnir's loader is the
   only writer, every file is registered with its path, sha256, rows and dates, a
   published file is immutable, staging is inside the store, and promotion commits
   then renames. `duk` is the only reader. The datasets are fixed in the contract at
   VM-A2; the layout proposed uses the dataset names of norn ADR 0006:

   ```
   security_realized/year=YYYY/<run_id>.parquet                 realized estimates
   security_target/year=YYYY/<run_id>.parquet                   targets at maturity
   security_state/model=<model_id>/year=YYYY/<run_id>.parquet   daily state
   security_param/model=<model_id>/year=YYYY/<run_id>.parquet   parameters at refits
   security_monthend/model=<model_id>/year=YYYY/<run_id>.parquet  stored horizons
   ```

   Realized estimates and targets are measurements, not forecasts: like fu's raw
   descriptors (ADR 0023 §3) they are stored once per definition version, outside
   any model version, so a new model version does not repeat them. Accuracy is
   stored as aggregates in Postgres, never as a loss per forecast (norn ADR 0007).

3. **Store state, derive horizons on read** (Q3 f). What is stored:

   | Stored | Cadence | Precision |
   |---|---|---|
   | Next-session variance σ²_{t+1} of each method, per security and aggregate: the state horizons are derived from | daily | float64 |
   | HAR's own horizons (5 and 21 sessions) | daily | float32 |
   | Parameters (ω, α, β, γ, ν, skew, mean), with κ for GJR-skew-t, `training_end`, and the standardized distribution's quantile and expected-shortfall constants at 95% and 99% | each refit (month-end) | float64 |
   | The state the blend above 63 sessions needs (its long-run target, per norn's methodology), carried with the parameters in `security_param` | each refit (month-end) | float64 |
   | Stored horizons ≥ 63 sessions: the blended long-run variances (norn ADR 0006's `security_monthend`), horizons of methods with no closed form where norn's methodology stores them, and the long horizons 756, 1,260, 2,520 | month-end | float32 |
   | Security-return forecasts with their predictive standard deviation; CMAs | month-end | float32, CMAs `double precision` |
   | Realized estimates; realized targets at maturity | daily; at maturity | float32 |

   What is derived, on read, in one module ([ADR 0044](0044-duk-forecast-reads.md)):
   - **The GARCH, GJR and EWMA term structure.** With φ = α + β + γκ (γ = 0 for
     GARCH; κ = 0.5 for a symmetric distribution) and V_L = ω / (1 − φ):
     E[σ²_{t+k}] = V_L + φ^{k−1} (σ²_{t+1} − V_L), and the variance of h sessions
     is h·V_L + (σ²_{t+1} − V_L)(1 − φ^h)/(1 − φ). EWMA is the case φ = 1: every
     session's variance is σ²_{t+1}, and h sessions' is h·σ²_{t+1}. Above 63
     sessions the cap and blend rule of norn's methodology applies to the result.
   - **VaR and ES** from the fitted distribution: the horizon's mean (zero excess: the
     risk-free return, norn methodology §6.11) and variance,
     scaled by the stored standardized constants. Ten-day figures scale the one-day
     distribution by the cumulative variance, an approximation stated as such.

   A horizon that is neither stored nor derivable (HAR at 126 sessions on a day
   that is not a month-end) is refused on read, never interpolated.

4. **Encoding** (Q5). Panel values float32; parameters and the state horizons are
   derived from float64. Dictionary encoding off and BYTE_STREAM_SPLIT on float
   columns; zstd level 3. Files sorted by `security_id`, then date, as the factor
   store's are. This is the forecast area's own setting; whether the factor store
   would gain from it is passed to the factor platform as a finding, not changed.

5. **Retention**, ADR 0026 §7 applied to this area:

   | What | Kept |
   |---|---|
   | Run records and manifests | always |
   | Small tables | every model version |
   | Security-level files of the production version and the one before it | always |
   | Security-level files of older versions | until `fafnir forecast purge`, an operator command with a dry run |
   | Security-level files of a superseded run | `[forecast] artifact_retention_days` (30) after it was superseded |
   | Run artifact directories after a successful load | the same 30 days |

6. **The backup copy of the forecast area follows purges.** `scripts/backup_dump.sh`
   gains a second copy step, for `[forecast] store_dir` to
   `<backup_dir>/forecast-store/`, that differs from the factor store's in one way:
   it is a **mirror driven by the register**, not by the directory.
   - A file registered in `forecast.partition` is copied if absent, and checked by
     size and sha256 against the register if present.
   - A file the register no longer names (purged, or removed under retention) is
     deleted from the copy once it has been unregistered for longer than the dumps'
     retention (`FAFNIR_BACKUP_RETAIN_DAYS`, 14), so every dump still kept can be
     restored with its files.
   - Each deletion is written to a dated manifest,
     `<backup_dir>/forecast-store/removed/YYYY-MM-DD.json`: path, sha256, run,
     model version, why, and when the store removed it.
   - A file still registered but missing from the store is never deleted from the
     copy. It is reported: the copy exists to bring it back.

   The copy therefore holds the store's current files plus the prior version, and
   briefly what was purged within the last 14 days. `backup_offsite.sh` ships it with
   the dumps and, mirroring by default, follows it. The factor store's backup is
   unchanged.

7. **Sizes** (S4 and the [sizing report](../plans/forecast-platform-sizing.md)).
   Production plus one prior version, LEAN tuned: 6.4 GB for the coverage universe
   to 13.2 GB for every priced security (about 38 M to 78.6 M security-dates from
   1999); growth 0.2–0.6 GB a year, plus about 6.6 GB per new model version.
   Postgres about 1.7 GB, plus 0.06 GB a year; each dump grows about 0.2 GB.

## Consequences

- One schema, one store area and one register more to operate. The verify command
  and the register check ([ADR 0042](0042-forecast-data-quality.md)) keep them in
  step, as for the factor store.
- A security's 252-session GARCH forecast costs nothing to store, and every read of
  one runs the closed form. A wrong closed form would be wrong everywhere at once,
  which is why it is one module with its own tests (ADR 0044).
- The backup volume holds the forecast area about once, not once per version ever
  published. Purging a version is final after 14 days, including its live
  security-level rows: a backfill cannot recreate a `live` row. Its accuracy
  aggregates stay, and the purge's dry run lists the live origins it would remove.
- The data volume and the backup volume must both grow to 160 GB before the full
  load (G5, VP1).

## Alternatives considered

- **Extend the `factor` schema and store** (Q3 option 2). Less code, but it changes
  what fu's M9 depends on, which the project may not do.
- **Store every horizon** (Q3 option 3). Simpler reads; several times the storage;
  FULL at defaults (30–62 GB) does not fit.
- **The factor store's backup pattern unchanged.** Grows by about 6.6 GB per
  published version, forever.
- **A plain `rsync --delete` mirror of the directory.** Simplest, but a file the
  store lost by accident would be deleted from the copy the next night, which is
  the failure a backup exists for.
- **Narrow rows in Postgres.** ADR 0024's measurements rule it out.

## What this does not decide

- The column lists of each dataset and table: the contract (VM-A2) and the data
  dictionary.
- Compacting a year's nightly files into one. Not needed at the measured volumes.
- The cap and blend rule's formula: norn's methodology.

## Amendment (2026-12-17): an artifact is kept while norn scores it

`norn score` reads the forecasts it scores from the runs' artifact directories, not
through `duk` (ADR 0039's amendment of 2026-12-16): a month of origin is scored whole,
so the nightly's score step (ADR 0043 §4, step 5) reads every designated run of the
months whose targets can have matured in the last 63 sessions, and the runs whose
refits those months' first origins use. §5's 30 days after the load would delete them
while their targets are still maturing: a daily run's 63-session target matures about
91 days after its origin.

§5's last row becomes: a run artifact directory is kept 30 days after a successful
load **and**, for a run of a model version that is not itself a score run, while
either holds:

- its last origin is within `[forecast] score_keep_days` (270) of today: 63 sessions
  (about 91 days) to the longest horizon norn scores, the month scored whole (31
  days), the refits before it under the fallback rule's three months of a fit's age
  plus one (124 days), and room for missed nights; or
- an open pending target (ADR 0040 §8) needs it: its origins reach the pending
  target's month, or the 124 days before it, which the rescoring scores when fu's
  delisting return arrives.

A realized-set run and a score run are never read again by `norn score`, and keep the
30 days. At the measured 41.8 bytes per security-date (norn's performance budgets),
a version's year of nightly artifacts is about 70 MB, so the rule costs well under a
gigabyte on the data volume. When norn scores longer horizons (norn#88),
`score_keep_days` rises with them, in the same change. `fafnir forecast verify
--prune-superseded` and the nightly's retention step apply the same rule. An artifact
that scoring needs and finds missing stops the night's scoring with exit 3 and the
forecasts loaded; the months are scored by hand after the artifacts are restored.
