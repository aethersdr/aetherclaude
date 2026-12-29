"""Accept one bounded job request from the local systemd socket. Runs as root.

A request is a job name, or a passkey message: "passkey-challenge",
"passkey-register <payload>", "batch-triage <payload>", "special-review
<payload>" or "admin-login <payload>", where the payload is base64url JSON from the browser. The challenge
for a special review ("passkey-challenge <request>") is good only for the PR,
commit, model, effort and auto-merge choice in that request, and one for the admin console's sign-in
("passkey-challenge admin-login") only for that. Signatures are checked here, against keys an
administrator approved on this host, so the account that sends requests can
neither start a batch by itself nor add a key.

  sudo python3 -I /usr/local/lib/aetherclaude/dispatch.py --approve-passkey
  sudo python3 -I /usr/local/lib/aetherclaude/dispatch.py --remove-passkeys
"""
import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import socket
import struct
import subprocess
import sys
import time

STATE_DIR = Path('/var/lib/ac-dispatch')
# What the run of a special review reads: only root writes here.
RUN_DIR = Path('/run/ac-reviews')
AUDIT_LOG = Path('/var/log/ac-dispatch/passkey.jsonl')
DASHBOARD = 'acdash'
REFUSAL_SECONDS = 60
BATCH_UNIT = 'ac-task@batch-triage.service'
RP_ID = 'dashboard.aethersdr.com'
ORIGIN = f'https://{RP_ID}'
CHALLENGE_SECONDS = 3 * 60
PENDING_SECONDS = 15 * 60
MAX_PENDING = 50
MAX_REQUEST = 8192
REVIEWER_TOKEN = Path('/etc/aetherclaude/secrets/reviewer-token.cred')
REVIEW_MODELS = ('claude-opus-5-6', 'claude-fable-5-2')
REVIEW_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def unit_for(key):
    if key == 'build':
        return 'ac-build.service'
    if key == 'find-breaks':
        return 'ac-break-finder.service'
    if re.fullmatch(r'global|(?:issue|pr|disc)-[1-9][0-9]{0,18}', key):
        return f'ac-run@{key}.service'
    check = re.fullmatch(r'check-((?:issue|pr)-[1-9][0-9]{0,18}|commit-[0-9a-f]{40})', key)
    if check:
        return f'ac-check@{check[1]}.service'
    verify = re.fullmatch(r'verify-pr-([1-9][0-9]{0,18})', key)
    if verify:
        return f'ac-pr-check@{verify[1]}.service'
    post = re.fullmatch(r'post-review-([1-9][0-9]{0,18})', key)
    if post:
        return f'ac-review-post@{post[1]}.service'
    raise ValueError('invalid job')


