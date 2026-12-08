# ADR 0034: Indicator sources: FRED first, the agencies only where FRED lacks a series, and a licence on every series

- Status: Accepted (2026-12-06, at the owner's Gate B approval of the planning set for
  Operation Fafnir: Economic Indicators; rtrimble13/fafnir#330)
- Date: 2026-12-06
- Implemented by: milestones EI-1 (dismal) and EI-3 (loader) of the
  [indicators roadmap](../plans/indicators-roadmap.md) (not started)
- Related:
  - [ADR 0015](0015-multi-vendor-provenance-and-precedence.md), multi-vendor precedence:
    this ADR applies its rule to indicators.
  - [ADR 0017](0017-vendor-access-is-one-library-not-a-distribution-per-vendor.md),
    `fafnir.sources`.
  - [ADR 0027](0027-treasury-rates-from-fred.md), FRED through dismal.
  - dismal's ADR 0022, the full-vintage and release-calendar output.
- R-IDs: EI-R2, EI-R4, EI-R15
- Gate A: Q2, Q10 ([decision brief](../plans/indicators-decision-brief.md#gate-a-decisions))

## Context

The same series is often published by its agency (BLS, BEA, the Census Bureau, the Fed)
and redistributed by FRED. Only FRED's archive, ALFRED, keeps every vintage. The owner
will not buy data at this time. Some series on FRED belong to third parties and carry
their terms. In the Phase 0 inventory these are Moody's `BAA10Y`, the University of
Michigan's `UMCSENT` and ICE's high-yield OAS. FRED truncates some third-party history:
it keeps three years of the ICE OAS and ten years of the S&P 500 (MEASURED).

## Decision

1. **FRED and ALFRED first.** Every series FRED carries is loaded from FRED through
   dismal (`fafnir.sources.fred`, ADR 0027's client, extended for the full-vintage mode).
2. **BLS and BEA directly, only where FRED lacks a series.** These loads go through
   dismal, as FRED's do. They have current values only, so their vintages are `observed`
   or `lag_rule` (ADR 0032). The core inventory needs none of them. The path is built
   in EI-1 and EI-3 so that it exists before it is needed.
3. **No competing values.** A series has exactly one source in the registry. An agency
   value for a series loaded from FRED is never written into a panel. It is read only by
   `indicator_mirror_disagreement`, a DQ cross-check, and only for the series the
   inventory marks `mirror = "bls:…"` or `"bea:…"`. That makes this ADR 0015's
   precedence rule with one candidate.
4. **A licence class on every series**, set in the inventory and stored in the
   registry:

   | Class | Meaning | Served by fafnir's API and MCP |
   |---|---|---|
   | `public` | a U.S. government work or equivalent | yes |
   | `third_party` | a copyrighted series redistributed by FRED | to the owner's own keys only; never in an export, fixture or document |
   | `derived` | computed by fafnir from series above | as its most restrictive input |

   `UMCSENT` and `BAA10Y` are `third_party`. Before EI-8 loads them, the owner reads
   their terms as FRED states them (UNVERIFIED today: FRED's pages were not readable
   from the planning session) and records the reading in the inventory's
   `licence_note`. A series whose terms forbid storage is not loaded. No fixture, test
   or document contains vendor values (the operation's rule). Fixtures are synthetic.
5. **No paid sources.** A paid component is replaced by a named public substitute,
   recorded in the catalogue: ISM new orders by the Philadelphia Fed's new orders, and
   the Conference Board's credit index by NFCI and `BAA10Y`. A paid source would need
   a new decision by the owner and a new ADR.
6. **U.S. only in v1,** with a `geography` column, so that a later non-U.S. series is a
   registry row and not a schema change.
7. **Keys from the environment only.** FRED's key stays in dismal's configuration on the
   host, as ADR 0027 has it. `BLS_API_KEY` and `BEA_API_KEY` go in
   `/etc/fafnir/fafnir.env`, an operator action (EI-P1). No key is written to a file in
   any repository.

## Consequences

- One FRED client serves both the Treasury and the indicator loads. dismal's
  full-vintage mode must be released before EI-3 (dismal's EI-1).
- The BLS keyless lane is exhausted on shared addresses (MEASURED), and BEA returns
  nothing without a key (MEASURED). Both keys are needed before any agency read,
  including the DQ cross-check.
- The licence class constrains what the API serves. A `third_party` series in a panel
  read by a non-owner key is withheld and reported as withheld, never silently
  dropped.

## Alternatives considered

- **The agency as the primary source.** It is authoritative, but it has no vintages,
  which defeats EI-R2.
- **Both sources in the panel, with precedence by date.** Two values for one series, and
  silent switches between them. Rejected (ADR 0015's reasoning).
- **Scraping ALFRED's download pages.** No key is needed, but the site has no contract
  and caps each request at 12 vintages (MEASURED). It was used only to measure, in
  Phase 0.

## Amendment 2026-12-08: who the owner's keys are (EI-6, migration 0062)

§4 serves a `third_party` series "to the owner's own keys only". EI-6 decides how a
reader is known to be the owner's, and what the others see:

- **An API key says so when it is issued**, and never later:
  `ops.api_key.serves_third_party`, set by `fafnir api key create NAME
  --third-party` and by nothing else. Every key issued before migration 0062 is
  `false`, and the column has no default. A change is a new key (revoke and
  reissue), so a key's licence is as auditable as its name.
- **An MCP server says so when it is started**: `fafnir-mcp --third-party`, on the
  command line in the client's configuration, never an environment variable or a
  tool argument. Without it, it withholds.
- **A direct connection is the host's own** and is served everything: whoever holds
  a DSN on the host can read `core` (or the views) anyway, and withholding there
  would protect nothing. The library's default is `withhold_third_party=False`.
- **Neither a request nor an agent chooses.** The API sets the argument from the
  key and refuses a request that sends it (400); no MCP tool takes it.
- **Withheld means named.** The rows are dropped and the lineage block's
  `withheld` lists each series, its licence and the restricted inputs that made a
  derived one restricted; duk prints it on stderr. A read of only withheld series
  is refused, naming them, rather than answered empty.
- **One computation of "most restrictive input"**, `mart.v_indicator_licence`, for
  every reader.

