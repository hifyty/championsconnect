"""Spiritual Development Training: roles, registration flow, manuals, reports.

Run with the rest of the suite:  python3 -m unittest discover -s tests -v
"""
import io
import unittest
from datetime import date

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

TRAIN = SUPER | {'training_admin'}
PDF = b'%PDF-1.4\n' + bytes(range(256)) + b'\n%%EOF'          # includes non-text bytes on purpose


class TrainingCase(Base):
    def setUp(self):
        with m.app.app_context():
            for t in ('training_downloads', 'training_materials', 'training_registrations', 'training_cohorts'):
                m.execute_db(f"DELETE FROM {t}")
        self.cid = self.n("SELECT id FROM training_courses WHERE name='Believers Class'")
        self.admin = self.client('training_admin_u')
        self.floor = self.n("SELECT COALESCE(MAX(id),0) FROM audit_log")          # only count log entries made by THIS test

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

    # ---- helpers ----
    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def audit(self, action):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE action=? AND id>? ORDER BY id", [action, self.floor])]

    def make_cohort(self, name='Spring 2027', course=None, **kw):
        data = {'name': name, 'start_date': '2027-03-01', 'registration_open': 'on'}
        data.update(kw)
        self.admin.post(f'/training/courses/{course or self.cid}/cohorts/add', data=data)
        return self.n("SELECT MAX(id) FROM training_cohorts")

    def put(self, cohort_id, who, status):
        with m.app.app_context():
            m.execute_db("INSERT INTO training_registrations (cohort_id, member_id, status, requested_on) VALUES (?,?,?,?)",
                         [cohort_id, self.mid[who], status, date.today().isoformat()])
        return self.n("SELECT MAX(id) FROM training_registrations")

    def status(self, cohort_id, who):
        return self.n("SELECT status FROM training_registrations WHERE cohort_id=? AND member_id=?", cohort_id, self.mid[who])

    def student(self, who):
        return self.client(who, role='member')

    def upload(self, filename, data, course=None, title='Believers Class Manual', client=None):
        return (client or self.admin).post(f'/training/courses/{course or self.cid}/materials/add',
                                           data={'title': title, 'file': (io.BytesIO(data), filename)},
                                           content_type='multipart/form-data', follow_redirects=True)

    def material(self, filename='manual.pdf', data=PDF, course=None):
        self.upload(filename, data, course=course)
        return self.n("SELECT MAX(id) FROM training_materials")


