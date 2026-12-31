# The standard reports

Three reports on the state of Fafnir's development, each a skill with a fixed
shape, so that the same question gets the same answer whoever asks and wherever.

| Report | Ask for it with | Runs on | Skill | Its evidence |
|---|---|---|---|---|
| **Stand-to**: the server's state and what on it gates each project | "run stand-to" | the host, as the agent user | [`fafnir-stand-to`](../.claude/skills/fafnir-stand-to/SKILL.md) | `scripts/project_facts.py host`, the morning email's evidence, and fixed reads through the MCP tools |
| **Project update**: where each active project stands and what closes it | "run project update" | a cloud session | [`fafnir-project-update`](../.claude/skills/fafnir-project-update/SKILL.md) | `scripts/project_facts.py projects` |
| **Housekeeping**: what on GitHub and in the plans is out of date | "run housekeeping" | a cloud session | [`fafnir-housekeeping`](../.claude/skills/fafnir-housekeeping/SKILL.md) | `scripts/project_facts.py hygiene` |

All three change nothing by themselves. Stand-to proposes a plan for the session
under [fafnir-dba](../.claude/skills/fafnir-dba/SKILL.md)'s rules; Housekeeping
proposes issues to close and a documentation pull request, and acts only on the
owner's yes.

## How they are put together

**Collection is a script; only the summary is the model.** The same design as the
[morning email](nightly_report.md#how-it-is-put-together):
[`scripts/project_facts.py`](../scripts/project_facts.py) fetches a fixed set of
facts and prints them in fixed sections, and the skill has Claude read and summarise
them. Two runs a week apart are comparable, the cost is flat, and a report that
reads wrong can be traced to the evidence it was given. A GitHub read that failed is
printed under COLLECTION with `!!`: it is missing evidence, never an empty list.

**One project list.** [`doc/plans/projects.toml`](plans/projects.toml) names the
active projects: each one's key, master roadmap, repository roadmaps and
repositories, and the rules used to guess the project of an item that is not yet
labelled. All three reports read it, so they agree on what a project is. A new
piece of work enters the reports when its project is added there, in a pull
request. A project that pauses or finishes changes its `state`.

**The host reads GitHub without a token.** So it cannot see a private repository:
`portable`, private since 2026-12-30, and `tb-drafts`. Stand-to lists each one under
COLLECTION as a read that failed (from 3.91.1; before that, it looked like a repository
with nothing open), so read their items in the project update. The other repositories
are public, and
Stand-to reads issues, releases and roadmaps over plain HTTPS, about twenty
requests a run against the sixty an hour GitHub allows without one. The host gets no
GitHub credential: the agent's access stays what [agent.md](agent.md) describes.
Stand-to reads the roadmaps from `main`, not from `/opt/fafnir`, because the
checkout is the deployed version and can be behind.

**The host and GitHub meet through the owner.** Stand-to checks each open
`owner:operator` issue against the warehouse (a migration applied, a timer enabled,
a version deployed) and says which ones look done. The owner closes them. Project
update and Housekeeping then see the same state from the cloud.

## The label contract

Every open issue and pull request in a repository the registry names carries:

- **exactly one `project:<key>` label**, for the project it moves forward
  (`project:factors`, `project:indicators`, `project:forecasts`,
  `project:dorq-efficacy`, `project:portable`, `project:longevity`,
  `project:sops`, `project:blog`, `project:proving`, `project:lookthrough`), or
  `project:none` when it moves no active project forward. No project label means "not
  yet triaged", never "none";
- **`owner:operator`** as well, when the work has to happen on the host: a
  migration, an install, a backfill, a timer, a publication, a review the owner
  holds. This is what both reports call "server work".

Housekeeping lists every item that breaks the contract, with the label the
registry's rules suggest, and every repository missing the labels. Older labels
(`op-forecasts`, `area:indicators`, `milestone:*`) stay; the reports use them only
to suggest a project label.

## The shared section: server work gating progress

Stand-to and Project update both print this section, in this shape, so the list
reads the same from either side.

```markdown
### Server work gating progress

**<project name>**
- <repo>#<n> <title>: <what is needed on the host, one line>. Blocks: <milestone or issue>.
  State: still to do | looks done (<the evidence>), close it | cannot tell (<why>)
- Release not deployed: <repo> <deployed> on the host, <released> released. Blocks: <what needs it>.
```

A project with nothing waiting on the host says "Nothing on the host gates it."
Stand-to fills `State` from the warehouse. Project update cannot see the warehouse,
so it writes `State: see stand-to` unless the issue's own comments settle it.

## Stand-to

On the host, as the agent user, from the checkout:

```bash
python3 /opt/fafnir/scripts/project_facts.py host --registry-from-main --record
```

Once, after the release that brings it (3.73.0) is pulled: add
`"Bash(python3 /opt/fafnir/scripts/project_facts.py host:*)"` to the agent's
`~claude/.claude/settings.json` allow list, as
[`claude-settings.json.example`](../etc/agent/claude-settings.json.example) now has
it, or approve the prompt the first time. The host needs outbound HTTPS to
`api.github.com` and `raw.githubusercontent.com`.

`--record` saves the disk snapshot that the next run measures growth against, in
`~/fafnir-standto/last_disk.json` (`FAFNIR_STANDTO_STATE_DIR` moves it). The
volumes are `/`, `/mnt/fafnir-data` and `/var/backups/fafnir`; `--volume` replaces
them. `df` needs no read access, so the backup volume's usage is visible to the
agent even though the directory is not.

The report's sections: **last night** (each unit and load with its run time against
its usual), **server health** (disk and its growth, database size, migrations),
**DQ** (conditions new since last night, then those already open), **deployed
versus released**, **server work gating progress**, and a **proposed plan for the
session**. The skill has the queries and the rules.

## Project update

In a cloud session with the repositories attached:

```bash
python3 scripts/project_facts.py projects            # merges of the last 7 days
python3 scripts/project_facts.py projects --since-days 14
```

The report's sections: a **summary** line per project, then **per project** what
merged, the next milestone and what is left to close it and the whole project, the
work split into **cloud** and **host**, **server work gating progress**, and
**recommended next steps**. Items with no project label are listed at the end as a
pointer to Housekeeping.

## Housekeeping

```bash
python3 scripts/project_facts.py hygiene              # merges of the last 30 days
```

The evidence: open issues a merged pull request names (a closing keyword first,
since GitHub closes an issue only on a same-repository merge), open issues in a
closed milestone, items breaking the label contract, quiet issues, each roadmap's
status line and the closed issues its open-work lines still name. The report turns
that into **issues to close**, **labels to add**, and **stale text to fix**, each with
its evidence, and a proposed batch. On the owner's yes it closes the issues with a
comment that names the evidence, applies the labels, and opens **one** pull request
for the document fixes (every merge to fafnir's main is a release,
[ADR 0022](adr/0022-every-version-on-main-is-a-release.md), so fixes are batched).

## Running them on a schedule

Project update and Housekeeping need nothing from the host, so they can run as
scheduled cloud tasks in the project, Housekeeping first: for example Mondays at
08:00 and 08:30 Eastern. A scheduled run posts its report and proposes; it never
closes an issue or merges anything without the owner. Stand-to stays on demand,
because it opens a working session on the host.