def replace(path, text, mode=0o600):
    tmp = path.with_name(path.name + '.new')
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)
    os.replace(tmp, path)


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def decode(text):
    if not isinstance(text, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', text):
        raise ValueError('not base64url')
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


@contextlib.contextmanager
def state():
    """The passkey state, locked, and saved when the block ends without an error."""
    path = STATE_DIR / 'passkeys.json'
    with open(STATE_DIR / 'passkeys.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text()) if path.exists() else {
            'secret': os.urandom(32).hex(), 'keys': {}, 'pending': {}, 'used': {}}
        before = json.dumps(data)
        yield data
        if json.dumps(data) != before or not path.exists():
            replace(path, json.dumps(data))


def audit(now, action, **fields):
    """Append one line to the record of what passkeys were used for."""
    AUDIT_LOG.parent.mkdir(mode=0o755, exist_ok=True)
    with open(AUDIT_LOG, 'a') as f:
        os.fchmod(f.fileno(), 0o644)
        f.write(json.dumps({'at': now, 'action': action, **fields}) + '\n')


def audit_refusal(now, job):
    """Anyone can cause refusals, so at most one line a minute, with a count."""
    with state() as data:
        last, count = data.get('refusals', [-REFUSAL_SECONDS, 0])
        due = now - last >= REFUSAL_SECONDS
        data['refusals'] = [now, 0] if due else [last, count + 1]
    if due:
        audit(now, 'refused', job=job, **({'unlogged': count} if count else {}))


def challenge_mac(secret, head, purpose):
    return hmac.digest(bytes.fromhex(secret), head + purpose.encode(), 'sha256')


def new_challenge(secret, now, purpose=''):
    head = os.urandom(16) + struct.pack('>Q', now + CHALLENGE_SECONDS)
    return encode(head + challenge_mac(secret, head, purpose))


def use_challenge(data, text, now, purpose):
    """Accept a challenge we made for this purpose that is still fresh, once."""
    raw = decode(text)
    if len(raw) != 56 or not hmac.compare_digest(challenge_mac(data['secret'], raw[:24], purpose), raw[24:]):
        raise ValueError('unknown challenge')
    until = struct.unpack('>Q', raw[16:24])[0]
    data['used'] = {k: v for k, v in data['used'].items() if v >= now}
    if until < now or encode(raw) in data['used']:
        raise ValueError('expired challenge')
    data['used'][encode(raw)] = until


def check_response(data, msg, kind, now, purpose=''):
    """Check what a browser signed or created for this site, with the user verified."""
    client = json.loads(decode(msg['client']))
    if client.get('type') != kind or client.get('origin') != ORIGIN or client.get('crossOrigin'):
        raise ValueError('wrong origin or type')
    auth = decode(msg['auth'])
    if len(auth) < 37 or auth[:32] != hashlib.sha256(RP_ID.encode()).digest() or auth[32] & 5 != 5:
        raise ValueError('wrong site or user not verified')
    use_challenge(data, client.get('challenge'), now, purpose)
    return auth


def load_key(der):
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.hazmat.primitives.serialization import load_der_public_key
    key = load_der_public_key(der)
    if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return key
    if isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
        return key
    raise ValueError('unsupported key type')


def verify(der, signature, signed):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    key = load_key(der)
    if isinstance(key, rsa.RSAPublicKey):
        key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    else:
        key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))


def key_code(cred, der):
    """Short code for one credential, shown in the browser and typed on the host."""
    text = base64.b32encode(hashlib.sha256(cred.encode() + b'\0' + der).digest()).decode()[:12]
    return '-'.join((text[:4], text[4:8], text[8:]))


def register(payload, now):
    msg = json.loads(decode(payload))
    cred, der = encode(decode(msg['id'])), decode(msg['key'])
    load_key(der)
    with state() as data:
        check_response(data, msg, 'webauthn.create', now)
        data['pending'] = {k: v for k, v in data['pending'].items() if v['until'] >= now}
        if len(data['pending']) >= MAX_PENDING:
            return 'full'
        code = key_code(cred, der)
        data['pending'][code] = {'id': cred, 'key': encode(der), 'until': now + PENDING_SECONDS}
    return f'code {code}'


def check_passkey(msg, now, purpose=''):
    with state() as data:
        der = decode(data['keys'][msg['id']])
        auth = check_response(data, msg, 'webauthn.get', now, purpose)
    verify(der, decode(msg['signature']), auth + hashlib.sha256(decode(msg['client'])).digest())


def review_request(text):
    """The PR, commit, model, effort and auto-merge choice of a special review."""
    r = json.loads(decode(text))
    if (not isinstance(r, dict) or type(r.get('pr')) is not int or not 0 < r['pr'] < 10**9
            or not re.fullmatch(r'[0-9a-f]{40}', str(r.get('sha')))
            or type(r.get('merge')) is not bool or r.get('model') not in REVIEW_MODELS or r.get('effort') not in REVIEW_EFFORTS):
        raise ValueError('invalid review request')
    return {k: r[k] for k in ('pr', 'sha', 'model', 'effort', 'merge')}


def active(unit):
    return subprocess.run(['/usr/bin/systemctl', 'show', unit, '-p', 'ActiveState', '--value'], capture_output=True,
                          text=True, check=True, timeout=8).stdout.strip() not in ('inactive', 'failed')


