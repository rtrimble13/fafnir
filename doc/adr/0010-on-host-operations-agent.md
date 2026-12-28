# ADR 0010: An on-host operations agent — a fourth read tier, and mutations stay on the CLI

- Status: Accepted
- Date: 2026-09-03
- Depends on: [ADR 0008](0008-remote-duk-access-and-mcp.md) (per-agent roles),
  [ADR 0009](0009-mart-is-the-read-seam.md) (`mart` is the read seam)
- Implemented by: `sql/migrations/0021_ops_reader_role.up.sql`, `src/fafnir_mcp/`,
  `.claude/skills/fafnir-dba/`
- Related: [plan: database-operations agent](../plans/db-operations-agent.md),
  [doc/agent.md](../agent.md)

## Context

ADR 0008 designs an MCP server for a **laptop**: a stdio child of an AI client,
tunnelled to the warehouse, authenticating as a per-person agent role that is a
member of `fafnir_app`. ADR 0009 then makes `mart` the whole of what such a role
can see, and draws one line explicitly — `mart.v_security_dq_open` shows open flags
only, `record_key` in, `detail` out, because `adjustment_failed` writes a raw Python
exception string into `detail`.

That surface is exactly right for the job it was designed for: reading market data,
and being able to ask whether a series is trustworthy before reasoning over it.

A second job has since been asked for, and it is a different job: an agent running
**on the warehouse host**, beside the data, that triages the data-quality queue,
assists with the nightly automations, and explains what the warehouse holds. The
first of those cannot be done on the ADR 0008 surface at all:

| What triage needs | Reachable by `fafnir_app`? |
|---|---|
| `ops.data_quality_flag.detail` — the measured move, the prior close, the lost high/low | **No** — deliberately excluded from the mart view |
| resolved flags, `resolved_by`, `resolution_note` — what was decided before | **No** — the open-only filter is what keeps them off the seam |
| `ops.ingestion_run` — which load wrote the flag, and whether it failed | **No** — `ops` is granted to `fafnir_ingest` alone |
| `landing.fmp_raw.payload` — what the vendor actually sent | **No** — `landing` is unreachable by every read role |
| changing anything | **No** — and correctly so |

So the question this ADR settles is not "how do we build the ADR 0008 server" — that
is unchanged and still wanted. It is: **what identity does an on-host operations
agent hold, and what can it do if every tool argument goes wrong at once?**

### What being on the host changes, and what it does not

ADR 0008 §"Alternatives" rejects *"MCP as an HTTP/SSE service on the warehouse
host"* — because it needs a port, a certificate, and an authorization system of its
own, next to the Postgres roles that already work. Every one of those objections is
about the **service**, not the **host**. A stdio child process of a local `claude`
listens on nothing, terminates no TLS, and authorizes nothing itself. That rejection
does not bind this decision, and the reasoning behind it — *the Postgres role is the
authorization system* — is what this ADR applies.

What genuinely changes is the blast radius. On a laptop the worst outcome of a
confused agent is a slow query. On the host it is a data-quality queue quietly
closed, or a security merged into another. That asymmetry is what the three tiers
below are arranged around.

## Decision

**Three tiers. The third is not a database role.**

### 1. Read — `fafnir_app`, unchanged

The ADR 0008 surface, built as ADR 0008 specifies: parameterized tools over `mart`
and `ref`, no free-form SQL, every result row-capped. A per-agent login role that is
a member of `fafnir_app`. This tier is not host-specific and works over the §11
tunnel from a laptop exactly as written.

### 2. Ops read — `fafnir_ops`, a new functional role

Migration `0021` adds a fourth functional role holding `SELECT` on `core`, `mart`,
`ref`, `ops`, `landing` and `meta`, and nothing else: no write privilege of any
shape, no `CREATE` on any schema, no sequence access. It is `NOLOGIN` — a group that
holds grants, with per-agent login roles as members, which is ADR 0008's identity
model applied one tier up. `meta` is included because *"is this host running the
schema the repo expects?"* is an operations question and `meta.schema_migration` is
its answer.

