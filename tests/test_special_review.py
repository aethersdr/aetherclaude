"""A special review posts only what the passkey approval and the verdict allow.

post_review.py runs against a stand-in for GitHub's GraphQL API; the console's
state and the run's prompt are checked beside it.
"""
import importlib.util
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'bin' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pr_review = load('post_review')
SHA = 'a' * 40
NEW = 'c' * 40
GRANT = {'id': 'g1', 'pr': 7, 'sha': SHA, 'model': 'claude-opus-5-6', 'effort': 'high', 'merge': True, 'dismiss': True, 'fix': False, 'at': 1000}


def message(decision='approve', blockers=(), items=()):
    verdict = {'decision': decision, 'blockers': list(blockers),
               'items': [{'id': i, 'resolved': r, 'evidence': 'a.cpp:1 does it'} for i, r in items]}
    return ('<review-body>\nLooked at ```cpp\nx();\n```\n</review-body>\n\n```review-verdict\n'
            + json.dumps(verdict) + '\n```\n')


class GitHub:
    """One PR with NF0T's change request (sent twice), an approval that replaced ten9876's, and an open thread."""
    def __init__(self, **pr):
        self.calls, self.fail, self.viewer, self.source = [], {}, 'AetherClaude', {}
        self.reviews = {'R_a': 'NF0T', 'R_b': 'NF0T', 'R_old': 'ten9876'}
        self.threads = {'T_1': False, 'T_done': True}
        self.latest = {'NF0T': 'CHANGES_REQUESTED', 'ten9876': 'APPROVED'}
        self.pr = {'id': 'PR', 'state': 'OPEN', 'isDraft': False, 'headRefOid': SHA, 'baseRefName': 'main',
                   'author': {'login': 'jensenpat'}, 'autoMergeRequest': None, **pr}

    def __call__(self, query, **v):
        page = {'hasNextPage': False}
        if query == pr_review.FIX_QUERY:
            return {'repository': {'pullRequest': {'isCrossRepository': True, 'maintainerCanModify': True, 'headRefName': 'topic',
                    'headRepository': {'nameWithOwner': 'jensenpat/AetherSDR'},
                    'files': {'pageInfo': page, 'nodes': [{'path': 'src/a.cpp'}]}, **self.source}}}
        if query.startswith('query'):
            return {'viewer': {'login': self.viewer}, 'repository': {'pullRequest': {
                **self.pr,
                'latestOpinionatedReviews': {'pageInfo': page, 'nodes': [
                    {'state': s, 'author': {'login': w}} for w, s in self.latest.items()]},
                'reviews': {'pageInfo': page, 'nodes': [
                    {'id': i, 'url': 'u', 'body': f'fix {i}', 'submittedAt': '', 'author': {'login': w},
                     'comments': {'nodes': []}} for i, w in self.reviews.items()]},
                'reviewThreads': {'pageInfo': page, 'nodes': [
                    {'id': i, 'isResolved': d, 'path': 'a.cpp', 'line': 3,
                     'comments': {'nodes': [{'author': {'login': 'on8st'}, 'body': 'why?'}]}}
                    for i, d in self.threads.items()]}}}}
        name = re.search(r'\{(\w+)\(', query)[1]
        self.calls.append((name, v))
        if name in self.fail:
            raise RuntimeError(self.fail[name])
        if name == 'createCommitOnBranch':
            self.pr['headRefOid'] = NEW
            return {name: {'commit': {'oid': NEW}}}
        if name == 'dismissPullRequestReview':
            who = self.reviews.pop(v['i'])
            if who not in self.reviews.values():
                del self.latest[who]
        if name == 'resolveReviewThread':
            self.threads[v['i']] = True
        return {'addPullRequestReview': {'pullRequestReview': {'url': 'https://github.com/x'}}}

    def names(self):
        return [n for n, _ in self.calls]


