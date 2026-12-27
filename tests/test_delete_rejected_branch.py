"""The bot's branch goes when its PR is closed without merging.

skill_delete_rejected_branch from run-agent.sh runs against a stand-in
github_api. Only the bot's own branch that still ends at the PR's last commit is
deleted. The dashboard lets the event through when the maintainer closes the PR.
"""
import ast
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / 'bin/run-agent.sh').read_text()
START = SCRIPT.index('skill_delete_rejected_branch() {')
SKILL = SCRIPT[START:SCRIPT.index('\n}\n', START) + 3]
STUBS = r'''
set -euo pipefail
REPO=o/r
log() { echo "LOG $*"; }
github_api() {
    case "$1 $2" in
        "GET /repos/o/r/pulls/7") cat pr.json ;;
        "GET /repos/o/r/git/ref/heads/"*) cat ref.json ;;
        "GET /repos/o/r/pulls?state=open&head=o:"*) cat open.json ;;
        DELETE*) echo "DELETE $2" >> deleted; cat answer ;;
        *) echo "unexpected $*" >&2; return 1 ;;
    esac
}
'''


class DeleteBranch(unittest.TestCase):
    def run_skill(self, key='pr-7', tip='abc', open_prs=(), answer='', **change):
        pr = {'state': 'closed', 'merged_at': None, 'user': {'login': 'aethersdr-agent[bot]'},
              'head': {'ref': change.pop('ref', 'aetherclaude/issue-5'), 'sha': 'abc',
                       'repo': {'full_name': change.pop('repo', 'o/r')}}, **change}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'pr.json').write_text(json.dumps(pr))
            (tmp / 'ref.json').write_text(json.dumps({'object': {'sha': tip}} if tip else {'message': 'Not Found'}))
            (tmp / 'open.json').write_text(json.dumps(list(open_prs)))
            (tmp / 'answer').write_text(answer)
            r = subprocess.run(['bash', '-c', STUBS + f'LOCK_KEY={key}\n' + SKILL + 'skill_delete_rejected_branch token'],
                               cwd=tmp, capture_output=True, text=True, timeout=20)
            self.assertEqual((r.returncode, r.stderr), (0, ''))
            deleted = tmp / 'deleted'
            return (deleted.read_text().split() if deleted.exists() else []), r.stdout

    def test_rejected_pr_loses_its_branch(self):
        for ref in ('aetherclaude/issue-5', 'aetherclaude/issue-5-v2'):
            deleted, out = self.run_skill(ref=ref)
            self.assertEqual(deleted, ['DELETE', f'/repos/o/r/git/refs/heads/{ref}'])
            self.assertIn('deleted branch', out)

    def test_everything_else_keeps_its_branch(self):
        for case in (dict(merged_at='2026-12-26T00:00:00Z'), dict(state='open'), dict(user={'login': 'someone'}),
                     dict(repo='someone/r'), dict(ref='main'), dict(ref='aetherclaude/issue-5-notes'),
                     dict(tip='newer'), dict(tip=None), dict(open_prs=[{'number': 9}]), dict(key='issue-7')):
            with self.subTest(case):
                self.assertEqual(self.run_skill(**case)[0], [])

    def test_a_refusal_is_logged(self):
        self.assertIn('could not delete branch aetherclaude/issue-5: no',
                      self.run_skill(answer='{"message":"no"}')[1])

    def test_dashboard_lets_only_a_rejected_bot_pr_through(self):
        source = (ROOT / 'bin/tetragon-dashboard.py').read_text()
        node = next(n for n in ast.parse(source).body if getattr(n, 'name', '') == '_bot_pr_rejected')
        scope = {}
        exec(ast.unparse(node), scope)
        rejected = scope['_bot_pr_rejected']

        def event(merged=False, login='aethersdr-agent[bot]', ref='aetherclaude/issue-5'):
            return {'pull_request': {'merged': merged, 'user': {'login': login}, 'head': {'ref': ref}}}
        self.assertTrue(rejected('pull_request', 'closed', event()))
        self.assertFalse(rejected('pull_request', 'closed', event(merged=True)))
        self.assertFalse(rejected('pull_request', 'closed', event(login='someone')))
        self.assertFalse(rejected('pull_request', 'closed', event(ref='topic')))
        self.assertFalse(rejected('pull_request', 'opened', event()))
        self.assertFalse(rejected('issues', 'closed', {'issue': {}}))


if __name__ == '__main__':
    unittest.main()
