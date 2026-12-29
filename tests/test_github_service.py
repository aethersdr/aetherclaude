"""The GitHub MCP service (bin/github-mcp-server.js as ac-github@) and its relay."""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')
TRACE = '0' * 36
PARENT = '00-' + 'a' * 32 + '-' + 'b' * 16 + '-01'


def call(number, name, **args):
    return {'jsonrpc': '2.0', 'id': number, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}


class RefusingProxy:
    """Stands in for tinyproxy and refuses every host, so nothing leaves this machine."""
    def __enter__(self):
        self.sock = socket.create_server(('127.0.0.1', 0))
        threading.Thread(target=self.serve, daemon=True).start()
        return f'http://127.0.0.1:{self.sock.getsockname()[1]}'

    def serve(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            with client:
                client.recv(4096)
                client.sendall(b'HTTP/1.1 403 Filtered\r\n\r\n')

    def __exit__(self, *_):
        self.sock.close()


@unittest.skipUnless(NODE, 'needs node')
class Service(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def serve(self, *messages, context=None):
        key = subprocess.run(['openssl', 'genrsa', '2048'], capture_output=True, text=True, check=True).stdout
        (self.dir / 'app-key').write_text(key)
        (self.dir / 'env').write_text('GITHUB_APP_ID=1\nWEBHOOK_SECRET=abcdefgh12345678\n')
        ours, theirs = socket.socketpair()
        with RefusingProxy() as proxy, ours:
            env = {'PATH': os.environ['PATH'], 'HOME': '/', 'AC_GITHUB_SERVICE': '1', 'HTTPS_PROXY': proxy,
                   'CREDENTIALS_DIRECTORY': str(self.dir), 'LOGS_DIRECTORY': str(self.dir)}
            p = subprocess.Popen([NODE, str(ROOT / 'bin/github-mcp-server.js')], stdin=theirs, stdout=theirs, env=env)
            theirs.close()
            ours.settimeout(20)
            for m in ({'context': context or {}}, *messages):
                ours.sendall(json.dumps(m).encode() + b'\n')
            f = ours.makefile()
            replies = [json.loads(f.readline()) for _ in messages]
            ours.shutdown(socket.SHUT_WR)
            self.assertEqual(p.wait(20), 0)
        return replies

    def test_calls_are_answered_and_logged_on_the_runs_trace(self):
        tools, read = self.serve({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, call(2, 'read_issue', issue_number=7),
                                 context={'trace_id': TRACE, 'traceparent': PARENT})
        self.assertIn('create_pr_review', [t['name'] for t in tools['result']['tools']])
        self.assertIn('Proxy CONNECT 403', read['result']['content'][0]['text'])
        entry = json.loads((self.dir / 'mcp-audit.log').read_text())
        self.assertEqual((entry['operation'], entry['trace_id'], entry['args_data']), ('read_issue', TRACE, {'issue_number': 7}))

    def test_a_bad_context_is_ignored(self):
        self.serve(call(1, 'read_issue', issue_number=7), context={'trace_id': '../x', 'traceparent': 5})
        self.assertIsNone(json.loads((self.dir / 'mcp-audit.log').read_text())['trace_id'])

    def test_only_well_formed_calls_reach_github(self):
        bad = [call(1, 'add_labels', issue_number=7, labels=['bug', x]) for x in
               ('aetherclaude-eligible', ' AetherClaude-Eligible ', 'no-claude', 'claude-active', 'RFC Approved')]
        bad += [call(1, 'add_labels', issue_number=7, labels=x) for x in ('bug', [], [5], [''], ['x'] * 16)]
        bad += [call(1, 'read_issue', issue_number=x) for x in ('7/labels', '../7', 0, -7, 1.5, None, [7, 8])]
        bad += [call(1, 'read_issue'), call(1, 'get_check_runs', sha='main'), call(1, 'get_check_runs', sha='abcdef1/../x'),
                call(1, 'get_ci_run_log', run_id='1?x'), call(1, 'list_pr_files', pr_number='7#')]
        for reply, asked in zip(self.serve(*bad), bad):
            with self.subTest(asked['params']):
                self.assertIn('Error: BLOCKED', reply['result']['content'][0]['text'])
        for gone in self.serve(call(1, 'close_issue', issue_number=7), call(1, 'remove_label', issue_number=7, label='bug'),
                               call(1, 'constructor')):
            self.assertIn('Unknown tool', gone['result']['content'][0]['text'])
        good = [call(1, 'add_labels', issue_number=7, labels=['maintainer-review', 'New Feature', 'priority: high']),
                call(1, 'read_issue', issue_number='7'), call(1, 'get_check_runs', sha='40a5078'),
                call(1, 'get_check_runs', sha='a' * 40), call(1, 'get_ci_run_log', run_id=20443213344)]
        for reply in self.serve(*good):   # turned away by the test's proxy, not before
            self.assertIn('Proxy CONNECT 403', reply['result']['content'][0]['text'])
        log = [json.loads(x) for x in (self.dir / 'mcp-audit.log').read_text().splitlines()]
        self.assertIn(['maintainer-review', 'New Feature', 'priority: high'], [e['args_data'].get('labels') for e in log])

    def test_an_issue_is_labelled_a_few_times_at_most(self):
        replies = self.serve(*[call(1, 'add_labels', issue_number=7, labels=['bug'])] * 5)
        self.assertEqual(sum('RATE LIMITED' in r['result']['content'][0]['text'] for r in replies), 1)

    def test_unit_keeps_the_key_from_the_agent(self):
        unit = (ROOT / 'config/systemd/ac-github@.service').read_text()
        self.assertIn('User=acgithub\n', unit)
        self.assertIn('LoadCredential=app-key:', unit)
        self.assertNotIn('EnvironmentFile', unit)
        self.assertIn('IPAddressDeny=any\nIPAddressAllow=localhost\n', unit)
        sock = (ROOT / 'config/systemd/ac-github.socket').read_text()
        self.assertIn('SocketGroup=aetherclaude\nSocketMode=0660\nAccept=yes\n', sock)

    def test_scrub_removes_framework_tags(self):
        def scrub(text):
            return subprocess.run([str(ROOT / 'bin/bot-cost.py'), 'scrub'], input=text, capture_output=True, text=True,
                                  check=True).stdout
        self.assertEqual(scrub('plain  text\n\n\n'), 'plain  text\n\n\n')
        long = 'A real answer that is long enough to be posted on its own.'
        self.assertEqual(scrub(long + '<system-reminder>x</system-reminder>'), long)
        self.assertIn('blocked by output sanitizer', scrub('<system-reminder>x</system-reminder>'))


@unittest.skipUnless(NODE, 'needs node')
class Relay(unittest.TestCase):
    def relay(self, messages, answer):
        """Run the relay against a socket played here. Returns what the service and Claude received, and the cost calls."""
        with tempfile.TemporaryDirectory() as tmp:
            path, cost, log = f'{tmp}/s', Path(tmp, 'cost'), Path(tmp, 'log')
            cost.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = wrap ] && cat && printf " +footer"\nexit 0\n')
            cost.chmod(0o755)
            got = []
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(path)
                server.listen()
                server.settimeout(20)

                def play():
                    client, _ = server.accept()
                    with client, client.makefile('r') as f:
                        for line in f:
                            got.append(json.loads(line))
                            if 'id' in got[-1]:
                                client.sendall((json.dumps(answer(got[-1])) + '\n').encode())
                t = threading.Thread(target=play)
                t.start()
                env = {'PATH': os.environ['PATH'], 'AC_GITHUB_SOCKET': path, 'AC_BOT_COST': str(cost),
                       'AETHER_TRACE_ID': TRACE, 'TRACEPARENT': PARENT}
                p = subprocess.run([NODE, str(ROOT / 'bin/github-mcp-relay.js')], env=env, capture_output=True, text=True,
                                   timeout=20, input=''.join(json.dumps(m) + '\n' for m in messages))
                t.join(20)
            self.assertEqual(p.returncode, 0, p.stderr)
            return got, [json.loads(x) for x in p.stdout.splitlines()], log.read_text().splitlines() if log.exists() else []

    @staticmethod
    def answer(m):
        text = json.dumps({'id': 1, 'url': 'https://github.com/x'})
        return {'jsonrpc': '2.0', 'id': m['id'], 'result': {'content': [{'type': 'text', 'text': text}]}}

    def test_posts_get_the_footer_and_their_address(self):
        got, seen, cost = self.relay([call(1, 'create_pr_review', pr_number=7, body='Grüße\n📻')], self.answer)
        self.assertEqual(got[0], {'context': {'trace_id': TRACE, 'traceparent': PARENT}})
        self.assertEqual(got[1]['params']['arguments'], {'pr_number': 7, 'body': 'Grüße\n📻 +footer'})
        self.assertEqual(seen, [self.answer({'id': 1})])
        self.assertEqual(cost, ['wrap --kind pr_review --target pr:7 --body -',
                                'backfill-url --target pr:7 --url https://github.com/x'])

    def test_other_messages_pass_unchanged(self):
        messages = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}, call(2, 'read_issue', issue_number=7),
                    call(3, 'toString', body='x')]
        got, seen, cost = self.relay(messages, self.answer)
        self.assertEqual((got[1:], len(seen), cost), (messages, 3, []))

    def test_every_posting_tool_is_covered(self):
        server, relay = ((ROOT / 'bin' / f).read_text() for f in ('github-mcp-server.js', 'github-mcp-relay.js'))
        posting = set(re.findall(r"case '(\w+)': \{(?:(?!case ').)*?attachCostFooter", server, re.S))
        self.assertEqual(posting, set(re.findall(r'^    (\w+): a =>', relay, re.M)))
        self.assertEqual(len(posting), 4)

    def test_no_service_is_an_error(self):
        p = subprocess.run([NODE, str(ROOT / 'bin/github-mcp-relay.js')], env={'AC_GITHUB_SOCKET': '/nonexistent'},
                           capture_output=True, text=True, timeout=20, input='')
        self.assertEqual(p.returncode, 1)


if __name__ == '__main__':
    unittest.main()
