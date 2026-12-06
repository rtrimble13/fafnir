# ADR 0001: norn is a standalone Python package, released on every merge

- Status: Proposed (accepted at G1)
- Date: 2026-12-06
- Decided at: G0, 2026-12-06 (memo Q1, engine option D′; Q10, names; Q12, phasing)
- Related: [ADR 0002](0002-engine-arch-with-arima-garch-cross-check.md) (the engine),
  [ADR 0006](0006-data-in-artifacts-out.md) (how norn reads and writes),
  [ADR 0009](0009-agent-operability.md) (the CLI); fu ADR 0001 (the pattern copied
  here); fafnir ADR 0022 and portable ADR 0049 (every version on main is a release);
  fafnir ADR 0031 (the forecast platform)
- RV-IDs: RV9, RV11, RV14, RV17

## Context

The forecasts project needs an engine that computes realized estimates, volatility
forecasts, security-return benchmarks, capital market assumptions (CMAs) and the
scores of all of them, from fafnir's data, reproducibly and point in time. The memo
(Q1) weighed four places for it:

- **arima-garch alone** (C++): it would need GJR, skew-t, degrees-of-freedom
  estimation, a mean term, determinism, exit codes and everything that is not a GARCH
  model rewritten in C++. Rejected.
- **A Python engine driving arima-garch as the GARCH engine**: about ten arima-garch
  changes on the critical path, a subprocess per series for about 1.6 M fits per
  model, and two implementations to keep in step.
- **Extending fu**: fu is a factor model with its own invariants and model hash. A
  forecasting engine inside it would break its scope and make every fu release a
  forecasting release. Rejected.
- **A new Python engine on fu's pattern, with `arch` for the GARCH family** (D′).

The owner chose D′ at G0 and named the engine `norn` (Q10). fu's pattern is proven
on the same host: a pure-Python package reading only through `duk`, writing only run
artifacts, operated by agents through a non-interactive CLI, and released on every
merge. The spike S1 measured `arch` at 20–57 ms per fit, which puts the Phase A
backfill in hours on the host's four cores (memo Q5), so nothing argues for native
code.

## Decision

1. **norn lives in its own repository, `rtrimble13/norn`**, private, created at
   VM-A1. Until then its founding documents are drafted in fafnir under
   `doc/plans/norn/` and moved, unchanged in substance, as VM-A1's first commit.
2. **norn is a pure-Python package**, Python 3.11 or later, depending on NumPy,
   pandas, SciPy, pyarrow, jsonschema and `arch`. `arch` is pinned to one exact
   version ([ADR 0002](0002-engine-arch-with-arima-garch-cross-check.md)); the other
   dependencies take lower bounds as fu's do. It is installed with pip from a
   `pyproject.toml`; the CLI is `norn`.
3. **No compiled code of norn's own.** A native kernel is added only where a measured
   run misses a budget and profiling shows the time is in norn's arithmetic. It would
   be a new ADR and would keep the Python implementation as its tested reference, as
   fu ADR 0001 point 3 says.
4. **Linux is the only operating environment.** CI runs on Linux.
5. **Every version that reaches `main` is a release**, exactly as fu:
   - the version is written once, `__version__` in `src/norn/__init__.py`;
   - a pull request that changes what ships (`src/` or `pyproject.toml`) raises it
     with `make bump BUMP=patch|minor|major`, which turns `CHANGELOG.md`'s
     `[Unreleased]` into the release's dated section;
   - `scripts/check_version.py`, copied from fu with the paths changed, is the CI
     `version` job: the version never goes down, a shipping change raises it, and a
     raised version has a non-empty dated changelog section;
   - merging to `main` tags `vX.Y.Z` and publishes a GitHub release; nobody tags by
     hand;
   - while the version is `0.y.z`, a change that alters computed values is at least a
     minor release, and also a new model version
     ([ADR 0008](0008-versions-registry-and-lifecycle.md));
   - a change to the pinned `arch` version is at least a minor release.
6. **Development is ADR-driven.** Decisions are in `docs/adr/`, in fu's format, with
   the header lines Status, Date, Decided at, Related and RV-IDs (the requirements of
   the [master roadmap](../../../operation-fafnir-forecasts-master-roadmap.md)).
   Progress is in [`ROADMAP.md`](../../ROADMAP.md), whose milestone IDs (VM-A*, VM-B*,
   VM-C*) are the master's.
7. **Build and install are scripted.** `scripts/bootstrap.sh` creates `.venv` and
   installs norn editable with the dev tools; `scripts/install.sh` installs a release
   into `/opt/norn` and links `norn` into `/usr/local/bin`; `make check` runs
   everything CI runs (lint, types, tests, the arima-garch cross-check, the version
   gate).
8. **The repository is purely additive to the platform (RV17).** norn changes no
   other repository's code. What it needs from fafnir is added to fafnir, by issue,
   under fafnir's own ADRs (0031–0038).

## Consequences

- norn is released, installed on the host and pinned independently of fafnir and fu.
  The host install, with `arch` at its pin, is operator item VP1.
- fu is untouched. norn reads what fu already serves, through `duk`
  ([ADR 0006](0006-data-in-artifacts-out.md)).
- The planning drafts in fafnir become stale the moment VM-A1 moves them. VM-A1
  replaces each draft in fafnir with a one-line pointer to the repository, so there
  is one copy.
- One third-party numerical dependency, pinned, sits on the critical path. The
  two-layer cross-check against arima-garch
  ([ADR 0002](0002-engine-arch-with-arima-garch-cross-check.md)) is what keeps an
  `arch` upgrade from moving numbers unseen.
- The release tooling is copied, not shared. A fix to fu's version gate is copied to
  norn by hand; the two are small and stable.

## Alternatives considered

- **arima-garch as the engine (options A and B of Q1).** Rejected at G0: the gap in
  features and determinism is large, and the oracle is the more complete tool.
- **A module inside fu (option C).** Rejected: different scope, different model hash,
  different consumers, and fu's M9 must not be disturbed (RV14).
- **A module inside fafnir.** fafnir is the warehouse and its loaders. An engine there
  would read its own tables directly, which fafnir ADR 0009's read seam forbids, and
  would put model code into every fafnir release.
- **A shared release library for fu and norn.** Two consumers of about 160 lines do
  not justify a third repository.
