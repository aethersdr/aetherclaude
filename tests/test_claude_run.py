"""Claude Code in a service of its own (bin/claude-run)."""
import importlib.util
import json
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / 'bin/claude-run'
UNITS = ROOT / 'config/systemd'
loader = SourceFileLoader('claude_run', str(RUN))
claude_run = importlib.util.module_from_spec(importlib.util.spec_from_loader('claude_run', loader))
loader.exec_module(claude_run)


class ClaudeRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / 'claude.sock'
        self.env = {'PATH': f'{self.dir}:{os.environ["PATH"]}', 'HOME': tmp.name, 'AC_CLAUDE_SOCKET': str(self.path),
                    'AETHER_TRACE_ID': 'trace', 'GH_TOKEN': 'hidden', 'OTEL_SERVICE_NAME': 'agent'}

    def claude(self, body):
        script = self.dir / 'claude'
        script.write_text('#!/bin/bash\n' + body)
        script.chmod(0o755)

    def listen(self, callers=pwd.getpwuid(os.getuid()).pw_name):
        """Accepts connections as systemd does, one service each."""
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.path))
        server.listen()
        self.addCleanup(server.close)
        env = {'PATH': os.environ['PATH'], 'UNIT': 'yes', 'AC_CLAUDE_CALLERS': callers}

        def accept():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    self.service = subprocess.Popen([sys.executable, '-I', str(RUN), 'serve'], stdin=conn, env=env,
                                                    stderr=subprocess.DEVNULL)
        threading.Thread(target=accept, daemon=True).start()

    def run_it(self, *args, given='', **kw):
        return subprocess.run([str(RUN), 'claude', *args], env=self.env, input=given, capture_output=True, text=True,
                              cwd=self.dir, timeout=20, **kw)

    def test_same_result_with_and_without_the_service(self):
        self.claude('echo "$PWD|$AETHER_TRACE_ID|$OTEL_SERVICE_NAME|$#|$2|$(cat)"; echo problem >&2; exit 7')
        prompt = 'two\nlines é $HOME' + 'x' * 100000
        direct = self.run_it('-p', prompt, given='input')
        self.listen()
        served = self.run_it('-p', prompt, given='input')
        self.assertEqual(self.run_it('-p', given='é' * 200000).stdout.count('é'), 200000)
        self.assertEqual((served.returncode, served.stdout, served.stderr), (direct.returncode, direct.stdout, direct.stderr))
        self.assertEqual(served.returncode, 7)
        self.assertIn('|trace|agent|2|two\nlines é $HOME', served.stdout)

    def test_no_start_in_place_where_only_the_service_may(self):
        self.claude('touch ran')
        self.env['AC_CLAUDE_SERVICE_ONLY'] = '1'
        self.assertEqual(self.run_it('-p', 'x').returncode, 1)
        self.assertFalse((self.dir / 'ran').exists())

    def test_only_the_run_variables_are_passed_on(self):
        self.claude('echo "[$GH_TOKEN][$UNIT]"')
        self.listen()
        self.assertEqual(self.run_it('-p', 'x').stdout, '[][yes]\n')

    def test_large_output(self):
        self.claude('head -c 3000000 /dev/zero | tr "\\0" a')
        self.listen()
        self.assertEqual(len(self.run_it('-p', 'x').stdout), 3000000)

    def stopped(self, sig):
        self.claude('echo $$ > pid; exec sleep 60')
        self.listen()
        client = subprocess.Popen([str(RUN), 'claude', '-p', 'x'], env=self.env, cwd=self.dir, stdin=subprocess.DEVNULL)
        pid = self.dir / 'pid'
        end = time.monotonic() + 10
        while not (pid.exists() and pid.read_text().strip()) and time.monotonic() < end:
            time.sleep(0.05)
        client.send_signal(sig)
        code = client.wait(10)
        self.service.wait(10)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        return code

    def test_stopping_the_client_stops_a_silent_claude(self):
        self.assertEqual(self.stopped(signal.SIGTERM), 143)

    def test_killing_the_client_stops_a_silent_claude(self):
        self.assertEqual(self.stopped(signal.SIGKILL), -signal.SIGKILL)

    def test_a_service_that_dies_is_an_error(self):
        self.claude('kill -9 $PPID')
        self.listen()
        out = self.run_it('-p', 'x')
        self.assertEqual(out.returncode, 1)
        self.assertIn('ended without a result', out.stderr)

    def test_only_known_accounts_are_served(self):
        self.claude('touch ran')
        self.listen(callers='somebody')
        self.assertEqual(self.run_it('-p', 'x').returncode, 1)
        self.assertFalse((self.dir / 'ran').exists())
        self.assertEqual(claude_run.CALLERS, ['aetherclaude', 'acorch'])
        self.assertNotIn('AC_CLAUDE_CALLERS', (UNITS / 'ac-claude@.service').read_text())
        self.assertRegex((UNITS / 'ac-dashboard.service').read_text(), r'InaccessiblePaths=.*-/run/ac-claude\.sock')

    def test_only_known_programs_are_started(self):
        for argv in (['bash', '-c', 'true'], ['../bin/run-agent.sh'], ['sign-in', 'x'], ['']):
            with self.assertRaises(ValueError):
                claude_run.command(argv)
            self.assertNotEqual(subprocess.run([str(RUN), *argv], env=self.env, capture_output=True).returncode, 0)

    def test_sign_in_time(self):
        def ask():
            return int(subprocess.run([str(RUN), 'sign-in'], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                                      text=True, timeout=20).stdout)
        self.assertEqual(ask(), -1)
        creds = self.dir / '.claude/.credentials.json'
        creds.parent.mkdir()
        creds.write_text(json.dumps({'claudeAiOauth': {'expiresAt': (time.time() + 1000) * 1000}}))
        self.assertAlmostEqual(ask(), 1000, delta=20)
        self.listen()
        self.assertAlmostEqual(ask(), 1000, delta=20)
        # The service names the folder of the sign-in.
        self.env['CLAUDE_SECURESTORAGE_CONFIG_DIR'] = str(self.dir / 'elsewhere')
        self.assertEqual(int(subprocess.run([str(RUN), 'sign-in-time'], env=self.env, capture_output=True, text=True).stdout), -1)

    def test_tools_run_in_the_service(self):
        for name in claude_run.TOOLS:
            self.assertTrue(os.access(ROOT / 'bin' / name, os.X_OK), name)
        text = (ROOT / 'bin/run-agent.sh').read_text()
        self.assertEqual(re.findall(r'claude-run" ([a-z-]+\.\w+)', text), ['antares-pr.py', 'fuzz-finding.sh'])
        self.listen()
        out = subprocess.run([str(RUN), 'antares-pr.py', '--repo', str(self.dir), '--diff', '-', '--pr', '1',
                              '--out', str(self.dir / 'out.json')], env=self.env, input='', capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, json.loads(out.stdout)['verdict']), (0, 'skipped'), out.stderr)
        self.assertEqual(json.loads((self.dir / 'out.json').read_text())['issue'], '1')

    def test_every_caller_goes_through_it(self):
        for name in ('run-agent.sh', 'batch-triage.sh'):
            text = re.sub(r'^\s*#.*', '', (ROOT / 'bin' / name).read_text(), flags=re.M)
            self.assertEqual(re.findall(r'(\S+) claude -p(?= )', text), ['"$AC_BIN/claude-run"'], name)
            self.assertEqual(len(re.findall(r'<<<"\$prompt"', text)), 1, name)   # an argument may only have 128 KB

    def test_unit(self):
        unit = (UNITS / 'ac-claude@.service').read_text()
        for line in ('User=aetherclaude', 'PrivatePIDs=yes', 'NoNewPrivileges=yes', 'ProtectSystem=strict'):
            self.assertIn(line + '\n', unit)
        self.assertNotIn('LoadCredential', unit)
        # A build started by Claude has the same settings as one started by the run.
        run = (UNITS / 'ac-run@.service').read_text()
        for line in re.findall(r'^(?:Environment|SupplementaryGroups|Slice|MemoryMax|TasksMax)=.*', run, re.M):
            self.assertIn(line + '\n', unit)
        self.assertIn('SocketMode=0660\n', (UNITS / 'ac-claude.socket').read_text())

    def test_what_a_session_can_leave_behind(self):
        """Only these outlive a run; all else in the home is new or read-only."""
        unit = (UNITS / 'ac-claude@.service').read_text()
        self.assertIn('TemporaryFileSystem=/home/aetherclaude:', unit)
        kept = set(re.findall(r'^BindPaths=[^:\n]+:(\S+)$', unit, re.M)) | set(re.search(r'^ReadWritePaths=(.*)$', unit, re.M)[1].split())
        self.assertEqual(kept, {'/srv/aetherclaude/worktrees', '/home/aetherclaude/.claude/projects', '/home/aetherclaude/.cache/ccache',
                                '/var/lib/ac-sign-in', '/srv/aetherclaude/data', '/srv/aetherclaude/logs', '/run/aetherclaude'})
        fixed = dict(m[::-1] for m in re.findall(r'^BindReadOnlyPaths=([^:\n]+):(\S+)$', unit, re.M))
        for name in ('settings.json', 'mcp-servers.json', 'agents'):
            self.assertEqual(fixed['/home/aetherclaude/.claude/' + name], '/srv/aetherclaude/repo/config/claude/' + name)
            self.assertTrue((ROOT / 'config/claude' / name).exists())

    def test_settings(self):
        settings = json.loads((ROOT / 'config/claude/settings.json').read_text())
        deny = [r.replace('/Users/aetherclaude/', '/home/aetherclaude/')
                for r in json.loads((ROOT / 'config/claude/deny-tools.json').read_text())['deny']]
        self.assertEqual(settings['permissions']['deny'][:len(deny)], deny)
        self.assertEqual(len(settings['permissions']['deny']), len(deny) + 4)   # the connector's folders
        unit = (UNITS / 'ac-claude@.service').read_text()
        folder = re.search(r'^Environment=CLAUDE_SECURESTORAGE_CONFIG_DIR=(\S+)$', unit, re.M)[1]
        for rule in (f'Read(/{folder}/**)', f'Edit(/{folder}/**)', f'Bash(*{Path(folder).name}*)'):
            self.assertIn(rule, deny)
        self.assertEqual(settings['env']['CLAUDE_CODE_DISABLE_AUTO_MEMORY'], '1')   # it would be kept with the transcripts
        for event in ('PreToolUse', 'PostToolUse', 'UserPromptSubmit', 'SessionStart', 'Stop'):
            self.assertIn('defenseclaw-hook-post', json.dumps(settings['hooks'][event]))


