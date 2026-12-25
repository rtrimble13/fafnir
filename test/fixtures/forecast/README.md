# Forecast run artifacts from `norn` (fixtures for `fafnir forecast load`)

Two compute runs, four score runs of one of them, and the registry file they belong
to, produced by `norn` itself so the loader is tested against what norn actually writes, not against a hand-made
imitation of it. Every number in them is synthetic: norn computed them from its
golden fixture (`tests/fixtures/golden` in rtrimble13/norn), 50 made-up securities
(`security_id` 1001 to 1050).

| Directory | Run | Origins | Run type | Model |
|---|---|---|---|---|
| `golden_vol.1/` | `134d562e-a247-5af1-9f0d-ca4efa48ffe4` | 2024-01-02 .. 2025-01-31 (272 sessions) | backfill | `golden_vol@1`: EWMA, GARCH-t, GJR-skew-t and HAR-RV |
| `realized/` | `4b498fb8-de19-5b8f-a2f7-9f6faa3e5c12` | 2024-01-02 .. 2025-01-31 | backfill | none: the realized set |
| `score.targets/` | `e368bcdb-3677-5f82-93d4-881007e49d31` | 2024-08-01 .. 2024-09-30 (42) | backfill, purpose `score` | none: the targets |
| `score.golden_vol.1/` | `aa0a2986-91d7-5a52-80b3-0ed8198660e5` | the same | backfill, purpose `score` | `golden_vol@1`: accuracy and diagnostics |
| `rescore.targets/` | `280f743c-081c-52d3-aea9-f4aad75bf336` | the same | backfill, purpose `rescore_pending` | none: the targets |
| `rescore.golden_vol.1/` | `cc9f2162-9a59-52d5-9a21-de1cc7e1c6f7` | the same | backfill, purpose `rescore_pending` | `golden_vol@1`: accuracy and diagnostics |