class RolesAndAccess(TrainingCase):
    def test_new_role_can_be_assigned_by_super_admin_only(self):
        uid = self.uid['member_u']
        self.client('super_admin_u').post(f'/admin/users/{uid}/role', data={'role': 'training_admin'})
        self.assertEqual(self.n("SELECT role FROM users WHERE id=?", uid), 'training_admin')
        self.client('super_admin_u').post(f'/admin/users/{uid}/role', data={'role': 'member'})
        for bad in ('hacker', 'admin; DROP TABLE users', '', 'Super_Admin'):
            self.client('super_admin_u').post(f'/admin/users/{uid}/role', data={'role': bad})
            self.assertEqual(self.n("SELECT role FROM users WHERE id=?", uid), 'member', bad)
        self.client('training_admin_u').post(f'/admin/users/{uid}/role', data={'role': 'super_admin'})
        self.assertEqual(self.n("SELECT role FROM users WHERE id=?", uid), 'member')
        self.assertIn('Training Admin', self.client('super_admin_u').get('/admin/users').get_data(as_text=True))

    def test_only_training_admins_reach_the_management_pages(self):
        k = self.make_cohort()
        reg = self.put(k, 'memberA', 'requested')
        mid = self.material()
        pages = ['/training/reports', '/training/reports.csv', f'/training/courses/{self.cid}', f'/training/cohorts/{k}',
                 f'/training/cohorts/{k}/export.csv']
        posts = [('/training/courses/add', {'name': 'Hack'}), (f'/training/courses/{self.cid}/edit', {'name': 'Hack'}),
                 (f'/training/courses/{self.cid}/toggle', {}), (f'/training/courses/{self.cid}/cohorts/add', {'name': 'Hack'}),
                 (f'/training/cohorts/{k}/edit', {'name': 'Hack'}), (f'/training/cohorts/{k}/students/add', {'member_id': str(self.mid['memberB'] if 'memberB' in self.mid else self.mid['outsider'])}),
                 (f'/training/registrations/{reg}/status', {'status': 'registered'}), (f'/training/registrations/{reg}/remove', {}),
                 (f'/training/materials/{mid}/toggle', {}), (f'/training/materials/{mid}/delete', {})]
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            for path in pages:
                resp = c.get(path)
                with self.subTest(role=r, path=path):
                    self.assertEqual(is_blocked(resp), r not in TRAIN, f'{r} {path} -> {resp.status_code}')
            if r in TRAIN:
                continue
            for path, data in posts:
                with self.subTest(role=r, path=path):
                    self.assertTrue(is_blocked(c.post(path, data=data)), f'{r} must not POST {path}')
        self.assertEqual(self.status(k, 'memberA'), 'requested')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 1)
        self.assertEqual(self.n("SELECT name FROM training_courses WHERE id=?", self.cid), 'Believers Class')

    def test_everyone_signed_in_can_open_the_member_page(self):
        for r in ALL_ROLES:
            with self.subTest(role=r):
                resp = self.client(r + '_u').get('/training')
                self.assertEqual(resp.status_code, 200)
                self.assertIn('Spiritual Development', resp.get_data(as_text=True))
        self.assertEqual(m.app.test_client().get('/training').status_code, 302)

    def test_students_never_see_other_students(self):
        k = self.make_cohort()
        self.put(k, 'leaderA', 'registered')
        self.put(k, 'memberA', 'registered')
        h = self.student('memberA').get('/training').get_data(as_text=True)
        self.assertNotIn('leaderA', h)
        self.assertTrue(is_blocked(self.student('memberA').get(f'/training/cohorts/{k}')))


