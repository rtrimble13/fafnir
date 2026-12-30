# Operation Proving Ground: roadmap

- Status (2026-12-30): **approved by the owner 2026-12-30; PG-0 and PG-1 done the same
  day.** The pilot case (PG-2) is in progress, and the model portfolios (PG-3) can
  start. The tracking issue is
  [portable#150](https://github.com/rtrimble13/portable/issues/150).
  Work starts before the firm's return forecasts are approved. Everything is tested
  again when they are (PG-6).
- This is the one document that covers the whole project. The procedures it tests are
  the [SOPs in alpha-tango](https://github.com/rtrimble13/alpha-tango/blob/main/docs/sop/README.md),
  and their own project is `sops`.

| Repository | What it holds for this project |
|---|---|
| `rtrimble13/portable` (private) | The case studies, `docs/case-studies/`; the model portfolios, `docs/model-portfolios/`; most of the issues |
| `rtrimble13/alpha-tango` | The SOPs and skills under test, the specimen documents, the skill scorecard |
| `rtrimble13/beans`, `rtrimble13/ouch` | Fixes to the balance-sheet and tax tools that a case finds |
| `rtrimble13/fafnir` (this one) | This roadmap, and the project's entry in [projects.toml](projects.toml) |

## Contents

- [Mission](#mission)
- [What was decided](#what-was-decided)
- [Milestones](#milestones)
- [Dependencies](#dependencies)
- [Privacy rules](#privacy-rules)
- [Case studies](#case-studies)
- [Model portfolios](#model-portfolios)
- [Testing the skills](#testing-the-skills)
- [When something goes wrong](#when-something-goes-wrong)
- [Known limitations](#known-limitations)
- [Names](#names)
- [Definition of done](#definition-of-done)

## Mission

Run the SOPs from the first conversation to filled orders on five invented households,
then on the owner's own portfolio, and build four model portfolios as reference
benchmarks. The procedures and skills are corrected from what the work finds.

The project stops where monitoring would begin: after the trades are recorded, the
portfolio is checked against its policy, and the review dates are set.

## What was decided

By the owner, on 2026-12-30.

1. **Start before the return forecasts are approved.** Each plan is issued with its
   return marked as not tested, and retested later. The project stays open until then.
2. **portable is private.** The invented cases are kept there.
3. **The owner's own plan** is worked on the owner's computer, in a session with no
   repository attached, after a written CCO decision on AI use. Its onboarding keeps
   the document request, the books of record and the opening check. It leaves out the
   agreement, disclosures and identity checks, and records why.
4. **Approvals in the invented cases are simulated**, and marked so, on an invented
   calendar. The owner reads each case's plan and investment policy once.
5. **Invented client folders may be kept in a repository**, as a written exception to
   the [client-folder standard](https://github.com/rtrimble13/alpha-tango/blob/main/docs/sop/client-folder.md),
   with codes from C901.

## Milestones

| ID | Delivers | Closed when | Issues |
|---|---|---|---|
| PG-0 Set-up (done 2026-12-30) | Roadmap, tracking, privacy rules, case-study template | The project shows in a project update, and what follows from portable going private is settled | [portable#142](https://github.com/rtrimble13/portable/issues/142) |
| PG-1 Firm foundations (done 2026-12-30) | The firm's building blocks (asset classes, measuring funds, reference mix, limits); specimen disclosures and agreement; the written decision on AI use | The owner has approved the building blocks as COO. The later-day review was waived for this version, so that the pilot could start, and the waiver is in the firm's exception log | [alpha-tango#86](https://github.com/rtrimble13/alpha-tango/issues/86), [alpha-tango#87](https://github.com/rtrimble13/alpha-tango/issues/87) |
| PG-2 Pilot case | Case 1, from the first conversation to filled orders | Its figures match those the SOPs publish, or each difference is explained, and every fault found has an issue | [portable#143](https://github.com/rtrimble13/portable/issues/143) |
| PG-3 Model portfolios | Four mixes, their method, and built indexes | The owner has approved the weights, and each index rebuilds to the same figures | [portable#144](https://github.com/rtrimble13/portable/issues/144) |
| PG-4 Cases 2 to 5 | Four more complete client folders | Each passes a check by a session that did not write it, and the owner has read its plan and policy | [portable#145](https://github.com/rtrimble13/portable/issues/145), [#146](https://github.com/rtrimble13/portable/issues/146), [#147](https://github.com/rtrimble13/portable/issues/147), [#148](https://github.com/rtrimble13/portable/issues/148) |
| PG-5 The owner's plan | The owner's documents, up to the first trade plan | The owner has approved each document and placed any trades | [alpha-tango#88](https://github.com/rtrimble13/alpha-tango/issues/88), steps only |
| PG-6 Retest | Every plan, policy and model tested against approved return forecasts | Each is confirmed or reissued, with the change explained | [portable#149](https://github.com/rtrimble13/portable/issues/149) |
| PG-7 Close-out | The skill scorecard, revised SOPs in force, a last privacy search | The owner accepts the three outcomes | [alpha-tango#89](https://github.com/rtrimble13/alpha-tango/issues/89) |

**Order.** PG-0 and PG-1 start together. The pilot follows PG-1, so that the template
and the worst faults are settled once. PG-3 needs only PG-1 and runs beside the cases.
In PG-4, case 3 goes first, because PG-5 waits for it. PG-6 and PG-7 come last.

## Dependencies

- **Client onboarding in force**, for PG-2: met on 2026-12-30
  ([alpha-tango#85](https://github.com/rtrimble13/alpha-tango/pull/85)).
- **Approved return forecasts**, for PG-6 only. They need, in order, the forecast
  pilot ([#369](https://github.com/rtrimble13/fafnir/issues/369)), its audit
  ([#370](https://github.com/rtrimble13/fafnir/issues/370)), the full history
  ([#371](https://github.com/rtrimble13/fafnir/issues/371)), the first published model
  ([norn#38](https://github.com/rtrimble13/norn/issues/38)), then the owner's approval
  of the method and of the first set. None of these has a date.

## Privacy rules

No personal information about the owner is written in any repository, issue or pull
request.

1. **The owner's plan never shares a session with GitHub.** The session that reads the
   owner's files has no repository attached.
2. **GitHub shows only steps.** The issue for the owner's plan lists procedure steps as
   done or not done. It has no amounts, dates of life events, holdings, institutions or
   results.
3. **A fault found on the owner's data is reported on invented data.** It is reproduced
   on one of the cases first, and only that version becomes an issue.
4. **Every pull request in the project is searched** for names, institutions and account
   details before it opens. PG-7 repeats the search across the repositories, issues and
   pull requests. The list of words searched for is kept outside GitHub.

## Case studies

| Case | Household | What it tests |
|---|---|---|
| 1. Pilot | Two earners, 45 and 43, with two children: the SOPs' own example | The whole chain, against published figures |
| 2. Early career | Single, 29, renting, with student loans and a home purchase in four years | Whether to accept a small client; reserve; cover; high tolerance for risk but little capacity |
| 3. Near retirement | Couple, 61 and 58, with old workplace plans, a pension choice and a large holding with a low cost | Advice on moving accounts; tax-aware trades; losses and wash sales; municipal bonds |
| 4. Living on investments | Widowed, 74, taking required withdrawals | Twelve-month reserve; small capacity for loss; inflation protection; trusted contact |
| 5. Business owner | Couple, 52 and 50, with uneven income, most wealth in the business and a child with special needs | Goals that cannot all be met; decision-makers who disagree; referrals |

If four are enough, case 2 is dropped.

One session writes a sealed fact sheet and plays the client. Another plays the firm and
knows only what it asks for. Each case has two or three planted mistakes for the firm's
side to catch. Each is saved as a one-page summary and a client folder. `.port` files
are not committed, so the folder holds the entries and commands that rebuild the books.
Fills are simulated at a stated price.

## Model portfolios

Four mixes, with 20%, 40%, 60% and 80% in stocks, built only from the firm's building
blocks and not taken from any client's policy.

- **The 60% model is the firm's reference mix**, which the
  [asset allocation SOP](https://github.com/rtrimble13/alpha-tango/blob/main/docs/sop/asset-allocation-sop.md)
  sets.
- **Version 1** divides the other three in the same proportions, inside the firm's
  limits and rounded to 5 points.
- **Version 2** lets the optimizer divide them once forecasts are approved (PG-6). If
  the two differ, the reason is recorded.
- **Each is a total-return index** built with portable's `bmk` and labelled theoretical.
  A built file holds vendor closing prices, and the vendors' terms on publishing them
  are not confirmed. The files stay local. The repository gets the weights, the method
  and summary results.

## Testing the skills

A skill counts as thoroughly tested when all four are true:

1. it has run on at least two households;
2. it has refused something it should refuse;
3. one of its results has been checked by a separate calculation;
4. it was run by a session that did not build the case.

| Skill or tool | Main step | Tested hardest in |
|---|---|---|
| `client-onboarding` | Acceptance to opening check | Cases 2 and 5 |
| `beans-economic` | Economic balance sheet | Case 5 |
| `financial-plan`, with `ouch` for tax | Goals, results, cover, hand-over | Cases 4 and 5 |
| `investment-policy` | Policy, mixes, benchmark, book check | Cases 2 and 4 |
| `portfolio-optimization` | Trade plan, orders, fills | Case 3 |
| `capital-market-assumptions` | The firm's quarterly set of forecasts | PG-6 |
| `broker-import` | A custodian's files | PG-5 |

The last two are exceptions to the first rule: the firm has one set of forecasts for
everyone, and an invented client has no real custodian. `portfolio-analytics` and the
factor skills belong to monitoring and are left out.

## When something goes wrong

- **A fault that blocks a case** is fixed in this project, in the repository that owns
  the skill or tool.
- **An improvement that can wait** becomes an issue for the project that owns it.
- **A change to an SOP** follows the SOPs' own approval rules. Wording fixes are
  collected into one pull request per milestone. A change of policy goes to the owner as
  COO, then as CCO on a later day.
- **A finished case is redone** only if the change would alter its result. Each one
  names the SOP and skill versions it used.

## Known limitations

- **No plan can call a goal Secure before PG-6**, because the poor-start scenario needs
  approved forecasts.
- **Mixes differ from the asset allocation SOP's example before PG-6.** The example was
  divided by the optimizer on invented forecasts. Without approved forecasts, a mix is
  divided as the reference mix is.
- **One person holds every senior role**, so each of the owner's documents is reviewed on
  a later day than it was prepared.
- **Invented clients cannot test everything.** Real signatures, the sanctions search and
  a custodian's own forms stay untested.
- **This does not make the firm ready for a paying client.** That still needs the firm's
  own SEC disclosures, a privacy notice, an agreement a lawyer has read, a privacy SOP,
  and data licences that allow professional use.

## Names

| Name | Meaning |
|---|---|
| Operation Proving Ground | this project |
| `proving` | its key in [projects.toml](projects.toml); its label is `project:proving` |
| `PG-` | the prefix of its milestones, and of its issues' titles |
| C901 onward | the client codes of the invented households |

## Definition of done

- [ ] The owner's financial plan is in place, up to the first trade plan.
- [ ] Complete financial plans are in place for the invented clients.
- [ ] Four model portfolios are approved and built.
- [ ] Every skill in the chain has passed the test above, or its exception is recorded.
- [ ] PG-6 has confirmed or reissued every plan, policy and model.
- [ ] The revised SOPs are in force.
- [ ] The last privacy search found nothing.
