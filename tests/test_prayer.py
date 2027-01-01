"""Prayer Wall: the privacy promises, moderation, 'I'm praying', and the Prayer Team."""
import unittest

from blueprints import prayer
from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

TEAM = SUPER | {'prayer_admin'}


class PrayerCase(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM prayer_prayed"); m.execute_db("DELETE FROM prayer_requests")
            m.execute_db("UPDATE email_settings SET smtp_user='u@x.ca', smtp_password='pw'")
        self.floor = self.n("SELECT COALESCE(MAX(id),0) FROM audit_log")
        self.sent = []
        self._orig = (m.send_notification_email, prayer._run_in_background)
        m.send_notification_email = lambda to, subj, html: (self.sent.append((to[0] if isinstance(to, list) else to, subj, html)), True)[1]
        prayer._run_in_background = lambda fn, *args: fn(*args)
        self.team_client = self.client('prayer_admin_u')

    def tearDown(self):
        m.send_notification_email, prayer._run_in_background = self._orig

    def assertIn(self, member, container, msg=None):
        if isinstance(container, str):
            if member not in container:
                self.fail(msg or f'{member!r} not found in the page')
        else:
            super().assertIn(member, container, msg)

    def assertNotIn(self, member, container, msg=None):
        if isinstance(container, str):
            if member in container:
                self.fail(msg or f'{member!r} unexpectedly found in the page')
        else:
            super().assertNotIn(member, container, msg)

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def student(self, who):
        return self.client(who, role='member')

    def count(self):
        return self.n("SELECT COUNT(*) FROM prayer_requests")

    def submit(self, who='memberA', body='Please pray for my family', audience='wall', name_mode='first_name', category='', client=None):
        before = self.count()
        (client or self.student(who)).post('/prayer/submit', data={'body': body, 'audience': audience, 'name_mode': name_mode, 'category': category}, follow_redirects=True)
        return self.n("SELECT MAX(id) FROM prayer_requests") if self.count() > before else None

    def review(self, rid, action, note=None):
        data = {'action': action}
        if note is not None:
            data['team_note'] = note
        return self.team_client.post(f'/prayer/{rid}/review', data=data, follow_redirects=True).get_data(as_text=True)

    def page(self, who, path='/prayer'):
        return self.student(who).get(path).get_data(as_text=True)

    def audit_rows(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE id>?", [self.floor])]


class WhereItGoes(PrayerCase):
    def test_a_wall_request_waits_for_approval_then_shows_with_a_first_name_only(self):
        rid = self.submit(body='Healing for my mother')
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'new')
        self.assertNotIn('Healing for my mother', self.page('leaderA'))                          # not on the wall yet
        self.assertIn('Waiting for approval', self.page('memberA'))
        self.assertIn('Healing for my mother', self.team_client.get('/prayer/team').get_data(as_text=True))
        self.review(rid, 'approve')
        wall = self.page('leaderA')
        self.assertIn('Healing for my mother', wall)
        self.assertIn('<strong>memberA</strong>', wall)                                          # first name...
        self.assertNotIn('memberA T', wall)                                                      # ...never the last name
        self.assertIn('On the prayer wall', self.page('memberA'))

    def test_declined_and_taken_down_requests_leave_the_wall(self):
        a, b = self.submit(body='Declined one'), self.submit(body='Taken down later')
        self.review(a, 'decline'); self.review(b, 'approve')
        self.assertIn('Taken down later', self.page('leaderA'))
        self.review(b, 'archive')
        wall = self.page('leaderA')
        self.assertNotIn('Declined one', wall); self.assertNotIn('Taken down later', wall)
        self.review(a, 'reopen')
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", a), 'new')

    def test_private_requests_never_reach_the_wall_or_other_members(self):
        rid = self.submit(body='PRIVATE-MARKER-1', audience='private')
        self.assertIn('Private to the Prayer Team', self.page('memberA'))
        self.assertIn('PRIVATE-MARKER-1', self.team_client.get('/prayer/team').get_data(as_text=True))
        out = self.review(rid, 'approve')
        self.assertIn('be approved right now', out)
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'new')
        for who in ('leaderA', 'outsider', 'member_u'):
            self.assertNotIn('PRIVATE-MARKER-1', self.page(who), who)
        self.assertTrue(self.student('leaderA').post(f'/prayer/{rid}/pray', follow_redirects=True).status_code == 200)
        self.assertEqual(self.n("SELECT COUNT(*) FROM prayer_prayed"), 0)                        # can't pray for something that isn't on the wall
        self.review(rid, 'archive')
        self.assertNotIn('PRIVATE-MARKER-1', self.page('leaderA'))


