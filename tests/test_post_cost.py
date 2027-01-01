"""A post shows the cost of its own Claude session, or no cost at all.

Run: python3 tests/test_post_cost.py
"""
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / 'bin/run-agent.sh').read_text()


def function(name):
    return re.search(r'^' + name + r'\(\) \{.*?^\}', SCRIPT, re.M | re.S).group()


class Footer(unittest.TestCase):
    def wrap(self, **env):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / '.claude/projects/-x'
            folder.mkdir(parents=True)
            for name, tokens in (('mine', 1000), ('other', 10_000_000)):
                (folder / (name + '.jsonl')).write_text(json.dumps({'type': 'assistant', 'message': {
                    'id': name, 'model': 'claude-opus-5-6', 'usage': {'input_tokens': tokens}}}) + '\n')
            clean = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_SESSION_ID', 'LAST_CLAUDE_SESSION_ID')}
            r = subprocess.run([str(ROOT / 'bin/bot-cost.py'), 'wrap', '--kind', 'issue_comment', '--target', 'issue:7', '--body', 'Hello'],
                               env=dict(clean, HOME=tmp, ACTIONS_DB=tmp + '/a.db', **env), capture_output=True, text=True, timeout=30)
            self.assertEqual((r.returncode, r.stderr), (0, ''))
            conn = sqlite3.connect(tmp + '/a.db')
            rows = conn.execute('SELECT source_target, usd_cost FROM bot_cost_audit').fetchall()
            conn.close()
            return r.stdout, rows

    def test_without_a_session_there_is_no_footer(self):
        for _ in range(2):
            self.assertEqual(self.wrap(), ('Hello', [('issue:7', 0.0)]))

    def test_with_a_session_only_that_session_counts(self):
        text, rows = self.wrap(LAST_CLAUDE_SESSION_ID='mine')
        self.assertIn('cost: $0.0040 ', text)
        self.assertEqual(rows, [('issue:7', 0.004)])


class Sessions(unittest.TestCase):
    def test_the_duplicate_check_hands_on_its_session(self):
        issues = json.dumps([{'number': 7, 'title': 'Terrain analysis tool', 'body': 'word ' * 30}])
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(tmp + '/a.db')
            conn.execute('CREATE TABLE issue_actions (id INTEGER PRIMARY KEY, issue_number, action)')
            conn.commit()
            conn.close()
            script = '\n'.join([
                'set -euo pipefail', 'REPO=o/r; WORKSPACE=$PWD; LOGDIR=$PWD; ACTIONS_DB=$PWD/a.db; SCOPED_ISSUE=""; TRIGGER_EVENT=""',
                'log() { :; }; record_action() { :; }; set_state() { :; }; db_get_state() { :; }; claim_acquire() { :; }',
                'sanitize_input() { printf "%s" "$1"; }; load_skill() { :; }; render_skill() { :; }',
                'github_api() { case "$2" in /search/*) echo \'{"items":[{"number":3,"title":"t","state":"open"}]}\' ;; */comments*) echo "[]" ;;'
                ' */issues/7) printf "%s" "$ISSUES" | jq ".[0]" ;; *) printf "%s" "$ISSUES" ;; esac; }',
                'run_claude() { export LAST_CLAUDE_SESSION_ID=dup; }', function('skill_detect_duplicates'),
                'skill_detect_duplicates token', 'echo "$LAST_CLAUDE_SESSION_ID $DUP_CHECK_ISSUE"'])
            r = subprocess.run(['bash', '-c', script], cwd=tmp, env=dict(os.environ, ISSUES=issues), capture_output=True, text=True, timeout=30)
            self.assertEqual((r.stdout.strip(), r.returncode), ('dup 7', 0), r.stderr)

    def test_another_issues_session_is_dropped(self):
        block = re.search(r"^ *\[ \"\$\{DUP_CHECK_ISSUE:-\}\".*?DUP_CHECK_ISSUE=\"\"$", SCRIPT, re.M | re.S).group()
        for given, left in (('DUP_CHECK_ISSUE=7', 's'), ('DUP_CHECK_ISSUE=8', 'none'), ('unset DUP_CHECK_ISSUE', 'none')):
            script = '\n'.join(['set -euo pipefail', 'number=7; LAST_CLAUDE_SESSION_ID=s', given, block, 'echo "${LAST_CLAUDE_SESSION_ID:-none}"'])
            r = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
            self.assertEqual((r.stdout.strip(), r.returncode), (left, 0), given + r.stderr)


if __name__ == '__main__':
    unittest.main()
