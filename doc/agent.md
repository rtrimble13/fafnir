# Running an operations agent on the warehouse host

An agent that triages the data-quality queue, diagnoses the nightly automations,
and answers questions about what the warehouse holds — running as an unprivileged
OS user on the fafnir host, beside the data.

Decided in **[ADR 0010](adr/0010-on-host-operations-agent.md)**, which depends on
[ADR 0008](adr/0008-remote-duk-access-and-mcp.md) (per-agent roles) and
[ADR 0009](adr/0009-mart-is-the-read-seam.md) (`mart` is the read seam). Read the
ADR for *why*; this is *how*.

## The model in one picture

```
                 ┌──────────────────────────────────────────────┐
  claude (OS)    │  claude CLI ──stdio──► fafnir-mcp             │
                 │      │                  --profile ops  ───────┼──► claude_ops
                 │      │                                        │      └─ fafnir_ops
                 │      │                                        │         core mart ref
                 │      │                                        │         ops landing meta
                 │      │                                        │         SELECT only
                 │      └── Bash (allowlisted) ──►               │
                 │            sudo -u fafnir \                    │
                 │              /opt/fafnir/.venv/bin/fafnir … ───┼──► fafnir_ingest
                 └──────────────────────────────────────────────┘         (peer auth)
```

Three properties hold this together:

- **The agent has no writable database role.** Reads go through a role that holds
  `SELECT` and nothing else. `fafnir-mcp` refuses to start as a role that can
  write, so this is a mechanism rather than a convention.
- **Every change runs the existing CLI**, which already holds the guard rails —
  ids-xor-filters, fatal unknown symbol, the merge-rename identifier checks,
  `--dry-run`, `--by`/`--note` provenance.
- **Nothing is a secret.** No password is issued to any of it; peer authentication
  over the Unix socket makes the OS identity the credential.

## Install

### 1. The role (once per database, superuser)

Migration `0021` creates `fafnir_ops` when the migrator has `CREATEROLE`. On a
least-privilege install it does not, so **`fafnir db migrate` fails with an
actionable error until the role exists** — the same behaviour `0001` has for the
other three roles.

PostgreSQL roles are **cluster-global**, not per-database, so the role may already
exist because another database on this cluster has it — in which case `migrate`
just works and this step is a no-op. Running it is harmless either way:

```bash
# "role already exists" here means nothing to fix -- carry on to migrate.
sudo -u postgres psql -d fafnir -c 'CREATE ROLE fafnir_ops NOLOGIN;'
sudo -u fafnir /opt/fafnir/.venv/bin/fafnir db migrate           # applies 0021
```

`fafnir_ops` is `NOLOGIN` on purpose: it is a group that holds grants, never a
principal that connects.

### 2. The OS account and the per-agent roles

```bash
sudo adduser --disabled-password --gecos '' claude
```

```sql
-- Two roles, because the agent reads at two tiers and they should be
-- distinguishable in pg_stat_activity, pg_stat_statements and the log.
CREATE ROLE claude_ops LOGIN IN ROLE fafnir_ops;   -- the MCP ops profile
CREATE ROLE claude_app LOGIN IN ROLE fafnir_app;   -- duk spot checks

ALTER ROLE claude_ops SET default_transaction_read_only = on;
ALTER ROLE claude_ops SET statement_timeout = '30s';
ALTER ROLE claude_ops SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE claude_ops CONNECTION LIMIT 4;

ALTER ROLE claude_app SET default_transaction_read_only = on;
ALTER ROLE claude_app SET statement_timeout = '20s';
ALTER ROLE claude_app SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE claude_app CONNECTION LIMIT 4;
```

The timeouts are not decoration. An unbounded query is the cheapest denial of
service against the warehouse, and a model writes unbounded queries by accident;
`fafnir-mcp --check` warns when a role has none.

### 3. Authentication (`pg_ident.conf`, `pg_hba.conf`)

One OS user, two roles it may become:

```
# /etc/postgresql/16/main/pg_ident.conf
fafnirmap  claude  claude_ops
fafnirmap  claude  claude_app
```

