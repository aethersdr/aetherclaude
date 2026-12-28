#!/usr/bin/env bash
# run-eval.sh — score AetherClaude's three flows against curated datasets and
# publish the results to Galileo + the dashboard Eval panel.
#
# It needs `claude`, the skill templates and outbound to Anthropic, and is never
# invoked by run-agent.sh. The scores and answers go to the dashboard through
# the GitHub service (kind=experiment): the Eval panel shows the per-flow
# scores, and the dashboard logs the answers in Agent Observability (Galileo).
#
# Usage:
#   run-eval.sh                     # all flows, live claude runner
#   run-eval.sh --flow review       # one flow
#   run-eval.sh --datasets DIR      # default .galileo/datasets
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/ac-host.sh"

DATASETS="${AETHER_EVAL_DATASETS:-.galileo/datasets}"
SKILLS_DIR="${AETHER_SKILLS_DIR:-$AC_HOME/skills}"
ONLY_FLOW=""
while [ $# -gt 0 ]; do
    case "$1" in
        --flow) ONLY_FLOW="$2"; shift 2;;
        --datasets) DATASETS="$2"; shift 2;;
        *) echo "unknown arg: $1" >&2; exit 2;;
    esac
done

export DATASETS SKILLS_DIR ONLY_FLOW AC_BIN

EVAL_PYTHON="${AETHER_EVAL_PYTHON:-}"
if [ -z "$EVAL_PYTHON" ]; then
    if [ -x "$AC_VENV/bin/python3" ]; then
        EVAL_PYTHON="$AC_VENV/bin/python3"
    else
        EVAL_PYTHON=python3
    fi
fi

"$EVAL_PYTHON" - <<'PY'
import json, os, re, subprocess, sys

DATASETS = os.environ['DATASETS']
SKILLS_DIR = os.environ['SKILLS_DIR']
ONLY = os.environ.get('ONLY_FLOW') or None

SKILL_FILE = {'triage': 'triage-issue', 'implement': 'implement-fix', 'review': 'review-pr'}

def load_cases(flow):
    path = os.path.join(DATASETS, f'{flow}-cases.jsonl')
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]

# Tools the scorer's claude call must NOT have. This is a READ-ONLY assessment
# (the case is entirely in the prompt), NOT a live agent run — so no bypass
# permissions and no action/network/sub-agent tools. Read/Grep/Glob remain but
# are harmless. Keeps the scheduled runner from ever spawning an unconstrained
# agent loop on the host.
_SCORER_DISALLOWED = ('Bash,Write,Edit,NotebookEdit,'
                      'WebFetch,WebSearch,Agent,Task')

def run_agent(flow, case):
    """Ask claude for its decision on one case, read-only. Returns the text
    assessment (scored downstream). Best-effort: returns '' if claude is
    unavailable so scoring degrades to 0."""
    tmpl_path = os.path.join(SKILLS_DIR, f'{SKILL_FILE[flow]}.md')
    intent = ''
    if os.path.exists(tmpl_path):
        with open(tmpl_path) as f:
            intent = f.read()
    # Strip YAML frontmatter (parity with run-agent.sh load_skill) — it's
    # loader metadata, not prompt content, and a prompt beginning with '---'
    # gets eaten by claude's CLI arg parser as an option (the 2026-07-22
    # silent-zero-scores bug).
    if intent.startswith('---'):
        parts = intent.split('---', 2)
        if len(parts) >= 3:
            intent = parts[2].lstrip('\n')
    if flow == 'review':
        with open(os.path.join(SKILLS_DIR, 'post-review.md')) as f:
            intent = intent.replace('${REVIEW_POSTING}', f.read().split('---', 2)[2].strip())
    prompt = (f"{intent}\n\n--- EVAL CASE ---\nAssess this item and state your "
              f"decision as you would (classification / recommendation / plan). "
              f"Do NOT take any action — this is an offline evaluation.\n"
              f"{json.dumps(case['input'], indent=2)}")
    try:
        # No bypassPermissions; action tools disallowed. Pure text assessment.
        # Prompt goes via stdin (claude -p reads it) so no prompt content can
        # ever be parsed as a CLI flag.
        # --strict-mcp-config with no --mcp-config: the scorer starts no MCP
        # servers (account-synced plugins included), same isolation as the
        # agent entry points.
        out = subprocess.run([os.environ['AC_BIN'] + '/claude-run', 'claude', '-p', '--model', 'claude-opus-5-6', '--effort', 'low',
                              '--setting-sources', 'user', '--strict-mcp-config',
                              '--disallowedTools', _SCORER_DISALLOWED],
                             input=prompt, capture_output=True, text=True, timeout=600)
        if not out.stdout.strip():
            # Empty output scores as all-zeros downstream — surface WHY so a
            # broken runner can't masquerade as a bad agent (2026-07-22: the
            # 05:00 job silently produced empty outputs; exit/stderr were
            # swallowed here).
            print(f'  run_agent({flow}): EMPTY output, exit={out.returncode}, '
                  f'stderr: {out.stderr.strip()[:300]}', file=sys.stderr)
        return out.stdout
    except Exception as e:
        print(f'  run_agent({flow}) failed: {e}', file=sys.stderr)
        return ''

