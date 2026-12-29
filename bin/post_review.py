#!/usr/bin/env python3
"""A special review: what is still open on a PR, Claude's verdict, and posting it.

  post_review.py items PR OUT.json            open change requests and threads, as Markdown; token on stdin
  post_review.py submit REQUEST LOG ITEMS OUT SESSION   turn Claude's final message into a verdict file
  post_review.py nits REQUEST VERDICT         the nits to fix before the approval; exit 1 if there are none
  post_review.py add-fix VERDICT WORKTREE LOG BASE OUT    the verdict with the fixes made in the worktree
  post_review.py no-fix VERDICT REASON        record why there are no fixes
  post_review.py post PR VERDICT              post it (ac-review-post@PR.service)
  post_review.py set-token                    store the reviewer's token (as root)
  post_review.py set-fork-token               store its token for contributors' forks (as root)

The agent runs all but the last three. Posting happens in its own service and account,
with a token the agent cannot read, and only for the PR and commit that a
maintainer approved with a passkey (the grant, written by dispatch.py). Each
grant is used once. Every step is appended to audit.jsonl in the service's
state folder, which the agent can read but not change.

If the maintainer chose it, fixes for the review's nits are committed to the PR's
branch first. The approval then covers that commit, which only this service makes.
"""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

OWNER, NAME = 'aethersdr', 'AetherSDR'
REVIEWER = 'AetherClaude'
OWN_AUTHORS = ('AetherClaude', 'aethersdr-agent')
GRANT_SECONDS = 9 * 3600
MAX_BODY = 60000
MAX_FIX_LINES = 200
# GitHub takes whole files, in one request that it ends after 10 seconds.
MAX_FIX_BYTES = 300_000
FIX_PATH = re.compile(r'(?!.*/\.)(?:src|tests|docs|resources|plugins)/[^\0-\x1f\\]+')
SECRET = re.compile(r'gh[pousr]_[A-Za-z0-9]{36}|ghs_[A-Za-z0-9]+_eyJ|github_pat_[A-Za-z0-9_]{80}|sk-ant-[A-Za-z0-9_-]{40}'
                    r'|-----BEGIN.*PRIVATE KEY-----|AKIA[A-Z0-9]{16}')

QUERY = '''query($o:String!,$r:String!,$n:Int!){viewer{login} repository(owner:$o,name:$r){pullRequest(number:$n){
id state isDraft headRefOid baseRefName author{login} autoMergeRequest{enabledAt}
latestOpinionatedReviews(first:100){pageInfo{hasNextPage} nodes{state author{login}}}
reviews(first:100,states:CHANGES_REQUESTED){pageInfo{hasNextPage} nodes{id url body submittedAt author{login}
 comments(first:50){nodes{path line body}}}}
reviewThreads(first:100){pageInfo{hasNextPage} nodes{id isResolved path line comments(first:20){nodes{author{login} body}}}}
}}}'''


FIX_QUERY = '''query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
isCrossRepository maintainerCanModify headRefName headRepository{nameWithOwner}
files(first:100){pageInfo{hasNextPage} nodes{path}}}}}'''


class Stop(Exception):
    """The review can't be posted as it is; the message says why."""


