"""Claude Code in a service of its own (bin/claude-run)."""
import os
from pathlib import Path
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

    def listen(self):
        """Accepts connections as systemd does, one service each."""
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.path))
        server.listen()
        self.addCleanup(server.close)
        env = {'PATH': os.environ['PATH'], 'UNIT': 'yes'}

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
        self.assertEqual((served.returncode, served.stdout, served.stderr), (direct.returncode, direct.stdout, direct.stderr))
        self.assertEqual(served.returncode, 7)
        self.assertIn('|trace|agent|2|two\nlines é $HOME', served.stdout)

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

    def test_only_claude_is_started(self):
        self.assertNotEqual(subprocess.run([str(RUN), 'bash', '-c', 'true'], env=self.env, capture_output=True).returncode, 0)

    def test_every_caller_goes_through_it(self):
        for name in ('run-agent.sh', 'batch-triage.sh'):
            text = re.sub(r'^\s*#.*', '', (ROOT / 'bin' / name).read_text(), flags=re.M)
            self.assertEqual(re.findall(r'(\S+) claude -p "\$prompt"', text), ['"$AC_BIN/claude-run"'], name)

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


if __name__ == '__main__':
    unittest.main()
