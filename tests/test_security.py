"""Security hardening: password storage, sign-in protections, live session checks, headers, CSRF, redirects."""
import hashlib
import re
import unittest
from datetime import timedelta

from flask import Flask, request

import passwords
from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER


def legacy_hash(pw):
    return hashlib.sha256(pw.encode()).hexdigest()


# ───────────────────────────── the password module on its own ─────────────────────────────
class PasswordModule(unittest.TestCase):
    def test_new_hashes_are_salted_and_verify(self):
        a, b = passwords.hash_password('Correct-Horse-1'), passwords.hash_password('Correct-Horse-1')
        self.assertTrue(a.startswith(('scrypt:', 'pbkdf2:')))
        self.assertNotEqual(a, b)                                           # same password, different salt
        self.assertTrue(passwords.verify_password(a, 'Correct-Horse-1'))
        self.assertFalse(passwords.verify_password(a, 'correct-horse-1'))
        self.assertFalse(passwords.verify_password(a, ''))

    def test_old_unsalted_hashes_still_work_and_are_recognised(self):
        old = legacy_hash('oldpass99')
        self.assertTrue(passwords.is_legacy_hash(old))
        self.assertTrue(passwords.verify_password(old, 'oldpass99'))
        self.assertFalse(passwords.verify_password(old, 'oldpass98'))
        self.assertFalse(passwords.is_legacy_hash(passwords.hash_password('x' * 10)))

    def test_junk_never_verifies(self):
        for stored in (None, '', 'scrypt:garbage', 'pbkdf2:sha256:1$bad$data', 'plaintext'):
            self.assertFalse(passwords.verify_password(stored, 'anything'), stored)
        self.assertFalse(passwords.verify_password(passwords.DUMMY_HASH, 'a' * 5000))
        self.assertFalse(passwords.verify_password(passwords.hash_password('abcdefgh'), None))

    def test_password_rules(self):
        good = ['GoodOne88!', 'a long sentence works too', 'Zebra-Lamp-42']
        for pw in good:
            self.assertIsNone(passwords.validate_new_password(pw, 'me@x.ca'), pw)
        for bad in ('short', '1234567', 'password', 'Password', 'PASSWORD123', '12345678', 'aaaaaaaa', 'church123', 'Champions',
                    'x' * 129, '', None, 'me@x.ca-ish'[:0]):
            self.assertIsNotNone(passwords.validate_new_password(bad, 'me@x.ca'), repr(bad))
        self.assertIsNotNone(passwords.validate_new_password('longname.person@x.ca', 'longname.person@x.ca'))
        self.assertIsNotNone(passwords.validate_new_password('longname', 'longname@x.ca'))


