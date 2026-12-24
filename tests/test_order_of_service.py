"""Order of Service tests: who can see a plan, what's highlighted, who can edit.

Run with the rest of the suite:  python3 -m unittest discover -s tests -v
"""
import unittest

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER   # same throwaway DB + users

EDITORS = SUPER | {'events_admin'}


class OrderOfService(Base):
    def setUp(self):                      # every test starts with no plans (tests share one database)
        with m.app.app_context():
            m.execute_db("DELETE FROM service_assignments")
            m.execute_db("DELETE FROM service_items")
            m.execute_db("DELETE FROM service_plans")

    # short failure messages instead of dumping a whole HTML page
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

    # ---- helpers -------------------------------------------------------
    def admin(self):
        return self.client('events_admin_u')

    def scalar(self, sql, args=()):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def make_plan(self, title, date='2099-06-07', publish=False):
        self.admin().post('/service/new', data={'title': title, 'service_date': date, 'start_time': '10:00 AM'})
        pid = self.scalar("SELECT MAX(id) FROM service_plans WHERE title=?", [title])
        if publish:
            self.admin().post(f'/service/{pid}/publish')
        return pid

    def add_item(self, pid, title, people=(), label='', time=''):
        self.admin().post(f'/service/{pid}/items/add',
                          data={'title': title, 'item_time': time, 'assignee_text': label,
                                'member_ids': [str(self.mid[p]) for p in people]})
        return self.scalar("SELECT MAX(id) FROM service_items WHERE plan_id=? AND title=?", [pid, title])

    def page(self, who, path):
        return self.client(who).get(path)

    def html(self, who, path):
        return self.client(who).get(path).get_data(as_text=True)

    def titles_in_order(self, pid):
        with m.app.app_context():
            return [r['title'] for r in m.query_db("SELECT title FROM service_items WHERE plan_id=? ORDER BY sort_order, id", [pid])]

    # ---- who can see a plan --------------------------------------------
    def test_only_assigned_people_see_a_published_plan(self):
        pid = self.make_plan('Visibility Sunday')
        self.add_item(pid, 'Opening Prayer', people=['memberA'], time='10:00')
        self.add_item(pid, 'Offering', people=['memberA', 'leaderA'], time='10:30')
        self.add_item(pid, 'Sermon', label='Guest Minister', time='11:00')

        # draft: invisible to everyone except editors
        self.assertTrue(is_blocked(self.page('memberA', f'/service/{pid}')))
        self.assertNotIn('Visibility Sunday', self.html('memberA', '/service'))
        self.assertEqual(self.page('events_admin_u', f'/service/{pid}').status_code, 200)
        self.assertEqual(self.page('super_admin_u', f'/service/{pid}').status_code, 200)

        self.admin().post(f'/service/{pid}/publish')

        # assigned people: the WHOLE plan, own parts flagged
        h = self.html('memberA', f'/service/{pid}')
        for t in ('Opening Prayer', 'Offering', 'Sermon', 'Guest Minister'):
            self.assertIn(t, h)
        self.assertEqual(h.count('data-mine="1"'), 2)
        self.assertEqual(h.count('YOUR PART'), 2)
        self.assertIn("You're serving", h)

        h2 = self.html('leaderA', f'/service/{pid}')
        self.assertEqual(h2.count('data-mine="1"'), 1)              # only the Offering
        self.assertIn('Opening Prayer', h2)                         # still sees everything

        # everyone else: nothing
        for who in ('outsider', 'member_u', 'leaderB', 'finance_admin_u', 'choir_admin_u',
                    'content_admin_u', 'children_admin_u'):
            with self.subTest(who=who):
                self.assertTrue(is_blocked(self.page(who, f'/service/{pid}')), who)
                self.assertNotIn('Visibility Sunday', self.html(who, '/service'))

        # no editing controls for viewers
        for needle in ('itemModal', 'Unpublish', 'Duplicate', 'Add part'):
            self.assertNotIn(needle, h)
        self.assertIn('itemModal', self.html('events_admin_u', f'/service/{pid}'))

        # unpublish hides it again
        self.admin().post(f'/service/{pid}/unpublish')
        self.assertTrue(is_blocked(self.page('memberA', f'/service/{pid}')))

    def test_menu_item_and_home_card_only_for_people_concerned(self):
        pid = self.make_plan('Menu Sunday', publish=True)
        self.add_item(pid, 'Welcome', people=['memberA'])
        for who, expected in (('memberA', True), ('events_admin_u', True), ('super_admin_u', True),
                              ('member_u', False), ('outsider', False), ('finance_admin_u', False)):
            with self.subTest(who=who):
                self.assertEqual('Order of Service' in self.html(who, '/'), expected, who)
        self.assertIn('id="my-service-parts"', self.html('memberA', '/'))
        self.assertNotIn('id="my-service-parts"', self.html('member_u', '/'))
        # non-assigned people see a friendly empty state, not the plan
        h = self.html('member_u', '/service')
        self.assertIn("not scheduled to serve", h)
        self.assertNotIn('Menu Sunday', h)
        self.admin().post(f'/service/{pid}/unpublish')
        self.assertNotIn('id="my-service-parts"', self.html('memberA', '/'))

    def test_past_plans_do_not_drive_the_menu_or_home_card(self):
        pid = self.make_plan('Ancient Sunday', date='2000-01-02', publish=True)
        self.add_item(pid, 'Old Part', people=['leaderB'])
        self.assertNotIn('Order of Service', self.html('leaderB', '/'))
        self.assertNotIn('Ancient Sunday', self.html('leaderB', '/service'))

    def test_assignment_needs_a_linked_login(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('Nologin','Person','nl@t.ca','active')")
            nl = m.query_db("SELECT id FROM members WHERE email='nl@t.ca'", one=True)['id']
        pid = self.make_plan('Nologin Sunday', publish=True)
        self.admin().post(f'/service/{pid}/items/add', data={'title': 'Reading', 'member_ids': [str(nl)]})
        h = self.html('events_admin_u', f'/service/{pid}')
        self.assertIn('class="nologin"', h)                         # the editor is warned
        # a user whose email matches but who is NOT linked gets nothing
        self.assertTrue(is_blocked(self.page('outsider', f'/service/{pid}')))

    def test_text_is_escaped(self):
        pid = self.make_plan('Escape Sunday', publish=True)
        self.add_item(pid, '<script>alert(1)</script>', people=['memberA'])
        h = self.html('memberA', f'/service/{pid}')
        self.assertNotIn('<script>alert(1)</script>', h)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', h)

    # ---- editing -------------------------------------------------------
    def test_only_events_admins_can_edit(self):
        pid = self.make_plan('Locked Sunday', publish=True)
        iid = self.add_item(pid, 'Part One', people=['memberA'])
        calls = [('/service/new', {'title': 'Nope', 'service_date': '2099-01-01'}),
                 (f'/service/{pid}/edit', {'title': 'Hacked', 'service_date': '2099-01-01'}),
                 (f'/service/{pid}/publish', {}), (f'/service/{pid}/unpublish', {}),
                 (f'/service/{pid}/copy', {'service_date': '2099-02-02'}),
                 (f'/service/{pid}/items/add', {'title': 'Injected'}),
                 (f'/service/{pid}/items/{iid}/edit', {'title': 'Changed'}),
                 (f'/service/{pid}/items/{iid}/move', {'direction': 'up'}),
                 (f'/service/{pid}/items/{iid}/delete', {}),
                 (f'/service/{pid}/delete', {})]
        before = (self.count('service_plans'), self.count('service_items'), self.count('service_assignments'))
        for r in ALL_ROLES + ['memberA', 'leaderA', 'outsider']:
            if r in EDITORS:
                continue
            key = r if r in ('memberA', 'leaderA', 'outsider') else r + '_u'
            for path, data in calls:
                with self.subTest(role=r, path=path):
                    resp = self.client(key, role='member' if key == r else None).post(path, data=data)
                    self.assertTrue(is_blocked(resp), f'{r} must NOT POST {path} (got {resp.status_code})')
        self.assertEqual(before, (self.count('service_plans'), self.count('service_items'), self.count('service_assignments')))
        self.assertEqual(self.scalar("SELECT title FROM service_plans WHERE id=?", [pid]), 'Locked Sunday')
        self.assertEqual(self.scalar("SELECT is_published FROM service_plans WHERE id=?", [pid]), 1)

    def test_reorder_edit_and_delete_parts(self):
        pid = self.make_plan('Edit Sunday')
        a = self.add_item(pid, 'A', people=['memberA'])
        b = self.add_item(pid, 'B')
        c = self.add_item(pid, 'C')
        self.assertEqual(self.titles_in_order(pid), ['A', 'B', 'C'])
        self.admin().post(f'/service/{pid}/items/{c}/move', data={'direction': 'up'})
        self.assertEqual(self.titles_in_order(pid), ['A', 'C', 'B'])
        self.admin().post(f'/service/{pid}/items/{a}/move', data={'direction': 'up'})       # already first: no change
        self.assertEqual(self.titles_in_order(pid), ['A', 'C', 'B'])
        self.admin().post(f'/service/{pid}/items/{b}/edit',
                          data={'title': 'B2', 'details': 'x', 'member_ids': [str(self.mid['leaderA'])]})
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id=?", [b]), 1)
        self.admin().post(f'/service/{pid}/items/{b}/edit', data={'title': 'B2', 'member_ids': []})
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id=?", [b]), 0)
        self.admin().post(f'/service/{pid}/items/{a}/delete')
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id=?", [a]), 0)
        self.assertEqual(self.titles_in_order(pid), ['C', 'B2'])
        self.admin().post(f'/service/{pid}/items/add', data={'title': ''})                  # blank title rejected
        self.assertEqual(len(self.titles_in_order(pid)), 2)

    def test_bad_input_is_rejected(self):
        n = self.count('service_plans')
        self.admin().post('/service/new', data={'title': 'Bad', 'service_date': 'not-a-date'})
        self.admin().post('/service/new', data={'title': 'Bad', 'service_date': ''})
        self.assertEqual(self.count('service_plans'), n)
        pid = self.make_plan('Junk Ids Sunday')
        self.admin().post(f'/service/{pid}/items/add', data={'title': 'T', 'member_ids': ['abc', '', '999999', str(self.mid['memberA'])]})
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id IN (SELECT id FROM service_items WHERE plan_id=?)", [pid]), 1)

    def test_duplicate_to_new_date_is_a_draft_with_same_people(self):
        pid = self.make_plan('Copy Sunday', publish=True)
        self.add_item(pid, 'Praise', people=['memberA', 'leaderA'], time='10:05')
        self.add_item(pid, 'Word', label='Guest')
        self.admin().post(f'/service/{pid}/copy', data={'service_date': '2099-07-12'})
        new = self.scalar("SELECT MAX(id) FROM service_plans WHERE title='Copy Sunday'")
        self.assertNotEqual(new, pid)
        self.assertEqual(self.scalar("SELECT is_published FROM service_plans WHERE id=?", [new]), 0)
        self.assertEqual(self.scalar("SELECT service_date FROM service_plans WHERE id=?", [new]), '2099-07-12')
        self.assertEqual(self.titles_in_order(new), ['Praise', 'Word'])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id IN (SELECT id FROM service_items WHERE plan_id=?)", [new]), 2)
        self.assertTrue(is_blocked(self.page('memberA', f'/service/{new}')))            # draft: hidden
        self.assertEqual(self.page('memberA', f'/service/{pid}').status_code, 200)       # original untouched

    def test_deleting_a_plan_removes_its_parts_and_people(self):
        pid = self.make_plan('Delete Sunday', publish=True)
        iid = self.add_item(pid, 'Gone', people=['memberA'])
        self.admin().post(f'/service/{pid}/delete')
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_plans WHERE id=?", [pid]), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_items WHERE plan_id=?", [pid]), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM service_assignments WHERE item_id=?", [iid]), 0)

    def test_everyone_can_open_the_list_page(self):
        for r in ALL_ROLES:
            with self.subTest(role=r):
                self.assertEqual(self.page(r + '_u', '/service').status_code, 200)
        self.assertEqual(m.app.test_client().get('/service').status_code, 302)           # signed out -> login


if __name__ == '__main__':
    unittest.main()