`pg_hba.conf` today carries the role-specific line install
[§3.6](install_hetzner.md#36-password-free-local-auth-for-the-nightly-job-recommended)
writes, which does not cover the new roles. Generalise it to the group form
ADR 0008 §2 proposes — it then covers every present and future member with no
further edits — keeping all of it **above** the generic `local all all peer` line,
since first match wins:

```
local   all   +fafnir_ops     peer map=fafnirmap
local   all   +fafnir_app     peer map=fafnirmap
local   all   fafnir_ingest   peer map=fafnirmap
```

> This is the one step that touches a file the nightly job depends on. Reload and
> confirm the nightly path still authenticates **before** going further:
>
> ```bash
> sudo systemctl reload postgresql@16-main
> sudo -u fafnir psql -d fafnir -c 'select 1'     # must still work
> sudo -u claude psql -d fafnir -U claude_ops -c 'select current_user'
> ```

### 4. `sudo`, narrowly

```bash
sudo visudo -f /etc/sudoers.d/claude-fafnir
```

Contents in [`etc/agent/sudoers.example`](../etc/agent/sudoers.example): one
absolute binary as `fafnir`, and two root-owned wrappers. Not the venv's `python` (arbitrary code as the
write identity), not `scripts/*` (`reset_data.sh` lives there), not `postgres`.

**fu, norn, dismal and keyed fafnir commands: `fafnir-host`** (fu#60;
[ADR 0010](adr/0010-on-host-operations-agent.md), amendments 2026-12-21). The other
lines of the sudoers example let the agent run `/usr/local/sbin/fafnir-host` and
`/usr/local/sbin/fu-host` as root, and nothing else of `fu`, norn or dismal. They
are one file, `scripts/agent_host.py`; under its second name it runs `fu` only. It
runs a fixed list of commands as `fafnir` under `systemd-run` (4 GB, no swap), holds
the shared backfill lock, refuses the nightly, DQ, dump and offsite windows, hands
systemd `/etc/fafnir/fafnir.env` for the commands that need a key, starts a night's
unit again, deploys a released tag and nothing else, and takes every path and DSN
from itself, never from the agent. Install it as **root-owned copies**, outside
`/opt/fafnir`, so a deploy never changes them; re-install them whenever a release
changes `scripts/agent_host.py` (`sudo diff /opt/fafnir/scripts/agent_host.py
/usr/local/sbin/fafnir-host` prints nothing when the installed copy is current):

```bash
for name in fafnir-host fu-host; do
  sudo install -o root -g root -m 0755 /opt/fafnir/scripts/agent_host.py /usr/local/sbin/$name
done
# read the artefact folders (fafnir:fafnir 0750) for checksums: an ACL for claude
# alone, inherited by new runs. NOT `usermod -aG fafnir claude`: the fafnir group
# also reads /etc/fafnir/fafnir.env (root:fafnir 0640), the keys and DSNs the
# wrapper exists to keep from the agent.
# the regime folder ([regime] artifact_dir) is made here, not by the wrapper (3.88.0)
sudo install -d -o fafnir -g fafnir -m 0750 /mnt/fafnir-data/regime-artifacts
for d in /mnt/fafnir-data/factor-artifacts /mnt/fafnir-data/forecast-artifacts \
         /mnt/fafnir-data/regime-artifacts; do
  sudo setfacl -R -m u:claude:rX -m d:u:claude:rX "$d"
done
# only if a path differs from the defaults at the top of scripts/agent_host.py, for
# example the maps the nightly's [factor] settings name (fu-host.toml is still read):
sudo tee /etc/fafnir/fafnir-host.toml > /dev/null <<'TOML'      # root's, mode 0644
sic_map = "/opt/fu/maps/siccodes49.txt"
industry_map = "/opt/fu/maps/industry_map.csv"
TOML
sudo -u claude /usr/local/sbin/fafnir-host --show fu backfill --model-file us_equity_v1@3 \
     --from 2025-01-02 --to 2025-12-31    # prints the command; runs nothing
sudo -u claude /usr/local/sbin/fafnir-host --show deploy norn v0.9.0
sudo -u claude /usr/local/sbin/fafnir-host --show fu regime new --version 1 \
     --out us_cycle_v1-1.json    # fu's regime model (3.88.0)
```

