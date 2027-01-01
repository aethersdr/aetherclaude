# AetherClaude

Autonomous GitHub issue triage agent for [AetherSDR](https://github.com/aethersdr/AetherSDR) —
a security-first AI coding agent that triages issues, implements fixes, reviews
community PRs, detects duplicates, explains CI failures, and compiles release notes.

## What it does

Runs on a local machine, triggered by GitHub webhooks in real time; there is
no timer, so every run starts from a webhook. The dashboard raises an alert
when the tunnel stops delivering webhooks. Each cycle:

1. Detects issue state from a SQLite action log
2. Triages new issues (Claude Code with the AetherSDR CLAUDE.md in context)
3. Posts analysis, requests missing info, or transitions to implementation
4. Implements fixes in a clean git worktree, runs validation, creates a PR
5. Reviews incoming community PRs for actionable defects and project requirements
6. Localizes candidate vulnerabilities with a local Cisco Foundation AI model
   (Antares-1B) and confirms them under sanitizers before feeding the fixer
7. Auto-closes zero-effort submissions
8. Logs every run to Galileo and scores its own triage/implement/review
   quality against curated datasets (the "is the agent any good?" layer)

## Claude model and PR review findings

All Claude invocation paths explicitly select `claude-opus-5-6`: the main
orchestrator (triage, implementation, reviews, CI explanations, duplicate
checks, mentions, and security-audit passes), batch and stale triage,
release notes, evaluation, and codegraph document extraction. All of them
pass `--effort low`. The read-only security-audit subagent
inherits the invoking model. Opus 5.6 is tested with Claude Code 2.1.346
(`claude --version`); 2.1.354 is the first release that lists it.

The review prompt requires a concrete consequence, evidence at the PR head,
and an actionable correction for each finding. Verification limits are
disclosed separately, and an empty non-blocking findings section is omitted.
Code-supported defects and explicit project requirements still qualify.

`config/model-pricing.json` holds the rates for all 23 models on
[Anthropic's price list](https://platform.claude.com/docs/en/about-claude/pricing),
verified December 22, 2026, and for the delisted Haiku 3.5; `bin/bot-cost.py` and `bin/tetragon-dashboard.py`
both read it through `bin/model_pricing.py`, so a price change is one edit.
They use standard input, output, cached-read, and one-hour cache-write rates,
including legacy model snapshots. Older dated transcript IDs resolve to their model's rate;
any other unknown model is priced as Opus 5.6. Claude Code writes one
transcript line per content block, each repeating the response's usage, so
each response is counted once by its message ID.

Haiku 5.5's higher rate applies only when a request exceeds 100,000 input
tokens, counting uncached input, cache reads, and cache writes. Each request
is priced before session/cycle totals are summed, including mixed-model
sessions. Output tokens do not determine the tier. The footer model comes
from the session transcript. These are standard API-equivalent estimates,
excluding fast mode, batch discounts, and regional premiums; the dashboard
also tracks the agent's Max subscription.

Before deploying, check the runner version and compare reviews of the same
PR under both models for useful findings, irrelevant suggestions, tokens,
and runtime. Merging to `main` deploys the change to the Linux host; a PR
branch does not.

Run `python3 tests/test_review_model_and_pricing.py` for offline checks of
model selection, tool arguments, per-token pricing, and transcript footers.

## Security architecture

Every agent run is wrapped in multiple enforcement layers:

- **pf firewall** — `aetherclaude` UID can only reach GitHub, Anthropic,
  Cloudflare tunnel, and telemetry endpoints. Everything else dropped.
- **tinyproxy** — HTTP proxy with domain allowlist
- **Cisco DefenseClaw CodeGuard** — static analysis of every changed file
  before a PR is pushed (blocks HIGH/CRITICAL findings)
- **Cisco MCP Scanner** — YARA + prompt-defense scan of MCP tool declarations
- **Cisco Skill Scanner** — blocks injected `.claude/` skills in the workspace
- **Validation gate** — blocks modifications to `.github/`, `Dockerfile`, and
  other protected paths
- **DB-driven state machine** — no "proceeding with best judgment" bypass;
  issues in `waiting` state stay there until user replies or 7 days elapse
- **Tetragon** (eBPF observability) — records every tool invocation
- **Token scrubbing** — session JSONL files are scanned on every run for
  `ghs_`, `ghp_`, `github_pat_`, `sk-ant-`, and Galileo key leaks

## Vulnerability detection (Antares · Cisco Cyber AI Foundry pipeline)

Beyond containing the agent, AetherClaude hunts for vulnerabilities in the
*target* code, mirroring Cisco's Cyber AI Foundry evaluation pipeline
(Cartographer → Detector → Validator → Patcher). Everything runs locally — the model never leaves the box.

- **Cartographer** — `bin/codegraph-cartographer.py` turns the clangd/libclang
  code graph into a repo-context pack and a per-CWE **security overlay** (tagged
  buffer/alloc/deserialize/cmd-exec sites). It seeds the Detector and grounds
  `implement-fix`; browse it at `/cartographer`.
- **Detector — Antares-1B** — Cisco Foundation AI's
  [Antares-1B](https://huggingface.co/fdtn-ai/antares-1b) (IBM Granite 4.0,
  Apache 2.0) served locally via Ollama on loopback. On **every issue and PR**
  it explores the repo in a **read-only allowlist-jail sandbox** (`grep`/`find`/
  `cat`/`ls`/`head`/… + pipes, no writes or exec — red-teamed), seeded by the
  Cartographer overlay, and localizes candidate vulnerable files. The model
  explores a snapshot of the tracked files, never the checkout itself. It
  feeds candidates into the fixer and the dashboard, posts an advisory comment
  only when the issue named a CWE or the Validator confirms the finding, and
  is fully fail-open (`bin/antares-detector.py`).
- **Validator** — for files with a harness, `bin/validate-finding.sh` /
  `bin/fuzz-finding.sh` build the localized code under **AddressSanitizer +
  UndefinedBehaviorSanitizer** (and **libFuzzer**) against crafted/generated
  input, turning a speculative finding into ground truth (`CONFIRMED` /
  `UNCONFIRMED`) with a reproducer — it caught a real signed-overflow in the
  ADIF parser this way. Wired into the orchestrator after the Detector.
- **Nightly sweep** — `bin/antares-sweep.sh` (02:00 PT) runs the Detector across
  ~20 CWE categories × 3 passes, unions the candidates by confidence, fuzz-
  validates the ones with a harness, and writes a ranked report.

Findings surface as GitHub advisory comments and on the dashboard's
**Antares Detector** scanner panel (Ops view).

## Debug builds

On the Linux host every AetherSDR change is built before it can reach `main`:
each pull request when it is opened or updated, and each of the agent's own fixes
before its PR exists. A build is Debug with AddressSanitizer and
UndefinedBehaviorSanitizer, uses Ninja and ccache, and runs the whole test suite.

- **What is built** is the change merged with `main`. `main` itself is built
  after it moves (`ac-build.timer`), and a change answers only for compile
  errors and for tests that pass on `main`.
- **Pull requests** (`bin/build_check.py`): the reviewer gets the report, and a
  failure is posted as one comment that later pushes update.
- **The agent's fixes**: Claude gets up to two rounds to repair a failure. A fix
  that still fails is not pushed, and the issue gets the report.
- **Sandbox** (`ac-check@.service`): a separate account without a network. It
  reads `main`'s compiler cache and cannot change it. Each PR also keeps a cache of
  its own, so a new push recompiles only what it affects.
- **Who broke `main`** (`bin/break_finder.py`): pushes close together can share
  one Full Suite run. The commits in between are then built here, and the
  leaderboard charges a PR only if the failure is absent just before its commit
  and present at it, in two test runs each.
- **Job slots** (`ac-jobserver.service`): up to three builds run at the same time,
  and all Ninja and make builds on the host share one pool of slots.

```bash
journalctl -u 'ac-check@*' -u ac-build     # what was built, and the outcome
ls /var/lib/ac-check/pr-123                # logs and result.json of one PR
```

## Evaluation (Galileo)

Enforcement proves a run stayed *contained*; evaluation measures whether it was
*good*. Every Claude invocation is logged to [Galileo](https://galileo.ai) as a
trace, and the three flows are scored against datasets built from our own action
history:

- **Trace path** — the sandboxed agent never touches Galileo. `run_claude` POSTs
  a compact record to the dashboard over localhost (`/api/eval-ingest`); only the
  trusted dashboard holds `GALILEO_API_KEY` and forwards the trace (through
  tinyproxy). The agent shares that proxy allowlist, so the boundary is the
  credential it lacks, not the network path — without `GALILEO_API_KEY` a reachable
  Galileo host grants it nothing.
- **Scorecard** — `bin/build-eval-datasets.py` curates triage / implement / review
  cases (incl. a known stale-code regression); `bin/run-eval.sh` scores the flows
  and publishes per-flow results to Galileo and the dashboard's **Eval panel**,
  each run deep-linking to the Agent Walk swimlane and its Galileo trace.
- **Operator skills** — the pinned, scanner-vetted `eval-*` skill pack
  (`.claude/skills/PROVENANCE.md`) drives interactive fetch / measure / diagnose.

## Repository layout

```
bin/             Scripts executed by the agent
skills/          Claude Code prompt templates (triage, implement, review, …)
tools/validator/ Antares Validator harnesses + ADIF corpus (sanitizer testbed)
config/
  launchd/       macOS service definitions
  antares/       Antares-1B Ollama Modelfile + model-import doc
  pf/            firewall anchor
  cloudflared/   tunnel config (no credentials)
  systemd/       Linux service definitions
scripts/
  deploy.sh      pull + restart on a Mac host
```

Copy `.env.example` to `~/.env` and fill in the two values to bootstrap.

## Deploying

Changes reach `main` through pull requests. On the Linux host, `ac-deploy.timer`
checks `main` every two minutes and runs the installed `bin/ac-deploy.py`. It
applies a commit that is signed by an accepted key and descends from the live
revision, after the tests pass in a sandbox without network access. If a health
check that passed before the change fails after it, the previous version is put
back and the dashboard raises an alert.

```bash
systemctl start ac-deploy          # check now
journalctl -u ac-deploy            # what it did
python3 -I /usr/local/lib/aetherclaude/ac-deploy.py --dry-run   # as root: plan only
```

New units are installed but not enabled.

The dashboard's Batch Triage button and the admin console need a passkey. To add
one, run `sudo python3 -I /usr/local/lib/aetherclaude/dispatch.py --add-passkey NAME`
on the host. It prints an invitation code for that person, who enters it at
`/admin` under **Add a passkey**; then type the code their browser shows. An
invitation is good for one passkey and 15 minutes. `--list-passkeys` shows the
owners and the last use, `--name-passkey ID NAME` records an owner,
`--remove-passkey ID` removes one and ends its sign-ins, and
`--remove-passkeys` removes them all.

The admin console at `/admin` opens only after signing in with an approved
passkey; a sign-in lasts 12 hours, or until the dashboard restarts. It lists AetherSDR's open PRs and starts special
reviews with the same passkeys. The cards at the top count the open PRs, those
needing review (not a draft, no approval, no standing change request), those with
changes requested, and those ready to approve (needing review, checks passed, no
conflicts, no open threads). A PR's row opens to its author, description, activity,
heads and special reviews. A special review ends in an approval or a change
request, posted by the `AetherClaude` account; see `bin/post_review.py`. An
approval also resolves open threads. Three choices are off unless switched on for
the review. One dismisses other people's change requests; without it, a clean
review of a PR with such a request is only a comment. One arms auto-merge,
or merges at once if every required check has already passed, even when an
optional one failed. One lets AetherClaude fix its own small findings when the
review would end in an approval: it edits only files the PR already changes, the
result has to pass a debug build with the tests near the change, and the posting service commits it
to the PR's branch and approves that commit. If any of this fails, the PR is
approved as it was, and the review says why. Each passkey approval covers one PR, commit, model, effort
and all three choices.

What a PR is for and what each reviewer asked for are summarized by a small local
model (`qwen3.5:9b`; install it with `ollama pull qwen3.5:9b`). The dashboard makes
the summaries in the background while at least 24 GB of memory is available, and
keeps each until its text changes. They are only shown, never used in a review. Until there is one, the
console shows the start of the author's description.

Every step is recorded: the run in the Agent Walk like any other, what passkeys
were used for in `/var/log/ac-dispatch/passkey.jsonl`, and what was done on GitHub
in `/var/lib/ac-review-post/audit.jsonl`. The console's audit log shows both files.
Store that account's token on the host once, as root:
`python3 -I /srv/aetherclaude/repo/bin/post_review.py set-token`. Fixing nits on a
contributor's fork needs a second one, a classic token of the same account with only
the `public_repo` scope: the same command with `set-fork-token`.

`ac-mac-ci.service` runs AetherSDR's macOS builds on the maintainers' own Macs
(`macos-backup.yml`) before GitHub gets to them; see `bin/mac_ci.py`. It needs, as root:

- `/etc/aetherclaude/mac-ci/config.json` (the Macs and the runner group; format in
  `config()`) and `known_hosts` beside it, plus a drop-in for the unit with an
  `IPAddressAllow=` for each Mac. A Mac with permanent runners is listed by their
  label instead of an address, and needs neither
- `bin/ac-secrets.sh set mac-ci-ssh-key` and `bin/ac-secrets.sh set mac-ci-token`.
  The token is a fine-grained one for AetherSDR: Actions write, Contents and Pull
  requests read, and the organization's Self-hosted runners write

For CI runs with a `macos-farm` job, the controller checks for offers every
15 seconds. Only a free `aether-mac-farm` slot gets the verified PR merge.
The worker checks that CI selected its run before checkout. CI owns the
60-second pickup window, the verdict and any hosted fallback. A missed
offer is safe. A `check-macos-hosted` job that waits for a Mac or never got one,
on `main` too, goes to a Mac that starts VMs, never to the farm. If a PR passes
there first, the controller ends the wait and CI's `macos-farm` job accepts the
pass when it runs again.

When `macos-backup.yml` changes on `main`, move the `macos-backup` branch to `main`
by hand; the service starts no jobs until then and says so in its log.

DefenseClaw's terminal dashboard, for viewing only:
`ssh -t <host> sudo /srv/aetherclaude/repo/bin/operator-tui.sh`.

### On a Mac host

```bash
git clone https://github.com/aethersdr/aetherclaude.git ~/src/aetherclaude
cd ~/src/aetherclaude
./scripts/deploy.sh
```

The deploy script symlinks `bin/` scripts into `/Users/aetherclaude/bin/`,
copies configs into their system locations, and restarts affected launchd
services.

After later changes to `main`, run `~/src/aetherclaude/scripts/deploy.sh` again.

**Standing up an independent instance against your own repo**? See [docs/SELF-HOSTING.md](docs/SELF-HOSTING.md).

## License

GNU Affero General Public License v3.0 — see [LICENSE](LICENSE).

AGPL-3.0's network copyleft clause matters here: AetherClaude is a hosted
agent that interacts with users over GitHub. Anyone running a modified
version of this code as a hosted service must make their modifications
available to the users they're serving.

---

Part of the [AetherSDR](https://github.com/aethersdr/AetherSDR) project.
Maintained by Jeremy KK7GWY with AI assistance.