class HowTheNameIsTreated(PrayerCase):
    def test_anonymous_to_others_hides_the_name_on_the_wall_but_not_from_the_team(self):
        rid = self.submit(body='ANON-MARKER', name_mode='anonymous')
        self.review(rid, 'approve')
        wall = self.page('leaderA')
        self.assertIn('ANON-MARKER', wall); self.assertIn('Anonymous', wall)
        self.assertNotIn('memberA', wall)                                                        # the name appears nowhere on the page
        team = self.team_client.get('/prayer/team').get_data(as_text=True)
        self.assertIn('memberA T', team); self.assertIn('memberA@t.ca', team)
        self.assertIn('shown as Anonymous on the wall', team)

    def test_completely_anonymous_leaves_no_trace_of_who_sent_it(self):
        rid = self.submit(body='HIDDEN-MARKER', name_mode='hidden')
        self.assertIsNotNone(rid)
        self.assertIsNone(self.n("SELECT member_id FROM prayer_requests WHERE id=?", rid))       # nothing links it to a member
        self.assertEqual([r for r in self.audit_rows() if r['action'] == 'PRAYER_SUBMITTED'], [])  # and nothing is written to the audit log
        with m.app.app_context():                                                                # no column of the row holds anyone's identity
            row = dict(m.query_db("SELECT * FROM prayer_requests WHERE id=?", [rid], one=True))
        for value in row.values():
            self.assertNotIn(str(self.mid['memberA']) + '@', str(value))
            self.assertNotIn('memberA', str(value))
        self.assertNotIn('HIDDEN-MARKER', self.page('memberA'))                                  # not under "My requests"
        team = self.team_client.get('/prayer/team').get_data(as_text=True)
        self.assertIn('Completely anonymous', team); self.assertNotIn('memberA@t.ca', team)
        self.review(rid, 'approve')
        wall = self.page('leaderA')
        self.assertIn('HIDDEN-MARKER', wall); self.assertIn('Anonymous', wall); self.assertNotIn('memberA', wall)
        for r in self.audit_rows():                                                              # the team's approval is logged, without any requester or text
            self.assertNotIn('HIDDEN-MARKER', str(r))

    def test_an_unlinked_login_can_only_send_a_completely_anonymous_request(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO users (email,password_hash,first_name,last_name,role) VALUES ('nolink@t.ca','x','No','Link','member')")
            uid = m.query_db("SELECT id FROM users WHERE email='nolink@t.ca'", one=True)['id']
        c = m.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = uid; s['role'] = 'member'; s['name'] = 'x'
        self.assertIsNone(self.submit(client=c, name_mode='first_name'))
        self.assertIsNone(self.submit(client=c, name_mode='anonymous'))
        self.assertIsNotNone(self.submit(client=c, name_mode='hidden', body='From an unlinked login'))
        self.assertIn("isn't linked to a member profile", c.get('/prayer').get_data(as_text=True))


class WhatIsAccepted(PrayerCase):
    def test_validation(self):
        for bad in ({'body': ''}, {'body': 'hi'}, {'body': 'x' * 1001}, {'category': 'Nonsense'}, {'audience': 'public'}, {'name_mode': 'everyone'}, {'audience': ''}):
            kw = {'body': 'Please pray for me'}
            kw.update(bad)
            self.assertIsNone(self.submit(**kw), bad)
        self.assertEqual(self.count(), 0)
        self.assertIsNotNone(self.submit(body='x' * 1000, category='Healing'))

    def test_text_is_escaped_everywhere(self):
        rid = self.submit(body='<script>alert(1)</script> <b>bold</b>')
        self.review(rid, 'approve')
        self.student('memberA').post(f'/prayer/{rid}/answered', data={'answer_note': '<img src=x onerror=alert(2)>'})
        for html in (self.page('leaderA'), self.page('memberA'), self.team_client.get('/prayer/team').get_data(as_text=True)):
            self.assertNotIn('<script>alert(1)</script>', html)
            self.assertNotIn('<img src=x', html)
            self.assertNotIn('<b>bold</b>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', self.page('leaderA'))

    def test_a_person_can_send_only_five_requests_a_day(self):
        c = self.student('memberA')
        for i in range(5):
            self.assertIsNotNone(self.submit(body=f'Request number {i}', client=c))
        self.assertIsNone(self.submit(body='One too many', client=c))
        self.assertIsNotNone(self.submit(who='leaderA', body='Someone else is fine'))

    def test_the_text_never_reaches_the_audit_log_or_the_emails(self):
        secret = 'ZXQ-SECRET-777'
        rid = self.submit(body=f'{secret} my private struggle', audience='private')
        self.review(rid, 'archive', note='spoke to them')
        self.student('memberA').post(f'/prayer/{rid}/answered', data={'answer_note': 'thank God'})
        for r in self.audit_rows():
            self.assertNotIn(secret, str(r))
        for _, subject, html in self.sent:
            self.assertNotIn(secret, subject + html)


class TellingTheTeam(PrayerCase):
    def test_the_prayer_team_is_emailed_without_the_request_text(self):
        self.submit(body='Something personal', audience='private')
        self.assertEqual([to for to, _, _ in self.sent], ['prayer_admin_u@t.ca'])
        subject, html = self.sent[0][1], self.sent[0][2]
        self.assertEqual(subject, 'A prayer request is waiting')
        self.assertIn('/prayer/team', html); self.assertIn('private prayer request', html)
        self.assertNotIn('Something personal', html)
        self.sent.clear()
        self.submit(body='Wall one')
        self.assertIn('waiting for your approval', self.sent[0][2])

    def test_with_nobody_on_the_team_the_super_admins_are_told_and_deleted_accounts_are_skipped(self):
        with m.app.app_context():
            m.execute_db("UPDATE users SET account_status='deleted' WHERE role='prayer_admin'")
        try:
            self.submit(body='Who reads this')
            told = {to for to, _, _ in self.sent}
            self.assertTrue({'super_admin_u@t.ca', 'admin_u@t.ca'} <= told)                        # the super admins (including the seeded default admin)
            self.assertFalse(any('prayer_admin' in to or 'member' in to for to in told))
        finally:
            with m.app.app_context():
                m.execute_db("UPDATE users SET account_status='active' WHERE role='prayer_admin'")

    def test_no_email_is_sent_when_email_is_not_set_up_and_the_request_still_saves(self):
        with m.app.app_context():
            m.execute_db("UPDATE email_settings SET smtp_user=NULL, smtp_password=NULL")
        self.assertIsNotNone(self.submit(body='Still saved'))
        self.assertEqual(self.sent, [])


class Praying(PrayerCase):
    def wall_request(self, body='Pray with me'):
        rid = self.submit(body=body)
        self.review(rid, 'approve')
        return rid

    def test_one_tap_per_person_and_it_can_be_undone(self):
        rid = self.wall_request()
        self.student('leaderA').post(f'/prayer/{rid}/pray'); self.student('leaderA').post(f'/prayer/{rid}/pray')
        self.assertEqual(self.n("SELECT COUNT(*) FROM prayer_prayed"), 0)                        # the second tap took it back
        self.student('leaderA').post(f'/prayer/{rid}/pray'); self.student('outsider').post(f'/prayer/{rid}/pray')
        self.assertEqual(self.n("SELECT COUNT(*) FROM prayer_prayed WHERE request_id=?", rid), 2)
        self.assertIn('2 people are praying', self.page('memberA'))
        self.assertIn("I'm praying ✓", self.page('leaderA'))                                       # you see your own tap...
        self.assertNotIn("I'm praying ✓", self.page('member_u'))                                   # ...and nobody else's

    def test_only_requests_on_the_wall_can_be_prayed_for(self):
        pending, private = self.submit(body='Pending'), self.submit(body='Private', audience='private')
        declined = self.submit(body='Declined'); self.review(declined, 'decline')
        for rid in (pending, private, declined, 999999):
            self.student('leaderA').post(f'/prayer/{rid}/pray')
        self.assertEqual(self.n("SELECT COUNT(*) FROM prayer_prayed"), 0)

    def test_who_prayed_is_never_shown(self):
        rid = self.wall_request()
        self.student('leaderA').post(f'/prayer/{rid}/pray')
        for html in (self.page('memberA'), self.page('outsider'), self.team_client.get('/prayer/team').get_data(as_text=True)):
            self.assertNotIn('leaderA', html)


class OwnersCanActOnTheirOwnRequests(PrayerCase):
    def test_marking_answered_shows_praise_on_the_wall_and_only_the_owner_can(self):
        rid = self.submit(body='Job interview')
        self.review(rid, 'approve')
        self.student('leaderA').post(f'/prayer/{rid}/answered', data={'answer_note': 'not mine'})
        self.assertEqual(self.n("SELECT is_answered FROM prayer_requests WHERE id=?", rid), 0)
        self.student('memberA').post(f'/prayer/{rid}/answered', data={'answer_note': 'x' * 301})
        self.assertEqual(self.n("SELECT is_answered FROM prayer_requests WHERE id=?", rid), 0)
        self.student('memberA').post(f'/prayer/{rid}/answered', data={'answer_note': 'I got the job!'})
        wall = self.page('leaderA')
        self.assertIn('Answered', wall); self.assertIn('I got the job!', wall)

    def test_withdrawing_removes_it_and_only_the_owner_can(self):
        rid = self.submit(body='Withdraw me'); self.review(rid, 'approve')
        self.student('leaderA').post(f'/prayer/{rid}/withdraw')
        self.assertIn('Withdraw me', self.page('leaderA'))
        self.student('memberA').post(f'/prayer/{rid}/withdraw')
        self.assertNotIn('Withdraw me', self.page('leaderA'))
        self.assertNotIn('Withdraw me', self.page('memberA'))

    def test_nobody_can_claim_a_completely_anonymous_request(self):
        rid = self.submit(body='Nobody owns me', name_mode='hidden')
        for who in ('memberA', 'leaderA'):
            self.student(who).post(f'/prayer/{rid}/withdraw'); self.student(who).post(f'/prayer/{rid}/answered', data={'answer_note': 'mine'})
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'new')
        self.assertEqual(self.n("SELECT is_answered FROM prayer_requests WHERE id=?", rid), 0)


