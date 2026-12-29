"""The scans see a whole change, whatever its file names, attributes and line endings."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import codegraph_pr  # noqa: E402

spec = importlib.util.spec_from_file_location('security_triage', ROOT / 'bin/security-triage.py')
triage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(triage)
KEY = 'ghp_' + 'a' * 36
SCANNER = '''#!/bin/bash
echo '{"findings":[{"id":"CG-EXEC-001","severity":"HIGH","title":"t","line_number":2}]}'
'''


class Changes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo, bin_ = self.dir / 'repo', self.dir / 'bin'
        (self.dir / 'config/host').mkdir(parents=True)
        (self.dir / 'logs').mkdir()
        bin_.mkdir()
        (self.dir / 'config/host/linux.env').write_text(''.join(
            f'{k}={v}\n' for k, v in {'AC_BIN': bin_, 'AC_LOGS': self.dir / 'logs', 'AC_DATA': self.dir,
                                      'AC_SCANNER_VENV': self.dir}.items()))
        for name in ('ac-host.sh', 'validate-diff.sh', 'codeguard-scan.sh'):
            shutil.copy(ROOT / 'bin' / name, bin_)
        # Stands in for the secret check: only what it is given counts.
        (bin_ / 'github_control.py').write_text('import sys\nsys.exit(3 if b"hunter2" in sys.stdin.buffer.read() else 0)\n')
        (self.dir / 'scan').write_text(SCANNER)
        (self.dir / 'scan').chmod(0o755)
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.dir), 'TMPDIR': str(self.dir), 'GIT_CONFIG_NOSYSTEM': '1',
                    'CODEGUARD_BIN': str(self.dir / 'scan'), 'LANG': 'C.UTF-8'}
        self.git('init', '-q', '-b', 'main', str(self.repo))
        self.commit({'src/a.cpp': 'int a;\n', '.github/ci.yml': 'on: push\n' * 20, 'src/old.cpp': 'int old;\n' * 20})
        self.git('-C', str(self.repo), 'checkout', '-qb', 'fix')

    def git(self, *args):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True, env=self.env)

    def commit(self, files, moves=()):
        for old, new in moves:
            (self.repo / old).rename(self.repo / new)
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
        self.git('-C', str(self.repo), 'add', '-A')
        self.git('-C', str(self.repo), 'commit', '-qm', 'x')

    def reset(self):
        self.git('-C', str(self.repo), 'reset', '-q', '--hard', 'main')

    def gate(self):
        """(passed, log) of the checks a fix goes through."""
        log = self.dir / 'logs/validation.log'
        log.unlink(missing_ok=True)
        run = subprocess.run([str(self.dir / 'bin/validate-diff.sh'), str(self.repo)], capture_output=True, text=True,
                             env={**self.env, 'CODEGUARD_SCAN_BIN': '/nonexistent'})
        return run.returncode == 0, (log.read_text() if log.exists() else '') + run.stderr

    def scan(self):
        run = subprocess.run([str(self.dir / 'bin/codeguard-scan.sh'), str(self.repo), 'pr', '1'], capture_output=True,
                             text=True, env=self.env)
        return sorted(f['file'] for f in json.loads(run.stdout)['findings'])

    def test_a_plain_fix_passes(self):
        self.commit({'src/a.cpp': 'int a;\nint größe;\n', 'src/two words.cpp': 'int b;\n',
                     'resources/icon.png': bytes(range(256)) * 9})
        passed, log = self.gate()
        self.assertTrue(passed, log)

    def test_nothing_hides_from_the_fix_checks(self):
        for name, files in {
            'marked binary': {'src/a.cpp': f'int a;\n// {KEY}\n', 'resources/x': 'x', '.git/info/attributes': '* -diff\n'},
            'zero byte': {'src/a.cpp': f'int a;\n\0// {KEY}\n'},
            'broken text before it': {'src/a.cpp': b'int a;\n\xff\xfe // ' + KEY.encode() + b'\n'},
            'secret after broken text': {'src/a.cpp': b'int a;\n// \xff\n// hunter2\n'},
            'attributes': {'src/.gitattributes': '*.cpp -diff\n'},
            'space in the name': {'src/a .github/x.yml': 'x\n'},
            'line feed in the name': {'src/a\n.github/x.yml': 'x\n'},
        }.items():
            with self.subTest(name):
                self.commit(files)
                passed, log = self.gate()
                self.assertFalse(passed, log)
                self.assertIn('BLOCKED', log)
                (self.repo / '.git/info/attributes').unlink(missing_ok=True)
                self.reset()

    def test_a_moved_file_counts_under_both_names(self):
        self.commit({}, moves=[('.github/ci.yml', 'src/ci.yml')])
        passed, log = self.gate()
        self.assertFalse(passed)
        self.assertIn('Protected file modified: .github/ci.yml', log)

    def test_an_unreadable_change_is_refused(self):
        self.git('-C', str(self.repo), 'branch', '-qD', 'main')
        self.assertFalse(self.gate()[0])

    def test_suspicious_calls_are_logged(self):
        self.commit({'src/a.cpp': 'int a;\nsystem ("x");\n'})
        passed, log = self.gate()
        self.assertEqual((passed, 'Suspicious pattern found: system' in log), (True, True), log)

    def test_every_changed_source_file_is_scanned(self):
        names = ['src/a.cpp', 'src/two words.cpp', 'src/größe.cpp', 'src/x.hpp', 'src/[b].cpp', 'src/new.cpp']
        self.commit({**{n: 'int a;\nint b;\n' for n in names[:-1]}, '.gitattributes': '* -diff\n'},
                    moves=[('src/old.cpp', 'src/new.cpp')])
        self.assertEqual(self.scan(), sorted(names))

    def test_triage_reads_all_of_a_change(self):
        for name, files in {
            'marked binary': {'src/core/A.cpp': 'x\nsystem("x");\n', '.gitattributes': '* -diff\n'},
            'carriage return': {'src/core/A.cpp': 'x\n// fine\rsystem("x");\n'},
            'form feed': {'src/core/A.cpp': 'x\n\fsystem("x");\n'},
            'looks like a header': {'src/core/A.cpp': 'x\n++ b/docs/a.md\nsystem("x");\n'},
            'unusual name': {'src/core/Größe "1".cpp': 'x\nsystem("x");\n'},
        }.items():
            with self.subTest(name):
                self.commit(files)
                found = triage.triage(triage.worktree_diff(str(self.repo), 'main'), db_path='/nonexistent')
                self.assertEqual((found['required'], found['files']), (True, [n for n in files if n.endswith('.cpp')]), found)
                self.reset()


class Reader(unittest.TestCase):
    def test_changed_lines_are_not_headers(self):
        diff = ('diff --git a/src/a.cpp b/src/a.cpp\n--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ -1,2 +1,3 @@ void f()\n'
                '--- a/src/b.cpp\n+++ b/src/b.cpp\n+@@ -9,9 +9,9 @@\n+diff --git a/x b/x\n-y\n\\ No newline at end of file\n'
                'diff --git a/src/c.cpp b/src/c.cpp\n--- a/src/c.cpp\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n')
        self.assertEqual(codegraph_pr.changed_paths(diff), ['src/a.cpp'])
        self.assertEqual(codegraph_pr.parse_ranges(diff)['ranges'], {'src/a.cpp': [(1, 2)], 'src/c.cpp': [(1, 1)]})
        self.assertEqual([v for k, v in codegraph_pr.diff_lines(diff) if k == '+'],
                         ['++ b/src/b.cpp', '@@ -9,9 +9,9 @@', 'diff --git a/x b/x'])


if __name__ == '__main__':
    unittest.main()
