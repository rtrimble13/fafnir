# ADR 0031: An indicator registry beside the Treasury tables, changed by a reviewed file and an audited sync

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestone EI-2 of the
  [indicators roadmap](../plans/indicators-roadmap.md#ei-2--registry-lifecycle-and-vintage-tables)
  (not started)
- Supersedes: for economic indicators only,
  [ADR 0027's amendment §3](0027-treasury-rates-from-fred.md#3-the-series-rows-are-in-the-migration-not-in-sqlseeds)
  ("series rows are in the migration"). It stays in force for the twelve Treasury series.
- Related: [ADR 0027](0027-treasury-rates-from-fred.md) (the Treasury tables this
  leaves untouched), [ADR 0010](0010-on-host-operations-agent.md) (mutations stay with
  the operator), [ADR 0032](0032-indicator-vintages-and-availability.md) (the vintages
  the registry's series carry), [ADR 0026](0026-factor-outputs-load-from-run-artifacts.md)
  (the factor registry's file-and-sync precedent)
- R-IDs: EI-R1, EI-R4, EI-R7, EI-R8
- Gate A: Q6 and Q7 ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

fafnir is to hold the U.S. leading, coincident and lagging indicators with their
revision history. Series must be added, retired and reclassified at any time without
a schema change (EI-R7). Reclassification and retirement must not rewrite history.

ADR 0027 built `core.economic_series` and `core.economic_observation` for the Treasury
curve. Four things make that pair the wrong home for indicators (current-state survey,
fafnir items 1 to 7):

1. A check constraint admits only two quote conventions, and every column comment
   assumes daily percent rates.
2. The rate DQ checks read every series in the table: a monthly series would raise
   `rate_gap` on every session and `rate_out_of_range` on any value above 25.
3. `fafnir ingest rates` loads every `fred` row and refuses anything that is not a daily
   percent series, so one indicator row would fail the nightly rates step.
4. `mart.fn_risk_free`, which fu's model already depends on, reads these tables. The
   operation's guardrail is that the Treasury and risk-free reads stay unchanged, byte
   for byte.

ADR 0027's amendment §3 also puts series rows in migrations. That is right for a fixed
set of twelve series. It is wrong for a list the owner expects to change.

## Decision

### 1. A new registry beside `core.economic_series`

One migration (EI-2) adds these tables to `core`. Migration 0050's objects are not
altered. A regression test holds `fn_risk_free`, `v_treasury_rate*`, `duk yc -S db` and
the rate checks to their output before the migration.

| Table | One row per | Holds |
|---|---|---|
| `core.indicator_series` | series | fafnir's code (for example `PAYEMS`); source (`fred`, `bls`, `bea`, `derived`) and the source's code; title, units, frequency (`D`, `W`, `M`, `Q`) and seasonal adjustment as the source states them; geography (`US` in v1); licence class and note ([ADR 0034](0034-indicator-sources-precedence-and-licensing.md)); the source release and its usual release time in ET; the per-series lag rule ([ADR 0032](0032-indicator-vintages-and-availability.md)); hard bounds; tier (`core`, `extended`); for a derived series, its derivation and version ([ADR 0033](0033-indicator-panels-transforms-and-composites.md)) |
| `core.indicator_lifecycle` | state change | `active` or `retired`, an `effective_from` date and the event that made it. The state on a date is the latest row on or before it |
| `core.indicator_classification` | classification record | the panel (`leading`, `coincident`, `lagging`, `none`, `label`); its basis (`canonical` or `empirical`); its source (the Conference Board's list, a paper, fafnir's measurement); for an empirical record, the method and its version, and the evidence (median turn at NBER peaks and troughs, each with n); whether it is the record of use; `effective_from`; the event that made it |
| `core.indicator_event` | change | append-only audit: the time, the actor (the operator's login, or the agent and the owner's authorisation), the action (`add`, `update`, `retire`, `reclassify`, `purge`), the change as JSON, the reason, the pull request, and the inventory file's git commit |

The vintage, landing and release-calendar tables are ADR 0032's and land in the same
migration.

### 2. The desired state is a reviewed file; the registry is applied from it

- **`doc/indicators/inventory.toml`** is the desired state. It is reviewed in a pull
  request like code. It seeds the registry and generates the catalogue
  (`doc/indicators/catalogue.md`). A CI check fails when the two drift, as the docs
  gate does for code (EI-R8).
- **`fafnir indicators sync`** compares the file with the registry and applies the
  difference. Each change is written as rows and one event. It takes `--dry-run` (the
  default when not on a terminal is to require `--yes` or `--dry-run`) and
  `--format json`, and exits non-zero on drift it will not apply.
- **`fafnir indicators add | retire | reclassify`** perform single changes for an
  operator in a hurry. Each one prints the inventory edit the file then needs, and
  `sync --dry-run` shows the file and the registry apart until it is made.
- **Who runs them.** The operator runs them in production (ADR 0010). An agent on the
  host may run `sync --dry-run` and `status`. It may run a sync only if the owner
  authorises it for that change. The MCP `ops` profile gets `indicator_registry_status`,
  read only.

A migration never inserts, updates or deletes an indicator series row. Adding a series
is a file change and a sync. It is not a schema change (EI-R7).

### 3. Lifecycle: retire is a state, purge is the operator's

- **Retire** writes a lifecycle row effective from a date. Loading stops from that date.
  The series' vintages, its classification history and its past panel membership stay.
  A panel as of a date before retirement still shows it.
- **Reactivate** is a new `active` row.
- **Purge** deletes a series' vintages, landing rows and registry rows. It is a separate
  operator command, `fafnir indicators purge CODE --confirm CODE`. It refuses unless a
  logical dump taken after the last load exists. It is never run by an agent (the
  operation's rule on destructive SQL).

### 4. Classification: canonical and empirical, one panel at a time, effective-dated

- A series carries **both** a canonical record (the Conference Board's component list, a
  paper) and an empirical one (fafnir's turning-point measurement), each with its source
  and evidence. The owner chooses the record of use when the two disagree.
- A series is in **one panel at a time**: `leading`, `coincident` or `lagging`. `none`
  is for supporting inputs (`PI`, the fed funds rate) and `label` is for evaluation-only
  series (`USREC`, `USRECM`). A label is never a feature: panel reads exclude it unless
  it is asked for by name.
- **Reclassification** is a new record effective from a date. It never edits an old one.
  A panel as of T uses the classification in force at T.
- **The reference cycle** is NBER's monthly peaks and troughs, read from `USREC`. NBER's
  announcement dates are a separate small table, because a peak is known only when it
  is announced. Its source was read in EI-4: see the
  [amendment](#amendment-2026-12-07-nbers-announcement-dates-read-ei-4).
- **The empirical method of record** is the one measured in Phase 0. Each series is taken
  at a stated basis (levels for level series, year-on-year for price and credit
  aggregates), smoothed over three months and signed. Its turn is the extreme in a
  window around each NBER turn, and an extreme on the window's edge is no turn. The
  method has a version, and its output is evidence for a classification, not a dating
  rule. A full Bry–Boschan dating is a later option, if the owner wants a more
  defensible method of record.

## Consequences

- Two families of economic tables exist: Treasury (ADR 0027) and indicators (this ADR).
  The Treasury series reach the indicator world only as inputs to derived spreads, read
  through the existing mart views. Converging the two would need its own ADR, and
  nothing needs it now.
- The rates loader and the rate checks need no change, because no indicator row can
  reach them.
- The inventory file is a second place to look. `fafnir indicators status` reports drift
  between it and the registry, and so does the nightly report.
- Every registry change has an event row with its reason and pull request, so "why is
  this series here, and since when" has an answer (EI-R4).
- A series whose lag rule or bounds are not set cannot be synced as `active`. The sync
  refuses it rather than defaulting (the rule against silent defaults).

## Alternatives considered

- **Generalise `core.economic_series` in place.** One registry, but it touches every
  object `fn_risk_free` depends on, and the rate checks and loader would need scoping
  first. That is a regression risk on the one economic input fu's model uses, for no
  present gain.
- **One new registry for both, with the Treasury series moved behind compatibility
  views.** The cleanest end state, but the largest change to the risk-free path.
- **Registry changes by migration** (ADR 0027 §3). Every addition would be a schema
  release, and a rollback would delete the series. That is acceptable for twelve fixed
  series and not for a list that changes.
- **An agent applies registry changes on the host.** Fast, but ADR 0010 keeps
  production mutations with the operator. The file-and-sync design keeps the change
  reviewable and lets an authorised agent apply it.

## Amendment 2026-12-07: NBER's announcement dates, read (EI-4)

**The source, now read** (#383). Every date in
[`doc/indicators/nber_turns.toml`](../indicators/nber_turns.toml) was read on
2026-12-06 from NBER's own pages on www.nber.org, none from memory: the Business
Cycle Dating Committee's announcements list, the announcement page of each turn
(cited per entry in `source_ref`), and the US Business Cycle Expansions and
Contractions table. DOCUMENTED: the committee has announced twelve turns, from the
January 1980 peak (announced 1980-06-03) to the April 2020 trough (announced
2021-07-19). Two pages carry a heading date that disagrees with their own list
entry, URL and dateline; the file uses the agreeing date and notes each. The
committee's other memos (1979, 1990, 2003, 2008, 2010) announce no turn and are
not entries.

**How it is loaded.** `fafnir indicators nber-sync` applies the file in the
registry's style (§2): a dry run, `--yes`, `--pr`, one `core.nber_turn_event` per
turn with the file's commit. From migration 0058 `core.nber_turn_announcement` is
append-only by trigger, which supersedes the 0057 note that a mistyped date is
corrected with the file: the sync refuses a file that changes a loaded turn, and a
correction path (a new event that supersedes a turn) is not built. If one is ever
needed it is a schema change and the owner's decision.

**Decided: the turns before 1980.** NBER's table dates 57 earlier turns (the
December 1854 trough to the March 1975 trough), but the committee did not announce
them as they happened, so they have no announcement date. Two treatments were
possible: (a) a stated "known from" date for them, or (b) a read of a label month
that rests on them is always `hindsight`. Until 3.28.0 the reads behaved as (b).
**The owner decided (a) on 2026-12-07**: the 57 turns are known from 1980-06-03,
the committee's first announcement, and carry `basis = 'stated'` so that they stay
distinguishable from the twelve announced turns (`basis = 'announced'`). The
decision, its reasoning and what it changes in the reads are recorded in
[ADR 0033 §6's amendment](0033-indicator-panels-transforms-and-composites.md#amendment-2026-12-07-the-turns-before-1980-are-known-from-1980-06-03-migration-0060);
migration 0060 adds the column, and the file lists the 57 with their source and
the revision check.
