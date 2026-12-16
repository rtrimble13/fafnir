# Forecast run artifacts from `norn` (fixtures for `fafnir forecast load`)

Two run artifacts and the registry file they belong to, produced by `norn` itself so
the loader is tested against what norn actually writes, not against a hand-made
imitation of it. Every number in them is synthetic: norn computed them from its
golden fixture (`tests/fixtures/golden` in rtrimble13/norn), 50 made-up securities
(`security_id` 1001 to 1050).

| Directory | Run | Origins | Run type | Model |
|---|---|---|---|---|
| `golden_vol.1/` | `134d562e-a247-5af1-9f0d-ca4efa48ffe4` | 2024-01-02 .. 2025-01-31 (272 sessions) | backfill | `golden_vol@1`: EWMA, GARCH-t, GJR-skew-t and HAR-RV |
| `realized/` | `4b498fb8-de19-5b8f-a2f7-9f6faa3e5c12` | 2024-01-02 .. 2025-01-31 | backfill | none: the realized set |

`golden_vol.1/` holds `security_state`, `security_param` and `security_monthend` for
2024 and 2025; `realized/` holds `security_realized` for the same years. Neither has a
small table: norn writes none for these models yet.

They are copies of norn's `tests/fixtures/golden/expected/{golden_vol.1,realized}`,
written by norn 0.18.0 at commit `663bc9755c771a0e97da4c3759f53737f2449822` (the
manifests say so), byte for byte: norn's `SHA256SUMS` lists the same digests.
`golden_vol-1.json` is the model file they were computed under.

`registry.json` is `norn registry export` for that model file, from norn 0.20.0 at
commit `dd586e094e4bb4a6e8c5e4dc881663760685b69e`:

```bash
norn registry export --model-file tests/fixtures/golden/expected/golden_vol-1.json \
    --out registry.json
```

It holds `golden_vol` version `1` as `draft` (config hash `46e71d582eac…`), its four
volatility series and the 22 realized series. A backfill run loads only for a
published version, so the tests sync it with the model's status set to `published`.

The tests make every other run they need (a daily run, a later backfill, a research
run, a broken file) from these two by rewriting files and manifest, with norn's
encoding (no dictionary, BYTE_STREAM_SPLIT on floats, zstd), so each variant is still
an artifact the contract accepts.
