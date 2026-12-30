# Schemas

JSON Schemas (draft 2020-12) for the files fafnir exchanges with `fu`, the factor
modelling utility ([ADR 0026](../adr/0026-factor-outputs-load-from-run-artifacts.md)
for factor runs, [ADR 0036](../adr/0036-regime-probabilities-from-fu-artifacts.md) for
regime runs), and with `norn`, the forecasting engine
([ADR 0039](../adr/0039-forecast-outputs-load-from-run-artifacts.md)). These are the
authoritative copies. `fu` and `norn` vendor theirs byte for byte, and each
repository tests its own fixtures against them. A change to one is a change in both
repositories, with a new version number in the file.

| File | What it describes | Version field |
|---|---|---|
| [`factor-manifest.schema.json`](factor-manifest.schema.json) | `manifest.json` of a run artifact: what `fu` computed, from what inputs, into which files | `contract_version` (2; 1 still read) |
| [`factor-registry.schema.json`](factor-registry.schema.json) | The registry file `fu` exports and `fafnir factor registry sync` loads: factors and model versions | `registry_version` (1) |
| [`forecast-manifest.schema.json`](forecast-manifest.schema.json) | `manifest.json` of a norn run artifact: what norn computed for one model version (or the realized set), from what inputs, into which files | `contract_version` (1) |
| [`regime-manifest.schema.json`](regime-manifest.schema.json) | `manifest.json` of a fu regime run artifact: the filtered state probabilities of one month as known at one date, the model document, the input read, the window and the optimizer's record | `contract_version` (2; 1 still read) |
| [`forecast-registry.schema.json`](forecast-registry.schema.json) | The registry file `norn registry export` writes and `fafnir forecast registry sync` loads: series, aggregates, asset classes and model versions | `registry_version` (1) |

[`examples/`](examples/) holds one small valid file of each. The example manifest
is for the example registry's model, so its `model.config_hash` is that model's.
File names, checksums, row counts and column names in the example manifest are
illustrative: no such run exists. Its exposure file's columns follow `fu`'s layout,
with `market_cap` as contract version 2 requires.

**Contract version 2** ([ADR 0026, amendment of
2026-12-03](../adr/0026-factor-outputs-load-from-run-artifacts.md)): every exposure
file has a `market_cap` column (`double`), the cap its exposures were standardized
with; the `imputed` column's bit *i* is the model's *i*-th style in position order;
and the model's registry configuration carries `config.artifact.transformed_rule`,
a `stored` | `equal` | `recovered` rule for every style (the example registry's
model has one, which is why its hash changed with version 2). The schema still lists
version 1, so fu's vendored copy need not change, but fafnir's loader refuses it
([ADR 0026, amendment of 2026-12-04](../adr/0026-factor-outputs-load-from-run-artifacts.md)):
fu 0.6.0 and later write version 2.

**Forecast contract 1, amendment of 2026-12-16** (additive; `contract_version` stays
1): an input may be a `norn_run`, a run whose forecasts a `norn score` run scored, by
its `run_id`, the sha256 of its `manifest.json`, its model (name, version,
`config_hash`) and the provenance its forecasts were scored as (`live` or
`backfilled`). A score run's accuracy artifact lists each run it scored this way, beside
the lineage blocks of its `duk` reads, so the accuracy rows trace to the forecasts
behind them (norn invariant 6). Every other input is a `norn_state` or a lineage block,
as before. A run `norn score` writes also states its `purpose`: `score`, or
`rescore_pending` for a run that scores targets left pending once fu's delisting return
is loaded ([ADR 0040 §8](../adr/0040-forecast-point-in-time-rules.md)). A compute run
has none, and a run with a purpose writes only targets, the pending register, accuracy
and diagnostics.

**Forecast contract 1, amendment of 2026-12-25** (no schema change; `contract_version`
stays 1): a **compute** run may name `norn_run` inputs too, the runs of other models its
forecasts were made from. `us_ret_v1`'s run reads a `us_vol_v1` run's variance and a
`us_cma_v1` run's equity premium, and names both. fafnir holds each to what it holds a
score run's to (loaded, from the manifest named, of the model named, under the
provenance named), except that it need not be of the artifact's own model. A run with a
`purpose` still names runs of its own model only.

The manifest's paths are relative to the artifact directory. An exposure file's
`model=` path segment is `<name>.<version>` (`model=us_equity_v1.1`; ADR 0026,
amendment); the loader identifies the model by the manifest's `model` object (name,
version and `config_hash`) and stores the file under fafnir's own `model_id`.

