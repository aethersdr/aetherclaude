"""The service that hands out GitHub tokens and checks text for the host's secrets."""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
import github_control  # noqa: E402

SERVE = '''
import sys, types
sys.path.insert(0, sys.argv[1])
import github_control as g
g.pwd = types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_name=sys.argv[2]))
g.INGEST_URL = sys.argv[3]
g.serve()
'''


class Service:
    """github_control.py serve, one process per connection, as systemd runs it."""

    def __init__(self, tmp, env='SOME_TOKEN=hunter2secret\nWEBHOOK_SECRET="signing-key"\nPLAIN=ordinary-words\n',
                 caller='aetherclaude', ingest='http://127.0.0.1:9/'):
        self.bin, creds = tmp / 'service', tmp / 'creds'
        for folder in (self.bin, creds):
            folder.mkdir()
        shutil.copy(BIN / 'github_control.py', self.bin)
        script = self.bin / 'github-app-token.sh'
        script.write_text('#!/bin/sh\necho "ghs_test$1"\n')
        script.chmod(0o755)
        (creds / 'env').write_text(env)
        self.args = [str(self.bin), caller, ingest]
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'CREDENTIALS_DIRECTORY': str(creds), 'LOGS_DIRECTORY': str(tmp)}
        self.path, self.log = str(tmp / 'control.sock'), tmp / 'control.jsonl'
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            with client:
                subprocess.run([sys.executable, '-B', '-c', SERVE, *self.args], stdin=client, env=self.env,
                               stderr=subprocess.DEVNULL)

    def close(self):
        self.listener.close()


class Control(unittest.TestCase):
    def service(self, **conf):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = Service(Path(tmp.name), **conf)
        self.addCleanup(service.close)
        patch = mock.patch.object(github_control, 'SOCKET', service.path)
        patch.start()
        self.addCleanup(patch.stop)
        return service

    def client(self, service, *args, data=''):
        return subprocess.run([str(BIN / 'github_control.py'), *args], input=data, capture_output=True, text=True,
                              env={'PATH': os.environ['PATH'], 'AC_GITHUB_CONTROL': service.path})

    def test_tokens(self):
        service = self.service()
        self.assertEqual(self.client(service, 'token').stdout, 'ghs_test\n')
        script = [str(BIN / 'github-app-token.sh'), '--git-only']
        done = subprocess.run(script, capture_output=True, text=True,
                              env={'PATH': os.environ['PATH'], 'AC_GITHUB_CONTROL': service.path})
        self.assertEqual(done.stdout, 'ghs_test--git-only\n', done.stderr)
        log = service.log.read_text()
        self.assertEqual(json.loads(log.splitlines()[0])['request'], 'token')
        self.assertNotIn('ghs_', log)

    def test_the_dashboard_cannot_get_a_writing_token(self):
        service = self.service(caller='acdash')
        for kind in ([], ['--git-only']):
            self.assertEqual(self.client(service, 'token', *kind).stdout, 'ghs_test--read-only\n')

    def test_check(self):
        service = self.service()
        for text, code in (('fine, ordinary-words', 0), ('has hunter2secret in it', 3), ('signing-key', 3)):
            self.assertEqual(self.client(service, 'check', data=text).returncode, code, text)
        self.assertNotIn('hunter2', service.log.read_text())

    def test_no_answer_is_never_clean(self):
        for conf in ({'caller': 'somebody'}, {'env': 'PLAIN=ordinary-words\n'}):
            with self.subTest(conf):
                service = self.service(**conf)
                self.assertNotIn(self.client(service, 'check', data='x').returncode, (0, 3))
                with self.assertRaises(OSError):
                    github_control.contains_secret('x')
        with mock.patch.object(github_control, 'SOCKET', '/nonexistent/sock'), self.assertRaises(OSError):
            github_control.contains_secret('x')

    def test_only_known_callers_and_requests(self):
        refused = self.service(caller='somebody')
        self.assertNotEqual(self.client(refused, 'token').returncode, 0)
        self.service()
        self.assertEqual(github_control.ask('token --all'), '')

    def test_ingest_is_signed(self):
        got = []

        class Dashboard(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.rfile.read(int(self.headers['Content-Length'])), self.headers['X-Ingest-Signature']))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Dashboard)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.handle_request, daemon=True).start()
        service = self.service(ingest=f'http://127.0.0.1:{server.server_port}/')
        self.assertEqual(self.client(service, 'ingest', data='{"kind": "run"}').returncode, 0)
        self.assertEqual(got, [(b'{"kind": "run"}', hmac.new(b'signing-key', b'{"kind": "run"}', hashlib.sha256).hexdigest())])

    def test_the_diff_gate(self):
        text = (BIN / 'validate-diff.sh').read_text()
        gate = text[text.index('ADDED_LINES=$('):text.index('# --- Check 5: Binary')]
        service = self.service()
        for diff, sock, errors in (('+fine', service.path, 0), ('+hunter2secret', service.path, 1),
                                   ('-hunter2secret', service.path, 0), ('+fine', '/nonexistent/sock', 1)):
            with self.subTest(diff=diff, sock=sock):
                done = subprocess.run(['bash', '-euo', 'pipefail', '-c', f'log() {{ :; }}; ERRORS=0\n{gate}\necho $ERRORS'],
                                      env={'PATH': os.environ['PATH'], 'AC_BIN': str(BIN), 'DIFF_CONTENT': diff,
                                           'AC_GITHUB_CONTROL': sock}, capture_output=True, text=True)
                self.assertEqual(done.stdout.strip(), str(errors), done.stderr)

    def test_the_dashboard_logs_an_evaluation(self):
        question = json.dumps({'title': 'Größe', 'nested': {'input': 1}})
        for sent, code in (('row["input"]', 0), ('json.loads(row["input"])', 0), ('row', 0), ('"other"', 1)):
            with self.subTest(sent=sent), tempfile.TemporaryDirectory() as tmp:
                package = Path(tmp, 'splunk_ao')
                package.mkdir()
                (package / '__init__.py').write_text('')
                (package / 'experiments.py').write_text(f'''import json
def run_experiment(name, project, dataset, metrics, function):
    for row in dataset:
        try:
            print("LOGGED", name, function({sent}))
        except Exception:
            pass
''')
                done = subprocess.run([sys.executable, '-B', str(BIN / 'tetragon-dashboard.py'), '--ao-experiment'],
                                      input=json.dumps({'flow': 'triage', 'answers': [[question, 'a bug']]}),
                                      capture_output=True, text=True, env={'PATH': os.environ['PATH'], 'HOME': tmp, 'PYTHONPATH': tmp})
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertEqual('LOGGED aetherclaude-triage a bug' in done.stdout, code == 0)


if __name__ == '__main__':
    unittest.main()
