"""Fixes from the first tester feedback round:
  * email never hangs a page (timeouts, background signup email, Brevo web API for hosts that block SMTP)
  * the bottom dock follows members onto every page
  * Log out is no longer one tap away in the top bar
  * Home leads with the verse and what's coming up; giving sits at the bottom
"""
import json
import os
import re
import threading
import time
import unittest
import urllib.error

from test_access_control import Base, m, ALL_ROLES


class FakeSMTP:
    connections = []
    sent = []
    fail_for = set()

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        FakeSMTP.connections.append(self)

    def ehlo(self): pass
    def starttls(self): pass
    def login(self, u, p): self.user = u
    def quit(self): pass

    def sendmail(self, sender, to, message):
        if to in FakeSMTP.fail_for:
            raise OSError('simulated failure for ' + to)
        FakeSMTP.sent.append((sender, to, message))


class FakeResponse:
    def read(self): return b'{"messageId":"x"}'
    def __enter__(self): return self
    def __exit__(self, *a): return False


class EmailTestCase(Base):
    def setUp(self):
        self._orig = (m.smtplib.SMTP, m.urllib.request.urlopen)
        self._env = {k: os.environ.get(k) for k in ('BREVO_API_KEY', 'MAIL_FROM_ADDRESS')}
        os.environ.pop('BREVO_API_KEY', None)
        os.environ.pop('MAIL_FROM_ADDRESS', None)
        FakeSMTP.connections, FakeSMTP.sent, FakeSMTP.fail_for = [], [], set()
        self.http_calls = []
        m.smtplib.SMTP = FakeSMTP

        def fake_urlopen(req, timeout=None):
            self.http_calls.append({'url': req.full_url, 'key': req.get_header('Api-key'),
                                    'body': json.loads(req.data.decode()), 'timeout': timeout})
            return FakeResponse()
        m.urllib.request.urlopen = fake_urlopen
        self.set_smtp(user='login@smtp-brevo.com', password='key', host='smtp-relay.brevo.com', port=2525)

    def tearDown(self):
        m.smtplib.SMTP, m.urllib.request.urlopen = self._orig
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def set_smtp(self, user, password, host='smtp.test', port=587):
        with m.app.app_context():
            m.execute_db("UPDATE email_settings SET smtp_host=?, smtp_port=?, smtp_user=?, smtp_password=?, sender_name='Champions Test'",
                         [host, port, user, password])


class EmailNeverHangs(EmailTestCase):
    def test_smtp_connections_have_a_timeout_and_use_the_configured_port(self):
        self.assertTrue(m.send_notification_email(['a@x.ca', 'b@x.ca'], 'Hi', '<p>hi</p>'))
        self.assertEqual(len(FakeSMTP.connections), 2)
        for c in FakeSMTP.connections:
            self.assertEqual(c.timeout, m.SMTP_TIMEOUT)
            self.assertEqual((c.host, c.port), ('smtp-relay.brevo.com', 2525))

    def test_one_bad_address_does_not_stop_the_others(self):
        FakeSMTP.fail_for = {'bad@x.ca'}
        self.assertFalse(m.send_notification_email(['bad@x.ca', 'good@x.ca'], 'Hi', '<p>hi</p>'))
        self.assertEqual([t for _, t, _ in FakeSMTP.sent], ['good@x.ca'])

    def test_from_address_override_still_applies(self):
        os.environ['MAIL_FROM_ADDRESS'] = 'office@church.example'
        m.send_notification_email(['a@x.ca'], 'Hi', '<p>hi</p>')
        sender, _, message = FakeSMTP.sent[0]
        self.assertEqual(sender, 'office@church.example')
        self.assertIn('office@church.example', message)

    def test_nothing_is_attempted_when_email_is_not_set_up(self):
        self.set_smtp(user='', password='')
        self.assertFalse(m.send_notification_email(['a@x.ca'], 'Hi', '<p>hi</p>'))
        self.assertEqual((FakeSMTP.connections, self.http_calls), ([], []))


