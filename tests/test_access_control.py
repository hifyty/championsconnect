"""Access-control tests: who can reach what, per role.

Run from the project folder:
    python3 -m unittest discover -s tests -v

Safe by design: it forces a throwaway SQLite database and ignores any
DATABASE_URL, so it can never touch real church data.
"""
import os, sys, tempfile, unittest, warnings
from urllib.parse import urlparse

# --- must happen BEFORE the app is imported ---
os.environ.pop('DATABASE_URL', None)
_tmp = tempfile.mkdtemp()
os.environ['DATABASE_PATH'] = os.path.join(_tmp, 'test.db')
os.environ.setdefault('SECRET_KEY', 'test-only')
warnings.filterwarnings('ignore')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as m  # noqa: E402

m.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
m.limiter.enabled = False

SUPER = {'super_admin', 'admin'}                       # 'admin' = legacy name
FIN   = SUPER | {'finance_admin', 'finance'}
CHOIR = SUPER | {'choir_admin'}
ALL_ROLES = ['member', 'super_admin', 'admin', 'finance_admin', 'finance', 'choir_admin',
             'content_admin', 'events_admin', 'children_admin']
BLOCKED_TO = ('/', '/login', '/fellowship')   # '/' is the dashboard


def is_blocked(resp):
    if resp.status_code == 403:
        return True
    return resp.status_code == 302 and urlparse(resp.headers['Location']).path in BLOCKED_TO


_FIXTURE = {}


def _build_fixture():
    if _FIXTURE:
        return _FIXTURE
    cls = type('F', (), {})
    m.init_db()
    if True:
        with m.app.app_context():
            cls.uid = {}
            def user(key, role):
                m.execute_db("INSERT INTO users (email,password_hash,first_name,last_name,role) VALUES (?,?,?,?,?)",
                             [f'{key}@t.ca', 'x', key, 'T', role])
                cls.uid[key] = m.query_db("SELECT id FROM users WHERE email=?", [f'{key}@t.ca'], one=True)['id']
            for r in ALL_ROLES:
                user(r + '_u', r)
            for k in ('leaderA', 'memberA', 'outsider', 'leaderB'):
                user(k, 'member')
            cls.mid = {}
            for k, uid in cls.uid.items():
                m.execute_db("INSERT INTO members (user_id,first_name,last_name,email,status) VALUES (?,?,?,?,?)",
                             [uid, k, 'T', f'{k}@t.ca', 'active'])
                cls.mid[k] = m.query_db("SELECT id FROM members WHERE user_id=?", [uid], one=True)['id']
            for name in ('A', 'B'):
                m.execute_db("INSERT INTO house_fellowships (name) VALUES (?)", [f'Group {name}'])
            cls.fa = m.query_db("SELECT id FROM house_fellowships WHERE name='Group A'", one=True)['id']
            cls.fb = m.query_db("SELECT id FROM house_fellowships WHERE name='Group B'", one=True)['id']
            for k, fid, role in (('leaderA', cls.fa, 'leader'), ('memberA', cls.fa, 'member'), ('leaderB', cls.fb, 'leader')):
                m.execute_db("INSERT INTO fellowship_members (fellowship_id,member_id,role) VALUES (?,?,?)",
                             [fid, cls.mid[k], role])
            for fid in (cls.fa, cls.fb):
                m.execute_db("INSERT INTO fellowship_prayer_requests (fellowship_id,request_text) VALUES (?,?)", [fid, 'pray'])
            cls.prayer = {fid: m.query_db("SELECT id FROM fellowship_prayer_requests WHERE fellowship_id=?", [fid], one=True)['id']
                          for fid in (cls.fa, cls.fb)}
            m.execute_db("INSERT INTO events (title,event_date,event_type) VALUES ('Seed','2099-01-01','Service')")
            cls.event_id = m.query_db("SELECT id FROM events LIMIT 1", one=True)['id']
    _FIXTURE.update({k: v for k, v in vars(cls).items() if not k.startswith('__')})
    return _FIXTURE


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for k, v in _build_fixture().items():
            setattr(cls, k, v)

    def client(self, key, role=None, choir_member=False):
        c = m.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = self.uid[key]
            s['role'] = role if role is not None else key.replace('_u', '')
            s['name'] = key
            s['is_choir_member'] = choir_member
        return c

    def count(self, table, where='1=1'):
        with m.app.app_context():
            return m.query_db(f"SELECT COUNT(*) c FROM {table} WHERE {where}", one=True)['c']


