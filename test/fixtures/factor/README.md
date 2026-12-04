# Factor run artifacts from `fu` (fixtures for `fafnir factor load`)

Three run artifacts and the registry file they belong to, produced by `fu` itself so
the loader and the `duk factor` reads are tested against what `fu` actually writes,
not against a hand-made imitation of it. Every number in them is synthetic: they were
computed from `fu`'s golden fixture (`tests/fixtures/golden` in rtrimble13/fu), about
50 made-up securities.

| Directory | Run | Dates | Run type |
|---|---|---|---|
| `run1/` | `3c98ddbb-891f-50f1-9527-26319a8a9af4` | 2020-05-15 .. 2020-06-05 | research |
| `run2/` | `bee08892-7a8c-5064-96c0-f732cc11510d` | 2020-06-08 .. 2020-06-16 | research, continuing run1 from its state |
| `run2b/` | `07697714-7de2-54fb-81c4-72b8d6df92b4` | 2020-06-08 .. 2020-06-16 | backfill: run2's dates again, so it supersedes run2 |

`registry.json` is `fu registry export` for the same model (`us_equity_v1`, version
`1`, status `draft`, config hash `7b2eb332bb1d…`); `fu-config.json` is the
configuration override both were made with.

**Manifest contract version 2** ([ADR 0026](../../../doc/adr/0026-factor-outputs-load-from-run-artifacts.md),
amendments 2026-12-03 and 2026-12-04): every exposure file carries `market_cap`, the
model declares every style's `transformed_rule` (two `stored`, Size `equal`, the rest
`recovered` from the run's `restandardize_*` diagnostics), and each manifest carries
fu's `fu_diagnostics` input block with its whole-run diagnostic rows.

Produced on 2026-12-04 by `fu` 0.6.0 at commit
`7d930693193910be231cfcc44024a00bae97da10` (rtrimble13/fu#7), from a checkout of `fu`
with `G=tests/fixtures/golden`:

```bash
fu registry export --sic-map $G/siccodes_synthetic.txt \
    --industry-map $G/industry_map_synthetic.csv --config fu-config.json \
    --out registry.json
fu compute --from 2020-05-15 --to 2020-06-05 --run-type research --fixture $G \
    --sic-map $G/siccodes_synthetic.txt --industry-map $G/industry_map_synthetic.csv \
    --config fu-config.json --state-dir state --out out
fu compute --from 2020-06-08 --to 2020-06-16 --run-type research ...  # same options
# run2b: a copy of state without the 2020-06-16 entry run2 left, then
fu compute --from 2020-06-08 --to 2020-06-16 --run-type backfill ...
```

Two things about them a test has to know:

- The dates are NYSE sessions. `fu`'s golden fixture keeps only NYSE sessions since fu
  0.4.0 (2020-05-25, Memorial Day, is not one), so the old workaround of adding
  every 2020 weekday to the calendar is gone. The test database is seeded with
  2023-2024 only, so the tests add 2020's NYSE sessions
  (`fafnir.db.seed.trading_days`) for their duration.
- The registry's model is a draft. A draft model's research runs load; the backfill
  run (`run2b`) needs the model published, which the tests do by syncing the file
  with `"status": "published"`.

Regenerate them only together, from one `fu` commit, and update this file.