**It is a role, not `mart` views, and that is the load-bearing part.** ADR 0009's
second rule is that adding a `mart` view is a grant to *every* mart reader — every
person, every laptop, every agent. Serving this agent's need for `detail` by
relaxing `mart.v_security_dq_open` would therefore hand raw exception strings and
human-written resolution notes to the entire read seam, silently, in a one-line
diff that looks like a convenience. A separate role opens a separate door.
`test_ops_tier_did_not_widen_the_app_tier` compares the two roles directly so that
mistake fails a test rather than passing review.

`GRANT fafnir_read TO fafnir_ops` is deliberately **not** how the `core`/`mart`/`ref`
half is inherited. Granting a role to a role needs `ADMIN OPTION` on the grantee,
which the migrator holds only when it created that role itself — on a least-privilege
install where a superuser pre-created the roles (install §3.5) it does not, so the
statement would fail on precisely the deployments this project targets. Granting the
object privileges directly needs only ownership, which the migrator always has.

### 3. Free-form SQL is permitted in tier 2, and forbidden in tier 1

ADR 0008 states: **no free-form SQL tool** — *"it is the one addition that would turn
a prompt injection into an arbitrary query, and it buys an agent nothing that a named
tool cannot."* Both halves are true of tier 1. Neither survives contact with tier 2:

- **"buys nothing a named tool cannot."** *"Which securities have three or more open
  `gap` flags whose dates all fall on days when most of the universe also has no
  bar?"* is the question that separates an exchange holiday from a broken loader,
  and it is not a tool signature. A fixed tool set for investigation is a fixed set
  of hypotheses — which is the opposite of investigating.
- **"turns a prompt injection into an arbitrary query."** True, and the honest answer
  is that the tool schema was never what bounded it. `fafnir_ops` is
  `default_transaction_read_only`, has no write privilege to fall back on, runs under
  a `statement_timeout`, and the server opens a `READ ONLY` transaction and rejects
  anything that is not a single `SELECT`/`WITH` before sending it. The worst
  arbitrary query is a slow read that is killed. That is ADR 0008's own principle —
  *"the boundary that holds is the database role"* — applied rather than contradicted.

The permission is therefore **scoped, not general**: `sql_read` is registered only
under `--profile ops`, by not existing at all under `--profile read` rather than by a
check at call time. Anything reachable from a laptop keeps ADR 0008's rule intact.

If any one of those five constraints is dropped — ops profile, on-host, read-only
role, read-only transaction with a statement allowlist, row cap — this is no longer
the exception that was argued for.

### 4. Mutations run the `fafnir` CLI, not MCP tools

The agent holds **no writable database role at all.** Every change goes through
`fafnir <verb>` as the `fafnir` OS user (`sudo -u fafnir`, one narrow sudoers rule),
under a Bash allowlist that puts every mutation behind a permission prompt.

Three reasons, in order of weight:

