"""Access-control tests: who can reach what, per role.

Run from the project folder:
    python3 -m unittest discover -s tests -v

Safe by design: by default it uses a throwaway SQLite database and ignores
any DATABASE_URL, so it can never touch real church data.

To also check Postgres, point TEST_DATABASE_URL at a DISPOSABLE database whose
name contains "test" (it is wiped at the start of the run), e.g.
    TEST_DATABASE_URL=postgresql://user@localhost/champions_test python3 -m unittest discover -s tests
"""
import os, sys, tempfile, unittest, warnings
from urllib.parse import urlparse

# --- must happen BEFORE the app is imported ---
_pg = os.environ.get('TEST_DATABASE_URL')
if _pg:
    if 'test' not in urlparse(_pg).path.lower():
        raise SystemExit('Refusing to run: TEST_DATABASE_URL must be a throwaway database with "test" in its name.')
    os.environ['DATABASE_URL'] = _pg
else:
    os.environ.pop('DATABASE_URL', None)
_tmp = tempfile.mkdtemp()
os.environ['DATABASE_PATH'] = os.path.join(_tmp, 'test.db')
os.environ.setdefault('SECRET_KEY', 'test-only')
warnings.filterwarnings('ignore')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as m  # noqa: E402

m.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
m.limiter.enabled = False


def _no_network(*args, **kwargs):
    raise OSError('network access is disabled while the tests run')


# The tests must never contact a real mail server or web service. A test that needs to see an email or an API call
# swaps in its own fake (see EmailTestCase) and puts this block back afterwards.
m.smtplib.SMTP = _no_network
m.urllib.request.urlopen = _no_network

SUPER = {'super_admin', 'admin'}                       # 'admin' = legacy name
FIN   = SUPER | {'finance_admin', 'finance'}
COMMS = SUPER | {'events_admin'}                       # mass email + SMS: events admin, NOT finance
CHOIR = SUPER | {'choir_admin'}
ALL_ROLES = ['member', 'super_admin', 'admin', 'finance_admin', 'finance', 'choir_admin',
             'content_admin', 'events_admin', 'children_admin', 'training_admin', 'prayer_admin']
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
    if m.USE_POSTGRES:                       # disposable test DB only (name checked above)
        conn = m._raw_connect()
        cur = conn.cursor()
        cur.execute('DROP SCHEMA public CASCADE')
        cur.execute('CREATE SCHEMA public')
        conn.commit()
        conn.close()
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
        '/email':            (COMMS, False),
        '/settings/sms':     (SUPER, False),     # credentials: super admin only
        '/quickbooks':       (FIN,   False),
        '/admin/users':      (SUPER, False),
        '/children':         (SUPER | {'children_admin'}, False),
        '/members':          (FIN | {'choir_admin'}, False),
        '/qa':               (SUPER | {'events_admin'}, False),
        '/schedule':         (SUPER | {'events_admin'}, False),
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
        ('/email/member/1/toggle', {}, COMMS),
        ('/email/send',    {'subject': 's', 'body': 'b'}, COMMS),
        ('/email/settings', {'smtp_host': 'h', 'smtp_port': 587}, SUPER),
        ('/finance/receipts/send-all', {}, FIN),
        ('/news/add',      {'title': 't', 'body': 'b'}, SUPER | {'content_admin'}),
        ('/finance/donate', {}, FIN),
        ('/finance/import', {}, FIN),
        ('/admin/reset-password/1', {'new_password': 'hacked123'}, SUPER),
        ('/social/refresh', {}, SUPER),
        ('/qa/create',     {'title': 'T'}, SUPER | {'events_admin'}),
        ('/schedule/add',  {'name': 'X', 'day': 'Sunday'}, SUPER | {'events_admin'}),
        ('/schedule/1/edit', {'name': 'X', 'day': 'Sunday'}, SUPER | {'events_admin'}),
        ('/schedule/1/toggle', {}, SUPER | {'events_admin'}),
        ('/schedule/1/delete', {}, SUPER | {'events_admin'}),
        ('/qa/1/close',    {}, SUPER | {'events_admin'}),
        ('/settings/sms',  {}, SUPER),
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

    def test_qa_manage_page_is_for_events_admins(self):
        for r in ALL_ROLES:
            with self.subTest(role=r):
                resp = self.client(r + '_u').get('/qa/1/manage')      # session 1 may not exist; we only check the gate
                self.assertEqual(is_blocked(resp), r not in (SUPER | {'events_admin'}), f'{r}: {resp.status_code}')

    def test_only_events_admin_hosts_live_qa(self):
        n = self.count('qa_sessions')
        self.client('member_u').post('/qa/create', data={'title': 'Nope'})
        self.client('content_admin_u').post('/qa/create', data={'title': 'Nope'})
        self.assertEqual(self.count('qa_sessions'), n)
        self.client('events_admin_u').post('/qa/create', data={'title': 'Sunday Q&A'})
        self.assertEqual(self.count('qa_sessions'), n + 1)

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


