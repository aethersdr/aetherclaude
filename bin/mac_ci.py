#!/usr/bin/env python3
"""Runs AetherSDR's macOS backup job on the maintainer's Macs when GitHub is short of them.

GitHub runs five macOS jobs at a time. When it has six or more, running and
waiting, the check-macos jobs that have waited longest go to the Macs, one for
each job over five. So does a check-macos job that GitHub gave up on without
ever running it. For a trusted commit it starts a throwaway VM on a Mac, gives it a runner that takes exactly one job
under a random label, then dispatches macos-backup.yml. The Macs are asked in
the configured order. If none is free (busy, asleep, away or on battery),
nothing is dispatched, so nothing ever waits for one.

A Mac with a "label" instead of an address has permanent runners under that
label. It gets the same commits, without a VM. If none of its runners takes a
job, or the job ends without a verdict, the job is given back and that Mac is
left alone for a while.

Runs as ac-mac-ci.service. Its token cannot write to the repository, so the
macos-backup branch is moved by hand when main's copy of the workflow changes;
until then no job starts.

One job by hand, with the same checks, on that Mac if named:
  echo "SHA [MAC]" | sudo tee /var/lib/ac-mac-ci/run
"""
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ORG = 'aethersdr'
REPO = f'{ORG}/AetherSDR'
BRANCH = 'macos-backup'
WORKFLOW = 'macos-backup.yml'
EXCLUDE = {'aetherclaude', 'aethersdr-agent', 'aethersdr-agent[bot]'}
TRUSTED = {'admin', 'maintain', 'write'}
POLL = 120
LOOKBACK_H = 3
HOSTED_JOBS = 5         # macOS jobs GitHub runs at a time
JOB_LIMIT = 60 * 60
PICKUP = 5 * 60         # how long a permanent runner may take to accept a job
AWAY = 30 * 60          # and how long its Mac is left alone if it didn't
CREDS = Path(os.environ.get('CREDENTIALS_DIRECTORY', '/nonexistent'))
STATE = Path(os.environ.get('STATE_DIRECTORY', '/nonexistent'))
SHA = re.compile(r'[0-9a-f]{40}')
lock = threading.Lock()
active = {}     # commit that gets the status -> the Mac building it
cache = {}
away = {}       # Mac with permanent runners -> not to be asked before this time
given_back = {} # commit a Mac didn't build -> whether poll has put it back


def log(*a):
    print(*a, flush=True)


def config():
    """{"runner_group": 1, "macs": [{"name", "address" or "label", "slots"}, ...]}, best Mac first."""
    return json.loads((CREDS / 'config').read_text())


def macs():
    return {m['name']: m for m in config()['macs']}


def gh(path, method='GET', body=None):
    req = urllib.request.Request(
        f'https://api.github.com/{path}', method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Authorization': 'Bearer ' + (CREDS / 'token').read_text().strip(),
                 'Accept': 'application/vnd.github+json', 'User-Agent': 'aether-mac-ci'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'{method} {path.split("?")[0]}: HTTP {e.code} {e.read(200).decode(errors="replace")}') from None
    except OSError as e:
        raise RuntimeError(f'{method} {path.split("?")[0]}: {e}') from None
    return json.loads(raw) if raw.strip() else None


