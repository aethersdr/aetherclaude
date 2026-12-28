"""Secrets are stored encrypted and opened once per boot; a stand-in replaces systemd-creds."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CREDS = '''#!/bin/sh
for a; do case $a in --name=*) name=${a#--name=};; esac; done
if [ "$1" = encrypt ]; then echo "sealed $name"; base64 -w0; exit; fi
[ "$(head -1 "$3")" = "sealed $name" ] || exit 1
tail -n +2 "$3" | base64 -d
'''


class Secrets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store, self.open = self.tmp / 'store', self.tmp / 'open'
        (self.tmp / 'bin').mkdir()
        (self.tmp / 'bin/systemd-creds').write_text(CREDS)
        (self.tmp / 'bin/systemd-creds').chmod(0o755)

    def run_it(self, *args, data=''):
        return subprocess.run([str(ROOT / 'bin/ac-secrets.sh'), *args], input=data, capture_output=True, text=True,
                              env={'PATH': f"{self.tmp / 'bin'}:{os.environ['PATH']}", 'AC_SECRETS_STORE': str(self.store),
                                   'AC_SECRETS_OPEN': str(self.open)}).returncode

    def test_set_and_load(self):
        self.assertEqual(self.run_it('set', 'app.env', data='A=b\n'), 0)
        self.assertNotIn('A=b', (self.store / 'app.env.cred').read_text())
        self.assertEqual((self.open / 'app.env').read_text(), 'A=b\n')
        (self.open / 'app.env').unlink()
        self.assertEqual(self.run_it('load'), 0)
        self.assertEqual((self.open / 'app.env').read_text(), 'A=b\n')
        self.assertEqual((self.open / 'app.env').stat().st_mode & 0o777, 0o600)

    def test_a_bad_value_keeps_the_old_one(self):
        self.run_it('set', 'token', data='good')
        self.assertNotEqual(self.run_it('set', 'token', data=''), 0)
        self.assertNotEqual(self.run_it('set', '../token', data='x'), 0)
        self.assertEqual(self.run_it('load'), 0)
        self.assertEqual((self.open / 'token').read_text(), 'good')
        self.assertEqual(sorted(p.name for p in self.store.iterdir()), ['token.cred'])

    def test_one_unreadable_secret_does_not_block_the_others(self):
        self.run_it('set', 'a', data='1')
        self.run_it('set', 'z', data='2')
        (self.open / 'z').unlink()
        (self.store / 'a.cred').write_text('broken')
        self.assertEqual(self.run_it('load'), 1)
        self.assertEqual((self.open / 'z').read_text(), '2')

    def test_units_load_secrets_from_memory_after_they_are_open(self):
        users = [p for p in (ROOT / 'config/systemd').glob('*.service') if '=/run/ac-secrets/' in p.read_text()
                 or ':/run/ac-secrets/' in p.read_text()]
        self.assertGreater(len(users), 6)
        for unit in users:
            for key in ('Wants', 'After'):
                self.assertRegex(unit.read_text(), re.compile(rf'^{key}=.*\bac-secrets\.service\b', re.M), unit.name)


if __name__ == '__main__':
    unittest.main()
