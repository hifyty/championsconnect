"""A brand-new, empty database must be fully ready after ONE start-up (this is what a new server or a new
database, for example the move to a paid plan and your own domain, looks like).

Run in a separate process so it really does start from nothing."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PROBE = r"""
import os, json, sqlite3, warnings
warnings.filterwarnings('ignore')
import app
db = sqlite3.connect(os.environ['DATABASE_PATH'])
cols = lambda t: [r[1] for r in db.execute(f'PRAGMA table_info({t})')]
out = {'cols': {t: cols(t) for t in ('service_schedule', 'service_assignments', 'events', 'church_settings', 'finance_categories', 'users',
                                      'prayer_requests', 'event_flyers', 'receipts', 'departments', 'login_failures', 'training_courses')}}
out['worship_flagged'] = db.execute("SELECT countdown FROM service_schedule WHERE name LIKE '%Worship%' AND day='Sunday'").fetchone()[0]
out['weeks'] = dict(db.execute("SELECT name, weeks FROM service_schedule WHERE weeks IS NOT NULL").fetchall())
out['departments'] = db.execute("SELECT COUNT(*) FROM departments").fetchone()[0]
out['courses'] = db.execute("SELECT COUNT(*) FROM training_courses").fetchone()[0]
out['categories_ok'] = db.execute("SELECT COUNT(*) FROM finance_categories WHERE is_active=1 AND kind='both' AND receiptable=1").fetchone()[0]
c = app.app.test_client()
out['pages'] = {p: c.get(p).status_code for p in ('/login', '/contact', '/ministries', '/departments/choir', '/ministries/blessed-women')}
print('RESULT' + json.dumps(out))
"""


def start_app(db_path):
    env = {k: v for k, v in os.environ.items() if k not in ('DATABASE_URL', 'TEST_DATABASE_URL')}
    env.update(DATABASE_PATH=db_path, SECRET_KEY='fresh-install-test')
    r = subprocess.run([sys.executable, '-c', PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith('RESULT')), None)
    if line is None:
        raise AssertionError('the app did not start on an empty database:\n' + (r.stderr or r.stdout)[-1500:])
    return json.loads(line[len('RESULT'):])


class FreshInstall(unittest.TestCase):
    def test_one_start_on_an_empty_database_is_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'fresh.db')
            first = start_app(path)
            cols = first['cols']
            expect = {'service_schedule': {'countdown', 'weeks'}, 'service_assignments': {'notified_on'}, 'events': {'show_countdown', 'flyer_filename'},
                      'church_settings': {'receipt_first_year', 'receipt_signer_name', 'receipt_place', 'receipt_charity_name', 'receipt_signer_title'},
                      'finance_categories': {'is_active', 'kind', 'receiptable'}, 'users': {'password_changed_at'},
                      'prayer_requests': {'member_id', 'audience', 'name_mode'}, 'event_flyers': {'data'}, 'receipts': {'serial', 'content_hash'},
                      'departments': {'slug'}, 'login_failures': {'email'}, 'training_courses': {'name'}}
            for table, needed in expect.items():
                self.assertTrue(needed <= set(cols[table]), f'{table} is missing {needed - set(cols[table])} after the FIRST start')
            self.assertEqual(first['worship_flagged'], 1)                                           # the Sunday service counts in the countdown
            self.assertEqual(first['weeks'].get('Last Friday Vigil'), 'L')
            self.assertEqual(first['weeks'].get('Zoe Young Adults Church'), '2,3,4')
            self.assertEqual((first['departments'], first['courses']), (6, 2))
            self.assertGreater(first['categories_ok'], 0)
            self.assertEqual(first['pages'], {p: 200 for p in first['pages']}, first['pages'])       # nothing crashes on the first visit
            second = start_app(path)                                                                # and a restart changes nothing
            self.assertEqual((second['departments'], second['courses'], second['weeks']), (first['departments'], first['courses'], first['weeks']))
            self.assertEqual(second['cols'], first['cols'])


if __name__ == '__main__':
    unittest.main()
