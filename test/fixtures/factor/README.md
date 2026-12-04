# Factor run artifacts from `fu` (fixtures for `fafnir factor load`)

Three run artifacts and the registry file they belong to, produced by `fu` itself so
the loader is tested against what `fu` actually writes, not against a hand-made
imitation of it. Every number in them is synthetic: they were computed from `fu`'s
golden fixture (`tests/fixtures/golden` in rtrimble13/fu), about 50 made-up securities.

| Directory | Run | Dates | Run type |
|---|---|---|---|
| `run1/` | `b1bec0f8-d3ed-5bce-be21-a589b086a58e` | 2020-05-15 .. 2020-06-05 | research |
| `run2/` | `413e4467-ac49-557b-a25f-49d0eb38bce5` | 2020-06-08 .. 2020-06-16 | research, continuing run1 from its state |
| `run2b/` | `24c93a95-514a-5135-91a3-0299f108005a` | 2020-06-08 .. 2020-06-16 | backfill: run2's dates again, so it supersedes run2 |

`registry.json` is `fu registry export` for the same model (`us_equity_v1`, version
`1`, status `draft`); `fu-config.json` is the configuration override both were made
with.

Produced on 2026-12-03 by `fu` 0.3.0 at commit
`893b22d6da57b156927ed79c17c63e5bb935d144` (milestone M5, branch `m5-estimation`),
from a checkout of `fu` with `G=tests/fixtures/golden`:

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

- `fu`'s golden fixture treats every weekday as a session, including 2020-05-25
  (Memorial Day), which NYSE does not. The loader refuses dates that are not
  sessions, so the tests add 2020's weekdays to the test database's NYSE calendar
  for their own duration.
- The registry's model is a draft. A draft model's research runs load; the backfill
  run (`run2b`) needs the model published, which the tests do by syncing the file
  with `"status": "published"`.

Regenerate them only together, from one `fu` commit, and update this file.
