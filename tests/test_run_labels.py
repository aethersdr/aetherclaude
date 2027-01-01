"""Unit tests for the Agent Walk's run labels (tetragon-dashboard.py).

Run: python3 tests/test_run_labels.py

A run is named after what it worked on, not after the event that started it: a
review usually starts when the PR's CI ends, so its first webhook says only
"Workflow CI completed".
"""
import importlib.util
import os
import sqlite3
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    'tetragon_dashboard', os.path.join(_HERE, '..', 'bin', 'tetragon-dashboard.py'))
td = importlib.util.module_from_spec(spec)
spec.loader.exec_module(td)


class RunLabels(unittest.TestCase):
    def setUp(self):
        td.EVENTS_DB = os.path.join(tempfile.mkdtemp(), 'events.db')
        td.init_db()
        self.db = sqlite3.connect(td.EVENTS_DB)
        self.addCleanup(self.db.close)

    def skill(self, line, trace='run'):
        """Store what the follower makes of an orchestrator.log line."""
        skill, detail = td._parse_orchestrator_line(line)
        ty, binary, source = td._orchestrator_event_fields(skill)
        self.db.execute(td._EVENT_INSERT_SQL, ('2027-01-01T21:12:00Z', ty, 965, binary, detail, '', 1, source, trace))

    def ran(self, flow, ref, trace='run', kind='run'):
        self.db.execute('INSERT INTO eval_results (ts, trace_id, flow, ref, status, kind) VALUES (?,?,?,?,?,?)',
                        ('2027-01-01T21:14:00Z', trace, flow, ref, 'ok', kind))

    def label(self, *traces):
        out = td._run_labels(self.db, list(traces or ['run']))
        return out if traces else out.get('run')

    def test_review(self):
        self.skill('[ed37b144] === Agent run starting ===')
        self.skill('[ed37b144] --- Skill: PR Review ---')
        self.skill('[ed37b144] Reviewing PR #8403: docs(user): three clips')
        self.assertEqual(self.label(), 'Review of PR #8403: docs(user): three clips')
        self.ran('review', '8403')
        self.assertEqual(self.label(), 'Review of PR #8403: docs(user): three clips')

    def test_special_review_keeps_its_name_and_the_title(self):
        self.skill('--- Skill: Special review of PR #8353 at 345facf1b1 (claude-opus-5-6, medium) ---')
        self.skill('Reviewing PR #8353: fix(dax): feed audio')
        self.skill('Special review of PR #8353: ERROR: The PR is closed, a draft, or not aimed at main.')
        self.ran('review', '8353')
        self.ran('other', '')
        self.assertEqual(self.label(), 'Special review of PR #8353: fix(dax): feed audio')

    def test_several(self):
        self.skill('Reviewing PR #8397: one')
        self.skill('Reviewing PR #8395: two')
        self.skill('Explaining CI failure on PR #8390')
        self.assertEqual(self.label(), 'Review of PR #8397, #8395 · CI failure on PR #8390')

    def test_ci_explanation(self):
        self.skill('Explaining CI failure on PR #8393')
        self.ran('ci', '8393')
        self.assertEqual(self.label(), 'CI failure on PR #8393')

    def test_from_the_results_alone(self):
        self.ran('ci', '8379')
        self.assertEqual(self.label(), 'CI failure on PR #8379')

    def test_triage_covers_its_duplicate_check(self):
        self.skill('Checking #8400 for duplicates')
        self.assertEqual(self.label(), 'Duplicate check of issue #8400')
        self.skill('TRIAGE: Analyzing issue #8400')
        self.assertEqual(self.label(), 'Triage of issue #8400')

    def test_a_run_that_did_nothing_has_no_label(self):
        self.skill('=== Agent run starting ===')
        self.skill('--- Skill: PR Review ---')
        self.ran('review', '1', kind='experiment')
        self.assertIsNone(self.label())
        self.assertEqual(td._run_labels(self.db, []), {})

    def test_runs_are_kept_apart(self):
        self.skill('Reviewing PR #1: a', 'x')
        self.skill('IMPLEMENT: Fixing issue #2', 'y')
        self.assertEqual(self.label('x', 'y'), {'x': 'Review of PR #1: a', 'y': 'Fix for issue #2'})


if __name__ == '__main__':
    unittest.main()
