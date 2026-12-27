# TurningBull blog: roadmap

- Status (2026-12-27): **approved by the owner 2026-12-23; BLOG-1 done; BLOG-3, the
  January article, in progress.** Its draft waits for the owner's edit and choice of
  cover. The owner dropped the site fixes (BLOG-2).
  The project runs to a review in April 2027, where the owner decides whether it
  continues.
- This is the one document that covers the whole project. The working rules (voice,
  data, review, publishing) are in `rtrimble13/tb-drafts`.
- The evaluation behind it is the document "TurningBull blog: evaluation and plan"
  (2026-12-23), kept in the owner's Claude project.

| Repository | What it holds |
|---|---|
| `rtrimble13/tb-drafts` | Pitches, evidence, drafts, the voice guide and the blog's skills |
| `rtrimble13/TurningBull` | The published site (Jekyll on GitHub Pages) |
| `rtrimble13/TurningBull-assets` | The published images |

## Contents

- [Mission](#mission)
- [What was decided](#what-was-decided)
- [Milestones](#milestones)
- [First articles](#first-articles)
- [Open decisions](#open-decisions)
- [Known limitations](#known-limitations)

## Mission

Publish useful finance, economics and leadership articles in the owner's voice, on a
schedule that lasts, using the tools of these projects for the evidence. AI drafts;
the owner supplies the view, edits, and publishes.

## What was decided

By the owner, 2026-12-23:

| Decision | Choice |
|---|---|
| Go ahead | Yes, through the April 2027 review |
| Whose blog | The owner's personal blog. It does not mention or offer advisory services |
| Where drafts live | `rtrimble13/tb-drafts`. Finished work is then moved to the publication repository |

Taken from the plan the owner approved, and changeable at any time:

- one feature article a month, usually 2,000 to 3,000 words, never over a 20-minute read;
- an ad hoc article replaces the month's feature, it does not add one;
- the site stays on GitHub Pages;
- nothing is published, emailed or posted without the owner's say-so.

## Milestones

| ID | Milestone | Done when | Status |
|---|---|---|---|
| BLOG-1 | Foundation: the voice guide, templates, and the draft, review and publish skills | A 2025 post has been through the review skill and the owner has merged the foundation | done 2026-12-23 (tb-drafts#1) |
| BLOG-2 | Site fixes: article pictures on shared links, broken links, analytics, an email service behind the subscribe form | A shared link shows the article's picture, and a test subscriber receives an email | dropped by the owner, December 2026 |
| BLOG-3 | Pilot: the January 2027 article | It is live, the owner's hours are recorded, and the skills are revised from the owner's edits | in progress: the draft was delivered 2026-12-23 |
| BLOG-4 | Prove the cadence: the February and March articles | Three articles are out, on time | not started |
| BLOG-5 | April 2027 review: continue, change or stop; consider a mid-month short piece and a topic-scouting skill | The owner has decided | not started |

## First articles

Working titles; each needs the owner's approval as a pitch.

| Target | Working title | Built on |
|---|---|---|
| January 2027 | The First Report Is Always Wrong | fafnir's vintages of BLS payrolls |
| February 2027 | Order of Battle: what a household really owns and owes | beans' economic balance sheet, an invented household |
| March 2027 | Defense in Depth: matching bonds to future spending | fit, Treasury yields |
| April 2027 | Commander's Intent: the investment policy statement | alpha-tango's investment-policy skill, a sample portfolio |
| Once norn's CMAs are published | The Commander's Estimate: capital market assumptions | norn |

## Open decisions

- **Vendor data.** Confirm each vendor's display terms before an article shows its
  data. None of the first three articles needs vendor data, so this does not hold
  them up.
- **Email service and analytics.** Both need an account in the owner's name. They were
  part of BLOG-2, which the owner dropped, so neither is planned.

## Known limitations

- Stand-to reads GitHub without a token. If `tb-drafts` is private, the host sees
  nothing in it, and says so nowhere, because GitHub answers "not found". The cloud
  reports read it normally once it is attached.