class BrevoWebApi(EmailTestCase):
    """For hosts that block SMTP ports (Render's free plan): HTTPS API on port 443."""
    def enable_api(self, sender=True):
        os.environ['BREVO_API_KEY'] = 'xkeysib-test'
        if sender:
            os.environ['MAIL_FROM_ADDRESS'] = 'office@church.example'

    def test_one_api_call_per_person_and_smtp_is_never_touched(self):
        self.enable_api()
        self.set_smtp(user='', password='')                         # SMTP login not needed in API mode
        self.assertTrue(m.send_notification_email(['a@x.ca', 'b@x.ca', 'c@x.ca'], 'Subject!', '<b>Body</b>'))
        self.assertEqual(FakeSMTP.connections, [])
        self.assertEqual(len(self.http_calls), 3)
        first = self.http_calls[0]
        self.assertEqual(first['url'], 'https://api.brevo.com/v3/smtp/email')
        self.assertEqual(first['key'], 'xkeysib-test')
        self.assertEqual(first['timeout'], m.SMTP_TIMEOUT)
        self.assertEqual(first['body']['sender']['email'], 'office@church.example')
        self.assertEqual(first['body']['subject'], 'Subject!')
        self.assertEqual(first['body']['htmlContent'], '<b>Body</b>')
        for call, who in zip(self.http_calls, ('a@x.ca', 'b@x.ca', 'c@x.ca')):
            self.assertEqual(call['body']['to'], [{'email': who}])  # nobody sees anyone else's address

    def test_needs_a_verified_sender_address(self):
        self.enable_api(sender=False)
        self.assertFalse(m.send_notification_email(['a@x.ca'], 'Hi', '<p>hi</p>'))
        self.assertEqual(self.http_calls, [])

    def test_a_failing_api_call_returns_false_instead_of_crashing(self):
        self.enable_api()

        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {}, None)
        m.urllib.request.urlopen = boom
        self.assertFalse(m.send_notification_email(['a@x.ca'], 'Hi', '<p>hi</p>'))

    def test_configured_means_api_key_or_smtp_login(self):
        self.set_smtp(user='', password='')
        with m.app.app_context():
            row = m.query_db("SELECT * FROM email_settings LIMIT 1", one=True)
            self.assertFalse(m.email_is_configured(row))
            os.environ['BREVO_API_KEY'] = 'k'
            self.assertTrue(m.email_is_configured(row))

    def test_mass_email_uses_the_api_and_reports_success(self):
        self.enable_api()
        self.set_smtp(user='', password='')
        with m.app.app_context():
            n = m.query_db("SELECT COUNT(*) c FROM members WHERE on_mailing_list=1 AND email IS NOT NULL AND email!=''", one=True)['c']
        self.assertGreater(n, 0)
        r = self.client('events_admin_u').post('/email/send', data={'subject': 'News', 'body': 'Hello all', 'target': 'all'},
                                               follow_redirects=True)
        self.assertEqual(len(self.http_calls), n)
        self.assertEqual(FakeSMTP.connections, [])
        self.assertTrue(all(len(c['body']['to']) == 1 for c in self.http_calls))
        self.assertIn('Email sent to', r.get_data(as_text=True))

    def test_mass_email_over_smtp_uses_timeouts(self):
        r = self.client('events_admin_u').post('/email/send', data={'subject': 'News', 'body': 'Hello all', 'target': 'all'})
        self.assertGreater(len(FakeSMTP.connections), 0)
        self.assertTrue(all(c.timeout == m.SMTP_TIMEOUT for c in FakeSMTP.connections))

    def test_receipts_check_uses_the_same_definition_of_configured(self):
        self.set_smtp(user='', password='')
        txt = self.client('finance_admin_u').post('/finance/receipts/send-all', data={'year': '2030'}, follow_redirects=True).get_data(as_text=True)
        self.assertIn('not set up yet', txt)
        os.environ['BREVO_API_KEY'] = 'k'
        txt = self.client('finance_admin_u').post('/finance/receipts/send-all', data={'year': '2030'}, follow_redirects=True).get_data(as_text=True)
        self.assertNotIn('not set up yet', txt)


class SignupDoesNotWait(EmailTestCase):
    def test_signup_returns_at_once_even_if_the_mail_server_is_slow(self):
        calls = []

        def slow_send(to_emails, subject, html):
            time.sleep(1.5)
            calls.append((to_emails, subject))
            return True
        original = m.send_notification_email
        m.send_notification_email = slow_send
        try:
            t0 = time.monotonic()
            r = m.app.test_client().post('/signup', data={'first_name': 'Nia', 'last_name': 'Tester', 'email': 'nia@t.ca',
                                                          'phone': '', 'password': 'secret123'})
            elapsed = time.monotonic() - t0
            self.assertEqual(r.status_code, 302)
            self.assertTrue(r.headers['Location'].endswith('/login'))
            self.assertLess(elapsed, 1.0, f'signup took {elapsed:.2f}s: it is still waiting for email')
            with m.app.app_context():
                self.assertIsNotNone(m.query_db("SELECT id FROM users WHERE email='nia@t.ca'", one=True))
            time.sleep(2.2)                                           # ...and the email still goes out afterwards
            self.assertEqual(len(calls), 1)
            self.assertIn('New member joined: Nia Tester', calls[0][1])
            self.assertIn('super_admin_u@t.ca', calls[0][0])
        finally:
            m.send_notification_email = original

    def test_signup_button_cannot_be_double_tapped(self):
        h = m.app.test_client().get('/signup').get_data(as_text=True)
        self.assertIn('Creating your account', h)
        self.assertIn('btn.disabled = true', h)
        self.assertIn('pageshow', h)                                  # re-enabled if Safari restores the page


