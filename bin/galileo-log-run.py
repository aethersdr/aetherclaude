#!/usr/bin/env python3
"""galileo-log-run.py — post-run eval-trace emitter (agent side).

Called by run-agent.sh's run_claude() after every Claude Code invocation.
It does NOT talk to Splunk Agent Observability (Galileo) directly — only the
trusted dashboard holds SPLUNK_AO_O11Y_TOKEN. Instead it gives a compact eval
record to the GitHub service, which signs it for the dashboard, and the dashboard
forwards the trace through tinyproxy. The agent shares that proxy allowlist so
it *could* reach the Agent Observability hosts, but without the token it can do
nothing there — the credential, not the network path, is the boundary. See config/pf/com.aetherclaude and the
/api/eval-ingest handler in tetragon-dashboard.py.

Failures are swallowed: eval logging must never block or fail an agent run.

Usage:
  galileo-log-run.py --flow review --ref 2624 --status ok \
      --jsonl /Users/aetherclaude/.claude/projects/-.../abc.jsonl \
      --log /Users/aetherclaude/logs/pr-review-2624-....log
"""
import argparse
import json
import glob
import os
import re
import sys
import time

import github_control


def _first_prompt(path, limit=600):
    """The first user message of a Claude Code transcript (first limit chars)."""
    try:
        with open(path, errors='replace') as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get('type') != 'user':
                    continue
                c = (rec.get('message') or {}).get('content')
                if isinstance(c, list):
                    c = ' '.join(p.get('text', '') for p in c if isinstance(p, dict))
                return (c or '')[:limit]
    except OSError:
        pass
    return ''


def pick_transcript(jsonl, flow, ref, max_age=6 * 3600):
    """The transcript of this run. run-agent.sh passes the newest transcript in
    the session folder, but runs that share a folder (reviews in the main
    workspace) overlap, so the newest can be another run's. Keep it when its
    prompt names this run; else take the newest recent transcript in the same
    folder whose prompt does; else keep what was passed."""
    if not jsonl or not ref:
        return jsonl
    mark = re.compile(rf'reviewing PR #{re.escape(ref)}(?!\d)' if flow == 'review'
                      else rf'#{re.escape(ref)}(?!\d)')
    if mark.search(_first_prompt(jsonl)):
        return jsonl
    now, best = time.time(), None
    for path in glob.glob(os.path.join(os.path.dirname(jsonl), '*.jsonl')):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if now - mtime <= max_age and (best is None or mtime > best[0]) and mark.search(_first_prompt(path)):
            best = (mtime, path)
    return best[1] if best else jsonl


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--trace-id', default=os.environ.get('AETHER_TRACE_ID', ''))
    ap.add_argument('--flow', required=True)      # triage|implement|review|ci|duplicate|mention
    ap.add_argument('--ref', default='')          # issue / PR number
    ap.add_argument('--status', default='ok')     # ok | fail
    ap.add_argument('--jsonl', default='')        # Claude session transcript path
    ap.add_argument('--log', default='')          # per-skill text log path
    args = ap.parse_args()

    payload = json.dumps({
        'kind': 'run',
        'trace_id': args.trace_id,
        'flow': args.flow,
        'ref': args.ref,
        'status': args.status,
        'jsonl_path': pick_transcript(args.jsonl, args.flow, args.ref),
        'log_path': args.log,
    }).encode()

    try:
        github_control.ingest(payload)
    except Exception as e:
        # Dashboard may be down; eval logging is best-effort. Never fail a run.
        print(f'galileo-log-run: record not delivered ({e})', file=sys.stderr)
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
