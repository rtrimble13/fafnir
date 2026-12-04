# The daily check

Each morning, or when asked whether last night's factor step ran:

1. **`fafnir factor status`.** Read every line:
   - *Price load complete through*: the latest session whose price load is complete.
     If it is older than the last trading day, the price load is the problem
     (fafnir-dba), not the factor step.
   - *Model NAME.VERSION*: its latest session. It should equal the line above. One
     session behind with a successful night is not possible; behind means the night
     stopped, was skipped, or the price load was incomplete when it ran.
   - *breach(es) in its latest run*: read them (`duk factor diagnostics --breached`);
     triage.md says which are a market day and which are a defect.
   - *Open factor flags*: by check and severity; the playbooks in fafnir-dba.
   - *Last nightly step*: status and exit code; anything but exit 0 is triage.
   - *Store*: size and the filesystem's use; at 85% it is a "!!" line (operations.md,
     "Disk pressure in the store").
   - Every line starting `!!` is a problem the monitor also reports.
2. **The summary**, `/var/log/fafnir/factor-nightly.json`: `plan.sessions` (what was
   computed), `plan.notes` (why anything was not), `compute.run_id`, `load.status`,
   `diagnose.breach_count`, `alerts`.
3. **The unit**: `systemctl show -p Result,ExecMainStatus fafnir-factors.service`.
   An exit code here that the summary does not explain (the unit was killed: memory,
   timeout) is a run that wrote no summary; `factors.log` says where it stopped, and
   `MemoryMax=2G` and `TimeoutStartSec=1h` are the two limits.

A clean night is: status `loaded` or `nothing_to_do`, exit 0, the model's latest
session equal to the last complete price session, no new error-severity factor flag.
