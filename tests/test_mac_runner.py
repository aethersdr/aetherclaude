"""Unit tests for the backup Mac tracker in tetragon-dashboard.py.

Run: python3 tests/test_mac_runner.py

The invariants under test: the backup Macs' jobs never count against the hosted job
limit, a job that ended without a verdict is not a failure, each finished job
is fetched once, and a job log that can't be read is retried a few times.
"""
import importlib.util
import os
import unittest
from datetime import datetime, timezone

_DASH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'bin', 'tetragon-dashboard.py')
spec = importlib.util.spec_from_file_location('tetragon_dashboard', _DASH)
td = importlib.util.module_from_spec(spec)
spec.loader.exec_module(td)
td._log_exc = lambda *a, **k: None

NOW = datetime(2026, 12, 26, 18, tzinfo=timezone.utc).timestamp()
HEAD, BUILD, LABEL = 'e' * 40, '4' * 40, 'aether-mac-0123'
PR_LOG = (f'2026-12-26T15:58:55.57Z   ref: {BUILD}\n'
          f'2026-12-26T15:59:23.36Z HEAD is now at {BUILD[:7]} Merge {HEAD} into {"2" * 40}\n'
          '2026-12-26T16:07:11.27Z Cacheable calls:   1327 / 1327 (100.0%)\n'
          '2026-12-26T16:07:11.27Z   Hits:             663 / 1327 (50.00%)\n'
          '2026-12-26T16:07:11.27Z   Misses:           664 / 1327 (50.00%)\n')


def job(concl='success', verdict='success', status='completed', start='2026-12-26T16:00:00Z', end='2026-12-26T16:10:00Z'):
    return {'id': 7, 'name': 'check-macos-backup', 'runner_name': LABEL, 'labels': [LABEL], 'status': status,
            'conclusion': concl, 'started_at': start, 'completed_at': end, 'html_url': 'u',
            'steps': [{'name': 'Build', 'status': 'in_progress' if status != 'completed' else status,
                       'conclusion': concl, 'started_at': start},
                      {'name': 'Record that the build reached a verdict', 'conclusion': verdict}]}


class Api:
    def __init__(self, jobs):
        self.jobs, self.calls = jobs, []     # run id -> job

    def __call__(self, path):
        self.calls.append(path)
        if path.startswith('actions/workflows/'):
            return {'workflow_runs': [{'id': i, 'created_at': j['started_at']} for i, j in self.jobs.items()]}
        if path.startswith('actions/runs/'):
            return {'jobs': [{'id': 1, 'name': 'report', 'labels': ['ubuntu-latest'], 'runner_name': 'GitHub Actions 1',
                              'started_at': 'x', 'status': 'completed'}, self.jobs[int(path.split('/')[2])]]}
        assert HEAD in path and path.startswith('https://api.github.com/search/'), path
        return {'items': [{'number': 8209, 'title': 'fix'}]}


