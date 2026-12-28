"""Pushing a fix as a signed commit, against a stand-in for GitHub's API.

GitHub signs a commit only when the request names no author or committer, and
ends a request after 10 seconds, so every file is uploaded on its own.
"""
import base64
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest

from test_github_control import Service

SCRIPT = Path(__file__).resolve().parents[1] / 'bin/commit-signed.js'
FAKE = r'''
const https = require('https'), fs = require('fs'), {EventEmitter} = require('events');
const dir = process.env.FAKE_DIR, later = setImmediate;
global.setTimeout = f => later(f);
const conf = JSON.parse(fs.readFileSync(dir + '/conf.json'));
const failures = conf.failures || {};
let n = 0;
function answer(method, path, body) {
    const key = method + ' ' + path.replace(/^.*\/git\//, '');
    if (failures[key]) { failures[key]--; return [502, '']; }
    if (key.startsWith('GET ref/heads/')) return conf.head ? [200, {object: {sha: conf.head}}] : [404, {message: 'Not Found'}];
    if (key.startsWith('GET commits/')) return [200, {tree: {sha: 'tree-of-' + key.slice(12)}}];
    if (key === 'POST blobs') return [201, {sha: 'blob' + ++n}];
    if (key === 'POST trees') return [201, {sha: 'newtree'}];
    if (key === 'POST commits') return [201, {sha: 'newcommit', html_url: 'u', verification: {verified: true}}];
    return [200, {}];
}
https.request = (opts, cb) => {
    const req = new EventEmitter();
    let sent = '';
    req.write = d => { sent += d; };
    req.end = () => later(() => {
        const body = sent ? JSON.parse(sent) : null;
        const [status, reply] = answer(opts.method, opts.path, body);
        fs.appendFileSync(dir + '/log', JSON.stringify({call: opts.method + ' ' + opts.path, body, status}) + '\n');
        const res = new EventEmitter();
        res.statusCode = status;
        cb(res);
        res.emit('data', typeof reply === 'string' ? reply : JSON.stringify(reply));
        res.emit('end');
    });
    return req;
};
'''


