# The orchestrator's own account

Installed by `scripts/orchestrator-account.sh on`. The deploy keeps the installed
files current, but never adds or removes one. It moves the
orchestrator (`ac-run@`, `ac-pr-check@`, `ac-break-finder` and the scheduled jobs that
talk to GitHub) from `aetherclaude` to `acorch`. Claude, DefenseClaw and the jobs
that need no GitHub token stay `aetherclaude`.

- `acorch` owns `state`, `workspace`, `worktrees` and `checks/in` on disk.
- `data`, `logs`, `/run/aetherclaude` and the transcripts stay `aetherclaude`'s.
- Each account sees the other's folders through `bin/orchestrator-mounts.sh`.
- Only `acorch` and the dashboard may ask for GitHub tokens or start jobs, and only
  `acorch` may start Claude.

`scripts/orchestrator-account.sh off` reverses all of it.