How the registry file's `config_hash` is computed is in
[operations.md](../operations.md#the-model-hash).

**The forecast contract** (version 1). The example manifest is a daily run of the
example registry's `us_vol_v1@1` at a month-end, so its `model.config_hash` is that
model's; like the factor example, its paths, checksums and counts are illustrative.
A model-dependent security-level file's `model=` segment is norn's
`<name>.<version>` token; the loader stores it under fafnir's `model_id`. Small
tables (`param`, `aggregate_state`, `aggregate_forecast`, `cma`,
`asset_class_covariance`, `aggregate_target`, `pending_target`, `accuracy`,
`diagnostic`) sit at the artifact's root, name series and entities by code, and are
loaded into the `forecast` table of the same name. The schema carries each file's
columns, types and Parquet encodings as data and does not fix them per dataset: as
for the factor contract, which columns a dataset must have is the loader's check
(VM-A7), against the store's layout in the
[roadmap](../plans/forecast-platform-roadmap.md#the-store).
[`examples/forecast-horizons.example.json`](examples/forecast-horizons.example.json)
carries the expected derived horizons, VaR and ES of three cases (a GARCH-t under
the persistence cap, a GJR-skew-t above it, the EWMA benchmark) from stated
parameters and state ([ADR 0044 §4](../adr/0044-duk-forecast-reads.md)):
`duk.datasource.forecast_horizons` (VM-A9) and norn's term structure are both held
to them (`test/duk/test_forecast_horizons.py`, to 1e-12 relative), and fafnir's
registry test checks them against the closed forms of norn's methodology. It has no schema; it is a fixture both repositories copy.
How the registry file's `config_hash` is computed is in
[operations.md](../operations.md#the-forecast-model-hash): unlike the factor rule,
the model's name is in the document.

**The regime contract** (versions 1 and 2; [ADR 0036](../adr/0036-regime-probabilities-from-fu-artifacts.md),
fu ADR 0012). A regime run at as-of date `T` classifies the present: its artifact holds
`probability.parquet`, the filtered probability of each state for one month, the
*reference month* (the last month the input has as known at `T`), with parameters
estimated on the expanding window ending there; and `parameter.parquet`, the six
estimated parameters with their standard errors. Nothing else: the schema has no
dataset for a smoothed probability, an in-sample path or a forward-projected
probability (EI-R15), and fixes both files' columns and row counts. The manifest
records:

- `kind: "regime"`, the run id, the run type (`daily`, `backfill`, `research`), `T`,
  the reference month and its age in months at `T`;
- `model`: name, version, `config_hash` and the **model document** itself, so the
  loader registers the version from the manifest and recomputes its hash;
- `input`: the read (code, the composite's `derivation_version`, transform, grid,
  real-time mode) and what it returned (first and last month, rows, the latest
  `realtime_start`, the rows `dated_by_rule`, and the values' digest), which the loader
  repeats as of `T` (`regime_input_mismatch`). A `daily` or `backfill` run reads
  strict and has no row dated by rule; only a `research` run may read `dated`
  (fu ADR 0012, decision 16);
- `window`: the expanding estimation window;
- `convergence`: the status, and for every start its origin, success, message,
  iterations, log-likelihood and gradient norm. A `refused` run carries the rule that
  failed and no files. fu writes no artifact for one (fu ADR 0012, decision 10); the
  loader refuses one if it arrives (ADR 0036, decision 1);
- the fu version and commit, and the lineage block of every read.

**Version 2** adds one optional part to the model document, `outliers`: before the
estimation each value of the window is limited to the window's median plus or minus
`max_robust_sd` robust standard deviations. A manifest is version 2 exactly when its
document has it, so a model without it writes the version 1 manifest it always did, with
the same hash. `input` still describes the values as read: the loader repeats the read
and knows nothing of the limit.

The example manifest is a `daily` run of a model named `us_cycle_v1` on the coincident
composite; its `config_hash` is its document's, and a test pins it. Its file
checksums, counts and the input digest are illustrative.

**The regime model hash.** `config_hash` is the sha256, as lower-case hex, of the
UTF-8 bytes of the **canonical JSON** of `model.document`: object keys sorted, no
whitespace between tokens, non-ASCII characters as themselves, a number with an
integral value written as an integer and any other number in its shortest form that
reads back to the same value, NaN and infinities refused. That is the factor model
hash's serialization ([operations.md](../operations.md#the-model-hash),
`fafnir.factor.registry.canonical_json`), applied to the whole document. Unlike the
factor rule, the model's `name` is in the document, as in the forecast rule; the
version label is not, so a version that changes nothing hashes as its predecessor and
is refused as a duplicate. The example's document hashes to
`1ea07e6235b66393745fe7759cb6092de179b4f3ffcc32d7ba71da8f9ac6e5d2`.

**The input digest.** `input.values_sha256` is the sha256 of the canonical JSON (as
above) of the rows the input read returned, in `obs_date` order, each a two-element
array `[obs_date, value_exact]`: the observation date as `YYYY-MM-DD` and fafnir's
decimal text of the value (`null` where the row has none). `[["1960-02-01","0.0031"],["1960-03-01","-0.0012"]]`
hashes to `1ff19ce3bcd9c71552ed51ca27082a600ce66f5f0bfc9cc723e715adbe070354`, which
a test pins on each side.
