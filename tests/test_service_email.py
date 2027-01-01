"""Emailing the people who are serving when an order of service is published."""
import re
import unittest
from datetime import date, timedelta

from blueprints import service
from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

EVENTS = SUPER | {'events_admin'}
FUTURE = '2098-05-05'


class ServiceEmailCase(Base):
    def setUp(self):
        with m.app.app_context():
            for t in ('service_assignments', 'service_items', 'service_plans'):
                m.execute_db(f"DELETE FROM {t}")
            m.execute_db("UPDATE email_settings SET smtp_user='u@x.ca', smtp_password='pw'")          # "email is set up"
            for who in ('memberA', 'leaderA', 'outsider'):
                m.execute_db("UPDATE members SET email=? WHERE id=?", [f'{who}@t.ca', self.mid[who]])
        self.sent = []
        self._orig = (m.send_notification_email, service._run_in_background)
        m.send_notification_email = lambda to, subj, html: (self.sent.append((to[0] if isinstance(to, list) else to, subj, html)), True)[1]
        service._run_in_background = lambda fn, *args: fn(*args)                                      # no thread: run right now
        self.admin = self.client('events_admin_u')

    def tearDown(self):
        m.send_notification_email, service._run_in_background = self._orig

    # short failure messages instead of dumping a whole page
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

    def plan(self, title='Sunday Worship', when=FUTURE, start_time='10:10'):
        self.admin.post('/service/new', data={'title': title, 'service_date': when, 'start_time': start_time})
        return self.n("SELECT MAX(id) FROM service_plans")

    def part(self, pid, title, who=(), item_time='10:15'):
        self.admin.post(f'/service/{pid}/items/add', data={'title': title, 'item_time': item_time, 'member_ids': [str(self.mid[w]) for w in who]})
        return self.n("SELECT MAX(id) FROM service_items")

    def publish(self, pid):
        return self.admin.post(f'/service/{pid}/publish', follow_redirects=True).get_data(as_text=True)

    def recipients(self):
        return sorted(to for to, _, _ in self.sent)