class TheTeamAndTheMenus(PrayerCase):
    def test_only_the_prayer_team_and_super_admins_reach_the_team_tools(self):
        rid = self.submit(body='Guard me')
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            self.assertEqual(c.get('/prayer/team').status_code == 200, r in TEAM, r)
            self.assertEqual(c.get('/prayer').status_code, 200, r)                                # everyone signed in can open the wall
            if r not in TEAM:
                self.assertTrue(is_blocked(c.post(f'/prayer/{rid}/review', data={'action': 'approve'})), r)
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'new')
        self.assertEqual(m.app.test_client().get('/prayer').status_code, 302)                     # the wall is never public
        self.assertEqual(m.app.test_client().get('/prayer/team').status_code, 302)

    def test_what_the_team_can_do_and_cannot(self):
        rid = self.submit(body='Transitions')
        self.assertIn('Approved', self.review(rid, 'approve'))
        self.assertIn('right now', self.review(rid, 'approve'))                                   # already approved
        self.assertIn('right now', self.review(rid, 'decline'))
        self.review(rid, 'archive', note='taken down after a request')
        self.assertEqual(self.n("SELECT team_note FROM prayer_requests WHERE id=?", rid), 'taken down after a request')
        self.assertIn('could not be done', self.review(rid, 'explode'))
        self.assertIn('could not be done', self.team_client.post('/prayer/999999/review', data={'action': 'approve'}, follow_redirects=True).get_data(as_text=True))
        self.review(rid, 'reopen', note='n' * 301)
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'archived')   # too-long note: nothing changed
        self.review(rid, 'reopen')
        self.assertEqual(self.n("SELECT status FROM prayer_requests WHERE id=?", rid), 'new')
        actions = [r['detail'] for r in self.audit_rows() if r['action'] == 'PRAYER_REVIEWED']
        self.assertEqual(actions, ['approve: new → approved', 'archive: approved → archived', 'reopen: archived → new'])

    def test_menus_and_home(self):
        self.submit(body='One waiting')
        for who in ('memberA', 'leaderA'):
            h = self.page(who, '/')
            self.assertIn('id="prayer-card"', h)
            self.assertNotIn('Prayer Team', h)
        team = self.team_client.get('/').get_data(as_text=True)
        self.assertIn('Prayer Team (1)', team)
        self.assertIn('1 waiting', team)
        rid = self.n("SELECT MAX(id) FROM prayer_requests")
        self.review(rid, 'approve')
        self.assertIn('1 request to pray for this week', self.page('leaderA', '/'))
        self.assertIn('Prayer Team', self.client('super_admin_u').get('/').get_data(as_text=True))

    def test_the_new_role_can_be_assigned_by_a_super_admin(self):
        uid = self.n("SELECT id FROM users WHERE email='member_u@t.ca'")
        self.client('super_admin_u').post(f'/admin/users/{uid}/role', data={'role': 'prayer_admin'})
        self.assertEqual(self.n("SELECT role FROM users WHERE id=?", uid), 'prayer_admin')
        self.client('super_admin_u').post(f'/admin/users/{uid}/role', data={'role': 'member'})
        self.assertIn('Prayer Team', self.client('super_admin_u').get('/admin/users').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
