#!/usr/bin/env python3
"""GitHub tokens and the secret check, for the host's own scripts.

As ac-github-control@.service (account acgithub) it answers one request per
connection. The first line is the request, the rest is its data:

  token            a one-hour installation token for AetherSDR
  token --git-only the same, for repository contents only
  check            is one of the host's secrets in the text? "clean" or "secret"
  ingest           sign a run or evaluation record and give it to the dashboard

As a client: github_control.py token [--git-only]; ingest with the record on
stdin; check with the text on stdin (exit 0: clean, 3: contains a secret,
anything else: not checked).

The dashboard's tokens (READERS) can read and not write, whatever it asks for.
"""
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
import urllib.request

SOCKET = os.environ.get('AC_GITHUB_CONTROL', '/run/ac-github-control.sock')
TOKENS = {'token': [], 'token --git-only': ['--git-only']}
CALLERS = os.environ.get('AC_CALLERS', 'aetherclaude,acdash').split(',')
READERS = ('acdash',)
INGEST_URL = 'http://127.0.0.1:8080/api/eval-ingest'
MAX_TEXT = 64 * 1024 * 1024
SECRET_NAME = re.compile('SECRET|TOKEN|KEY|BEARER|PASSW|CREDENTIAL|PRIVATE')


def ask(request, data=b'', timeout=60):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(SOCKET)
        s.sendall(request.encode() + b'\n' + data)
        s.shutdown(socket.SHUT_WR)
        return s.makefile('rb').read().decode().strip()


def contains_secret(text):
    """Raises OSError when the text could not be checked."""
    answer = ask('check', text.encode('utf-8', 'surrogateescape'))
    if answer not in ('clean', 'secret'):
        raise OSError('the secret check gave no answer')
    return answer == 'secret'


def ingest(record):
    if ask('ingest', record) != 'ok':
        raise OSError('the dashboard did not take the record')


def settings(path):
    pairs = [l.split('=', 1) for l in Path(path).read_text().splitlines() if '=' in l and not l.startswith('#')]
    return {k.strip(): v.strip().strip('"\'') for k, v in pairs}


def answer(request, stream, caller):
    creds = os.environ['CREDENTIALS_DIRECTORY']
    if request in TOKENS:
        kind = ['--read-only'] if caller in READERS else TOKENS[request]
        script = Path(__file__).resolve().parent / 'github-app-token.sh'
        return subprocess.run([str(script), *kind], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              text=True, check=True, timeout=45).stdout.strip()
    if request not in ('check', 'ingest'):
        raise ValueError('unknown request')
    text = stream.read(MAX_TEXT + 1)
    if len(text) > MAX_TEXT:
        raise ValueError('text too long')
    env = settings(f'{creds}/env')
    if request == 'ingest':
        signature = hmac.new(env['WEBHOOK_SECRET'].encode(), text, hashlib.sha256).hexdigest()
        post = urllib.request.Request(INGEST_URL, data=text, headers={'Content-Type': 'application/json',
                                                                      'X-Ingest-Signature': signature})
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(post, timeout=20).read()
        return 'ok'
    values = [v for k, v in env.items() if SECRET_NAME.search(k) and len(v) >= 8]
    if not values:
        raise ValueError('nothing to check against')
    return 'secret' if any(v.encode() in text for v in values) else 'clean'


def unit_of(pid):
    """The systemd unit a process belongs to."""
    try:
        return Path(f'/proc/{pid}/cgroup').read_text().strip().rsplit('/', 1)[-1]
    except OSError:
        return None


def serve():
    with socket.socket(fileno=os.dup(0)) as client:
        pid, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        caller = pwd.getpwuid(uid).pw_name
        if caller not in CALLERS:
            sys.exit(f'refused {caller}')
        unit = unit_of(pid)   # before the caller can end
        client.settimeout(60)
        stream = client.makefile('rb')
        request = stream.readline(64).decode('ascii', 'replace').strip()
        try:
            reply, error = answer(request, stream, caller), None
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
            reply, error = '', type(e).__name__
        entry = {'at': int(time.time()), 'caller': caller, 'unit': unit, 'pid': pid, 'request': request[:20],
                 'result': error or (reply if request == 'check' else 'ok')}
        with open(f"{os.environ['LOGS_DIRECTORY']}/control.jsonl", 'a') as f:
            f.write(json.dumps(entry) + '\n')
        client.sendall(reply.encode())


def main(args):
    if args == ['serve']:
        return serve()
    if args == ['check']:
        return 3 if contains_secret(sys.stdin.buffer.read().decode('utf-8', 'surrogateescape')) else 0
    if args == ['ingest']:
        ingest(sys.stdin.buffer.read())
        return 0
    if ' '.join(args) in TOKENS:
        token = ask(' '.join(args))
        if not token:
            sys.exit('github_control: no token')
        print(token)
        return 0
    sys.exit(__doc__)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
