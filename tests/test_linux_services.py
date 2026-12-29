"""Linux telemetry and job boundaries, using no system services."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / 'bin' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = load('linux-bridge')
dispatch = load('dispatch')


class LinuxServices(unittest.TestCase):
    def test_process(self):
        proc = {'uid': 965, 'pid': 203, 'binary': '/bin/bash', 'arguments': 'secret'}
        record = {'time': '2026-12-19T09:10:11Z', 'process_exec': {'process': proc}}
        event = bridge.process_event(record)
        self.assertEqual(event['time'], '2026-12-19T09:10:11.000Z')
        self.assertEqual(event['source'], 'eslogger')
        self.assertNotIn('secret', repr(event))
        self.assertNotIn('trace_id', event)
        proc['uid'] = 0
        self.assertIsNone(bridge.process_event(record))

    def test_network(self):
        log = 'ac-drop DST=192.0.2.1 PROTO=TCP DPT=443 UID=965'
        self.assertEqual(bridge.network_event(log)['source'], 'pf')
        self.assertIsNone(bridge.network_event(log.replace('965', '966')))

    def test_firewall(self):
        objects = [{'counter': {'name': 'blocked', 'packets': 2}},
                   {'chain': {'name': 'output', 'hook': 'output'}},
                   {'rule': {'chain': 'output', 'expr': [
                       {'match': {'op': '==', 'left': {'meta': {'key': 'skuid'}}, 'right': 965}},
                       {'jump': {'target': 'agent'}}]}},
                   {'rule': {'chain': 'agent', 'expr': [{'counter': 'blocked'}, {'drop': None}]}}]
        self.assertEqual(bridge.verified_count({'nftables': objects}), 2)
        for index in range(4):
            with self.assertRaises((ValueError, StopIteration)):
                bridge.verified_count({'nftables': objects[:index] + objects[index+1:]})

    def test_dispatch(self):
        self.assertEqual(dispatch.unit_for('pr-42'), 'ac-run@pr-42.service')
        self.assertEqual(dispatch.unit_for('build'), 'ac-build.service')
        for key in ['pr-0', 'global.service', 'build\n', '../foo', '--help', 'issue-2 other', 'pr-٣']:
            with self.assertRaises(ValueError):
                dispatch.unit_for(key)


class Passkeys(unittest.TestCase):
    """Plays the browser and its authenticator with a key made here."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.started, self.active = Path(tmp.name), [], 'inactive'
        (self.dir / 'run').mkdir()
        for target, name, value in ((dispatch, 'STATE_DIR', self.dir), (dispatch, 'RUN_DIR', self.dir / 'run'), (dispatch, 'AUDIT_LOG', self.dir / 'log/passkey.jsonl'),
                                    (dispatch, 'start', self.started.append),
                                    (dispatch.subprocess, 'run', lambda *a, **k: mock.Mock(stdout=self.active + '\n'))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = contextlib.redirect_stderr(io.StringIO())
        patch.__enter__()
        self.addCleanup(patch.__exit__, None, None, None)
        self.key = ec.generate_private_key(ec.SECP256R1())

    def message(self, kind, now=0, key=None, challenge=None, origin=dispatch.ORIGIN, site=dispatch.RP_ID, flags=5, cred=b'one'):
        key = key or self.key
        challenge = challenge or dispatch.handle('passkey-challenge', now).split(' ')[1]
        client = json.dumps({'type': kind, 'challenge': challenge, 'origin': origin}).encode()
        auth = hashlib.sha256(site.encode()).digest() + bytes([flags]) + bytes(4)
        msg = {'id': cred, 'client': client, 'auth': auth}
        if kind == 'webauthn.create':
            msg['key'] = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        elif isinstance(key, rsa.RSAPrivateKey):
            msg['signature'] = key.sign(auth + hashlib.sha256(client).digest(), padding.PKCS1v15(), hashes.SHA256())
        else:
            msg['signature'] = key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return dispatch.encode(json.dumps({k: dispatch.encode(v) for k, v in msg.items()}).encode())

    def register(self, **kw):
        return dispatch.handle('passkey-register ' + self.message('webauthn.create', **kw), kw.get('now', 0))

    def triage(self, **kw):
        return dispatch.handle('batch-triage ' + self.message('webauthn.get', **kw), kw.get('now', 0))

    def approve(self, typed, now=0):
        with mock.patch('builtins.input', return_value=typed), mock.patch.object(dispatch.time, 'time', return_value=now), \
             contextlib.redirect_stdout(io.StringIO()):
            dispatch.approve_passkey()

    def test_only_an_approved_key_starts_a_batch(self):
        self.assertEqual(self.triage(), 'refused')
        word, code = self.register().split(' ')
        self.assertEqual(word, 'code')
        self.assertEqual(self.triage(), 'refused')
        with self.assertRaises(SystemExit):
            self.approve('AAAA-AAAA-AAAA')
        self.approve(code.lower())
        self.assertEqual((self.dir / 'passkeys.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.triage(), 'queued')
        self.assertEqual(self.started, ['ac-task@batch-triage.service'])
        self.active = 'activating'
        self.assertEqual(self.triage(), 'running')
        self.active = 'inactive'
        self.assertEqual(self.triage(key=ec.generate_private_key(ec.SECP256R1())), 'refused')
        with contextlib.redirect_stdout(io.StringIO()):
            dispatch.remove_passkeys()
        self.assertEqual(self.triage(), 'refused')
        self.assertEqual(len(self.started), 1)

    def test_each_part_of_the_response_is_checked(self):
        self.approve(self.register().split(' ')[1])
        other = dispatch.encode(bytes(56))
        for kw in ({'origin': 'https://example.com'}, {'site': 'example.com'}, {'flags': 1}, {'flags': 4},
                   {'challenge': other}, {'cred': b'two'}):
            self.assertEqual(self.triage(**kw), 'refused', kw)
        created = self.message('webauthn.create')
        self.assertEqual(dispatch.handle('batch-triage ' + created, 0), 'refused')
        self.assertEqual(self.started, [])

    def test_a_challenge_works_once_and_expires(self):
        self.approve(self.register().split(' ')[1])
        sent = 'batch-triage ' + self.message('webauthn.get')
        self.assertEqual([dispatch.handle(sent, 0), dispatch.handle(sent, 0)], ['queued', 'refused'])
        late = 'batch-triage ' + self.message('webauthn.get')
        self.assertEqual(dispatch.handle(late, dispatch.CHALLENGE_SECONDS + 1), 'refused')

    def test_approval_expires_and_the_queue_is_bounded(self):
        code = self.register().split(' ')[1]
        with self.assertRaises(SystemExit):
            self.approve(code, now=dispatch.PENDING_SECONDS + 1)
        with mock.patch.object(dispatch, 'MAX_PENDING', 1):
            self.assertEqual(self.register(cred=b'two'), 'full')

    def test_rsa_keys_work_and_weak_ones_do_not(self):
        key = rsa.generate_private_key(65537, 2048)
        self.approve(self.register(key=key).split(' ')[1])
        self.assertEqual(self.triage(key=key), 'queued')
        self.assertEqual(self.register(key=ec.generate_private_key(ec.SECP384R1())), 'refused')

    REVIEW = {'pr': 42, 'sha': 'a' * 40, 'model': 'claude-opus-5-6', 'effort': 'high', 'merge': True}

    def review(self, asked=None, signed=None, **kw):
        """Ask for one review with a passkey response made for another one, or the same."""
        def text(r):
            return dispatch.encode(json.dumps(r or self.REVIEW).encode())
        challenge = dispatch.handle('passkey-challenge ' + text(signed or asked), 0).split(' ')[1]
        msg = json.loads(dispatch.decode(self.message('webauthn.get', challenge=challenge, **kw)))
        return dispatch.handle('special-review ' + dispatch.encode(json.dumps({**msg, 'request': text(asked)}).encode()), 0)

    def test_a_review_passkey_covers_one_request(self):
        token = self.dir / 'token'
        with mock.patch.object(dispatch, 'REVIEWER_TOKEN', token):
            self.assertEqual(self.review(), 'refused')
            self.approve(self.register().split(' ')[1])
            self.assertEqual(self.review(), 'no-token')
            token.write_text('x')
            for other in ({'pr': 43}, {'sha': 'b' * 40}, {'model': 'claude-fable-5-2'}, {'effort': 'low'}, {'merge': False}):
                self.assertEqual(self.review({**self.REVIEW, **other}, signed=self.REVIEW), 'refused')
            self.assertEqual(self.started, [])
            self.assertEqual(self.review(), 'queued')
            self.assertEqual(self.started, ['ac-run@review-42.service'])
            grant = json.loads((self.dir / 'reviews/42.json').read_text())
            self.assertEqual({k: grant[k] for k in self.REVIEW}, self.REVIEW)
            # The run reads the same choice, from a file that others cannot change.
            self.assertEqual(json.loads((self.dir / 'run/42.json').read_text()), grant)
            self.assertEqual([p.stat().st_mode & 0o777 for p in (self.dir / 'run/42.json', self.dir / 'reviews/42.json')], [0o644, 0o600])
            self.active = 'active'
            self.assertEqual(self.review(), 'running')
            self.assertEqual(json.loads((self.dir / 'reviews/42.json').read_text()), grant)

    def test_other_challenges_do_not_start_a_review(self):
        self.approve(self.register().split(' ')[1])
        msg = json.loads(dispatch.decode(self.message('webauthn.get')))
        request = dispatch.encode(json.dumps(self.REVIEW).encode())
        self.assertEqual(dispatch.handle('special-review ' + dispatch.encode(json.dumps({**msg, 'request': request}).encode()), 0),
                         'refused')
        challenge = dispatch.handle('passkey-challenge ' + request, 0).split(' ')[1]
        self.assertEqual(self.triage(challenge=challenge), 'refused')
        self.assertEqual(self.started, [])

    def test_admin_sign_in_needs_its_own_challenge(self):
        def login(**kw):
            return dispatch.handle('admin-login ' + self.message('webauthn.get', **kw), 0)
        def challenge():
            return dispatch.handle('passkey-challenge admin-login', 0).split(' ')[1]
        self.assertEqual(login(challenge=challenge()), 'refused')
        self.approve(self.register().split(' ')[1])
        self.assertEqual(login(), 'refused')
        self.assertEqual(self.triage(challenge=challenge()), 'refused')
        used = challenge()
        self.assertEqual(login(challenge=used), 'signed-in')
        self.assertEqual(login(challenge=used), 'refused')
        self.assertEqual(self.started, [])

    def test_what_passkeys_did_is_recorded(self):
        for _ in range(3):
            self.triage()
        self.approve(self.register().split(' ')[1])
        self.assertEqual(self.triage(), 'queued')
        with mock.patch.object(dispatch, 'REVIEWER_TOKEN', self.dir / 'passkeys.json'):
            self.review()
        self.triage(now=61, challenge='AAAA')
        lines = [json.loads(x) for x in dispatch.AUDIT_LOG.read_text().splitlines()]
        self.assertEqual([x['action'] for x in lines],
                         ['refused', 'requested', 'approved', 'batch-triage', 'review', 'refused'])
        self.assertEqual(lines[-1]['unlogged'], 2)
        self.assertEqual((lines[4]['pr'], lines[4]['key']), (42, dispatch.encode(b'one')))
        self.assertEqual(lines[4]['id'], json.loads((self.dir / 'reviews/42.json').read_text())['id'])

    def test_nothing_starts_unrecorded(self):
        self.approve(self.register().split(' ')[1])
        with mock.patch.object(dispatch, 'AUDIT_LOG', self.dir / 'passkeys.json/x'), \
             mock.patch.object(dispatch, 'REVIEWER_TOKEN', self.dir / 'passkeys.json'):
            for ask in (self.review, self.triage):
                with self.assertRaises(OSError):
                    ask()
        self.assertEqual(self.started, [])
        self.assertFalse((self.dir / 'reviews/42.json').exists())

    def test_review_requests_are_checked(self):
        for bad in ({'pr': 0}, {'pr': '42'}, {'pr': True}, {'sha': 'main'}, {'model': 'claude-sonnet-5-6'}, {'effort': 'huge'}, {'merge': 1}, {'merge': None}):
            with self.assertRaises(ValueError):
                dispatch.review_request(dispatch.encode(json.dumps({**self.REVIEW, **bad}).encode()))
        self.assertEqual(dispatch.unit_for('post-review-42'), 'ac-review-post@42.service')
        with self.assertRaises(ValueError):
            dispatch.handle('post-review-42', 0, 'acdash')
        self.assertEqual((dispatch.handle('post-review-42', 0, 'acorch'), self.started), ('queued', ['ac-review-post@42.service']))
        with self.assertRaises(ValueError):
            dispatch.unit_for('review-42')

    def test_malformed_requests(self):
        for request in ('batch-triage', 'special-review', 'special-review e30', 'batch-triage ', 'batch-triage 123456', 'passkey-register e30', 'batch-triage W10'):
            self.assertEqual(dispatch.handle(request, 0), 'refused')
        with self.assertRaises(ValueError):
            dispatch.handle('passkey-challenge x', 0)
        self.assertEqual(dispatch.handle('pr-42', 0), 'queued')


class PasskeyRequests(unittest.TestCase):
    GOOD = b'{"id": "aa", "signature": "bb", "client": "cc", "auth": "dd", "extra": 1}'

    @classmethod
    def setUpClass(cls):
        cls.dash = load('tetragon-dashboard')

    def post(self, body, reply, path='/api/batch-triage'):
        sent = []

        def send(request):
            sent.append(request)
            if isinstance(reply, Exception):
                raise reply
            return reply
        with mock.patch.object(self.dash, 'LINUX', True), mock.patch('ac_request.send', send), \
             mock.patch.object(self.dash, '_log_exc'):
            status, answer = self.dash.passkey_request(path, body)
        return status, answer, sent

    def test_replies(self):
        for reply, status in {'queued': 202, 'running': 409, 'refused': 403, 'full': 429, '': 503}.items():
            self.assertEqual(self.post(self.GOOD, reply)[0], status)
        self.assertEqual(self.post(self.GOOD, OSError('down'))[0], 503)
        job, payload = self.post(self.GOOD, 'queued')[2][0].split(' ')
        self.assertEqual((job, json.loads(dispatch.decode(payload))),
                         ('batch-triage', {'id': 'aa', 'signature': 'bb', 'client': 'cc', 'auth': 'dd'}))
        self.assertEqual(self.post(b'{}', 'challenge abc id1 id2', '/api/passkey-challenge'),
                         (200, {'challenge': 'abc', 'ids': ['id1', 'id2']}, ['passkey-challenge']))

    def test_an_accepted_review_is_recorded_for_the_run(self):
        asked = {'pr': 42, 'sha': 'a' * 40, 'model': 'claude-opus-5-6', 'effort': 'max', 'merge': False}
        request = dispatch.encode(json.dumps(asked).encode())
        body = json.dumps({**json.loads(self.GOOD), 'request': request}).encode()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.dash, 'AC_STATE', tmp), \
             mock.patch.object(self.dash, 'append_event'):
            self.assertEqual(self.post(body, 'refused', '/api/special-review')[0], 403)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            status, _, sent = self.post(body, 'queued', '/api/special-review')
            self.assertEqual(status, 202)
            stored = json.loads(Path(tmp, 'review-requests/42.json').read_text())
            self.assertEqual({k: stored[k] for k in asked}, asked)
            self.assertEqual(stored['id'], hashlib.sha256(sent[0].split(' ')[1].encode()).hexdigest()[:16])
            self.assertEqual(Path(tmp, 'trigger-event.review-42').read_text(), 'special_review:requested')
            self.assertTrue(Path(tmp, 'trace-id.review-42').exists())
            self.assertEqual(self.post(body, 'challenge abc id1', '/api/review-challenge')[2], ['passkey-challenge ' + request])

    def test_malformed_messages_are_not_sent(self):
        for body in (b'', b'[]', b'{}', self.GOOD.replace(b'"aa"', b'1'), self.GOOD.replace(b'aa', b'a\\nbuild'),
                     self.GOOD.replace(b'aa', b'')):
            status, _, sent = self.post(body, 'queued')
            self.assertEqual((status, sent), (400, []))

    def test_one_attempt_at_a_time(self):
        with self.dash._passkey_attempt:
            self.assertEqual(self.post(self.GOOD, 'queued')[0], 429)


if __name__ == '__main__':
    unittest.main()