class Posting(unittest.TestCase):
    def verdict(self, gh, resolved=True, blockers=(), **change):
        items = pr_review.fetch(gh, 7)[1]
        return {'id': 'g1', 'pr': 7, 'sha': SHA, 'body': 'body', 'blockers': list(blockers), 'items': [
            {'id': i['id'], 'kind': i['kind'], 'by': i['by'], 'where': i.get('where', ''), 'resolved': resolved,
             'evidence': 'done'} for i in items], **change}

    def post(self, gh, verdict, now=1001, grant=GRANT):
        self.claims = 0

        def claim():
            self.claims += 1
        self.forks, self.pauses = [], []
        *shown, self.head = pr_review.post(gh, grant, verdict, now, claim, lambda fork: self.forks.append(fork) or gh, self.pauses.append)
        return shown

    FIX = {'files': [{'path': 'src/a.cpp', 'content': base64.b64encode(b'int x;').decode()}],
           'nits': [{'nit': 'src/a.cpp:1 typo.', 'fixed': True, 'note': 'Corrected.'}, {'nit': 'Name.', 'fixed': False, 'note': 'Taste.'}]}

    def test_nits_are_fixed_before_the_approval(self):
        gh = GitHub()
        state, text, _ = self.post(gh, self.verdict(gh, fix=self.FIX), grant={**GRANT, 'fix': True})
        self.assertEqual((state, text, self.head), ('approved', 'Approved and auto-merge armed. Nits fixed in cccccccccc.', NEW))
        self.assertEqual(gh.names()[:2] + gh.names()[-1:], ['createCommitOnBranch', 'addPullRequestReview', 'enablePullRequestAutoMerge'])
        made, review = gh.calls[0][1]['input'], gh.calls[1][1]
        self.assertEqual((made['expectedHeadOid'], made['branch'], self.forks),
                         (SHA, {'repositoryNameWithOwner': 'jensenpat/AetherSDR', 'branchName': 'topic'}, [True]))
        self.assertIn('- src/a.cpp:1 typo.', made['message']['body'])
        self.assertNotIn('Name.', made['message']['body'])
        self.assertEqual((review['c'], review['e'], gh.calls[-1][1]['h']), (NEW, 'APPROVE', NEW))
        for words in ('- Fixed: src/a.cpp:1 typo. Corrected.', '- Left: Name. Taste.', NEW):
            self.assertIn(words, review['b'])

    def test_no_fix_is_pushed_unless_chosen_and_approved(self):
        other = {**GRANT, 'fix': True, 'dismiss': False}
        for grant, change, state in ((GRANT, {}, 'approved'), ({**GRANT, 'fix': True}, {'blockers': ['x']}, 'changes_requested'),
                                     (other, {}, 'commented')):
            gh = GitHub()
            self.assertEqual(self.post(gh, self.verdict(gh, fix=self.FIX, **change), grant=grant)[0], state)
            self.assertEqual((gh.names()[0], gh.calls[0][1]['c'], self.head), ('addPullRequestReview', SHA, SHA))

    def test_the_approved_commit_stands_when_the_fix_cannot_be_pushed(self):
        def fix(path='src/a.cpp', text=b'x'):
            return {**self.FIX, 'files': [{'path': path, 'content': base64.b64encode(text).decode()}]}
        page = {'pageInfo': {'hasNextPage': True}, 'nodes': [{'path': 'src/a.cpp'}]}
        cases = [({'failed': 'the build failed.'}, {}, {}), (fix('src/b.cpp'), {}, {}), (fix(text=b'ghp_' + b'a' * 36), {}, {}),
                 (fix(text=b'x' * (pr_review.MAX_FIX_BYTES + 1)), {}, {}), (self.FIX, {'maintainerCanModify': False}, {}),
                 (self.FIX, {'headRepository': None}, {}), (self.FIX, {'files': page}, {}), (self.FIX, {}, {'createCommitOnBranch': 'no'})]
        for change, source, fail in cases:
            with self.subTest(change=str(change)[:80], source=source, fail=fail):
                gh = GitHub()
                gh.source, gh.fail = source, fail
                state, text, _ = self.post(gh, self.verdict(gh, fix=change), grant={**GRANT, 'fix': True})
                self.assertEqual((state, self.head), ('approved', SHA))
                self.assertIn('The nits were not fixed: ', text)
                review = next(v for n, v in gh.calls if n == 'addPullRequestReview')
                self.assertEqual((review['c'], gh.calls[-1][1]['h']), (SHA, SHA))
                self.assertNotIn('- Fixed', review['b'])
        for path in ('src/../x', 'src/.x', '.github/workflows/a.yml', 'src/a\nb', 'CMakeLists.txt', '/src/a'):
            self.assertIsNone(pr_review.FIX_PATH.fullmatch(path), path)

    def test_only_the_own_commit_is_approved(self):
        # The request seemed to fail, but the branch moved; or someone else pushed right after.
        for error, head in (('timed out', NEW), (None, 'd' * 40)):
            gh = GitHub()
            verdict = self.verdict(gh, fix=self.FIX)
            real = gh.__call__

            def call(query, **v):
                if 'createCommitOnBranch' not in query:
                    return real(query, **v)
                gh.pr['headRefOid'] = head
                if error:
                    raise OSError(error)
                return {'createCommitOnBranch': {'commit': {'oid': NEW}}}
            with self.assertRaises(pr_review.Stop):
                pr_review.post(gh, {**GRANT, 'fix': True}, verdict, 1001, lambda: None, lambda fork: call, lambda s: None)
            self.assertEqual(gh.names(), [])

    def test_a_pr_with_a_new_commit_is_armed_and_never_merged(self):
        gh = GitHub()
        gh.fail['enablePullRequestAutoMerge'] = 'Pull request is in clean status'
        self.assertEqual(self.post(gh, self.verdict(gh, fix=self.FIX), grant={**GRANT, 'fix': True})[0], 'incomplete')
        self.assertNotIn('mergePullRequest', gh.names())
        self.assertEqual(self.pauses, [5] * 5)

    def test_only_objections_in_force_are_open_items(self):
        self.assertEqual([i['id'] for i in pr_review.fetch(GitHub(), 7)[1]], ['R_a', 'R_b', 'T_1'])

    def test_approval_clears_everyones_objections_then_arms(self):
        gh = GitHub()
        state, text, _ = self.post(gh, self.verdict(gh))
        self.assertEqual((state, text), ('approved', 'Approved and auto-merge armed.'))
        self.assertEqual(gh.names(), ['addPullRequestReview', 'dismissPullRequestReview', 'dismissPullRequestReview',
                                      'resolveReviewThread', 'enablePullRequestAutoMerge'])
        self.assertEqual((gh.calls[0][1]['e'], gh.calls[0][1]['c'], gh.calls[-1][1]['h']), ('APPROVE', SHA, SHA))
        self.assertEqual(self.claims, 1)

    def test_someone_elses_change_request_stands_unless_chosen(self):
        for off in ({'dismiss': False}, {}):
            gh = GitHub()
            grant = {**{k: v for k, v in GRANT.items() if k != 'dismiss'}, **off}
            state, text, _ = self.post(gh, self.verdict(gh), grant=grant)
            self.assertEqual((state, gh.names()), ('commented', ['addPullRequestReview']))
            self.assertEqual(gh.calls[0][1]['e'], 'COMMENT')
            for words in (text, gh.calls[0][1]['b']):
                self.assertIn('the change request of NF0T still stands', words)
            # It still requests changes, and it needs no choice where only its own request or threads are open.
            gh = GitHub()
            self.assertEqual(self.post(gh, self.verdict(gh, blockers=['crash']), grant=grant)[0], 'changes_requested')
            for reviews in ({'R_own': 'AetherClaude'}, {}):
                gh = GitHub()
                gh.reviews, gh.latest = dict(reviews), {w: 'CHANGES_REQUESTED' for w in reviews.values()}
                self.assertEqual(self.post(gh, self.verdict(gh), grant=grant)[0], 'approved')
                self.assertEqual(gh.names(), ['addPullRequestReview', *['dismissPullRequestReview'] * len(reviews),
                                              'resolveReviewThread', 'enablePullRequestAutoMerge'])

    def test_auto_merge_can_be_left_off(self):
        for fail in ({}, {'enablePullRequestAutoMerge': 'Pull request is in clean status'},
                     {'enablePullRequestAutoMerge': 'Pull request is in unstable status'}):
            gh = GitHub()
            gh.fail.update(fail)
            self.assertEqual(self.post(gh, self.verdict(gh), grant={**GRANT, 'merge': False})[0], 'approved')
            self.assertEqual(gh.names(), ['addPullRequestReview', 'dismissPullRequestReview', 'dismissPullRequestReview',
                                          'resolveReviewThread'])

    def test_anything_open_requests_changes_and_dismisses_nothing(self):
        for kw in ({'resolved': False}, {'blockers': ['crash']}):
            gh = GitHub()
            self.assertEqual(self.post(gh, self.verdict(gh, **kw))[0], 'changes_requested')
            self.assertEqual(gh.names(), ['addPullRequestReview'])
            self.assertEqual(gh.calls[0][1]['e'], 'REQUEST_CHANGES')

    def test_nothing_is_posted_when_the_approval_does_not_fit(self):
        def late(gh):
            gh.reviews['R_new'], gh.latest['K5PTB'] = 'K5PTB', 'CHANGES_REQUESTED'
        cases = [
            (dict(headRefOid='b' * 40), {}, None), (dict(state='MERGED'), {}, None), (dict(isDraft=True), {}, None),
            (dict(baseRefName='x'), {}, None), (dict(author={'login': 'aethersdr-agent'}), {}, None),
            ({}, {'id': 'g0'}, None), ({}, {'sha': 'b' * 40}, None), ({}, {'pr': 8}, None), ({}, {}, late),
            ({}, {'body': 'ghp_' + 'a' * 36}, None),
        ]
        for pr, change, before in cases:
            with self.subTest(pr=pr, change=change, late=bool(before)):
                gh = GitHub(**pr)
                verdict = self.verdict(gh, **change)
                if before:
                    before(gh)
                with self.assertRaises(pr_review.Stop):
                    self.post(gh, verdict)
                self.assertEqual((gh.calls, self.claims), ([], 0))
        gh = GitHub()
        with self.assertRaises(pr_review.Stop):
            self.post(gh, self.verdict(gh), now=1000 + pr_review.GRANT_SECONDS + 1)
        gh.viewer = 'someone'
        with self.assertRaises(pr_review.Stop):
            self.post(gh, self.verdict(gh))
        self.assertEqual(gh.calls, [])

    def test_a_failure_after_the_approval_never_arms(self):
        gh = GitHub()
        gh.fail['dismissPullRequestReview'] = 'not allowed'
        self.assertEqual(self.post(gh, self.verdict(gh))[0], 'incomplete')
        self.assertNotIn('enablePullRequestAutoMerge', gh.names())

    def test_a_pr_with_nothing_to_wait_for_is_merged_at_that_commit(self):
        for status, words in (('clean', 'nothing was left'), ('unstable', 'not every optional one')):
            gh = GitHub()
            gh.fail['enablePullRequestAutoMerge'] = f'Pull request Pull request is in {status} status'
            state, text, _ = self.post(gh, self.verdict(gh))
            self.assertEqual(state, 'approved')
            self.assertIn(words, text)
            self.assertEqual(gh.calls[-1], ('mergePullRequest', {'p': 'PR', 'h': SHA}))
        gh = GitHub()
        gh.fail['enablePullRequestAutoMerge'] = 'something else'
        self.assertEqual(self.post(gh, self.verdict(gh))[0], 'incomplete')
        self.assertNotIn('mergePullRequest', gh.names())

    def test_the_whole_posting_service_with_a_fix(self):
        for cross, stored, want in ((True, True, 'fork'), (False, True, 't'), (True, False, None)):
            with tempfile.TemporaryDirectory() as tmp:
                tmp, tokens = Path(tmp), []
                gh = GitHub()
                gh.source = {'isCrossRepository': cross}
                (tmp / 'grant').write_text(json.dumps({**GRANT, 'fix': True, 'at': time.time()}))
                (tmp / 'token').write_text('t\n')
                (tmp / 'fork-token').write_text('fork' if stored else 'none')
                (tmp / 'v.json').write_text(json.dumps(self.verdict(gh, fix=self.FIX)))

                def graphql(token):
                    def call(query, **v):
                        if 'createCommitOnBranch' in query:
                            tokens.append(token)
                        return gh(query, **v)
                    return call
                with mock.patch.dict('os.environ', CREDENTIALS_DIRECTORY=str(tmp), STATE_DIRECTORY=str(tmp)), \
                     mock.patch.object(pr_review, 'graphql', graphql), mock.patch('builtins.print'):
                    pr_review.post_main('7', tmp / 'v.json')
                result = json.loads((tmp / '7.json').read_text())
                steps = [json.loads(x) for x in (tmp / 'audit.jsonl').read_text().splitlines()]
                self.assertEqual((result['state'], result['sha'], result['head']), ('approved', SHA, NEW if want else SHA), result)
                self.assertEqual((tokens, [x['commit'] for x in steps if x.get('step') == 'createCommitOnBranch']),
                                 ([want], [NEW]) if want else ([], []))
                self.assertEqual([x.get('step', x['action']) for x in steps], ['verdict', *gh.names(), 'result'])

    def test_an_approval_is_used_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            gh = GitHub()
            (tmp / 'grant').write_text(json.dumps({**GRANT, 'at': time.time()}))
            (tmp / 'token').write_text('t\n')
            trace = '0' * 36
            (tmp / 'v.json').write_text(json.dumps(self.verdict(gh, trace_id=trace)))
            with mock.patch.dict('os.environ', CREDENTIALS_DIRECTORY=str(tmp), STATE_DIRECTORY=str(tmp)), \
                 mock.patch.object(pr_review, 'graphql', lambda t: gh), mock.patch('builtins.print'):
                pr_review.post_main('7', tmp / 'v.json')
                self.assertEqual(json.loads((tmp / '7.json').read_text())['state'], 'approved')
                calls = len(gh.calls)
                steps = [json.loads(x) for x in (tmp / 'audit.jsonl').read_text().splitlines()]
                self.assertEqual([x.get('step', x['action']) for x in steps], ['verdict', *gh.names(), 'result'])
                self.assertEqual({(x['trace_id'], x['pr'], x['id']) for x in steps}, {(trace, 7, 'g1')})
                self.assertEqual((steps[1]['event'], steps[2]['by']), ('APPROVE', 'NF0T'))
                with self.assertRaises(SystemExit):
                    pr_review.post_main('7', tmp / 'v.json')
                self.assertEqual(len(gh.calls), calls)


