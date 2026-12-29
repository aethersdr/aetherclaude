"""Accept one bounded job request from the local systemd socket. Runs as root.

A request is a job name, or a passkey message: "passkey-challenge",
"passkey-register <payload>", "batch-triage <payload>", "special-review
<payload>" or "admin-login <payload>", where the payload is base64url JSON from the browser. The challenge
for a special review ("passkey-challenge <request>") is good only for the PR,
commit, model, effort and choices in that request, and one for the admin console's sign-in
("passkey-challenge admin-login") only for that. Signatures are checked here, against keys an
administrator approved on this host, so the account that sends requests can
neither start a batch by itself nor add a key.

  sudo python3 -I /usr/local/lib/aetherclaude/dispatch.py COMMAND

  --add-passkey NAME          invite one person to add a passkey, then approve it
  --list-passkeys             each passkey's ID, owner and last use
  --name-passkey ID NAME      record who owns a passkey
  --remove-passkey ID         remove one; its sign-ins end at once
  --remove-passkeys           remove them all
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
INVITE_SECONDS = 15 * 60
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


def check_response(msg, kind):
    """(authenticator data, challenge) of what a browser signed or created for this site, with the user verified."""
    client = json.loads(decode(msg['client']))
    if client.get('type') != kind or client.get('origin') != ORIGIN or client.get('crossOrigin'):
        raise ValueError('wrong origin or type')
    auth = decode(msg['auth'])
    if len(auth) < 37 or auth[:32] != hashlib.sha256(RP_ID.encode()).digest() or auth[32] & 5 != 5:
        raise ValueError('wrong site or user not verified')
    return auth, client.get('challenge')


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


def cose_key(der):
    """The key as an authenticator writes it (COSE_Key in CTAP2's canonical CBOR)."""
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = load_key(der)
    n = key.public_numbers()
    if isinstance(key, rsa.RSAPublicKey):
        size, e = (key.key_size + 7) // 8, n.e.to_bytes((n.e.bit_length() + 7) // 8, 'big')
        return (bytes.fromhex('a401030339010020') + b'\x59' + struct.pack('>H', size) + n.n.to_bytes(size, 'big')
                + b'\x21' + bytes([0x40 + len(e)]) + e)
    return (bytes.fromhex('a5010203262001215820') + n.x.to_bytes(32, 'big')
            + bytes.fromhex('225820') + n.y.to_bytes(32, 'big'))


def check_attested(auth, cred, der):
    """The authenticator data must name this credential and this key."""
    data = struct.pack('>H', len(cred)) + cred + cose_key(der)
    if not auth[32] & 0x40 or not auth[53:].startswith(data):
        raise ValueError('the key is not the one in the authenticator data')
    # Only announced extensions may follow.
    if bool(auth[32] & 0x80) != (len(auth) > 53 + len(data)):
        raise ValueError('unexpected authenticator data')


def new_code():
    """A random code of 60 bits, easy to type."""
    text = base64.b32encode(os.urandom(8)).decode()[:12]
    return '-'.join((text[:4], text[4:8], text[8:]))


def key_code(cred, der):
    """Short code for one credential, shown in the browser and typed on the host."""
    text = base64.b32encode(hashlib.sha256(cred.encode() + b'\0' + der).digest()).decode()[:12]
    return '-'.join((text[:4], text[4:8], text[8:]))


def register(payload, now):
    msg = json.loads(decode(payload))
    with state() as data:
        # Without an invitation nothing else is looked at or stored. Each one takes one passkey.
        invite = data.get('invite') or {}
        if ('id' in invite or invite.get('until', 0) < now
                or not hmac.compare_digest(invite['code'].encode(), msg['invite'].strip().upper().encode())):
            raise ValueError('no such invitation')
        raw, der = decode(msg['id']), decode(msg['key'])
        auth, challenge = check_response(msg, 'webauthn.create')
        check_attested(auth, raw, der)
        if encode(raw) in data['keys']:
            raise ValueError('already approved')
        use_challenge(data, challenge, now, '')
        invite.update(id=encode(raw), key=encode(der))
        audit(now, 'requested', key=encode(raw)[:8], name=invite['name'])
    return f'code {key_code(encode(raw), der)}'


def check_passkey(msg, now, purpose=''):
    """What the audit log says about the passkey, once its signature is right."""
    with state() as data:
        auth, challenge = check_response(msg, 'webauthn.get')
        verify(decode(data['keys'][msg['id']]), decode(msg['signature']), auth + hashlib.sha256(decode(msg['client'])).digest())
        # Last: only an approved passkey can use up a challenge.
        use_challenge(data, challenge, now, purpose)
        return about(data, msg['id'])


def about(data, cred):
    name = data.get('names', {}).get(cred)
    return {'key': cred[:8], **({'name': name} if name else {})}


def review_request(text):
    """The PR, commit, model and effort of a special review, and whether it may merge,
    dismiss other people's change requests and commit fixes for its nits."""
    r = json.loads(decode(text))
    if isinstance(r, dict):
        r.setdefault('dismiss', False)
        r.setdefault('fix', False)
    if (not isinstance(r, dict) or type(r.get('pr')) is not int or not 0 < r['pr'] < 10**9
            or not re.fullmatch(r'[0-9a-f]{40}', str(r.get('sha')))
            or type(r.get('merge')) is not bool or type(r['dismiss']) is not bool or type(r['fix']) is not bool
            or r.get('model') not in REVIEW_MODELS or r.get('effort') not in REVIEW_EFFORTS):
        raise ValueError('invalid review request')
    return {k: r[k] for k in ('pr', 'sha', 'model', 'effort', 'merge', 'dismiss', 'fix')}


def active(unit):
    return subprocess.run(['/usr/bin/systemctl', 'show', unit, '-p', 'ActiveState', '--value'], capture_output=True,
                          text=True, check=True, timeout=8).stdout.strip() not in ('inactive', 'failed')


def start_review(review, payload, who, now):
    """Record what was approved, for the service that posts the review, and start the run."""
    unit = f"ac-run@review-{review['pr']}.service"
    if not REVIEWER_TOKEN.is_file():
        return 'no-token'
    if active(unit) or active(f"ac-review-post@{review['pr']}.service"):
        return 'running'
    folder = STATE_DIR / 'reviews'
    folder.mkdir(mode=0o700, exist_ok=True)
    grant = {**review, 'key': who['key'], 'id': hashlib.sha256(payload.encode()).hexdigest()[:16], 'at': now}
    # Logged first: a grant never exists without its record.
    audit(now, 'review', **{**grant, **who, 'at': now})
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
    if job == 'passkey-active':
        with state() as data:
            return 'active' if payload in data['keys'] else 'removed'
    if job not in ('batch-triage', 'passkey-register', 'special-review', 'admin-login'):
        start(unit_for(request))
        return 'queued'
    try:
        if job == 'passkey-register':
            return register(payload, now)
        msg = json.loads(decode(payload))
        review = review_request(msg['request']) if job == 'special-review' else None
        who = check_passkey(msg, now, msg['request'] if review else 'admin-login' if job == 'admin-login' else '')
    except Exception as e:
        print(f'{job} refused: {type(e).__name__}', file=sys.stderr)
        audit_refusal(now, job)
        return 'refused'
    if job == 'admin-login':
        audit(now, 'sign-in', **who)
        return 'signed-in'
    if review:
        return start_review(review, payload, who, now)
    if active(BATCH_UNIT):
        return 'running'
    audit(now, 'batch-triage', **who)
    start(BATCH_UNIT)
    return 'queued'


def operator():
    return os.environ.get('SUDO_USER', 'root')


def owner(name):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}', name):
        sys.exit('A name has up to 40 letters, digits, spaces, dots, dashes or underscores.')
    return name


