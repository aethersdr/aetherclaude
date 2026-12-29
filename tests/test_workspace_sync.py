"""Runs that start together sync the shared checkout one at a time.

Run: python3 tests/test_workspace_sync.py
Eight copies of run-agent.sh's sync_workspace start at once against one
checkout of a local repository; every one must succeed and leave the
checkout at the remote's main. A fetch that keeps failing ends the sync
with a logged error after three tries.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def shell_function(name):
    script = (ROOT / 'bin/run-agent.sh').read_text()
    start = script.index(f'{name}() {{')
    return script[start:script.index('\n}\n', start) + 3]


def git(*args, cwd):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which('flock') and shutil.which('git'), 'needs flock and git')
class Sync(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        origin = self.dir / 'origin'
        origin.mkdir()
        git('init', '-q', '-b', 'main', cwd=origin)
        (origin / 'f').write_text('1')
        git('add', 'f', cwd=origin)
        git('commit', '-q', '-m', 'one', cwd=origin)
        git('clone', '-q', str(origin), str(self.dir / 'ws'), cwd=self.dir)
        for n in range(2, 6):
            (origin / 'f').write_text(str(n))
            git('commit', '-q', '-am', str(n), cwd=origin)
        self.head = git('rev-parse', 'HEAD', cwd=origin)
        self.program = ('set -euo pipefail; log() { echo "$*" >> "$LOG"; }\n' + shell_function('sync_workspace')
                        + 'cd "$WORKSPACE"; sync_workspace\n')

    def run_sync(self, extra=''):
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.dir), 'WORKSPACE': str(self.dir / 'ws'),
               'LOG': str(self.dir / 'log')}
        return subprocess.Popen(['bash', '-c', extra + self.program], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def test_runs_that_start_together_all_sync(self):
        procs = [self.run_sync() for _ in range(8)]
        codes = [p.wait(timeout=120) for p in procs]
        self.assertEqual(codes, [0] * 8, [p.stdout.read() for p in procs])
        self.assertEqual(git('rev-parse', 'HEAD', cwd=self.dir / 'ws'), self.head)
        self.assertFalse((self.dir / 'log').exists())

    def test_a_fetch_that_keeps_failing_is_reported(self):
        git('remote', 'set-url', 'origin', str(self.dir / 'missing'), cwd=self.dir / 'ws')
        p = self.run_sync('sleep() { :; }; ')
        self.assertEqual(p.wait(timeout=60), 1)
        self.assertEqual((self.dir / 'log').read_text(), 'ERROR: git fetch failed\n')

    def test_a_pr_checkout_ignores_other_fetches(self):
        origin, ws = self.dir / 'origin', self.dir / 'ws'
        git('checkout', '-q', '-b', 'pr', cwd=origin)
        (origin / 'f').write_text('pr')
        git('commit', '-q', '-am', 'pr', cwd=origin)
        want = git('rev-parse', 'HEAD', cwd=origin)
        git('update-ref', 'refs/pull/7/head', want, cwd=origin)
        # Another run fetches main between this run's fetch and its checkout.
        script = '''set -euo pipefail
git() { case " $* " in *" worktree add "*) command git -C "$WORKSPACE" fetch -q origin main;; esac; command git "$@"; }
''' + shell_function('checkout_pr') + '''checkout_pr 7 "$OUT/pr-7"; git -C "$OUT/pr-7" rev-parse HEAD
checkout_pr 8 "$OUT/pr-8" || echo missing; git -C "$WORKSPACE" for-each-ref refs/ac
'''
        done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60,
                              env={'PATH': '/usr/bin:/bin', 'HOME': str(self.dir), 'WORKSPACE': str(ws), 'OUT': str(self.dir)})
        self.assertEqual((done.returncode, done.stdout), (0, f'{want}\nmissing\n'), done.stderr)
        self.assertNotIn(' FETCH_HEAD', (ROOT / 'bin/run-agent.sh').read_text().replace('FETCH_HEAD included', ''))


if __name__ == '__main__':
    unittest.main()
