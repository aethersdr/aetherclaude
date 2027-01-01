"""Unit tests for the backup Mac runner controller (bin/mac_ci.py).

Run: python3 tests/test_mac_ci.py

The invariants under test: jobs that wait at GitHub go to the Macs, the longest
waiting first; the Macs take turns in the configured order; only main and open PRs by people with write access
are built, exactly the commit that was checked is built, a Mac never gets more
jobs than it has places, and each job's runner is removed afterwards.
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'bin', 'mac_ci.py')
spec = importlib.util.spec_from_file_location('mac_ci', _SRC)
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

HEAD, MERGE, MAIN = 'a' * 40, 'b' * 40, 'c' * 40
P = f'repos/{mc.REPO}'


def pr_run(**kw):
    return {'id': 5, 'run_attempt': 1, 'updated_at': 'x', 'head_sha': HEAD, 'event': 'pull_request', 'head_branch': 'fix',
            'head_repository': {'full_name': 'ann/AetherSDR', 'owner': {'login': 'ann'}}, **kw}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / 'config').write_text(json.dumps({'runner_group': 3, 'macs': [
            {'name': 'one', 'address': '192.0.2.1', 'slots': 1}, {'name': 'two', 'address': '192.0.2.2', 'slots': 2}]}))
        self.pr = {'number': 7, 'user': {'login': 'ann'}, 'mergeable': True, 'merge_commit_sha': MERGE,
                   'head': {'sha': HEAD, 'repo': {'full_name': 'ann/AetherSDR'}}}
        self.api = {
            f'{P}/git/ref/heads/main': {'object': {'sha': MAIN}},
            f'{P}/pulls?state=open&base=main&per_page=100': [self.pr], f'{P}/pulls/7': self.pr,
            f'{P}/collaborators/ann/permission': {'user': {'type': 'User'}, 'role_name': 'write'},
            f'{P}/git/commits/{MERGE}': {'parents': [{'sha': MAIN}, {'sha': HEAD}]},
            f'{P}/contents/.github/workflows/{mc.WORKFLOW}?ref=main': {'sha': 'w1'},
            f'{P}/contents/.github/workflows/{mc.WORKFLOW}?ref={mc.BRANCH}': {'sha': 'w1'}}
        self.calls, self.lines, self.ready = [], [], {'192.0.2.1': '', '192.0.2.2': ''}
        for name, value in (('CREDS', self.dir), ('STATE', self.dir), ('gh', self.gh), ('active', {}), ('cache', {}), ('away', {}), ('tries', {}), ('back', set()), ('turn', [0]),
                            ('log', lambda *a: self.lines.append(' '.join(map(str, a))))):
            p = mock.patch.object(mc, name, value)
            p.start()
            self.addCleanup(p.stop)

    def gh(self, path, method='GET', body=None):
        self.calls.append((method, path, body))
        if path not in self.api:
            raise RuntimeError(f'{method} {path}: HTTP 404')
        if isinstance(self.api[path], Exception):
            raise self.api[path]
        return self.api[path]


class Trust(Case):
    def test_main_and_team_prs(self):
        self.assertEqual(mc.resolve(pr_run()), (HEAD, MERGE, '#7 by ann'))
        push = pr_run(event='push', head_branch='main', head_sha=MAIN)
        self.assertEqual(mc.resolve(push), (MAIN, MAIN, 'main'))
        for other in ({**push, 'head_sha': HEAD}, {**push, 'head_branch': 'x'}, pr_run(event='schedule'), pr_run(head_repository=None)):
            self.assertIsInstance(mc.resolve(other), str)

    def test_who_is_trusted(self):
        path = f'{P}/collaborators/ann/permission'
        for answer in ({'user': {'type': 'User'}, 'role_name': 'read'}, {'user': {'type': 'Bot'}, 'role_name': 'write'},
                       RuntimeError('GET x: HTTP 404 Not Found')):
            self.api[path] = answer
            self.assertIn('not on the allowed team', mc.resolve(pr_run()))
        # GitHub failing says nothing about the person: ask again later.
        self.api[path] = RuntimeError('GET x: HTTP 502')
        with self.assertRaises(RuntimeError):
            mc.resolve(pr_run())
        for login in mc.EXCLUDE:
            self.assertFalse(mc.trusted(login.upper()))

    def test_only_the_commit_that_was_checked(self):
        self.api[f'{P}/git/commits/{MERGE}'] = {'parents': [{'sha': MAIN}, {'sha': 'd' * 40}]}
        self.assertIn('out of date', mc.resolve(pr_run()))
        self.pr['mergeable'] = None
        self.assertIn('not mergeable', mc.resolve(pr_run()))
        self.assertIsInstance(mc.resolve(pr_run(head_repository={'full_name': 'bob/AetherSDR', 'owner': {'login': 'bob'}})), str)
        self.pr['head']['repo']['full_name'] = 'bob/AetherSDR'
        self.assertIn('belongs to bob', mc.resolve(pr_run(head_repository={'full_name': 'bob/AetherSDR', 'owner': {'login': 'bob'}})))

    def test_only_jobs_that_never_had_a_mac(self):
        job = lambda **k: {'name': 'check-macos', 'runner_id': 0, 'conclusion': 'cancelled', 'steps': [], **k}
        path = f'{P}/actions/runs/5/jobs?filter=all&per_page=100'
        for jobs, want in (([job()], True), ([job(), job(runner_id=9)], False), ([job(conclusion=None)], False),
                           ([job(steps=[1])], False), ([job(name='check-windows')], False)):
            self.api[path] = {'jobs': jobs}
            self.assertEqual(bool(mc.starved(5)), want)


class Rounds(Case):
    def setUp(self):
        super().setUp()
        self.started, self.queued = [], []

        def run(cmd, **kw):
            why = self.ready[cmd[-2].split('@')[1]]
            return mock.Mock(returncode=0, stdout=why or 'ready\n')   # as over Tailscale's SSH server
        for p in (mock.patch.object(mc.subprocess, 'run', run),
                  mock.patch.object(mc, 'candidates', lambda done: [r for r in [pr_run()] if HEAD not in done]),
                  mock.patch.object(mc, 'waiting', lambda done: [r for r in self.queued if r['head_sha'] not in done]),
                  mock.patch.object(mc, 'start', lambda name, job: self.started.append((name, *job)))):
            p.start()
            self.addCleanup(p.stop)

    def test_first_free_mac_and_never_twice(self):
        mc.poll(None)
        mc.poll(None)
        self.assertEqual(self.started, [('one', HEAD, MERGE, '#7 by ann')])

    def queue(self, *waiting):
        """GitHub has a check-macos waiting for each of these commits of main."""
        self.queued = [pr_run(event='push', head_branch='main', head_sha=c * 40, created_at='t') for c in waiting]
        for c in waiting:
            self.api[f'{P}/compare/main...{c * 40}?per_page=1'] = {'status': 'behind'}
        mc.save({HEAD: 'done'})

    def shas(self):
        return [(s[0], s[1][0]) for s in self.started]

    def test_every_waiting_job_goes_to_a_mac_once(self):
        self.queue('d', 'e')
        mc.poll(None)
        mc.poll(None)
        self.assertEqual(self.shas(), [('one', 'd'), ('two', 'e')])

    def test_the_macs_take_turns_in_the_configured_order(self):
        conf = json.loads((self.dir / 'config').read_text())
        order = ['two', 'one', 'two', 'two']
        (self.dir / 'config').write_text(json.dumps({**conf, 'order': order}))
        self.assertEqual([mc.free_mac()[0] for _ in range(6)], order + order[:2])
        self.assertEqual(mc.free_mac('one')[0], 'one')      # by name: not a turn
        self.ready['192.0.2.2'] = 'on battery'
        self.assertEqual([mc.free_mac()[0] for _ in range(2)], ['one', 'one'])
        self.ready['192.0.2.2'] = ''
        self.assertEqual([mc.free_mac()[0] for _ in range(3)], ['two', 'two', 'two'])
        self.ready = dict.fromkeys(self.ready, 'busy')
        self.assertEqual(mc.free_mac(), (None, 'one: busy; two: busy'))

    def test_a_job_that_may_not_be_built_is_passed_over(self):
        self.queue('d', 'e')
        self.api[f'{P}/compare/main...{"d" * 40}?per_page=1'] = {'status': 'diverged'}
        mc.poll(None)
        self.assertEqual(self.shas(), [('one', 'e')])
        self.assertEqual(mc.load()['d' * 40], 'not on main')

    def test_waits_while_no_mac_is_free(self):
        self.queue('d')
        self.ready = dict.fromkeys(self.ready, 'busy')
        mc.poll(None)
        self.assertEqual((self.started, 'd' * 40 in mc.load()), ([], False))

    def test_places(self):
        mc.active['x'] = 'one'
        self.assertEqual(mc.free_mac(), ('two', ''))
        mc.active.update(y='two', z='two')
        self.assertEqual(mc.free_mac(), (None, 'one: busy; two: busy'))
        self.assertEqual(mc.free_mac('three')[0], None)

    def test_no_mac_is_said_once_and_the_job_stays(self):
        with mock.patch.object(mc.subprocess, 'run', lambda *a, **k: mock.Mock(returncode=0, stdout='')):
            self.assertEqual(mc.free_mac('one'), (None, 'one: unreachable'))
        self.ready = dict.fromkeys(self.ready, 'on battery')
        said = mc.poll(None)
        self.assertEqual(mc.poll(said), said)
        self.assertEqual((len(self.lines), self.started, mc.load()), (1, [], {}))

    def test_another_workflow_on_the_branch_starts_nothing(self):
        self.api[f'{P}/contents/.github/workflows/{mc.WORKFLOW}?ref=main'] = {'sha': 'w2'}
        said = mc.poll(None)
        mc.poll(said)
        self.assertEqual((self.started, len(self.lines)), ([], 1))
        self.assertFalse([c for c in self.calls if c[0] != 'GET'])

    def test_by_hand(self):
        self.api[f'{P}/actions/workflows/ci.yml/runs?head_sha={HEAD}'] = {'workflow_runs': [pr_run()]}
        self.api[f'{P}/actions/workflows/ci.yml/runs?head_sha={MAIN}'] = {'workflow_runs': []}
        ask = self.dir / 'run'
        ask.write_text(f'{HEAD} two\n')
        mc.by_hand()
        self.assertEqual(self.started, [('two', HEAD, MERGE, '#7 by ann')])
        self.assertFalse(ask.exists())
        for text in ('', 'main', f'{HEAD} one more', f'{HEAD} three', MAIN):
            ask.write_text(text)
            mc.by_hand()
        self.assertEqual((len(self.started), len(self.lines)), (1, 5))


class Queue(Case):
    def test_only_jobs_still_waiting_oldest_first(self):
        run = lambda i, at, sha: {'id': i, 'created_at': at, 'head_sha': sha}
        runs = {'in_progress': [run(1, '3', 'a'), run(2, '1', 'b'), run(3, '0', 'c'), run(6, '0', 'g')],
                'queued': [run(1, '3', 'a'), run(4, '2', 'd'), run(5, '0', 'f')]}      # run 1 changed in between
        jobs = {1: ('check-macos', 'queued'), 2: ('check-macos', 'queued'), 3: ('check-macos', 'in_progress'), 4: ('build', 'queued')}

        def gh(path):
            if '/jobs' in path:
                name, status = jobs[int(path.split('/')[-2])]           # f is done and g active: not even asked about
                return {'jobs': [{'name': name, 'status': status}]}
            return {'workflow_runs': runs['queued' if 'status=queued' in path else 'in_progress']}
        mc.active['g'] = 'one'
        with mock.patch.object(mc, 'gh', gh):
            self.assertEqual([r['id'] for r in mc.waiting({'f': 'started'})], [2, 1])

    def test_given_up_jobs_come_oldest_first(self):
        runs = [pr_run(id=i, head_sha=c * 40) for i, c in ((3, 'f'), (2, 'e'), (1, 'd'))]
        with mock.patch.object(mc, 'gh', lambda path: {'workflow_runs': runs}), mock.patch.object(mc, 'starved', lambda i: i != 2):
            self.assertEqual([r['id'] for r in mc.candidates({})], [1, 3])


class Job(Case):
    def job(self, output, listed=()):
        runs = f'{P}/actions/workflows/{mc.WORKFLOW}/runs?per_page=20'
        self.api |= {f'orgs/{mc.ORG}/actions/runners/generate-jitconfig': {'runner': {'id': 44}, 'encoded_jit_config': 'JIT'},
                     f'{P}/actions/workflows/{mc.WORKFLOW}/dispatches': None, runs: {'workflow_runs': list(listed)},
                     f'orgs/{mc.ORG}/actions/runners/44': None}
        vm = mock.Mock(stdout=iter(output), returncode=0)
        vm.poll.return_value = 0
        mc.active[HEAD] = 'one'
        with mock.patch.object(mc.subprocess, 'Popen', return_value=vm) as popen:
            mc.run_job('one', HEAD, MERGE, '#7')
        self.assertEqual(mc.active, {})
        self.assertEqual(self.calls[-1][:2], ('DELETE', f'orgs/{mc.ORG}/actions/runners/44'))
        vm.stdin.write.assert_called_once_with('JIT\n')
        self.assertNotIn('JIT', ' '.join(popen.call_args[0][0]))
        return [c for c in self.calls if c[1].endswith('/dispatches')], self.calls[0][2]

    def test_dispatched_once_the_runner_is_up(self):
        sent, runner = self.job(['RUNNER-STARTED\n', 'done\n'])
        self.assertEqual(runner['runner_group_id'], 3)
        self.assertRegex(runner['name'], '^one-[0-9a-f]{12}$')     # says which Mac it is
        self.assertRegex(runner['labels'][0], '^aether-mac-[0-9a-f]{32}$')
        self.assertEqual([s[2] for s in sent], [{'ref': mc.BRANCH, 'inputs': {
            'status_sha': HEAD, 'build_sha': MERGE, 'runner_label': runner['labels'][0]}}])

    def test_nothing_dispatched_without_a_vm(self):
        self.assertEqual(self.job(['ISOLATION CHECK FAILED\n'])[0], [])
        self.assertIn('FAILED #7 on one: VM did not start', self.lines)
        self.assertEqual(mc.back, {HEAD})
        with mock.patch.object(mc.subprocess, 'run', lambda *a, **k: mock.Mock(stdout='ready')):
            self.assertEqual(mc.free_mac(), ('two', ''))   # the next try goes elsewhere

    def test_a_lost_connection_is_not_a_finished_build(self):
        self.job(['RUNNER-STARTED\n'])
        self.assertEqual((mc.back, mc.away), (set(), {}))
        run = {'id': 8, 'status': 'in_progress', 'display_title': 'macOS backup aether-mac-L'}
        self.api |= {f'{P}/actions/runs/8/jobs': {'jobs': [{'name': 'check-macos-backup', 'status': 'in_progress'}]},
                     f'{P}/actions/runs/8/cancel': None}
        with mock.patch.object(mc.secrets, 'token_hex', lambda n: 'L'), mock.patch.object(mc.time, 'sleep'):
            self.job(['RUNNER-STARTED\n'], [run])
        self.assertIn(('POST', f'{P}/actions/runs/8/cancel', None), self.calls)
        self.assertEqual(mc.back, {HEAD})

    def test_sent_out_again_until_the_tries_are_used_up(self):
        with mock.patch.object(mc, 'candidates', lambda done: []), mock.patch.object(mc, 'waiting', lambda done: []):
            for n in range(1, mc.TRIES + 1):
                mc.save({HEAD: 'started', MAIN: 'started'})
                mc.give_back(HEAD, 'one', '#7', 0)
                mc.poll(None)
                self.assertEqual(set(mc.load()), {MAIN} if n < mc.TRIES else {HEAD, MAIN})
        self.assertIn('giving up', self.lines[-1])


class Waits(Case):
    """GitHub's own job, once a Mac here has passed the commit."""
    def setUp(self):
        super().setUp()
        self.run_ = pr_run(status='in_progress', conclusion=None)
        self.jobs = {n: {'id': i, 'name': n, 'status': 'completed', 'labels': ['ubuntu-latest']}
                     for i, n in enumerate(('macos-runner', 'build', 'check-windows', 'check-macos'))}
        self.jobs['check-macos'] |= {'status': 'queued', 'labels': ['macos-15']}
        self.status = {'context': 'macOS backup', 'state': 'success', 'creator': {'login': 'github-actions[bot]'},
                       'target_url': 'https://github.com/x/actions/runs/90'}
        self.backup = {'path': f'.github/workflows/{mc.WORKFLOW}', 'event': 'workflow_dispatch', 'head_branch': mc.BRANCH, 'conclusion': 'success'}
        real = self.gh

        def gh(path, method='GET', body=None):
            if '/ci.yml/runs?' in path:
                self.assertIn('event=pull_request', path)       # main is never asked about
                return {'workflow_runs': [self.run_] if f"status={self.run_['status']}&" in path else []}
            if path.startswith(f'{P}/actions/runs/5/jobs'):
                return {'jobs': list(self.jobs.values())}
            return real(path, method, body)
        self.api |= {f'{P}/commits/{HEAD}/statuses?per_page=100': [self.status], f'{P}/actions/runs/90': self.backup,
                     f'{P}/actions/runs/5': self.run_, f'{P}/actions/runs/5/cancel': None, f'{P}/actions/jobs/0/rerun': None}
        for name, value in (('gh', gh), ('ended', {})):
            p = mock.patch.object(mc, name, value)
            p.start()
            self.addCleanup(p.stop)

    def posts(self):
        return [c[1].removeprefix(f'{P}/actions/') for c in self.calls if c[0] == 'POST']

    def test_ended_once(self):
        mc.end_waits()
        mc.end_waits()
        self.assertEqual(self.posts(), ['runs/5/cancel'])

    def test_not_ended_unless_all_of_it_holds(self):
        for thing, change in ((self.jobs['build'], {'status': 'in_progress'}), (self.jobs['check-windows'], {'status': 'queued'}),
                              (self.jobs['check-macos'], {'status': 'in_progress'}), (self.jobs['check-macos'], {'labels': ['ubuntu-latest']}),
                              (self.status, {'state': 'failure'}), (self.status, {'creator': {'login': 'ann'}}), (self.status, {'context': 'x'}),
                              (self.status, {'target_url': None}), (self.backup, {'conclusion': 'failure'}), (self.backup, {'head_branch': 'fix'}),
                              (self.backup, {'path': 'x'}), (self.backup, {'event': 'push'}),
                              (self.pr['head'], {'sha': MAIN}), (self.run_, {'run_attempt': mc.ENDS + 1}), (self.jobs, {'macos-runner': {'name': 'x', 'status': 'completed'}})):
            with mock.patch.dict(thing, change), self.subTest(change):
                mc.end_waits()
                self.assertEqual((self.posts(), mc.ended), ([], {}))

    def test_a_mac_that_comes_at_the_last_moment_is_left_alone(self):
        with mock.patch.object(mc, 'only_mac_waits', side_effect=[True, False]):
            mc.end_waits()
        self.assertEqual(self.posts(), [])

    def test_started_again_if_nobody_else_does(self):
        mc.ended[5] = [1, False]
        mc.follow_up()                                  # still being cancelled
        self.run_ |= {'status': 'completed', 'conclusion': 'cancelled'}
        mc.follow_up()                                  # the retry workflow's turn
        self.assertEqual((self.posts(), mc.ended), ([], {5: [1, True]}))
        mc.follow_up()
        self.assertEqual((self.posts(), mc.ended), (['jobs/0/rerun'], {}))

    def test_nothing_to_start_again(self):
        self.run_ |= {'status': 'completed', 'conclusion': 'cancelled'}
        for thing, change in ((self.run_, {'run_attempt': 2}), (self.run_, {'conclusion': 'success'}), (self.pr['head'], {'sha': MAIN})):
            mc.ended[5] = [1, True]
            with mock.patch.dict(thing, change), self.subTest(change):
                mc.follow_up()
                self.assertEqual((self.posts(), mc.ended), ([], {}))