`golden_vol.1/` holds `security_state`, `security_param` and `security_monthend` for
2024 and 2025; `realized/` holds `security_realized` for the same years. Neither has a
small table: norn writes none for these models yet. The score runs are
[below](#the-score-runs).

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

## The score runs

`norn score` over `golden_vol.1/` (this directory's copy), origin months 2024-08 and
2024-09, as of 2025-01-31, on norn's golden reads (fafnir ADR 0039's amendment of
2026-12-16; VM-A8, fafnir#363). Each scoring writes two runs: the targets
(`security_target`, `pending_target`; model null) and the model's `accuracy` and
`diagnostic`, whose `norn_run` input names `golden_vol.1/` by its run id and the
sha256 of its manifest.

- `score.*`: the first scoring. Security 1006 delisted on 2024-08-30 and fu's
  return for it is not in the reads, so its 59 targets whose windows hold the
  delisting are pending (`counts.pending`, `pending_target.parquet`). 1043, an ETF
  that closes, is zero after its last bar and never pending. One evaluation
  diagnostic breaches (the EWMA's Normal 99% VaR, Kupiec p 0.005).
- `rescore.*`: the same scoring with fu's imputed return for 1006 added to the
  reads (−10% on 2024-09-03, fu run `fu-run-2`), purpose `rescore_pending`: every
  pending target scored, accuracy recomputed with `n_pending` 0.

Written by norn 0.30.0 at commit `766e660308e082c692a01744b2e32178e4d9a202`
(rtrimble13/norn#87), from norn's `tests/` directory with its virtualenv, by this
script (`python make_score_fixture.py <golden_vol.1> <out> <git sha>`), the four
directories copied from `<out>/score/` and `<out>/rescore/`:

```python
import norn  # noqa: F401  (before NumPy and pyarrow)
import sys
from datetime import date
from pathlib import Path

import pyarrow as pa

sys.path.insert(0, str(Path.cwd()))
from golden import READS_DIR, golden_model  # noqa: E402
from norn import scoring as S  # noqa: E402
from norn.data import FixtureSource  # noqa: E402

run_dir, out, sha = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
model = golden_model()
months = (date(2024, 8, 1), date(2024, 9, 1))
as_of = date(2025, 1, 31)
S.score([run_dir], as_of, lambda: FixtureSource(READS_DIR), out / "score",
        "backfill", git_sha=sha, models={model.spec: model}, months=months)


def with_fu() -> FixtureSource:
    """fu's imputed return for 1006 (last bar 2024-08-30), on 2024-09-03."""
    src = FixtureSource(READS_DIR)
    t = src.table("delisting_returns")
    row = {k: None for k in t.column_names}
    row.update(security_id=1006, date=date(2024, 9, 3), run_id="fu-run-2",
               total_return=-0.10, return_imputed=True)
    for k, v in (("covered", True), ("in_estu", False)):
        if k in row:
            row[k] = v
    src.replace("delisting_returns",
                pa.concat_tables([t, pa.Table.from_pylist([row], schema=t.schema)]))
    return src


S.score([run_dir], as_of, with_fu, out / "rescore", "backfill", git_sha=sha,
        models={model.spec: model}, months=months, purpose="rescore_pending")
```

The tests make the other score runs they need (a later full scoring, a broken
target, a tampered `norn_run`, an aggregate target norn does not write yet) from
these with `forecast_artifact_fixture.rerun`.


## The CMA run

`golden_cma.1/` is norn's `tests/fixtures/golden/expected/golden_cma.1`, byte for
byte: run `1fe5aba9-5517-53d5-83e0-dede463a00a5`, a backfill of `golden_cma@1` at the
13 month-ends from 2024-01-31 to 2025-01-31. norn 0.25.0 wrote it at commit
`5e244784268a88f9b9be377d03474b618c3be72f`. It holds only small tables:
- `cma`;
- `cma_implied`;
- `asset_class_covariance`, one row per cell;
- `aggregate_forecast`, the long horizons of the classes and of the six aggregates.

`golden_cma-1.json` is the model file it was computed under. It is `us_cma_v1@1`'s
configuration on the fixture's history, with three of the fixture's securities as the
ETF proxies (1046, 1042, and 1043, which closes).

`cma-registry.json` is `norn registry export` for that model file, from norn 0.32.0
(rtrimble13/norn#90, commit `0330965ae64f44c99f5d432dde91ce0d3e8d7019`). This is the
first export that states the aggregates and asset classes:

```bash
norn registry export --model-file tests/fixtures/golden/expected/golden_cma-1.json \
    --out cma-registry.json
```

It holds `golden_cma` version `1` as `draft` (config hash `5c87bca70b8a…`), its 11
series, the market and five size buckets, and eight asset classes. The tests sync it
as `published` so that the backfill loads.

## The return run

`golden_ret.1/` is run `e694bdda-d8e9-547c-858f-73fb1c400396`: a backfill of
`golden_ret@1` at the same 13 month-ends, by norn 0.33.0 at commit
`da734b2783b68753c30f534d7ba8727f4f4ef29f` (rtrimble13/norn#93). It holds
`security_monthend` for 2024 and 2025, two series: `sec_ret_shrunk_mean` and
`sec_ret_capm`. It was made here, not copied from norn's fixture, because a return run
names the volatility and CMA runs it read and those must be this directory's:

```bash
norn --format json compute --model-file golden_ret-1.json \
    --input-model-file golden_vol-1.json --input-model-file golden_cma-1.json \
    --artifact golden_vol.1 --artifact golden_cma.1 --fixture <norn's golden reads> \
    --from 2024-01-02 --to 2025-01-31 --run-type backfill --batch-size 12 --out OUT
```

`golden_ret-1.json` is the model file it was computed under: `us_ret_v1@1`'s
configuration on the fixture's history, reading `golden_vol@1` and `golden_cma@1`.
`ret-registry.json` is `norn registry export` for it, by the same commit (config hash
`ce2544208a40…`).