def load():
    try:
        return json.loads((STATE / 'done.json').read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save(done):
    tmp = STATE / 'done.tmp'
    tmp.write_text(json.dumps(dict(list(done.items())[-500:]), indent=1))
    tmp.replace(STATE / 'done.json')


# ── What may be built ────────────────────────────────────────────────────

def starved(run_id):
    jobs = gh(f'repos/{REPO}/actions/runs/{run_id}/jobs?filter=all&per_page=100')['jobs']
    mac = [j for j in jobs if j['name'] == 'check-macos']
    if any(j['runner_id'] for j in mac):        # some attempt got a hosted Mac
        return False
    return any(j['conclusion'] == 'cancelled' and not j['steps'] for j in mac)


def trusted(login):
    if login.lower() in EXCLUDE:
        return False
    try:
        p = gh(f'repos/{REPO}/collaborators/{login}/permission')
    except RuntimeError as e:
        if 'HTTP 404' in str(e):
            return False
        raise                                   # not an answer about this person
    return p['user']['type'] == 'User' and p['role_name'] in TRUSTED


def resolve(run, older_main=False):
    """(status_sha, build_sha, what) for a trusted, current commit, else a reason.
    older_main: a commit that main has since moved on from will do."""
    sha = run['head_sha']
    if run['event'] == 'push':
        if run['head_branch'] != 'main':
            return 'not main'
        if gh(f'repos/{REPO}/git/ref/heads/main')['object']['sha'] != sha:
            if not older_main:
                return 'main has moved on'
            if gh(f'repos/{REPO}/compare/main...{sha}?per_page=1')['status'] not in ('behind', 'identical'):
                return 'not on main'
        return sha, sha, 'main'
    if run['event'] != 'pull_request' or not run['head_repository']:
        return 'not a PR or push'
    owner = run['head_repository']['owner']['login']
    prs = [p for p in gh(f'repos/{REPO}/pulls?state=open&base=main&per_page=100')
           if p['head']['sha'] == sha and p['head']['repo']
           and p['head']['repo']['full_name'] == run['head_repository']['full_name']]
    if len(prs) != 1:
        return 'PR closed or has a newer push'
    pr = gh(f"repos/{REPO}/pulls/{prs[0]['number']}")
    author = pr['user']['login']
    if not trusted(author):
        return f"#{pr['number']}: {author} is not on the allowed team"
    if owner.lower() not in (author.lower(), ORG):
        return f"#{pr['number']}: branch belongs to {owner}, not {author}"
    merge = pr['merge_commit_sha']
    if pr['head']['sha'] != sha or not pr['mergeable'] or not SHA.fullmatch(merge or ''):
        return f"#{pr['number']}: changed or not mergeable"
    # Pin exactly what was checked: the merge commit must contain this head.
    if sha not in [x['sha'] for x in gh(f'repos/{REPO}/git/commits/{merge}')['parents']]:
        return f"#{pr['number']}: merge commit is out of date"
    return sha, merge, f"#{pr['number']} by {author}"


def hosted_jobs():
    """[(job, run)] for each macOS job GitHub is running or has waiting, oldest first."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    found = {}
    for status in ('in_progress', 'queued'):
        for run in gh(f'repos/{REPO}/actions/runs?status={status}&created=%3E%3D{since}&per_page=100')['workflow_runs']:
            for job in gh(f"repos/{REPO}/actions/runs/{run['id']}/jobs?per_page=100")['jobs']:
                if job['status'] != 'completed' and any(x.startswith('macos') for x in job['labels']):
                    found[job['id']] = job, run
    return sorted(found.values(), key=lambda x: x[0]['created_at'])


def overflow(done):
    """The check-macos runs to take over from GitHub's queue, oldest first. A
    commit that already went to a Mac no longer counts: GitHub's job is spare."""
    mine = lambda sha: sha in active or done.get(sha, '').startswith('started')
    jobs = [(j, r) for j, r in hosted_jobs() if j['name'] != 'check-macos' or not mine(r['head_sha'])]
    waiting = [r for j, r in jobs if j['name'] == 'check-macos' and j['status'] == 'queued' and r['head_sha'] not in done]
    return waiting, len(jobs) - HOSTED_JOBS


def candidates(done):
    """Runs whose check-macos never got a Mac, oldest first."""
    since = (datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_H)).strftime('%Y-%m-%dT%H:%M:%SZ')
    runs = gh(f'repos/{REPO}/actions/workflows/ci.yml/runs?created=%3E%3D{since}&per_page=100')['workflow_runs']
    seen, found = set(), []
    for run in runs:                             # newest first
        sha = run['head_sha']
        if sha in seen or sha in done or sha in active:
            continue
        seen.add(sha)
        key = (run['id'], run['run_attempt'], run['updated_at'])
        if key not in cache:                     # unchanged runs cost no API calls
            cache[key] = starved(run['id'])
        if cache[key]:
            found.append(run)
    return found[::-1]


# ── The Macs ─────────────────────────────────────────────────────────────

