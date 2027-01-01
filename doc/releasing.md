# Releasing and upgrading

Fafnir is versioned `vX.Y.Z` and deployed by pulling a git checkout. Nothing is
published to PyPI, so a release is three things: a number that says what is running,
a tag that names the commit it came from, and a GitHub release whose notes say what
the operator runs after the pull.

**Every version that reaches main is a release**
([ADR 0022](adr/0022-every-version-on-main-is-a-release.md), as in
rtrimble13/alpha-tango and dorq). A pull request that changes what the host runs
raises the version, and merging it publishes the release. Nobody tags by hand.

## Before anything merges: the docs gate

Documentation lands in the same PR as the behaviour it describes. The `docs-gate`
check (`.github/workflows/docs-gate.yml`) fails a pull request that changes
`src/`, `sql/`, `scripts/` or `etc/` without touching `doc/`, `README.md`,
`.claude/skills/`, `etc/fafnirrc` or `etc/crontab.example`, and it lists the paths
that required docs. When nothing a reader relies on changed (a refactor, a test
helper, a comment), add the `no-docs-needed` label: the check re-runs on its own
and passes. The same job runs `scripts/check_doc_links.py`, which fails on any
relative link or `#anchor` in the docs that does not resolve. Run both locally with
`python3 scripts/check_docs_touched.py --base origin/main` and
`python3 scripts/check_doc_links.py`.

The gate reports; it does not block. It is deliberately not a required status
check in branch protection (Sharadar plan v2), so a red `docs-gate` is a prompt to
add the docs or the label, and the reviewer decides.

## How a release happens

```bash
make version                      # this branch, main, and the last release
make bump BUMP=minor DRY_RUN=1    # what would happen
make bump BUMP=minor              # set this branch's version; then commit it
```

1. **In the pull request**, `scripts/release.sh` (`make bump`) sets the version
   the merge will release. It takes `patch`, `minor`, `major` or an explicit
   `X.Y.Z`, counted from the version on `main`. Running it again on the same branch
   gives the same number:

   | Command | 3.2.0 on main becomes |
   |---|---|
   | `scripts/release.sh patch` | 3.2.1 |
   | `scripts/release.sh minor` | 3.3.0 |
   | `scripts/release.sh major` | 4.0.0 |
   | `scripts/release.sh 3.4.0` | 3.4.0 |

   It rewrites the one line that carries the number. It checks the line against the
   gate below (`scripts/check_version.py --base origin/main`) and checks that every
   version in the repository still agrees. If either check fails, it puts the file
   back. It refuses to run on `main`, and it does not commit: commit
   `src/fafnir/__init__.py` with the change that needs it.
2. **The `version` workflow** checks every pull request
   (`.github/workflows/version.yml`, `scripts/check_version.py`):
   - The version is `X.Y.Z` and never goes down.
   - A change to what the host runs raises it above the base branch's: `src/`,
     `sql/`, `scripts/`, `etc/` or `pyproject.toml`, less the repository's own
     tooling (`scripts/check_*.py`, `scripts/release.sh`) and `etc/fafnirrc` and
     `etc/crontab.example`, which are documentation. A pull request that changes
     only docs, tests or CI keeps the version, and its merge releases nothing.
   - A pull request that adds a migration raises the minor version at least (below).
3. **The merge publishes it.** On each push to `main`, `.github/workflows/release.yml`
   reads `__version__`. If GitHub has no release of it, the workflow installs the
   commit as the host does. It checks that the source, the distribution metadata
   and all four CLIs say the number, then creates the tag `vX.Y.Z` at that commit
   and the GitHub release. The notes open with the deploy steps this release needs:
   `pip install -e` when `pyproject.toml` changed, and `fafnir db migrate` with the
   migrations by name. GitHub's list of the merged pull requests follows. A push
   that leaves the version as released finds nothing to do, in seconds. A run that
   failed can be run again from the Actions tab (`release`, "Run workflow", on
   `main`).

Never move or delete a pushed tag: a checkout that already has it will not pick up
a moved one. Fix forward with the next version.

