"""A step larger than DefenseClaw's limit ends Claude's session with exit code 0.

Run: python3 tests/test_step_limit.py

run_claude starts over once, unless the session changed something, and then
reports a failure. An automatic review isn't tried again on the same commit.
"""
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / 'bin/run-agent.sh').read_text()


def function(name):
    return re.search(r'^' + name + r'\(\) \{.*?^\}', SCRIPT, re.M | re.S).group()


def tool(name, **given):
    return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a', 'name': name, 'input': given}]}}


def stop(message='DefenseClaw hook payload too large'):
    return {'type': 'attachment', 'attachment': {'type': 'hook_stopped_continuation', 'message': message}}


TEXT = {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Done.'}]}}
READ = tool('Read', file_path='/x/a.png')
NOTE = re.search(r'^STEP_LIMIT_NOTE=.*$', SCRIPT, re.M).group()


class RunClaude(unittest.TestCase):
    def run_it(self, *sessions):
        """Each session is the transcript that one start of Claude leaves. Returns (starts, reason, flag)."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / 'sessions.json').write_text(json.dumps(sessions))
            fake = home / 'claude'
            fake.write_text('#!' + sys.executable + '''
import json, os, sys
from pathlib import Path
home, args = Path(os.environ['HOME']), sys.argv[1:]
starts = home / 'starts.json'
seen = json.loads(starts.read_text()) if starts.exists() else []
session = args[args.index('--session-id') + 1]
seen.append({'session': session, 'system': args[args.index('--append-system-prompt') + 1], 'prompt': sys.stdin.read()})
starts.write_text(json.dumps(seen))
folder = home / '.claude/projects' / os.getcwd().replace('/', '-')
folder.mkdir(parents=True, exist_ok=True)
rows = json.loads((home / 'sessions.json').read_text())[len(seen) - 1]
(folder / (session + '.jsonl')).write_text(''.join(json.dumps(r) + '\\n' for r in rows + [{'type': 'last-prompt'}]))
''')
            fake.chmod(0o755)
            script = '\n'.join([
                'set -euo pipefail', 'AC_HOME="$HOME"; AC_STATE="$HOME/state"', 'AC_BIN=' + shlex.quote(str(ROOT / 'bin')),
                'CLAUDE_ALLOWED_TOOLS_DEFAULT=Read', 'CLAUDE_HARD_CEILING=60; CLAUDE_MAX_IDLE=60; CLAUDE_BACKGROUND_WAIT=60; CLAUDE_STOP_WAIT=5',
                'BOT_GIT_NAME=bot; BOT_GIT_EMAIL=bot@example.com; AETHER_TRACE_ID=trace', 'log() { :; }', 'log_galileo_run() { :; }',
                'sleep() { command sleep 0.01; }', NOTE, function('step_too_large'), function('session_changed_something'),
                function('run_claude'), 'SPECIAL_FAILURE=""', 'rc=0', 'run_claude task "$HOME/run.log" || rc=$?',
                'printf "%s|%s|%s|%s" "$rc" "$CLAUDE_STEP_TOO_LARGE" "$LAST_CLAUDE_SESSION_ID" "$SPECIAL_FAILURE"'])
            env = dict(os.environ, HOME=tmp, PATH=tmp + os.pathsep + os.environ['PATH'], AC_CLAUDE_SOCKET=tmp + '/none',
                       HTTPS_PROXY='', HTTP_PROXY='', NO_PROXY='')
            r = subprocess.run(['bash', '-c', script], env=env, cwd=tmp, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            rc, flag, last, why = r.stdout.split('|', 3)
            starts = json.loads((home / 'starts.json').read_text())
            self.assertEqual(last, starts[-1]['session'])
            self.assertEqual({p.name for p in (home / 'state/session-trace').iterdir()}, {s['session'] for s in starts})
            return starts, int(rc), int(flag), why

    def test_every_session_gets_the_limit(self):
        starts, rc, flag, why = self.run_it([READ, TEXT])
        self.assertEqual((len(starts), rc, flag, why), (1, 0, 0, ''))
        self.assertIn('open one image per step', starts[0]['system'])

    def test_it_starts_over_once_in_a_new_session(self):
        starts, rc, flag, why = self.run_it([READ, stop()], [READ, TEXT])
        self.assertEqual((len(starts), rc, flag, why), (2, 0, 0, ''))
        self.assertNotEqual(starts[0]['session'], starts[1]['session'])
        self.assertIn('An earlier session', starts[1]['prompt'])

    def test_a_second_stop_is_a_failure_with_its_reason(self):
        starts, rc, flag, why = self.run_it([READ, stop()], [READ, stop()])
        self.assertEqual((len(starts), rc, flag), (2, 1, 1))
        self.assertIn('more than 1 MB in one step', why)

    def test_nothing_is_done_twice(self):
        for done in (tool('Edit'), tool('Bash', command='git -C /x commit -m y'),
                     tool('mcp__aetherclaude-github__create_pr_review'), tool('mcp__aetherclaude-github__comment_on_issue')):
            starts, rc, flag, _ = self.run_it([done, READ, stop()])
            self.assertEqual((len(starts), rc, flag), (1, 1, 1), done)

    def test_other_endings_are_left_alone(self):
        for rows in ([READ, stop(), TEXT], [READ, stop('blocked by policy')], [tool('Read', file_path='payload too large'), TEXT], []):
            starts, rc, flag, _ = self.run_it(rows)
            self.assertEqual((len(starts), rc, flag), (1, 0, 0), rows)


class AutomaticReviews(unittest.TestCase):
    def test_the_same_commit_is_not_tried_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = tmp + '/actions.db'
            conn = sqlite3.connect(db)
            conn.execute('CREATE TABLE issue_actions (issue_number, action, state, outcome, detail, run_id)')
            conn.commit()
            conn.close()
            script = '\n'.join(['set -euo pipefail', f'ACTIONS_DB={db}; RUN_ID=r', function('record_action'), function('review_gave_up'),
                                'ask() { if review_gave_up "$@"; then echo yes; else echo no; fi; }', 'ask 7 aaa',
                                'record_action 7 review step_too_large failure aaa', 'ask 7 aaa; ask 7 bbb; ask 8 aaa',
                                'ACTIONS_DB=/nonexistent/x.db; ask 7 aaa'])
            r = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
            self.assertEqual((r.stdout.split(), r.returncode), (['no', 'yes', 'no', 'no', 'no'], 0), r.stderr)

    def test_only_an_automatic_review_is_recorded(self):
        block = SCRIPT[SCRIPT.index('        if [ "${CLAUDE_STEP_TOO_LARGE:-0}" = 1 ]'):]
        block = block[:block.index('        fi\n') + 11]
        for given, recorded in (('head_sha=aaa', 'RECORD 7 review step_too_large failure aaa'), ('head_sha=aaa; SPECIAL_REVIEW=1', ''),
                                ('unset head_sha', ''), ('head_sha=aaa; CLAUDE_STEP_TOO_LARGE=0', '')):   # a mention's review has no head_sha
            script = '\n'.join(['set -euo pipefail', 'record_action() { echo "RECORD $*"; }', 'pr_number=7; CLAUDE_STEP_TOO_LARGE=1', given, block])
            r = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
            self.assertEqual((r.stdout.strip(), r.returncode), (recorded, 0), given + r.stderr)


if __name__ == '__main__':
    unittest.main()
