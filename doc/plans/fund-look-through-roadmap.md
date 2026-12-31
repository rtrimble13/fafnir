# Fund look-through: roadmap

- Status (2026-12-31): **approved by the owner 2026-12-31 (G0); LT-0 done the same
  day.** LT-1 ([#547](https://github.com/rtrimble13/fafnir/issues/547)) is next. It
  waits for VM-B4's first pull request
  ([#544](https://github.com/rtrimble13/fafnir/pull/544)), the storage of fund holdings,
  and the owner's review of its one-quarter trial. VM-B4 belongs to the [forecast
  roadmap](forecast-platform-roadmap.md#vm-b4--sec-n-port-holdings). The tracking issue
  is [#549](https://github.com/rtrimble13/fafnir/issues/549).
- This is the one document that covers the whole project.

| Repository | What it holds for this project |
|---|---|
| `rtrimble13/fafnir` (this one) | This roadmap; fund holdings, the issuer map, and the `duk` reads that serve them |
| `rtrimble13/portable` (private) | The look-through itself, and the risk and performance reports that use it |
| `rtrimble13/alpha-tango` | The report skills that present it |

## Contents

- [Mission](#mission)
- [Where it starts from](#where-it-starts-from)
- [What was decided](#what-was-decided)
- [Requirements](#requirements)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Gates](#gates)
- [Operator actions](#operator-actions)
- [Known limitations](#known-limitations)
- [Names](#names)
- [Definition of done](#definition-of-done)

## Mission

Show the owner how much of the portfolio depends on each company, adding the stocks
held directly to what the funds hold. Then use the same holdings in portable's other
risk and performance reports.

At the end:

- **fafnir** serves what a fund held, as of a date, with each holding tied to its
  issuer where the evidence allows.
- **portable** looks through every fund it can without a file written by hand, and
  reports exposure by issuer: held directly, held through each fund, and in total.
- **alpha-tango**'s risk and performance reports show it.

**Out of scope:**

- a fund's factor exposures and forecast risk stored in fafnir, which are VM-B5 of the
  forecasts project;
- daily fund holdings, which need a paid source or a daily capture;
- trading on the result: `po` does not read it, and a limit on one issuer across funds
  would be a later decision;
- beneficial ownership, and supply-chain or other economic links between companies.

## Where it starts from

- **portable already looks through a fund, from a file the owner writes.**
  `risky exposure`, `risky factors` and `risky factor-risk` take `--look-through FILE`
  (portable's ADR 0069 and ADR 0073). That ADR says fafnir's holdings will fill the
  same structure when they are served.
- **It does not add up by issuer.** `risky exposure` reads a fund's sectors,
  industries and countries, and not its securities. The largest-holdings list counts a
  fund as one holding.
- **The basic grouping by issuer comes with VM-B4.** Each position keeps the filing's
  own fields and gets an issuer: the SEC company number (CIK) of its security, else one
  found through its legal entity identifier (LEI), else through its CUSIP's first six
  characters, with a record of which was used. Share classes already share a number in
  fafnir: GOOG and GOOGL are both 0001652044 (read 2026-12-31). VM-B4 does not link
  subsidiaries to parents, foreign shares to their US-listed receipts (ADRs), or
  derivatives on one company.
- **An LEI alone is not enough.** In the filings read so far, some large companies have
  none, Chevron among them. No company bond in a real filing has been checked yet;
  VM-B4's trial on AGG will measure how many of them get an issuer.
- **The source is SEC Form N-PORT**: every position of a fund, for each fiscal quarter,
  public about 60 days after the quarter ends. A 2024 rule to publish monthly has been
  delayed to November 2027, and in February 2026 the SEC [proposed to stay
  quarterly](https://www.klgates.com/thought-leadership/Fast-Track-to-Fine-Tuned-How-the-SECs-New-Form-N-PORT-Proposed-Amendments-Refine-the-Rules-for-Fund-Reporting-3-2-2026).
  No final rule was found on 2026-12-31, so this plan assumes quarterly.

## What was decided

By the owner, on 2026-12-31, by merging this roadmap as recommended
([#543](https://github.com/rtrimble13/fafnir/pull/543)).

1. **What counts as one issuer.** *The parent company.* Share classes are
   added together, and a subsidiary that issues bonds is added to its listed parent
   where a named source gives the link. The first issuer report (LT-3) groups by the
   issuer as filed, and LT-4 adds the parents. The report lists the entities under each
   parent, so the link can be checked. The alternative, each legal entity apart, was
   simpler but understates exposure to a bank or an insurer that borrows through
   subsidiaries.
2. **Stocks and bonds of one issuer.** *One line, two columns, and a total.* A company's
   shares and its bonds do not carry the same risk, so they are added but always shown
   apart.
3. **Weights between filings.** *The weights as filed, with their date printed.* LT-2
   measures how far weights move from one filing to the next. If that is material, a
   later milestone carries each holding forward by its own price.
4. **How far performance goes.** *Contribution by issuer and attribution by
   sector, both marked as estimates, after the risk reports.* The exact holdings are
   known on four days a year. The method gets its own decision record, which the owner
   reviews before it is built (G2).
5. **Which funds.** *The 16 being loaded first, then any other fund the owner names.*
   They are VTI, EFA, EEM, IEI, AGG, BIL, TIP, MUB, SPY, QQQ, DIA, IJH, IWM, VEA, VWO
   and BND. A fund outside the list is reported as unknown.

## Requirements

| ID | Requirement |
|---|---|
| LT-R1 | Nothing is lost: direct, through funds, and unknown sum to the net market value, checked on every run |
| LT-R2 | What cannot be matched is named with its share. It is never dropped, spread over the rest, or counted as zero |
| LT-R3 | Every report prints, for each fund, the date of its holdings, when they became public, their source, and the share matched to an issuer |
| LT-R4 | Point in time: a report as of a date uses only what was public on that date |
| LT-R5 | An issuer link states its evidence (company number, legal entity identifier, CUSIP issuer number, parent source). A name alone never makes a link |
| LT-R6 | Government issuers (the Treasury, the mortgage agencies) are shown in a group of their own, so that they do not crowd out companies in a concentration figure |
| LT-R7 | A fund's short positions, derivatives and lending collateral are handled explicitly. Its reported weights may sum to more than 1, which portable's file format refuses today |
| LT-R8 | The owner's own file still works, and wins over fafnir for a fund it names |
| LT-R9 | portable's rules hold: `Decimal` throughout, fafnir reached only through `duk`, and the same inputs give the same bytes |
| LT-R10 | A performance figure that rests on filed weights is labelled an estimate and supplemental |
| LT-R11 | No holding, amount or fund of the owner's own portfolio appears in a repository, issue or pull request. Tests and examples use invented portfolios |

## Milestones

| ID | Delivers | Repository | Depends on | Closed when |
|---|---|---|---|---|
| LT-0 Set-up (done 2026-12-31) | The decisions above recorded; the project in the registry; issues and GitHub milestones filed; an entry in portable's roadmap | fafnir, portable | G0 | The project shows in a project update |
| *VM-B4* | *Fund holdings stored and dated. Tracked by the forecasts project, and listed here only as a dependency* | *fafnir* | | *The forecast roadmap says so* |
| LT-1 Serve holdings ([#547](https://github.com/rtrimble13/fafnir/issues/547)) | A `duk` read that gives named funds' holdings as of a date: each position's identifiers, issuer and how it is known, share of the fund, sign, type, and the filing it came from. Over a database connection and the HTTP API | fafnir | VM-B4's first pull request and its trial | It returns a fund's filing position for position, and a date before the filing was public returns the one before it |
| LT-2 Automatic look-through ([portable#170](https://github.com/rtrimble13/portable/issues/170)) | `risky exposure`, `risky factors` and `risky factor-risk` read fund holdings from fafnir with no file. A measure of how far weights move between filings, once two quarters are loaded | portable | LT-1 | The same holdings give the same figures from fafnir and from a file. A book holding a whole-market fund runs in under a minute |
| LT-3 Exposure by issuer ([portable#171](https://github.com/rtrimble13/portable/issues/171)) | A report of the largest issuers: held directly, through each fund, and in total, in stocks and in bonds, with concentration measures before and after look-through. An option counts at its delta | portable | LT-2 | An invented portfolio matches a separate calculation from the filings, and G1 passes |
| LT-4 Parents and other links ([#548](https://github.com/rtrimble13/fafnir/issues/548)) | Subsidiaries tied to their parents, foreign shares to their ADRs, and derivatives on one company to that company, each with its evidence. Its own ADR, which chooses the parent source. The issuer report groups by parent | fafnir, portable | LT-1; LT-3 for the report | The share of each fund's weight that is linked is measured before and after. A hand-checked sample of links has no wrong one |
| LT-5 Issuer stress ([portable#172](https://github.com/rtrimble13/portable/issues/172)) | `risky stress` can shock one issuer, and applies it to the stock held directly and to each fund's share of it | portable | LT-3 | The loss equals the issuer's exposure times the shock, for stocks, with bonds shocked apart |
| LT-6 Performance ([portable#173](https://github.com/rtrimble13/portable/issues/173)) | `pert contribution` by issuer, and `pert attribution` with funds split by sector on both sides, the portfolio's and the benchmark's. Its own ADR | portable | LT-3, G2; VM-B4's full history | The parts still sum to the return, and the share that is estimated is printed |
| LT-7 Reports ([alpha-tango#110](https://github.com/rtrimble13/alpha-tango/issues/110)) | The risk and performance report skills show issuer exposure, holdings dates and coverage | alpha-tango | LT-3; LT-6 for performance | Each report runs on an invented portfolio and a second session has checked it |
| LT-8 Close-out ([#549](https://github.com/rtrimble13/fafnir/issues/549)) | Documentation in each repository, status lines, the definition of done | all | all | The owner accepts the outcome |

**Order.** LT-1, LT-2 and LT-3 run one after the other. **LT-3 is the result the owner
asked for.** LT-4 and LT-5 improve it and can run side by side. LT-6 waits for the
history, and LT-7 can take the risk part before the performance part.

## Dependencies

- **VM-B4** (forecasts). It loads one quarter first, and the owner reviews how much of
  each fund was matched before the rest loads. LT-1 to LT-5 need only recent quarters.
  LT-6 needs the history, which starts in late 2019. VM-B4's issue and pull requests
  carry `project:forecasts`; there is no LT issue for the same work.
- **VM-B5** (forecasts) stores a fund's factor exposures and refuses a fund with less
  than 95% covered. This project does not wait for it. portable computes from the
  holdings themselves, and names what is missing instead of refusing the fund.
- **portable's open releases.** 0.51.0 (`risky` charts) is an open pull request that
  touches the same commands. LT-2 starts after it merges.
- **alpha-tango's risk and attribution reports** are also open pull requests. LT-7
  extends them.

## Gates

| Gate | Passed when | State |
|---|---|---|
| G0 | The owner approves this roadmap and its five decisions | passed 2026-12-31 (#543) |
| G1 | The owner runs the issuer report on the real portfolio, on the owner's computer, and accepts it (LT-3) | open |
| G2 | The owner accepts the performance method before it is built (LT-6's ADR) | open |

## Operator actions

- VM-B4's trial, load and nightly step, under the forecasts project.
- On the fafnir host: deploy LT-1 and LT-4, apply any migration, and load the parent
  source. Each is an `owner:operator` issue.
- Update portable where the reports are run, after LT-2.
- Name any fund to add to the 16. This is done on the host, not in an issue, because
  the repository is public (LT-R11).

## Known limitations

- **Holdings are out of date.** They are of a fiscal quarter's end and become public
  about 60 days later, so the newest available can be up to about five months old. A
  fund that trades heavily is less accurate than an index fund.
- **Some funds do not file.** Commodity pools such as DBC and physical gold trusts such
  as GLD stay unknown to an issuer report, which is right for them: they hold no
  company.
- **Some funds may have splits and no holdings.** Since 2026-12-31 the operator can load a
  fund's published splits by asset class, region, country and sector by hand, and `duk fund
  mix` serves them ([ADR 0047](../adr/0047-funds-loaded-by-hand.md)). They can stand in for
  missing holdings in the sector and country reports of LT-2 and in LT-6's attribution.
  They say nothing of issuers, so such a fund stays unknown in LT-3. The order is the
  owner's file, then filed holdings, then a split.
- **Parents are only as good as their source.** The free candidate so far, the [GLEIF's
  file](https://www.gleif.org/en/lei-data/access-and-use-lei-data/level-2-data-who-owns-whom),
  covers parents that have a legal entity identifier. LT-4 measures the gap.
- **One level deep.** A fund held inside a fund, usually a money market fund, is named
  and not opened.
- **An index future held by a fund** is exposure to many companies. It is reported as a
  derivative and not spread over them.
- **Before late 2019 there are no filings**, so nothing is looked through.

## Names

| Name | Meaning |
|---|---|
| Fund look-through | this project |
| `lookthrough` | its key in [projects.toml](projects.toml); its label is `project:lookthrough` |
| `LT-` | the prefix of its milestones, and of its issues' titles |
| issuer | the company or government behind a security; at parent level from LT-4 (decision 1) |
| direct | held in the portfolio itself, not through a fund |
| coverage | the share of a fund's net assets tied to an issuer |

## Definition of done

- [ ] LT-0 to LT-8 closed, and G0 to G2 passed.
- [ ] One command gives the portfolio's exposure by issuer with no file written by hand.
- [ ] Every report prints holdings dates and coverage.
- [ ] An invented portfolio's issuer exposure matches a separate calculation from the
      filings.
- [ ] The risk and performance reports use it, and the owner accepts them.
- [ ] No holding of the owner's appears in any repository, issue or pull request.