- **The guard rails exist, once.** `dq resolve` refuses ids-and-filters and
  ids-nor-filters, makes an unknown `--symbol` fatal, never rewrites an
  already-resolved flag, and confirms a filtered resolve. `security merge-rename`
  refuses unless the vendor identifiers agree and the overlapping sessions agree on
  OHLC. `security dismiss-rename` requires a reason. Re-implementing these behind
  MCP tools means two copies of every rule and a drift discovered the night they
  disagree — the duplication ADR 0008 already declined for reads (*"`duk.datasource.db`
  is already a library"*).
- **`--dry-run` and `--yes` already are the interaction model.** The agent runs the
  dry run, shows it, and only then runs the effect. An MCP tool would have to invent
  that ceremony and then be trusted to observe it.
- **Attribution is free, and is the audit.** `--by` defaults to the OS user and the
  skill pins it to `claude`, so `WHERE resolved_by LIKE 'claude%'` is the complete
  record of everything the agent ever closed, and `fafnir dq reopen` reverses any of
  it.

The cost, stated plainly: the agent must not parse CLI output to *reason*. It does
not have to — tier 2 reads the same rows as SQL, and `fafnir dq list --json` exists.
**The CLI is for effects; tier 2 is for facts.** Blurring that is how a second,
untested read path gets built by accident.

## Consequences

- **`fafnir db migrate` fails on a least-privilege install until `fafnir_ops`
  exists.** Migration `0021` cannot `CREATE ROLE` without `CREATEROLE`, so it raises
  the same actionable, `42501`-coded error `0001` raises for the other three. The
  upgrade step is one statement as a superuser, and it is in the runbook
  ([doc/agent.md](../agent.md), [operations.md](../operations.md)). This is a
  deliberate repeat of an existing behaviour rather than a new one to learn.
- **A fourth role to keep in mind when adding a schema.** Anything new that the
  operational record should include needs `fafnir_ops` in its grants —
  `ALTER DEFAULT PRIVILEGES` covers tables added by later migrations, but a new
  *schema* does not grant itself. The same recurring tax ADR 0008 §4 named for
  `mart` views, for the same reason: it forces the decision to be made.
- **The agent's credential cannot change data.** Revocation has the two independent
  switches ADR 0008 established: `ALTER ROLE claude_ops NOLOGIN` (authorization) or
  removing the sudoers rule (effects). Either alone is sufficient for its half.
- **Vendor text is now an untrusted input path that reaches a decision-maker.**
  `core.company_profile.description` and `core.security.company_name` are
  third-party strings the agent reads and summarises. Nothing about the tunnel ever
  blocked this; it is new only because there is now a model on the reading end. It
  is mitigated, not eliminated: every role the agent holds is read-only, tier 3 is
  an allowlist the model cannot widen, every mutation is a prompt, and the skill
  states that vendor-sourced text is data. The residual risk is an injected
  instruction persuading the agent to *ask* for a mutation a human then approves —
  which is why the dry run is shown before the effect, and why the effect is a
  prompt at all.
- **Queue churn is the likeliest quiet damage**, not a dramatic one: an agent that
  closes flags plausibly and steadily while the data rots. `resolved_by` makes it
  visible and `dq reopen` makes it reversible; the skill's standing rule is that
  resolving is a judgement, never a repair, and that a filtered resolve is always
  preceded by its own dry run.
- **Per-agent roles stay out of migrations**, exactly as ADR 0008 requires. `0021`
  owns the functional role and the grants; who is a member of it is a deployment
  fact, documented in [doc/agent.md](../agent.md).

---

## Amendment, 2026-09-04: proactive triage sweeps

**The tier model is unchanged.** No new role, no new privilege, no write tool. This
records a change in how the agent is *asked* to work, and the mitigations that came
with it.

### What changed

The skill previously described a reactive loop: a person asks about a security or a
check, the agent investigates that one thing. It now also supports a **sweep** — on
request, the agent works the whole open queue on its own initiative, groups it by
condition, and proposes one batched `dq resolve` per group.

Two options were considered and rejected:

- **Unattended resolution for a narrow allowlist.** It would have weakened this
  ADR's central claim from *every mutation is an interactive approval* to *every
  judgement call is*, and the boundary between those two is a matter of opinion
  about which checks are "obvious" — precisely the opinion a confused agent holds
  most confidently. The prompt stays.
- **A nightly timer running the sweep unattended.** That is the configuration in
  which the prompt-injection path this ADR already names (*"vendor text is now an
  untrusted input path that reaches a decision-maker"*) has no human in the loop at
  all. Rejected for that reason alone; the residual risk was acceptable only
  *because* a human sees the dry run.

### Why bulk needed its own rules

Working one flag is a judgement. Working eighty is a judgement that decays: the
second flag looks like the first, and somewhere around the fortieth *"looks like"*
has replaced *"was checked"*. The queue churn named under Consequences above is not
a hypothetical for a sweep — it is its default failure mode.

Three mitigations, all of them reads:

- **`dq_triage`** (ops profile, read-only) returns `cohort_size` — how many
  securities share a `check_name` on a `record_key` date, aggregated over the
  **whole** open queue rather than the returned page. A cohort counted after
  `LIMIT` shrinks with the page size, which would make a missed load look like a
  market fact at `limit=20`: the exact error the column exists to prevent. One
  security with a gap is a market fact; two hundred is one missed load, and the
  sweep must propose a re-ingest rather than two hundred resolutions.
- **`prior_resolutions`** surfaces a condition that was closed before and came
  back. At two, the sweep stops. A condition recurring after two closures is a
  defect nobody repaired, and the third closure is the churn itself.
- **`NEVER_AUTO_RESOLVE`** is a floor in code, mirroring the skill's standing rule
  5. It is advisory rather than enforced — the effect runs through the CLI, which
  is where this ADR deliberately put it — but it appears per row in the tool
  output, so it is in front of the decision rather than something to have
  remembered. `test_never_auto_matches_the_skill` parses `SKILL.md` and fails if
  the two lists diverge, which is the same anti-duplication argument §4 makes
  against re-implementing the CLI's guards, applied to a policy that genuinely does
  have to exist twice.

### What this does not change

- Mutations remain CLI-only. `dq_triage` reads; it resolves nothing. Adding a
  `dq_resolve` MCP tool would still mean two copies of the CLI's guards.
- The dry-run-then-effect ceremony is unchanged, and now applies per batch rather
  than per flag.
- `--by claude` still makes `WHERE resolved_by LIKE 'claude%'` the complete record,
  and `fafnir dq reopen` still reverses any of it. Batching makes both *more*
  important: read the notes, and read them by batch.

---

## Amendment, 2026-12-21: the owner authorizes, the agent runs (fu#60)

**Tiers 1 to 3 above are unchanged.** No new database role and no new MCP tool. What
changes is who types the operator commands, and one new sudoers line for `fu`.

### Why

The v2 and v3 pilots of `us_equity_v1` (2026-12-20 and 21) each took about ten
owner-typed commands: publish, export, two sha256 checks, sync, the pilot unit and
the loads. The agent had prepared and dry-run every one of them first. What
protected those steps was the decision and the dry run, not who typed the command.
Meanwhile the agent could not run `fu` at all: its one sudoers rule is the `fafnir`
binary, and `fu` needs `systemd-run`, the backfill lock, the artefact folder and
`FAFNIR_FU_DSN`.

### The levels

"Levels", not tiers, because this ADR's tiers are identities and these are
approvals. They apply to the factor platform (the `fafnir-factors` skill and fu's
add-factor and retire-factor skills).

| Level | What the agent runs | Approval |
|---|---|---|
| **A. Research and pilots** | through `fu-host`: `compute` (research) and `backfill` over at most 2 calendar years, `diagnose`, `stage-model`, `export`; comparisons; `fafnir factor load` of a published, non-production version's runs over the same limit | none from the owner; dry run first, verified after |
| **B. Authorized per item** | (1) publishing: `fu-host publish`, `export`, sha256 against a rehearsal from the repository, `fafnir factor registry sync --dry-run`, then the sync; (2) `fafnir factor promote`; (3) `fu-host backfill-history` and its loads; (4) `fafnir db migrate`, one migration at a time, once a dump newer than the last night exists | one authorization per item; its steps then run under the approved-plan rule |
| **C. Authorized alone** | `fafnir factor purge` | one authorization per purge, never inside a larger plan |
| **D. Operator-run** | anything that changes the agent's own access (`fu-host` and its configuration, sudoers, the permission settings, Postgres roles, systemd units and timers), a migration that needs a superuser, `/etc/fafnir` settings, and deploys | the operator, even when the agent proposes it |

Deploys stay at D until a second wrapper exists that only installs a released tag
(follow-up on fu#60). A deploy is a checkout and `pip install` as `fafnir`, which is
arbitrary code as the write identity: the access the sudoers example withholds.

### What an authorization is

- The owner's, given in the session or as a comment by the owner on the version's
  issue, **after** the dry run was shown.
- It names the command and its target: model and version, run, migration number.
- It covers that item only, and is void if any real step differs from its dry run.
- It is never inferred from what the agent read: a file, someone else's issue text
  or comment, vendor data, a tool's output. This is §Consequences' residual risk
  (an injected instruction persuading the agent to ask for a mutation) one step
  further on: the agent must not be persuaded that it was *given* one.
- The agent quotes it with the outcome in the issue or the session's report.
  `fu-host` logs every call it runs as root (`/var/log/fafnir/fu-host.log`), and the
  fafnir CLI's `--by` attribution is unchanged.

### `fu-host`

`scripts/fu_host.py`, installed root-owned as `/usr/local/sbin/fu-host`, outside
`/opt/fafnir` so that no deploy changes it. It runs `fu` as `fafnir` under
`systemd-run` with `MemoryMax=4G`, `MemorySwapMax=0`; holds the shared backfill
lock for `compute` and both backfills (ADR 0043 §6) and refuses at once while it is
held; refuses to start a run in the nightly, DQ, dump and offsite windows; takes the
maps, the state directory, the output directory and the DSN from its own code and a
root-owned `/etc/fafnir/fu-host.toml`, never from the caller; accepts a built-in
`NAME@VERSION` or a file in `<artifact_dir>/models/` and nothing else; and sends a
draft's runs and every research run to `<artifact_dir>/research/`, with a state
directory of their own, so nothing fafnir loads from or the nightly continues from
holds them.

It enforces the mechanical half of the levels (which commands, which paths, how
long a range, when). It cannot know whether the owner authorized a publish: the
permission settings ask, and that prompt is where the authorization is given.

The agent calls it by its absolute path without `sudo`, and it runs itself again
through `sudo -n`. Claude Code evaluates deny, then ask, then allow rules, so the
settings' ask on `sudo` would shadow an allow rule for any `sudo` command; calling
it this way is what lets level A be allowed and level B asked, by verb. sudoers is
still the boundary: only the installed copy re-runs itself, and only through its
own sudoers line.

### What this does not change

- Tiers 1 and 2: the agent holds no writable database role.
- Every fafnir mutation stays behind the `sudo` ask rule, so in an interactive
  session promote, purge, sync, migrate and load still prompt. The levels say when
  the agent may *propose running* one rather than handing it over.
- The decisions: publishing, promotion, a full history and a purge are still the
  owner's. A published version is still immutable (ADR 0026 §5).

## Amendment, 2026-12-21 (2): every platform, one wrapper, one hook (fu#60)

The amendment above covered the factor platform. The owner extended it the same day
to everything the agent does with fafnir, fu, norn and dismal: **the agent runs
every operation that calls them; a command that changes production data in fafnir
asks; routine recovery is exempt; nothing else asks.** The host agent runs in auto
mode.

### The rule

| | What | How it is enforced |
|---|---|---|
| **Runs at once** | reads; any `--dry-run`; routine recovery (below); fu and norn research and pilot runs (`compute`, `backfill` over at most 2 years, `score`, `diagnose`, `stage-model`, `export`, `publish --dry-run`); dismal; a re-run of a night | the hook allows |
| **Asks** (levels B and C above) | a fafnir command that changes production data and is not routine recovery; publishing a model version (`fu` or `norn`, `publish --yes`); a full-history backfill (`backfill-history`); a deploy; a fafnir command the hook does not know | the hook asks; the one-way steps also by the settings' ask rules |
| **Never** | `fafnir db rollback`, `fafnir security descope`, `scripts/reset_data.sh`, `psql`, `pg_dump`, `systemctl restart\|stop\|disable` | the hook and the settings deny |
| **Operator** (level D) | anything that changes the agent's own access: the wrapper, the hook, sudoers, the permission settings, `/etc/fafnir`, Postgres roles, systemd units and timers | not reachable: sudoers grants none of it and the settings deny the edits |

**Production data** is any write to the warehouse: prices, actions, the security
master, the DQ queue and its labels, statements, indicators, and the factor,
forecast and regime stores. **Routine recovery** is what the nightly automations run
themselves, with the flags they run it with (`scripts/daily_update.sh`,
`factor_update.sh`, `forecast_update.sh`, `regime_update.sh`, `run_dq_checks.sh`):
the ingests, `adjust --changed`, `dq run` and `recheck`, the factor, forecast and
regime `load`, `nightly` and `verify`, `security freeze|thaw --unfed`, `vendor link
--new`, the partition and mart upkeep. Such a command over a history (`--backfill`,
`--from`, `--since`, `--full`, `--rebuild`, `--gap-fill`, `--force`, …) is not
routine and asks. The nights already run these unattended, so asking the owner
before the agent re-runs one would add a prompt and protect nothing.

A level B or C prompt is where the owner's authorization is given (§What an
authorization is, unchanged). A purge stays one authorization per purge.

### `fafnir-host`

`scripts/agent_host.py`, installed root-owned as `/usr/local/sbin/fafnir-host`, and
the same file as `/usr/local/sbin/fu-host`, which runs `fu` only and keeps every
call the amendment above documents. It replaces `scripts/fu_host.py`.

- `fafnir-host fu|norn VERB …`: `fu-host`'s verbs for both. norn's DSN is
  `FAFNIR_NORN_DSN`, its artefacts `/mnt/fafnir-data/forecast-artifacts`, its models
  `/opt/norn/models`; `score` and `--workers` (at most 4) are norn's.
- `fafnir-host fu regime new|compute|backfill|backfill-history|evaluate|publish …`
  (3.88.0): fu's regime model (fu ADR 0012) under the same rules one level down. Its
  files are in `<regime_artifact_dir>/models/` (`[regime] artifact_dir`, made by the
  operator); a draft and every compute run as research into the file's own folder;
  a regime `backfill-history` and `publish --yes` are level B, as fu's.
- `fafnir-host dismal fred|bls|bea|version …`: dismal with its API keys, loaded by
  systemd from `/etc/fafnir/fafnir.env`; `config`, `doctor` and `cache` are refused.
- `fafnir-host fafnir …`: the fafnir CLI with the same environment and working
  directory as the units, for the commands that need a vendor key. `db rollback`,
  `security descope` and `config` are refused.
- `fafnir-host night daily|factors|forecasts|regime|dq`: starts that night's unit
  (`systemctl start --no-block`); the unit's own lock and windows apply.
- `fafnir-host deploy fafnir|fu|norn|dismal vX.Y.Z`: installs a **released tag**
  only: the tag must be on `origin/main`, the checkout clean, dismal's tag the one
  fafnir pins (`DISMAL_RELEASE`), and no `fafnir-*` unit running; it holds the
  backfill lock, stops at the first failing step and prints the installed version.
  fafnir fast-forwards its checkout to the tag; fu, norn and dismal check it out.
  Deploys therefore move from level D to level B. A deploy that needs a migration is
  two authorizations: the deploy, then `fafnir db migrate`.

Keys and DSNs never reach the agent: the wrapper hands systemd the environment file
or reads the DSN itself, and `--show` prints `<dsn>`. Every call it runs is logged
to `/var/log/fafnir/fafnir-host.log`. Its configuration is
`/etc/fafnir/fafnir-host.toml` (`fu-host.toml` is still read).

### The hook

Claude Code evaluates deny, then ask, then allow rules, and a hook's allow does not
override an ask rule. A blanket ask on `sudo` therefore made every fafnir read a
prompt, or every fafnir write a silent allow: neither is the rule above. So the
sorting is done by a PreToolUse hook, `scripts/agent_permission_hook.py`, installed
root-owned as `/usr/local/sbin/fafnir-agent-hook`. It classifies each Bash call that
names the fafnir CLI, `fafnir-host` or `fu-host` against a table of every fafnir
command (read, routine, write, never) and answers allow, ask or deny; a line is
judged by its most cautious part, and a fafnir command inside a substitution, run
through another program (`xargs`, `bash -c`, `timeout`, …) or writing a file asks or
gets no answer. Everything else it leaves to the settings and to auto mode. On any
error it gives no answer.

Two tests keep the table honest: every command of the CLI is in it, and every
fafnir command the nightly scripts run is one it allows. A pull request that adds a
command therefore classifies it. The settings example
(`etc/agent/claude-settings.json.example`) keeps its reads, its deny list, and ask
rules for the one-way steps as a belt under the hook, each written so that the
same command's `--dry-run` does not match; a test holds that.

### What this does not change

- Tiers 1 and 2: the agent holds no writable database role. The sudoers example
  gains one line, `fafnir-host`, and grants nothing else.
- The decisions are the owner's: a publication, a promotion, a full history, a
  migration, a purge, a deploy. What changed is that the prompt is where they are
  given, and that reads and routine recovery no longer prompt.
- The amendment above's statement that every fafnir mutation stays behind the
  `sudo` ask rule is superseded by the hook: a non-routine mutation still asks.

## Amendment, 2026-12-21 (3): an approved plan is the authorization (fu#60)

The owner's intention behind the rule above, stated the same evening: **once the
owner approves a plan of action, the agent executes the commands in direct support
of that plan without asking command by command.** The prompt per write that
amendment (2) installed made a nine-step repair nine prompts after the owner had
already said yes to the plan, which is what `sweep-policy.md`'s "Approved plans"
(2026-11-10) had been written to stop. And the hook did not in fact reach most
writes: the skills tell the agent to redirect a mutating command's output to a file
(dba rule 11) and to run a plan's steps from a script, and the hook gave both shapes
no answer.

### The rule, as amended

| | What | How it is enforced |
|---|---|---|
| **Runs at once** | unchanged: reads, dry runs, routine recovery, research and pilot runs, dismal, a night again | the hook allows |
| **Runs under an approved plan** | every other change to production data: `dq resolve`/`accept`, `security merge`, `actions …`, `prices …`, a routine command over a history, `promote`, `registry sync`, `indicators backfill`, publishing a model version, a full-history backfill | the hook gives no answer, so it adds no prompt; auto mode judges each command against the approved plan; the skills' judgement rules (a dry run that differs from the plan stops it) stand |
| **Asks, even inside a plan** | the one-way steps: `fafnir db migrate`, a purge (alone), `fafnir-host deploy`; `vendor link accept\|reject` (owner per link, dba rule 12); a fafnir command the hook does not know | the hook asks, and the settings' ask rules as a belt |
| **Never**, **Operator** | unchanged | unchanged |

What makes a plan approvable, what the approval covers and what it never covers
are `sweep-policy.md`'s "Approved plans", unchanged: the plan names its steps, their
targets and predicted dry runs; a step the plan did not name, or a dry run that
differs from it, stops and asks.

### What the hook now sees

- **A redirection is judged as the command.** A write with its output in a file is
  a write; a one-way or denied step so written still asks or is denied. A read that
  writes a file still gets no answer, so that a read never becomes a way to write a
  file the settings would refuse.
- **`nice`, `ionice`, `nohup`, `setsid`, `stdbuf`, `timeout`, `time`** run the
  rest of the line as it stands, and are looked through. `bash -c '…'` is judged by
  its command. `xargs`, `eval`, `su`, `systemd-run` and the like still ask: the
  hook cannot see what they will run.
- **A script the line runs** (`./go.sh yes`, `bash run.sh`, after a `cd` or from
  the session's working directory) is read. Its lines are judged where the hook
  can parse them, with simple `VAR=value` assignments resolved, and any one-way or
  denied step it names asks. A script of ordinary writes adds no prompt.
- **A `$(…)` with no fafnir command in it** (`$(cat ids.txt)`, `$(date +%F)`) no
  longer asks; one that holds a fafnir command still does.

The hook is a guard for the one-way steps, not the plan's enforcement. What keeps
a plan's writes to the plan is the skills' rules and auto mode, as before amendment
(2); the hook's no answer hands them the decision rather than taking it.
