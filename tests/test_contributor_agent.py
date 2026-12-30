"""The agent's row in the standings (bin/contributor-points.py).

Run: python3 tests/test_contributor_agent.py
"""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
os.environ['CONTRIBUTOR_DB'] = os.path.join(tempfile.mkdtemp(), 'contributors.db')
spec = importlib.util.spec_from_file_location('contributor_points', ROOT / 'bin/contributor-points.py')
cp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cp)
APP, USER = 'aethersdr-agent[bot]', 'AetherClaude'


def day(d, h=10):
    return f'2026-12-{d:02}T{h:02}:00:00Z'


class AgentRow(unittest.TestCase):
    def setUp(self):
        self.db = cp.db_open(os.path.join(tempfile.mkdtemp(), 'contributors.db'))
        self.addCleanup(self.db.close)
        for login, kind in ((APP, 'Bot'), ('aethersdr-agent', 'Bot'), (USER, 'User'), ('alice', 'User'), ('bob', 'User'),
                            ('ten9876', 'User'), ('dependabot[bot]', 'Bot')):
            cp.note_person(self.db, {'login': login, 'type': kind})
        self.db.execute("INSERT INTO releases VALUES('v1', ?, 0, 'ten9876')", (day(28),))

    def item(self, kind, n, author, at, merged=None, by=None, closes='[]'):
        self.db.execute('INSERT INTO items(type,number,author,created_at,labels,title,merged_at,merged_by,closes,base)'
                        " VALUES(?,?,?,?,'[]','x',?,?,?,'main')", (kind, n, author, at, merged, by, closes))

    def review(self, i, pr, login, state, at):
        self.db.execute("INSERT INTO reviews(id,pr,login,state,submitted_at,body_len) VALUES(?,?,?,?,?,9)", (i, pr, login, state, at))

    def rows(self, **window):
        self.led = cp.score(self.db)[0]
        return {r['login']: r for r in cp.standings(self.db, self.led, **window)}

    def rules(self, login):
        return sorted(e[1] for e in self.led if e[0] == login)

    def test_both_accounts_are_one_row(self):
        self.item('pr', 1, USER, day(1), day(2), 'ten9876')
        self.item('pr', 2, APP, day(3), day(4), APP)
        self.item('pr', 3, 'alice', day(5), day(6), USER)
        self.review(1, 3, APP, 'COMMENTED', day(5, 11))
        self.review(2, 3, USER, 'APPROVED', day(5, 12))   # the same day: the stronger one counts
        self.review(3, 2, USER, 'APPROVED', day(3))       # its own PR
        self.db.execute('INSERT INTO comments VALUES("c",?,?,?,?,1,"")', ('issue', 9, 'aethersdr-agent', day(6)))
        for login, n, at in ((USER, 1, day(2)), (APP, 2, day(4))):
            self.db.execute('INSERT INTO first_merges VALUES(?,?,?)', (login, n, at))
        rows = self.rows()
        self.assertFalse({APP, 'aethersdr-agent', 'dependabot[bot]'} & set(rows))
        self.assertEqual(rows[USER]['role'], 'agent')
        self.assertEqual(self.rules(USER), ['first_merged_pr', 'issue_comment', 'merge_other', 'pr_merged', 'pr_merged',
                                            'pr_open', 'pr_open', 'review_approve'])
        bio = cp.bios(self.db, self.led)[USER]
        self.assertEqual(bio['counts'], {'issues': 0, 'prs': 2, 'merged': 2, 'comments': 1, 'reviews': 1, 'merges': 1, 'discussions': 0})
        self.assertEqual(bio['first_merged']['pr'], 1)

    def test_it_never_wins(self):
        """Like the maintainer: far ahead on every board, and neither ranked nor given an award."""
        for n in range(1, 30):
            self.item('pr', n, APP, day(1 + n % 20), day(21), 'ten9876')
            self.item('pr', 100 + n, 'bob', day(1 + n % 20))
            self.review(n, 100 + n, USER, 'APPROVED', day(1 + n % 20, 12))
        self.item('pr', 200, 'alice', day(3))
        self.review(900, 200, 'bob', 'COMMENTED', day(9))
        for window in ({}, {'end': day(28)}):
            rows = self.rows(**window)
            for board in ('points', 'steward'):
                self.assertGreater(rows[USER][board], rows['alice'][board])
            self.assertGreater(rows[USER]['steward'], rows['bob']['steward'])
            for login in (USER, 'ten9876'):
                self.assertFalse(rows[login]['eligible'])
                self.assertFalse({'rank', 'steward_rank', 'backer_rank'} & set(rows[login]))
            self.assertEqual((rows['bob']['rank'], rows['bob']['steward_rank']), (1, 1))
        bios = cp.bios(self.db, self.led)
        self.assertEqual((bios[USER]['awards'], bios['ten9876']['awards']), ({}, {}))
        self.assertEqual(set(bios['bob']['awards']), {'contributor', 'steward'})

    def test_it_takes_nothing_from_people(self):
        self.item('issue', 9, 'alice', day(1))
        self.item('pr', 3, 'alice', day(1))
        self.review(1, 3, APP, 'COMMENTED', day(1, 11))
        self.review(2, 3, 'bob', 'COMMENTED', day(1, 12))
        for actor, h in ((APP, 11), ('bob', 12)):
            self.db.execute('INSERT INTO labels VALUES(9,?,?,?)', (f'audio{h}', actor, day(1, h)))
        self.rows()
        self.assertEqual(self.rules('bob'), ['issue_triaged', 'review_comment', 'review_first_fast'])
        self.assertEqual(self.rules(USER), ['issue_triaged', 'review_comment'])

    def test_its_approval_counts_for_the_merger(self):
        """No Admin Merge badge for merging what the agent approved."""
        self.item('pr', 3, 'alice', day(1), day(3), 'ten9876')
        self.item('pr', 4, 'alice', day(1), day(3), 'ten9876')
        self.review(1, 3, USER, 'APPROVED', day(2))
        self.rows()
        badge = next(b for b in cp.achievements(self.db, self.led)['ten9876'] if b['id'] == 'admin_merge')
        self.assertEqual((badge['ref'], badge['count']), ('pr#4', 1))


if __name__ == '__main__':
    unittest.main()