class PublicPages(Base):
    def test_signed_out_visitors(self):
        c = m.app.test_client()
        for path in ('/login', '/forgot-password', '/ministries', '/ministries/children', '/ministries/zoe-young-adults',
                     '/contact', '/privacy', '/calendar', '/updates', '/qa/join'):
            with self.subTest(path=path):
                self.assertEqual(c.get(path).status_code, 200)
        self.assertEqual(c.get('/young-adults').status_code, 301)

    def test_ministries_page_links_to_childrens_page(self):
        h = m.app.test_client().get('/ministries').get_data(as_text=True)
        self.assertIn('href="/ministries/children"', h)

    def test_childrens_page_shows_tagged_events(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO events (title,event_date,event_type) VALUES (?,?,?)",
                         ['Kids Fun Day', '2099-05-05', "Children's Ministry"])
        self.assertIn('Kids Fun Day', m.app.test_client().get('/ministries/children').get_data(as_text=True))


class SidebarMatchesAccess(Base):
    def html(self, key, **kw):
        return self.client(key, **kw).get('/').get_data(as_text=True)

    def test_member_sidebar(self):
        h = self.html('member_u')
        for shown in ('Home', 'Community', 'Ministries', 'My Portal', 'Events'):
            self.assertIn(shown, h)
        for hidden in ('Live Q', 'Mass Email', 'Audit Log', 'Member Directory', 'QuickBooks', 'Accounts',
                       'Choir Attendance', 'Check-In / Check-Out', 'Social Media Feeds', 'Church Settings'):
            self.assertNotIn(hidden, h, f'member must not see "{hidden}"')

    def test_live_qa_menu_is_for_events_admins(self):
        self.assertIn('Live Q', self.html('events_admin_u'))
        self.assertIn('Live Q', self.html('super_admin_u'))
        self.assertNotIn('Live Q', self.html('content_admin_u'))

    def test_super_admin_sidebar(self):
        h = self.html('super_admin_u')
        for shown in ('Mass Email', 'Audit Log', 'Member Directory', 'QuickBooks', 'Accounts',
                      'Social Media Feeds', 'Check-In / Check-Out', 'Community'):
            self.assertIn(shown, h)

    def test_communications_menu_is_events_admin_not_finance(self):
        for who, sees in (('events_admin_u', True), ('super_admin_u', True), ('finance_admin_u', False),
                          ('choir_admin_u', False), ('member_u', False)):
            h = self.html(who)
            self.assertEqual('Mass Email' in h, sees, who)
            self.assertEqual('SMS Settings' in h, who in ('super_admin_u',), who)   # credentials page: super admin only
        self.assertIn('QuickBooks', self.html('finance_admin_u'))      # finance keeps its own tools

    def test_legacy_admin_role_sees_admin_section(self):
        self.assertIn('Audit Log', self.html('admin_u'))

    def test_add_buttons_follow_roles(self):
        self.assertNotIn('+ Add Event', self.client('member_u').get('/events').get_data(as_text=True))
        self.assertIn('+ Add Event', self.client('events_admin_u').get('/events').get_data(as_text=True))
        self.assertNotIn('+ Assign Duty', self.client('member_u', choir_member=True).get('/roster').get_data(as_text=True))
        self.assertIn('+ Assign Duty', self.client('choir_admin_u').get('/roster').get_data(as_text=True))