def graphql(token):
    def call(query, **variables):
        data = json.dumps({'query': query, 'variables': variables}).encode()
        req = urllib.request.Request('https://api.github.com/graphql', data=data, headers={
            'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'User-Agent': 'AetherClaude'})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                reply = json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f'GitHub answered {e.code}') from None
        if reply.get('errors'):
            raise RuntimeError('; '.join(str(e.get('message')) for e in reply['errors'])[:400])
        return reply['data']
    return call


def login(node):
    return ((node or {}).get('author') or {}).get('login') or 'ghost'


def fetch(gql, number):
    """(PR, open items, the token's account). Items: change requests still in force and unresolved threads."""
    data = gql(QUERY, o=OWNER, r=NAME, n=number)
    pr = data['repository']['pullRequest']
    for part in ('latestOpinionatedReviews', 'reviews', 'reviewThreads'):
        if pr[part]['pageInfo']['hasNextPage']:
            raise Stop('This PR has more than 100 reviews or threads, too many to check safely.')
    blocking = {login(r) for r in pr['latestOpinionatedReviews']['nodes'] if r['state'] == 'CHANGES_REQUESTED'}
    items = [{'id': r['id'], 'kind': 'review', 'by': login(r), 'url': r['url'], 'text': r['body'],
              'comments': r['comments']['nodes']} for r in pr['reviews']['nodes'] if login(r) in blocking]
    items += [{'id': t['id'], 'kind': 'thread', 'by': login((t['comments']['nodes'] or [None])[0]),
               'where': f"{t['path']}:{t['line'] or '?'}", 'comments': t['comments']['nodes']}
              for t in pr['reviewThreads']['nodes'] if not t['isResolved']]
    return pr, items, data['viewer']['login']


def describe(items):
    if not items:
        return 'No change requests are in force and no review threads are open.'
    out = []
    for i, item in enumerate(items, 1):
        if item['kind'] == 'review':
            out.append(f"### Item R{i}: changes requested by {item['by']}\n\n{item['text']}")
            out += [f"- `{c['path']}:{c['line'] or '?'}` {c['body']}" for c in item['comments']]
        else:
            out.append(f"### Item R{i}: open thread at `{item['where']}`\n")
            out += [f'- {login(c)}: {c["body"]}' for c in item['comments']]
    return '\n'.join(out)


def parse(text, count):
    """Claude's final message as (body, blockers, {item number: (resolved, evidence)}, nits). Raises Stop if incomplete."""
    text = text.rsplit('--- ATTEMPT ', 1)[-1]
    start, end = text.find('<review-body>'), text.rfind('</review-body>')
    blocks = re.findall(r'```review-verdict[ \t]*\n(.*?)```', text[end:], re.S) if 0 <= start < end else []
    try:
        verdict = json.loads(blocks[-1])
        body = text[start + len('<review-body>'):end].strip()
        blockers = [' '.join(b.split()) for b in verdict['blockers']]
        items = {}
        for it in verdict['items']:
            n = int(re.fullmatch(r'R(\d+)', it['id'])[1])
            if n in items or type(it['resolved']) is not bool:
                raise ValueError(it['id'])
            items[n] = (it['resolved'], ' '.join(it['evidence'].split())[:600])
        if verdict['decision'] not in ('approve', 'request_changes') or not body:
            raise ValueError('decision')
        if verdict['decision'] == 'request_changes' and not blockers and all(r for r, _ in items.values()):
            raise ValueError('changes requested without a reason')
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        raise Stop('Claude ended without a complete verdict.') from None
    if set(items) != set(range(1, count + 1)):
        raise Stop('Claude did not judge every open item.')
    if verdict['decision'] == 'approve' and (blockers or not all(r for r, _ in items.values())):
        raise Stop('Claude approved although something is still open.')
    nits = verdict.get('nits')   # optional, so a malformed list doesn't cost the review
    nits = [' '.join(n.split())[:600] for n in nits if isinstance(n, str) and n.strip()][:20] if isinstance(nits, list) else []
    return body, blockers, items, nits


def submit(request, log, items_file, out, session):
    items = json.loads(Path(items_file).read_text())
    body, blockers, judged, nits = parse(Path(log).read_text(errors='replace'), len(items))
    try:
        body = subprocess.run([str(Path(__file__).resolve().parent / 'bot-cost.py'), 'wrap', '--kind', 'pr_review',
                               '--target', f"pr:{request['pr']}", '--session-id', session, '--body', '-'],
                              input=body, capture_output=True, text=True, check=True, timeout=60).stdout or body
    except (OSError, subprocess.SubprocessError):
        pass
    verdict = {'trace_id': os.environ.get('AETHER_TRACE_ID', ''), 'id': request['id'], 'pr': request['pr'], 'sha': request['sha'], 'body': body, 'blockers': blockers, 'nits': nits,
               'items': [{'id': item['id'], 'kind': item['kind'], 'by': item['by'], 'where': item.get('where', ''),
                          'resolved': judged[n][0], 'evidence': judged[n][1]} for n, item in enumerate(items, 1)]}
    text = json.dumps(verdict)
    check_secrets(text, 'The review text')
    write(out, text)


def check_secrets(text, what):
    import github_control   # not at the top: the posting service runs this file with -I
    try:
        found = github_control.contains_secret(text)
    except OSError:
        raise Stop(f'{what} could not be checked for secrets, so it was not passed on.')
    if found:
        raise Stop(f'{what} contains a secret, so it was not passed on.')


def write(out, text):
    tmp = Path(f'{out}.new')
    tmp.write_text(text)
    tmp.chmod(0o644)
    os.replace(tmp, out)


def overruled(items, grant):
    """Whose standing change requests keep this review from being an approval."""
    return [] if grant.get('dismiss') is True else sorted({i['by'] for i in items if i['kind'] == 'review' and i['by'] != REVIEWER})


def nits_to_fix(grant, verdict):
    """The nits, if the maintainer wants them fixed and the review ends in an approval."""
    if grant.get('fix') is not True or verdict['blockers'] or not all(i['resolved'] is True for i in verdict['items']) \
            or overruled(verdict['items'], grant):
        return []
    return verdict['nits']


def git(worktree, *args):
    return subprocess.run(['git', '-C', worktree, *args], capture_output=True, check=True, timeout=120).stdout


def collect(worktree, base):
    """The changed files in full. Only edits to plain files that the PR changes too."""
    ours = set(git(worktree, 'diff', '--name-only', '--no-renames', '-z', f'main...{base}').decode().split('\0'))
    raw = git(worktree, 'diff', '--cached', '--raw', '--no-abbrev', '--no-renames', '-z', base).decode().split('\0')[:-1]
    files, size = [], 0
    for info, path in zip(raw[::2], raw[1::2]):
        old, new, _, blob, status = info.lstrip(':').split()
        if (old, new, status) != ('100644', '100644', 'M') or path not in ours or not FIX_PATH.fullmatch(path):
            raise Stop(f'they touch {path}, which is not a source file this PR edits.')
        content = git(worktree, 'cat-file', 'blob', blob)
        size += len(content)
        files.append({'path': path, 'content': base64.b64encode(content).decode()})
    count = git(worktree, 'diff', '--cached', '--numstat', '--no-renames', base).decode().split('\n')[:-1]
    if any(line.startswith('-') for line in count) or sum(int(n) for line in count for n in line.split('\t')[:2]) > MAX_FIX_LINES:
        raise Stop(f'they change more than {MAX_FIX_LINES} lines.')
    if size > MAX_FIX_BYTES:
        raise Stop('the files are too large to send to GitHub in one commit.')
    return files


def add_fix(verdict_file, worktree, log, base, out):
    """Write the verdict with the staged changes and Claude's account of them to out."""
    verdict = json.loads(Path(verdict_file).read_text())
    text = Path(log).read_text(errors='replace').rsplit('--- ATTEMPT ', 1)[-1]
    try:
        told = {i['id']: (i['fixed'], ' '.join(i['note'].split())[:600]) for i in
                json.loads(re.findall(r'```nit-fixes[ \t]*\n(.*?)```', text, re.S)[-1])}
        done = [{'nit': nit, 'fixed': told[f'N{n}'][0] is True, 'note': told[f'N{n}'][1]} for n, nit in enumerate(verdict['nits'], 1)]
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        raise Stop('Claude ended without saying what it fixed.') from None
    files = collect(worktree, base)
    if files and not any(d['fixed'] for d in done):
        raise Stop('files changed although Claude reported no fix.')
    if not files and any(d['fixed'] for d in done):
        raise Stop('Claude reported fixes, but no file changed.')
    check_secrets(json.dumps(done), 'The text on the fixes')
    write(out, json.dumps({**verdict, 'fix': {'files': files, 'nits': done}}))


def fix_lines(fix):
    return '\n'.join(f"- {'Fixed' if n['fixed'] else 'Left'}: {n['nit']} {n['note']}" for n in fix['nits'])


def push_fix(gql, grant, fix, commit):
    """Commit the fixes on top of the approved commit and return the new head.
    GitHub refuses the commit if the branch has moved, and signs it."""
    pr = gql(FIX_QUERY, o=OWNER, r=NAME, n=grant['pr'])['repository']['pullRequest']
    fork = pr['isCrossRepository']
    if not pr['headRepository'] or (fork and not pr['maintainerCanModify']):
        raise Stop('the author does not allow edits by maintainers.')
    allowed = {f['path'] for f in pr['files']['nodes']}
    if pr['files']['pageInfo']['hasNextPage']:
        raise Stop('this PR has more than 100 files.')
    data = b''
    for f in fix['files']:
        if f['path'] not in allowed or not FIX_PATH.fullmatch(f['path']):
            raise Stop(f"{f['path']} is not a source file this PR edits.")
        data += base64.b64decode(f['content'], validate=True)
    if len(data) > MAX_FIX_BYTES or SECRET.search(data.decode(errors='replace')):
        raise Stop('the changed files are too large or contain a credential.')
    fixed = [n['nit'] for n in fix['nits'] if n['fixed']]
    return commit(fork)('''mutation($input:CreateCommitOnBranchInput!){createCommitOnBranch(input:$input){commit{oid}}}''', input={
        'branch': {'repositoryNameWithOwner': pr['headRepository']['nameWithOwner'], 'branchName': pr['headRefName']},
        'expectedHeadOid': grant['sha'],
        'message': {'headline': 'Fix review nits', 'body': '\n'.join(f'- {n}' for n in fixed)
                    + f"\n\nFound and fixed by {REVIEWER} in its review of #{grant['pr']}."},
        'fileChanges': {'additions': [{'path': f['path'], 'contents': f['content']} for f in fix['files']]},
    })['createCommitOnBranch']['commit']['oid']


def fixed_head(gql, grant, fix, commit, pause=time.sleep):
    """(commit to approve, why the fixes are not in it). Never a commit this service didn't make or the maintainer didn't name."""
    head, why = grant['sha'], ''
    try:
        head = push_fix(gql, grant, fix, commit)
    except Stop as e:
        why = str(e)
    except (RuntimeError, OSError) as e:
        why = f'GitHub did not take the commit ({type(e).__name__}).'
        pause(10)   # a request that seemed to fail may still arrive
    for _ in range(20):
        now = fetch(gql, grant['pr'])[0]['headRefOid']
        if now == head:
            return head, why
        if why or now != grant['sha']:
            break
        pause(3)
    raise Stop('The PR has other commits than expected after the nits were fixed. Nothing was approved. Start the review again.')


def item_lines(items):
    return '\n'.join(f"- {'Resolved' if i['resolved'] else '**Still open**'}: "
                     + (f"changes requested by {i['by']}" if i['kind'] == 'review' else f"thread at `{i['where']}`")
                     + f". {i['evidence']}" for i in items)


def post(gql, grant, verdict, now, claim, commit=None, pause=time.sleep):
    """Post one review. Returns (state, message, url, commit reviewed). claim() is called right before the first
    change. commit(fork) returns the GitHub call that may write to the PR's branch."""
    if now - grant['at'] > GRANT_SECONDS:
        raise Stop('The passkey approval for this review has expired.')
    if any(verdict.get(k) != grant[k] for k in ('id', 'pr', 'sha')):
        raise Stop('The verdict does not belong to the approved review.')
    pr, current, viewer = fetch(gql, grant['pr'])
    if viewer != REVIEWER:
        raise Stop(f'The reviewer token belongs to {viewer}, not {REVIEWER}.')
    if pr['state'] != 'OPEN' or pr['isDraft'] or pr['baseRefName'] != 'main':
        raise Stop('The PR is closed, a draft, or not aimed at main.')
    if login(pr) in OWN_AUTHORS:
        raise Stop('AetherClaude does not review its own PRs.')
    if pr['headRefOid'] != grant['sha']:
        raise Stop('New commits arrived during the review. Start it again for the new version.')
    judged = {i['id']: i for i in verdict['items']}
    approve = not verdict['blockers'] and all(i['resolved'] is True for i in verdict['items'])
    if approve and any(i['id'] not in judged for i in current):
        raise Stop('A new change request or thread arrived during the review. Start it again.')
    # Someone else's change request is only overruled if the maintainer chose that.
    standing = overruled(current, grant)
    comment = approve and bool(standing)
    fix, head = verdict.get('fix') if approve and not comment and grant.get('fix') is True else None, grant['sha']
    body = verdict['body']
    if verdict['items']:
        body += '\n\n### Earlier change requests and open threads\n\n' + item_lines(verdict['items'])
    if comment:
        body += ('\n\nThis review found nothing left to fix. It is a comment, not an approval, because the change request of '
                 + ', '.join(standing) + ' still stands.')
    nits = '\n\n### Nits\n\n' + fix_lines(fix) if fix and fix.get('nits') else ''
    if SECRET.search(body + nits) or len(body + nits) > MAX_BODY:
        raise Stop('The review text is too long or contains a credential.')
    claim()
    said = ''
    if fix:
        why = fix.get('failed', '')
        if fix.get('files'):
            head, why = fixed_head(gql, grant, fix, commit, pause)
        if head != grant['sha']:
            said = f' Nits fixed in {head[:10]}.'
            body += nits + f'\n\n{REVIEWER} committed the fixes as {head}. This approval covers that commit.'
        elif why:
            said = f' The nits were not fixed: {why}'
            body += f'\n\nThe nits were not fixed: {why}'
        else:
            body += nits
    body += '\n\n<sub>Special review of ' + grant['sha'][:10] + ', started by a maintainer.</sub>'
    review = gql('''mutation($p:ID!,$c:GitObjectID!,$b:String!,$e:PullRequestReviewEvent!){addPullRequestReview(
input:{pullRequestId:$p,commitOID:$c,body:$b,event:$e}){pullRequestReview{url}}}''', p=pr['id'], c=head, b=body,
                 e='COMMENT' if comment else 'APPROVE' if approve else 'REQUEST_CHANGES')['addPullRequestReview']['pullRequestReview']
    if comment:
        return 'commented', f"Nothing left to fix, but not approved: the change request of {', '.join(standing)} still stands.", review['url'], head
    if not approve:
        return 'changes_requested', 'Changes requested.', review['url'], head
    try:
        return 'approved', finish(gql, grant, judged, current, head, pause) + said, review['url'], head
    except (Stop, RuntimeError, OSError) as e:
        return 'incomplete', f'Approved, but the steps after it did not finish: {e}{said}', review['url'], head


def finish(gql, grant, judged, current, head, pause):
    """After the approval of head: clear the resolved objections, then arm auto-merge if that was approved too."""
    for item in current:
        if item['kind'] == 'review':
            gql('''mutation($i:ID!,$m:String!){dismissPullRequestReview(input:{pullRequestReviewId:$i,message:$m}){
pullRequestReview{id}}}''', i=item['id'], m=f"Resolved at {head[:10]}. {judged[item['id']]['evidence']}")
        else:
            gql('mutation($i:ID!){resolveReviewThread(input:{threadId:$i}){thread{id}}}', i=item['id'])
    pr, left, _ = fetch(gql, grant['pr'])
    if left or pr['headRefOid'] != head:
        raise Stop('new commits or objections arrived meanwhile.')
    if pr['autoMergeRequest']:
        return 'Approved. Auto-merge was already armed.'
    if grant['merge'] is not True:
        return 'Approved. Auto-merge was left off, as chosen.'
    return arm(gql, {'p': pr['id'], 'h': head}, head != grant['sha'], pause)


def arm(gql, args, pushed, pause, tries=6):
    """Arm auto-merge at that commit, or merge if there is nothing to wait for."""
    try:
        gql('''mutation($p:ID!,$h:GitObjectID!){enablePullRequestAutoMerge(input:{pullRequestId:$p,mergeMethod:SQUASH,
expectedHeadOid:$h}){pullRequest{id}}}''', **args)
    except RuntimeError as e:
        if pushed:
            # The new commit's checks have to run. Until GitHub knows them, it may refuse.
            if tries > 1:
                pause(5)
                return arm(gql, args, pushed, pause, tries - 1)
            raise
        # GitHub refuses to arm auto-merge on a PR that has nothing left to wait for:
        # "clean", or "unstable" if only checks that aren't required haven't passed.
        optional = 'unstable status' in str(e)
        if not optional and 'clean status' not in str(e):
            raise
        gql('''mutation($p:ID!,$h:GitObjectID!){mergePullRequest(input:{pullRequestId:$p,mergeMethod:SQUASH,
expectedHeadOid:$h}){pullRequest{id}}}''', **args)
        if optional:
            return 'Approved and merged: every required check had passed, but not every optional one.'
        return 'Approved and merged: nothing was left to wait for.'
    return 'Approved and auto-merge armed.'


def auditor(path, grant, trace_id):
    """A function that appends one step of this review to the audit log."""
    def write(action, **fields):
        with open(path, 'a') as f:
            f.write(json.dumps({'at': int(time.time()), 'action': action, 'id': grant['id'], 'pr': grant['pr'],
                                'sha': grant['sha'], 'trace_id': trace_id, **fields}) + '\n')
    return write


def audited(gql, audit, verdict):
    """gql, with every change it makes on GitHub written to the audit log."""
    about = {i['id']: i for i in verdict.get('items', [])}

    def call(query, **v):
        if not query.startswith('mutation'):
            return gql(query, **v)
        name = re.search(r'\{\s*(\w+)\(', query)[1]
        item = about.get(v.get('i'), {})
        step = {'step': name, **({'event': v['e']} if 'e' in v else {}),
                **{k: item[k] for k in ('by', 'where', 'evidence') if item.get(k)}}
        try:
            reply = gql(query, **v)
        except Exception as e:
            audit('github', **step, error=str(e)[:300])
            raise
        made = ((reply.get(name) or {}).get('commit') or {}).get('oid')
        audit('github', **step, **({'commit': made} if made else {}))
        return reply
    return call


def post_main(number, verdict_file):
    creds, state = Path(os.environ['CREDENTIALS_DIRECTORY']), Path(os.environ['STATE_DIRECTORY'])
    grant = json.loads((creds / 'grant').read_text())
    if grant['pr'] != int(number):
        sys.exit('wrong grant')
    used, result = state / f'{number}.used', state / f'{number}.json'
    if used.exists() and used.read_text() == grant['id']:
        sys.exit('this approval was already used')
    url, head = None, grant['sha']
    audit = auditor(state / 'audit.jsonl', grant, '')
    try:
        verdict = json.loads(Path(verdict_file).read_text())
        if verdict.get('id') == grant['id'] and re.fullmatch(r'[0-9a-f-]{36}', str(verdict.get('trace_id'))):
            audit = auditor(state / 'audit.jsonl', grant, verdict['trace_id'])
        audit('verdict', blockers=verdict['blockers'], items=verdict['items'])
        gql = audited(graphql((creds / 'token').read_text().strip()), audit, verdict)

        def commit(fork):
            name = 'fork-token' if fork else 'token'
            token = (creds / name).read_text().strip() if (creds / name).exists() else 'none'
            if token == 'none':
                raise Stop("the token for contributors' forks is not stored on the host.")
            return audited(graphql(token), audit, verdict)
        outcome, message, url, head = post(gql, grant, verdict, time.time(), lambda: used.write_text(grant['id']), commit)
    except Stop as e:
        outcome, message = 'stopped', str(e)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
        outcome, message = 'error', f'{type(e).__name__}: {e}'[:400]
    audit('result', state=outcome, message=message, url=url, head=head)
    tmp = result.with_suffix('.new')
    tmp.write_text(json.dumps({'id': grant['id'], 'sha': grant['sha'], 'at': int(time.time()), 'state': outcome,
                               'message': message, 'url': url, 'head': head}))
    os.replace(tmp, result)
    print(f'PR #{number}: {outcome}: {message}')


def set_token(name):
    import getpass
    token = getpass.getpass(f'Token of the {REVIEWER} account (not shown): ').strip()
    if name == 'fork-token' and not token.startswith('ghp_'):
        sys.exit("Contributors' forks need a classic token (it starts with ghp_). Nothing was changed.")
    who = graphql(token)('{viewer{login}}')['viewer']['login']
    if who != REVIEWER:
        sys.exit(f'That token belongs to {who}, not {REVIEWER}. Nothing was changed.')
    subprocess.run([str(Path(__file__).resolve().parent / 'ac-secrets.sh'), 'set', name],
                   input=token + '\n', text=True, check=True)
    print('Token stored.')


if __name__ == '__main__':
    command, *args = sys.argv[1:] or ['']
    try:
        if command == 'items':
            found = fetch(graphql(sys.stdin.readline().strip()), int(args[0]))[1]
            Path(args[1]).write_text(json.dumps(found))
            print(describe(found))
        elif command == 'submit':
            submit(json.loads(Path(args[0]).read_text()), *args[1:])
        elif command == 'post':
            post_main(*args)
        elif command == 'nits':
            found = nits_to_fix(*(json.loads(Path(a).read_text()) for a in args))
            print('\n'.join(f'- N{n}: {nit}' for n, nit in enumerate(found, 1)))
            sys.exit(0 if found else 1)
        elif command == 'add-fix':
            add_fix(*args)
        elif command == 'no-fix':
            write(args[0], json.dumps({**json.loads(Path(args[0]).read_text()), 'fix': {'failed': args[1]}}))
        elif command in ('set-token', 'set-fork-token'):
            set_token('reviewer-token' if command == 'set-token' else 'fork-token')
        else:
            sys.exit(__doc__)
    except Stop as e:
        print(e)
        sys.exit(3)