class DockOnEveryPage(Base):
    def standalone_paths(self):
        with m.app.test_request_context():
            from flask import url_for
            give = url_for('giving.give_page')
        return ['/contact', '/ministries', '/ministries/children', '/ministries/zoe-young-adults', '/ministries/teenagers',
                '/ministries/men-of-valour', '/ministries/women-of-zion', '/ministries/prayer-band',
                '/privacy', '/calendar', '/updates', give]

    def test_signed_in_members_keep_the_dock(self):
        with m.app.test_request_context():
            from flask import url_for
            links = [url_for(e) for e in ('dashboard', 'fellowship_index', 'events', 'news', 'member_portal')]
        c = self.client('member_u')
        for path in self.standalone_paths():
            with self.subTest(path=path):
                h = c.get(path).get_data(as_text=True)
                self.assertEqual(h.count('class="bottom-nav"'), 1, 'dock missing or duplicated')
                for link in links:
                    self.assertIn(f'href="{link}"', h)

    def test_signed_out_visitors_do_not_get_a_member_dock(self):
        c = m.app.test_client()
        for path in self.standalone_paths() + ['/login', '/signup', '/forgot-password']:
            with self.subTest(path=path):
                self.assertNotIn('class="bottom-nav"', c.get(path).get_data(as_text=True))

    def test_normal_app_pages_still_have_exactly_one_dock(self):
        c = self.client('member_u')
        for path in ('/', '/events', '/news', '/portal', '/fellowship'):
            with self.subTest(path=path):
                self.assertEqual(c.get(path).get_data(as_text=True).count('class="bottom-nav"'), 1)


class LogOutIsNotInTheTopBar(Base):
    def test_top_bar_has_no_logout_but_menu_and_profile_do(self):
        for who in ('member_u', 'super_admin_u', 'events_admin_u'):
            with self.subTest(who=who):
                h = self.client(who).get('/').get_data(as_text=True)
                header = re.search(r'<header class="topbar">.*?</header>', h, re.S).group(0)
                self.assertNotIn('/logout', header)
                aside = re.search(r'<aside.*?</aside>', h, re.S).group(0)
                self.assertIn('href="/logout"', aside)
                self.assertIn('confirm(', aside)
        p = self.client('member_u').get('/portal').get_data(as_text=True)
        self.assertIn('href="/logout"', p)
        self.assertIn('Log Out', p)

    def test_logging_out_still_works(self):
        c = self.client('member_u')
        self.assertEqual(c.get('/logout').status_code, 302)
        self.assertEqual(c.get('/').status_code, 302)                 # signed out: sent to login


class HomeLeadsWithWhatMatters(Base):
    def home(self, who='memberA'):
        return self.client(who, role='member').get('/').get_data(as_text=True)

    def setUp(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO events (title,event_date,start_time,location,event_type) VALUES (?,?,?,?,?)",
                         ['Harvest Night', '2098-06-01', '6:00 PM', 'Main Hall', 'Service'])

    def test_order_verse_then_coming_up_then_giving_last(self):
        h = self.home()
        order = [h.index(x) for x in ('id="home-verse"', 'id="home-next-up"', 'My Upcoming Duties', 'id="home-giving"')]
        self.assertEqual(order, sorted(order), order)
        self.assertEqual(h.count('Verse of the Day'), 1)              # moved, not duplicated

    def test_coming_up_lists_the_next_events(self):
        h = self.home()
        self.assertIn('Harvest Night', h)
        self.assertIn('Main Hall', h)

    def test_giving_is_one_quiet_card_not_two_big_tiles(self):
        h = self.home()
        for gone in ('My Giving This Year', 'My Total Contributions', 'My Recent Giving'):
            self.assertNotIn(gone, h)
        self.assertIn('This year: $', h)
        self.assertIn('Full History', h)

    def test_serving_card_still_comes_before_the_verse_when_present(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM service_assignments"); m.execute_db("DELETE FROM service_items"); m.execute_db("DELETE FROM service_plans")
        a = self.client('events_admin_u')
        a.post('/service/new', data={'title': 'Home Test', 'service_date': '2098-05-05'})
        with m.app.app_context():
            pid = m.query_db("SELECT MAX(id) i FROM service_plans", one=True)['i']
        a.post(f'/service/{pid}/items/add', data={'title': 'Welcome', 'member_ids': [str(self.mid['memberA'])]})
        a.post(f'/service/{pid}/publish')
        h = self.home()
        self.assertTrue(h.index('id="my-service-parts"') < h.index('id="home-verse"') < h.index('id="home-next-up"'))

    def test_super_admin_dashboard_is_unchanged_and_keeps_its_verse(self):
        h = self.client('super_admin_u').get('/').get_data(as_text=True)
        self.assertEqual(h.count('Verse of the Day'), 1)
        self.assertNotIn('id="home-giving"', h)                      # the member layout is not used for admins' command centre
        self.assertNotIn('id="home-next-up"', h)

    def test_every_role_can_still_open_home(self):
        for r in ALL_ROLES:
            with self.subTest(role=r):
                self.assertEqual(self.client(r + '_u').get('/').status_code, 200)


if __name__ == '__main__':
    unittest.main()