def start_review(review, payload, key, now):
    """Record what was approved, for the service that posts the review, and start the run."""
    unit = f"ac-run@review-{review['pr']}.service"
    if not REVIEWER_TOKEN.is_file():
        return 'no-token'
    if active(unit) or active(f"ac-review-post@{review['pr']}.service"):
        return 'running'
    folder = STATE_DIR / 'reviews'
    folder.mkdir(mode=0o700, exist_ok=True)
    grant = {**review, 'id': hashlib.sha256(payload.encode()).hexdigest()[:16], 'at': now}
    # Logged first: a grant never exists without its record.
    audit(now, 'review', key=key, **{k: v for k, v in grant.items() if k != 'at'})
    replace(folder / f"{review['pr']}.json", json.dumps(grant))
    replace(RUN_DIR / f"{review['pr']}.json", json.dumps(grant), 0o644)
    start(unit)
    return 'queued'


def start(unit):
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'start', unit], check=True, timeout=8)


def handle(request, now, caller=''):
    """Start what the request names and return the reply line."""
    job, _, payload = request.partition(' ')
    if job.startswith('post-review-') and caller == DASHBOARD:
        raise ValueError('only the run hands over a review')
    if job == 'passkey-challenge':
        if payload and payload != 'admin-login':
            review_request(payload)
        with state() as data:
            return ' '.join(['challenge', new_challenge(data['secret'], now, payload), *data['keys']])
    if job not in ('batch-triage', 'passkey-register', 'special-review', 'admin-login'):
        start(unit_for(request))
        return 'queued'
    try:
        if job == 'passkey-register':
            reply = register(payload, now)
            if reply != 'full':
                audit(now, 'requested', key=json.loads(decode(payload))['id'][:8])
            return reply
        msg = json.loads(decode(payload))
        review = review_request(msg['request']) if job == 'special-review' else None
        check_passkey(msg, now, msg['request'] if review else 'admin-login' if job == 'admin-login' else '')
    except Exception as e:
        print(f'{job} refused: {type(e).__name__}', file=sys.stderr)
        audit_refusal(now, job)
        return 'refused'
    key = msg['id'][:8]
    if job == 'admin-login':
        audit(now, 'sign-in', key=key)
        return 'signed-in'
    if review:
        return start_review(review, payload, key, now)
    if active(BATCH_UNIT):
        return 'running'
    audit(now, 'batch-triage', key=key)
    start(BATCH_UNIT)
    return 'queued'


def approve_passkey():
    code = input('Code shown in the browser: ').strip().upper()
    with state() as data:
        key = data['pending'].get(code)
        if not key or key['until'] < time.time():
            sys.exit('No passkey with that code is waiting. Nothing was changed.')
        del data['pending'][code]
        data['keys'][key['id']] = key['key']
        audit(int(time.time()), 'approved', key=key['id'][:8], by=os.environ.get('SUDO_USER', 'root'))
        print(f"Passkey approved. {len(data['keys'])} in total.")


def remove_passkeys():
    with state() as data:
        print(f"Removed {len(data['keys'])} passkey(s).")
        audit(int(time.time()), 'removed', count=len(data['keys']), by=os.environ.get('SUDO_USER', 'root'))
        data.update(keys={}, pending={})


def callers():
    """The accounts that may send requests: the orchestrator's and the dashboard's."""
    found = set()
    for name in os.environ.get('AC_CALLERS', 'aetherclaude,acdash').split(','):
        try:
            found.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    return found


if __name__ == '__main__':
    commands = {'--approve-passkey': approve_passkey, '--remove-passkeys': remove_passkeys}
    if sys.argv[1:]:
        if len(sys.argv) != 2 or sys.argv[1] not in commands:
            sys.exit('usage: dispatch.py [--approve-passkey | --remove-passkeys]')
        commands[sys.argv[1]]()
        sys.exit()
    with socket.socket(fileno=0) as client:
        _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid not in callers():
            sys.exit(1)
        client.settimeout(3)
        key = client.makefile('rb').readline(MAX_REQUEST)
        if not key.endswith(b'\n'):
            sys.exit(1)
        client.sendall(handle(key[:-1].decode('ascii'), int(time.time()), pwd.getpwuid(uid).pw_name).encode() + b'\n')