class Registration(TrainingCase):
    def test_request_then_approve(self):
        k = self.make_cohort()
        r = self.student('memberA').post(f'/training/cohorts/{k}/request', follow_redirects=True)
        self.assertEqual(self.status(k, 'memberA'), 'requested')
        self.assertIn('request for Believers Class', r.get_data(as_text=True))
        self.assertEqual(len(self.audit('TRAINING_REQUESTED')), 1)
        self.student('memberA').post(f'/training/cohorts/{k}/request')                       # asking twice changes nothing
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations WHERE cohort_id=?", k), 1)
        self.assertIn('Requests waiting for you', self.admin.get('/training').get_data(as_text=True))
        reg = self.n("SELECT id FROM training_registrations WHERE cohort_id=?", k)
        self.admin.post(f'/training/registrations/{reg}/status', data={'status': 'registered'})
        self.assertEqual(self.status(k, 'memberA'), 'registered')
        self.assertIn('requested → registered', self.audit('TRAINING_STATUS_CHANGED')[-1]['detail'])
        self.assertNotIn('Requests waiting for you', self.admin.get('/training').get_data(as_text=True))

    def test_students_cannot_approve_themselves_or_touch_others(self):
        k = self.make_cohort()
        reg = self.put(k, 'memberA', 'requested')
        self.assertTrue(is_blocked(self.student('memberA').post(f'/training/registrations/{reg}/status', data={'status': 'registered'})))
        self.assertEqual(self.status(k, 'memberA'), 'requested')
        other = self.put(k, 'leaderA', 'registered')
        self.student('memberA').post(f'/training/registrations/{other}/withdraw')
        self.assertEqual(self.status(k, 'leaderA'), 'registered')                              # not theirs
        self.student('memberA').post(f'/training/registrations/{reg}/withdraw')
        self.assertEqual(self.status(k, 'memberA'), 'dropped')

    def test_closed_hidden_or_missing_intakes_refuse_requests(self):
        closed = self.make_cohort('Closed one', registration_open='')
        with m.app.app_context():
            m.execute_db("UPDATE training_cohorts SET registration_open=0 WHERE id=?", [closed])
        for cid in (closed, 999999):
            self.student('memberA').post(f'/training/cohorts/{cid}/request')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations"), 0)
        k = self.make_cohort('Hidden one')
        with m.app.app_context():
            m.execute_db("UPDATE training_cohorts SET is_active=0 WHERE id=?", [k])
        self.student('memberA').post(f'/training/cohorts/{k}/request')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations"), 0)

    def test_login_without_a_member_profile_is_told_why(self):
        k = self.make_cohort()
        with m.app.app_context():
            m.execute_db("INSERT INTO users (email,password_hash,first_name,last_name,role) VALUES ('nomember@t.ca','x','No','Member','member')")
            uid = m.query_db("SELECT id FROM users WHERE email='nomember@t.ca'", one=True)['id']
        c = m.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = uid; s['role'] = 'member'; s['name'] = 'x'
        self.assertIn("isn't linked to a member profile", c.get('/training').get_data(as_text=True))
        r = c.post(f'/training/cohorts/{k}/request', follow_redirects=True)
        self.assertIn("isn't linked to a member profile", r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations"), 0)

    def test_capacity_is_enforced_for_approvals_and_direct_adds(self):
        k = self.make_cohort(capacity='1')
        a = self.put(k, 'memberA', 'requested')
        b = self.put(k, 'leaderA', 'requested')
        self.admin.post(f'/training/registrations/{a}/status', data={'status': 'registered'})
        r = self.admin.post(f'/training/registrations/{b}/status', data={'status': 'registered'}, follow_redirects=True)
        self.assertIn('intake is full', r.get_data(as_text=True))
        self.assertEqual(self.status(k, 'leaderA'), 'requested')
        r = self.admin.post(f'/training/cohorts/{k}/students/add', data={'member_id': str(self.mid['outsider'])}, follow_redirects=True)
        self.assertIn('intake is full', r.get_data(as_text=True))
        self.admin.post(f'/training/cohorts/{k}/edit', data={'name': 'Spring 2027', 'capacity': '2', 'registration_open': 'on'})
        self.admin.post(f'/training/registrations/{b}/status', data={'status': 'registered'})
        self.assertEqual(self.status(k, 'leaderA'), 'registered')
        self.admin.post(f'/training/cohorts/{k}/edit', data={'name': 'Spring 2027', 'capacity': '1'})   # below the 2 seats taken
        self.assertEqual(self.n("SELECT capacity FROM training_cohorts WHERE id=?", k), 2)
        self.assertEqual(self.admin.post(f'/training/registrations/{a}/status', data={'status': 'active'}).status_code, 302)

    def test_declined_or_dropped_students_can_ask_again(self):
        k = self.make_cohort()
        reg = self.put(k, 'memberA', 'requested')
        self.admin.post(f'/training/registrations/{reg}/status', data={'status': 'declined'})
        self.assertEqual(self.status(k, 'memberA'), 'declined')
        self.student('memberA').post(f'/training/cohorts/{k}/request')
        self.assertEqual(self.status(k, 'memberA'), 'requested')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations WHERE cohort_id=?", k), 1)

    def test_admin_can_add_a_student_directly_and_manage_status(self):
        k = self.make_cohort()
        self.admin.post(f'/training/cohorts/{k}/students/add', data={'member_id': str(self.mid['memberA'])})
        self.assertEqual(self.status(k, 'memberA'), 'registered')
        self.assertEqual(len(self.audit('TRAINING_STUDENT_ADDED')), 1)
        for bad in ('', 'abc', '999999'):
            self.admin.post(f'/training/cohorts/{k}/students/add', data={'member_id': bad})
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations"), 1)
        reg = self.n("SELECT id FROM training_registrations")
        self.admin.post(f'/training/registrations/{reg}/status', data={'status': 'completed'})
        self.assertEqual(self.n("SELECT completed_on FROM training_registrations WHERE id=?", reg), date.today().isoformat())
        self.admin.post(f'/training/registrations/{reg}/status', data={'status': 'nonsense'})
        self.assertEqual(self.status(k, 'memberA'), 'completed')
        self.admin.post(f'/training/registrations/{reg}/remove')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_registrations"), 0)
        self.assertEqual(len(self.audit('TRAINING_REGISTRATION_REMOVED')), 1)

    def test_members_without_a_login_are_flagged_for_the_admin(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('Nologin','Student','nls@t.ca','active')")
        k = self.make_cohort()
        h = self.admin.get(f'/training/cohorts/{k}').get_data(as_text=True)
        self.assertIn('Nologin Student (no login)', h)


class Manuals(TrainingCase):
    def test_upload_stores_the_exact_bytes_and_logs_it(self):
        mid = self.material('Believers Manual.pdf')
        self.assertEqual(self.n("SELECT size_bytes FROM training_materials WHERE id=?", mid), len(PDF))
        self.assertEqual(self.n("SELECT content_type FROM training_materials WHERE id=?", mid), 'application/pdf')
        self.assertIn('Believers Manual.pdf', self.audit('TRAINING_MATERIAL_ADDED')[-1]['detail'])
        r = self.admin.get(f'/training/materials/{mid}/download')
        self.assertEqual(r.get_data(), PDF)
        self.assertEqual(r.headers['Content-Type'], 'application/pdf')
        self.assertIn('attachment', r.headers['Content-Disposition'])
        self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('no-store', r.headers['Cache-Control'])

    def test_only_safe_document_types_are_accepted(self):
        for name, data in [('evil.exe', b'MZ\x90\x00'), ('page.html', b'<script>alert(1)</script>'), ('pic.svg', b'<svg onload=alert(1)>'),
                           ('fake.pdf', b'this is not a pdf'), ('fake.docx', b'%PDF-1.4 pretend'), ('empty.pdf', b''),
                           ('noext', PDF), ('bad.txt', b'\xff\xfe\x00bad utf8'), ('x.pdf.exe', PDF)]:
            with self.subTest(name=name):
                self.upload(name, data)
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 0)
        for name, data in [('a.docx', b'PK\x03\x04 zip-based'), ('b.doc', b'\xd0\xcf\x11\xe0 ole'), ('c.pptx', b'PK\x03\x04x'),
                           ('d.xlsx', b'PK\x03\x04x'), ('e.txt', 'Plain notes — ünïcode'.encode('utf-8'))]:
            with self.subTest(name=name):
                self.upload(name, data)
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 5)

    def test_size_limits(self):
        r = self.upload('big.pdf', b'%PDF' + b'0' * (15 * 1024 * 1024))                      # just over 15 MB
        self.assertIn('too large', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 0)
        r = self.admin.post(f'/training/courses/{self.cid}/materials/add', data={'file': (io.BytesIO(b'%PDF' + b'0' * (21 * 1024 * 1024)), 'huge.pdf')},
                            content_type='multipart/form-data', follow_redirects=True)      # over the 20 MB request cap
        self.assertEqual(r.status_code, 200)
        self.assertIn('too large', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 0)
        self.upload('ok.pdf', b'%PDF' + b'0' * (1024 * 1024))
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 1)

    def test_filenames_cannot_break_headers_or_paths(self):
        from blueprints import training
        for hostile in ('x\r\nX-Evil: 1', '../../etc/passwd', 'a"b;c', 'C:\\win\\sys', '', '...', 'é\u202eexe'):
            safe = training._safe_filename(hostile, 'pdf')
            self.assertRegex(safe, r'^[A-Za-z0-9._ -]+\.pdf$', hostile)
            self.assertNotIn('..', safe)
        mid = self.material("../../etc/pass'wd; X-Evil: 1.pdf")
        name = self.n("SELECT filename FROM training_materials WHERE id=?", mid)
        for ch in ('/', '\\', '"', '\r', '\n', '..'):
            self.assertNotIn(ch, name)
        r = self.admin.get(f'/training/materials/{mid}/download')
        self.assertNotIn('X-Evil', r.headers)                                   # no extra header was created
        self.assertFalse(any(ch in r.headers['Content-Disposition'] for ch in '\r\n'))
        self.assertTrue(name.endswith('.pdf'))

    def test_who_may_download(self):
        k = self.make_cohort()
        other_course = self.n("SELECT id FROM training_courses WHERE name='Workers in Training'")
        other_k = self.make_cohort('Other', course=other_course)
        mid = self.material()
        matrix = {'requested': False, 'registered': True, 'active': True, 'completed': True, 'dropped': False, 'declined': False}
        for status, allowed in matrix.items():
            with m.app.app_context():
                m.execute_db("DELETE FROM training_registrations")
            self.put(k, 'memberA', status)
            r = self.student('memberA').get(f'/training/materials/{mid}/download')
            self.assertEqual(r.status_code == 200, allowed, status)
        with m.app.app_context():
            m.execute_db("DELETE FROM training_registrations")
        self.put(other_k, 'memberA', 'registered')                                             # registered, but for a different class
        self.assertNotEqual(self.student('memberA').get(f'/training/materials/{mid}/download').status_code, 200)
        self.assertNotEqual(self.student('outsider').get(f'/training/materials/{mid}/download').status_code, 200)
        self.assertEqual(m.app.test_client().get(f'/training/materials/{mid}/download').status_code, 302)
        for r_ in ALL_ROLES:
            expected = r_ in TRAIN
            with self.subTest(role=r_):
                self.assertEqual(self.client(r_ + '_u').get(f'/training/materials/{mid}/download').status_code == 200, expected)

    def test_hidden_manuals_are_hidden_from_students_not_admins(self):
        k = self.make_cohort()
        self.put(k, 'memberA', 'registered')
        mid = self.material()
        self.assertEqual(self.student('memberA').get(f'/training/materials/{mid}/download').status_code, 200)
        self.assertIn('Believers Class Manual', self.student('memberA').get('/training').get_data(as_text=True))
        self.admin.post(f'/training/materials/{mid}/toggle')
        self.assertNotEqual(self.student('memberA').get(f'/training/materials/{mid}/download').status_code, 200)
        self.assertNotIn('Believers Class Manual', self.student('memberA').get('/training').get_data(as_text=True))
        self.assertEqual(self.admin.get(f'/training/materials/{mid}/download').status_code, 200)

    def test_downloads_are_counted_and_delete_removes_the_file(self):
        k = self.make_cohort()
        self.put(k, 'memberA', 'registered')
        mid = self.material()
        for _ in range(2):
            self.student('memberA').get(f'/training/materials/{mid}/download')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_downloads WHERE material_id=?", mid), 2)
        self.assertIn('2 downloads', self.admin.get(f'/training/courses/{self.cid}').get_data(as_text=True))
        self.admin.post(f'/training/materials/{mid}/delete')
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_materials"), 0)
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_downloads"), 0)
        self.assertNotEqual(self.student('memberA').get(f'/training/materials/{mid}/download').status_code, 200)
        self.assertEqual(len(self.audit('TRAINING_MATERIAL_DELETED')), 1)


