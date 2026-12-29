"""The switch that gives the orchestrator its own account (config/orchestrator-account)."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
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
    def test_the_deploy_never_switches_it_on(self):
        deploy = load('ac-deploy')
        self.assertFalse([d for d in deploy.host_files(ROOT, '/nonexistent') if 'orchestrator-account' in str(d) or 'acorch' in d])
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
            if path not in ('/run/ac-worktrees', '/srv/aetherclaude/workspace/AetherSDR'):
                self.assertEqual(after[path], (src, writable), path)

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


STAND_IN = '''#!/bin/bash
me=$(basename "$0"); echo "$me $*" >> "$LOG"
[ -z "$FAIL" ] || [[ "$me $*" != $FAIL ]] || exit 1
on() { [ -e "$AC_ETC/systemd/system/$1.d/50-orchestrator-account.conf" ]; }
case "$me $*" in
    "id -u") echo 0 ;;
    "id -u acorch") echo 952 ;;
    *list-units*.timer*) echo "ac-deploy.timer loaded active" ;;
    "systemctl show "*)
        unit=${2/@x./@.}; set -- $(grep "^$unit " "$UNITS")
        on "$unit" && [ "$2" = orchestrator.conf ] && echo acorch || echo aetherclaude ;;
    systemd-run*ac-github.sock*|systemd-run*"test -r "*) ;;
    systemd-run*) on ac-run@.service && exit 1 ;;
esac
exit 0
'''


class Script(unittest.TestCase):
    """The order of the steps, and the undo, with stand-ins for every command that changes the host."""

    def run_it(self, what, fail=''):
        self.assertIn('etc=${AC_ETC:-/etc}\n', (ROOT / 'scripts/orchestrator-account.sh').read_text())   # or it would write to /etc
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp = Path(tmp.name)
        (tmp / 'bin').mkdir()
        self.etc = tmp / 'etc'
        (self.etc / 'systemd/system/ac-dashboard.service.d').mkdir(parents=True)
        (self.etc / 'systemd/system/ac-dashboard.service.d/production.conf').write_text('kept')
        for name in ('systemctl', 'systemd-run', 'systemd-sysusers', 'chown', 'chmod', 'find', 'id', 'sleep'):
            (tmp / 'bin' / name).write_text(STAND_IN)
            (tmp / 'bin' / name).chmod(0o755)
        env = {'PATH': f'{tmp}/bin:{os.environ["PATH"]}', 'LOG': str(tmp / 'log'), 'AC_ETC': str(self.etc), 'FAIL': fail,
               'UNITS': str(SRC / 'units'), 'WAIT': '0'}
        run = subprocess.run(['bash', str(ROOT / 'scripts/orchestrator-account.sh'), what], env=env, capture_output=True, text=True, timeout=60)
        self.log = [l for l in (tmp / 'log').read_text().splitlines() if not l.startswith(('id', 'systemctl show', 'systemctl list'))]
        self.settings = sorted(str(p.relative_to(self.etc / 'systemd/system')) for p in self.etc.rglob('*orchestrator*') if p.is_file())
        return run

    def step(self, start):
        return next(i for i, l in enumerate(self.log) if l.startswith(start))

    def test_on(self):
        run = self.run_it('on')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('runs as acorch', run.stdout)
        self.assertEqual(len(self.settings), len(SETTINGS) + 1)
        order = [self.step(s) for s in ('systemctl stop ac-dispatch.socket ac-deploy.timer', 'systemctl stop ac-claude.socket',
                                        'systemd-sysusers', 'chown -Rh --from=aetherclaude:aetherclaude acorch:acorch',
                                        'chmod 711 /srv/aetherclaude/workspace',
                                        'systemctl daemon-reload', 'systemctl start ac-dashboard-files.service', 'systemctl start ac-deploy.timer')]
        self.assertEqual(order, sorted(order))

    def test_every_failure_is_undone(self):
        for fail in ('systemd-sysusers *', 'chown *aetherclaude acorch:acorch*', 'systemd-run*ac-github.sock*',
                     'chmod *', 'systemd-run*test -r *'):
            run = self.run_it('on', fail)
            self.assertEqual(run.returncode, 1, fail)
            self.assertIn('undoing', run.stdout)
            self.assertNotIn('UNDO FAILED', run.stdout)
            self.assertEqual(self.settings, [], fail)
            self.assertEqual((self.etc / 'systemd/system/ac-dashboard.service.d/production.conf').read_text(), 'kept')
            self.assertTrue(self.step('chown -Rh --from=acorch:acorch aetherclaude:aetherclaude') < len(self.log) - 1)
            self.assertEqual(self.log[-1], 'systemctl start ac-deploy.timer')

    def test_off(self):
        run = self.run_it('off')
        self.assertEqual((run.returncode, self.settings), (0, []), run.stdout + run.stderr)
        self.assertEqual(run.stdout.count('the orchestrator runs as aetherclaude'), 1)


if __name__ == '__main__':
    unittest.main()