class Api(unittest.TestCase):
    """gh, with GitHub out of reach."""
    def call(self, answers, *args):
        answers, waits = iter(answers), []

        def once(*a):
            x = next(answers)
            if isinstance(x, Exception):
                raise x
            return x
        with mock.patch.object(mc, 'gh_once', once), mock.patch.object(mc.time, 'sleep', waits.append):
            try:
                return mc.gh(*args), waits
            except RuntimeError as e:
                return type(e), waits

    def test_tried_again_unless_it_starts_something(self):
        down = mc.Unreachable('timed out')
        self.assertEqual(self.call([down, down, 1], 'x'), (1, [2, 5]))
        self.assertEqual(self.call([down] * 9, 'x', 'DELETE'), (mc.Unreachable, list(mc.GH_WAITS)))
        self.assertEqual(self.call([down, 1], 'runs/9/cancel', 'POST'), (1, [2]))
        self.assertEqual(self.call([down, 1], 'x/dispatches', 'POST'), (mc.Unreachable, []))
        self.assertEqual(self.call([RuntimeError('HTTP 404')], 'x'), (RuntimeError, []))


class Permanent(Case):
    """A Mac with permanent runners, asked by label."""
    def setUp(self):
        super().setUp()
        (self.dir / 'config').write_text(json.dumps({'runner_group': 3, 'macs': [{'name': 'farm', 'label': 'aether-mac-farm', 'slots': 2}]}))
        self.send = f'{P}/actions/workflows/{mc.WORKFLOW}/dispatches'
        self.api |= {self.send: {'workflow_run_id': 9}, f'{P}/actions/runs/9/cancel': None}
        self.now = 1000.0
        for p in (mock.patch.object(mc.time, 'time', lambda: self.now), mock.patch.object(mc.time, 'sleep', self.sleep)):
            p.start()
            self.addCleanup(p.stop)

    def sleep(self, seconds):
        self.now += seconds

    def job(self, *states, ci_job=None):
        """run_permanent, with what GitHub says about the job each time it is asked; the last answer stays."""
        states = list(states)
        real = self.gh

        def gh(path, method='GET', body=None):
            if path == f'{P}/actions/runs/9/jobs':
                state = states.pop(0) if len(states) > 1 else states[0]
                if isinstance(state, Exception):
                    raise state
                return {'jobs': [{'name': 'check-macos-backup', 'steps': [], 'conclusion': None, **state}] if state else []}
            return real(path, method, body)
        mc.active[HEAD] = 'farm'
        with mock.patch.object(mc, 'gh', gh):
            mc.run_permanent('farm', HEAD, MERGE, '#7', ci_job)
        self.assertEqual(mc.active, {})
        return any(c[1].endswith('/cancel') for c in self.calls)

    def test_a_job_is_followed_to_its_end(self):
        verdict = [{'name': 'Record that the build reached a verdict', 'conclusion': 'success'}]
        for end in ({'conclusion': 'success'}, {'conclusion': 'failure', 'steps': verdict}):
            self.assertFalse(self.job({}, {'status': 'queued'}, RuntimeError('HTTP 502'), {'status': 'in_progress'}, {'status': 'completed', **end}))
        self.assertEqual((mc.away, mc.back), ({}, set()))
        self.assertEqual(self.calls[0], ('POST', self.send, {'ref': mc.BRANCH, 'return_run_details': True, 'inputs': {
            'status_sha': HEAD, 'build_sha': MERGE, 'runner_label': 'aether-mac-farm'}}))

    def test_a_slow_build_is_not_a_missing_runner(self):
        self.assertFalse(self.job(*[{'status': 'in_progress'}] * 40, {'status': 'completed', 'conclusion': 'success'}))

    def test_no_runner_or_no_verdict_gives_the_job_back(self):
        for state in ({'status': 'queued'}, {}, {'status': 'completed', 'conclusion': 'failure'}):
            mc.back.clear()
            self.assertTrue(self.job(state))
            self.assertEqual(mc.back, {HEAD})
            self.assertEqual(mc.free_mac(), (None, 'farm: away'))
            self.now += mc.PAUSE if state.get('conclusion') else mc.AWAY
            self.assertEqual(mc.free_mac(), ('farm', ''))

    def test_offer_targets_only_the_farm_once_even_after_restart(self):
        path = f'{P}/actions/workflows/ci.yml/runs?event=pull_request&per_page=100'
        self.api[path] = {'workflow_runs': [pr_run(status='in_progress')]}
        jobs = f'{P}/actions/runs/5/attempts/1/jobs'
        offer = {'id': 42, 'name': 'macos-farm', 'status': 'in_progress'}
        self.api[jobs] = {'jobs': [offer]}
        with mock.patch.object(mc, 'start') as start:
            mc.offer_farm(set())
            mc.offer_farm(set())
            start.assert_called_once_with('farm', (HEAD, MERGE, '#7 by ann', 42))
            self.api[path]['workflow_runs'][0]['run_attempt'] = 2
            self.api[jobs.replace('/1/', '/2/')] = {'jobs': [dict(offer, id=43)]}
            mc.offer_farm(set())
            self.assertEqual(start.call_count, 2)
            self.assertEqual(start.call_args.args[1][-1], 43)

    def test_no_offer_for_hosted_fallback_busy_farm_untrusted_or_stale_merge(self):
        path = f'{P}/actions/workflows/ci.yml/runs?event=pull_request&per_page=100'
        self.api[path] = {'workflow_runs': [pr_run(status='queued')]}
        offer = {'id': 42, 'name': 'macos-farm', 'status': 'in_progress'}
        self.api[f'{P}/actions/runs/5/attempts/1/jobs'] = {'jobs': [offer]}
        with mock.patch.object(mc, 'start') as start:
            for obj, change in ((offer, {'name': 'check-macos-hosted'}), (offer, {'status': 'completed'}),
                                (offer, {'status': 'queued'}), (mc.active, {'x': 'farm', 'y': 'farm'}),
                                (self.pr, {'mergeable': False}), (self.pr['user'], {'login': 'outsider'}),
                                (self.api[f'{P}/contents/.github/workflows/{mc.WORKFLOW}?ref=main'], {'sha': 'w2'})):
                with self.subTest(change), mock.patch.dict(obj, change):
                    mc.offer_farm(set())
                    start.assert_not_called()
            self.assertFalse(mc.load())
            with mock.patch.object(mc, 'macs', return_value={'vm': {'address': '192.0.2.1'}}):
                mc.offer_farm(set())
                start.assert_not_called()

    def test_offers_never_go_back_to_the_dispatch_queue(self):
        self.assertFalse(self.job({'status': 'completed', 'conclusion': 'failure'}, ci_job=42))
        self.assertEqual(self.calls[0][2]['inputs']['ci_job'], '42')
        self.assertFalse(self.job(*[{'status': 'in_progress', 'runner_id': 7}] * 40,
                                  {'status': 'completed', 'conclusion': 'success'}, ci_job=43))
        self.assertEqual(mc.away, {})
        before = self.now
        self.assertTrue(self.job({'status': 'queued'}, ci_job=44))
        self.assertEqual(self.now - before, 60)
        self.assertEqual((mc.back, mc.tries), (set(), {}))

    def test_places_and_how_it_starts(self):
        mc.active.update(x='farm', y='farm')
        self.assertEqual(mc.free_mac(), (None, 'farm: busy'))
        with mock.patch.object(mc.threading, 'Thread') as thread:
            mc.start('farm', (HEAD, MERGE, '#7'))
        self.assertIs(thread.call_args[1]['target'], mc.run_permanent)


if __name__ == '__main__':
    unittest.main()