def find(data, short):
    """The one approved passkey whose ID starts like this."""
    found = [k for k in data['keys'] if len(short) >= 8 and k.startswith(short)]
    if len(found) != 1:
        sys.exit('No single passkey has that ID. See --list-passkeys. Nothing was changed.')
    return found[0]


def add_passkey(name):
    invite = {'code': new_code(), 'name': owner(name), 'until': int(time.time()) + INVITE_SECONDS}
    with state() as data:
        data.update(invite=invite, pending={})
    print(f'Invitation for {name}, for one passkey, valid for 15 minutes: {invite["code"]}')
    print(f'Open {ORIGIN}/admin, enter it under "Add a passkey", and create the passkey.')
    try:
        while True:
            typed = input('Code shown in the browser (empty to stop): ').strip().upper()
            with state() as data:
                now = data.get('invite') or {}
                if not typed or now.get('code') != invite['code'] or now['until'] < time.time():
                    sys.exit('Stopped, or the invitation expired. No passkey was approved.')
                if 'id' not in now or not hmac.compare_digest(key_code(now['id'], decode(now['key'])).encode(), typed.encode()):
                    print('That is not the code of the passkey that was created with this invitation.')
                    continue
                data['keys'][now['id']] = now['key']
                data.setdefault('names', {})[now['id']] = name
                audit(int(time.time()), 'approved', **about(data, now['id']), by=operator())
                print(f"Passkey {now['id'][:8]} of {name} approved. {len(data['keys'])} in total.")
                return
    finally:
        with state() as data:
            if (data.get('invite') or {}).get('code') == invite['code']:
                del data['invite']


