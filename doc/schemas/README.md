# Schemas

JSON Schemas (draft 2020-12) for the files fafnir exchanges with `fu`, the factor
modelling utility ([ADR 0026](../adr/0026-factor-outputs-load-from-run-artifacts.md)).
These are the authoritative copies. `fu` vendors them, and each repository tests
its own fixtures against them. A change to either is a change in both
repositories, with a new version number in the file.

| File | What it describes | Version field |
|---|---|---|
| [`factor-manifest.schema.json`](factor-manifest.schema.json) | `manifest.json` of a run artifact: what `fu` computed, from what inputs, into which files | `contract_version` (2; 1 still read) |
| [`factor-registry.schema.json`](factor-registry.schema.json) | The registry file `fu` exports and `fafnir factor registry sync` loads: factors and model versions | `registry_version` (1) |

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

The manifest's paths are relative to the artifact directory. An exposure file's
`model=` path segment is `<name>.<version>` (`model=us_equity_v1.1`; ADR 0026,
amendment); the loader identifies the model by the manifest's `model` object (name,
version and `config_hash`) and stores the file under fafnir's own `model_id`.

How the registry file's `config_hash` is computed is in
[operations.md](../operations.md#the-model-hash).