class MacRunner(unittest.TestCase):
    def test_not_counted_as_hosted(self):
        for jid, label, action in ((1, LABEL, 'in_progress'), (2, LABEL, 'queued'), (3, 'macos-15', 'in_progress')):
            td.active_jobs_webhook({'action': action, 'workflow_job': {
                'id': jid, 'run_id': jid, 'name': f'job{jid}', 'labels': [label],
                'created_at': '2026-12-26T17:00:00Z', 'started_at': '2026-12-26T17:05:00Z'}}, now=NOW)
        s = td.active_jobs_summary(NOW)
        self.assertEqual((s['active'], s['queued'], s['by_os']['macos']['active'], s['macos_waits']['jobs'], s['waits']['jobs']), (1, 0, 1, 1, 1))
        self.assertEqual([j['name'] for j in s['jobs']], ['job3'])
        self.assertEqual([j['name'] for j in s['macbook_jobs']], ['job1'])
        self.assertIsNone(td._active_jobs_os(['self-hosted', 'linux']))
        self.assertEqual(td._active_jobs_os(['macos-15']), 'macos')
        self.assertEqual(td._active_jobs_os(['ubuntu-latest']), 'linux')

    def test_which_mac_has_the_job(self):
        td._active_jobs_jobs.clear()
        for jid, runner, label in ((21, 'macbook-0123456789ab', LABEL), (22, 'macfarm-3', 'aether-mac-farm'),
                                   (23, 'mini-0123456789ab', LABEL), (24, LABEL, LABEL), (25, None, LABEL)):
            td.active_jobs_webhook({'action': 'in_progress', 'workflow_job': {
                'id': jid, 'run_id': jid, 'name': 'x', 'labels': [label], 'runner_name': runner}}, now=NOW)
        s = td.active_jobs_summary(NOW)
        self.assertEqual([j['mac'] for j in s['macbook_jobs']], ['macbook', 'macfarm', 'mini', None, None])
        self.assertEqual((s['active'], sum(m['places'] for m in s['own_macs'])), (0, 7))

    def test_results(self):
        r = lambda **k: td._mac_runner_job([job(**k)], {'id': 1})
        self.assertEqual(r()['result'], 'success')
        self.assertEqual(r(concl='failure')['result'], 'failure')
        self.assertEqual(r(concl='failure', verdict='skipped')['result'], 'lost')
        self.assertEqual(r(concl='cancelled', verdict=None)['result'], 'lost')
        self.assertEqual(r(concl='failure')['failed_step'], 'Build')
        self.assertEqual(r(concl='cancelled', verdict=None)['failed_step'], 'Build')
        run = r(status='in_progress', concl=None, verdict=None, end=None)
        self.assertEqual((run['result'], run['step']), ('running', 'Build'))
        self.assertIsNone(td._mac_runner_job([{'name': 'report', 'labels': ['ubuntu-latest'], 'started_at': 'x'}], {'id': 1}))

    def test_pr_cache_and_totals_then_no_refetch(self):
        api = Api({1: job(), 2: job(concl='cancelled', verdict=None, start='2026-12-22T10:00:00Z', end='2026-12-22T10:05:00Z')})
        logs = []
        st = td.mac_runner_state(api, lambda jid: logs.append(jid) or PR_LOG, now=NOW)
        j = st['jobs'][0]
        self.assertEqual((j['pr'], j['title'], j['main'], j['sha'], j['hit_pct'], j['dur']),
                         (8209, 'fix', False, HEAD[:7], 50.0, 600))
        self.assertEqual((st['day']['jobs'], st['week']['jobs'], st['week']['passed'], st['week']['lost']), (1, 2, 1, 1))
        self.assertEqual((st['week']['avg_s'], st['day']['busy_pct']), (600, 0.7))
        api.calls.clear()
        again = td.mac_runner_state(api, lambda jid: self.fail('log read twice'), st, now=NOW)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(again['jobs'], st['jobs'])

    def test_overlapping_jobs_count_once_as_busy(self):
        j = lambda start, dur: {'result': 'success', 'started_at': start, 'dur': dur}
        w = lambda *jobs: td._mac_runner_window(list(jobs), NOW, 86400)['busy_pct']
        a, inside = j('2026-12-26T10:00:00Z', 8640), j('2026-12-26T10:10:00Z', 600)
        self.assertEqual((w(a), w(a, a), w(inside, a)), (10.0, 10.0, 10.0))
        self.assertEqual(w(a, j('2026-12-26T13:00:00Z', 8640)), 20.0)

    def test_running_job_is_refetched_until_done(self):
        api = Api({1: job(status='in_progress', concl=None, verdict=None, end=None)})
        st = td.mac_runner_state(api, lambda jid: self.fail('no log yet'), now=NOW)
        self.assertEqual(st['jobs'][0]['result'], 'running')
        api.jobs[1] = job()
        st = td.mac_runner_state(api, lambda jid: PR_LOG, st, now=NOW)
        self.assertEqual([j['result'] for j in st['jobs']], ['success'])

    def test_main_build_and_unreadable_log(self):
        self.assertEqual(td._mac_runner_source(f'2026-12-26T15:58:55Z   ref: {BUILD}\nx HEAD is now at 4444444 fix (#1)\n'), (BUILD, False))
        reads = []

        def bad(jid):
            reads.append(jid)
            raise OSError('gone')
        st = None
        for _ in range(6):
            st = td.mac_runner_state(Api({1: job()}), bad, st, now=NOW)
        self.assertEqual((len(reads), st['jobs'][0]['result']), (td.MAC_RUNNER_LOG_TRIES, 'success'))


if __name__ == '__main__':
    unittest.main()
