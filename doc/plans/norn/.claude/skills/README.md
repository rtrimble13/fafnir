# norn's skills

Three skills will live here, beside the code and configuration they change
([ADR 0009](../../docs/adr/0009-agent-operability.md)). They are **written at
milestone VM-A12**, after the pilot, so that each is built on commands that exist and
refusals that have been seen. Until then this directory holds only this note.

| Skill | What it will do | Runbook it cites |
|---|---|---|
| `add-series` | Add a series: specification, implementation, tests (the leakage test and a value worked by hand), research runs, evaluation against its benchmark, an ADR and a pull request; when the owner wants it, a new model version | `docs/runbooks/add-series.md` |
| `retire-series` | Retire a series softly, keeping its definition, history and lineage; through a new model version when it is in production; a purge only as fafnir's operator command | `docs/runbooks/retire-series.md` |
| `promote-model` | Take a draft model version to production: the owner-approved backfill, the evaluation against benchmarks, `norn model publish --yes` (the owner), then the hand-off to fafnir's registry sync, load and promote (the operator) | `docs/runbooks/new-model-version.md`, `docs/runbooks/reproduce-run.md` |

Each skill states what an agent does without asking (code, tests, research runs,
drafts, dry runs) and what needs the owner (publishing a version, any full-history
load, a contract change, a purge). Steps on the warehouse host are handed to fafnir's
`fafnir-forecasts` skill, never repeated here. The analyst skills are alpha-tango's
`risk-and-forecasting` domain.

fu's `add-factor` and `retire-factor` skills are the models for the first two.
