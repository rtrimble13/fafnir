# ADR 0005: Walk-forward cadence, the rolling window and the fallback rule

- Status: Proposed (accepted at G1)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q8 option 1; Q5 for the backfill's compute; Q1-c
  for κ)
- Related: [ADR 0002](0002-engine-arch-with-arima-garch-cross-check.md),
  [ADR 0004](0004-coverage-universe-aggregates-and-asset-classes.md),
  [ADR 0006](0006-data-in-artifacts-out.md),
  [ADR 0009](0009-agent-operability.md); methodology §2 (origin, horizon, target
  window) and the walk-forward section; fafnir ADR 0034 (point-in-time rules), ADR 0037
  (pipeline operations: the unit, its ordering, its memory cap, the backfill window)
- RV-IDs: RV1, RV2, RV9, RV16

## Context

A forecast is honest only if everything it used was known at its origin, the close of
session t (methodology §2). For a fitted model that means the parameters too: a GARCH
fitted on a window ending after t has seen the future, however slightly.

Costs and constraints (memo Q8, Q5, S1, S4):

- A GARCH-family fit costs 20–57 ms; a fixed-parameter filter step costs microseconds
  from stored state. About 5,300 securities filtered daily take 10–15 s; a month-end
  refit night takes 2–4 minutes on four cores.
- Daily origins for derived horizons cost no extra storage: horizons are derived on
  read from daily state (fafnir ADR 0032). Stored horizons (returns, CMAs, the blend)
  cost about 21 times more daily than at month-end.
- GARCH parameters are stable month to month. Expanding windows let old regimes
  dominate; windows shorter than two years make persistence unstable.
- The full backfill is about 34–70 core-hours, 9–18 hours on the host, and must run
  in chunks outside the nightly window and never beside fu's M9 backfill.
- Fits fail: 0.2% of GARCH-t and 0.4% of GJR-skew-t fits did not converge in S4.

## Decision

### Cadence

1. **Daily origins** for realized estimates and for the volatility state of every
   model (EWMA, GARCH-t, GJR-skew-t, HAR): the stored next-session variance and, for
   HAR, its stored 5- and 21-session values. Every horizon up to 252 sessions, and VaR
   and ES, derive from that state.
2. **Month-end origins** (the month's last XNYS session) for stored horizons of 63
   sessions and over, the security-return benchmarks, the long horizons (3, 5, 10
   years), the CMAs and the asset-class covariance.
3. **Refits at month-end.** GARCH-t and GJR-skew-t are refitted, and HAR re-estimated,
   on the month's last session, on a **rolling window of the most recent at most 2,520
   sessions, with a minimum of 504**. Between refits, a **daily filter with fixed
   parameters** advances the state by one session. κ is computed at each refit.
4. **Walk-forward integrity.** Every parameter set records `training_start` and
   `training_end`. For every stored forecast, `training_end ≤ origin`, and a forecast
   at origin t uses parameters from the latest refit on or before t. A test asserts it
   on every row of the golden run; norn's writer refuses (exit 4) an artifact in which
   it fails.
5. **Scoring runs nightly** as horizons mature ([ADR 0007](0007-evaluation-and-diagnostics.md));
   accuracy aggregates are by month.

### The fallback rule

6. **A fit that is not accepted is replaced only by a recorded rule, and flagged.**
   The order, in the model configuration and hashed with it:

   | Step | When | Then |
   |---|---|---|
   | 1 | the refit is not accepted, and the previous accepted parameters are at most `fallback_max_age_months` old (proposed 3) | carry those parameters forward; filter with them |
   | 2 | no such parameters | the family's benchmark: the EWMA state, under the challenger's series, flagged |
   | 3 | the security is short of EWMA's 63 sessions, or the state is non-finite | no value; the row is absent and counted |

   Every row produced under step 1 or 2 carries a fallback flag (the contract's
   `flags` bit) and `fallback_reason`, the code of the refusal behind it. Scoring reports fallback rows separately, and a
   challenger's evaluation is computed with and without them.
7. **Reason codes**, a closed list kept in `norn.errors` and the contract:

   | Code | Meaning |
   |---|---|
   | `short_history` | fewer sessions in the window than the model's minimum |
   | `not_converged` | the optimizer reported failure |
   | `nonstationary` | persistence (α + β, or α + β + γκ) ≥ 1 |
   | `bound` | a parameter at or outside its configured bound |
   | `non_finite` | a non-finite likelihood, parameter or state |
   | `no_range` | a range-based input on a bar without a range |

   An unknown condition is never mapped to the nearest code: it is an error (exit 1)
   until a code is added in a release. An open DQ flag on an input is **not** a reason
   to refuse a fit: the forecast is produced and carries `input_dq` (memo Q4, job 1;
   [ADR 0007](0007-evaluation-and-diagnostics.md)).

### The backfill

8. **`norn backfill` replays the same schedule** over a range, in date chunks, and
   labels every row `backfilled`. Each chunk reads its own sessions plus a **lookback
   buffer** of the longest window it needs (2,520 sessions for a refit, 60 months for
   a trailing return), so memory depends on the chunk, never on history.
9. **Chunks are resumable and idempotent.** A chunk starts from the state the
   previous one stored ([ADR 0006](0006-data-in-artifacts-out.md)); a completed chunk
   is skipped on resume; re-running a chunk with the same inputs writes the same run
   id and bytes. A chunk boundary falls on a month-end, so chunked and single runs
   refit on the same sessions; their outputs agree within the reproduction tolerance.
10. **Bounded resources.** The chunk size is chosen so the peak stays under the memory
    cap fafnir ADR 0037 sets for the unit (`MemoryMax=2G`, with a 15-minute nightly
    budget, both to be confirmed at VM-A11). Security panels
    are float32 except state and parameters, which are float64. Work is parallel over
    securities, never over dates.

## Consequences

- Daily volatility for `risky` and backtests, month-end for everything that is slow or
  stored, at one-twentieth of the storage of daily stored horizons.
- A month-old parameter set is in use on the last day before a refit. That is the
  price of monthly refits and is what the walk-forward test pins down.
- Fallback rows are visible in every score and every count, so a model that "works"
  only because it fell back to EWMA is seen as such.
- The reason codes are an interface for fafnir's checks and the morning report; adding
  one is a release.

## Alternatives considered

- **Everything daily (Q8 option 2).** The most storage and compute, and heavily
  overlapping daily return forecasts that add little.
- **Everything month-end (Q8 option 3).** No daily volatility for `risky` or for
  backtests that rebalance more often.
- **Expanding windows.** Old regimes dominate persistence.
- **Daily refits.** About 21 times the fit cost for parameters that barely move.
- **Falling back silently to EWMA, or to the last value.** A plausible number in place
  of an answer (CLAUDE.md, invariant 11).