class OnPublish(ServiceEmailCase):
    def test_each_person_gets_one_email_with_only_their_own_parts(self):
        pid = self.plan()
        self.part(pid, 'Opening prayer', ['memberA']); self.part(pid, 'Offering', ['memberA', 'leaderA']); self.part(pid, 'Sermon', ['outsider'])
        page = self.publish(pid)
        self.assertEqual(self.recipients(), ['leaderA@t.ca', 'memberA@t.ca', 'outsider@t.ca'])
        self.assertIn('Emailed 3 people', page)
        by = {to: (subj, html) for to, subj, html in self.sent}
        a_subject, a_html = by['memberA@t.ca']
        self.assertIn('Opening prayer', a_html); self.assertIn('Offering', a_html); self.assertNotIn('Sermon', a_html)
        self.assertIn('Offering', by['leaderA@t.ca'][1]); self.assertNotIn('Opening prayer', by['leaderA@t.ca'][1])
        self.assertIn('Sunday Worship', a_subject)
        self.assertIn('May 05, 2098', a_subject)
        self.assertIn(f'/service/{pid}', a_html)
        self.assertIn('10:10', a_html)

    def test_names_and_titles_are_escaped(self):
        with m.app.app_context():
            m.execute_db("UPDATE members SET first_name='<u>Z</u>' WHERE id=?", [self.mid['memberA']])
        try:
            pid = self.plan('Service <i>one</i>')
            self.part(pid, '<script>alert(1)</script>', ['memberA'])
            self.publish(pid)
            html = self.sent[-1][2]
            for raw in ('<u>Z</u>', '<script>alert(1)</script>', '<i>one</i>'):
                self.assertNotIn(raw, html)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
            self.assertNotIn('\n', self.sent[-1][1]); self.assertNotIn('\r', self.sent[-1][1])
        finally:
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='memberA' WHERE id=?", [self.mid['memberA']])

    def test_a_draft_never_emails_anyone(self):
        pid = self.plan()
        self.part(pid, 'Opening prayer', ['memberA'])
        self.assertEqual(self.sent, [])

    def test_publishing_again_does_not_email_people_twice(self):
        pid = self.plan()
        self.part(pid, 'Opening prayer', ['memberA'])
        self.publish(pid)
        self.admin.post(f'/service/{pid}/unpublish')
        page = self.publish(pid)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Nobody new to email', page)

    def test_a_plan_in_the_past_sends_nothing(self):
        pid = self.plan(when=(date.today() - timedelta(days=3)).isoformat())
        self.part(pid, 'Opening prayer', ['memberA'])
        self.publish(pid)
        self.assertEqual(self.sent, [])

    def test_people_with_no_email_are_counted_and_left_to_be_told_later(self):
        with m.app.app_context():
            m.execute_db("UPDATE members SET email=NULL WHERE id=?", [self.mid['leaderA']])
        pid = self.plan()
        self.part(pid, 'A', ['memberA']); self.part(pid, 'B', ['leaderA'])
        page = self.publish(pid)
        self.assertIn('Emailed 1 person', page)
        self.assertIn('1 has no email address on file', page)
        with m.app.app_context():
            m.execute_db("UPDATE members SET email='leaderA@t.ca' WHERE id=?", [self.mid['leaderA']])
        self.admin.post(f'/service/{pid}/notify')
        self.assertIn('leaderA@t.ca', self.recipients())

    def test_when_email_is_not_set_up_publishing_still_works_and_nobody_is_marked(self):
        with m.app.app_context():
            m.execute_db("UPDATE email_settings SET smtp_user=NULL, smtp_password=NULL")
        pid = self.plan()
        self.part(pid, 'A', ['memberA'])
        page = self.publish(pid)
        self.assertIn("set up yet, so nobody was emailed", page)
        self.assertEqual(self.n("SELECT is_published FROM service_plans WHERE id=?", pid), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.n("SELECT COUNT(*) FROM service_assignments WHERE notified_on IS NOT NULL"), 0)
        with m.app.app_context():
            m.execute_db("UPDATE email_settings SET smtp_user='u@x.ca', smtp_password='pw'")
        self.admin.post(f'/service/{pid}/notify')
        self.assertEqual(self.recipients(), ['memberA@t.ca'])

    def test_a_failing_mail_server_cannot_break_publishing(self):
        def boom(to, subj, html):
            raise RuntimeError('mail server down')
        m.send_notification_email = boom                                                              # (tearDown puts the real one back)
        pid = self.plan()
        self.part(pid, 'A', ['memberA']); self.part(pid, 'B', ['leaderA'])
        page = self.publish(pid)
        self.assertEqual(self.n("SELECT is_published FROM service_plans WHERE id=?", pid), 1)
        self.assertIn('Emailed 2 people', page)


