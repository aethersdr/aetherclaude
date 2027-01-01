#!/usr/bin/env python3
"""Runs AetherSDR's macOS build on the maintainers' own Macs, before GitHub's.

For a macos-farm offer, only a free permanent farm slot is eligible. CI
selects the dispatched run before checkout, reads its verdict and owns any
hosted fallback. Never requeue these offers here.

Each check-macos-hosted job that waits for a Mac at GitHub, main's included,
goes to one of the Macs that start VMs; the farm is kept for offers. In older
CI runs the job is called check-macos, and any of these Macs may take it. It goes
at once, the longest waiting first. GitHub's own job keeps its place in the
queue: it ends early if the PR has passed here by then, and builds if not. A
job that GitHub gave up on without ever running it is taken too.

For a trusted commit the controller starts a throwaway VM on a Mac, gives it a
runner that takes exactly one job under a random label, then dispatches
macos-backup.yml. The Macs take turns in the configured order. One that can't
take a job (busy, asleep, away or on battery) is passed over, and if none can,
nothing is dispatched, so nothing ever waits for one.

A Mac with a "label" instead of an address has permanent runners under that
label. It gets the same commits, without a VM. If none of its runners takes a
job, that Mac is left alone for a while.

A job that ends without a verdict, because a connection failed or a VM didn't
start, goes to the next free Mac a minute later, TRIES times in all.

Once a PR's commit has passed here and check-macos is all its CI run still waits
for, that run is cancelled. AetherSDR's macos-runner-retry.yml then re-runs its
macos-farm job (macos-runner in older runs), which finds the pass, so no hosted
Mac is needed. If that doesn't
happen, the controller re-runs the job itself. main keeps waiting: its runs save
the caches.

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
HOSTED = 'check-macos-hosted'
MAC_JOBS = {'check-macos', HOSTED}              # the job on a hosted Mac; older runs use the first
CHOOSERS = {'macos-runner', 'macos-farm'}       # the job that decides whether it is needed
POLL = 60
OFFER_POLL = 15
LOOKBACK_H = 3
JOB_LIMIT = 60 * 60
PICKUP = 5 * 60         # how long a permanent runner may take to accept a job
AWAY = 30 * 60          # and how long its Mac is left alone if it didn't
PAUSE = 2 * 60          # the same for a Mac on which a job failed for another reason
TRIES = 5               # how often a commit is sent out until a Mac gives a verdict
ENDS = 3                # up to this attempt of a CI run, its wait for a Mac is ended early
GH_WAITS = (2, 5, 15, 30)   # seconds between tries of a GitHub call
CREDS = Path(os.environ.get('CREDENTIALS_DIRECTORY', '/nonexistent'))
STATE = Path(os.environ.get('STATE_DIRECTORY', '/nonexistent'))
SHA = re.compile(r'[0-9a-f]{40}')
lock = threading.Lock()
active = {}     # commit that gets the status -> the Mac building it
cache = {}
away = {}       # Mac -> not to be asked before this time
turn = [0]      # place in the order that is next
tries = {}      # commit -> how often it ended without a verdict
back = set()    # commits to be sent out again
ended = {}      # CI run whose wait was ended -> [its attempt, seen completed]


def log(*a):
    print(*a, flush=True)


def config():
    """{"runner_group": 1, "macs": [{"name", "address" or "label", "slots"}, ...],
    "order": [name, ...]}. The order is gone round; a Mac may be in it more than once."""
    return json.loads((CREDS / 'config').read_text())


def macs():
    return {m['name']: m for m in config()['macs']}


def gh(path, method='GET', body=None):
    """One API call, tried again if GitHub can't be reached. Not one that starts
    something: it may have arrived."""
    waits = () if method == 'POST' and not path.endswith('/cancel') else GH_WAITS
    for wait in (*waits, None):
        try:
            return gh_once(path, method, body)
        except Unreachable:
            if wait is None:
                raise
            time.sleep(wait)


class Unreachable(RuntimeError):
    """No answer from GitHub, or a server error."""


def gh_once(path, method, body):
    req = urllib.request.Request(
        f'https://api.github.com/{path}', method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Authorization': 'Bearer ' + (CREDS / 'token').read_text().strip(),
                 'Accept': 'application/vnd.github+json', 'User-Agent': 'aether-mac-ci'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        kind = Unreachable if e.code >= 500 else RuntimeError
        raise kind(f'{method} {path.split("?")[0]}: HTTP {e.code} {e.read(200).decode(errors="replace")}') from None
    except OSError as e:
        raise Unreachable(f'{method} {path.split("?")[0]}: {e}') from None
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
    """The name of the run's Mac job if it never got a Mac, else None."""
    jobs = gh(f'repos/{REPO}/actions/runs/{run_id}/jobs?filter=all&per_page=100')['jobs']
    mac = [j for j in jobs if j['name'] in MAC_JOBS]
    if any(j['runner_id'] for j in mac):        # some attempt got a hosted Mac
        return None
    return next((j['name'] for j in mac if j['conclusion'] == 'cancelled' and not j['steps']), None)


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