`fafnir-host` refuses a configuration file that root does not own or that anyone
else can write. It logs every call it runs to `/var/log/fafnir/fafnir-host.log`, one
JSON line each, with the DSN replaced by `<dsn>`. The agent calls it without `sudo`
(it re-runs itself through its sudoers line), so that the permission hook (step 6)
can sort its calls by tool and verb.

**The permission hook.** `scripts/agent_permission_hook.py`, installed the same way,
is what the agent's settings run before every Bash call (step 6). It allows reads,
dry runs, routine recovery and research runs; gives every other change to
production data no answer, so that a plan the owner approved runs without a prompt
per command and auto mode judges each against the plan; asks for the one-way steps
(a migration, a purge, a deploy) and a vendor link's decision however they are
written; and denies `db rollback` and `security descope` (ADR 0010, amendments
2026-12-21 (2) and (3)). Re-install it whenever a release changes it, like the
wrapper:

```bash
sudo install -o root -g root -m 0755 /opt/fafnir/scripts/agent_permission_hook.py \
     /usr/local/sbin/fafnir-agent-hook
echo '{"tool_name":"Bash","tool_input":{"command":"sudo -u fafnir /opt/fafnir/.venv/bin/fafnir factor purge --yes"}}' \
  | /usr/local/sbin/fafnir-agent-hook     # prints "permissionDecision": "ask"
```

### 5. The MCP server

```bash
sudo -u fafnir /opt/fafnir/.venv/bin/pip install -e '/opt/fafnir[mcp]'
sudo -u claude FAFNIR_DSN='dbname=fafnir user=claude_ops' \
     /opt/fafnir/.venv/bin/fafnir-mcp --profile ops --check
```

`--check` is the step to run first. It reports the role, whether the connection is
read-only, the statement timeout, USAGE on each schema the profile needs, and —
the one that matters — whether the role can write. Expect:

```
role:    claude_ops
read-only default: on
statement_timeout: 30s
schema access:
  mart      yes
  ref       yes
  core      yes
  ops       yes
  landing   yes
  meta      yes

can write core.daily_price: no

OK
```

Then register it. Copy [`etc/agent/mcp.json.example`](../etc/agent/mcp.json.example)
to the agent's working directory as `.mcp.json`. Note what is absent from it: no
host, no port, no password. An empty host is the local socket, which is what makes
peer authentication apply.

### 6. The agent's own config

| File | From | Why |
|---|---|---|
| `~claude/.claude/settings.json` | [`etc/agent/claude-settings.json.example`](../etc/agent/claude-settings.json.example) | the permission boundary: the hook (step 4), the deny list, and ask rules for the one-way steps. The agent runs in auto mode; an approved plan authorizes its writes, and the hook's ask is where the owner authorizes a one-way step |
| `~claude/.dukrc` | [`etc/agent/dukrc.example`](../etc/agent/dukrc.example) | `duk -S db` spot checks as `claude_app` |
| the `fafnir-dba` skill | `.claude/skills/fafnir-dba/` in the checkout | the triage playbooks and standing rules |
| the `fafnir-factors` skill | `.claude/skills/fafnir-factors/` in the checkout | the nightly factor step: the daily check, triage, and each model-version command's level (what the agent runs, what needs the owner's authorization, what is the operator's) |
| the `fafnir-forecasts` skill | `.claude/skills/fafnir-forecasts/` in the checkout | the nightly forecast step: the daily check, triage, the pending and dorq paths, and each command's level |
| the `fafnir-indicators` skill | `.claude/skills/fafnir-indicators/` in the checkout | the indicator loads, their flags, the registry and each command's level |
| the `fafnir-stand-to` skill | `.claude/skills/fafnir-stand-to/` in the checkout | "run stand-to": the night, disk, DQ, deployed versus released, and the server work gating each project ([reports.md](reports.md)) |

**Do not give the `claude` user a `~/.fafnirrc`.** The deployment's names
`fafnir_ingest`, the write role; a copy would hand the agent the write identity
for every CLI read. `fafnir-mcp` will not read it either — its DSN is explicit or
absent, for exactly this reason.

## What it can and cannot do