def list_passkeys():
    used = {}
    if AUDIT_LOG.exists():
        for line in AUDIT_LOG.read_text().splitlines():
            entry = json.loads(line)
            if entry['action'] in ('sign-in', 'review', 'batch-triage'):
                used[entry['key']] = entry['at']
    with state() as data:
        for cred in data['keys']:
            last = time.strftime('last used %Y-%m-%d %H:%M', time.localtime(used[cred[:8]])) if cred[:8] in used else 'no use on record'
            print(f"{cred[:8]}  {data.get('names', {}).get(cred, '(no name)'):40}  {last}")


def name_passkey(short, name):
    with state() as data:
        cred = find(data, short)
        data.setdefault('names', {})[cred] = owner(name)
        audit(int(time.time()), 'named', **about(data, cred), by=operator())
    print(f'Passkey {cred[:8]} belongs to {name}.')


def remove(data, cred):
    """Take one passkey away, and every review it started that isn't posted yet."""
    audit(int(time.time()), 'removed', **about(data, cred), by=operator())
    del data['keys'][cred]
    data.get('names', {}).pop(cred, None)
    for grant in (STATE_DIR / 'reviews').glob('*.json'):
        if json.loads(grant.read_text()).get('key') == cred[:8]:
            grant.unlink()


def remove_passkey(short):
    with state() as data:
        cred = find(data, short)
        remove(data, cred)
        print(f"Removed passkey {cred[:8]}. {len(data['keys'])} left.")


def remove_passkeys():
    with state() as data:
        print(f"Removed {len(data['keys'])} passkey(s).")
        for cred in list(data['keys']):
            remove(data, cred)
        data.update(pending={}, invite=None)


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
    commands = {'--add-passkey': (add_passkey, 1), '--list-passkeys': (list_passkeys, 0), '--name-passkey': (name_passkey, 2),
                '--remove-passkey': (remove_passkey, 1), '--remove-passkeys': (remove_passkeys, 0)}
    if sys.argv[1:]:
        run, count = commands.get(sys.argv[1], (None, 0))
        if not run or len(sys.argv) != 2 + count:
            sys.exit(__doc__)
        run(*sys.argv[2:])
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