# ───────────────────────────── signing in ─────────────────────────────
class SignIn(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM login_failures")
            m.execute_db("DELETE FROM users WHERE email LIKE ?", ['sec_%'])
        self.floor = self.n("SELECT COALESCE(MAX(id),0) FROM audit_log")

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def make(self, email, password, legacy=False, role='member', status='active'):
        with m.app.app_context():
            m.execute_db("INSERT INTO users (email,password_hash,first_name,last_name,role,account_status) VALUES (?,?,?,?,?,?)",
                         [email, legacy_hash(password) if legacy else passwords.hash_password(password), 'Sec', 'Tester', role, status])

    def login(self, client, email, password):
        return client.post('/login', data={'email': email, 'password': password}, follow_redirects=False)

    def stored(self, email):
        return self.n("SELECT password_hash FROM users WHERE email=?", email)

    def test_signup_stores_a_salted_hash(self):
        for email in ('sec_a@t.ca', 'sec_b@t.ca'):
            m.app.test_client().post('/signup', data={'first_name': 'S', 'last_name': 'T', 'email': email, 'password': 'Shared-Pass-77'})
        a, b = self.stored('sec_a@t.ca'), self.stored('sec_b@t.ca')
        self.assertTrue(a.startswith(('scrypt:', 'pbkdf2:')))
        self.assertNotEqual(a, b)

    def test_an_old_password_still_works_and_is_upgraded_on_sign_in(self):
        self.make('sec_old@t.ca', 'oldpass99', legacy=True)
        self.assertTrue(passwords.is_legacy_hash(self.stored('sec_old@t.ca')))
        self.assertEqual(self.login(m.app.test_client(), 'sec_old@t.ca', 'oldpass99').status_code, 302)
        self.assertFalse(passwords.is_legacy_hash(self.stored('sec_old@t.ca')))               # upgraded
        self.assertEqual(self.login(m.app.test_client(), 'sec_old@t.ca', 'oldpass99').status_code, 302)   # still signs in
        self.assertEqual(self.login(m.app.test_client(), 'sec_old@t.ca', 'oldpass98').status_code, 200)   # wrong one doesn't

    def test_every_kind_of_failure_looks_the_same(self):
        self.make('sec_real@t.ca', 'RealPass-123'); self.make('sec_gone@t.ca', 'RealPass-123', status='deleted')
        texts = set()
        for email, pw in (('sec_real@t.ca', 'wrong-pass-1'), ('nobody@t.ca', 'wrong-pass-1'), ('sec_gone@t.ca', 'RealPass-123'), ('', ''), ('SEC_REAL@T.CA ', 'nope')):
            r = self.login(m.app.test_client(), email, pw)
            self.assertEqual(r.status_code, 200, email)
            texts.add(tuple(re.findall(r'flash flash-\w+"[^>]*>\s*([^<]+?)\s*<', r.get_data(as_text=True))))
        self.assertEqual(len(texts), 1, texts)
        self.assertIn('Invalid email or password.', next(iter(texts)))

    def test_signing_in_starts_a_fresh_session(self):
        self.make('sec_fix@t.ca', 'FixPass-12345')
        c = m.app.test_client()
        with c.session_transaction() as s:
            s['planted_by_attacker'] = 'x'
        self.assertEqual(self.login(c, 'sec_fix@t.ca', 'FixPass-12345').status_code, 302)
        with c.session_transaction() as s:
            self.assertNotIn('planted_by_attacker', s)
            self.assertIn('user_id', s)

    def test_cookie_flags_and_expiry(self):
        self.make('sec_ck@t.ca', 'CookiePass-123')
        r = self.login(m.app.test_client(), 'sec_ck@t.ca', 'CookiePass-123')
        cookie = r.headers.get('Set-Cookie', '')
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        self.assertIn('Expires=', cookie)                                          # a 14-day sign-in, not forever
        self.assertEqual(m.app.config['PERMANENT_SESSION_LIFETIME'], timedelta(days=14))
        m.app.config['SESSION_COOKIE_SECURE'] = True
        try:
            self.assertIn('Secure', self.login(m.app.test_client(), 'sec_ck@t.ca', 'CookiePass-123').headers.get('Set-Cookie', ''))
        finally:
            m.app.config['SESSION_COOKIE_SECURE'] = False

    def test_too_many_wrong_passwords_pause_that_email_only(self):
        self.make('sec_lock@t.ca', 'LockPass-12345'); self.make('sec_other@t.ca', 'OtherPass-12345')
        for _ in range(m.LOGIN_LOCK_THRESHOLD):
            self.login(m.app.test_client(), 'sec_lock@t.ca', 'wrong-guess')
        r = self.login(m.app.test_client(), 'sec_lock@t.ca', 'LockPass-12345')              # even the RIGHT password is refused now
        self.assertEqual(r.status_code, 200)
        self.assertIn('Too many sign-in attempts', r.get_data(as_text=True))
        self.assertEqual(self.login(m.app.test_client(), 'sec_other@t.ca', 'OtherPass-12345').status_code, 302)   # others unaffected
        with m.app.app_context():                                                          # ...until the window passes
            m.execute_db("UPDATE login_failures SET failed_at=?", ['2000-01-01 00:00:00'])
        self.assertEqual(self.login(m.app.test_client(), 'sec_lock@t.ca', 'LockPass-12345').status_code, 302)
        self.assertEqual(self.n("SELECT COUNT(*) FROM login_failures WHERE email='sec_lock@t.ca'"), 0)    # a good sign-in clears the count

    def test_lockout_is_logged_once_and_junk_emails_do_not_pile_up(self):
        for _ in range(m.LOGIN_LOCK_THRESHOLD + 3):
            self.login(m.app.test_client(), 'sec_nobody@t.ca', 'wrong-guess')
        with m.app.app_context():
            logged = [r for r in m.query_db("SELECT * FROM audit_log WHERE action='LOGIN_LOCKED' AND id>?", [self.floor])]
        self.assertEqual(len(logged), 1)
        self.login(m.app.test_client(), '', 'x')                                           # an empty email isn't recorded
        with m.app.app_context():
            m.execute_db("INSERT INTO login_failures (email, failed_at) VALUES ('old@x.ca','2000-01-01 00:00:00')")
        self.login(m.app.test_client(), 'sec_nobody2@t.ca', 'wrong-guess')                 # recording a failure also clears old rows
        self.assertEqual(self.n("SELECT COUNT(*) FROM login_failures WHERE email='old@x.ca'"), 0)

    def test_the_published_default_admin_password_still_forces_a_change(self):
        with m.app.app_context():
            m.execute_db("UPDATE users SET password_hash=? WHERE email='admin@championschoir.ca'", [passwords.hash_password('admin123')])
        c = m.app.test_client()
        r = self.login(c, 'admin@championschoir.ca', 'admin123')
        self.assertEqual(r.status_code, 302)
        with c.session_transaction() as s:
            self.assertTrue(s.get('force_password_change'))
        self.assertEqual(c.get('/').status_code, 302)                                      # locked to the settings page until rotated


# ───────────────────────────── password rules in every place a password is set ─────────────────────────────
class PasswordRulesEverywhere(SignIn):
    WEAK = ('short', 'password', 'Password1'[:0] or 'church123', '12345678')

    def test_signup_refuses_weak_passwords(self):
        before = self.n("SELECT COUNT(*) FROM users")
        for i, pw in enumerate(self.WEAK):
            r = m.app.test_client().post('/signup', data={'first_name': 'S', 'last_name': 'T', 'email': f'sec_w{i}@t.ca', 'password': pw})
            self.assertEqual(r.status_code, 200)
        self.assertEqual(self.n("SELECT COUNT(*) FROM users"), before)
        m.app.test_client().post('/signup', data={'first_name': 'S', 'last_name': 'T', 'email': 'sec_ok@t.ca', 'password': 'Fine-Pass-2027'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM users"), before + 1)

    def test_change_password(self):
        self.make('sec_chg@t.ca', 'OldPass-12345')
        c = m.app.test_client(); self.login(c, 'sec_chg@t.ca', 'OldPass-12345')
        for data in ({'current_password': 'wrong', 'new_password': 'NewPass-12345', 'confirm_password': 'NewPass-12345'},
                     {'current_password': 'OldPass-12345', 'new_password': 'password', 'confirm_password': 'password'},
                     {'current_password': 'OldPass-12345', 'new_password': 'NewPass-12345', 'confirm_password': 'different-1'}):
            c.post('/profile/change-password', data=data)
        self.assertTrue(passwords.verify_password(self.stored('sec_chg@t.ca'), 'OldPass-12345'))      # nothing changed
        c.post('/profile/change-password', data={'current_password': 'OldPass-12345', 'new_password': 'NewPass-12345', 'confirm_password': 'NewPass-12345'})
        self.assertTrue(passwords.verify_password(self.stored('sec_chg@t.ca'), 'NewPass-12345'))
        self.assertEqual(c.get('/').status_code, 200)                                                 # still signed in on this device

    def test_super_admin_resets(self):
        self.make('sec_adm@t.ca', 'Original-Pass-1'); uid = self.n("SELECT id FROM users WHERE email='sec_adm@t.ca'")
        sa = self.client('super_admin_u')
        for path in (f'/admin/reset-password/{uid}', f'/admin/users/{uid}/reset-password'):
            sa.post(path, data={'new_password': 'password'})
            self.assertTrue(passwords.verify_password(self.stored('sec_adm@t.ca'), 'Original-Pass-1'), path)
        sa.post(f'/admin/reset-password/{uid}', data={'new_password': 'Admin-Set-Pass-9'})
        self.assertTrue(passwords.verify_password(self.stored('sec_adm@t.ca'), 'Admin-Set-Pass-9'))
        self.assertIn('PASSWORD_RESET_BY_ADMIN', [r['action'] for r in self._audit()])

    def _audit(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT action FROM audit_log WHERE id>?", [self.floor])]

    def test_emailed_reset_link_follows_the_rules(self):
        self.make('sec_rs@t.ca', 'Before-Reset-1'); uid = self.n("SELECT id FROM users WHERE email='sec_rs@t.ca'")
        with m.app.app_context():
            m.execute_db("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?,?,?)",
                         [uid, m._hash_reset_token('tok123'), (m._utcnow() + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')])
        c = m.app.test_client()
        c.post('/reset-password/tok123', data={'new_password': 'qwertyuiop', 'confirm_password': 'qwertyuiop'})
        self.assertTrue(passwords.verify_password(self.stored('sec_rs@t.ca'), 'Before-Reset-1'))
        c.post('/reset-password/tok123', data={'new_password': 'After-Reset-22', 'confirm_password': 'After-Reset-22'})
        self.assertTrue(passwords.verify_password(self.stored('sec_rs@t.ca'), 'After-Reset-22'))


# ───────────────────────────── role / account / password changes take effect at once ─────────────────────────────
class LiveSession(SignIn):
    def test_removing_a_role_takes_effect_on_the_next_click(self):
        self.make('sec_fin@t.ca', 'FinPass-123456', role='finance_admin')
        c = m.app.test_client(); self.login(c, 'sec_fin@t.ca', 'FinPass-123456')
        self.assertEqual(c.get('/receipts').status_code, 200)
        with m.app.app_context():
            m.execute_db("UPDATE users SET role='member' WHERE email='sec_fin@t.ca'")
        self.assertTrue(is_blocked(c.get('/receipts')))                                    # no need to sign out first
        self.assertTrue(is_blocked(c.post('/finance/donate', data={'amount': '5'})))
        with m.app.app_context():
            m.execute_db("UPDATE users SET role='finance_admin' WHERE email='sec_fin@t.ca'")
        self.assertEqual(c.get('/receipts').status_code, 200)                              # and a promotion works at once too

    def test_a_deleted_account_is_signed_out_immediately(self):
        self.make('sec_del@t.ca', 'DelPass-123456')
        c = m.app.test_client(); self.login(c, 'sec_del@t.ca', 'DelPass-123456')
        self.assertEqual(c.get('/').status_code, 200)
        with m.app.app_context():
            m.execute_db("UPDATE users SET account_status='deleted' WHERE email='sec_del@t.ca'")
        r = c.get('/')
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers['Location'].endswith('/login'))
        with c.session_transaction() as s:
            self.assertNotIn('user_id', s)

    def test_changing_a_password_signs_out_the_other_devices(self):
        self.make('sec_two@t.ca', 'TwoDevice-Pass-1')
        phone, laptop = m.app.test_client(), m.app.test_client()
        self.login(phone, 'sec_two@t.ca', 'TwoDevice-Pass-1'); self.login(laptop, 'sec_two@t.ca', 'TwoDevice-Pass-1')
        phone.post('/profile/change-password', data={'current_password': 'TwoDevice-Pass-1', 'new_password': 'TwoDevice-Pass-2', 'confirm_password': 'TwoDevice-Pass-2'})
        self.assertEqual(phone.get('/').status_code, 200)                                  # the device that changed it stays in
        r = laptop.get('/')
        self.assertEqual(r.status_code, 302)                                               # the other one must sign in again
        self.assertTrue(r.headers['Location'].endswith('/login'))

    def test_an_admin_or_emailed_reset_signs_the_person_out_everywhere(self):
        self.make('sec_kick@t.ca', 'Kick-Pass-12345'); uid = self.n("SELECT id FROM users WHERE email='sec_kick@t.ca'")
        c = m.app.test_client(); self.login(c, 'sec_kick@t.ca', 'Kick-Pass-12345')
        self.assertEqual(c.get('/').status_code, 200)
        self.client('super_admin_u').post(f'/admin/reset-password/{uid}', data={'new_password': 'Reset-By-Admin-7'})
        self.assertEqual(c.get('/').status_code, 302)

    def test_sessions_from_before_this_check_existed_survive_and_adopt_a_stamp(self):
        self.make('sec_legacy@t.ca', 'LegacySess-123'); uid = self.n("SELECT id FROM users WHERE email='sec_legacy@t.ca'")
        c = m.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = uid; s['role'] = 'member'; s['name'] = 'x'                      # no pw_stamp, like an old cookie
        self.assertEqual(c.get('/').status_code, 200)
        with c.session_transaction() as s:
            self.assertIn('pw_stamp', s)

    def test_a_name_change_shows_without_signing_in_again(self):
        self.make('sec_nm@t.ca', 'NamePass-12345')
        c = m.app.test_client(); self.login(c, 'sec_nm@t.ca', 'NamePass-12345')
        with m.app.app_context():
            m.execute_db("UPDATE users SET first_name='Renamed' WHERE email='sec_nm@t.ca'")
        c.get('/')
        with c.session_transaction() as s:
            self.assertEqual(s['name'], 'Renamed Tester')

    def test_every_role_still_opens_home(self):
        for r in ALL_ROLES:
            self.assertEqual(self.client(r + '_u').get('/').status_code, 200, r)


# ───────────────────────────── headers ─────────────────────────────
class Headers(Base):
    def test_every_response_carries_the_protective_headers(self):
        for client, path in ((m.app.test_client(), '/login'), (m.app.test_client(), '/contact'), (self.client('member_u'), '/'), (self.client('super_admin_u'), '/admin/users')):
            h = client.get(path).headers
            self.assertEqual(h['X-Content-Type-Options'], 'nosniff', path)
            self.assertEqual(h['X-Frame-Options'], 'SAMEORIGIN', path)
            self.assertEqual(h['Referrer-Policy'], 'strict-origin-when-cross-origin', path)
            self.assertIn("frame-ancestors 'self'", h['Content-Security-Policy'], path)
            self.assertIn("object-src 'none'", h['Content-Security-Policy'], path)
            self.assertIn('camera=()', h['Permissions-Policy'], path)

    def test_https_tells_browsers_to_stay_on_https(self):
        self.assertIn('max-age=', m.app.test_client().get('/login', base_url='https://localhost').headers.get('Strict-Transport-Security', ''))
        self.assertNotIn('Strict-Transport-Security', m.app.test_client().get('/login').headers)          # plain http: not sent

    def test_private_pages_are_never_cached_public_ones_and_files_are(self):
        self.assertIn('no-store', self.client('member_u').get('/').headers['Cache-Control'])
        self.assertIn('no-store', self.client('member_u').get('/finance').headers['Cache-Control'])
        self.assertNotIn('no-store', m.app.test_client().get('/login').headers.get('Cache-Control', ''))
        self.assertNotIn('no-store', self.client('member_u').get('/static/css/style.css').headers.get('Cache-Control', ''))


# ───────────────────────────── proxy + settings ─────────────────────────────
class HostSettings(unittest.TestCase):
    def test_when_the_proxy_and_secure_cookie_settings_switch_on(self):
        self.assertTrue(m._trust_proxy({'RENDER': 'true'}))
        self.assertTrue(m._trust_proxy({'TRUST_PROXY': '1'}))
        self.assertFalse(m._trust_proxy({}))
        self.assertTrue(m._secure_cookies({'RENDER': 'true'}))
        self.assertTrue(m._secure_cookies({'SECURE_COOKIES': '1'}))
        self.assertFalse(m._secure_cookies({}))

    def test_with_the_proxy_setting_the_real_visitor_ip_is_seen(self):
        from werkzeug.middleware.proxy_fix import ProxyFix

        def build(wrapped):
            app = Flask(__name__)

            @app.route('/ip')
            def ip():
                return request.remote_addr + '|' + request.scheme
            if wrapped:
                app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)       # exactly what app.py does on Render
            return app.test_client()
        headers = {'X-Forwarded-For': '203.0.113.9', 'X-Forwarded-Proto': 'https'}
        self.assertEqual(build(True).get('/ip', headers=headers).get_data(as_text=True), '203.0.113.9|https')
        self.assertEqual(build(False).get('/ip', headers=headers).get_data(as_text=True), '127.0.0.1|http')     # ignored without it
        spoof = {'X-Forwarded-For': '6.6.6.6, 203.0.113.9'}
        self.assertEqual(build(True).get('/ip', headers=spoof).get_data(as_text=True).split('|')[0], '203.0.113.9')   # an extra fake hop is ignored

    def test_the_app_is_configured_safely(self):
        self.assertTrue(m.app.config['SESSION_COOKIE_HTTPONLY'])
        self.assertEqual(m.app.config['SESSION_COOKIE_SAMESITE'], 'Lax')

    def test_the_dev_server_is_private_by_default(self):
        src = open(m.__file__, encoding='utf-8').read()
        self.assertIn("debug=os.environ.get('FLASK_DEBUG') == '1'", src)
        self.assertIn("host=os.environ.get('HOST', '127.0.0.1')", src)
        self.assertNotIn("debug=True", src)


# ───────────────────────────── CSRF and redirects ─────────────────────────────
class CsrfAndRedirects(Base):
    def setUp(self):
        self.events = self.client('events_admin_u')
        self.events.post('/qa/create', data={'title': 'Security Q&A'})
        with m.app.app_context():
            self.sid = m.query_db("SELECT MAX(id) i FROM qa_sessions", one=True)['i']
            m.execute_db("INSERT INTO qa_questions (session_id, question_text, status) VALUES (?,?,'visible')", [self.sid, 'A question?'])
            self.qid = m.query_db("SELECT MAX(id) i FROM qa_questions", one=True)['i']

    def with_csrf(self):
        class Ctx:
            def __enter__(s):
                m.app.config['WTF_CSRF_ENABLED'] = True
            def __exit__(s, *a):
                m.app.config['WTF_CSRF_ENABLED'] = False
        return Ctx()

    def test_login_and_moderation_need_a_token(self):
        with self.with_csrf():
            self.assertEqual(m.app.test_client().post('/login', data={'email': 'a@b.c', 'password': 'x'}).status_code, 400)
            c = self.client('events_admin_u')
            self.assertEqual(c.post(f'/qa/question/{self.qid}/action', data={'action': 'hide'}).status_code, 400)   # used to be exempt
            page = c.get(f'/qa/{self.sid}/manage').get_data(as_text=True)
            token = re.search(r"'X-CSRFToken': '([^']+)'", page).group(1)
            r = c.post(f'/qa/question/{self.qid}/action', data={'action': 'hide'}, headers={'X-CSRFToken': token})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()['ok'])
        with m.app.app_context():
            self.assertEqual(m.query_db("SELECT status s FROM qa_questions WHERE id=?", [self.qid], one=True)['s'], 'hidden')

    def test_the_public_by_design_calls_still_work_without_a_token(self):
        import json
        with self.with_csrf():
            r = m.app.test_client().post('/api/faq-bot', data=json.dumps({'message': 'where are you located'}), content_type='application/json')
            self.assertEqual(r.status_code, 200)

    def test_back_links_only_go_to_this_site(self):
        c = self.client('events_admin_u')
        mid = self.mid['memberA']
        evil = c.post(f'/email/member/{mid}/toggle', headers={'Referer': 'https://evil.example/phish'})
        self.assertNotIn('evil.example', evil.headers['Location'])
        for nasty in ('javascript:alert(1)', '//evil.example/x', 'https://localhost.evil.example/x'):
            self.assertNotIn('evil', c.post(f'/email/member/{mid}/toggle', headers={'Referer': nasty}).headers['Location'], nasty)
        good = c.post(f'/email/member/{mid}/toggle', headers={'Referer': 'http://localhost/email'})
        self.assertEqual(good.headers['Location'], 'http://localhost/email')
        tr = self.client('training_admin_u')
        tr.post('/training/courses/add', data={'name': 'Redirect Test Class'})
        cid = self.n_("SELECT MAX(id) FROM training_courses")
        tr.post(f'/training/courses/{cid}/cohorts/add', data={'name': 'RT', 'registration_open': 'on'})
        kid = self.n_("SELECT MAX(id) FROM training_cohorts")
        with m.app.app_context():
            m.execute_db("INSERT INTO training_registrations (cohort_id, member_id, status) VALUES (?,?,'requested')", [kid, self.mid['memberA']])
        rid = self.n_("SELECT MAX(id) FROM training_registrations")
        r = tr.post(f'/training/registrations/{rid}/status', data={'status': 'registered'}, headers={'Referer': 'https://evil.example/x'})
        self.assertNotIn('evil.example', r.headers['Location'])

    def n_(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]


if __name__ == '__main__':
    unittest.main()
