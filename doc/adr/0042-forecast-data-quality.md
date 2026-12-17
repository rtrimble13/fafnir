# ADR 0042: Forecast data quality: input flags carried, dorq primary for per-series anomalies in its own namespace, SQL for the set-based checks

- Status: Accepted (G1, 2026-12-06)
- Status note (2026-12-14, #395): **§1's bulk read built** in fafnir 3.46.0
  (migration 0066): `duk panel dq-flags` / `panels.panel_dq_flags`, every flag on a
  bar in a range, open or since resolved, with `detected_at` and `resolved_at`, so
  norn applies "open at the origin" itself.
- Status note (2026-12-16, #366): **§3's and §4's checks built** in fafnir 3.62.0
  (`fafnir.forecast.stored`, `fafnir.dq.checks`), with `forecast_pending_resolvable`
  and `forecast_pending_age` beside them. `forecast_stale_run` does not count a
  GARCH-family value equal to its fit's ω (α = β = 0 holds ω while the shock term is
  zero), which norn's golden run shows. The interim checks' `retire_on` names dorq
  issues D1 and D2.
- Status note (2026-12-16, #367): **§6's five issues filed** in rtrimble13/dorq:
  D1 [#71](https://github.com/rtrimble13/dorq/issues/71), D2
  [#72](https://github.com/rtrimble13/dorq/issues/72), D3
  [#73](https://github.com/rtrimble13/dorq/issues/73), D4
  [#74](https://github.com/rtrimble13/dorq/issues/74) (still so at dorq 0.19.0), D5
  [#75](https://github.com/rtrimble13/dorq/issues/75).
- Status note (2026-12-17, #367): **§5 built** in fafnir 3.63.0
  (`fafnir.dq.dorq_forecasts`, `fafnir forecast dq`, `etc/dorq-forecast.toml.example`).
  The units are fixed: dorq is sent the **annualized** one-session volatility
  √(252 σ²) of each designated daily series, so S3's bounds read as measured. The
  profile, checked with dorq 0.19.0's `dorq config show`, reproduces S3 on synthetic
  series: the ×100 value and era, zero, negative and ×5 spike at error, nothing at
  warn on clean series, the stale run and the single missing session missed. dorq
  older than 0.18.0 is refused (a warning). The run reports from its watermark less
  five sessions, since dorq holds a new spike as provisional. Aggregates join when
  their state is loaded (VM-A7's small tables). Whether `duk ls` lists the flags is
  left to #364.
- Date: 2026-12-06
- Decided at: G0 ([doc/plans/forecast-open-questions.md](../plans/forecast-open-questions.md),
  Q4 and Q4b)
- To be implemented by: milestones VM-A4 (input flags in norn), VM-A7 (the loader's
  structural checks), VM-A8 (flagged and unflagged scoring) and VM-A10 (the SQL
  checks, the interim checks, the dorq profile and the dorq issues) of the
  [forecast platform roadmap](../plans/forecast-platform-roadmap.md)
- Related: [ADR 0013](0013-dorq-dq-engine.md) (dorq beside the SQL checks),
  [ADR 0029](0029-factor-pipeline-operations.md) §5 (checks written to be ported),
  [ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md),
  [ADR 0040](0040-forecast-point-in-time-rules.md), [ADR 0043](0043-forecast-pipeline-operations.md),
  [doc/dorq.md](../dorq.md), the [dorq efficacy plan](../plans/dorq-efficacy.md),
  norn ADR 0007 ([in norn](https://github.com/rtrimble13/norn/blob/main/docs/adr/0007-evaluation-and-diagnostics.md))
- RV-IDs: RV6, RV14, RV15

## Context

Forecasts meet data quality three times: a flagged input, a wrong output, and a
forecast that is simply inaccurate. The owner decided each separately (Q4). For
output anomalies he chose dorq as primary, against the memo's recommendation, and
Q4b settled what dorq cannot do yet.

Spike S3 ran dorq 0.18.0-dev (`fc8e382`, unchanged) over EWMA(0.94) volatility
series of 20 large caps, 2015–2024 (about 49.5k values, 197 series-years), with
each fault injected into its own copy:

| Fault | Result |
|---|---|
| ×100 value or era, zero or negative value, ×5 one-day spike | caught at error, with defaults and with the config-only profile |
| Clean series | no false positive at warn or above; about 2.9 a series-year at info, mostly DQ209 "probably a real move" |
| Stale run of 10 repeated sessions | missed, 0 of 6: DQ501 applies to OHLCV only |
| A single missing session | info only (p ≈ 0.31) |
| One ×100 era of five, ending on a real volatility jump | dorq proposed rescaling the clean side |

dorq's edge is telling a reverting spike from a real jump; the clean data held real
×4.2 and ×2.5 one-day moves, so a fixed ratio cannot. dorq is also not validated:
0.378 strict precision on bars against a 0.85 bar, so a dorq error must not stall
production. And the efficacy study that decides dorq's cutover samples its shadow
nights and the queue; forecast findings must not enter that sample.

## Decision

1. **Job 1, input DQ: produce and flag.** A forecast whose origin or fit window
   holds a bar with an open error-level flag in `ops.data_quality_flag` is
   produced, never dropped. Its row carries `input_dq = true`; the run's lineage
   lists the flag ids per security. Scoring reports flagged and unflagged rows
   separately (norn ADR 0007). "Open at the origin" is read from `detected_at` and
   `resolved_at` for live runs. A backfill sees today's queue and today's repaired
   bars: flags before the DQ framework existed cannot be reconstructed, a known
   limitation stated with every backfilled accuracy figure. How norn reads the
   flags through `duk` is fixed at VM-A4; if no read serves them in bulk, one is
   added to `duk` here.

2. **The loader's structural checks gate promotion.** They run on staged data
   ([ADR 0039](0039-forecast-outputs-load-from-run-artifacts.md) §3) and an error
   refuses the load (exit 4). Nothing else blocks a promotion.

   | Check | Property |
   |---|---|
   | `forecast_finite` | every value a row claims is finite |
   | `forecast_variance_positive` | every variance > 0 |
   | `forecast_params` | parameters inside their constraints: φ < 1 where horizons are derived, 0 ≤ κ ≤ 1, ν > 2; `training_end ≤` origin (ADR 0040 §1) |
   | `forecast_term_structure` | stored horizon variances non-decreasing in h; a stored horizon consistent with the derived ones it borders |
   | `forecast_covariance_psd` | every asset-class covariance positive semi-definite; refused, never repaired |
   | `forecast_manifest_rows` | the manifest's counts equal the rows |
   | `forecast_ewma_floor` | within the run, each EWMA variance ≥ λ × the previous day's (σ_{t+1}/σ_t ≥ √λ) |

3. **SQL set-based checks after promotion**, `detect_*`/`check_*` pairs in
   `src/fafnir/dq/checks.py`, each written declaratively so it can be ported, with a
   catalogue row and a playbook (ADR 0029 §5). They flag; they never block.

   | Check | Property |
   |---|---|
   | `forecast_bounds` | annualized volatility and returns within the profile's bounds |
   | `forecast_coverage` | rows per origin and level against the coverage universe and the XNYS calendar, refusals and fallbacks counted |
   | `forecast_ewma_floor_boundary` | the √λ floor across the boundary with the previous designated row: a flag, because the previous row may be the wrong one |
   | `forecast_store_register` | the files on disk match `forecast.partition` |
   | `forecast_run_gap` | an origin with no designated row for a production series |

4. **Two interim SQL checks for dorq's measured gaps**, each tagged in its catalogue
   row with the dorq issue that retires it (§6):
   - `forecast_stale_run`: three or more equal consecutive values in a daily series;
   - `forecast_missing_session`: a session missing from a daily series against the
     XNYS calendar while the security traded.

   Each is removed in the pull request that reads the dorq release closing its
   issue, and its open flags are migrated by recheck, as at dorq's bars cutover.

5. **Job 2, output DQ: dorq primary for per-series anomalies**, config-only, from
   the first production load. A step of the forecast nightly
   ([ADR 0043](0043-forecast-pipeline-operations.md)), after promotion, exports the
   night's daily volatility series (a lookback window, per security, method and
   aggregate) as point series and runs `dorq check --format fafnir --exit-zero`
   with its own configuration, `/etc/fafnir/dorq-forecast.toml`: S3's profile of a
   log transform, `positive_point_series`, bounds 0.01–3.0 (S3's, on the series as
   exported; the units are fixed with the profile at VM-A10), and daily XNYS. It passes `--config` and never `--isolated` (issue 4 below).

   **The forecast-only namespace**, chosen to need no dorq change and no change to
   the efficacy study's code:
   - **Output files** go to `/mnt/fafnir-data/forecast-dq/<as-of>.jsonl`, outside
     `[dq] dorq_shadow_dir`. `fafnir dq compare`, `dq sample` and `dq audit` read
     `<dorq_shadow_dir>/*.jsonl` and `<dorq_shadow_dir>/statements/*.jsonl` only
     (`fafnir.dq.compare.latest_shadow_file`, `fafnir.dq.audit`), so they never
     meet a forecast night. The data volume, not the root disk, holds them.
   - **Queue rows** take the check name `forecast_dorq_<check>`, never
     `dorq_<check>`, with `table_name` the forecast dataset and a `record_key` of
     series, model version and origin. Every selector the efficacy work and the
     labels use matches `dorq_%` or the SQL successors' names
     (`fafnir.dq.labels`, `fafnir.dq.recheck.recheck_dorq`, `fafnir.dq.audit`), so
     none draws them. A test at VM-A10 holds each selector to that.
   - **The run** is recorded in `ops.ingestion_run` with `source = 'dorq'` and its
     own endpoint, `forecast-dq`, and watermark, distinct from `dq-run`,
     `dq-shadow` and the statements' endpoints.

   dorq findings **flag rows and alert** through the morning report; they **never
   block a promotion**. This is revisited when dorq meets its own cutover bar.
   A flag names its security, so `mart.v_security_dq_open` shows it under its
   `forecast_` check name; whether `duk ls` lists it beside the bars' flags is
   settled at VM-A10.

6. **Five dorq issues are filed at VM-A10**, in the dorq repository, never patched
   here:
   1. stale runs for point series (DQ5xx applies only to OHLCV);
   2. a "complete" coverage mode for computed series, where a missing session is an
      error, not a prior;
   3. the plausibility term should decide which side of an unpaired DQ202 era to
      rescale;
   4. `--isolated` silently ignores `--config`;
   5. one DQ108 finding per run of out-of-bounds values, not one per value.

7. **Job 3, evaluation and fit diagnostics, lives in norn**, in two layers: a
   generic forecast-evaluation layer that imports nothing else from norn, and a
   model layer (norn ADR 0007). Results load into fafnir as aggregates and
   diagnostics; thresholds live in a diagnostics configuration outside the model
   hash, and a breach is reported, never undoes a load.

## Consequences

- A flagged input never removes a forecast, so accuracy is never silently
  survivorship-biased by data quality; the flagged share is measured at G3.
- Two engines judge the outputs, each where it is strong: SQL for the set-based
  invariants dorq cannot express, dorq for spike against jump.
- The dorq efficacy study is untouched: no forecast row reaches its shadow nights,
  its labels or its strata.
- Two interim checks are owed a retirement, tracked by their dorq issues.
- One more dorq configuration file on the host, versioned with fafnir's other
  `/etc/fafnir` files.

## Alternatives considered

- **SQL checks primary, dorq in shadow after its cutover** (Q4 job 2, option 1).
  The memo's recommendation; the owner chose dorq primary.
- **SQL only** (Q4 job 2, option 2). Loses dorq's spike-versus-jump judgement for
  GARCH and range-based series, where no fixed rule replaces it.
- **No interim checks** (Q4b option 2). Stale runs and single gaps would go unseen.
- **An error-level dorq finding blocks promotion** (Q4b gating, option 2). A false
  positive from an unvalidated engine would stall production.
- **A `forecast/` subdirectory of `dorq_shadow_dir`.** Also outside the efficacy
  study's glob, but on the root disk, which Q5 rules out for forecast files.
- **Exclude flagged inputs** (Q4 job 1, option 2), or **ignore them** (option 3).