class OwnRepository(unittest.TestCase):
    """What goes from a worktree into Claude's repository, and back."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.settings = {'GIT_CONFIG_GLOBAL': str(self.dir / 'gitconfig'), 'GIT_CONFIG_SYSTEM': '/dev/null'}
        (self.dir / 'gitconfig').write_text('[user]\nname = t\nemail = t@t\n[init]\ndefaultBranch = main\n')
        for key, value in self.settings.items():
            old = os.environ.get(key)
            os.environ[key] = value
            self.addCleanup(lambda k=key, v=old: os.environ.pop(k) if v is None else os.environ.update({k: v}))
        up = self.dir / 'upstream'
        up.mkdir()
        self.git(up, 'init', '-q')
        for n in range(3):
            (up / 'file').write_text(f'{n}\n')
            (up / 'tool.sh').write_text('true\n')
            self.git(up, 'add', '-A')
            self.git(up, 'commit', '-qm', f'commit {n}')
        self.repo = self.dir / 'repo'
        self.git(self.dir, 'clone', '-q', '--depth=1', f'file://{up}', str(self.repo))
        self.wt, self.own = self.dir / 'worktrees/issue-1', self.dir / 'own/issue-1'
        self.own.parent.mkdir()
        self.git(self.repo, 'worktree', 'add', '-q', str(self.wt), '-b', 'aetherclaude/issue-1', 'main')

    def git(self, cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

    def build(self):
        self.request = claude_run.describe(str(self.wt))
        claude_run.build(str(self.own), self.request)

    def back(self, **changes):
        work = {'h': b'', 'b': b'', 'p': b''}
        service = claude_run.Service(None)
        service.copy = {'cwd': str(self.own), 'copy': self.request}
        service.send = lambda kind, data: work.update({kind.decode(): work[kind.decode()] + data})
        service.send_work()
        claude_run.take(str(self.wt), self.request['base'], {**work, **changes})

    def test_commits_and_loose_changes_come_back(self):
        (self.wt / 'before').write_text('from an earlier attempt')
        self.build()
        self.assertEqual((self.own / 'before').read_text(), 'from an earlier attempt')
        self.assertEqual(self.git(self.own, 'branch', '--show-current'), 'aetherclaude/issue-1')
        self.assertEqual(self.git(self.own, 'log', '--oneline', 'main..HEAD'), '')
        (self.own / 'file').write_text('fixed\n')
        (self.own / 'tool.sh').chmod(0o755)
        self.git(self.own, 'commit', '-qam', 'the fix')
        (self.own / 'file').write_text('more\n')
        (self.own / 'new').write_bytes(bytes(range(256)))
        self.back()
        self.assertEqual(self.git(self.wt, 'log', '--format=%s', 'main..HEAD'), 'the fix')
        self.assertEqual(self.git(self.wt, 'branch', '--show-current'), 'aetherclaude/issue-1')
        self.assertTrue(os.access(self.wt / 'tool.sh', os.X_OK))
        self.assertEqual(self.git(self.wt, 'status', '--porcelain').split('\n'), ['M file', '?? before', '?? new'])
        self.assertEqual((self.wt / 'new').read_bytes(), bytes(range(256)))
        self.assertEqual(self.git(self.repo, 'for-each-ref', 'refs/ac'), '')

    def test_work_on_a_head_without_mains_latest_commits(self):
        (self.repo / 'later').write_text('x')
        self.git(self.repo, 'add', 'later')
        self.git(self.repo, 'commit', '-qm', 'later on main')
        self.build()
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        self.assertEqual((self.request['base'], self.request['main'] == head), (head, False))
        (self.own / 'file').write_text('fixed\n')
        self.git(self.own, 'commit', '-qam', 'the fix')
        self.back()
        self.assertEqual(self.git(self.wt, 'log', '--format=%s', head + '..HEAD'), 'the fix')

    def test_a_second_session_continues_and_may_rewrite(self):
        self.build()
        self.git(self.own, 'commit', '-q', '--allow-empty', '-m', 'one')
        self.back()
        self.own = self.dir / 'own/again'
        self.build()
        self.assertEqual(self.git(self.own, 'log', '-1', '--format=%s'), 'one')
        self.git(self.own, 'commit', '-q', '--allow-empty', '--amend', '-m', 'one, better')
        self.git(self.own, 'checkout', '-q', '-b', 'elsewhere')
        self.back()
        self.assertEqual(self.git(self.wt, 'log', '--format=%s', 'main..HEAD'), 'one, better')

    def test_nothing_done(self):
        self.build()
        before = self.git(self.wt, 'rev-parse', 'HEAD')
        self.back()
        self.assertEqual(self.git(self.wt, 'rev-parse', 'HEAD'), before)
        self.assertEqual(self.git(self.wt, 'status', '--porcelain'), '')

    def test_settings_and_hooks_stay_behind(self):
        self.build()
        mark = self.dir / 'ran'
        self.git(self.own, 'commit', '-q', '--allow-empty', '-m', 'fix')
        for name in ('reference-transaction', 'post-checkout', 'post-index-change'):
            hook = self.own / '.git/hooks' / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(f'#!/bin/sh\ntouch {mark}\n')
            hook.chmod(0o755)
        (self.own / '.gitattributes').write_text('* filter=x\n')
        self.git(self.own, 'config', 'filter.x.smudge', f'touch {mark}; cat')
        self.git(self.own, 'config', 'core.fsmonitor', f'touch {mark}; false')
        settings = (self.repo / '.git/config').read_text()
        self.back()
        mark.unlink(missing_ok=True)   # git in Claude's repository may have run them
        for args in (('status',), ('reset', '-q', '--hard'), ('checkout', '-q', '--', '.'), ('diff', 'main')):
            self.git(self.wt, *args)
        self.assertFalse(mark.exists())
        self.assertEqual((self.repo / '.git/config').read_text(), settings)

    def test_refused(self):
        self.build()
        before = self.git(self.wt, 'rev-parse', 'HEAD')
        self.git(self.own, 'checkout', '-q', '--orphan', 'other')
        self.git(self.own, 'commit', '-qm', 'without main')
        with self.assertRaises(subprocess.CalledProcessError):
            self.back()
        for head in (b'', b'--force', b'g' * 40, b'0' * 40):
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.back(h=head)
        self.assertEqual(self.git(self.wt, 'rev-parse', 'HEAD'), before)
        self.assertEqual(self.git(self.repo, 'for-each-ref', 'refs/ac'), '')

    def test_a_patch_stays_in_the_worktree(self):
        self.build()
        for name in ('../outside', '.git/config', '/tmp/outside'):
            patch = f'diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+x\n'
            with self.assertRaises(subprocess.CalledProcessError):
                self.back(p=patch.encode())
        self.assertFalse((self.dir / 'worktrees/outside').exists())


if __name__ == '__main__':
    unittest.main()
