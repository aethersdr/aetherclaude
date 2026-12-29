#!/usr/bin/env python3
"""A special review: what is still open on a PR, Claude's verdict, and posting it.

  post_review.py items PR OUT.json            open change requests and threads, as Markdown; token on stdin
  post_review.py submit REQUEST LOG ITEMS OUT SESSION   turn Claude's final message into a verdict file
  post_review.py post PR VERDICT              post it (ac-review-post@PR.service)
  post_review.py set-token                    store the reviewer's token (as root)

The agent runs the first two. Posting happens in its own service and account,
with a token the agent cannot read, and only for the PR and commit that a
maintainer approved with a passkey (the grant, written by dispatch.py). Each
grant is used once. Every step is appended to audit.jsonl in the service's
state folder, which the agent can read but not change.
"""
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
SECRET = re.compile(r'gh[pousr]_[A-Za-z0-9]{36}|ghs_[A-Za-z0-9]+_eyJ|github_pat_[A-Za-z0-9_]{80}|sk-ant-[A-Za-z0-9_-]{40}'
                    r'|-----BEGIN.*PRIVATE KEY-----|AKIA[A-Z0-9]{16}')

QUERY = '''query($o:String!,$r:String!,$n:Int!){viewer{login} repository(owner:$o,name:$r){pullRequest(number:$n){
id state isDraft headRefOid baseRefName author{login} autoMergeRequest{enabledAt}
latestOpinionatedReviews(first:100){pageInfo{hasNextPage} nodes{state author{login}}}
reviews(first:100,states:CHANGES_REQUESTED){pageInfo{hasNextPage} nodes{id url body submittedAt author{login}
 comments(first:50){nodes{path line body}}}}
reviewThreads(first:100){pageInfo{hasNextPage} nodes{id isResolved path line comments(first:20){nodes{author{login} body}}}}
}}}'''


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
    """Claude's final message as (body, blockers, {item number: (resolved, evidence)}). Raises Stop if incomplete."""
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
    return body, blockers, items


def submit(request, log, items_file, out, session):
    items = json.loads(Path(items_file).read_text())
    body, blockers, judged = parse(Path(log).read_text(errors='replace'), len(items))
    try:
        body = subprocess.run([str(Path(__file__).resolve().parent / 'bot-cost.py'), 'wrap', '--kind', 'pr_review',
                               '--target', f"pr:{request['pr']}", '--session-id', session, '--body', '-'],
                              input=body, capture_output=True, text=True, check=True, timeout=60).stdout or body
    except (OSError, subprocess.SubprocessError):
        pass
    verdict = {'trace_id': os.environ.get('AETHER_TRACE_ID', ''), 'id': request['id'], 'pr': request['pr'], 'sha': request['sha'], 'body': body, 'blockers': blockers,
               'items': [{'id': item['id'], 'kind': item['kind'], 'by': item['by'], 'where': item.get('where', ''),
                          'resolved': judged[n][0], 'evidence': judged[n][1]} for n, item in enumerate(items, 1)]}
    text = json.dumps(verdict)
    import github_control   # not at the top: the posting service runs this file with -I
    try:
        found = github_control.contains_secret(text)
    except OSError:
        raise Stop('The review text could not be checked for secrets, so it was not passed on.')
    if found:
        raise Stop('The review text contains a secret, so it was not passed on.')
    tmp = Path(f'{out}.new')
    tmp.write_text(text)
    tmp.chmod(0o644)
    os.replace(tmp, out)


def item_lines(items):
    return '\n'.join(f"- {'Resolved' if i['resolved'] else '**Still open**'}: "
                     + (f"changes requested by {i['by']}" if i['kind'] == 'review' else f"thread at `{i['where']}`")
                     + f". {i['evidence']}" for i in items)