class Verdict(unittest.TestCase):
    def test_complete_verdicts(self):
        body, blockers, items, nits = pr_review.parse('--- ATTEMPT 1 of 3\n' + message('request_changes', ['x'])
                                                + '--- ATTEMPT 2 of 3\n' + message(items=[('R1', True)]), 1)
        self.assertIn('x();', body)
        self.assertEqual((blockers, items, nits), ([], {1: (True, 'a.cpp:1 does it')}, []))
        self.assertEqual(pr_review.parse(message('request_changes', items=[('R1', False)]), 1)[2][1][0], False)

    def test_malformed_nits_do_not_cost_the_review(self):
        for given, want in (('["a  b"]', ['a b']), ('[{"x": 1}, "c", null, " "]', ['c']), ('"x"', []), ('null', []), ('{}', [])):
            text = message().replace('"items": []', '"items": [], "nits": ' + given)
            self.assertEqual(pr_review.parse(text, 0)[3], want)

    def test_incomplete_or_contradictory_verdicts_stop(self):
        for text, count in ((message(), 1), (message(items=[('R1', True)]), 0), (message(items=[('R1', False)]), 1),
                            (message(blockers=['x']), 0), (message('request_changes'), 0), (message('comment'), 0),
                            (message(items=[('R1', True), ('R1', True)]), 1), (message(items=[('R1', 'yes')]), 1),
                            ('looks good, approve', 0), ('<review-body>x</review-body>', 0), ('', 0),
                            (message().replace('</review-body>', ''), 0)):
            with self.subTest(text=text), self.assertRaises(pr_review.Stop):
                pr_review.parse(text, count)

    def test_it_starts_the_way_the_posting_service_starts_it(self):
        done = subprocess.run([sys.executable, '-I', str(ROOT / 'bin/post_review.py')], capture_output=True, text=True)
        self.assertNotIn('Error', done.stderr)

    def test_submit_keeps_secrets_in(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict('os.environ', HOME=tmp):
            tmp = Path(tmp)
            (tmp / 'items').write_text('[]')
            (tmp / 'log').write_text(message().replace('Looked', 'Looked hunter2secret'))
            args = ({'id': 'g1', 'pr': 7, 'sha': SHA}, tmp / 'log', tmp / 'items', tmp / 'out', 's')
            with mock.patch.object(pr_review.subprocess, 'run', side_effect=OSError):
                for check in ({'return_value': True}, {'side_effect': OSError}):
                    with mock.patch('github_control.contains_secret', **check), \
                            self.assertRaises(pr_review.Stop):
                        pr_review.submit(*args)
                    self.assertFalse((tmp / 'out').exists())
                with mock.patch('github_control.contains_secret', return_value=False):
                    pr_review.submit(*args)
            self.assertEqual(json.loads((tmp / 'out').read_text())['id'], 'g1')


class Fixing(unittest.TestCase):
    """fix_nits from run-agent.sh in a real repository, with stand-ins for Claude, the build and the checks."""
    SCRIPT = (ROOT / 'bin/run-agent.sh').read_text()

    def run_it(self, edit, note=('N1', True), build=0, valid=0, grant=None, **verdict):
        fn = self.SCRIPT[self.SCRIPT.index('\nfix_nits() {'):self.SCRIPT.index('\nspecial_review() {')]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name in ('repo/src', 'wt', 'logs', 'bin'):
                (tmp / name).mkdir(parents=True)
            git = ['git', '-C', str(tmp / 'repo'), '-c', 'user.name=a', '-c', 'user.email=a@b']
            def commit(**files):
                for name, text in files.items():
                    (tmp / 'repo/src' / f'{name}.cpp').write_text(text)
                subprocess.run([*git, 'add', '-A'], check=True)
                subprocess.run([*git, 'commit', '-qm', 'x'], check=True)
                return subprocess.run([*git, 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(tmp / 'repo')], check=True)
            commit(a='one\n', b='one\n')
            subprocess.run([*git, 'checkout', '-qb', 'pr'], check=True)
            sha = commit(a='two\n')
            for name in ('post_review.py', 'github_control.py'):
                (tmp / 'bin' / name).symlink_to(ROOT / 'bin' / name)
            (tmp / 'bin/validate-diff.sh').write_text(f'#!/bin/sh\necho "$DIFF_BASE" > "$OUT/base"\nexit {valid}\n')
            (tmp / 'bin/validate-diff.sh').chmod(0o755)
            (tmp / 'python').write_text(f'''#!/bin/sh
case "$1" in */build_check.py) git -C "$4" show --format=%P --name-only HEAD > "$OUT/built"; exit {build};; esac
exec {sys.executable} -c 'import sys; sys.path.insert(0, sys.argv[1]); import github_control, runpy
github_control.contains_secret = lambda text: False
sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$OUT/bin" "$@"
''')
            (tmp / 'python').chmod(0o755)
            (tmp / 'grant').write_text(json.dumps(grant or {**GRANT, 'fix': True}))
            (tmp / 'verdict').write_text(json.dumps({'blockers': [], 'items': [], 'nits': ['typo'], **verdict}))
            said = json.dumps([{'id': note[0], 'fixed': note[1], 'note': 'Done.'}])
            script = '''set -euo pipefail
log() { :; }; record_action() { echo "$*" >> "$OUT/actions"; }; load_skill() { echo; }; sanitize_input() { echo "$1"; }
render_skill() { echo "$5" > "$OUT/nits"; }
checkout_pr() { git -C "$WORKSPACE" worktree add -q --detach "$2" pr; }
run_claude() { ''' + edit + '''
printf '```nit-fixes\\n%s\\n```\\n' "$SAID" > "$2"; }
''' + fn + '\nfix_nits 7 "$OUT/grant" "$OUT/verdict"\n[ -z "${REVIEW_DENY:-}" ] && [ "$PWD" = / ]\n'
            done = subprocess.run(['bash', '-c', script], cwd='/', capture_output=True, text=True, timeout=30, env={
                'PATH': '/usr/bin:/bin', 'HOME': str(tmp), 'OUT': str(tmp), 'AC_BIN': str(tmp / 'bin'), 'TOOL_PYTHON': str(tmp / 'python'),
                'AC_WORKTREES': str(tmp / 'wt'), 'WORKSPACE': str(tmp / 'repo'), 'LOGDIR': str(tmp / 'logs'), 'SPECIAL_SHA': sha,
                'BOT_GIT_NAME': 'bot', 'BOT_GIT_EMAIL': 'b@c', 'SAID': said, 'TMPDIR': str(tmp)})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(list((tmp / 'wt').iterdir()), [])
            read = lambda name: (tmp / name).read_text() if (tmp / name).exists() else None
            self.assertIn(read('base'), (None, sha + '\n'))
            built = read('built')
            if built:
                self.assertEqual(built.split(), [sha, 'src/a.cpp'])   # one commit on the reviewed head
            self.assertEqual((tmp / 'verdict').stat().st_mode & 0o444, 0o444)   # the posting service reads it
            return json.loads(read('verdict')).get('fix'), built

    def test_edits_become_part_of_the_verdict(self):
        commits = 'echo three > src/a.cpp; git -c user.name=c -c user.email=c@d commit -qam c'
        for edit in ('echo three > src/a.cpp', commits):
            fix, built = self.run_it(edit)
            self.assertEqual(fix, {'files': [{'path': 'src/a.cpp', 'content': base64.b64encode(b'three\n').decode()}],
                                   'nits': [{'nit': 'typo', 'fixed': True, 'note': 'Done.'}]})
            self.assertTrue(built)

    def test_leaving_every_nit_needs_no_build(self):
        fix, built = self.run_it(':', ('N1', False))
        self.assertEqual((fix['files'], fix['nits'][0]['fixed'], built), ([], False, None))

    def test_anything_else_leaves_the_pr_as_it_is(self):
        good = 'echo three > src/a.cpp'
        cases = [('echo x > src/b.cpp', {}), ('echo x > src/new.cpp', {}), ('rm src/a.cpp', {}), ('chmod +x src/a.cpp', {}),
                 ('ln -sf /etc/passwd src/a.cpp', {}), ('seq 300 > src/a.cpp', {}), (':', {}), ('return 1', {}),
                 (good, {'note': ('N2', True)}), (good, {'note': ('N1', False)}), (good, {'build': 1}), (good, {'build': 2}),
                 (good, {'valid': 1})]
        for edit, change in cases:
            with self.subTest(edit=edit, change=change):
                fix, _ = self.run_it(edit, **change)
                self.assertEqual(list(fix), ['failed'])
                self.assertTrue(fix['failed'].endswith('.'), fix)

    def test_no_fix_run_unless_chosen_and_approved(self):
        standing = [{'kind': 'review', 'by': 'NF0T', 'resolved': True}]
        for change in ({'grant': GRANT}, {'blockers': ['x']}, {'nits': []}, {'items': [{**standing[0], 'resolved': False}]},
                       {'items': standing, 'grant': {**GRANT, 'fix': True, 'dismiss': False}}):
            self.assertEqual(self.run_it('exit 9', **change), (None, None), change)


class NewTests(unittest.TestCase):
    def test_nits_never_ask_for_or_add_a_test(self):
        skill = lambda name: ' '.join((ROOT / 'skills' / f'{name}.md').read_text().split())
        self.assertIn('Leave out missing tests', skill('special-review'))
        self.assertNotIn('untested branch', skill('special-review'))
        self.assertIn('Never add one here', skill('fix-nits'))
        self.assertIn('Missing coverage alone is never a blocker or a nit', skill('review-pr'))
        for name in ('review-pr', 'implement-fix'):
            self.assertIn('breaks something for the user', skill(name))


class Run(unittest.TestCase):
    SCRIPT = (ROOT / 'bin/run-agent.sh').read_text()

    def test_the_run_uses_the_choice_and_posts_nothing(self):
        start = self.SCRIPT.index('special_review_result() {')
        fn = self.SCRIPT[start:self.SCRIPT.index('\n}\n', self.SCRIPT.index('\nspecial_review() {')) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('reviews', 'asked', 'logs', 'private'):
                Path(tmp, name).mkdir()
            # Only the dispatcher's file counts.
            Path(tmp, 'reviews/7.json').write_text(json.dumps({**GRANT, 'model': 'other', 'id': 'other'}))
            Path(tmp, 'asked/7.json').write_text(json.dumps({**GRANT, 'model': 'claude-fable-5-2'}))
            python = Path(tmp, 'python')
            python.write_text('#!/bin/sh\n[ "$1" = -c ] && { echo "REQUEST $4" >> "$OUT"; exit 0; }\necho "$2" >> "$OUT"\n[ "$2" != submit ] || { echo "$3 $(cat "$4")" >> "$OUT"; }\n')
            python.chmod(0o755)
            Path(tmp, '7.json').write_text('{"id": "g1", "state": "approved", "message": "Done."}')
            script = '''set -euo pipefail
record_action() { echo "ACTION $*" >> "$OUT"; }
LOCK_KEY=review-7 REPO=o/r AC_BIN=/b LOGDIR=$AC_STATE/logs REVIEW_REQUESTS=$AC_STATE/asked LAST_CLAUDE_SESSION_ID=s
log() { :; }; otel_step() { shift; "$@"; }; pr_build_report() { echo ok; }; get_app_token() { echo t; }
github_api() { echo '{"title":"T","user":{"login":"u"}}'; }
review_single_pr() { echo "$REVIEW_MODEL $REVIEW_EFFORT $SPECIAL_SHA $CLAUDE_MAX_IDLE $REVIEW_DENY" >> "$OUT"
    SPECIAL_LOG=$AC_STATE/private/r.log; echo genuine > "$SPECIAL_LOG"; echo swapped > "$LOGDIR/r.log"; }
''' + fn + 'fix_nits() { echo "FIX $*" >> "$OUT"; }\nspecial_review t\n[ -z "${REVIEW_MODEL:-}${REVIEW_DENY:-}" ]\n'
            out = Path(tmp, 'out')
            subprocess.run(['bash', '-c', script], check=True, timeout=20,
                           env={'PATH': '/usr/bin:/bin', 'AC_STATE': tmp, 'REVIEW_RESULTS': tmp, 'OUT': str(out), 'TOOL_PYTHON': str(python)})
            lines = out.read_text().splitlines()
            self.assertEqual(Path(tmp, 'logs/r.log').read_text(), 'genuine\n')   # the copy to read later
            self.assertEqual(lines.pop(3), f'{tmp}/asked/7.json genuine')
            self.assertEqual(lines.pop(3), f'FIX 7 {tmp}/asked/7.json {tmp}/reviews/7.verdict.json')   # before the hand-over
        self.assertEqual([lines[0], *lines[2:]], ['items', 'submit', 'REQUEST post-review-7',
                                                       'ACTION 7 special_review approved success Done.'])
        self.assertTrue(lines[1].startswith(f'claude-fable-5-2 high {SHA} 1800 '))
        self.assertIn('mcp__aetherclaude-github__create_pr_review', lines[1])

    def test_a_special_reviews_output_stays_private(self):
        start = self.SCRIPT.index('    local review_log=')
        block = self.SCRIPT[start:self.SCRIPT.index('\n    fi\n', start) + 8]
        script = 'set -eu; LOGDIR=/logs pr_number=7 SPECIAL_LOG=; f() {\n' + block + 'echo "$review_log" "$SPECIAL_LOG"; }; f'
        with tempfile.TemporaryDirectory() as tmp:
            for special, where in (('', '/logs/'), ('1', tmp + '/')):
                out = subprocess.run(['bash', '-c', script], env={'PATH': '/usr/bin:/bin', 'TMPDIR': tmp, 'SPECIAL_REVIEW': special},
                                     capture_output=True, text=True, check=True).stdout.split(' ')
                self.assertTrue(out[0].startswith(where + ('' if special else 'pr-review-7-')), out)
                self.assertEqual(out[1].strip(), out[0] if special else '')
        self.assertIn('--log "$LOGDIR/$base"', self.SCRIPT)   # the trace names the copy
        self.assertIn('PrivateTmp=yes', (ROOT / 'config/systemd/ac-run@.service').read_text())
        self.assertLess(start, self.SCRIPT.index('run_claude "$prompt" "$review_log"'))

    def test_a_mention_review_gets_the_build_report(self):
        start = self.SCRIPT.index('            mention_sha=')
        block = self.SCRIPT[start:self.SCRIPT.index('            log "--- PR Review (via @mention) complete', start)]
        script = '''set -euo pipefail
REPO=o/r MENTION_NUMBER=7 APP_TOKEN=old mention_title=T mention_author=u audit_forced_by=
log() { echo "LOG $*"; }; otel_step() { shift; "$@"; }; get_app_token() { echo new; }
pr_build_report() { echo "report on $2"; }
review_single_pr() { echo "$1 $4 [$PR_BUILD_REPORT]"; }
'''
        for api, want in (('echo \'{"head":{"sha":"abc"}}\'', '7 new [report on abc]\n'), ('return 1', '7 old []\n')):
            out = subprocess.run(['bash', '-c', script + 'github_api() { ' + api + '; }\n' + block],
                                 capture_output=True, text=True, timeout=20)
            self.assertEqual((out.returncode, out.stdout), (0, want), out.stderr)

    def test_automated_reviews_only_comment(self):
        server = (ROOT / 'bin/github-mcp-server.js').read_text()
        events = re.findall(r'\bevent:\s*([^,}]+)', server)
        self.assertEqual((set(events), len(events)), ({"'COMMENT'"}, 3))
        names = [p.name for p in (ROOT / 'bin').iterdir() if p.is_file()
                 and re.search(r"'APPROVE'|\"APPROVE\"|addPullRequestReview\(|pr review", p.read_text(errors='replace'))]
        self.assertEqual(names, ['post_review.py'])

    def test_each_kind_of_review_gets_its_own_ending(self):
        review = (ROOT / 'skills/review-pr.md').read_text()
        self.assertEqual((review.count('${REVIEW_POSTING}'), review.count('${REVIEW_GOAL}')), (1, 1))
        self.assertIn("'${REVIEW_POSTING}'", (ROOT / 'bin/run-eval.sh').read_text())
        self.assertNotIn('COMMENT', review.replace('COPILOT_COMMENTS', ''))
        self.assertIn('never APPROVE or REQUEST_CHANGES', (ROOT / 'skills/post-review.md').read_text())
        self.assertIn('${OPEN_ITEMS}', (ROOT / 'skills/special-review.md').read_text())


class Console(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dash = load('tetragon-dashboard')

    def test_state_of_the_last_review(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.dash, 'AC_STATE', tmp), \
             mock.patch.object(self.dash, 'REVIEW_RESULTS', tmp + '/results'), \
             mock.patch.object(self.dash, '_orchestrator_alive', return_value=False) as alive:
            def state(now=5000):
                return self.dash.special_review_state(7, now)['state']
            Path(tmp, 'reviews').mkdir(), Path(tmp, 'results').mkdir(), Path(tmp, 'review-requests').mkdir()
            self.assertIsNone(self.dash.special_review_state(7))
            Path(tmp, 'review-requests/7.json').write_text(json.dumps(GRANT))
            self.assertEqual((state(1010), state()), ('running', 'failed'))
            alive.return_value = True
            self.assertEqual(state(), 'running')
            Path(tmp, 'reviews/7.failed.json').write_text('{"id": "g1", "message": "m"}')
            self.assertEqual(state(), 'failed')
            result = {'id': 'old', 'state': 'approved', 'message': 'm', 'url': 'u'}
            Path(tmp, 'results/7.json').write_text(json.dumps(result))
            self.assertEqual(state(), 'failed')
            Path(tmp, 'results/7.json').write_text(json.dumps({**result, 'id': 'g1'}))
            self.assertEqual(state(), 'approved')

    def test_audit_logs_reach_the_dashboard(self):
        dash, sent = self.dash, []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dash, 'AC_STATE', tmp), \
             mock.patch.object(dash, 'append_event', sent.append), mock.patch.object(dash, '_log_exc'):
            log = Path(tmp, 'log')
            Path(tmp, 'review-requests').mkdir()
            Path(tmp, 'review-requests/7.json').write_text('{"id": "g1", "trace_id": "T"}')
            review = {'at': 1, 'action': 'review', 'key': 'abc', 'id': 'g1', 'pr': 7, 'sha': SHA}
            lines = [review, {'at': 2, 'action': 'sign-in', 'key': 'abc'}]
            log.write_text(''.join(json.dumps(x) + '\n' for x in lines) + 'broken\n{"at": 3')
            offset = dash.read_audit('passkey', log, 0)
            self.assertEqual([(e['type'], e['trace_id']) for e in sent], [('PASSKEY', 'T')])
            self.assertEqual(log.read_bytes()[offset:], b'{"at": 3')
            self.assertEqual(dash.read_audit('passkey', log, offset), offset)
            step = {'at': 4, 'action': 'github', 'step': 'dismissPullRequestReview', 'by': 'NF0T', 'id': 'g1', 'pr': 7,
                    'sha': SHA, 'trace_id': 'T', 'error': 'no'}
            Path(tmp, 'post').write_text(json.dumps(step) + '\n')
            dash.read_audit('review-post', Path(tmp, 'post'), 0)
            event = sent[-1]
            self.assertIn('dismiss change request by NF0T ERROR: no', event['args'])
            self.assertEqual(dash._classify_agent_walk_stage(event['type'], event['source'], event['args'], event['binary']), 9)
            log.write_text(''.join(json.dumps(x) + '\n' for x in lines))
            with mock.patch.object(dash, 'AUDIT_LOGS', {'passkey': log, 'review-post': Path(tmp, 'post'), 'x': '/none'}):
                shown = dash.admin_audit()['audit']
            self.assertEqual([(e['at'], e['trace_id']) for e in shown], [(4, 'T'), (2, None), (1, 'T')])
            self.assertIn('signed in', shown[1]['text'])

    def test_everything_needs_a_signed_in_session(self):
        import http.client
        import threading
        dash = self.dash
        handler = next(c for c in vars(dash).values() if isinstance(c, type) and 'do_POST' in vars(c))
        server = dash._DashboardServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        requests, result = [], [403]

        def passkey(path, body):
            requests.append(path)
            return result[0], {'message': ''}

        approved = {'k1'}

        def send(request):
            if not approved:
                raise OSError('no answer')
            return 'active' if request in {f'passkey-active {k}' for k in approved} else 'removed'

        def call(method, path, cookie=''):
            c = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            c.request(method, path, '{"id": "k1"}' if method == 'POST' else None,
                      {'Content-Type': 'application/json', 'Cookie': cookie})
            r = c.getresponse()
            return r.status, r.read().decode(), r.headers.get('Set-Cookie')

        with mock.patch.object(dash, 'passkey_request', passkey), mock.patch.object(dash, 'admin_prs', lambda: {'prs': []}), \
             mock.patch('ac_request.send', send), mock.patch.object(dash, '_log_exc'):
            for cookie in ('', '__Host-ac_admin=', '__Host-ac_admin=' + 'a' * 43):
                self.assertEqual(call('GET', '/api/admin/prs', cookie)[0], 401)
                self.assertEqual(call('GET', '/api/admin/audit', cookie)[0], 401)
                self.assertNotIn('id="rows"', call('GET', '/admin', cookie)[1])
                for path in ('/api/review-challenge', '/api/special-review'):
                    self.assertEqual(call('POST', path, cookie)[0], 401)
            self.assertEqual(requests, [])
            self.assertIsNone(call('POST', '/api/admin-login')[2])
            result[0] = 200
            self.assertIsNone(call('POST', '/api/admin-challenge')[2])
            _, _, cookie = call('POST', '/api/admin-login')
            for flag in ('Secure', 'HttpOnly', 'SameSite=Strict'):
                self.assertIn(flag, cookie)
            cookie = 'x=1; ' + cookie.split(';')[0]
            self.assertEqual(call('GET', '/api/admin/prs', cookie)[0], 200)
            self.assertIn('id="rows"', call('GET', '/admin', cookie)[1])
            self.assertEqual(call('POST', '/api/review-challenge', cookie)[0], 200)
            self.assertFalse(dash.admin_signed_in(cookie, time.time() + dash.ADMIN_SESSION_SECONDS + 1))
            for now in ({'k2'}, set()):   # removed on the host, or the host doesn't answer
                approved.clear()
                approved.update(now)
                self.assertEqual(call('GET', '/api/admin/prs', cookie)[0], 401)
                self.assertEqual(call('POST', '/api/review-challenge', cookie)[0], 401)
            approved.add('k1')
            self.assertEqual(call('GET', '/api/admin/prs', cookie)[0], 200)
            call('POST', '/api/admin-logout', cookie)
            self.assertEqual(call('GET', '/api/admin/prs', cookie)[0], 401)

    def test_outside_text_is_only_set_as_text(self):
        page = (ROOT / 'bin/admin.html').read_text()
        self.assertIsNone(re.search(r'innerHTML|outerHTML|insertAdjacentHTML|document\.write', page))

    def test_stage_of_a_pr(self):
        clean = {'objections': [], 'draft': False, 'decision': 'REVIEW_REQUIRED', 'checks': 'SUCCESS', 'conflicts': False, 'threads': 0}
        for change, want in (({}, 'ready'), ({'checks': 'PENDING'}, 'review'), ({'checks': 'NONE'}, 'review'),
                             ({'conflicts': True}, 'review'), ({'threads': 1}, 'review'), ({'draft': True}, 'draft'),
                             ({'decision': 'APPROVED'}, 'approved'), ({'objections': ['x'], 'draft': True}, 'changes'),
                             ({'objections': ['x'], 'decision': 'APPROVED'}, 'changes')):
            self.assertEqual(self.dash.pr_stage({**clean, **change}), want, change)

    def test_intent_comes_from_the_description(self):
        intent = self.dash.pr_intent
        self.assertEqual(intent('Closes #1\r\n\r\n## Root Cause\r\n\r\nA `trx:<n>;` [read](https://x/) was **late**.\n\n## Test\n\nx'),
                         'A trx:<n>; read was late.')
        self.assertEqual(intent('> quoted\n\n<!-- template -->\nFirst words.\n\n```\ncode\n```\n'), 'First words.')
        self.assertEqual(intent('## Tests\n\nOnly this.'), 'Only this.')
        self.assertEqual((intent(None), intent('')), ('', ''))
        self.assertLessEqual(len(intent('word ' * 500)), 501)

    def test_what_the_console_gets_for_a_pr(self):
        def review(login, state, oid, at='2026-01-01T00:00:00Z'):
            return {'state': state, 'submittedAt': at, 'url': 'u', 'author': login and {'login': login}, 'commit': oid and {'oid': oid}}
        node = {'number': 7, 'title': 't', 'url': 'u', 'isDraft': False, 'headRefOid': SHA, 'createdAt': 'c', 'updatedAt': 'u',
                'body': None, 'isCrossRepository': True, 'maintainerCanModify': False, 'headRefName': 'b',
                'headRepository': {'nameWithOwner': 'x/y'}, 'additions': 1, 'deletions': 2, 'changedFiles': 3, 'mergeable': 'UNKNOWN', 'reviewDecision': None,
                'author': None, 'autoMergeRequest': None, 'labels': {'nodes': []},
                'commits': {'totalCount': 4, 'nodes': [{'commit': {'statusCheckRollup': {'state': 'FAILURE', 'contexts': {
                    'checkRunCountsByState': [{'state': 'SUCCESS', 'count': 5}, {'state': 'TIMED_OUT', 'count': 1},
                                              {'state': 'SKIPPED', 'count': 9}, {'state': 'QUEUED', 'count': 2}],
                    'statusContextCountsByState': [{'state': 'SUCCESS', 'count': 1}]}}}}]},
                'latestOpinionatedReviews': {'nodes': [review('a', 'CHANGES_REQUESTED', None), review('b', 'APPROVED', SHA)]},
                'reviewThreads': {'nodes': [{'isResolved': False}]},
                'reviews': {'nodes': [review('a', 'CHANGES_REQUESTED', 'old'), review(None, 'COMMENTED', SHA)]},
                'timelineItems': {'nodes': [
                    {'__typename': 'PullRequestCommit', 'commit': {'committedDate': '2026-01-01', 'messageHeadline': 'm', 'url': 'u',
                                                                   'author': {'name': 'N', 'user': None}}},
                    {'__typename': 'ReopenedEvent', 'createdAt': '2026-01-02', 'actor': {'login': 'a'}}]}}
        p = self.dash._admin_pr(node)
        self.assertEqual((p['author'], p['stage'], p['threads'], p['size']), ('ghost', 'changes', 1, [1, 2, 3, 4]))
        self.assertEqual((p['can_push'], p['branch']), (False, 'x/y:b'))
        for change in ({'maintainerCanModify': True}, {'isCrossRepository': False}):
            self.assertTrue(self.dash._admin_pr({**node, **change})['can_push'])
        self.assertFalse(self.dash._admin_pr({**node, 'isCrossRepository': False, 'headRepository': None})['can_push'])
        self.assertEqual(p['check_counts'], {'passed': 6, 'failed': 1, 'running': 2})
        self.assertEqual((p['objections'], p['objection_shas']), (['a'], {'a': None}))
        self.assertEqual((p['approvals'], p['reviewers']['a']), (['b'], {'state': 'CHANGES_REQUESTED', 'sha': 'old'}))
        self.assertEqual((p['last_review']['by'], p['last_review']['sha']), ('a', 'old'))   # not the author's own replies
        self.assertEqual([(e['kind'], e['by']) for e in p['activity']], [('ReopenedEvent', 'a'), ('commit', 'N')])
        node['commits']['nodes'][0]['commit']['statusCheckRollup'] = None
        self.assertEqual(self.dash._admin_pr(node)['checks'], 'NONE')

    def test_the_list_does_not_depend_on_the_standings(self):
        dash = self.dash
        prs = [{'number': 7, 'author': 'a'}, {'number': 8, 'author': 'b'}]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dash, '_admin_fetch_prs', lambda: prs), \
             mock.patch.object(dash, 'AC_STATE', tmp), mock.patch.object(dash, '_log_exc') as logged, \
             mock.patch.dict(dash._admin_cache, at=0.0), mock.patch.dict(dash._admin_authors, at=0.0, people=None, busy=True), \
             mock.patch.object(dash, 'AUDIT_LOGS', {'review-post': tmp + '/audit'}), mock.patch.object(dash, 'SUMMARY_FILE', tmp + '/none'):
            Path(tmp, 'audit').write_text('broken\n' + ''.join(json.dumps(
                {'at': at, 'action': action, 'id': f'g{at}', 'pr': 7, 'sha': SHA, 'state': 'approved'}) + '\n'
                for at, action in ((1, 'result'), (2, 'verdict'), (3, 'result'))))
            reply = dash.admin_prs()
            self.assertIsNone(reply['authors'])   # still loading
            self.assertEqual([[r['id'] for r in p['past_reviews']] for p in reply['prs']], [['g3', 'g1'], []])
            with mock.patch.object(dash, 'leaderboard_data', side_effect=OSError):
                dash._load_authors()
            self.assertEqual((dash.admin_prs()['authors'], logged.call_count), ({}, 1))
            data = {'bios': {'a': {'name': 'A', 'counts': {}}, 'gone': {}},
                    'all_time': [{'login': 'a', 'core': True, 'role': 'contributor', 'total': 5, 'events': list(range(30))}]}
            with mock.patch.object(dash, 'leaderboard_data', lambda: data):
                dash._load_authors()
            people = dash.admin_prs()['authors']
            self.assertEqual((list(people), people['a']['points'], len(people['a']['events'])), (['a'], 5, 10))

    NODE = {'number': 7, 'title': 'T', 'body': 'B <!-- hidden -->', 'author': {'login': 'me'}, 'files': {'nodes': [{'path': 'a.cpp'}]},
            'reviews': {'nodes': [{'state': 'CHANGES_REQUESTED', 'body': 'one', 'author': {'login': 'a'}, 'commit': None},
                                  {'state': 'COMMENTED', 'body': '', 'author': {'login': 'silent'}, 'commit': None},
                                  {'state': 'COMMENTED', 'body': 'mine', 'author': {'login': 'me'}, 'commit': None}]},
            'reviewThreads': {'nodes': [{'path': 'b.cpp', 'comments': {'nodes': [{'body': 'two', 'author': {'login': 'a'}}]}},
                                        {'path': 'c.cpp', 'comments': {'nodes': [{'body': 'three', 'author': {'login': 'b'}}]}}]}}

    def test_each_reviewer_is_summarized_alone(self):
        jobs = self.dash.summary_jobs(self.NODE)
        self.assertEqual(list(jobs), ['intent', '@a', '@b'])
        self.assertNotIn('hidden', jobs['intent'][2])
        self.assertEqual(jobs['@a'][2], '[CHANGES_REQUESTED]\none\n\n[comment on b.cpp]\ntwo')
        self.assertNotIn('two', jobs['@b'][2])

    def test_summaries_are_made_once_and_only_with_room(self):
        dash, made = self.dash, []
        node = json.loads(json.dumps(self.NODE))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dash, 'SUMMARY_FILE', tmp + '/s.json'), \
             mock.patch.object(dash, '_open_prs', lambda q: [node]), mock.patch.object(dash, '_ollama') as model, \
             mock.patch.object(dash, '_log_exc'), mock.patch.object(dash, 'host_has_room', return_value=False) as room, \
             mock.patch.object(dash, 'summarize', side_effect=lambda job: made.append(job[2]) or f'text {len(made)}') as summarize:
            def stored():
                return dash.pr_summary(dash._json_file(tmp + '/s.json').get('7', {}))
            self.assertFalse(dash.update_summaries())
            self.assertEqual((made, model.call_count), ([], 0))
            room.return_value = True
            self.assertTrue(dash.update_summaries())
            self.assertEqual(stored(), {'intent': 'text 1', 'asked': {'a': 'text 2', 'b': 'text 3'}})
            self.assertEqual(model.call_args[0][1]['keep_alive'], 0)   # unloaded afterwards
            dash.update_summaries()
            self.assertEqual(len(made), 3)
            node['reviewThreads']['nodes'][1]['comments']['nodes'][0]['body'] = 'changed'
            summarize.side_effect = OSError
            dash.update_summaries()   # a failure leaves the others, and no text of an old version
            self.assertEqual(stored(), {'intent': 'text 1', 'asked': {'a': 'text 2'}})
            node['number'] = 8
            dash.update_summaries()
            self.assertEqual(list(dash._json_file(tmp + '/s.json')), ['8'])

    def test_room_for_the_model(self):
        for free, want in ((25, True), (23, False)):
            with mock.patch('builtins.open', mock.mock_open(read_data=f'MemTotal: 1 kB\nMemAvailable:   {free * 1024 * 1024} kB\n')):
                self.assertIs(self.dash.host_has_room(), want)

    def test_what_the_model_returns(self):
        def reply(text, why='stop'):
            with mock.patch.object(self.dash, '_ollama', return_value={'message': {'content': text}, 'done_reason': why}):
                return self.dash.summarize((('s', 'a'), 'pr', 't'))
        self.assertEqual(reply('Asked for\n two things.'), 'Asked for two things.')
        self.assertEqual(reply('Asked for no changes; the reviewer approved it.'), 'Asked for no changes.')
        for bad in (('', 'stop'), ('cut off', 'length')):
            self.assertRaises(ValueError, reply, *bad)

    def test_the_page_offers_what_the_dispatcher_accepts(self):
        page, source = (ROOT / 'bin/admin.html').read_text(), (ROOT / 'bin/dispatch.py').read_text()
        controls = page[page.index('<div id="ctl">'):page.index('<script>')]
        self.assertIn('<input id="merge" type="checkbox">', controls)
        self.assertIn('<input id="dismiss" type="checkbox">', controls)
        self.assertIn('<input id="fix" type="checkbox">', controls)
        self.assertEqual(page.count("$('merge').checked=$('dismiss').checked=$('fix').checked=false;"), 2)
        for state in set(re.findall(r"return '(\w+)', f?'", (ROOT / 'bin/post_review.py').read_text())) | {'commented'}:
            self.assertIn(state + ':[', page)
        for name in ('model', 'effort'):
            self.assertIn(f'<select id="{name}">', controls)
            options = re.findall(r'value="([^"]+)"', re.search(f'<select id="{name}">(.*?)</select>', page)[1])
            listed = re.search(rf'REVIEW_{name.upper()}S = \((.*?)\)', source)[1]
            self.assertEqual(sorted(options), sorted(re.findall(r"'([^']+)'", listed)))


if __name__ == '__main__':
    unittest.main()
