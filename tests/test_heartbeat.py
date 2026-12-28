"""Run the real heartbeat loop with a disposable process and an old transcript.

A silent session is stopped as stale. A shell command writes nothing until it
ends, so silence while one runs is allowed for longer, but not forever. The same
holds for a background command until its completion notice arrives.
"""
import json
from pathlib import Path
import os
import re
import subprocess
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
SOURCE = (BIN / 'run-agent.sh').read_text()
START = SOURCE.index('            while kill -0 "$claude_pid"', SOURCE.index('local hb_start='))
LOOP = SOURCE[START:SOURCE.index('        ) &', START)]
RUNNING = re.search(r'^command_running\(\) \{\n.*?^\}', SOURCE, re.M | re.S).group()


def call(name, ident):
    return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': ident, 'name': name, 'input': {}}]}}


def result(ident):
    return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': ident, 'content': 'ok'}]}}


def background(ident, text='Command running in background with ID: b1. Output is being written to: /tmp/x', **extra):
    return {**result(ident), **extra, 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': ident, 'content': text}]}}


def notice(ident):
    return {'type': 'queue-operation', 'operation': 'enqueue', 'content':
            f'<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{ident}</tool-use-id>\n</task-notification>'}


TEXT = {'type': 'user', 'message': {'content': 'a prompt'}}


class Heartbeat(unittest.TestCase):
    def watch(self, entries, idle, subagent=None):
        with tempfile.TemporaryDirectory() as tmp:
            files = {Path(tmp, 'session.jsonl'): entries}
            if subagent is not None:
                files[Path(tmp, 'session/subagents/agent-1.jsonl')] = subagent
            for path, rows in files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
                os.utime(path, (time.time() - idle,) * 2)
            script = r'''
set -euo pipefail
source ./ac-host.sh
session_dir=$1
claude_session_id=session
hb_start=$(($(date +%s) - 120))
CLAUDE_HARD_CEILING=3600
CLAUDE_MAX_IDLE=180
CLAUDE_MAX_COMMAND_IDLE=660
CLAUDE_BACKGROUND_WAIT=1800
CLAUDE_STOP_WAIT=5
log() { echo "$1"; }
sleep() { command sleep 0.1; }
''' + RUNNING + r'''
watch() {
(
''' + LOOP + r'''
) &
}
command sleep 2 &
claude_pid=$!
watch
rc=0
wait "$claude_pid" || rc=$?
wait
exit $rc
'''
            r = subprocess.run(['bash', '-c', script, 'test', tmp], cwd=BIN, text=True, capture_output=True, timeout=20)
        self.assertEqual(r.stderr, '')
        self.assertIn(r.returncode, (0, 143, 137))
        self.assertEqual('STALE:' in r.stdout, r.returncode != 0, r.stdout)
        return r.returncode != 0

    def test_silent_session_is_stopped(self):
        self.assertTrue(self.watch([], 400))
        self.assertTrue(self.watch([TEXT, call('Bash', 'a'), result('a')], 400))
        self.assertFalse(self.watch([TEXT, call('Bash', 'a'), result('a')], 60))

    def test_running_command_gets_longer_but_not_forever(self):
        entries = [TEXT, call('Bash', 'a'), result('a'), call('Bash', 'b'), call('Read', 'c'), result('c')]
        self.assertFalse(self.watch(entries, 400))
        self.assertTrue(self.watch(entries, 700))

    def test_only_shell_commands_count(self):
        self.assertTrue(self.watch([TEXT, call('Agent', 'a')], 400))
        self.assertTrue(self.watch([TEXT, call('mcp__codegraph__impact', 'a')], 400))

    def test_command_of_a_subagent_counts(self):
        self.assertFalse(self.watch([TEXT, call('Agent', 'a')], 400, subagent=[call('Bash', 'b')]))
        self.assertTrue(self.watch([TEXT, call('Agent', 'a')], 400, subagent=[call('Bash', 'b'), result('b')]))

    def test_background_command_counts_until_its_notice(self):
        entries = [TEXT, call('Bash', 'a'), background('a')]
        self.assertFalse(self.watch(entries, 400))
        self.assertFalse(self.watch(entries, 1700))
        self.assertTrue(self.watch(entries, 1900))
        self.assertTrue(self.watch(entries + [notice('a')], 400))
        self.assertFalse(self.watch(entries + [call('Bash', 'b'), background('b'), notice('a')], 400))

    def test_command_moved_to_the_background_counts(self):
        moved = background('a', 'Command timed out and was moved', toolUseResult={'backgroundTaskId': 'b1'})
        self.assertFalse(self.watch([TEXT, call('Bash', 'a'), moved], 1700))
        self.assertTrue(self.watch([TEXT, call('Bash', 'a'), moved, notice('a')], 400))

    def test_text_about_background_commands_does_not_count(self):
        quoted = background('a', 'log: Command running in background with ID: b1')
        self.assertTrue(self.watch([TEXT, call('Bash', 'a'), quoted], 400))
        self.assertTrue(self.watch([TEXT, call('Read', 'a'), background('a')], 400))


if __name__ == '__main__':
    unittest.main()
