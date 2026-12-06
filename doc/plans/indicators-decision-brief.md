# Economic indicators: decision brief for Gate A

- Status: **Gate A decided, 2026-12-05 and 2026-12-06; the planning set was approved at
  Gate B on 2026-12-06, with one change to Q1: the recession probit is dropped**
  (it is a forecast; [master roadmap](operation-fafnir-indicators-master-roadmap.md#decided-at-gate-b)).
  This brief is kept as the record of what was asked; the ADRs and the master roadmap rule. Every question is answered;
  the [owner's decisions](#gate-a-decisions) are recorded below and are the rule where
  they differ from a recommendation in the body. Phase 1 (the planning set) moves them
  into the master roadmap's decision log and the ADRs. Written 2026-12-05.
- Facts and their labels (DOCUMENTED, MEASURED, UNVERIFIED) are in the
  [current-state survey](indicators-current-state.md); this brief cites it as "CS".
- Each question gives the context, the options, a recommendation with its evidence, the
  consequences, and what is still unknown. **The recommendation comes first, but it is
  a recommendation.**
- When answered, every decision goes, dated, into the decision log of the master
  roadmap (Phase 1), and from there into the ADR of the repository it binds.

## Contents

- [Gate A decisions](#gate-a-decisions)
- [The decisions at a glance](#the-decisions-at-a-glance)
- [Q1. Capabilities](#q1-which-capabilities-do-indicators-create)
- [Q2. Inventory](#q2-a-reasonably-complete-inventory)
- [Q3. Loading](#q3-how-data-is-loaded)
- [Q4. Diagnostics and dorq](#q4-diagnostics-and-dorq)
- [Q5. Space](#q5-space)
- [Q6. Registry and lifecycle](#q6-registry-and-lifecycle)
- [Q7. Classification](#q7-classification)
- [Q8. Vintages and availability](#q8-the-vintage-and-availability-standard)
- [Q9. Panels](#q9-panel-design)
- [Q10. Sources, precedence, licensing](#q10-sources-precedence-and-licensing)
- [Q11. The `duk` surface](#q11-the-duk-surface)
- [Q12. Scope at the edges](#q12-scope-at-the-edges)
- [Q13. Operations](#q13-operations)
- [What each open question blocks](#what-each-open-question-blocks)

## Gate A decisions

The owner's answers, given through structured questions. **Bold** marks where the
answer differs from or adds to the recommendation.

| Q | Date | Decision | Consequence for Phase 1 |
|---|---|---|---|
| Q1 | 2026-12-05 | The four capabilities, plus real-time vs revised research, macro betas, a real-time recession probit and Sahm example with a skill, and regime-conditional premia | As recommended |
| Q2 | 2026-12-05, 2026-12-06 | **No paid data feeds at this time.** The lists stand: 27 core series and 2 labels in v1, 12 extended later through the add-series workflow | Public substitutes only; licence reading for UMCSENT and BAA10Y before load |
| Q3 | 2026-12-06 | ADR 0027's path generalised: a dismal full-vintage mode, a new landing table, append-only `(series, obs_date, realtime_start)`, a restartable per-series backfill, an incremental nightly step, production loads by the operator | As recommended |
| Q4 | 2026-12-06 | (a) fafnir's SQL checks own the gate; dorq in shadow with fafnir's profiles; no dorq change. (b) A new generic time-series module and `fu.diagnostics.macro` in fu | As recommended; no dorq roadmap |
| Q5 | 2026-12-06 | No volume grows for this project; the pilot measures size and time against the estimate | As recommended |
| Q6 | 2026-12-05 | A new registry and vintage tables **beside** `core.economic_series`; desired state in a reviewed inventory file, applied by `fafnir indicators sync`, run by the operator; an append-only audit; purge operator-only | An ADR superseding ADR 0027's amendment §3 for indicators only |
| Q7 | 2026-12-05 | Canonical and empirical records; one panel at a time, plus "none" and "label"; effective-dated reclassification; NBER monthly dates | As recommended |
| Q8 | 2026-12-05 | ALFRED realtime periods; a flagged conservative lag rule before coverage, excluded by default from real-time reads; the Real-Time Data Set later; a date plus a release time; **next session** by default, a same-session opt-in later | Measured since: ALFRED dates a daily spread on its own day, so the next-session rule is required, not only cautious |
| Q9 | 2026-12-05, 2026-12-06 | As recommended, **plus three composites in v1 (leading, coincident, lagging)**, built CB-style: each component's monthly change standardised by its own expanding-window volatility, equal weights, cumulated, computed per as-of date so each composite has vintages | A composite ADR; composites are versioned derived series with lineage (ADR 0019 pattern) |
| Q10 | 2026-12-06 | FRED/ALFRED first; BLS and BEA direct only where FRED lacks a series and as a DQ cross-check; a licence field; no paid data; US only, with a geography column | As recommended |
| Q11 | 2026-12-06 | `duk macro series|panel|obs|vintages|calendar`; vendor modes through dismal store nothing; bulk reads require `as_of` or `latest`; the CLI defaults to latest and says so; the same reads over the API and MCP | As recommended |
| Q12 fu | 2026-12-06 | Diagnostics now (macro attribution on the existing model, and candidate macro betas measured); **a macro style factor through fu's add-factor workflow is an optional later milestone**, taken only if the diagnostics show it adds explanatory power; no time-series model family | fu ADR 0002 and fafnir's `model_family` untouched |
| Q12 regime | 2026-12-06 | **A statistical regime model** (Markov switching on the composites), **estimated in fu and stored in fafnir nightly** as a versioned derived series, served by `duk macro` and MCP. Filtered probabilities only, from as-of panels, with parameters re-estimated on an expanding window ending at T; smoothed probabilities only in evaluation and labelled; NBER dates only as labels; it classifies the present and does not forecast (EI-R15) | A fu regime module and model version; a fafnir loader, table, DQ and read for regime artifacts (separate from the factor artifacts); ADRs in fu and fafnir |
| Q12 portable | 2026-12-06 | ADR 0062 and a roadmap entry; no code | As recommended |
| Q12 alpha-tango | 2026-12-06 | v1 skills: `economic-dashboard`, `recession-indicators`, **`business-cycle-regime`** (reads the stored regime series) | alpha-tango ADR 0003 records the domain and three skills |
| Q12 others | 2026-12-06 | Legacy `duk`, `fred`, `bls`, `bea` untouched. **fit and arima-garch in scope "only as appropriate"; a change to either needs a compelling reason**: fafnir's panels carry their design obligations (arima-garch: one series' regressors lagged to t−1 as CSV; fit: NSA CPI for index ratios), and each gets a short roadmap note, proposed at Gate B; no code | Two roadmap notes for Gate B review |
| Q13 | 2026-12-06 | Nightly, after the rates step; alerting through the nightly report and DQ; a new `fafnir-indicators` skill; operator actions agreed (BLS and BEA keys, outbound hosts, the pinned dismal, production backfills by the operator after a logical dump). **dismal adopts release-on-merge** | A dismal ADR (0021) superseding its ADR 0006; its first release precedes fafnir's dependence on the vintage mode |

## The decisions at a glance

The recommendations as first written. Where they differ, the decisions above rule.

| Q | Recommendation in one line |
|---|---|
| Q1 | The four capabilities, made real by three panels, as-of reads and fu diagnostics; of the eleven further analyses, real-time-vs-revised research, macro betas, the recession probit and regime-conditional premia in this project, the rest later |
| Q2 | 27 core series (3 of them term spreads derived from Treasury data fafnir already holds) plus 2 labels; 12 extended; every paid component replaced by a named public series |
| Q3 | ADR 0027's path generalised: one FRED request per series for all realtime periods, a landing row per response, an append-only vintage table, a restartable backfill, a nightly upkeep step |
| Q4 | Yes to the hypothesis: (a) fafnir's SQL checks own the gate, dorq runs the point-series checks in shadow with fafnir's profiles, and no dorq change in v1; (b) in fu, a new generic time-series layer plus a macro layer |
| Q5 | Tens to a few hundred MB, not GB: no volume needs to grow for this project. Storing vintages as change-only realtime periods, not snapshots, is what keeps it so |
| Q6 | A new registry beside `core.economic_series`, leaving the Treasury tables untouched; desired state in a reviewed file, applied by a sync command, audited in an append-only event table |
| Q7 | Both canonical and empirical, recorded with source and method; one panel at a time, plus "no panel" for supporting series; NBER monthly dates |
| Q8 | ALFRED realtime periods where they exist; before that, a conservative per-series lag rule, flagged; a date plus a release time; panels use a value from the next session after it was published, as `fn_risk_free` does |
| Q9 | Long storage, long and wide reads; native and session-aligned grids with an age column; simple transforms on read within one vintage; no composites in v1 |
| Q10 | FRED/ALFRED first for every series it carries; BLS and BEA direct only where FRED lacks a series, and as a DQ cross-check; no paid data; US only, with a geography column |
| Q11 | `duk macro …`; vendor modes are dismal passthroughs that store nothing; bulk reads must say `as_of` or `latest`; CLI defaults to latest and prints that it did |
| Q12 | fu: diagnostics only. portable: roadmap and ADR only. alpha-tango v1: `economic-dashboard` and `recession-indicators`. Legacy repositories and fit out of scope |
| Q13 | Nightly, after the rates step; alerting through the nightly report; operator keys, hosts and a first tagged dismal release; the operator runs production backfills |

---

## Q1. Which capabilities do indicators create?

### Context

The owner assumes four capabilities. Today none has an input: fafnir holds only the
Treasury curve (CS, fafnir). alpha-tango's macro path is the `dismal` CLI read live
(CS, alpha-tango). portable names no source of capital market assumptions (CS,
portable). fu has no time-series diagnostics (CS, fu).

### What makes each of the four real

| Capability | Series | Panels and reads | Diagnostics | Where |
|---|---|---|---|---|
| Economic analysis | the core inventory (Q2) | the three panels, as of a date and latest; vintage histories; the release calendar | DQ on the series (Q4a) | fafnir, `duk`, MCP; alpha-tango `economic-dashboard`, `recession-indicators` |
| Factor modelling | the core inventory, aligned to NYSE sessions | the session-aligned panel with its age column (Q9) | macro betas and their stability; predictive regressions of factor returns; real-time vs revised (Q4b) | fu (diagnostics on fu's factor returns and exposures); fafnir serves the inputs |
| Capital market assumptions | growth (GDPC1, PAYEMS), inflation (core CPI and PCE; extended: breakevens and TIPS yields), the Treasury curve, credit spreads (BAA10Y) | monthly and quarterly native panels as of a date | none beyond (a) | portable reads through `duk` (ADR 0062, proposed); the CMA arithmetic is later and is portable's |
| Portfolio optimization | the same as CMAs | the same | regime-conditional premia (fu) as evidence | portable `po` (ADR 0061's "supplied" expected returns); later |

### Further analyses

| Analysis | Value | Needs | Repository | Recommendation |
|---|---|---|---|---|
| Real-time vs revised data | High: measures how much apparent predictability is revision look-ahead. It is the reason to store vintages at all | vintages; as-of and latest reads | fu (diagnostic), fafnir (`doc/indicators.md` example) | **This project** |
| Inflation and rate sensitivity of securities (macro betas) | Medium-high: a risk lens fu lacks | session-aligned panel; fu's returns | fu | **This project** (the exposure side of Q4b) |
| Real-time recession probability (term-spread probit, real-time Sahm) | High for alpha-tango; a worked example of the as-of read | T10Y3M (derived), UNRATE vintages; USREC as label only | fafnir docs; alpha-tango `recession-indicators` | **This project**, as a usage example and a skill. FRED also publishes `SAHMREALTIME` (MEASURED: from 1959, vintages from 2019) |
| Regime-conditional factor premia | Medium: evidence for factor timing without building a timing model | panels, a regime label, fu's factor returns | fu | **This project** (a diagnostic) |
| Business-cycle regime identification | Medium | the panels; a rule or a model | alpha-tango `business-cycle-regime` | **Later**: a regime model is a model with parameters; the diagnostic above needs only a stated rule |
| Top-down sector rotation | Medium | the panels; fafnir's group views (not built) | alpha-tango `equity-screening` 0.3 | **Later**: alpha-tango gates it on fafnir's group views |
| Macro scenarios and stress through factors | Medium | macro betas; fu's covariance | portable `risky` (v0.4) | **Later**: portable's roadmap does not ask for it today (CS, portable); record it in ADR 0062 as a possibility |
| Nowcasting (mixed-frequency DFM) | Medium | the panels at native frequency | — | **Out of scope**: a nowcast is a forecasting model (EI-R15) |
| Time-series macro factor model, macro-mimicking portfolios | Medium | panels; fu | fu | **Later, and a Q12 decision** |
| Conditioning variables for return and volatility forecasts | Future | the session-aligned panel and its age column, as a CSV a univariate tool can read beside its series | the future forecasting effort, whose engine is likely arima-garch (exogenous variables are on its own future list, `docs/cli.md:457`) | **Designed for, not built** (§4, EI-R15): the panel read must be able to write one series' regressors, lagged to t−1, as plain CSV |
| Treasury curve analysis | Already possible | `duk yc`, the stored curve | alpha-tango `fixed-income`; fit | **Later**; nothing new needed except, optionally, TIPS yields and breakevens (extended inventory) |

### Recommendation

Adopt the four, and bring four further analyses into this project: real-time vs
revised, macro betas, the recession probit and Sahm rule as usage examples and a
skill, and regime-conditional premia as a fu diagnostic. Everything else is later or
out of scope as the table says.

**Consequences.** The fu work is diagnostics, not a model (Q12). CMAs and optimization
get their inputs, not their arithmetic: that stays with portable.

**Unknown.** Whether the owner wants CMA arithmetic (building-block expected returns)
inside this project. The default here is no.

---

## Q2. A reasonably complete inventory

### Context

The seed list was recalled from memory. Every id below was checked on 2026-12-05 against
FRED (`fredgraph.csv`) and ALFRED (the series' vintage list), and each one's lead or lag
at NBER turning points was measured (CS, Measurements). The Conference Board's own
component lists could not be read from this session (its site is not reachable), so the
"CB" basis column is recalled and **UNVERIFIED**; the measurements are not.

**How the lead was measured.** NBER peaks and troughs come from FRED's `USREC` (12 peaks
and 12 troughs from 1948, MEASURED), not from memory. Each series is taken at its latest
vintage, converted to monthly means, smoothed over three months, and signed
(countercyclical series inverted). Its turn is the extreme within 30 months before to 18
after a peak, or 18 before to 24 after a trough; an extreme on the window's edge counts
as no turn. Negative is a lead, in months. Price and credit aggregates are measured on
their year-on-year change. **This is evidence for a classification, not a dating
method**: it uses revised data, and series that are growth rates or otherwise
stationary turn earlier at peaks than level series (CFNAIMA3, coincident by design,
"leads" peaks by 17 months). Q7 decides the method of record.

### The candidate inventory

Core is the proposed v1; extended is loaded later, through the add-series workflow.

| Panel | Id | Freq | First obs | ALFRED from | Vintages | Peaks: median turn | Troughs: median turn | Basis | Tier | Note |
|---|---|---|---|---|---|---|---|---|---|---|
| Leading | `AWHMAN` | M | 1939-01-01 | 1961-11-03 | 781 | -13 (n=12) | -1.5 (n=12) | CB LEI | core |  |
| Leading | `ICSA` | W | 1967-01-07 | 2009-05-28 | 909 | -18 (n=7) | -1 (n=7) | CB LEI (4-wk avg) | core | weekly; IC4WSA is its 4-week average |
| Leading | `ACOGNO` | M | 1992-02-01 | 2011-06-24 | 192 | +6 (n=1) | +0 (n=3) | CB LEI (consumer goods & materials: UNVERIFIED match) | core | history from 1992 (NAICS) |
| Leading | `NEWORDER` | M | 1992-02-01 | 1997-03-06 | 722 | -1.5 (n=2) | +1 (n=3) | CB LEI (nondefense capital goods ex aircraft) | core | history from 1992 |
| Leading | `PERMIT` | M | 1960-01-01 | 1999-08-17 | 627 | -20 (n=6) | -2 (n=8) | CB LEI | core |  |
| Leading | `T10YFF` | D | 1962-01-02 | 2014-01-27 | 3172 | -5.5 (n=8) | +13 (n=6) | CB LEI (10y less fed funds) | core | derive from DGS10 and the fed funds rate (ADR 0019) |
| Leading | `T10Y3M` | D | 1982-01-04 | 2014-01-27 | 3174 | -8 (n=4) | +9 (n=3) | literature (Estrella–Mishkin) | core | derive from DGS10, DGS3MO, already in fafnir |
| Leading | `T10Y2Y` | D | 1976-06-01 | 2014-01-27 | 3175 | -11 (n=6) | +10 (n=6) | literature | core | derive from DGS10, DGS2, already in fafnir |
| Leading | `UMCSENT` | M | 1952-11-01 | 1998-07-31 | 339 | -13 (n=5) | -4 (n=5) | substitute for CB consumer expectations | core | University of Michigan copyright: check terms |
| Leading | `NOCDFSA066MSFRBPHI` | M | 1968-05-01 | 2015-04-16 | 148 | -16 (n=5) | -4 (n=8) | substitute for ISM new orders | core | Philadelphia Fed survey |
| Leading | `NOCDINA066MNFRBNY` | M | 2001-07-01 | 2014-03-17 | 153 | -4 (n=2) | -3 (n=2) | substitute for ISM new orders | extended | NY Fed survey, from 2001 |
| Leading | `NFCI` | W | 1971-01-08 | 2011-05-25 | 807 | -11 (n=5) | -5 (n=6) | substitute for CB Leading Credit Index | core | weekly |
| Leading | `BAA10Y` | D | 1986-01-02 | 2014-01-27 | 3013 | -15 (n=4) | -1.5 (n=4) | substitute for CB LCI; credit spread | core | Moody's data: check terms |
| Leading | `BAMLH0A0HYM2` | D | 2023-12-05 | 2023-12-05 | 786 | — | — | credit spread | extended | FRED holds only 3 years (MEASURED) |
| Leading | `HOUST` | M | 1959-01-01 | 1960-07-21 | 792 | -20 (n=7) | -1 (n=9) | literature | extended |  |
| Leading | `M2REAL` | M | 1959-01-01 | 2014-01-16 | 350 | -7 (n=4) | -5.5 (n=6) | former CB LEI component (UNVERIFIED) | extended | measured on YoY |
| Leading | `USALOLITOAASTSAM` | M | 1955-01-01 | 2018-07-17 | 90 | -12 (n=8) | -2.5 (n=10) | OECD CLI | extended | the seed id `USALOLITONOSTSAM` ended 2024-01 |
| Coincident | `PAYEMS` | M | 1939-01-01 | 1955-05-06 | 862 | -1 (n=11) | +1.5 (n=10) | CB CEI | core |  |
| Coincident | `W875RX1` | M | 1959-01-01 | 2010-05-28 | 198 | +0 (n=5) | -0.5 (n=6) | CB CEI | core |  |
| Coincident | `CMRMTSPL` | M | 1967-01-01 | 2013-06-14 | 160 | +0 (n=7) | -1 (n=7) | CB CEI | core |  |
| Coincident | `INDPRO` | M | 1919-01-01 | 1927-01-26 | 1226 | +0 (n=9) | +0 (n=11) | CB CEI | core |  |
| Coincident | `GDPC1` | Q | 1947-01-01 | 1991-12-04 | 421 | +1 (n=3) | -1 (n=7) | NBER dating input | core | quarterly |
| Coincident | `CFNAIMA3` | M | 1967-05-01 | 2011-05-23 | 184 | -17 (n=8) | -2.5 (n=8) | Chicago Fed | core | a stationary index: see the method note |
| Coincident | `USPHCI` | M | 1979-01-01 | 2010-10-26 | 193 | +1 (n=2) | +1 (n=3) | Philadelphia Fed | core |  |
| Coincident | `RRSFS` | M | 1992-01-01 | 2001-06-15 | 497 | +8 (n=3) | -2 (n=3) | literature | extended |  |
| Coincident | `TCU` | M | 1967-01-01 | 1996-11-15 | 388 | -12 (n=6) | +0 (n=7) | literature | extended | leads at peaks, coincident at troughs |
| Coincident | `UNRATE` | M | 1948-01-01 | 1960-03-15 | 802 | -6 (n=10) | +3 (n=11) | NBER dating input | core | leads at peaks, lags at troughs |
| Coincident | `A261RX1Q020SBEA` | Q | 1947-01-01 | 2013-02-28 | 121 | +0 (n=3) | -1 (n=9) | NBER dating input (real GDI) | extended | quarterly |
| Coincident | `WEI` | W | 2008-01-05 | 2020-04-16 | 436 | +15 (n=1) | +1 (n=1) | weekly economic index | extended | weekly; too few turns to measure |
| Lagging | `UEMPMEAN` | M | 1948-01-01 | 1972-02-04 | 658 | -2.5 (n=10) | +9 (n=9) | CB LAG | core |  |
| Lagging | `ISRATIO` | M | 1992-01-01 | 1997-03-14 | 358 | +15 (n=3) | -5 (n=3) | CB LAG (manufacturing & trade I/S) | core | from 1992; few turns; inconclusive |
| Lagging | `ULCMFG` | Q | 1987-01-01 | 1997-03-11 | 236 | +3 (n=3) | +12 (n=4) | CB LAG (change in mfg unit labor cost) | core | quarterly; YoY |
| Lagging | `MPRIME` | M | 1949-01-01 | 1996-12-03 | 362 | -5 (n=10) | +3.5 (n=10) | CB LAG | core |  |
| Lagging | `BUSLOANS` | M | 1947-01-01 | 1996-12-13 | 1505 | -7 (n=11) | +5.5 (n=12) | CB LAG | core | YoY |
| Lagging | `TOTALSL` | M | 1943-01-01 | 1996-12-06 | 360 | -9.5 (n=10) | +7 (n=11) | CB LAG (as a ratio to `PI`) | core | ratio derived with `PI`; measured on YoY |
| Lagging | `CUSR0000SAS` | M | 1956-01-01 | 2011-04-15 | 198 | +5 (n=8) | +9 (n=6) | CB LAG (change in services CPI) | core | YoY |
| Lagging | `CPILFESL` | M | 1957-01-01 | 1996-12-12 | 378 | +7 (n=8) | +12.5 (n=6) | literature | extended | YoY |
| Lagging | `PCEPILFE` | M | 1959-01-01 | 2000-08-01 | 318 | -1.5 (n=6) | +3 (n=5) | literature | extended | YoY |
| Lagging | `ECIALLCIV` | Q | 2001-01-01 | 2013-07-31 | 56 | -10 (n=1) | +4.5 (n=2) | literature | extended | quarterly; from 2001 |
| Label | `USREC` | M | 1854-12-01 | 2014-09-18 | 122 | n/a | n/a | evaluation label | core | never a feature |
| Label | `USRECM` | M | 1854-12-01 | 2014-07-14 | 122 | n/a | n/a | evaluation label | core | never a feature |

Plus, outside the panels, the series that feed derived values: `PI` (for the credit
ratio) and a fed funds series (for T10YFF). NBER's announcement dates for peaks and
troughs are not on FRED; they are a small table from NBER's site (a host not reachable
from this session), and are needed as labels (guardrail 5).

**What the measurement shows.** The canonical leaders lead at peaks (permits and starts
about 20 months, claims 18, the Philadelphia Fed's new orders 16, Baa spread 15, hours,
sentiment and financial conditions 11 to 13, the term spreads 8 to 11 measured from
their inversion). The canonical coincident four turn within a month. The canonical
laggers lag at troughs (duration of unemployment 9, services inflation 9, credit 5 to 7,
prime rate 3.5) and several lead at peaks, which is the known asymmetry of laggers.
Three canonical components are weak on this measure: both new-orders series and the
inventory-to-sales ratio, each with history only from 1992 and three or fewer turns.
They stay core on the canonical basis, with the weakness recorded as evidence.

### Paid or proprietary components, and their public substitutes

| Component | Why not | Substitute |
|---|---|---|
| ISM manufacturing new orders | ISM licenses it; not on FRED (UNVERIFIED: the seed list says so) | Philadelphia Fed new orders (measured lead 16 at peaks); NY Fed new orders (extended) |
| The CB's LEI, CEI and LAG | Proprietary | Their public components, as above; no composite built (Q9) |
| The CB Leading Credit Index | Proprietary | NFCI (lead 11), BAA10Y (lead 15) |
| CB average consumer expectations | Proprietary | UMCSENT (lead 13); its terms need checking |
| S&P 500 | FRED's `SP500` holds ten years (MEASURED: from 2016-12-05) and has no ALFRED page | An index built from fafnir's prices and caps (derived; never revised, so availability is the close) |
| ICE BofA high-yield OAS | FRED holds three years (MEASURED: from 2023-12-05) | BAA10Y for history; HY OAS kept as extended, short |

### What fafnir already holds, or can derive

- The Treasury curve, from which T10Y3M and T10Y2Y are derived; T10YFF also needs a fed
  funds series (not held).
- Prices and caps, for an equity index proxy.
- Aggregate fundamentals, for valuation CMA inputs (later).
- Factor returns, for fu's diagnostics.

### Recommendation

Approve the core list (27 series, 3 of them derived; 2 labels; `PI` and fed funds as
inputs) as v1, and the extended list as the first additions through the add-series
workflow. Phase 1 turns the table into the machine-readable inventory that seeds the
registry.

**Consequences.** Two copyrighted series in core (UMCSENT, BAA10Y) need a licence
reading before the load (Q10). The equity index proxy is a derived series and needs its
own small ADR in Phase 1.

**Unknown.** The CB's current component list (to be read from its site); the terms of
UMCSENT and BAA10Y; NBER's announcement dates.

---

## Q3. How data is loaded

### Context

ADR 0027's path is `dismal` → `fafnir.sources.fred` → `core` → `mart`, without a landing
row (CS, fafnir item 7). dismal has the library calls for vintages, but no CLI mode for
them, and its `--raw` re-serialises the response (CS, dismal). FRED's API needs a key;
the host has one since M0a.

### Options

1. **Generalise ADR 0027** (the owner's hypothesis): dismal gains a full-vintage CLI
   mode; fafnir's FRED client calls it; the loader writes landing, then core.
2. **Call FRED from `fafnir.sources` directly.** One fewer dependency, but a second FRED
   client beside dismal, which ADR 0027 rejected.
3. **Scrape ALFRED's download pages** (what this survey did to measure). No key needed,
   but a website with no contract, capped at 12 vintages a request (MEASURED). Rejected.

### Recommendation: option 1

| Step | What |
|---|---|
| Source | `dismal fred vintages <ID> --format json` (name to be dismal's choice): every realtime period, `output_type=1`, `realtime_start=1776-07-04`, `realtime_end=9999-12-31`, paged at 100,000 rows. One series is one or a few requests. Values stay FRED's text |
| BLS and BEA | Through dismal, as FRED is, for the series FRED lacks (Q10); current values only, so their vintage is observed or by rule |
| Landing | A new landing table for economic payloads (not `landing.fmp_raw`, which is FMP's by name): one row per dismal response, JSONB, with its hash and the dismal version |
| Key and idempotency | A vintage is `(series_id, obs_date, realtime_start)`. Insert if absent; an identical re-pull inserts nothing; a value that differs under the same key is a DQ error, not an update |
| Backfill | Per series, its own transaction and watermark (the latest `realtime_start` stored); restartable by series; throttled under FRED's 120 requests a minute (DOCUMENTED in dismal; the live figure is UNVERIFIED) |
| Nightly | Per series, `realtime_start` from its watermark: only new vintages come back |
| Failure | One series' failure leaves the others (as `load_rates`); the step is upkeep (ADR 0027 §5) |
| Add, retire, reclassify | Q6 |
| Production loads | The operator's (ADR 0010) |

**Evidence.** The measured vintage counts (PAYEMS 862, ICSA 909, a daily spread 3,174)
fit in one paged request each. The Treasury loader's per-series isolation and dry run
have already run on the host (run 1904).

**Consequences.** dismal needs a new CLI mode, an output contract and a release before
fafnir can depend on it (EI-1 first). fafnir gets a second, generalised FRED loader; the
rates loader is left as it is (Q6).

**Unknown.** FRED's live behaviour for a full realtime range on a long daily series, and
any limit on vintage dates per request (no key in this session).

---

## Q4. Diagnostics and dorq

### Context

dorq has no notion of a point-series vintage; its revision checks are for statements
only, and DE-22 and DE-31, which would add per-bar vintages, are open in the efficacy
plan (CS, dorq). fu's generic layer has VIF, condition number, Breusch–Pagan,
Ljung–Box, ACF and influence, and lacks HAC, unit-root tests and predictive-regression
tests (CS, fu).

### (a) Data quality of the series: recommendation

fafnir's SQL check framework owns the gate, with these checks, each scoped to indicator
series (unlike the rate checks, CS item 5):

| Check | Fires when |
|---|---|
| `indicator_release_missed` | a release the calendar expected has no new vintage a set time after it |
| `indicator_stale` | no new observation within the series' expected cadence plus its lag |
| `indicator_out_of_range` | a value outside the registry's per-series bounds |
| `indicator_rebased` | the ratio of a vintage to the previous one is near-constant across the history (a new base year or unit) |
| `indicator_vintage_chain` | an availability date before the period's end, or vintages out of order |
| `indicator_revision_outlier` | a revision far outside the series' own revision history (robust scale), **excluding** vintages the calendar marks as annual or benchmark revisions (guardrail 7) |
| `indicator_metadata_drift` | title, units, frequency or seasonal adjustment at the source changed |
| `indicator_mirror_disagreement` | FRED and the agency differ for a series loaded from both (extended only) |
| `indicator_rejected` | a value the loader quarantined |

dorq runs in **shadow** on the latest vintage of each series, with profiles kept in
fafnir or `/etc/fafnir`: DQ108 bounds, DQ201 and DQ202 on the log or difference scale,
DQ305 for monthly and quarterly gaps. **No dorq change in v1.** A revision check on a
generic vintage input is a good dorq feature, but DE-22 and DE-31 are the efficacy
plan's, which this project must not touch (§4); propose it later through dorq's own
roadmap if the owner wants it.

### (b) Modelling diagnostics: recommendation

In fu, not dorq: they are not data errors.

- **Generic, in a new sibling of `fu.diagnostics.regression`** that keeps the
  imports-nothing-from-fu rule and its AST test: OLS with HAC (Newey–West) and Hodrick
  standard errors, ADF and KPSS, AR(1) with the Stambaugh bias correction,
  Campbell–Thompson out-of-sample R² with Clark–West, Diebold–Mariano, Granger,
  Harding–Pagan concordance, Benjamini–Hochberg and a Romano–Wolf step-down, Bai–Perron
  and CUSUM. HAC is already on fu's "Later" list (ADR 0007 decision 7).
- **Macro-specific, in `fu.diagnostics.macro`:** rolling macro betas with shrinkage;
  their cross-sectional coverage and dispersion; VIF and condition number among the
  indicators (reused); predictive regressions of factor returns on lagged indicators;
  regime-conditional premia; and **the real-time vs revised comparison**, the same
  regression run on as-of and on latest data.

**Consequences.** fu's leakage test gains the indicator panel in the same commit (fu
invariant 1). fu reads the panel through `duk`'s library, as it reads the rates. The
diagnostics run on demand, not nightly, in v1.

**Unknown.** dorq's calibration on monthly and quarterly series (shadow will measure it).

---

## Q5. Space

### Measured

Every vintage of three series was downloaded from ALFRED on 2026-12-05 and counted two
ways (CS, Measurements):

| Series | Frequency | Vintages | Observations now | Snapshot rows (every observation in every vintage) | Change-only rows (a new or revised value) | Rows per observation |
|---|---|---|---|---|---|---|
| PAYEMS | monthly, heavily revised | 862 | 1,055 | 528,176 | 13,697 | 13.0 |
| GDPC1 | quarterly, comprehensive revisions | 421 | 319 | 102,737 | 4,190 | 13.1 |
| ICSA | weekly | 909 (from 2009) | 3,126 | 2,423,312 | 7,811 | 2.5 |
| T10Y3M | daily, rarely revised | 3,174 (from 2014) | 11,233 | 30,569,579 | 11,236 | 1.0 |

Change-only rows are exactly ALFRED's realtime periods (`output_type=1`), the
representation Q8 recommends. **Snapshots are 40 to 2,700 times larger and are not
considered further**: one daily series, T10Y3M, would need 30.6 million rows.

### Estimate (labelled: an estimate until the pilot measures it)

| Item | Core (28 fetched series) | Core, extended and CMA inputs (about 60) | Basis |
|---|---|---|---|
| Vintage rows | about 0.3 million | about 1 million | 13 rows per monthly or quarterly observation (PAYEMS, an upper bound), 2.5 weekly, about 1 daily |
| Table and indexes | about 0.06 GB | about 0.2 to 0.25 GB | 171 bytes a row measured on fafnir's narrow facts (factor sizing), plus about 40 bytes for availability time, release and landing references |
| Landing, backfill | about 0.03 GB | about 0.1 GB | about 103 bytes of JSON per realtime period, JSONB and TOAST compression not counted |
| Landing, nightly | under 0.1 GB a year | under 0.2 GB a year | incremental pulls by `realtime_start` |
| Registry, calendar, classification, audit | under 0.01 GB | under 0.01 GB | thousands of rows |
| Each nightly dump | about +0.01 GB | about +0.03 GB | 12% of the database growth |
| 14 dumps | about +0.15 GB | about +0.4 GB | |
| Root disk | about 0.2 GB | the same | dismal's environment and its metadata cache (UNVERIFIED size) |
| Memory | under 0.2 GB per load | the same | one series' response at a time |

### Against the volumes, stacked on the factor platform

| Volume | Factor platform projection | This project | Recommendation |
|---|---|---|---|
| Data, 79 GB | about 42 to 47 GB | +0.1 to 0.5 GB | No change |
| Backup, 79 GB | about 60 to 65 GB; grow to about 120 GB within a year | +0.2 to 0.5 GB | No change beyond the factor platform's own recommendation |
| Root, 38 GB at 79% | +1 GB for fu; "clear space before M10" | +0.2 GB | No growth, but the root disk is the only pressure point: dismal's install and cache must not land there unbounded |

**The prior is confirmed in direction and refuted in size.** The observation tables are
tens to hundreds of MB, not low single-digit GB, provided vintages are stored as
realtime periods. Landing is small if nightly pulls are incremental; it becomes the
pressure point only if a loader re-pulls whole histories every night (100 series × 365
nights × about 100 kB is about 3.6 GB a year), which Q3 avoids.

**Unknown.** The host's current free space (no access from here); the real row cost in
the new shape; dismal's installed size. The pilot measures all three.

---

## Q6. Registry and lifecycle

### Context

The ADR 0027 amendment §3 puts series rows in migrations. EI-R7 wants series added and
retired at any time with no schema change. `core.economic_series` is also tied to the
rate checks and the rates loader, which would misfire on any non-rate row (CS items 5
and 6), and to `fn_risk_free`, which must not change (guardrail 10).

### Options for where the registry lives

| Option | For | Against |
|---|---|---|
| A. Generalise `core.economic_series` in place (a `series_kind`, relaxed checks, new columns; rate checks and loader scoped by kind) | One registry, one vintage table | Touches every object `fn_risk_free` depends on; the rate checks and loader must change; a regression risk on the one input fu's model already uses |
| **B. A new registry and vintage table beside it**, leaving 0050's objects untouched; the Treasury series appear in the indicator world only as inputs to derived spreads | The Treasury reads are unchanged by construction; a schema fit for vintages, releases and lifecycle | Two vintage tables; a later convergence is its own ADR |
| C. One new registry for both, Treasury moved into it behind compatibility views | Cleanest end state | The largest change to the risk-free path, for no present need |

### Options for who changes the registry

| Option | For | Against |
|---|---|---|
| An agent by PR only | Review | Needs something on the host to apply it |
| An agent on the host | Fast | ADR 0010 keeps mutations with the operator |
| The operator only | Safe | Every routine add waits on a person |
| **A reviewed file plus a sync command** | The desired state (the inventory) is a file under review; `fafnir indicators sync --dry-run` shows the change; the operator, or an agent on the host the owner authorises, applies it | Two places to look; the sync status shows drift |

### Recommendation

- **B**, recorded in an ADR that supersedes ADR 0027's amendment §3 for indicators and
  leaves it in force for the Treasury set.
- **Registry as data**: series, their lifecycle states and classifications are rows,
  written by `fafnir indicators add | retire | reclassify | sync`, never by a migration.
- **Desired state in the reviewed inventory file**, which also generates the catalogue
  (EI-R8's drift check compares the two in CI).
- **Retire**: an effective-dated state change; loading stops; history and past panel
  membership stay. **Purge**: an operator command with explicit confirmation and a
  logical dump first; never an agent's.
- **Audit**: an append-only event table (who, when, what, why, the PR), and no
  `UPDATE` of history.

**Consequences.** The rate checks and rates loader need no change. Term spreads are
derived from the Treasury tables at read time.

**Unknown.** Whether the owner wants an agent on the host allowed to run `sync`.

---

## Q7. Classification

### Recommendation

- **Both canonical and empirical**, each a record with its source (the CB, a paper, the
  measurement), method and evidence (median lead at peaks and troughs, n, the method
  version). The panel assignment is one of them, chosen by the owner when they disagree.
- **One panel at a time**, plus **"none"** for supporting series (CPI headline, `PI`,
  fed funds, breakevens) and **"label"** for evaluation-only series.
- **Reclassification** is a new effective-dated record, never an edit.
- **Reference cycle**: NBER monthly peaks and troughs (the business cycle, not a growth
  cycle), from `USREC` and NBER's announcement table.
- **Method of record** for empirical evidence: a stated turning-point rule on a stated
  basis (levels for level series, a named transform otherwise), because the measurement
  above shows that stationary series "lead" peaks by their nature.

**Unknown.** Whether the owner prefers a full Bry–Boschan dating for the method of record
(more work, more defensible).

---

## Q8. The vintage and availability standard

### Context

FRED dates a monthly observation on the first of its month: PAYEMS for November is dated
2026-11-01 and was first published 35 days after that date (MEASURED median; quarterly
GDPC1: 120 days after the quarter's first day; weekly ICSA: 5 days after the week's
Saturday). ADR 0027's rule ("the next weekday after `obs_date`") would put November's
payrolls on 2 November. ALFRED's vintage coverage starts late for many core series
(MEASURED: ICSA 2009, CFNAI 2011, CMRMTSPL 2013, M2REAL and the spreads 2014,
`W875RX1` 2010), and its **first vintage carries the whole back history as revised
by then**. `fn_risk_free` uses a rate only from the session after it was published
(`vintage_date < trade_date`).

### Options

| Topic | Options |
|---|---|
| Where ALFRED covers | Its realtime periods (recommended); or observed by fafnir only |
| Before ALFRED's coverage | (i) truncate the series' real-time history at its first vintage; (ii) date the first vintage's back history by a conservative per-series lag rule, flagged; (iii) the Philadelphia Fed's Real-Time Data Set for the variables it covers |
| Precision | a date only; or a date plus the release time in ET |
| The trading rule | next session (as `fn_risk_free`); or same session for a release before the open, opt-in |

### Recommendation

- **Store realtime periods**: `(series, obs_date, available_on)` with the value as
  published; `available_on` is ALFRED's `realtime_start` where it has one.
- **`vintage_source`**: `alfred` (FRED's realtime start), `observed` (fafnir saw it
  first), `calendar` (the release calendar), `lag_rule` (a conservative per-series lag,
  for the first vintage's back history and for BLS- and BEA-only series), and, if
  adopted later, `rtdsm`.
- **Before coverage: (ii) by default**, flagged `lag_rule`, with the read able to exclude
  it. It dates the timing correctly but the values are revised, so it is look-ahead in
  *values*, not in *time*; reads that matter (fu's real-time diagnostics) exclude it by
  default. **(iii) as a later milestone** for the handful of core series the Real-Time
  Data Set covers.
- **A date plus a release time** (`release_time_et`, from the registry or the calendar),
  so an `available_at` timestamp exists where the time is known.
- **Next session by default**, matching `fn_risk_free`: a value published on day d is
  usable for a session after d. Same-session use of a pre-open release is an explicit
  opt-in parameter, never a default.

**Consequences.** Before 2009 to 2014, the real-time reads of many core series rest on
lag rules. The owner should see that before relying on long real-time backtests.

**Unknown.** The FRED API's realtime fields on these series (no key here); the Real-Time
Data Set's current coverage and format.

---

## Q9. Panel design

### Recommendation

- **Long** storage and reads; **wide** as a read option (`duk`'s pivot), not a table.
- **Native frequency** and two aligned grids, **NYSE sessions** and **month-ends**, with
  the last value carried and an **`age_days`** column; never interpolated forward.
- **Transforms on read**, in one mart function: level, difference, percent change, log
  difference, year-on-year. **Each is computed within one vintage**: the year-on-year
  change as known at T uses both months as known at T, never a revised base month.
- **No z-scores, composites or diffusion indexes in v1.** Any later one uses expanding or
  rolling windows ending at T (guardrail 4) and is a versioned derived table with lineage
  (ADR 0001, ADR 0019).
- **A state view per panel** for the lineage block, as `mart.v_treasury_rate_state`.

**Unknown.** None material; this follows fafnir's precedents.

---

## Q10. Sources, precedence and licensing

### Recommendation

- **FRED/ALFRED first** for every series it carries, because only it has vintages.
- **BLS and BEA direct** only for a series FRED lacks, and as the source of a DQ
  cross-check (`indicator_mirror_disagreement`) for extended series; never as a
  competing value in a panel. Recorded as an ADR 0015-style rule.
- **Licensing**: a licence field per series. Copyrighted third-party series (Moody's,
  University of Michigan, ICE, S&P) are stored for the owner's own use and never served
  outside the owner's keys; their truncation on FRED is recorded (ICE three years, S&P
  ten, MEASURED).
- **No paid sources.**
- **US only** in v1, with a geography column so a later global extension is data.

**Unknown.** The exact terms of UMCSENT and BAA10Y on FRED (not readable from here).

---

## Q11. The `duk` surface

### Recommendation

- **`duk macro`**, a new group (no clash with `ti`): `series` (registry and catalogue),
  `panel leading|coincident|lagging`, `obs` (one series), `vintages`, `calendar`.
- **Vendor modes**: `duk -S fred|bls|bea macro …` runs dismal and stores nothing; the
  output states it is live vendor data.
- **Read mode**: library and bulk reads take a required `as_of` or `latest=True`, with no
  default, because they feed models. The CLI defaults to latest and prints
  "latest (revised)" on stderr and in the lineage block.
- **API and MCP**: the same reads in `SERVED_READS`; MCP `read` gets catalogue, panel,
  series and calendar tools; MCP `ops` gets registry status, ingestion and DQ for
  indicators; `test_profiles.py` updated.

**Unknown.** Whether the owner prefers another name (`econ`, `ei`).

---

## Q12. Scope at the edges

| Edge | Options | Recommendation |
|---|---|---|
| fu | diagnostics only; or also a macro factor model | **Diagnostics only.** fu's model is cross-sectional by ADR 0002, and a time-series macro model is a new model family |
| portable | roadmap and ADR only; or code | **ADR 0062 and a roadmap entry only.** Its roadmap does not ask for macro data today (CS, portable) |
| alpha-tango v1 | `economic-dashboard`, `recession-indicators`, `business-cycle-regime`, `indicator-evaluation`, `cma-inputs` | **The two the roadmap already lists**; `indicator-evaluation` waits on fu's diagnostics; `business-cycle-regime` and `cma-inputs` later |
| Legacy `duk`, `fred`, `bls`, `bea` | — | **Out of scope**; not reachable from this session, and dismal's ADR 0010 records the three vendor repositories as archived |
| fit | — | **Out of scope**; recorded as a later consumer (inflation-linked bonds need NSA CPI) |
| arima-garch | — | **No change in this project.** Recorded in the master roadmap as the forecasting effort's likely consumer, with the one design obligation in Q1 (a CSV read of lagged regressors). Its exogenous-variable support is its own roadmap's, and is forecasting (EI-R15) |
| dorq | — | **No change** (Q4) |

---

## Q13. Operations

### Recommendation

- **Nightly**, as an upkeep step after the rates step (the day's 08:30, 10:00 and 14:00
  ET releases are out by the 22:30 ET run). **Release-aware morning loads later**, only
  if a same-day use is approved under Q8.
- **Alerting** through the existing nightly report and the DQ queue; no new channel.
- **Operator actions**: `BLS_API_KEY` and `BEA_API_KEY` in `/etc/fafnir/fafnir.env`
  (the keyless BLS lane is exhausted on shared addresses, MEASURED); outbound
  `api.bls.gov` and `apps.bea.gov`; a dismal release installed and pinned.
- **A first tagged dismal release.** dismal has none, and releases by hand (CS,
  dismal), so fafnir cannot pin it today. The owner decides whether dismal keeps manual
  releases (then: a tag before fafnir's EI-3) or adopts release-on-merge.
- **Production backfills** run by the operator, through the restartable command, after a
  logical dump.
- **The ops skill**: extend `fafnir-dba` with an indicators reference, or a new
  `fafnir-indicators` skill, as `fafnir-factors` was done. Recommended: **a new skill**,
  because the add, retire and reclassify workflow is a runbook of its own.

---

## What each open question blocks

| Question | Blocks |
|---|---|
| Q1, Q12 | the scope of every repository roadmap |
| Q2 | the inventory file, the pilot set, the catalogue |
| Q3, Q13 (dismal release) | dismal's EI-1 and fafnir's loader |
| Q4 | fafnir's DQ milestone and fu's milestone |
| Q5 | P1 (operator readiness) |
| Q6, Q7, Q8 | the schema: no migration is drafted without them |
| Q9, Q11 | the mart, `duk`, API and MCP milestones |
| Q10 | the licence fields and which series may be loaded |

Until all are answered, nothing is planned (§7).