class SecretsStayHidden(Base):
    """Saved SMTP / Twilio secrets are never sent to the browser, only super
    admins can change them, and a blank box on save keeps the saved value."""
    def setUp(self):
        with m.app.app_context():
            m.execute_db("UPDATE sms_settings SET twilio_auth_token='TWILIO-SECRET-123', twilio_account_sid='ACX' WHERE id=1")
            m.execute_db("UPDATE email_settings SET smtp_user='login@smtp-brevo.com', smtp_password='SMTP-SECRET-123' WHERE id=1")

    def stored(self, sql):
        with m.app.app_context():
            row = m.query_db(sql, one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def test_pages_do_not_contain_secrets(self):
        self.assertNotIn('TWILIO-SECRET-123', self.client('super_admin_u').get('/settings/sms').get_data(as_text=True))
        for who in ('events_admin_u', 'super_admin_u'):
            self.assertNotIn('SMTP-SECRET-123', self.client(who).get('/email').get_data(as_text=True))

    def test_events_admin_sends_but_cannot_see_the_settings_form(self):
        ev = self.client('events_admin_u').get('/email').get_data(as_text=True)
        self.assertNotIn('smtpForm', ev)
        self.assertNotIn('login@smtp-brevo.com', ev)
        self.assertIn('smtpForm', self.client('super_admin_u').get('/email').get_data(as_text=True))

    def test_only_super_admin_can_change_credentials(self):
        for who in ('events_admin_u', 'finance_admin_u', 'choir_admin_u', 'content_admin_u', 'member_u'):
            c = self.client(who)
            self.assertTrue(is_blocked(c.post('/settings/sms', data={'twilio_auth_token': 'EVIL'})), who)
            self.assertTrue(is_blocked(c.post('/email/settings', data={'smtp_password': 'EVIL', 'smtp_port': '587'})), who)
        self.assertEqual(self.stored("SELECT smtp_password FROM email_settings WHERE id=1"), 'SMTP-SECRET-123')
        self.assertEqual(self.stored("SELECT twilio_auth_token FROM sms_settings WHERE id=1"), 'TWILIO-SECRET-123')

    def test_blank_password_keeps_saved_value(self):
        c = self.client('super_admin_u')
        c.post('/settings/sms', data={'twilio_account_sid': 'ACX', 'twilio_auth_token': '', 'twilio_phone_number': '+1'})
        self.assertEqual(self.stored("SELECT twilio_auth_token FROM sms_settings WHERE id=1"), 'TWILIO-SECRET-123')
        c.post('/email/settings', data={'smtp_host': 'smtp-relay.brevo.com', 'smtp_port': '587',
                                         'smtp_user': 'login@smtp-brevo.com', 'smtp_password': '', 'sender_name': 'X'})
        self.assertEqual(self.stored("SELECT smtp_password FROM email_settings WHERE id=1"), 'SMTP-SECRET-123')

    def test_new_password_replaces_saved_value(self):
        self.client('super_admin_u').post('/email/settings', data={'smtp_host': 'h', 'smtp_port': '587',
                                          'smtp_user': 'u@x.ca', 'smtp_password': 'NEW-KEY', 'sender_name': 'X'})
        self.assertEqual(self.stored("SELECT smtp_password FROM email_settings WHERE id=1"), 'NEW-KEY')


if __name__ == '__main__':
    unittest.main()