def waiting(done):
    """Runs whose check-macos still waits for a Mac at GitHub, oldest first."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    seen, found = set(), []
    for status in ('in_progress', 'queued'):
        for run in gh(f'repos/{REPO}/actions/workflows/ci.yml/runs?status={status}&created=%3E%3D{since}&per_page=100')['workflow_runs']:
            if run['id'] in seen or run['head_sha'] in done or run['head_sha'] in active:
                continue
            seen.add(run['id'])
            jobs = gh(f"repos/{REPO}/actions/runs/{run['id']}/jobs?per_page=100")['jobs']
            name = next((j['name'] for j in jobs if j['name'] in MAC_JOBS and j['status'] == 'queued'), None)
            if name:
                found.append({**run, 'mac_job': name})
    return sorted(found, key=lambda r: r['created_at'])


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
            found.append({**run, 'mac_job': cache[key]})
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
    if time.time() < away.get(name, 0):
        return 'away'
    if 'label' in mac:
        return ''
    try:
        p = subprocess.run(ssh(mac, 'bin/vmjob ready'), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        return 'no answer'
    answer = p.stdout.strip()
    return '' if answer == 'ready' else answer or 'unreachable'


def free_mac(wanted=None, vms_only=False):
    """(name of a Mac that can take a job, ''), or (None, why not). Without a
    wanted one, the next free Mac in the configured order, which goes round.
    vms_only: not one with permanent runners."""
    known, reasons = macs(), {}
    order = [wanted] if wanted else config().get('order') or list(known)
    first = 0 if wanted else turn[0] % len(order)
    for i in [*range(first, len(order)), *range(first)]:
        name = order[i]
        if name in reasons or vms_only and 'label' in known.get(name, {}):
            continue
        why = mac_ready(name, known[name]) if name in known else 'unknown Mac'
        if not why:
            if not wanted:
                turn[0] = i + 1
            return name, ''
        reasons[name] = why
    return None, '; '.join(f'{name}: {why}' for name, why in reasons.items())


def workflow_current():
    blob = lambda ref: gh(f'repos/{REPO}/contents/.github/workflows/{WORKFLOW}?ref={ref}')['sha']
    return blob('main') == blob(BRANCH)


def give_back(sha, name, what, pause):
    """The job ended without a verdict: another try, on another Mac if one is free."""
    away[name] = time.time() + pause
    with lock:
        tries[sha] = tries.get(sha, 0) + 1
        if tries[sha] < TRIES:
            back.add(sha)
    log(f'{what}: ' + ('will try again' if sha in back else f'giving up after {TRIES} tries'))


def put_back():
    """Make the jobs that were given back due again."""
    with lock:
        shas = set(back)
        back.clear()
    if shas:
        save({sha: v for sha, v in load().items() if sha not in shas})


def run_job(name, status_sha, build_sha, what):
    label = 'aether-mac-' + secrets.token_hex(16)
    runner_id = vm = None
    again = True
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
        try:
            vm.wait(timeout=JOB_LIMIT + 300)
        except subprocess.TimeoutExpired:
            again = False
            raise RuntimeError('took too long') from None
        # A lost connection ends the wait too: then the build is not over.
        if not cleanup(label, runner_id):
            raise RuntimeError('ended without a verdict')
        log(f'finished {what}')
    except Exception as e:                       # one bad job must not stop the service
        log(f'FAILED {what} on {name}: {e}')
        if vm and vm.poll() is None:
            vm.terminate()
        cleanup(label, runner_id)
        if again:
            give_back(status_sha, name, what, PAUSE)
    finally:
        with lock:
            active.pop(status_sha, None)


def run_permanent(name, status_sha, build_sha, what, ci_job=None):
    """run_job for a Mac with permanent runners."""
    run, pause, again = None, PAUSE, True
    try:
        label = macs()[name]['label']
        inputs = {'status_sha': status_sha, 'build_sha': build_sha, 'runner_label': label}
        if ci_job:
            inputs['ci_job'] = str(ci_job)
        run = gh(f'repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches', 'POST',
                 {'ref': BRANCH, 'return_run_details': True, 'inputs': inputs})['workflow_run_id']
        log(f'dispatched {what} to {name} as run {run}')
        began, job = time.time(), {}
        while job.get('status') != 'completed':
            time.sleep(10 if ci_job and not job.get('runner_id') else 30)
            waited = time.time() - began
            try:
                jobs = gh(f'repos/{REPO}/actions/runs/{run}/jobs')['jobs']
                job = next((j for j in jobs if j['name'] == 'check-macos-backup'), {})
            except RuntimeError as e:
                log(f'run {run}:', e)
            else:
                if ((ci_job and waited >= 60 and job.get('status') == 'queued')
                        or (not ci_job and waited > PICKUP and job.get('status') in (None, 'queued'))):
                    pause = AWAY
                    raise RuntimeError('no runner took it')
            if waited > JOB_LIMIT + 300:
                again = False
                raise RuntimeError('took too long')
        if job['conclusion'] != 'success' and not any(
                s['name'].startswith('Record that') and s['conclusion'] == 'success' for s in job['steps']):
            raise RuntimeError('ended without a verdict')
        log(f'finished {what}')
    except Exception as e:                       # one bad job must not stop the service
        log(f'FAILED {what} on {name}: {e}')
        if ci_job:
            # A closed offer is normal. Only sideline a farm that never picked up.
            if pause == AWAY:
                away[name] = time.time() + pause
        elif again:
            give_back(status_sha, name, what, pause)
        if run and (not ci_job or pause == AWAY):
            try:
                gh(f'repos/{REPO}/actions/runs/{run}/cancel', 'POST')
            except RuntimeError:
                pass                             # already over
    finally:
        with lock:
            active.pop(status_sha, None)


def cleanup(label, runner_id):
    """Cancel a run nobody can pick up any more and drop an unused runner. False
    if the build wasn't over, or GitHub doesn't say."""
    over = True
    try:
        for r in gh(f'repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=20')['workflow_runs']:
            if r['display_title'].endswith(label) and r['status'] != 'completed':
                for wait in (5, 10, None):       # GitHub may hear of the end a little later
                    jobs = gh(f"repos/{REPO}/actions/runs/{r['id']}/jobs")['jobs']
                    open_ = any(j['name'] == 'check-macos-backup' and j['status'] != 'completed' for j in jobs)
                    if not open_ or wait is None:
                        break
                    time.sleep(wait)
                if open_:
                    over = False
                    gh(f"repos/{REPO}/actions/runs/{r['id']}/cancel", 'POST')
    except RuntimeError as e:
        over = False
        log('cleanup:', e)
    if runner_id:
        try:
            gh(f'orgs/{ORG}/actions/runners/{runner_id}', 'DELETE')
        except RuntimeError:
            pass                                 # already gone after its one job
    return over


# ── GitHub's own job, once a Mac here has passed the commit ───────────────

def passed_here(sha):
    """Whether macos-backup.yml passed this commit; the same test as in ci.yml."""
    said = [s for s in gh(f'repos/{REPO}/commits/{sha}/statuses?per_page=100') if s['context'] == 'macOS backup'][:1]
    if not said or said[0]['state'] != 'success' or said[0]['creator']['login'] != 'github-actions[bot]':
        return False
    run_id = (said[0]['target_url'] or '').rsplit('/', 1)[-1]
    if not run_id.isdecimal():
        return False
    run = gh(f'repos/{REPO}/actions/runs/{run_id}')
    return (run['path'], run['event'], run['head_branch'], run['conclusion']) == (
        f'.github/workflows/{WORKFLOW}', 'workflow_dispatch', BRANCH, 'success')


def is_head(sha):
    """Whether an open PR still ends in this commit. Running an older one's CI again
    would cancel the CI of the newer."""
    return any(p['head']['sha'] == sha for p in gh(f'repos/{REPO}/pulls?state=open&base=main&per_page=100'))


def only_mac_waits(run_id):
    """Whether a hosted Mac is all this CI run still waits for. Cancelling it any
    earlier would take the other checks along."""
    jobs = {j['name']: j for j in gh(f'repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100')['jobs']}
    mac = jobs.pop(HOSTED, None) or jobs.pop('check-macos', None)
    jobs.pop('macos-gate', None)
    return bool(mac and mac['status'] == 'queued' and any(x.startswith('macos') for x in mac['labels'])
                and CHOOSERS & jobs.keys() and all(j['status'] == 'completed' for j in jobs.values()))


def end_waits():
    """Cancel the PR runs that wait for a Mac although one here has passed the commit."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    for status in ('in_progress', 'queued'):
        for run in gh(f'repos/{REPO}/actions/workflows/ci.yml/runs?status={status}&event=pull_request&created=%3E%3D{since}&per_page=100')['workflow_runs']:
            sha = run['head_sha']
            if run['id'] in ended or run['run_attempt'] > ENDS or not only_mac_waits(run['id']):
                continue
            # Looked at again last: a Mac may have come free meanwhile.
            if passed_here(sha) and is_head(sha) and only_mac_waits(run['id']):
                ended[run['id']] = [run['run_attempt'], False]
                gh(f"repos/{REPO}/actions/runs/{run['id']}/cancel", 'POST')
                log(f'{sha[:9]} passed here: ended the wait of CI run', run['id'])


