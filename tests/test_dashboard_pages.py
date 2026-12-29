"""The dashboard's pages show outside text as text, and requests stay within limits."""
import gzip
import hashlib
import hmac
import http.client
import importlib.util
import json
import re
import socket
import subprocess
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('tetragon_dashboard', ROOT / 'bin/tetragon-dashboard.py')
td = importlib.util.module_from_spec(spec)
spec.loader.exec_module(td)
LEADERBOARD = (ROOT / 'bin/leaderboard.html').read_text()
PAGES = {'ops': td.HTML, 'codegraph': td.CODEGRAPH_HTML, 'agent-walk': td.AGENT_WALK_HTML,
         'cartographer': td.CARTOGRAPHER_HTML, 'leaderboard': LEADERBOARD}
MARK = '<b id=x title="\'">'


def function(page, name):
    """One function of a page, up to the first closing brace in column 0."""
    start = page.index(f'function {name}(')
    line = page[start:page.index('\n', start)]
    return line if line.endswith('}') else page[start:page.index('\n}', start) + 2]


def node(code):
    return subprocess.run(['node', '-e', code], check=True, capture_output=True, text=True, timeout=60).stdout


class Text(unittest.TestCase):
    def test_every_page_escapes_quotes_too(self):
        for name in ('ops', 'agent-walk', 'cartographer'):
            out = json.loads(node(function(PAGES[name], 'esc') + function(PAGES[name], 'safeUrl') +
                                  f'console.log(JSON.stringify([esc({json.dumps(MARK)}),esc(0),esc(null),'
                                  'safeUrl("javascript:x"),safeUrl("https://a/\\"b")]))'))
            self.assertFalse(set(out[0]) & set('<>"\''), name)
            self.assertEqual(out[1:], ['0', '', '', 'https://a/&#34;b'])

    def test_event_feed(self):
        event = {k: MARK for k in ('time', 'type', 'uid', 'binary', 'policy', 'source', 'args')}
        out = node('const el={};const document={getElementById:()=>el};' +
                   ''.join(function(td.HTML, f) + ';' for f in ('esc', 'fmtTime', 'renderEvents')) +
                   f'renderEvents([{json.dumps(event)}],1,1);console.log(el.innerHTML)')
        self.assertNotIn('<b', out)
        self.assertIn('&#60;b id', out)

    def test_no_data_inside_click_handlers(self):
        for name, page in PAGES.items():
            self.assertNotIn("encodeURIComponent('${", page, name)
            self.assertNotIn("achOpen('${", page, name)
        self.assertIn('data-login="${esc(login)}"', LEADERBOARD)

    def test_recent_activity_is_escaped(self):
        part = td.HTML[td.HTML.index('for(const a of [...activity]'):td.HTML.index("document.getElementById('pols')")]
        for raw in ('${a.op}', '${title.', "'#'+num:", '${a.link', '${a.url'):
            self.assertNotIn(raw, part)


class Limits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = td._DashboardServer(('127.0.0.1', 0), td.H)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_row_limit(self):
        self.assertEqual([td.row_limit(q, 25, 100) for q in ({}, {'limit': ['-1']}, {'limit': ['0']}, {'limit': ['7']}, {'limit': ['999']})],
                         [25, 1, 1, 7, 100])
        source = (ROOT / 'bin/tetragon-dashboard.py').read_text()
        self.assertIsNone(re.search(r"int\((params|qs)\.get\('limit', \[[^\]]*\]\)", source.replace("int(params.get('limit', [default])", '')))

    def post(self, path, body=b'', **headers):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        self.addCleanup(c.close)
        c.request('POST', path, body, headers)
        return c.getresponse().status

    def test_too_large_or_odd_lengths_are_refused_before_reading(self):
        for path in ('/api/ingest', '/api/eval-ingest'):
            for length in ('-1', str(td.MAX_BODY + 1), 'x'):
                with socket.create_connection(('127.0.0.1', self.port), timeout=10) as s:
                    s.sendall(f'POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n'.encode())
                    self.assertIn(b' 413 ', s.recv(100))

    def test_the_time_limit_covers_the_request_not_the_answer(self):
        before, seen = (td.H.timeout, td.H.send_response), []
        try:
            td.H.timeout = 0.3
            td.H.send_response = lambda h, *a: (seen.append(h.connection.gettimeout()), before[1](h, *a))[1]
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
            self.addCleanup(c.close)
            c.request('GET', '/')
            c.getresponse().read()
            self.post('/api/ingest', b'{}')
            self.assertEqual(seen, [None, None])
            with socket.create_connection(('127.0.0.1', self.port), timeout=10) as s:
                s.sendall(b'POST /api/ingest HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\n')
                self.assertIn(b' 408 ', s.recv(100))
        finally:
            td.H.timeout, td.H.send_response = before

    def test_standings_are_compressed(self):
        before, data = td.leaderboard_data, {'all_time': ['row'] * 5000}
        try:
            td.leaderboard_data = lambda: data
            for encoding in ('gzip', 'identity'):
                c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
                self.addCleanup(c.close)
                c.request('GET', '/api/leaderboard', headers={'Accept-Encoding': encoding})
                r = c.getresponse()
                body = r.read()
                self.assertEqual((r.status, r.getheader('Content-Encoding')), (200, 'gzip' if encoding == 'gzip' else None))
                self.assertEqual(json.loads(gzip.decompress(body) if encoding == 'gzip' else body), data)
        finally:
            td.leaderboard_data = before

    def test_ingest_needs_a_signature_even_without_a_secret(self):
        body, before = b'{"events": []}', td.WEBHOOK_SECRET
        try:
            for secret in ('', 'made-up'):
                td.WEBHOOK_SECRET = secret
                good = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
                self.assertEqual(self.post('/api/ingest', body), 401)
                self.assertEqual(self.post('/api/ingest', body, **{'X-Ingest-Signature': good}), 200 if secret else 401)
        finally:
            td.WEBHOOK_SECRET = before


if __name__ == '__main__':
    unittest.main()
