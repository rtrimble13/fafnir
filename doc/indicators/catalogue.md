<!-- Generated from inventory.toml by `fafnir indicators catalogue`. Do not edit by hand:
     change the inventory and regenerate. The docs gate runs `--check` and fails when this
     file and the inventory drift (ADR 0031). -->
# Economic indicator catalogue

- Status: **Approved at Gate B, 2026-12-06** (Operation Fafnir: Economic Indicators).
  Nothing here is loaded yet.
- Source of truth: [`inventory.toml`](inventory.toml), the desired state of the indicator
  registry ([ADR 0031](../adr/0031-indicator-registry-lifecycle-and-classification.md)).
- Vintages, availability and the next-session rule:
  [ADR 0032](../adr/0032-indicator-vintages-and-availability.md). Panels, transforms and
  composites: [ADR 0033](../adr/0033-indicator-panels-transforms-and-composites.md). Sources and
  licences: [ADR 0034](../adr/0034-indicator-sources-precedence-and-licensing.md).
- **Peaks / Troughs**: median turn in months at NBER turning points, negative a lead
  (Phase 0 measurement `tp-phase0`, on revised data; evidence for a classification, not a
  dating rule). **ALFRED from**: the first vintage ALFRED holds; before it, real-time history
  is dated by the series' lag rule and flagged `lag_rule`. Counts and dates MEASURED
  2026-12-05. **Sign** −1: countercyclical, inverted in its composite.
- Lag rules, bounds, units and FRED release ids are set in EI-1 and EI-3 and are not shown
  until then; a series without them cannot be synced active.

## Core panels (v1)