def follow_up():
    """See that check-macos ran again after its wait was ended."""
    for run_id, (attempt, seen) in list(ended.items()):
        run = gh(f'repos/{REPO}/actions/runs/{run_id}')
        if run['run_attempt'] != attempt or run['conclusion'] == 'success':
            del ended[run_id]
        elif run['status'] == 'completed' and not seen:
            ended[run_id][1] = True              # macos-runner-retry.yml's turn
        elif run['status'] == 'completed':
            del ended[run_id]
            job = next(j for j in gh(f'repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100')['jobs'] if j['name'] in CHOOSERS)
            if is_head(run['head_sha']):
                gh(f"repos/{REPO}/actions/jobs/{job['id']}/rerun", 'POST')
                log('started check-macos again in CI run', run_id)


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


def offer_farm(seen):
    """One shot per live CI offer. The exact CI job ID changes on a rerun."""
    known = macs()
    name = next((n for n, m in known.items() if m.get('label') == 'aether-mac-farm'), None)
    if not name or mac_ready(name, known[name]):
        return
    path = f'repos/{REPO}/actions/workflows/ci.yml/runs?event=pull_request&per_page=100'
    runs = [r for r in gh(path)['workflow_runs'] if r['status'] in ('queued', 'in_progress')]
    seen.intersection_update((r['id'], r['run_attempt']) for r in runs)
    done = load()
    for run in reversed(runs):
        if run['event'] != 'pull_request':
            continue
        key = run['id'], run['run_attempt']
        if key in seen or run['head_sha'] in active:
            continue
        if mac_ready(name, known[name]):
            return
        jobs = gh(f"repos/{REPO}/actions/runs/{key[0]}/attempts/{key[1]}/jobs")['jobs']
        offer = next((j for j in jobs if j['name'] == 'macos-farm'), None)
        if not offer or offer['status'] != 'in_progress':
            if (offer and offer['status'] == 'completed') or any(j['name'] == 'macos-runner' for j in jobs):
                seen.add(key)
            continue
        token = f"offer-{offer['id']}"
        if token in done:
            seen.add(key)
            continue
        job = resolve(run)
        if isinstance(job, str):
            log(f"skip {run['head_sha'][:9]}: {job}")
            seen.add(key)
            continue
        if not workflow_current():
            return
        # Save before dispatch. Even a lost POST response or a service restart
        # must not send a second job. The worker checks acceptance before checkout.
        done[token] = job[0]
        save(done)
        seen.add(key)
        start(name, (*job, offer['id']))


