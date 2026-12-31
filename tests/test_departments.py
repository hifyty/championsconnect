"""Departments (serving teams): public pages, admin, rosters, Home card, Order of Service picker."""
import json
import re
import unittest

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

EVENTS = SUPER | {'events_admin'}
STARTER = ['Choir', 'Media', 'Technical', 'Ushering', 'Protocol', 'Welfare']


class DeptCase(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM department_members")
            m.execute_db("DELETE FROM departments WHERE name NOT IN ('Choir','Media','Technical','Ushering','Protocol','Welfare')")
            m.execute_db("UPDATE departments SET is_active=1")
        self.admin = self.client('events_admin_u')
        self.floor = self.n("SELECT COALESCE(MAX(id),0) FROM audit_log")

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

    def did(self, name):
        return self.n("SELECT id FROM departments WHERE name=?", name)

    def audit(self, action):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE action=? AND id>? ORDER BY id", [action, self.floor])]

    def add(self, name='Prayer Team', **kw):
        data = {'name': name, 'tagline': 'Interceding together'}
        data.update(kw)
        self.admin.post('/departments/manage/add', data=data)
        return self.n("SELECT id FROM departments WHERE name=?", name) if self.n("SELECT COUNT(*) FROM departments WHERE name=?", name) else None

    def put(self, dept, who, role='member'):
        self.admin.post(f'/departments/manage/{self.did(dept)}/members/add', data={'member_id': str(self.mid[who]), 'role': role})

    def public(self, path):
        return m.app.test_client().get(path)

    def student(self, who):
        return self.client(who, role='member')


class StarterAndPublicPages(DeptCase):
    def test_the_six_starter_departments_exist_and_are_not_re_added(self):
        names = [r['name'] for r in self._all()]
        for s in STARTER:
            self.assertIn(s, names)
        with m.app.app_context():
            m.execute_db("DELETE FROM departments WHERE name='Welfare'")
        m.init_db()
        self.assertEqual(self.n("SELECT COUNT(*) FROM departments WHERE name='Welfare'"), 0)     # an admin's deletion is respected
        with m.app.app_context():
            m.execute_db("INSERT INTO departments (name, slug, tagline, icon, is_active, sort_order) VALUES ('Welfare','welfare','Caring for members and families in need.','💛',1,6)")

    def _all(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT name FROM departments")]

    def test_public_pages_open_for_everyone_and_unknown_or_hidden_ones_do_not(self):
        for slug in ('choir', 'media', 'technical', 'ushering', 'protocol', 'welfare'):
            r = self.public(f'/departments/{slug}')
            self.assertEqual(r.status_code, 200, slug)
            self.assertIn('When We Meet', r.get_data(as_text=True))
        self.assertEqual(self.public('/departments/nonsense').status_code, 404)
        self.admin.post(f"/departments/manage/{self.did('Media')}/toggle")
        self.assertEqual(self.public('/departments/media').status_code, 404)
        self.assertNotIn('/departments/media', self.public('/ministries').get_data(as_text=True))
        self.assertEqual(self.client('super_admin_u').get(f"/departments/manage/{self.did('Media')}").status_code, 200)   # still editable

    def test_ministries_page_has_two_clear_sections(self):
        h = self.public('/ministries').get_data(as_text=True)
        self.assertIn('Ministries &amp; Departments', h)
        self.assertIn('the groups we belong to', h)
        self.assertIn('the teams that serve', h)
        self.assertTrue(h.index('Zoe Young Adults') < h.index('the teams that serve') < h.index('/departments/choir'))
        for s in STARTER:
            self.assertIn(f'/departments/{s.lower()}', h)
        self.assertIn('Blessed Women', h)

    def test_team_names_are_never_public_but_signed_in_members_see_the_heads(self):
        self.put('Media', 'memberA', 'head'); self.put('Media', 'leaderA', 'assistant'); self.put('Media', 'outsider', 'member')
        anon = self.public('/departments/media').get_data(as_text=True)
        for who in ('memberA', 'leaderA', 'outsider'):
            self.assertNotIn(who, anon)
        h = self.student('memberB' if False else 'member_u').get('/departments/media').get_data(as_text=True)
        self.assertIn('memberA T', h)
        self.assertIn('leaderA T', h)
        self.assertNotIn('outsider T', h)                           # plain team members stay private
        mine = self.student('memberA').get('/departments/media').get_data(as_text=True)
        self.assertIn('You serve on this team', mine)
        self.assertIn('Head', mine)

    def test_contact_email_and_choir_hub_link(self):
        d = self.did('Media')
        self.admin.post(f'/departments/manage/{d}/edit', data={'name': 'Media', 'contact_email': 'media@church.example', 'meets': 'Saturdays 4 PM'})
        h = self.public('/departments/media').get_data(as_text=True)
        self.assertIn('mailto:media@church.example', h)
        self.assertIn('Saturdays 4 PM', h)
        self.assertNotIn('Open the Choir hub', self.public('/departments/choir').get_data(as_text=True))
        self.assertIn('Open the Choir hub', self.client('member_u', choir_member=True).get('/departments/choir').get_data(as_text=True))
        self.assertNotIn('Open the Choir hub', self.client('member_u').get('/departments/choir').get_data(as_text=True))


class AdminAndAccess(DeptCase):
    def test_only_events_admins_and_super_admins_manage_departments(self):
        d = self.did('Media')
        pages = ['/departments/manage', f'/departments/manage/{d}']
        posts = [('/departments/manage/add', {'name': 'Hack'}), (f'/departments/manage/{d}/edit', {'name': 'Hack'}),
                 (f'/departments/manage/{d}/toggle', {}), (f'/departments/manage/{d}/members/add', {'member_id': str(self.mid['memberA']), 'role': 'head'})]
        self.put('Media', 'leaderA')
        dm = self.n("SELECT id FROM department_members LIMIT 1")
        posts += [(f'/departments/manage/members/{dm}/role', {'role': 'head'}), (f'/departments/manage/members/{dm}/remove', {})]
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            for p in pages:
                self.assertEqual(c.get(p).status_code == 200, r in EVENTS, f'{r} {p}')
            if r in EVENTS:
                continue
            for p, data in posts:
                self.assertTrue(is_blocked(c.post(p, data=data)), f'{r} {p}')
        self.assertEqual(self.n("SELECT name FROM departments WHERE id=?", d), 'Media')
        self.assertEqual(self.n("SELECT role FROM department_members WHERE id=?", dm), 'member')

    def test_validation_and_slugs(self):
        before = self.n("SELECT COUNT(*) FROM departments")
        for bad in ({'name': ''}, {'name': 'x' * 81}, {'name': 'media'}, {'name': 'MEDIA'}, {'name': 'Ok', 'description': 'x' * 1501},
                    {'name': 'Ok', 'contact_email': 'not-an-email'}, {'name': 'Ok', 'contact_email': '<b>x</b>@y.z'}, {'name': 'Ok', 'tagline': 'x' * 141}):
            with self.subTest(bad=bad):
                self.admin.post('/departments/manage/add', data=bad)
        self.assertEqual(self.n("SELECT COUNT(*) FROM departments"), before)
        a = self.add('Prayer Team')
        self.assertEqual(self.n("SELECT slug FROM departments WHERE id=?", a), 'prayer-team')
        self.assertEqual(self.n("SELECT icon FROM departments WHERE id=?", a), '🙌')
        b = self.add('Prayer  Team!')                                                         # same slug -> numbered, never a clash
        self.assertEqual(self.n("SELECT slug FROM departments WHERE id=?", b), 'prayer-team-2')
        c = self.add('Manage')
        self.assertEqual(self.n("SELECT slug FROM departments WHERE id=?", c), 'manage-team')   # can't shadow the admin address
        self.assertEqual(self.public('/departments/manage-team').status_code, 200)

    def test_renaming_moves_the_page_and_keeps_the_team(self):
        a = self.add('Hospitality')
        self.put('Hospitality', 'memberA', 'head')
        self.admin.post(f'/departments/manage/{a}/edit', data={'name': 'Hospitality Team'})
        self.assertEqual(self.n("SELECT slug FROM departments WHERE id=?", a), 'hospitality-team')
        self.assertEqual(self.public('/departments/hospitality-team').status_code, 200)
        self.assertEqual(self.public('/departments/hospitality').status_code, 404)
        self.assertEqual(self.n("SELECT COUNT(*) FROM department_members WHERE department_id=?", a), 1)
        self.admin.post(f'/departments/manage/{a}/edit', data={'name': 'media'})                # clash with an existing name
        self.assertEqual(self.n("SELECT name FROM departments WHERE id=?", a), 'Hospitality Team')

    def test_text_is_escaped_everywhere(self):
        a = self.add('<script>alert(1)</script>', description='<img src=x onerror=alert(2)>', how_to_join='<b>bold</b>')
        slug = self.n("SELECT slug FROM departments WHERE id=?", a)
        for who in (m.app.test_client(), self.admin):
            for path in (f'/departments/{slug}', '/ministries', '/departments/manage', f'/departments/manage/{a}'):
                h = who.get(path).get_data(as_text=True)
                self.assertNotIn('<script>alert(1)</script>', h, path)
                self.assertNotIn('<img src=x', h, path)
        self.assertNotIn('<b>bold</b>', self.public(f'/departments/{slug}').get_data(as_text=True))


class Roster(DeptCase):
    def test_add_change_role_remove_and_audit(self):
        d = self.did('Ushering')
        self.put('Ushering', 'memberA', 'member'); self.put('Ushering', 'leaderA', 'head')
        self.assertEqual(self.n("SELECT COUNT(*) FROM department_members WHERE department_id=?", d), 2)
        page = self.admin.get(f'/departments/manage/{d}').get_data(as_text=True)
        team = page[page.index('The team'):]
        self.assertTrue(team.index('leaderA') < team.index('memberA'))                       # the head is listed first
        self.put('Ushering', 'memberA', 'head')                                              # already on the team
        self.assertEqual(self.n("SELECT COUNT(*) FROM department_members WHERE department_id=?", d), 2)
        for bad in ({'member_id': '999999', 'role': 'member'}, {'member_id': 'abc', 'role': 'member'}, {'member_id': str(self.mid['outsider']), 'role': 'boss'}, {}):
            self.admin.post(f'/departments/manage/{d}/members/add', data=bad)
        self.assertEqual(self.n("SELECT COUNT(*) FROM department_members WHERE department_id=?", d), 2)
        dm = self.n("SELECT id FROM department_members WHERE member_id=?", self.mid['memberA'])
        self.admin.post(f'/departments/manage/members/{dm}/role', data={'role': 'assistant'})
        self.assertEqual(self.n("SELECT role FROM department_members WHERE id=?", dm), 'assistant')
        self.admin.post(f'/departments/manage/members/{dm}/role', data={'role': 'emperor'})
        self.assertEqual(self.n("SELECT role FROM department_members WHERE id=?", dm), 'assistant')
        self.assertIn('member → assistant', self.audit('DEPARTMENT_MEMBER_ROLE')[-1]['detail'])
        self.admin.post(f'/departments/manage/members/{dm}/remove')
        self.assertEqual(self.n("SELECT COUNT(*) FROM department_members WHERE department_id=?", d), 1)
        self.assertEqual(len(self.audit('DEPARTMENT_MEMBER_ADDED')), 2)
        self.assertEqual(len(self.audit('DEPARTMENT_MEMBER_REMOVED')), 1)

    def test_members_without_a_login_are_flagged(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('Nologin','Usher','nlu@t.ca','active')")
        h = self.admin.get(f"/departments/manage/{self.did('Media')}").get_data(as_text=True)
        self.assertIn('Nologin Usher (no login)', h)


class HomeAndOrderOfService(DeptCase):
    def test_home_shows_the_teams_you_serve_in(self):
        self.put('Media', 'memberA', 'head'); self.put('Ushering', 'memberA', 'member')
        h = self.student('memberA').get('/').get_data(as_text=True)
        self.assertIn('id="my-departments"', h)
        self.assertIn('/departments/media', h)
        self.assertIn('Media', h); self.assertIn('Head', h)
        self.assertIn('/departments/ushering', h)
        self.assertNotIn('id="my-departments"', self.student('outsider').get('/').get_data(as_text=True))
        self.admin.post(f"/departments/manage/{self.did('Media')}/toggle")
        self.assertNotIn('/departments/media', self.student('memberA').get('/').get_data(as_text=True))     # hidden teams disappear

    def test_order_of_service_editor_can_add_a_whole_department(self):
        self.put('Media', 'memberA'); self.put('Media', 'leaderA'); self.put('Ushering', 'outsider')
        with m.app.app_context():
            m.execute_db("DELETE FROM service_assignments"); m.execute_db("DELETE FROM service_items"); m.execute_db("DELETE FROM service_plans")
        self.admin.post('/service/new', data={'title': 'Dept Sunday', 'service_date': '2098-05-05'})
        pid = self.n("SELECT MAX(id) FROM service_plans")
        h = self.admin.get(f'/service/{pid}').get_data(as_text=True)
        self.assertIn('id="deptPick"', h)
        self.assertIn('Add a whole department', h)
        data = json.loads(re.search(r'var DEPT_MEMBERS = (\{.*?\});', h).group(1))
        self.assertEqual(sorted(data[str(self.did('Media'))]), sorted([self.mid['memberA'], self.mid['leaderA']]))
        self.assertEqual(data[str(self.did('Ushering'))], [self.mid['outsider']])
        self.admin.post(f"/departments/manage/{self.did('Welfare')}/toggle")
        h2 = self.admin.get(f'/service/{pid}').get_data(as_text=True)
        self.assertNotIn('>Welfare</option>', h2)                                             # hidden teams are not offered
        self.admin.post(f'/service/{pid}/items/add', data={'title': 'Livestream', 'member_ids': [str(self.mid['memberA']), str(self.mid['leaderA'])]})
        self.admin.post(f'/service/{pid}/publish')
        v = self.student('memberA').get(f'/service/{pid}').get_data(as_text=True)               # a viewer gets none of the editor tools
        self.assertNotIn('deptPick', v)
        self.assertNotIn('DEPT_MEMBERS', v)


if __name__ == '__main__':
    unittest.main()