class ClassesAndIntakes(TrainingCase):
    def test_starter_classes_exist_and_are_not_reseeded(self):
        names = self.n("SELECT COUNT(*) FROM training_courses WHERE name IN ('Believers Class','Workers in Training')")
        self.assertEqual(names, 2)
        before = self.n("SELECT COUNT(*) FROM training_courses")
        m.init_db()
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_courses"), before)

    def test_class_rules(self):
        before = self.n("SELECT COUNT(*) FROM training_courses")
        for bad in ({'name': ''}, {'name': 'x' * 101}, {'name': 'believers class'}, {'name': 'Ok', 'description': 'x' * 501}):
            self.admin.post('/training/courses/add', data=bad)
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_courses"), before)
        self.admin.post('/training/courses/add', data={'name': 'Discipleship 101', 'description': 'Next steps'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_courses"), before + 1)
        self.assertEqual(len(self.audit('TRAINING_COURSE_ADDED')), 1)

    def test_intake_validation(self):
        before = self.n("SELECT COUNT(*) FROM training_cohorts")
        for bad in ({'name': ''}, {'name': 'x', 'start_date': 'banana'}, {'name': 'x', 'start_date': '2027-05-01', 'end_date': '2027-04-01'},
                    {'name': 'x', 'capacity': '0'}, {'name': 'x', 'capacity': '1001'}, {'name': 'x', 'capacity': 'abc'}, {'name': 'x', 'capacity': '-3'},
                    {'name': 'x', 'notes': 'n' * 301}):
            with self.subTest(bad=bad):
                self.admin.post(f'/training/courses/{self.cid}/cohorts/add', data=bad)
        self.assertEqual(self.n("SELECT COUNT(*) FROM training_cohorts"), before)
        self.make_cohort('Fine', capacity='25', end_date='2027-06-01')
        self.assertEqual(self.n("SELECT capacity FROM training_cohorts ORDER BY id DESC LIMIT 1"), 25)

    def test_names_are_escaped(self):
        self.admin.post('/training/courses/add', data={'name': '<script>alert(1)</script>', 'description': '<img src=x onerror=alert(2)>'})
        k = self.make_cohort('<b>Intake</b>')
        for who in (self.student('memberA'), self.admin):
            h = who.get('/training').get_data(as_text=True)
            self.assertNotIn('<script>alert(1)</script>', h)
            self.assertNotIn('<img src=x', h)
        h = self.admin.get(f'/training/cohorts/{k}').get_data(as_text=True)
        self.assertNotIn('<b>Intake</b>', h)
        self.assertIn('&lt;b&gt;Intake&lt;/b&gt;', h)


class Reports(TrainingCase):
    def test_counts_over_time_and_csv(self):
        k = self.make_cohort('Spring 2027')
        for who, st in (('memberA', 'registered'), ('leaderA', 'completed'), ('outsider', 'dropped'), ('leaderB', 'requested')):
            self.put(k, who, st)
        with m.app.app_context():
            m.execute_db("UPDATE training_registrations SET completed_on=? WHERE status='completed'", [date.today().isoformat()])
        h = self.admin.get('/training/reports').get_data(as_text=True)
        self.assertIn('Spring 2027', h)
        self.assertIn(date.today().isoformat()[:7], h)
        rows = self.admin.get('/training/reports.csv').get_data(as_text=True).splitlines()
        self.assertEqual(rows[0].split(',')[:2], ['Class', 'Intake'])
        mine = [r for r in rows if 'Spring 2027' in r][0].split(',')
        # Class, Intake, Starts, Ends, Capacity, Requested, Registered, Active, Completed, Dropped, Declined, Ever
        self.assertEqual(mine[5:], ['1', '1', '0', '1', '1', '0', '3'])
        self.assertEqual(len(self.audit('TRAINING_REPORT_EXPORTED')), 1)

    def test_roster_csv_has_contact_details_is_safe_and_is_logged(self):
        self.admin.post('/training/courses/add', data={'name': '=1+1 class'})
        course = self.n("SELECT MAX(id) FROM training_courses")
        k = self.make_cohort('Evil', course=course)
        self.put(k, 'memberA', 'registered')
        text = self.admin.get(f'/training/cohorts/{k}/export.csv').get_data(as_text=True)
        self.assertIn("'=1+1 class", text)
        self.assertIn('memberA@t.ca', text)
        self.assertIn('Registered', text)
        self.assertEqual(len(self.audit('TRAINING_ROSTER_EXPORTED')), 1)


if __name__ == '__main__':
    unittest.main()
