"""The bot's fix commits and the text of the PR made from them.

The PR is titled after the fix, the branch's first commit, not after the audit
or build repairs that follow it. Claude's git commits need an identity from the
environment because the host has none.
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

SCRIPT = (Path(__file__).resolve().parents[1] / 'bin/run-agent.sh').read_text()
FIX_COMMIT = re.search(r'^fix_commit\(\) \{\n.*?^\}', SCRIPT, re.M | re.S).group()
IDENTITY = '\n'.join(re.findall(r'^BOT_GIT_\w+=.*', SCRIPT, re.M))
VARS = re.search(r'GIT_AUTHOR_NAME=.*\n\s*GIT_COMMITTER_NAME=.*?(?= \\\n)', SCRIPT).group()
START = SCRIPT.index('            local pr_title commit_subject')
TEXT = SCRIPT[START:SCRIPT.index('\nPYEOF\n', START) + 7]


class FixPrText(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # No identity from this machine's own git settings.
        self.env = {'PATH': os.environ['PATH'], 'HOME': tmp.name, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'user.useConfigOnly', 'GIT_CONFIG_VALUE_0': 'true'}
        self.bash('git init -q -b main . && ' + self.commit('base') + ' && git checkout -q -b fix')

    def bash(self, script):
        r = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + IDENTITY + '\n' + FIX_COMMIT + '\n' + script],
                           cwd=self.tmp, env=self.env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def commit(self, *paragraphs):
        messages = ' '.join(f"-m '{p}'" for p in paragraphs)
        return f'env {VARS} git commit -q --allow-empty {messages}'

    def pr(self):
        script = TEXT.replace('/tmp/pr-body-', f'{self.tmp}/pr-body-')
        title = self.bash('f() {\nlocal number=1 WORKTREE=. FIX_BUILD_REPORT=passed\n' + script + 'echo "$pr_title"\n}\nf')
        return title.strip(), (self.tmp / 'pr-body-1.txt').read_text()

    def test_commit_works_without_a_git_identity_on_the_host(self):
        self.bash(self.commit('fix'))
        self.assertEqual(self.bash("git log -1 --format='%an <%ae> %cn'").strip(),
                         'aethersdr-agent[bot] <aethersdr-agent@users.noreply.github.com> aethersdr-agent[bot]')

    def test_title_and_text_come_from_the_fix(self):
        self.bash(self.commit('Report split correctly (#1)', 'Trx 0 was wrong.', 'Co-Authored-By: X <x@y>'))
        self.bash(self.commit('Address security audit findings (#1)'))
        title, body = self.pr()
        self.assertEqual(title, 'Report split correctly (#1)')
        self.assertIn('Report split correctly (#1)\n\nTrx 0 was wrong.\n\nAdded after the fix:\n'
                      '- Address security audit findings (#1)\n\n### Files modified', body)
        self.assertNotIn('Co-Authored-By', body)

    def test_a_single_commit_without_text(self):
        self.bash(self.commit('Only a subject (#1)'))
        title, body = self.pr()
        self.assertEqual(title, 'Only a subject (#1)')
        self.assertIn('### What was changed\n\nOnly a subject (#1)\n\n### Files modified', body)

    def test_pushed_commit_message_is_the_fix_message(self):
        self.assertIn('log -1 --format=%B "$(fix_commit "$WORKTREE")"', SCRIPT)


if __name__ == '__main__':
    unittest.main()