| | |
|---|---|
| **Reads, unattended** | every MCP tool; `scripts/monitor.sh`; `systemctl status`/`list-timers`; `journalctl -u fafnir-*`; every fafnir command that writes nothing (`status`, `dq list`, `factor status`, `config get`, …); `duk -S db …` |
| **Runs, unattended** | any `--dry-run`; routine recovery, which is what the nightly scripts run themselves with their flags (the ingests, `adjust --changed`, `dq run`/`recheck`, the platforms' `load`/`nightly`/`verify`, `security freeze\|thaw --unfed`, `vendor link --new`, a night again through `fafnir-host night`); fu and norn research runs and backfills of at most 2 years, `score`, `diagnose`, `export`, through `fafnir-host`; dismal through `fafnir-host dismal` |
| **Changes, under a plan the owner approved** (no prompt from the hook; auto mode judges each command against the plan) | every other fafnir command that writes: `dq resolve`/`accept`/`reopen`, `security merge`, `actions …`, `prices …`, a routine command over a history (`--backfill`, `--from`, `--since`, …), `factor\|forecast promote`, `registry sync`, `indicators backfill`; `fafnir-host … publish --yes`, `backfill-history` — each a step the plan names, run when its dry run matches what the plan predicted, however it is written (output redirected to a file, under `nice`, from a script) |
| **Asks, even inside a plan** (the prompt is the authorization) | the one-way steps, `db migrate`, a purge (alone) and `fafnir-host deploy`; `vendor link accept\|reject`, which the owner decides link by link; a fafnir command the hook does not know |
| **Refused outright** | `psql`, `pg_dump`, `sudo -u postgres`, `reset_data.sh`, `db rollback`, `security descope`, `systemctl restart`/`stop`, reading `fafnir.env` / `.pgpass` / `.fafnirrc`, editing `/opt/fafnir`, `/usr/local/sbin`, `/etc/fafnir`, sudoers or its own settings |

### The tools

The ops profile registers every tool below; the read profile (`--profile read`,
ADR 0008) only the first group. A tool the profile lacks does not exist on it
(`test/fafnir_mcp/test_profiles.py`).

| Tool | Profile | Reads |
|---|---|---|
| `resolve_symbol` | read | a ticker, identifier, `TICKER@date` or name to one security |
| `price_history` | read | daily OHLCV, raw or adjusted (say which) |
| `market_cap_history` | read | daily market cap of up to 1,000 securities, with the count, share factor and filing behind each (`duk mc --exact`; never adjusted) |
| `screen_securities`, `list_sectors`, `list_industries` | read | `mart.security_latest`, `ref.*`; the lists carry `security_count` (actively trading) and, for an industry, the `sector_name` its securities are classified in. A screened row carries `feedFrozenOn` when no vendor feeds the security (ADR 0020): it trades, but its bars stop there |
| `security_profile` | read | everything held on one security |
| `dq_summary` | read | the open DQ flags of one security, without detail |
| `statements_as_of` | read | one statement of one security, every period as known on `as_of` (#107) |
| `factor_row` | read | one security's factor-panel row, latest or at a month-end (#107) |
| `factor_screen` | read | the whole universe on the factor panel, as known on a date, with structured filters, ranks within a group, a sort and a funnel (`duk sc`; [below](#screening-the-universe)) |
| `ticker_history` | read | which security a ticker named and when, or every ticker a security held (`duk th`) |
| `corporate_actions` | read | one security's splits and cash dividends by ex-date, exact decimals (`duk ca`) |
| `trading_calendar` | read | which venues have a calendar, or one venue's sessions over a range (`duk tc`) |
| `treasury_rates` | read | the stored Treasury curve by date and tenor, as of a date if asked (`duk yc -S db`); with `risk_free`, the 3-month bill rate published before each session and the session's risk-free return, with a lineage block (ADR 0027) |
| `factor_models` | read | the factor registry: each model version's factors in position order, with status, configuration hash and first fully observed dates (`duk factor models`) |
| `factor_exposures` | read | factor exposures per security and session, or a date's cross-section: each style's final and transformed exposure and whether it was imputed; `raw` for the descriptors; with a provenance block naming the model version, runs and notes (`duk factor exposures`) |
| `factor_returns` | read | factor returns per session with standard errors and t-statistics, optionally compounded (`duk factor returns`) |
| `factor_covariance` | read | the factor covariance or correlation matrix in force on a date, labelled (`duk factor covariance`) |
| `forecast_models` | read | the forecast registry: each model version's series in position order, with status, configuration hash, method and role (`duk forecast models`) |
| `forecast_series` | read | forecast series definitions: target, level, method, horizons, benchmark and lifecycle status; with a model, its roles (`duk forecast series`) |
| `forecast_runs` | read | loaded forecast runs: type, origins, provenance decided by the loader, norn version and commit, configuration hash (`duk forecast runs`) |
| `forecast_realized` | read | the realized set: trailing returns and realized variances per security and origin, or the realized targets with pending ones as pending; at most 5,000 rows (`duk forecast realized`) |
| `forecast_vol` | read | security volatility per origin and horizon, stored or derived on read from the row's fit, blended above 63 sessions; at most 5,000 rows (`duk forecast vol`) |
| `forecast_var` | read | VaR and ES at 1 and 10 sessions, 95% and 99%, losses about the risk-free return; at most 5,000 rows (`duk forecast var`) |
| `forecast_returns` | read | expected security returns at month-end origins, 21 to 252 sessions ahead: log and annual simple, with the predictive standard deviation and the CAPM components; name `:shrunk_mean` or `:capm`; at most 5,000 rows (`duk forecast returns`) |
| `forecast_accuracy` | read | accuracy aggregates, live and backfilled never pooled, with pending, refused and flagged-input counts; as of and provenance rules; at most 5,000 rows (`duk forecast accuracy`) |
| `forecast_diagnostics` | read | fit, evaluation and output diagnostics of a model version's runs, with thresholds and breaches (`duk forecast diagnostics`) |
| `macro_catalogue` | read | the indicator registry: each series' title, units, frequency, panel and state now, coverage and licence; `details` adds the classification records with their evidence and the lifecycle records (`duk macro series`) |
| `macro_panel` | read | a panel's indicators as of a date or latest (one is required), on a grid, transformed; decimal text, with a lineage block (`duk macro panel`; [below](#economic-indicators)) |
| `macro_series` | read | one indicator the same way (`duk macro obs`), or with `vintages` its revision history (`duk macro vintages`) |
| `macro_calendar` | read | release dates in an explicit range, with each release's series (`duk macro calendar`) |
| `macro_regime` | read | the business-cycle regime model: a filtered probability, not a forecast, of contraction and expansion for the latest observed month as known on each date; the real-time path or the last run (`duk macro regime`). Never project it forward |
| `dq_queue`, `dq_triage`, `dq_totals` | ops | the DQ queue with detail and history |
| `macro_registry_status`, `macro_ingestion_runs`, `macro_dq` | ops | the indicators' record: each series' state, last availability and age, and licence as served; the indicator loads; the `indicator_*` flags |
| `ingestion_runs`, `watermarks`, `landing_payload`, `sharadar_files` | ops | the operational record |
| `schema_state`, `sql_read` | ops | migrations; free-form read-only SQL |

### Economic indicators

The `macro_*` tools are `duk macro`'s reads ([indicators.md](indicators.md)). Two
things differ from the command line, both on purpose:

- **No default time.** `macro_panel` and `macro_series` take `as_of` (what was
  known before that session: a backtest's answer) or `latest=true` (the revised
  history), and refuse neither and both. The CLI's latest-by-default is for a
  person at a terminal; an agent states what it means. Read `lineage.as_of` back.
- **Third-party series are withheld** unless the server was started with
  `--third-party` (ADR 0034 §4: the owner's own use only). A withheld series is
  named in `lineage.withheld`; say so in an answer rather than treating it as
  missing data. No tool takes an argument for it: the server's command line
  decides. Add `--third-party` to the `args` of `.mcp.json` only for the owner's
  own agent.

Values are decimal text exactly as stored. A row's `strict_gap` is a gap (nothing
was known then), never a zero; `dated_by_rule` marks back history dated by the
series' lag rule; `hindsight` marks a recession label no announced turn decided.
None of the tools changes the registry: that is `fafnir indicators`, reviewed
(`test/fafnir_mcp/test_profiles.py` holds the tools to it).

### Fundamentals

`statements_as_of` and `factor_row` return what `duk fs` and `duk fa` print, from the
same reads ([duk.md](duk.md#fs-and-fa--statements-and-factors-point-in-time)).
- **Point in time.** With `as_of`, they answer with what was known that day: each
  period at its version in force, and the panel's month-end row. Without it, with
  today's knowledge, which includes later restatements. A backtest passes `as_of`.
- **Exact amounts.** Statement amounts come as exact decimal strings.
- **Secondary share classes.** A secondary class is answered with its issuer's
  primary class, named in `statements_of`.
- **Empty answers.** `factors: null` comes with a note saying why: the security did
  not trade in the week to that date, or the date is before 1998.

### Screening the universe

`factor_screen` is `duk sc`'s read, `cross_section`
([duk.md](duk.md#sc--screen-the-universe-point-in-time)), so an agent and a person
screening alike get the same rows.
- **Point in time.** With `as_of`, the panel's month-end on or before it, every input as
  known then; without it, the latest snapshot. There is no exact-date or lagged screen
  here: both compute the whole cross-section on read, seconds a call, so they are
  `duk sc --exact-date` / `--lag` over a direct database connection only.
- **Structured, never SQL.** `where` is a list of `{column, op, value}` (`>`, `>=`, `<`,
  `<=`), ANDed; `sort` is a list of `{column, descending}`. Every column is checked
  against an allowlist before a connection opens, with the nearest names on a miss.
- **A shortlist and a funnel.** The limit is 50 unless asked, up to 5,000. `matched` is
  the count before the limit, and `funnel` says how many securities each step removed,
  and how many of those for holding NULL.
- **Today's state is refused historically.** Classification, `dq_open_flags`,
  `feed_frozen_on` and `delisted_date` are today's. The last three are refused as a
  filter or sort with `as_of`, since that would select on the future; classification
  cannot be, and the `note` says so.
- **No scores.** `pct` adds a percentile within the sector, the industry or the
  universe; composites, z-scores and winsorizing are the caller's.

### Screens and dead issuers

`screen_securities` returns actively trading securities unless the agent passes
`include_delisted=true`, or `is_actively_trading=false` for only those that
stopped (#79). The warehouse holds thousands of dead issuers minted from Sharadar,
and a screen without the filter would be mostly companies that no longer trade. A
question about why one stopped, or who acquired it, reads
`mart.v_security_lifecycle`. [duk.md](duk.md#reading-dead-issuers) has the rest.

### Sharadar's files

The ops profile's `sharadar_files` lists the Sharadar file ledger
(`landing.sharadar_file`, #118): which bulk files and nightly deltas landed, when,
from what request, and how many rows. The rows themselves are in the files under
`[sharadar] bulk_dir`, which the agent does not read. So the ledger answers whether
tonight's delta landed, not what a bar was; `price_history` answers that. Which
night ran, FMP's or Sharadar's, is `fafnir config get primary_price_vendor`, or
the `Primary` line of `fafnir status`.

### The nightly report

The agent can also run unattended on a timer, emailing a summary of the night's
automations and the DQ queue each morning — collection is deterministic shell,
and only the summary is the model. It reads strictly within the boundary above
and changes nothing. See [nightly_report.md](nightly_report.md).

### Proactive sweeps

Asked to *sweep* or *clear* the queue rather than about one security, the agent
works it in bulk under
[`references/sweep-policy.md`](../.claude/skills/fafnir-dba/references/sweep-policy.md):
it investigates and groups on its own initiative, then proposes **one batched
`dq resolve` per condition**, each preceded by its own `--dry-run` output. The
approval model is unchanged — every resolve is still an interactive prompt, so
what the sweep removes is the per-flag tedium, not the human.

Three things bound it, and they are worth knowing because they are what you will
see it refuse on:

- **`cohort_size`** — the `dq_triage` tool counts how many securities share a
  check on a date across the *whole* open queue. One is a market fact; many is
  one missed load, and the sweep proposes a re-ingest instead of resolving.
- **`prior_resolutions`** — a condition closed twice already stops the sweep.
  That is a defect nobody repaired, and closing it again is the queue churn this
  design is arranged to prevent.
- **Caps** — 25 flags per batch, 4 batches per sweep. A queue needing more is a
  defect to fix upstream, and grinding it down would hide it.

Five checks can never be closed by a sweep at all
(`price_scale_collapse`, `corporate_action_drift`, `symbol_change_conflict`,
`price_price_out_of_range`, `price_subresolution_price`). That list lives in
`fafnir_mcp.tools.NEVER_AUTO_RESOLVE` as well as the skill, and
`test_never_auto_matches_the_skill` fails if the two ever disagree.

`psql` is denied deliberately: it is the hole through which the tier model leaks,
since the `claude` user could open it as any role `pg_ident` permits. SQL goes
through `sql_read`, which runs in a read-only transaction, refuses anything that
is not a single `SELECT`, and caps rows.

Editing `/opt/fafnir` is denied because **the checkout is deployed, not
developed**: a fix made there is invisible to the repository, destroyed by the
next `git pull`, and leaves the deployed code untrustworthy in a way nothing
detects. Code changes go through a branch and a PR.

## Auditing it

Every resolution the agent makes is attributed, because the skill pins
`--by claude`:

```sql
-- everything the agent has ever closed, and why
SELECT dq_flag_id, check_name, security_id, resolved_at, resolution_note
  FROM ops.data_quality_flag
 WHERE resolved_by LIKE 'claude%' ORDER BY resolved_at DESC;

-- its live queries, separable from human traffic by application_name
SELECT usename, application_name, state, query_start, left(query, 120)
  FROM pg_stat_activity WHERE usename LIKE 'claude%';
```

**Read those notes for the first month.** The likeliest damage from this
arrangement is not dramatic — it is an agent closing flags plausibly and steadily
while the data rots. `fafnir dq reopen <id>` reverses any of it, and the note goes
with it. This is the same discipline `operations.md` prescribes for watching
`corporate_action_drift` through its first thirty nights, for the same reason: a
mechanism that looks right is not yet evidence that it is.

## Revoking it

Two independent switches, either sufficient for its half:

```sql
ALTER ROLE claude_ops NOLOGIN;   -- authorization: it can no longer read
ALTER ROLE claude_app NOLOGIN;
```

```bash
sudo rm /etc/sudoers.d/claude-fafnir   # effects: it can no longer change anything
                                       # (fafnir-host and fu-host go with it)
```

Neither disturbs the nightly job, any other person's access, or the other tier.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `fafnir db migrate`: *role fafnir_ops is missing and the current user lacks CREATEROLE* | 0021 cannot create the role it grants to, and no other database on this cluster has it | `CREATE ROLE fafnir_ops NOLOGIN;` as a superuser, then re-migrate (step 1) |
| `0021` applied without the `CREATE ROLE` step | Roles are cluster-global; another database on this cluster already had `fafnir_ops` | Nothing to do — verify with `fafnir-mcp --profile ops --check` |
| `fafnir-mcp: refusing to start … can INSERT` | the DSN names a write role, usually because `FAFNIR_DSN` was unset and something supplied `fafnir_ingest` | point it at `claude_ops`; never at `fafnir_ingest` |
| `fafnir-mcp: no DSN` | `FAFNIR_DSN` missing from the MCP `env` block | step 5; `~/.fafnirrc` is deliberately not a fallback |
| `--check`: *no USAGE on core, ops, landing, meta* | the role is not a member of `fafnir_ops` | `GRANT fafnir_ops TO claude_ops;` |
| *the role cannot authenticate* | the `pg_hba` peer rule landed **below** `local all all peer`, or `pg_ident` lacks the mapping | step 3 — order is first-match-wins |
| Tools work, `sudo -u fafnir /opt/fafnir/.venv/bin/fafnir …` does not | sudoers rule absent, or the binary path differs | step 4; check `/opt/fafnir/.venv/bin/fafnir` exists |
| `sql_read`: *refused: that statement writes* | a `SELECT … INTO`, or a data-modifying CTE | intended — changes go through the CLI |
| `sql_read`: *exceeded the role's statement_timeout* | an unbounded query | narrow it: a date range, a `security_id`, or an aggregate |
| Agent reports a screen that looks stale | `mart.security_latest` is materialized | `fafnir db refresh-marts`; or read `mart.v_security_profile`, which is live |
| Agent's screen leaves out a company that stopped trading | screens are actively trading only (#79) | `include_delisted=true` (`duk ls --include-delisted`) |