def poll(said):
    """One round. said: what the last one logged as the reason to wait."""
    put_back()
    if not workflow_current():
        why = f"{BRANCH} has another {WORKFLOW} than main: update the branch"
        if why != said:
            log(why)
        return why
    by_hand()
    done = load()
    given_up = candidates(done)
    for run in given_up + waiting(done):
        if run['head_sha'] in active:
            continue
        job = resolve(run, older_main=run not in given_up)
        if isinstance(job, str):
            log(f"skip {run['head_sha'][:9]}: {job}")
            if 'mergeable' not in job and 'out of date' not in job:
                done[run['head_sha']] = job
                save(done)
            continue
        name, why = free_mac(vms_only=run.get('mac_job') == HOSTED)
        if not name:
            if why != said:
                log('No Mac available:', why)
            return why
        done[job[0]] = 'started ' + datetime.now().isoformat(timespec='seconds')
        save(done)
        start(name, job)
    return None


def main():
    me, said = Path(__file__), None
    version = me.stat().st_mtime_ns
    seen, legacy_due = set(), 0
    log('watching', REPO, 'for', ', '.join(macs()))
    while True:
        try:
            offer_farm(seen)
        except Exception as e:
            log('farm offers:', e)
        if time.monotonic() >= legacy_due:
            try:
                said = poll(said)
            except Exception as e:
                log('poll:', e)
            try:
                follow_up()
                end_waits()
            except Exception as e:
                log('ending waits:', e)
            legacy_due = time.monotonic() + POLL
        time.sleep(OFFER_POLL)
        # A deploy replaces this file. Take the new one between jobs; systemd starts it.
        if not active and not ended and me.stat().st_mtime_ns != version:
            put_back()
            return log('new version: restarting')


if __name__ == '__main__':
    sys.exit(main())
