# Schemas

JSON Schemas (draft 2020-12) for the files fafnir exchanges with `fu`, the factor
modelling utility ([ADR 0026](../adr/0026-factor-outputs-load-from-run-artifacts.md)).
These are the authoritative copies. `fu` vendors them, and each repository tests
its own fixtures against them. A change to either is a change in both
repositories, with a new version number in the file.

| File | What it describes | Version field |
|---|---|---|
| [`factor-manifest.schema.json`](factor-manifest.schema.json) | `manifest.json` of a run artifact: what `fu` computed, from what inputs, into which files | `contract_version` (1) |
| [`factor-registry.schema.json`](factor-registry.schema.json) | The registry file `fu` exports and `fafnir factor registry sync` loads: factors and model versions | `registry_version` (1) |

[`examples/`](examples/) holds one small valid file of each. The example manifest
is for the example registry's model, so its `model.config_hash` is that model's.
File names, checksums, row counts and column names in the example manifest are
illustrative: no such run exists, and the column names of the Parquet files are
fixed when `fu` writes them (its milestone M5), not here.

The manifest's paths are relative to the artifact directory. An exposure file's
`model=` path segment is `<name>.<version>` (`model=us_equity_v1.1`; ADR 0026,
amendment); the loader identifies the model by the manifest's `model` object (name,
version and `config_hash`) and stores the file under fafnir's own `model_id`.

How the registry file's `config_hash` is computed is in
[operations.md](../operations.md#the-model-hash).