class PageAccess(Base):
    """GET pages: allowed roles get 200, everyone else is bounced."""
    PAGES = {
        '/roster':           (CHOIR, True),    # (roles, choir members also allowed)
        '/songs':            (CHOIR, False),
        '/attendance':       (CHOIR, False),
        '/export/roster':    (CHOIR, False),
        '/export/members':   (FIN,   False),
        '/export/donations': (FIN,   False),
        '/email':            (FIN,   False),
        '/quickbooks':       (FIN,   False),
        '/admin/users':      (SUPER, False),
        '/children':         (SUPER | {'children_admin'}, False),
        '/members':          (FIN | {'choir_admin'}, False),
    }

    def test_page_matrix(self):
        for path, (roles, choir_ok) in self.PAGES.items():
            for r in ALL_ROLES:
                with self.subTest(path=path, role=r):
                    resp = self.client(r + '_u').get(path)
                    if r in roles:
                        self.assertEqual(resp.status_code, 200, f'{r} should open {path}')
                    else:
                        self.assertTrue(is_blocked(resp), f'{r} must NOT open {path} (got {resp.status_code})')
            if choir_ok:
                with self.subTest(path=path, role='choir member'):
                    self.assertEqual(self.client('member_u', choir_member=True).get(path).status_code, 200)

    def test_everyone_can_open_member_pages(self):
        for path in ('/', '/events', '/news', '/portal', '/fellowship', '/finance', '/ministries'):
            for r in ALL_ROLES:
                with self.subTest(path=path, role=r):
                    self.assertEqual(self.client(r + '_u').get(path).status_code, 200)

    def test_member_list_json(self):
        allowed = FIN | {'choir_admin'}
        for r in ALL_ROLES:
            with self.subTest(role=r):
                code = self.client(r + '_u').get('/members/json').status_code
                self.assertEqual(code == 200, r in allowed, f'{r}: {code}')
        self.assertEqual(self.client('leaderA').get('/members/json').status_code, 200)   # fellowship leader
        self.assertEqual(self.client('memberA').get('/members/json').status_code, 403)   # ordinary group member


class ActionAccess(Base):
    """POST actions: blocked for non-owners, and they have no effect."""
    ACTIONS = [   # (path template, form data, allowed roles)
        ('/events/add',    {'title': 'X', 'event_date': '2099-02-02', 'event_type': 'Service'}, SUPER | {'events_admin'}),
        ('/events/{ev}/delete', {}, SUPER | {'events_admin'}),
        ('/roster/add',    {'member_id': 1, 'duty_type': 'Lead', 'scheduled_date': '2099-01-01', 'service_type': 'Sunday'}, CHOIR),
        ('/songs/add',     {'title': 'X'}, CHOIR),
        ('/attendance/service/record', {'service_date': '2099-01-01'}, CHOIR),
        ('/email/member/1/toggle', {}, FIN),
        ('/email/send',    {'subject': 's', 'body': 'b'}, FIN),
        ('/news/add',      {'title': 't', 'body': 'b'}, SUPER | {'content_admin'}),
        ('/finance/donate', {}, FIN),
        ('/finance/import', {}, FIN),
        ('/admin/reset-password/1', {'new_password': 'hacked123'}, SUPER),
        ('/social/refresh', {}, SUPER),
        ('/settings/sms',  {}, FIN),
    ]

    def test_blocked_for_everyone_else(self):
        for tmpl, data, allowed in self.ACTIONS:
            path = tmpl.format(ev=self.event_id)
            for r in ALL_ROLES:
                if r in allowed:
                    continue
                with self.subTest(path=path, role=r):
                    resp = self.client(r + '_u').post(path, data=data)
                    self.assertTrue(is_blocked(resp), f'{r} must NOT POST {path} (got {resp.status_code})')

    def test_events_admin_can_manage_events_member_cannot(self):
        n = self.count('events')
        self.client('member_u').post('/events/add', data={'title': 'HACK', 'event_date': '2099-03-03', 'event_type': 'x'})
        self.assertEqual(self.count('events'), n)
        self.client('events_admin_u').post('/events/add', data={'title': 'Real', 'event_date': '2099-03-03', 'event_type': 'x'})
        self.assertEqual(self.count('events'), n + 1)
        self.client('member_u').post(f'/events/{self.event_id}/delete')
        self.assertEqual(self.count('events', f'id={self.event_id}'), 1)

    def test_choir_actions(self):
        mid = self.mid['member_u']
        d = {'member_id': mid, 'duty_type': 'Lead', 'scheduled_date': '2099-01-01', 'service_type': 'Sunday'}
        n = self.count('duty_roster')
        self.client('member_u').post('/roster/add', data=d)
        self.client('events_admin_u').post('/roster/add', data=d)
        self.assertEqual(self.count('duty_roster'), n)
        self.client('choir_admin_u').post('/roster/add', data=d)
        self.assertEqual(self.count('duty_roster'), n + 1)
        s = self.count('songs')
        self.client('member_u').post('/songs/add', data={'title': 'X'})
        self.assertEqual(self.count('songs'), s)
        self.client('choir_admin_u').post('/songs/add', data={'title': 'X'})
        self.assertEqual(self.count('songs'), s + 1)

    def test_only_super_admin_resets_passwords(self):
        target = self.uid['super_admin_u']
        before = m.query_db("SELECT password_hash h FROM users WHERE id=?", [target], one=True) if False else None
        with m.app.app_context():
            before = m.query_db("SELECT password_hash h FROM users WHERE id=?", [target], one=True)['h']
        for r in ('member', 'choir_admin', 'finance_admin', 'events_admin', 'content_admin'):
            self.client(r + '_u').post(f'/admin/reset-password/{target}', data={'new_password': 'hacked123'})
        with m.app.app_context():
            self.assertEqual(m.query_db("SELECT password_hash h FROM users WHERE id=?", [target], one=True)['h'], before)
        self.client('super_admin_u').post(f'/admin/reset-password/{target}', data={'new_password': 'newpass123'})
        with m.app.app_context():
            self.assertNotEqual(m.query_db("SELECT password_hash h FROM users WHERE id=?", [target], one=True)['h'], before)


