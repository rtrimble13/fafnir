# The daily check

Each morning, or when asked whether last night's forecast step ran:

1. **`fafnir forecast status`.** Read every line:
   - *Price load complete through*: the latest session whose price load is complete.
     If it is older than the last trading day, the price load is the problem
     (fafnir-dba), not the forecast step.
   - *Model NAME@VERSION*: its latest designated origin. It should equal the line
     above; behind means the night stopped, was skipped, or the price load was
     incomplete when it ran. Its breaches are those of its latest promoted run with
     diagnostics (`duk forecast diagnostics --breached`).
   - *Open forecast flags*: by check and severity, `forecast_dorq_*` among them; the
     playbooks in fafnir-dba.
   - *Pending targets*: open, resolved, and **resolvable now** (fu's delisting
     return has arrived). Resolvable targets are rescored by the next night; a count
     that stays above zero after a night means the rescoring did not run (triage).
     `unknown` is never a zero: it says why on a `!!` line.
   - *Last nightly step*: status and exit code; anything but exit 0 is triage.
   - *Store*: files, size and the filesystem's use; at 85% it is a `!!` line
     (operations.md, "Disk pressure in the forecast store").
   - Every line starting `!!` is a problem the monitor's `forecasts` section also
     reports.
2. **The summary**, `/var/log/fafnir/forecast-nightly.json`:
   - `plan.models`: each target's origins, and `catch_up_origins` (stored
     `backfilled`);
   - `plan.notes` (why anything was not computed), `plan.month_end` (a refit night),
     `plan.dq_sweep` (how `fafnir-dq` ended);
   - `runs.<model>.compute` and `.load`;
   - `score.score` (the months scored, the runs read, what loaded), and
     `score.rescore_pending`;
   - `diagnose.breach_count`, `checks`, `retention`, `alerts`.
3. **The unit**: `systemctl show -p Result,ExecMainStatus fafnir-forecasts.service`.
   An exit code here that the summary does not explain (the unit was killed: memory,
   timeout) is a run that wrote no summary; `forecasts.log` says where it stopped,
   and `MemoryMax=2G` and `TimeoutStartSec=30min` are the two limits.

A clean night is: status `loaded` or `nothing_to_do`, exit 0, each production
model's latest origin equal to the last complete price session, no new
error-severity forecast flag, and no resolvable pending target left over.