**A migration is not a patch.** Each migration is an operator step after the pull
([Deploying it](#deploying-it)), so the number has to say one is there. A pull
request that adds one and raises only the patch number fails the gate, and
`release.sh patch` refuses it; `minor` is the usual answer ([Choosing the
number](#choosing-the-number)). A migration that only fixes (an index, a
constraint) and adds nothing a reader sees can say so with a line
`-- release: patch` in its `.up.sql`. When every migration a pull request adds says
so, a patch passes. That line replaces `release.sh --allow-patch`. v3.1.1, v3.1.2
and v3.1.8 each shipped a migration as a patch before the script checked.

**Two pull requests can claim the same numbers.** Each is checked against `main`
as it was when its CI ran, so two that each take the next migration and the next
version both pass, and the second to merge leaves `main` with a duplicate. That
happened on 2026-12-06: #382 (`0056_panel_bars`) merged and was released as
3.23.0, then #379 (`0056_indicators`, also 3.23.0) merged after it and was never
released. The runner applied both files and recorded one, so the other read as
drift ever after. Discovery now refuses a duplicated migration number
(`fafnir.db.migrate.discover_migrations`), and 3.24.0 moved the unreleased file to
0057, with an entry in `RENUMBERED` so a database that recorded it as 0056
converges. Claim the numbers when you merge: rebase on `main` just before merging,
and renumber the one no release carries.

## Deploying it

```bash
sudo -u fafnir -H git -C /opt/fafnir pull
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir --version
```

That is the whole upgrade for a version that changes only Python. Two cases need
more:

- **Dependencies changed** (`pyproject.toml` gained or moved a requirement) —
  `sudo -u fafnir -H /opt/fafnir/.venv/bin/pip install -e /opt/fafnir` as well.
- **Migrations were added** (`sql/migrations/` gained a file) — apply them:
  `sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir db migrate`. The agent runs it
  only on the owner's authorization, one migration, once a dump newer than the
  last night exists (level B, ADR 0010).

Check the timers survived it — `scripts/monitor.sh` — and that the next nightly ran.

### The agent deploys a released tag

The operations agent deploys through the root-owned wrapper (ADR 0010, amendment
2026-12-21 (2); [agent.md](agent.md), step 4), on the owner's authorization for that
deploy (its permission hook asks):

```bash
H=/usr/local/sbin/fafnir-host
$H --show deploy fafnir v3.76.0       # the steps; runs nothing
$H deploy fafnir v3.76.0              # fafnir | fu | norn | dismal
```

It installs a tag on `origin/main` and nothing else, refuses a checkout with
uncommitted changes and waits while any `fafnir-*` unit runs (exit 75), holds the
backfill lock, and stops at the first step that fails. For fafnir it fast-forwards
the checkout to the tag, reinstalls it, and reinstalls it into fu's and norn's
environments (their duk); for fu, norn and dismal it checks the tag out and
installs it as the sections below do, and a dismal tag must be the one fafnir pins.
It never migrates: a release with a migration is a second authorization, `fafnir db
migrate`, after the deploy. The checks after a fu or norn deploy (the production
version's hash) are the agent's to run, as below.

### Upgrade notes

**v3.98.1** changes how a fund's positions are tied to issuers (ADR 0045 §5). Where
holdings are loaded, write them again once after the pull: `sudo -u fafnir -H
/opt/fafnir/.venv/bin/fafnir ingest holdings --rebuild`. It reads the filings already
landed, nothing from EDGAR, and takes minutes. No migration.

**v3.98.0** adds migration `0079_hand_loaded_funds` (three empty tables and two views) and
the `fafnir fund` commands: mutual funds loaded by hand. Apply it after the pull: `sudo -u
fafnir -H /opt/fafnir/.venv/bin/fafnir db migrate`. It is quick, and nothing in the nightly
changes. Then add the funds
([operations](operations.md#mutual-funds-loaded-by-hand)). The permission hook
(`scripts/agent_permission_hook.py`) classifies the new commands: reinstall it as
[agent.md](agent.md) says.

**v3.96.0** adds migration `0077_short_interest`: the archive of FINRA's short interest
files (two empty tables, three views, two functions, and a small index on
`core.symbol_xref`), and a nightly step that fills it. Apply it after the pull, outside
the nightly window: `sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir db migrate`. It is
quick. Until it is applied the nightly's step fails and warns, and the night goes on.
Then load the history, two minutes and 0.9 GB
([operations](operations.md#the-short-interest-archive)); a night that finds the archive
empty loads it itself. The permission hook (`scripts/agent_permission_hook.py`) classifies
the new command as routine: reinstall it as [agent.md](agent.md) says.

**v3.86.0** holds SF1 share corrections of 5× or more (#515). A vendor correction of
a filed version that moves a held share count 5× or more either way keeps the held
count, writes the row's other values and flags `fundamentals_share_correction_held`
(warn); `ingest fundamentals --allow-share-corrections --symbols ...` writes the
vendor's count where it is the right one. `ingest fundamentals --restore-shares`
puts back a count that a correction written before the hold replaced, from the run
that loaded it. No migration. After the deploy, the first repair is Time Warner's
FY2003 cover count, which SF1's nightly of 2026-12-04 (run 1864) set to
80,000,000,001 where the 10-K says 4,381,685,546:

```bash
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir ingest fundamentals --restore-shares \
    --symbols TWX --fiscal-date 2003-12-31 --from-run 491 \
    --column shares_outstanding --note "<the 10-K cover>" --dry-run
```

It should print two counts (the annual and the quarterly rows),
80000000001.0000 -> 4381685547.0000.

**v3.85.0** adds the `market_cap_jump` check (#515) to `dq run`: a session whose
market cap moved x2 or more beyond its total return, either way, with the cap $1bn or
more on one side. It reads only the securities with a new balance sheet, share
factor or split in the 10 days to the latest bar. On the ten days to 2026-12-24 it
would have flagged none (17 jumps, all under $1bn); over history it finds Time
Warner's 2004 count, the reverse splits folded into spin factors and Symantec's
fabricated splits. No migration. Its key is the last of `run_all`'s.

**v3.84.1** bounds the memory of the nightly's factor re-check (`dq run`). It
judged every run loaded in the last 7 days as one span per model, reading that
span's whole exposure series at once; after the 28-year `us_equity_v1.4` history
loaded on 2026-12-25 that was 38 million rows, and `fafnir-dq` stopped at its
1200M memory limit on the night of 2026-12-25 with nothing written, the SQL checks
included. The re-check now judges one calendar year at a time, and only the years a
recent run reaches (`recheck_spans`); what crosses a year is judged from the stored
series before it, as at any run's first session. A night within one year keeps its
span and its flags' keys. No migration. After the deploy, run the night's DQ step
again (`fafnir-host night dq`).

**v3.82.1** fixes `factor_industry_constraint`, which refused a run over a
delisting return carried into a regression after its security left the coverage
universe (fu ADR 0003, finding C1): fu regresses it with the security's last
cross-section row, and the check looked only for an industry on the session before,
where the security had no row or only its exit row. The check now reads such a row,
when its return is imputed, with the security's last industry in the run or in the
stored file before it. No migration. A run it refused can be loaded as it was:
the `us_equity_v1.4` history (2001 onward) was held on 122 of these.

**v3.95.0** adds migration `0076_fund_holdings`, `fafnir ingest holdings` and
`fafnir holdings` ([ADR 0045](adr/0045-fund-holdings-from-nport.md)). The migration is
additive and every table starts empty. Nothing loads until the operator lists the
funds and runs the one-quarter trial
([operations.md](operations.md#the-one-quarter-trial)); the nightly is unchanged.

**v3.89.0** adds migration `0075_composite_value_view_join`: one join condition in
`mart.v_indicator_composite_value`, so an as-of read of a composite uses the vintage
index (about a minute per date for `EI_COINCIDENT` before it). No row and no column
changes. Apply it after the pull, outside the nightly window: `sudo -u fafnir -H
/opt/fafnir/.venv/bin/fafnir db migrate`. It is quick, but it waits for a running read
of the view to end: stop a regime backfill first. Until it is applied reads are slow,
never wrong.

**v3.87.0** adds migration `0074_share_factor_zero_unknown`: SF1's share factor of
0.0 (an ADR's ratio below its precision) reads as unknown, so its market cap is NULL
instead of the ADR's price times the ordinary count (15 securities, caps up to
$19.3tn). It replaces three mart objects (`mart.fn_daily_market_cap`,
`mart.v_security_attributes`, `mart.fn_fundamental_panel`) and changes no row. Apply
it after the pull, outside the nightly window: `sudo -u fafnir -H
/opt/fafnir/.venv/bin/fafnir db migrate`, then `fafnir db refresh-marts` (or let the
night refresh them). None of the 15 is in the factor model's estimation universe, so
no factor history needs recomputing.

**v3.82.0** adds migration `0073_security_cik_change` and `fafnir security set-cik`,
which corrects a security's master CIK and records it; the FMP security-master load
and a cross-vendor merge then keep it. Apply the migration after the pull, outside
the nightly window: `sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir db migrate`. It
creates one empty table and takes no lock on an existing one, so it is quick.
Until it is applied, `security set-cik` refuses and the loaders write the CIK as
before. The permission hook (`scripts/agent_permission_hook.py`) classifies the new
command as a write: reinstall it as [agent.md](agent.md) says.

**v3.80.1** fixes `security merge`, which failed at its last statement on a victim
with a SIC classification history (a foreign-key violation, nothing committed). It
now moves the victim's classification where the survivor has none for the scheme,
drops its attribute snapshots, and refuses a victim the forecast store names. No
migration. A merge that failed this way can be run again as it was.

**v3.80.0** (#491) changes how the SF1 loader treats share counts under a deep reverse
split: it never writes SF1's 0 over a count, keeps a count within the recovery's
resolution, and stores NULL for a 0 on a first load. No migration. The counts loads
before it stored as 0 stay until the repair, by hand and once, on an approved plan
(dry run first; it prints every count):

```bash
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir ingest fundamentals --zero-shares --dry-run
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir ingest fundamentals --zero-shares --yes
```

The materialized marts (`mart.fundamental_panel`, `security_fundamentals_latest`,
`security_latest`) take the restored counts at the next `fafnir db refresh-marts`, which
the nightly runs; `mart.fn_daily_market_cap` reads the statements live.

**v3.74.0** adds migration `0072_security_price_span` (#473). Apply it outside the
nightly window, after the pull:
`sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir db migrate`.
- It holds a SHARE ROW EXCLUSIVE lock on `core.daily_price` while it builds
  `core.security_price_span` from every bar (about 86 million): reads go on, writes
  wait. It also builds an index on `core.income_statement`, whose writes wait for it.
  Expect minutes, not seconds.
- Afterwards `mart.v_security_lifecycle` reads the stored span: same rows, and duk's
  universe read no longer probes every price partition for each security. Check
  with `sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir db price-span`, which should
  print "Price span agrees with the bars." The views are read live, so the API needs
  no restart for them.

**v1.5.0** adds migration `0028_labels_and_override_reasons`: the operator applies it
(`fafnir db migrate`) after the pull. It adds `ops.operator_override.reason`
(existing rows become `data_error`), `ops.data_quality_flag.judgement_basis` (marking
the closures whose note says they were closed by rule as `by_rule`: an UPDATE over the
closed flags, seconds on a queue of a million rows), and the table `ops.dq_label`.
`fafnir_ops` reads and `fafnir_ingest` writes the new table through the default
privileges of 0001 and 0021, as for every `ops` table. Until it is applied, every
command that reads the new columns fails; the nightly price load does not need it.

After it, by hand and once (dry run first; each is an operator-record edit an agent
may run on an explicit yes):

```bash
fafnir override set-reason --security-id 809739 --target daily_price \
    --reason out_of_scope -m "CELG-RI removed for scope 2026-10-14, not a data error" --dry-run
fafnir dq label import hand-20261015.jsonl --verified --dry-run
```

The release also changes what the nightly writes: a vendor restatement beyond
`[prices] restatement_max_ratio` / `restatement_max_volume_ratio` is now kept out and
flagged `price_restatement_conflict` instead of stored (doc/ingestion.md), and the
delisting sweep lands its payload. `fafnir source vendor-gaps` has a section in the
nightly report.

## Which dorq

fafnir runs a dorq binary (`[dq] dorq_path`) and reads its output, so its code is
written against a dorq release. `DORQ_MIN_VERSION` in `src/fafnir/dq/dorq.py` is
the oldest it runs: every run reads `dorq --version` first and refuses an older
binary before it exports a row, and `fafnir status` marks one (`TOO OLD`).
[doc/dorq.md](dorq.md#install) installs a release at or above it, and
`test/fafnir/test_dorq_version.py` fails when the two disagree.

The minimum moves in the pull request that first reads a newer dorq's output, in
lockstep with that dorq release (dorq's CONTRIBUTING.md, "Callers move in
lockstep"): raise `DORQ_MIN_VERSION`, move the `version=` in doc/dorq.md's install
steps, and add an upgrade note here, since the operator installs the new dorq
before pulling the fafnir release that needs it.

dorq reports `X.Y.Z` only from its tagged release. A build of anything else (a
branch, or its main past a release) reports `X.Y.Z-dev`, and so does every flag it
writes
(`detail.dorq.version`). fafnir runs such a build when `X.Y.Z` meets the minimum,
with a warning in the log and `a development build, not a release` in `fafnir
status`. An audit cycle or a shadow night that names a `-dev` version did not run a
published dorq; the efficacy plan's measurements run releases.

## Deploying fu

The nightly factor step runs `fu`, a separate release (rtrimble13/fu). It lives
beside fafnir in the same shape: a checkout of the released tag at `/opt/fu`,
owned by `fafnir`, with its own virtual environment and an editable install, so
`fu` reads the commit it records in every manifest from the checkout (fu's
`code_version`; a checkout with uncommitted changes is refused, and so is one git
calls of dubious ownership, which is why `fafnir` owns it).

```bash
# once
sudo install -d -o fafnir -g fafnir /opt/fu
sudo -u fafnir -H git clone https://github.com/rtrimble13/fu /opt/fu
sudo -u fafnir -H python3 -m venv /opt/fu/.venv

# each release
sudo -u fafnir -H git -C /opt/fu fetch --tags
sudo -u fafnir -H git -C /opt/fu checkout vX.Y.Z
sudo -u fafnir -H /opt/fu/.venv/bin/pip install -e /opt/fu
sudo -u fafnir -H /opt/fu/.venv/bin/fu --version
```

`duk` is not a dependency fu installs: fu reads the warehouse through the duk of
the fafnir installed in its environment, so the same `pip install -e` also takes
`/opt/fafnir` (`/opt/fu/.venv/bin/pip install -e /opt/fafnir`) whenever fafnir is
upgraded. fu checks the fafnir version it needs when it starts a read.

**Then check that the deployed fu computes the production version.** A fu release
that changes any output is a new model version (ADR 0026 §5), and the nightly
refuses to compute when the two differ, so check before the night does:

```bash
sudo -u fafnir -H /opt/fu/.venv/bin/fu --format json registry export \
    --sic-map <fu_sic_map> --industry-map <fu_industry_map> [--config <fu_config>] \
    [--model-file <fu_model_file>] \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["model"], d["config_hash"])'
sudo -u fafnir -H /opt/fafnir/.venv/bin/duk factor models --json \
    | python3 -c 'import json,sys; p=json.load(sys.stdin)["provenance"]; print(p)'
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir factor nightly --dry-run
```

The model and hash `fu registry export` prints must be the production version's
(`duk factor models` names it and its `config_hash`). If they differ, the release
computes a different model: keep the previous fu tag for the nightly until the new
version is published, backfilled and promoted ([operations.md](operations.md#a-new-model-version)).
A fu release that changes no output (a fix to a command, a faster read) keeps the
hash, and deploying it is the whole step.

## Deploying norn

The nightly forecast step runs `norn`, a separate release (rtrimble13/norn), in the
same shape as fu: a checkout of the released tag owned by `fafnir`, with its own
virtual environment and an editable install, so every manifest records the commit
norn ran (a checkout with uncommitted changes is refused for a daily or backfill
run). It lives at `/opt/norn`, beside fafnir and fu; `[forecast] norn_bin` defaults
to its `.venv/bin/norn`. Its state, working files, artifacts and outputs are on the
data volume (`/mnt/fafnir-data/norn-state`, `norn-work`, `forecast`,
`forecast-artifacts`, `forecast-dq`), never the root disk (ADR 0043 §1 and §7, as
amended 2026-12-18: the owner kept the checkout at `/opt/norn`).

```bash
# once
sudo install -d -o fafnir -g fafnir -m 0755 /opt/norn
sudo -u fafnir -H git clone https://github.com/rtrimble13/norn /opt/norn
sudo -u fafnir -H env PREFIX=/opt/norn/.venv LINK_DIR= \
    /opt/norn/scripts/install.sh

# each release
sudo -u fafnir -H git -C /opt/norn fetch --tags
sudo -u fafnir -H git -C /opt/norn checkout vX.Y.Z
sudo -u fafnir -H env PREFIX=/opt/norn/.venv LINK_DIR= \
    /opt/norn/scripts/install.sh
sudo -u fafnir -H /opt/norn/.venv/bin/norn --version
```

norn reads the warehouse through `duk`, from the fafnir installed in its environment,
so `/opt/norn/.venv/bin/pip install -e /opt/fafnir` follows every fafnir
upgrade. It connects as `norn_app` (`[forecast] norn_dsn`, or `FAFNIR_NORN_DSN` in
`/etc/fafnir/fafnir.env`), a read-only member of `fafnir_app`.

**Then check that the deployed norn computes each production version.** A norn
release that changes any output is a new model version (norn ADR 0008), and the
nightly refuses to compute when the two differ (`norn_config_mismatch`, exit 3):

```bash
N=/opt/norn/.venv/bin/norn
sudo -u fafnir -H $N --format json registry export --model us_vol_v1@1 --out /tmp/r.json \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["model"], d["config_hash"])'
sudo -u fafnir -H /opt/fafnir/.venv/bin/duk forecast models --status production
sudo -u fafnir -H /opt/fafnir/.venv/bin/fafnir forecast nightly --dry-run
```

The model and hash `norn registry export` prints must be the production version's
(`duk forecast models` names it and its `config_hash`). If they differ, keep the
previous norn tag for the nightly until the new version is published, backfilled and
promoted ([operations.md](operations.md#a-new-forecast-model-version)). A release
that changes no output keeps every hash, and deploying it is the whole step. The
pinned `arch`, NumPy and SciPy are part of norn's release; upgrading them is a new
model version and the owner's decision.

## Deploying dismal

The rates and indicator loads run `dismal` (rtrimble13/dismal; ADR 0027, ADR 0035),
in the same shape as fu and norn: a checkout of the released tag at `/opt/dismal`,
owned by `fafnir`, with its own virtual environment and an editable install.
`/usr/local/bin/dismal` links to it, and `[fred] dismal_path` (or
`FAFNIR_DISMAL_PATH`) can name it instead.

**The tag is the one fafnir pins, not the newest.** fafnir is written against one
dismal release (`fafnir.sources.dismal.DISMAL_RELEASE`). It validates dismal's
contract documents against that release's schemas, vendored in
`src/fafnir/indicators/schemas/`, and refuses a contract version it does not know
before writing anything. A newer dismal waits for the fafnir release that names it;
deploy that fafnir first, then this.

```bash
# once
sudo install -d -o fafnir -g fafnir -m 0755 /opt/dismal
sudo -u fafnir -H git clone https://github.com/rtrimble13/dismal /opt/dismal
sudo -u fafnir -H python3 -m venv /opt/dismal/.venv
sudo ln -sf /opt/dismal/.venv/bin/dismal /usr/local/bin/dismal

# each release: the tag fafnir pins
grep '^DISMAL_RELEASE' /opt/fafnir/src/fafnir/sources/dismal.py    # e.g. "0.2.2"
sudo -u fafnir -H git -C /opt/dismal fetch --tags
sudo -u fafnir -H git -C /opt/dismal checkout vX.Y.Z
sudo -u fafnir -H /opt/dismal/.venv/bin/pip install -e /opt/dismal
sudo -u fafnir -H dismal --version
```

dismal reads no warehouse, so unlike fu and norn its environment does not take
`/opt/fafnir` when fafnir is upgraded.

**A host installed before 2026-12-20** has dismal as a plain `pip install
git+https://…@v0.2.1` into `/opt/dismal/.venv`, with no checkout. Turn it into the
checkout once. This keeps the venv and the link; `.venv` is in dismal's
`.gitignore`.

```bash
sudo -u fafnir -H git -C /opt/dismal init -q
sudo -u fafnir -H git -C /opt/dismal remote add origin https://github.com/rtrimble13/dismal
sudo -u fafnir -H git -C /opt/dismal fetch -q --tags origin
sudo -u fafnir -H git -C /opt/dismal checkout -q v0.2.2
sudo -u fafnir -H /opt/dismal/.venv/bin/pip install -e /opt/dismal
sudo -u fafnir -H dismal --version
```

## Which number to trust

`fafnir --version` reads the source constant, so it is right the moment the pull
lands. Two other numbers can disagree with it, and both are answering a different
question:

| What you ran | What it tells you |
|---|---|
| `fafnir --version` | what the **code on disk** says. Correct after a bare `git pull`. |
| `git -C /opt/fafnir describe --tags` | which **commit** is checked out — `v0.2.0`, or `v0.2.0-3-gabc1234` if it is ahead of the tag |
| `pip show fafnir` | what pip recorded at the **last install**. Lags a pull until you reinstall. |

`describe` is the honest answer to "is the host on a release, or on something
in between?". A `-3-g…` suffix means three commits past the tag: not a release.

The `v` lives on the tag only. `fafnir.__version__` is `0.2.0`; the tag naming
that commit is `v0.2.0`. Python packaging metadata carries no prefix, and mixing
the two is how a version comparison silently stops working.

## Where the number lives

One place: `__version__` in `src/fafnir/__init__.py`.

`fafnir_mcp`, `fafnir_api` and `duk` re-export it, and `pyproject.toml` reads it through
`[tool.setuptools.dynamic]`, so the distribution metadata cannot drift from the
source. `test/fafnir/test_version.py` asserts each of those links, including that
no second `__version__` literal has appeared anywhere in `src/`.

This was not always so. Four places carried the number and had already drifted —
`duk` said `1.1.0` while everything else said `0.1.0`, and this documentation
pinned both as expected output. Nothing noticed, because nothing looked.
[ADR 0011](adr/0011-versioning.md) records why the number is a source constant
rather than derived from the git tag.

## What CI enforces

- **Every push:** `test/fafnir/test_version.py` runs in the normal suite, so a
  reintroduced literal or a broken pyproject link fails a pull request.
- **Every pull request:** the `version` workflow (`scripts/check_version.py`)
  holds the version to the rules in [How a release happens](#how-a-release-happens).
- **Every push to main:** the `release` workflow publishes a version that has no
  release yet. First it installs the commit and refuses if the code, the metadata
  or any of the four CLIs disagrees with the number. A tag already there (pushed by
  hand) on another commit stops it too.

## Choosing the number

No changelog, no conventional-commit parsing — the commit messages in this
repository are prose that explains the production evidence for a change, and they
are worth more than a machine-readable prefix. Judge the bump by what a reader of
`git log` would call it:

- **patch** — a fix that changes no interface and no stored data.
- **minor** — a new command, flag or check; a loader that now writes something it
  did not before.
- **major** — anything that makes an existing invocation, a stored column, or a
  downstream read mean something different.

A migration is not automatically a major: adding a table is `minor`, changing what
an existing column means is `major`.