class AfterPublishing(ServiceEmailCase):
    def test_adding_someone_emails_only_the_new_person(self):
        pid = self.plan()
        it = self.part(pid, 'Offering', ['memberA'])
        self.publish(pid)
        self.sent.clear()
        self.admin.post(f'/service/{pid}/items/{it}/edit', data={'title': 'Offering', 'item_time': '10:15', 'member_ids': [str(self.mid['memberA']), str(self.mid['leaderA'])]})
        self.assertEqual(self.recipients(), ['leaderA@t.ca'])
        self.part(pid, 'Closing', ['outsider'])
        self.assertEqual(self.recipients(), ['leaderA@t.ca', 'outsider@t.ca'])

    def test_editing_a_part_does_not_re_email_the_people_already_told(self):
        pid = self.plan()
        it = self.part(pid, 'Offering', ['memberA'])
        self.publish(pid)
        self.sent.clear()
        self.admin.post(f'/service/{pid}/items/{it}/edit', data={'title': 'Offering and tithes', 'item_time': '10:20', 'member_ids': [str(self.mid['memberA'])]})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.n("SELECT title FROM service_items WHERE id=?", it), 'Offering and tithes')

    def test_email_the_team_again_resends_to_everyone_and_is_audited(self):
        pid = self.plan()
        self.part(pid, 'A', ['memberA']); self.part(pid, 'B', ['leaderA'])
        self.publish(pid)
        self.sent.clear()
        page = self.admin.post(f'/service/{pid}/notify', follow_redirects=True).get_data(as_text=True)
        self.assertEqual(self.recipients(), ['leaderA@t.ca', 'memberA@t.ca'])
        self.assertIn('Emailed 2 people', page)
        self.assertEqual(self.n("SELECT COUNT(*) FROM audit_log WHERE action='SERVICE_PLAN_EMAILED_AGAIN'") >= 1, True)

    def test_the_resend_button_only_exists_for_published_plans_and_only_admins_can_use_it(self):
        pid = self.plan()
        self.part(pid, 'A', ['memberA'])
        self.assertNotIn('Email team again', self.admin.get(f'/service/{pid}').get_data(as_text=True))
        self.admin.post(f'/service/{pid}/notify')
        self.assertEqual(self.sent, [])                                                       # not published: nothing sent
        self.publish(pid); self.sent.clear()
        self.assertIn('Email team again', self.admin.get(f'/service/{pid}').get_data(as_text=True))
        for r in ALL_ROLES:
            if r in EVENTS:
                continue
            self.assertTrue(is_blocked(self.client(r + '_u').post(f'/service/{pid}/notify')), r)
        self.assertEqual(self.sent, [])

    def test_a_copied_plan_starts_fresh_so_it_emails_when_published(self):
        pid = self.plan()
        self.part(pid, 'A', ['memberA'])
        self.publish(pid); self.sent.clear()
        self.admin.post(f'/service/{pid}/copy', data={'service_date': '2098-06-06'})
        copy_id = self.n("SELECT MAX(id) FROM service_plans")
        self.assertNotEqual(copy_id, pid)
        self.assertEqual(self.n("SELECT COUNT(*) FROM service_assignments sa JOIN service_items i ON sa.item_id=i.id WHERE i.plan_id=? AND sa.notified_on IS NOT NULL", copy_id), 0)
        self.publish(copy_id)
        self.assertEqual(self.recipients(), ['memberA@t.ca'])
        self.assertIn('June 06, 2098', self.sent[-1][1])


class TurningItOnForTheFirstTime(ServiceEmailCase):
    def test_people_on_plans_already_published_are_not_mass_emailed_by_the_upgrade(self):
        pid = self.plan()
        self.part(pid, 'A', ['memberA'])
        self.publish(pid)
        draft = self.plan('Draft plan', when='2098-07-07')
        self.part(draft, 'B', ['leaderA'])
        self.sent.clear()
        with m.app.app_context():
            try:
                m.execute_db("ALTER TABLE service_assignments DROP COLUMN notified_on")              # pretend this is the database from before the feature
            except Exception:
                self.skipTest('this SQLite cannot drop a column')
        m.init_db()                                                                                   # the upgrade runs at start-up: it adds the column
        self.assertEqual(self.n("SELECT COUNT(*) FROM service_assignments sa JOIN service_items i ON sa.item_id=i.id WHERE i.plan_id=? AND sa.notified_on IS NOT NULL", pid), 1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM service_assignments sa JOIN service_items i ON sa.item_id=i.id WHERE i.plan_id=? AND sa.notified_on IS NULL", draft), 1)
        self.admin.post(f'/service/{pid}/items/add', data={'title': 'Late addition', 'member_ids': [str(self.mid['outsider'])]})
        self.assertEqual(self.recipients(), ['outsider@t.ca'])                                        # memberA is NOT emailed again
        self.publish(draft)
        self.assertEqual(self.recipients(), ['leaderA@t.ca', 'outsider@t.ca'])                        # a draft still emails when it is published


if __name__ == '__main__':
    unittest.main()