def ssh(mac, command):
    return ['ssh', '-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=30',
            '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={CREDS}/known-hosts',
            '-i', f'{CREDS}/ssh-key', 'aetherci@' + mac['address'], command]


def mac_ready(name, mac):
    """Why this Mac can't take a job now, empty if it can. It has to say "ready":
    Tailscale's SSH server doesn't pass on exit codes."""
    if list(active.values()).count(name) >= mac['slots']:
        return 'busy'
    if 'label' in mac:
        return 'away' if time.time() < away.get(name, 0) else ''
    try:
        p = subprocess.run(ssh(mac, 'bin/vmjob ready'), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        return 'no answer'
    answer = p.stdout.strip()
    return '' if answer == 'ready' else answer or 'unreachable'


def free_mac(wanted=None):
    """(name of a Mac that can take a job, ''), or (None, why not)."""
    known, reasons = macs(), []
    for name in [wanted] if wanted else known:
        why = mac_ready(name, known[name]) if name in known else 'unknown Mac'
        if not why:
            return name, ''
        reasons.append(f'{name}: {why}')
    return None, '; '.join(reasons)


def workflow_current():
    blob = lambda ref: gh(f'repos/{REPO}/contents/.github/workflows/{WORKFLOW}?ref={ref}')['sha']
    return blob('main') == blob(BRANCH)


def run_job(name, status_sha, build_sha, what):
    label = 'aether-mac-' + secrets.token_hex(16)
    runner_id = vm = None
    try:
        conf = config()
        mac = {m['name']: m for m in conf['macs']}[name]
        jit = gh(f'orgs/{ORG}/actions/runners/generate-jitconfig', 'POST',
                 {'name': f'{name}-{label[11:23]}', 'runner_group_id': conf['runner_group'], 'labels': [label],
                  'work_folder': '/Users/runner/work'})
        runner_id = jit['runner']['id']
        # The one-use registration goes over stdin, never on a command line.
        vm = subprocess.Popen(ssh(mac, f'bin/vmjob run {label}'), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        vm.stdin.write(jit['encoded_jit_config'] + '\n')
        vm.stdin.close()
        for line in vm.stdout:
            if line.strip() == 'RUNNER-STARTED':
                break
            log(label[:19], line.rstrip())
        else:
            raise RuntimeError('VM did not start')
        gh(f'repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches', 'POST',
           {'ref': BRANCH, 'inputs': {'status_sha': status_sha, 'build_sha': build_sha, 'runner_label': label}})
        log(f'dispatched {what} to {name} as {label[:19]}')
        threading.Thread(target=lambda: [log(label[:19], x.rstrip()) for x in vm.stdout], daemon=True).start()
        vm.wait(timeout=JOB_LIMIT + 300)
        log(f'finished {what}')
    except Exception as e:                       # one bad job must not stop the service
        log(f'FAILED {what}: {e}')
    finally:
        try:
            if vm and vm.poll() is None:
                vm.terminate()
            cleanup(label, runner_id)
        finally:
            with lock:
                active.pop(status_sha, None)


def run_permanent(name, status_sha, build_sha, what):
    """run_job for a Mac with permanent runners."""
    run = None
    try:
        label = macs()[name]['label']
        run = gh(f'repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches', 'POST',
                 {'ref': BRANCH, 'return_run_details': True,
                  'inputs': {'status_sha': status_sha, 'build_sha': build_sha, 'runner_label': label}})['workflow_run_id']
        log(f'dispatched {what} to {name} as run {run}')
        began, job = time.time(), {}
        while job.get('status') != 'completed':
            time.sleep(30)
            waited = time.time() - began
            try:
                jobs = gh(f'repos/{REPO}/actions/runs/{run}/jobs')['jobs']
                job = next((j for j in jobs if j['name'] == 'check-macos-backup'), {})
            except RuntimeError as e:
                log(f'run {run}:', e)
            else:
                if waited > PICKUP and job.get('status') in (None, 'queued'):
                    raise RuntimeError('no runner took it')
            if waited > JOB_LIMIT + 300:
                raise RuntimeError('took too long')
        if job['conclusion'] != 'success' and not any(
                s['name'].startswith('Record that') and s['conclusion'] == 'success' for s in job['steps']):
            raise RuntimeError('ended without a verdict')
        log(f'finished {what}')
    except Exception as e:                       # one bad job must not stop the service
        log(f'FAILED {what} on {name}: {e}')
        away[name] = time.time() + AWAY
        given_back.setdefault(status_sha, False)
        if run:
            try:
                gh(f'repos/{REPO}/actions/runs/{run}/cancel', 'POST')
            except RuntimeError:
                pass                             # already over
    finally:
        with lock:
            active.pop(status_sha, None)


def cleanup(label, runner_id):
    """Cancel a run nobody can pick up any more and drop an unused runner."""
    try:
        for r in gh(f'repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=20')['workflow_runs']:
            if r['display_title'].endswith(label) and r['status'] != 'completed':
                jobs = gh(f"repos/{REPO}/actions/runs/{r['id']}/jobs")['jobs']
                if any(j['name'] == 'check-macos-backup' and j['status'] != 'completed' for j in jobs):
                    gh(f"repos/{REPO}/actions/runs/{r['id']}/cancel", 'POST')
    except RuntimeError as e:
        log('cleanup:', e)
    if runner_id:
        try:
            gh(f'orgs/{ORG}/actions/runners/{runner_id}', 'DELETE')
        except RuntimeError:
            pass                                 # already gone after its one job


# ── The loop ─────────────────────────────────────────────────────────────

def start(name, job):
    with lock:
        active[job[0]] = name
    run = run_permanent if 'label' in macs()[name] else run_job
    threading.Thread(target=run, args=(name, *job), daemon=True).start()


def by_hand():
    """The job asked for in the state folder's run file, once."""
    path = STATE / 'run'
    try:
        words = path.read_text().split()
    except FileNotFoundError:
        return
    path.unlink()
    if not 1 <= len(words) <= 2 or not SHA.fullmatch(words[0]):
        return log('by hand: expected "SHA [MAC]"')
    runs = gh(f'repos/{REPO}/actions/workflows/ci.yml/runs?head_sha={words[0]}')['workflow_runs']
    job = resolve(runs[0]) if runs else 'no CI run for that commit'
    if isinstance(job, str):
        return log('by hand:', job)
    if job[0] in active:
        return log('by hand: already running')
    name, why = free_mac(words[1] if len(words) == 2 else None)
    if not name:
        return log('by hand:', why)
    start(name, job)


def poll(said):
    """One round. said: what the last one logged as the reason to wait."""
    if not workflow_current():
        why = f"{BRANCH} has another {WORKFLOW} than main: update the branch"
        if why != said:
            log(why)
        return why
    by_hand()
    done = load()
    for sha in [s for s, back in given_back.items() if not back]:
        given_back[sha] = True                   # once: a second time it stays done
        done.pop(sha, None)
        save(done)
    given_up = candidates(done)
    waiting, over = overflow(done)
    for run in given_up + waiting:
        spare = run in waiting and run not in given_up   # still in GitHub's queue
        if spare and over <= 0:
            break
        if run['head_sha'] in active:
            continue
        job = resolve(run, older_main=spare)
        if isinstance(job, str):
            log(f"skip {run['head_sha'][:9]}: {job}")
            if 'mergeable' not in job and 'out of date' not in job:
                done[run['head_sha']] = job
                save(done)
            continue
        name, why = free_mac()
        if not name:
            if why != said:
                log('No Mac available:', why)
            return why
        done[job[0]] = 'started ' + datetime.now().isoformat(timespec='seconds')
        save(done)
        if spare:
            log(f"{over + HOSTED_JOBS} macOS jobs at GitHub: {job[2]} has waited since {run['created_at']}")
            over -= 1
        start(name, job)
    return None


def main():
    me, said = Path(__file__), None
    version = me.stat().st_mtime_ns
    log('watching', REPO, 'for', ', '.join(macs()))
    while True:
        try:
            said = poll(said)
        except Exception as e:
            log('poll:', e)
        time.sleep(POLL)
        # A deploy replaces this file. Take the new one between jobs; systemd starts it.
        if not active and me.stat().st_mtime_ns != version:
            return log('new version: restarting')


if __name__ == '__main__':
    sys.exit(main())
