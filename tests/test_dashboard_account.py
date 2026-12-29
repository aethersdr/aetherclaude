"""The dashboard runs as acdash and sees only the folders it needs."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
UNIT = (ROOT / 'config/systemd/ac-dashboard.service').read_text()
MOUNTS = (ROOT / 'bin/dashboard-mounts.sh').read_text()


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'bin' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Unit(unittest.TestCase):
    def test_own_account_and_secrets_from_systemd(self):
        self.assertIn('User=acdash\nGroup=acdash\n', UNIT)
        self.assertIn('LoadCredential=env:', UNIT)
        self.assertNotIn('EnvironmentFile', UNIT)
        self.assertIn('IPAddressDeny=any\nIPAddressAllow=localhost\n', UNIT)

    def test_the_agents_home_is_hidden(self):
        self.assertIn('ProtectHome=tmpfs\n', UNIT)
        shown = re.findall(r'^Bind(?:ReadOnly)?Paths=(?:[^:\n]+:)?(/home/\S+)$', UNIT, re.M)
        self.assertEqual(sorted(p.removeprefix('/home/aetherclaude/') for p in shown),
                         ['.claude/projects', '.claude/projects-archive', '.defenseclaw',
                          '.local', '.splunk', 'bin', 'config', 'skills'])

    def test_every_view_is_mounted_and_used(self):
        views = dict(re.findall(r'^view (\S+) \S+ (rw|ro)\b', MOUNTS, re.M))
        bound = {n: 'ro' if k else 'rw' for k, n in re.findall(r'^Bind(ReadOnly)?Paths=/run/ac-dashboard/([^:]+):', UNIT, re.M)}
        self.assertEqual(bound.pop('state/reviews'), 'ro')   # inside the state folder
        self.assertEqual(views, bound)
        self.assertIn(',nosymfollow,', MOUNTS)
        served = {'/srv/aetherclaude/' + n for n in ('data', 'state', 'logs', 'graph', 'workspace/AetherSDR')}
        self.assertLessEqual(served, set(re.findall(r'^Bind\w*Paths=[^:]+:(\S+)$', UNIT, re.M)))
        self.assertIn('Requires=ac-firewall.service tinyproxy.service ac-dashboard-files.service', UNIT)


class Code(unittest.TestCase):
    def test_dispatcher_callers(self):
        d = load('dispatch')
        known = {'aetherclaude': 965, 'acorch': 952}   # acdash is not there yet
        with mock.patch.object(d.pwd, 'getpwnam', side_effect=lambda n: SimpleNamespace(pw_uid=known[n])):
            self.assertEqual(d.callers(), {965})
            known['acdash'] = 953
            self.assertEqual(d.callers(), {965, 953})
            with mock.patch.dict(os.environ, {'AC_CALLERS': 'acorch,acdash'}):
                self.assertEqual(d.callers(), {952, 953})

    def test_a_run_of_another_account_is_alive(self):
        dash = load('tetragon-dashboard')
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'k.lock').write_text('42')
            with mock.patch.object(dash, 'ORCH_LOCK_FMT', tmp + '/{}.lock'):
                alive = next(f for f in vars(dash).values()
                             if callable(f) and 'ORCH_LOCK_FMT' in getattr(getattr(f, '__code__', None), 'co_names', ()))
                for error, want in ((PermissionError, True), (ProcessLookupError, False)):
                    with mock.patch.object(dash.os, 'kill', side_effect=error):
                        self.assertIs(alive('k'), want)

    def test_dashboard_reads_its_secrets_from_systemd(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'env').write_text('AC_TEST_ONLY=from-systemd\n')
            code = ("import importlib.util as u,os;s=u.spec_from_file_location('d','bin/tetragon-dashboard.py');"
                    "m=u.module_from_spec(s);s.loader.exec_module(m);print(os.environ['AC_TEST_ONLY'])")
            out = subprocess.run(['python3', '-B', '-c', code], cwd=ROOT, capture_output=True, text=True,
                                 env={**os.environ, 'CREDENTIALS_DIRECTORY': tmp})
            self.assertEqual(out.stdout.strip(), 'from-systemd', out.stderr[-500:])


if __name__ == '__main__':
    unittest.main()
