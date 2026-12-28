"""The switch that gives the orchestrator its own account (config/orchestrator-account)."""
import os
from pathlib import Path
import re
import subprocess
import unittest

from test_dashboard_account import load

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'config/orchestrator-account'
UNITS = ROOT / 'config/systemd'
MOUNTS = (ROOT / 'bin/orchestrator-mounts.sh').read_text()
SETTINGS = dict(l.split() for l in (SRC / 'units').read_text().splitlines() if not l.startswith('#'))


def binds(text):
    """{path in the unit: (source, writable)}"""
    return {to: (src, kind == '') for kind, src, to in re.findall(r'^Bind(ReadOnly)?Paths=([^:\n]+):(\S+)$', text, re.M)}


class Switch(unittest.TestCase):
    def test_the_deploy_leaves_it_alone(self):
        deploy = load('ac-deploy')
        self.assertFalse([d for d in deploy.host_files(ROOT) if 'orchestrator-account' in str(d) or 'acorch' in d])
        for path in [*UNITS.glob('ac-*.*'), ROOT / 'config/host/aetherclaude.sysusers']:
            self.assertNotIn('acorch', path.read_text(), path)
        # A deploy after the switch must not change the owner back.
        self.assertIn('d /srv/aetherclaude/checks/in 0755 :aetherclaude :aetherclaude -', (ROOT / 'config/host/aetherclaude.tmpfiles').read_text())

    def test_every_unit_and_setting_exists(self):
        for unit, name in SETTINGS.items():
            self.assertTrue((SRC / name).is_file(), name)
            self.assertTrue((UNITS / re.sub('@[^.]+', '@', unit)).is_file(), unit)
        self.assertEqual(set(SETTINGS.values()), {p.name for p in SRC.glob('*.conf')})

    def test_who_asks_for_tokens_runs_as_the_orchestrator(self):
        tasks = re.findall(r'^    (\S+)\) exec', (ROOT / 'bin/scheduled-task.sh').read_text(), re.M)
        own = {'contributors', 'batch-triage', 'eval'}
        for task in tasks:
            if task != 'logrotate':
                self.assertEqual(SETTINGS[f'ac-task@{task}.service'], 'orchestrator.conf' if task in own else 'reader.conf')
        users = {p.name for p in UNITS.glob('*.service') if 'ac-github-control.socket' in p.read_text()}
        self.assertEqual(users - {'ac-dashboard.service', 'ac-task@.service'}, {'ac-run@.service', 'ac-pr-check@.service'})
        for socket in ('ac-github-control', 'ac-dispatch', 'ac-claude'):
            self.assertEqual(SETTINGS[socket + '.socket'], 'socket.conf')
        self.assertNotIn('ac-github.socket', SETTINGS)

    def test_every_view_is_mounted_and_used(self):
        views = {n: (mode == 'rw', user) for n, mode, user in
                 re.findall(r'^view (\S+) .* (rw|ro) \S+ (\S+)$', MOUNTS, re.M)}
        used = {}
        for name in ('orchestrator.conf', 'claude.conf', 'reader.conf'):
            for src, writable in binds((SRC / name).read_text()).values():
                if src.startswith('/run/ac-orchestrator/'):
                    user = '"$account"' if name == 'orchestrator.conf' else 'aetherclaude'
                    used[src.removeprefix('/run/ac-orchestrator/')] = (writable, user)
        self.assertEqual(views, used)
        self.assertIn(',nosymfollow,', MOUNTS)

    def test_claudes_unit_keeps_its_folders(self):
        """An empty BindPaths= clears the unit's own list, so the drop-in repeats it."""
        before, after = binds((UNITS / 'ac-claude@.service').read_text()), binds((SRC / 'claude.conf').read_text())
        for path, (src, writable) in before.items():
            self.assertEqual(after[path][1], writable, path)
        self.assertEqual(after['/srv/aetherclaude/worktrees'], before['/srv/aetherclaude/worktrees'])

    def test_callers_come_from_the_unit(self):
        code = "import sys; sys.path.insert(0, 'bin'); import github_control; print(github_control.CALLERS)"
        for value, want in ((None, ['aetherclaude', 'acdash']), ('acorch,acdash', ['acorch', 'acdash'])):
            env = {**os.environ, **({'AC_CALLERS': value} if value else {})}
            out = subprocess.run(['python3', '-B', '-c', code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
            self.assertEqual(out.stdout.strip(), str(want))
        self.assertIn('AC_CALLERS=acorch,acdash\n', (SRC / 'callers.conf').read_text())

    def test_the_account_number_is_the_recorded_one(self):
        uid = (SRC / 'acorch.sysusers').read_text().split()[2]
        self.assertEqual((ROOT / 'config/tetragon/export-allowlist').read_text().count(f'== {uid}u'), 4)


if __name__ == '__main__':
    unittest.main()
