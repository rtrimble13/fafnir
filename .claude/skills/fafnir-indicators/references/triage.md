# Triage: the indicator_* flags

The checks, thresholds and keys are in
[operations.md › Indicator data quality](../../../../doc/operations.md#indicator-data-quality).
This is how to work each one. Check against the source itself:
- the series' FRED page and its ALFRED vintages (`https://alfred.stlouisfed.org/series?seid=CODE`);
- the release's notes, from the agency that publishes it.

Never judge from dorq's output or from the stored value alone.

| Check | First question | If it is the source | If it is ours | Closed by |
|---|---|---|---|---|
| `indicator_release_missed` | Did the release happen? Does the series' night show a failure? | The release moved or was cancelled (a shutdown, a holiday): accept with the agency's notice | A failed load: the next night reloads from the watermark, or you re-run it, routine recovery (commands.md) | `dq recheck` once the vintage arrives; `dq accept` for a release that never comes |
| `indicator_stale` | Is the series still published? | Discontinued or paused at the source: propose a retirement (lifecycle.md); a pause that ends closes itself | A load that keeps failing: look at `params.failed_series` night after night | `dq recheck` after the value arrives; a retirement otherwise |
| `indicator_out_of_range` | Is the value what ALFRED shows for that vintage? | The source's value: accept with the ALFRED page. A later revision does not close it, since every vintage is judged | The bound is too tight: propose widening it in the inventory with the history's evidence (`measure-lags`), then sync with the owner's authorisation | `dq recheck` after the bound changes; `dq accept` for a real outlying value |
| `indicator_rebased` | Did the source change base year or units on that vintage? | Real: accept with the source's note, and check the registry's units and bounds still hold (TOTALSL, 2025-02-07: billions to millions, ×1000) | — | `dq accept` (a reviewer confirms it) |
| `indicator_vintage_chain` | An `available_on` before the period ends, or vintages out of order? | A source that publishes before the period ends (a survey): the inventory declares `published_within_period` (UMCSENT and the Philadelphia Fed's are; ADR 0035, 2026-12-09 decision 3, built 2026-12-15), in a pull request, synced with the owner's authorisation; never a looser check | A loader fault | The owner's: report and stop |
| `indicator_revision_outlier` | Do the release notes explain the revision (annual, benchmark, methodology)? A restatement (a vintage revising 12 or more observations) and a revision within 10 units of the values' last decimal are no longer flagged (ADR 0035, 2026-12-15), so a flag is a narrow revision: `detail.vintage_breadth` says how narrow | Explained: accept with the note's reference | — | `dq accept` |
| `indicator_rejected` | The source restated a value under a key already stored | The source changed history without a new vintage: report it with both values; the owner decides | — | By hand (`dq resolve` with the evidence, after the owner's decision) |
| `indicator_metadata_drift` | Did FRED change the title, units, frequency or adjustment? | Same series: put the new units or adjustment in the inventory (pull request), and sync with the owner's authorisation | A different series under the code: a new code, and retire the old | By hand after the sync |

## Rules for every closure

- **Dry run, then the closure.** `--by claude`, and a note naming the source and what
  it showed (fafnir-dba rules 2 and 3).
- **`dq recheck` covers the six SQL checks.** It closes what no longer holds; the
  two dated ones are judged on the US Eastern date. The loader's two
  (`indicator_rejected`, `indicator_metadata_drift`) are closed by hand.
- **Before closing several flags as one, look for the common cause.** Many series
  flagged on one night is one cause, not many problems (fafnir-dba's triage loop):
  a FRED outage, a release the calendar dates wrongly, a check threshold.
- **Never close a flag by editing a vintage or loosening a check** (rules 5 and 6).
