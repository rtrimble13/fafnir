# EDGAR fixtures

Public SEC EDGAR files, recorded on 2026-12-03 for the classification tests
(ADR 0028). Nothing here is synthetic, and no test fetches anything.

- `form-1994-QTR1.idx`: the head of `full-index/1994/QTR1/form.idx` and a few of its
  lines (the 1994 column layout).
- `form-20240102.idx`: the head of `daily-index/2024/QTR1/form.20240102.idx` and a
  few of its lines (the daily layout: dates as `YYYYMMDD`, a wrapped header).
- `form-20261204.idx` and `company-20261204.idx` (recorded 2026-12-11): the heads of
  `daily-index/2026/QTR4/form.20261204.idx` and `company.20261204.idx` and the same
  ten lines of each (one listed twice, as EDGAR lists it). From 2026-12-07 EDGAR
  publishes the daily `company` index alone; the two list the same filings.
- `*.hdr`: the SGML header of a full submission (`data/<cik>/<accession>.txt`), up
  to its end tag. The 1994 headers (`ge`, `ibm`, `apple-1994`, `corning-1994`,
  `danaher-1994`) give the code alone (legacy layout); the rest bracket it.
  `tenx-2024-144` is a Form 144 whose header names the issuer and an individual.
  The `riot`, `mara`, `mstr`, `amzn`, `enron`, `corning` and `danaher` files are
  the oldest and newest 10-K of the seven companies in ADR 0028's table.