class FellowshipIsolation(Base):
    """Being in one house fellowship must not give power over another."""
    def test_cannot_touch_other_fellowship(self):
        n = self.count('fellowship_attendance_sessions')
        for who in ('outsider', 'memberA', 'leaderA'):
            resp = self.client(who).post(f'/fellowship/{self.fb}/attendance/new', data={'session_date': '2099-01-01'})
            self.assertTrue(is_blocked(resp), who)
        self.assertEqual(self.count('fellowship_attendance_sessions'), n)

    def test_member_can_record_own_group_attendance(self):
        n = self.count('fellowship_attendance_sessions')
        self.client('memberA').post(f'/fellowship/{self.fa}/attendance/new', data={'session_date': '2099-01-01'})
        self.assertEqual(self.count('fellowship_attendance_sessions'), n + 1)

    def test_prayer_answered_is_leader_only_and_group_scoped(self):
        pa, pb = self.prayer[self.fa], self.prayer[self.fb]
        self.client('memberA').post(f'/fellowship/{self.fa}/prayer/{pa}/answered')
        self.client('outsider').post(f'/fellowship/{self.fa}/prayer/{pa}/answered')
        self.client('leaderA').post(f'/fellowship/{self.fb}/prayer/{pb}/answered')
        self.assertEqual(self.count('fellowship_prayer_requests', 'is_answered=1'), 0)
        self.client('leaderA').post(f'/fellowship/{self.fa}/prayer/{pa}/answered')
        self.assertEqual(self.count('fellowship_prayer_requests', f'id={pa} AND is_answered=1'), 1)

    def test_transfer_decline_needs_leader_of_destination(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO fellowship_transfer_requests (member_id,from_fellowship_id,to_fellowship_id) VALUES (?,?,?)",
                         [self.mid['outsider'], None, self.fa])
            rid = m.query_db("SELECT MAX(id) i FROM fellowship_transfer_requests", one=True)['i']
        for who in ('outsider', 'memberA', 'leaderB'):
            self.client(who).post(f'/fellowship/transfer/{rid}/decline')
            self.assertEqual(self.count('fellowship_transfer_requests', f"id={rid} AND status='pending'"), 1, who)
        self.client('leaderA').post(f'/fellowship/transfer/{rid}/decline')
        self.assertEqual(self.count('fellowship_transfer_requests', f"id={rid} AND status='declined'"), 1)


class SidebarMatchesAccess(Base):
    def html(self, key, **kw):
        return self.client(key, **kw).get('/').get_data(as_text=True)

    def test_member_sidebar(self):
        h = self.html('member_u')
        for shown in ('Community', 'Ministries', 'My Portal', 'Live Q', 'Events'):
            self.assertIn(shown, h)
        for hidden in ('Mass Email', 'Audit Log', 'Member Directory', 'QuickBooks', 'Accounts',
                       'Choir Attendance', 'Check-In / Check-Out', 'Social Media Feeds', 'Church Settings'):
            self.assertNotIn(hidden, h, f'member must not see "{hidden}"')

    def test_super_admin_sidebar(self):
        h = self.html('super_admin_u')
        for shown in ('Mass Email', 'Audit Log', 'Member Directory', 'QuickBooks', 'Accounts',
                      'Social Media Feeds', 'Check-In / Check-Out', 'Community'):
            self.assertIn(shown, h)

    def test_legacy_admin_role_sees_admin_section(self):
        self.assertIn('Audit Log', self.html('admin_u'))

    def test_add_buttons_follow_roles(self):
        self.assertNotIn('+ Add Event', self.client('member_u').get('/events').get_data(as_text=True))
        self.assertIn('+ Add Event', self.client('events_admin_u').get('/events').get_data(as_text=True))
        self.assertNotIn('+ Assign Duty', self.client('member_u', choir_member=True).get('/roster').get_data(as_text=True))
        self.assertIn('+ Assign Duty', self.client('choir_admin_u').get('/roster').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
