"""Only issues about CI itself are declined as CI work.

Run: python3 tests/test_ci_scope.py
"""
import json
import re
import subprocess
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / 'bin/run-agent.sh').read_text()
FUNCTION = re.search(r'^is_ci_work\(\) \{.*?^\}', SCRIPT, re.M | re.S).group()


def declined(title, *labels, body=''):
    issue = json.dumps({'title': title, 'body': body, 'labels': [{'name': name} for name in labels]})
    r = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + FUNCTION + '\nif is_ci_work "$1"; then echo yes; else echo no; fi', '-', issue],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip() == 'yes'


class Scope(unittest.TestCase):
    def test_ci_work_is_declined(self):
        for title in ('ci: retry the source fetch in release builds', 'ci(windows): verify the Store step', '[bug] ci(docs)!: deploy later',
                      'Linux CI intermittently exhausts smaller disks', 'GitHub Actions cache is never saved',
                      'Move .github/workflows/ci.yml to a new runner', 'Dockerfile installs an old compiler'):
            self.assertTrue(declined(title), title)
        for label in ('ci', 'CI', 'github_actions'):
            self.assertTrue(declined('Tests fail on main', 'bug', label), label)

    def test_letters_inside_a_word_are_not_ci(self):
        for title in ('Add a specific build of the decision dialog', 'TCI replies run late', 'IC-7760: CI-V build number is wrong',
                      'IC-7300 CI V address', 'The release identifies itself as a modified build', 'Simplify the operator workflow'):
            self.assertFalse(declined(title), title)
        for label in ('tci', 'tci:standards-proposal', 'RFC Approved'):
            self.assertFalse(declined('Report the gain', label), label)

    def test_the_text_does_not_decide(self):
        body = 'Rejected under Principle IV. It would add a compiler to every build.\nCI must build it. See .github/workflows/ci.yml.'
        self.assertFalse(declined('[RFC] Terrain analysis', 'New Feature', 'GUI', 'rfc', body=body))

    def test_an_unreadable_issue_is_not_declined(self):
        self.assertFalse(declined(None))
        r = subprocess.run(['bash', '-c', FUNCTION + '\nis_ci_work "not json"'], timeout=30)
        self.assertNotEqual(r.returncode, 0)


if __name__ == '__main__':
    unittest.main()