def post(gql, grant, verdict, now, claim):
    """Post one review. Returns (state, message, url). claim() is called right before the first change."""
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
    standing = sorted({i['by'] for i in current if i['kind'] == 'review' and i['by'] != REVIEWER})
    comment = approve and bool(standing) and grant.get('dismiss') is not True
    body = verdict['body']
    if verdict['items']:
        body += '\n\n### Earlier change requests and open threads\n\n' + item_lines(verdict['items'])
    if comment:
        body += ('\n\nThis review found nothing left to fix. It is a comment, not an approval, because the change request of '
                 + ', '.join(standing) + ' still stands.')
    body += '\n\n<sub>Special review of ' + grant['sha'][:10] + ', started by a maintainer.</sub>'
    if SECRET.search(body) or len(body) > MAX_BODY:
        raise Stop('The review text is too long or contains a credential.')
    claim()
    review = gql('''mutation($p:ID!,$c:GitObjectID!,$b:String!,$e:PullRequestReviewEvent!){addPullRequestReview(
input:{pullRequestId:$p,commitOID:$c,body:$b,event:$e}){pullRequestReview{url}}}''', p=pr['id'], c=grant['sha'], b=body,
                 e='COMMENT' if comment else 'APPROVE' if approve else 'REQUEST_CHANGES')['addPullRequestReview']['pullRequestReview']
    if comment:
        return 'commented', f"Nothing left to fix, but not approved: the change request of {', '.join(standing)} still stands.", review['url']
    if not approve:
        return 'changes_requested', 'Changes requested.', review['url']
    try:
        return 'approved', finish(gql, grant, judged, current), review['url']
    except (Stop, RuntimeError, OSError) as e:
        return 'incomplete', f'Approved, but the steps after it did not finish: {e}', review['url']


def finish(gql, grant, judged, current):
    """After the approval: clear the resolved objections, then arm auto-merge if that was approved too."""
    for item in current:
        if item['kind'] == 'review':
            gql('''mutation($i:ID!,$m:String!){dismissPullRequestReview(input:{pullRequestReviewId:$i,message:$m}){
pullRequestReview{id}}}''', i=item['id'], m=f"Resolved at {grant['sha'][:10]}. {judged[item['id']]['evidence']}")
        else:
            gql('mutation($i:ID!){resolveReviewThread(input:{threadId:$i}){thread{id}}}', i=item['id'])
    pr, left, _ = fetch(gql, grant['pr'])
    if left or pr['headRefOid'] != grant['sha']:
        raise Stop('new commits or objections arrived meanwhile.')
    if pr['autoMergeRequest']:
        return 'Approved. Auto-merge was already armed.'
    if grant['merge'] is not True:
        return 'Approved. Auto-merge was left off, as chosen.'
    args = {'p': pr['id'], 'h': grant['sha']}
    try:
        gql('''mutation($p:ID!,$h:GitObjectID!){enablePullRequestAutoMerge(input:{pullRequestId:$p,mergeMethod:SQUASH,
expectedHeadOid:$h}){pullRequest{id}}}''', **args)
    except RuntimeError as e:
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
        audit('github', **step)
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
    url = None
    audit = auditor(state / 'audit.jsonl', grant, '')
    try:
        verdict = json.loads(Path(verdict_file).read_text())
        if verdict.get('id') == grant['id'] and re.fullmatch(r'[0-9a-f-]{36}', str(verdict.get('trace_id'))):
            audit = auditor(state / 'audit.jsonl', grant, verdict['trace_id'])
        audit('verdict', blockers=verdict['blockers'], items=verdict['items'])
        gql = audited(graphql((creds / 'token').read_text().strip()), audit, verdict)
        outcome, message, url = post(gql, grant, verdict, time.time(), lambda: used.write_text(grant['id']))
    except Stop as e:
        outcome, message = 'stopped', str(e)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
        outcome, message = 'error', f'{type(e).__name__}: {e}'[:400]
    audit('result', state=outcome, message=message, url=url)
    tmp = result.with_suffix('.new')
    tmp.write_text(json.dumps({'id': grant['id'], 'sha': grant['sha'], 'at': int(time.time()), 'state': outcome,
                               'message': message, 'url': url}))
    os.replace(tmp, result)
    print(f'PR #{number}: {outcome}: {message}')


def set_token():
    import getpass
    token = getpass.getpass(f'Token of the {REVIEWER} account (not shown): ').strip()
    who = graphql(token)('{viewer{login}}')['viewer']['login']
    if who != REVIEWER:
        sys.exit(f'That token belongs to {who}, not {REVIEWER}. Nothing was changed.')
    subprocess.run([str(Path(__file__).resolve().parent / 'ac-secrets.sh'), 'set', 'reviewer-token'],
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
        elif command == 'set-token':
            set_token()
        else:
            sys.exit(__doc__)
    except Stop as e:
        print(e)
        sys.exit(3)