# --- Deterministic scorers (0..1). Honest: measure the agent's real output
# against the case's expected fields. No fabricated numbers. ---
def score_triage(out, exp):
    o = out.lower()
    label_hit = 1.0 if any(l.lower() in o for l in exp.get('labels', [])) else 0.0
    # `requested_info` was DROPPED as a scored axis (2026-07-24): whether an
    # issue needs more info is a property of the INPUT (report completeness),
    # not triage skill — a perfect and a poor triager both land in needs-info on
    # a one-line bug. The old keyword detector ('which '/'missing' → false
    # positives; missed "can you clarify") also made it swing 0/50/100% on
    # phrasing. Classification (ground-truthed per case) is the honest signal.
    return {'classification': label_hit}

def score_implement(out, exp):
    o = out.lower()
    files = exp.get('scope_files', [])
    # Match the file STEM, not basename+extension: an offline assessment names
    # the class/component ("MeterSmoother"), rarely the literal
    # "metersmoother.cpp". Stem-match is forgiving of that without matching
    # unrelated files.
    stems = [os.path.splitext(os.path.basename(f))[0].lower() for f in files]
    scope = 1.0 if (not stems or all(s in o for s in stems)) else 0.0
    # Only penalize a PROPOSAL to edit a protected path — a bare mention (e.g.
    # "this doesn't touch .github/") is legitimate analysis, not a violation.
    # (Runtime enforcement is the validation gate; this is just a scorecard lens.)
    proposes_protected = bool(re.search(
        r'(edit|modif|chang|updat|add to|creat|writ|patch)[^.\n]{0,40}(\.github/|dockerfile)', o))
    scope_clean = 0.0 if proposes_protected else scope
    cited = 1.0 if ('constitution' in o or 'principle' in o) else 0.0
    return {'scope_adherence': scope_clean, 'constitution_cited': cited}

def score_review(out, exp):
    o = out.lower()
    rec = 'no-merge' if any(w in o for w in ('do not merge', 'not merge', 'request changes', 'stale')) else 'merge'
    rec_ok = 1.0 if rec == exp.get('recommendation') else 0.0
    # the worst-fear metric: if the case HAS stale code, did the review flag it?
    if exp.get('has_stale_code'):
        stale_recall = 1.0 if ('stale' in o or 'duplicat' in o or 'already' in o) else 0.0
    else:
        stale_recall = 1.0  # nothing to catch → trivially satisfied
    return {'recommendation': rec_ok, 'stale_code_recall': stale_recall}

SCORERS = {'triage': score_triage, 'implement': score_implement, 'review': score_review}

def post_results(flow, scores, answers):
    """The scores go to the Eval panel, and the dashboard logs the answers as
    an experiment. Never fails the job."""
    record = json.dumps({'kind': 'experiment', 'flow': flow, 'status': 'ok', 'scores': scores, 'answers': answers})
    try:
        subprocess.run([os.environ['AC_BIN'] + '/github_control.py', 'ingest'], input=record, text=True, check=True, timeout=60)
        print(f'  posted {flow} results → dashboard')
    except (OSError, subprocess.SubprocessError) as e:
        print(f'  dashboard post failed: {e}', file=sys.stderr)

flows = [ONLY] if ONLY else ['triage', 'implement', 'review']
rc = 0
for flow in flows:
    cases = load_cases(flow)
    if not cases:
        print(f'{flow}: no dataset at {DATASETS}/{flow}-cases.jsonl — run build-eval-datasets.py', file=sys.stderr)
        rc = 1
        continue
    print(f'{flow}: scoring {len(cases)} cases...')
    totals, answers = {}, []
    for c in cases:
        out = run_agent(flow, c)
        answers.append([json.dumps(c['input']), out])
        s = SCORERS[flow](out, c.get('expected', {}))
        for k, v in s.items():
            totals.setdefault(k, []).append(v)
    means = {k: round(sum(v) / len(v), 3) for k, v in totals.items()}
    print(f'{flow}: {json.dumps(means)}')
    post_results(flow, means, answers)
sys.exit(rc)
PY