| Code | Title | Source | Freq | Panel | Sign | Composite | Peaks | Troughs | ALFRED from | Vintages | Licence | Canonical basis | Note |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `AWHMAN` | Average Weekly Hours of Production and Nonsupervisory Employees, Manufacturing | fred | M | leading | +1 | leading (sym_pct) | -13 (n=12) | -1.5 (n=12) | 1961-11-03 | 781 | public | CB LEI |  |
| `ICSA` | Initial Claims | fred | W | leading | −1 | leading (sym_pct) | -18 (n=7) | -1 (n=7) | 2009-05-28 | 909 | public | CB LEI (4-wk avg) | weekly; IC4WSA is its 4-week average |
| `ACOGNO` | Manufacturers' New Orders: Consumer Goods | fred | M | leading | +1 | leading (sym_pct) | +6 (n=1) | +0 (n=3) | 2011-06-24 | 192 | public | CB LEI (consumer goods & materials: UNVERIFIED match) | history from 1992 (NAICS) |
| `NEWORDER` | Manufacturers' New Orders: Nondefense Capital Goods Excluding Aircraft | fred | M | leading | +1 | leading (sym_pct) | -1.5 (n=2) | +1 (n=3) | 1997-03-06 | 722 | public | CB LEI (nondefense capital goods ex aircraft) | history from 1992 |
| `PERMIT` | New Privately-Owned Housing Units Authorized in Permit-Issuing Places: Total Units | fred | M | leading | +1 | leading (sym_pct) | -20 (n=6) | -2 (n=8) | 1999-08-17 | 627 | public | CB LEI |  |
| `T10YFF` | 10-year Treasury less the effective federal funds rate | derived: `DGS10 - DFF` | D | leading | +1 | leading (diff) | -5.5 (n=8) | +13 (n=6) | — | — | derived | CB LEI (10y less fed funds) | derive from DGS10 and the fed funds rate (ADR 0019) |
| `T10Y3M` | 10-year less 3-month Treasury constant maturity | derived: `DGS10 - DGS3MO` | D | leading | +1 |  | -8 (n=4) | +9 (n=3) | — | — | derived | literature (Estrella–Mishkin) | derive from DGS10, DGS3MO, already in fafnir |
| `T10Y2Y` | 10-year less 2-year Treasury constant maturity | derived: `DGS10 - DGS2` | D | leading | +1 |  | -11 (n=6) | +10 (n=6) | — | — | derived | literature | derive from DGS10, DGS2, already in fafnir |
| `UMCSENT` | University of Michigan: Consumer Sentiment | fred | M | leading | +1 | leading (sym_pct) | -13 (n=5) | -4 (n=5) | 1998-07-31 | 339 | third_party | substitute for CB consumer expectations | University of Michigan copyright: check terms; Read 2026-12-09, accepted by the owner: FRED marks it "Copyrighted: Citation Required"; its notes say "Copyright, 2016, Surveys of Consumers, University of Michigan. Reprinted with permission." and that the data is delayed by 1 month at the source's request. Cite as "Surveys of Consumers, University of Michigan, University of Michigan: Consumer Sentiment [UMCSENT], retrieved from FRED, Federal Reserve Bank of St. Louis" (https://fred.stlouisfed.org/series/UMCSENT). |
| `NOCDFSA066MSFRBPHI` | Current New Orders; Diffusion Index for Federal Reserve District 3: Philadelphia | fred | M | leading | +1 | leading (diff) | -16 (n=5) | -4 (n=8) | 2015-04-16 | 148 | third_party | substitute for ISM new orders | Philadelphia Fed survey; Read 2026-12-09, reclassified by the owner from public: FRED marks it "Copyrighted: Citation Required" with no terms in its notes, and a Reserve Bank is not a U.S. government agency. Cite the Federal Reserve Bank of Philadelphia, retrieved from FRED (https://fred.stlouisfed.org/series/NOCDFSA066MSFRBPHI). |
| `NFCI` | Chicago Fed National Financial Conditions Index | fred | W | leading | −1 | leading (diff) | -11 (n=5) | -5 (n=6) | 2011-05-25 | 807 | third_party | substitute for CB Leading Credit Index | weekly; Read 2026-12-09, reclassified by the owner from public: FRED marks it "Copyrighted: Citation Required" with no terms in its notes, and a Reserve Bank is not a U.S. government agency. Cite the Federal Reserve Bank of Chicago, retrieved from FRED (https://fred.stlouisfed.org/series/NFCI). |
| `PAYEMS` | All Employees, Total Nonfarm | fred | M | coincident | +1 | coincident (sym_pct) | -1 (n=11) | +1.5 (n=10) | 1955-05-06 | 862 | public | CB CEI |  |
| `W875RX1` | Real personal income excluding current transfer receipts | fred | M | coincident | +1 | coincident (sym_pct) | +0 (n=5) | -0.5 (n=6) | 2010-05-28 | 198 | public | CB CEI |  |
| `CMRMTSPL` | Real Manufacturing and Trade Industries Sales | fred | M | coincident | +1 | coincident (sym_pct) | +0 (n=7) | -1 (n=7) | 2013-06-14 | 160 | public | CB CEI |  |
| `INDPRO` | Industrial Production: Total Index | fred | M | coincident | +1 | coincident (sym_pct) | +0 (n=9) | +0 (n=11) | 1927-01-26 | 1226 | public | CB CEI |  |
| `GDPC1` | Real Gross Domestic Product | fred | Q | coincident | +1 |  | +1 (n=3) | -1 (n=7) | 1991-12-04 | 421 | public | NBER dating input | quarterly |
| `CFNAIMA3` | Chicago Fed National Activity Index: Three Month Moving Average | fred | M | coincident | +1 |  | -17 (n=8) | -2.5 (n=8) | 2011-05-23 | 184 | third_party | Chicago Fed | a stationary index: see the method note; Read 2026-12-09, reclassified by the owner from public: FRED marks it "Copyrighted: Citation Required" with no terms in its notes, and a Reserve Bank is not a U.S. government agency. Cite the Federal Reserve Bank of Chicago, retrieved from FRED (https://fred.stlouisfed.org/series/CFNAIMA3). |
| `USPHCI` | Coincident Economic Activity Index for the United States | fred | M | coincident | +1 |  | +1 (n=2) | +1 (n=3) | 2010-10-26 | 193 | third_party | Philadelphia Fed | Read 2026-12-09, reclassified by the owner from public: FRED marks it "Copyrighted: Citation Required" with no terms in its notes, and a Reserve Bank is not a U.S. government agency. Cite the Federal Reserve Bank of Philadelphia, retrieved from FRED (https://fred.stlouisfed.org/series/USPHCI). |
| `UNRATE` | Unemployment Rate | fred | M | coincident | −1 |  | -6 (n=10) | +3 (n=11) | 1960-03-15 | 802 | public | NBER dating input | leads at peaks, lags at troughs |
| `UEMPMEAN` | Average Weeks Unemployed | fred | M | lagging | −1 | lagging (sym_pct) | -2.5 (n=10) | +9 (n=9) | 1972-02-04 | 658 | public | CB LAG |  |
| `ISRATIO` | Total Business: Inventories to Sales Ratio | fred | M | lagging | +1 | lagging (diff) | +15 (n=3) | -5 (n=3) | 1997-03-14 | 358 | public | CB LAG (manufacturing & trade I/S) | from 1992; few turns; inconclusive |
| `ULCMFG` | Manufacturing Sector: Unit Labor Costs for All Workers | fred | Q | lagging | +1 |  | +3 (n=3) | +12 (n=4) | 1997-03-11 | 236 | public | CB LAG (change in mfg unit labor cost) | quarterly; YoY |
| `MPRIME` | Bank Prime Loan Rate | fred | M | lagging | +1 | lagging (diff) | -5 (n=10) | +3.5 (n=10) | 1996-12-03 | 362 | public | CB LAG |  |
| `BUSLOANS` | Commercial and Industrial Loans, All Commercial Banks | fred | M | lagging | +1 | lagging (sym_pct) | -7 (n=11) | +5.5 (n=12) | 1996-12-13 | 1505 | public | CB LAG | YoY |
| `CUSR0000SAS` | Consumer Price Index for All Urban Consumers: Services in U.S. City Average | fred | M | lagging | +1 | lagging (diff, yoy) | +5 (n=8) | +9 (n=6) | 2011-04-15 | 198 | public | CB LAG (change in services CPI) | YoY |
| `TOTALSL_PI` | Consumer credit outstanding to personal income | derived: `TOTALSL / PI` | M | lagging | +1 | lagging (diff) | — | — | — | — | derived | CB LAG (consumer credit to personal income) | computed within one vintage set (ADR 0033 sec. 3) |

## Core labels and inputs (v1)

| Code | Title | Source | Freq | Panel | Sign | Composite | Peaks | Troughs | ALFRED from | Vintages | Licence | Canonical basis | Note |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `USREC` | NBER based Recession Indicators for the United States from the Period following the Peak through the Trough | fred | M | label |  |  | — | — | 2014-09-18 | 122 | public | evaluation label | an evaluation label; never a feature. Panel reads exclude it unless asked for by name |
| `USRECM` | NBER based Recession Indicators for the United States from the Peak through the Trough | fred | M | label |  |  | — | — | 2014-07-14 | 122 | public | evaluation label | an evaluation label; never a feature. Panel reads exclude it unless asked for by name |
| `TOTALSL` | Total Consumer Credit Owned and Securitized | fred | M | none | +1 |  | -9.5 (n=10) | +7 (n=11) | 1996-12-06 | 360 | public | CB LAG (as a ratio to `PI`) | fetched as an input; the lagging panel carries its ratio to PI (TOTALSL_PI), as the Conference Board's lagging index does |
| `PI` | Personal Income | fred | M | none |  |  | — | — | — | — | public | input to a derived series | input only: TOTALSL_PI; lag rule and bounds measured 2026-12-11 (measure-lags) |
| `DFF` | Federal Funds Effective Rate | fred | D | none |  |  | — | — | — | — | public | input to a derived series | input only: T10YFF; lag rule and bounds measured 2026-12-11 (measure-lags) |
| `DFII5` | Market Yield on U.S. Treasury Securities at 5-Year Constant Maturity, Quoted on an Investment Basis, Inflation-Indexed | fred | D | none |  |  | — | — | — | — | public | input to norn's capital market assumptions | input only: the real yield curve behind norn's TIPS assumption (norn#95) |
| `DFII7` | Market Yield on U.S. Treasury Securities at 7-Year Constant Maturity, Quoted on an Investment Basis, Inflation-Indexed | fred | D | none |  |  | — | — | — | — | public | input to norn's capital market assumptions | input only: the real yield curve behind norn's TIPS assumption (norn#95) |
| `HQMCB7YR` | 7-Year High Quality Market (HQM) Corporate Bond Spot Rate | fred | M | none |  |  | — | — | — | — | public | input to norn's capital market assumptions | input only: the US Treasury's corporate yield curve, a monthly average, behind norn's US core bond assumption (norn#95) |
| `CPIAUCNS` | Consumer Price Index for All Urban Consumers: All Items in U.S. City Average | fred | M | none |  |  | — | — | 1949-03-24 | 934 | public | the index of TIPS principal (31 CFR 356, Appendix B) | input only: TIPS index ratios take each month as first published; BLS corrected Jan-Aug 2000 and May-Aug 2016 later, and never published October 2025 (#505) |
| `DFII10` | Market Yield on U.S. Treasury Securities at 10-Year Constant Maturity, Quoted on an Investment Basis, Inflation-Indexed | fred | D | none |  |  | — | — | — | — | public | input to the TIPS price estimates | input only: carries the Fed's TIPS curve to today (ADR 0046, #505) |
| `DFII20` | Market Yield on U.S. Treasury Securities at 20-Year Constant Maturity, Quoted on an Investment Basis, Inflation-Indexed | fred | D | none |  |  | — | — | — | — | public | input to the TIPS price estimates | input only: carries the Fed's TIPS curve to today (ADR 0046, #505) |
| `DFII30` | Market Yield on U.S. Treasury Securities at 30-Year Constant Maturity, Quoted on an Investment Basis, Inflation-Indexed | fred | D | none |  |  | — | — | — | — | public | input to the TIPS price estimates | input only: carries the Fed's TIPS curve to today (ADR 0046, #505) |

## Composites (v1)

| Code | Title | Derivation | Members | Base year | Minimum share of members |
|---|---|---|---|---|---|
| `EI_LEADING` | fafnir leading composite (Conference Board style; not the Conference Board's index) | `cb_style_v1` | `AWHMAN`, `ICSA`, `ACOGNO`, `NEWORDER`, `PERMIT`, `T10YFF`, `UMCSENT`, `NOCDFSA066MSFRBPHI`, `NFCI` | 2016 | 0.5 |
| `EI_COINCIDENT` | fafnir coincident composite (Conference Board style; not the Conference Board's index) | `cb_style_v1` | `PAYEMS`, `W875RX1`, `CMRMTSPL`, `INDPRO` | 2016 | 0.5 |
| `EI_LAGGING` | fafnir lagging composite (Conference Board style; not the Conference Board's index) | `cb_style_v1` | `UEMPMEAN`, `ISRATIO`, `MPRIME`, `BUSLOANS`, `CUSR0000SAS`, `TOTALSL_PI` | 2016 | 0.5 |

**Differences from the Conference Board's indexes** (ADR 0033 §5): no S&P 500 member until an
equity index proxy from fafnir's prices is approved; the Philadelphia Fed's new orders replace
ISM's, NFCI replaces the Leading Credit Index, and `UMCSENT` replaces consumer expectations; no
trend adjustment of the leading index; the quarterly unit labour cost member is left out of the
lagging composite. These are composites in the Conference Board's style, never its indexes.

## Extended (later, through the add-series workflow: EI-L3)

| Code | Title | Source | Freq | Panel | Sign | Composite | Peaks | Troughs | ALFRED from | Vintages | Licence | Canonical basis | Note |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `NOCDINA066MNFRBNY` | Current New Orders; Diffusion Index for New York | fred | M | leading | +1 |  | -4 (n=2) | -3 (n=2) | 2014-03-17 | 153 | third_party | substitute for ISM new orders | NY Fed survey, from 2001; Read 2026-12-09, reclassified by the owner from public: FRED marks it "Copyrighted: Citation Required" with no terms in its notes, and a Reserve Bank is not a U.S. government agency. Cite the Federal Reserve Bank of New York, retrieved from FRED (https://fred.stlouisfed.org/series/NOCDINA066MNFRBNY). |
| `BAMLH0A0HYM2` | ICE BofA US High Yield Index Option-Adjusted Spread | fred | D | leading | −1 |  | — | — | 2023-12-05 | 786 | third_party | credit spread | FRED holds only 3 years (MEASURED); Read 2026-12-09, accepted by the owner: FRED marks it "Copyrighted: Pre-Approval Required"; ICE's terms in its notes give the Top Level Data "for your internal use only" and forbid furnishing it to any third party without ICE's written approval (https://fred.stlouisfed.org/series/BAMLH0A0HYM2). FRED holds three years only (MEASURED). |
| `HOUST` | New Privately-Owned Housing Units Started: Total Units | fred | M | leading | +1 |  | -20 (n=7) | -1 (n=9) | 1960-07-21 | 792 | public | literature |  |
| `M2REAL` | Real M2 Money Stock | fred | M | leading | +1 |  | -7 (n=4) | -5.5 (n=6) | 2014-01-16 | 350 | public | former CB LEI component (UNVERIFIED) | measured on YoY |
| `USALOLITOAASTSAM` | Leading Indicators OECD: Leading Indicators: Composite Leading Indicator: Amplitude Adjusted for United States | fred | M | leading | +1 |  | -12 (n=8) | -2.5 (n=10) | 2018-07-17 | 90 | public | OECD CLI | the seed id `USALOLITONOSTSAM` ended 2024-01 |
| `RRSFS` | Advance Real Retail and Food Services Sales | fred | M | coincident | +1 |  | +8 (n=3) | -2 (n=3) | 2001-06-15 | 497 | public | literature |  |
| `TCU` | Capacity Utilization: Total Index | fred | M | coincident | +1 |  | -12 (n=6) | +0 (n=7) | 1996-11-15 | 388 | public | literature | leads at peaks, coincident at troughs |
| `A261RX1Q020SBEA` | Real gross domestic income | fred | Q | coincident | +1 |  | +0 (n=3) | -1 (n=9) | 2013-02-28 | 121 | public | NBER dating input (real GDI) | quarterly |
| `WEI` | Weekly Economic Index (Lewis-Mertens-Stock) | fred | W | coincident | +1 |  | +15 (n=1) | +1 (n=1) | 2020-04-16 | 436 | public | weekly economic index | weekly; too few turns to measure |
| `CPILFESL` | Consumer Price Index for All Urban Consumers: All Items Less Food and Energy in U.S. City Average | fred | M | lagging | +1 |  | +7 (n=8) | +12.5 (n=6) | 1996-12-12 | 378 | public | literature | YoY |
| `PCEPILFE` | Personal Consumption Expenditures Excluding Food and Energy (Chain-Type Price Index) | fred | M | lagging | +1 |  | -1.5 (n=6) | +3 (n=5) | 2000-08-01 | 318 | public | literature | YoY |
| `ECIALLCIV` | Employment Cost Index: Total compensation: All Civilian | fred | Q | lagging | +1 |  | -10 (n=1) | +4.5 (n=2) | 2013-07-31 | 56 | public | literature | quarterly; from 2001 |

## Counts

| | Series |
|---|---|
| Core panel series | 26 (4 derived by fafnir) |
| Core labels | 2 |
| Core inputs (panel `none`) | 10 |
| Fetched from FRED in v1 | 34 |
| Composites | 3 |
| Extended | 12 |