def git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class SignedCommit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.up, self.wt = self.tmp / 'up', self.tmp / 'wt'
        git(self.tmp, 'init', '-q', '-b', 'main', str(self.up))
        for name in ('kept', 'edited', 'gone', 'run.sh'):
            (self.up / name).write_text(name + '\n' * 9)
        (self.up / 'run.sh').chmod(0o755)
        git(self.up, 'add', '-A')
        git(self.up, 'commit', '-q', '-m', 'one')
        self.old = git(self.up, 'rev-parse', 'HEAD')
        git(self.up, 'commit', '-q', '--allow-empty', '-m', 'two')
        self.main = git(self.up, 'rev-parse', 'HEAD')
        git(self.tmp, 'clone', '-q', str(self.up), str(self.wt))
        git(self.wt, 'checkout', '-q', '-b', 'fix')
        self.service = Service(self.tmp)
        self.addCleanup(self.service.close)
        (self.tmp / 'fake.js').write_text(FAKE)
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(self.tmp),
                    'AC_GITHUB_CONTROL': self.service.path, 'FAKE_DIR': str(self.tmp)}

    def push(self, files, removed=(), **conf):
        for name, text in files.items():
            (self.wt / name).write_text(text)
        for name in removed:
            (self.wt / name).unlink()
        git(self.wt, 'add', '-A')
        git(self.wt, 'commit', '-q', '-m', 'fix')
        (self.tmp / 'conf.json').write_text(json.dumps(conf))
        r = subprocess.run([shutil.which('node'), '-r', str(self.tmp / 'fake.js'), str(SCRIPT), 'bot/fix',
                            'Fix it (#1).\n\nWhy.\n', str(self.wt)], capture_output=True, text=True, timeout=60, cwd=self.tmp,
                           env=self.env)
        sent = self.tmp / 'log'
        self.calls = [json.loads(l) for l in sent.read_text().splitlines()] if sent.exists() else []
        return json.loads(r.stdout), r.returncode

    def sent(self, call):
        return [c['body'] for c in self.calls if c['call'].endswith(call) and c['status'] < 400]

    def test_new_branch(self):
        out, rc = self.push({'edited': 'new', 'run.sh': 'new', 'added': 'x'}, removed=['gone'])
        self.assertEqual((rc, out['sha'], out['verified']), (0, 'newcommit', True))
        blobs = [base64.b64decode(b['content']).decode() for b in self.sent('POST /repos/aethersdr/AetherSDR/git/blobs')]
        tree, = self.sent('/git/trees')
        entries = {t['path']: (t['mode'], t['sha'] and blobs[int(t['sha'][4:]) - 1]) for t in tree['tree']}
        self.assertEqual(entries, {'edited': ('100644', 'new'), 'run.sh': ('100755', 'new'), 'added': ('100644', 'x'),
                                   'gone': ('100644', None)})
        self.assertEqual(tree['base_tree'], f'tree-of-{self.main}')
        self.assertEqual(self.sent('POST /repos/aethersdr/AetherSDR/git/commits'),
                         [{'message': 'Fix it (#1).\n\nWhy.', 'tree': 'newtree', 'parents': [self.main]}])
        self.assertEqual(self.calls[-1]['body'], {'ref': 'refs/heads/bot/fix', 'sha': 'newcommit'})
        self.assertFalse([c for c in self.calls if 'graphql' in c['call']])

    def test_empty_branch_left_by_a_failed_push(self):
        self.push({'edited': 'new'}, head=self.old)
        self.assertEqual(self.sent('POST /repos/aethersdr/AetherSDR/git/commits')[0]['parents'], [self.main])
        self.assertTrue(self.calls[-1]['call'].startswith('PATCH '))
        self.assertEqual(self.calls[-1]['body'], {'sha': 'newcommit', 'force': False})

    def test_branch_with_its_own_commits_is_kept(self):
        self.push({'edited': 'new'}, head='f' * 40)
        self.assertEqual(self.sent('POST /repos/aethersdr/AetherSDR/git/commits')[0]['parents'], ['f' * 40])

    def test_server_errors_are_tried_again(self):
        out, rc = self.push({'edited': 'new'}, failures={'POST blobs': 2, 'POST commits': 1})
        self.assertEqual((rc, out['sha']), (0, 'newcommit'))

    def test_lasting_error_names_the_request_and_leaves_no_branch(self):
        out, rc = self.push({'edited': 'new'}, failures={'POST commits': 9})
        self.assertEqual(rc, 1)
        self.assertIn('/git/commits: HTTP 502', out['error'])
        self.assertFalse([c for c in self.calls if '/refs' in c['call']])

    def test_only_regular_files_are_published(self):
        secret = self.tmp / 'secret'
        secret.write_text('not for GitHub')
        (self.wt / 'edited').unlink()
        (self.wt / 'edited').symlink_to(secret)
        out, rc = self.push({'added': 'x'})
        self.assertEqual(rc, 1)
        self.assertIn('"edited" is not a regular file', out['error'])
        self.assertEqual(self.calls, [])

    def test_unusual_names_and_binary_content(self):
        out, rc = self.push({'tab\tünï "q"': 'x\x00\r\n'})
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.sent('/git/trees')[0]['tree'][0]['path'], 'tab\tünï "q"')
        self.assertEqual(base64.b64decode(self.sent('/git/blobs')[0]['content']), b'x\x00\r\n')

    def test_goes_through_the_proxy(self):
        seen = []
        server = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(server.close)

        def proxy():
            conn, _ = server.accept()
            with conn:
                seen.append(conn.recv(4096).split(b'\r\n')[0])
                conn.sendall(b'HTTP/1.1 403 Filtered\r\n\r\n')
        threading.Thread(target=proxy, daemon=True).start()
        (self.tmp / 'fake.js').write_text('')
        env = {**self.env, 'HTTPS_PROXY': f'http://127.0.0.1:{server.getsockname()[1]}'}
        r = subprocess.run([shutil.which('node'), str(SCRIPT.with_name('create-pr.js')), 'title', 'bot/fix', '1'],
                           capture_output=True, text=True, timeout=60, cwd=self.tmp, env=env)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(seen, [b'CONNECT api.github.com:443 HTTP/1.1'])
        self.assertIn('agent,', SCRIPT.read_text())

    def test_file_names_reach_no_shell(self):
        out, rc = self.push({'a$(touch hit)`touch hit`': 'x'})
        self.assertEqual(rc, 0, out)
        self.assertEqual([p for p in self.tmp.rglob('hit*')], [])


if __name__ == '__main__':
    unittest.main()
