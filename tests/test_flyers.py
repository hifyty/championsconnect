"""Event flyers are stored in the database, not on the server's disk."""
import os
import unittest

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

EVENTS = SUPER | {'events_admin'}
ALL_BYTES = bytes(range(256))
PNG = b'\x89PNG\r\n\x1a\n' + ALL_BYTES
JPG = b'\xff\xd8\xff\xe0' + ALL_BYTES
GIF = b'GIF89a' + ALL_BYTES
WEBP = b'RIFF\x00\x00\x00\x00WEBP' + ALL_BYTES
PDF = b'%PDF-1.4\n' + ALL_BYTES + b'\n%%EOF'


class FlyerCase(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM event_flyers")
            m.execute_db("DELETE FROM events WHERE title LIKE ?", ['FLY-%'])
        self.admin = self.client('events_admin_u')

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def add(self, title='FLY-Harvest', flyer=None, filename='flyer.png', client=None, **kw):
        data = {'title': title, 'event_date': '2099-06-01', 'event_type': 'Special Event'}
        data.update(kw)
        if flyer is not None:
            import io
            data['flyer'] = (io.BytesIO(flyer), filename)
        (client or self.admin).post('/events/add', data=data, content_type='multipart/form-data', follow_redirects=False)
        row = self.n("SELECT COUNT(*) FROM events WHERE title=?", title)
        return self.n("SELECT MAX(id) FROM events WHERE title=?", title) if row else None


class Storing(FlyerCase):
    def test_every_allowed_type_is_stored_byte_for_byte_and_served_publicly(self):
        for filename, data, ctype in (('a.png', PNG, 'image/png'), ('a.jpg', JPG, 'image/jpeg'), ('a.jpeg', JPG, 'image/jpeg'),
                                      ('a.gif', GIF, 'image/gif'), ('a.webp', WEBP, 'image/webp'), ('a.pdf', PDF, 'application/pdf')):
            with self.subTest(filename=filename):
                eid = self.add(f'FLY-{filename}', flyer=data, filename=filename)
                self.assertIsNotNone(eid)
                r = m.app.test_client().get(f'/events/{eid}/flyer')                        # no sign-in needed
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.get_data(), data)
                self.assertEqual(r.headers['Content-Type'], ctype)
                self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
                self.assertIn('max-age', r.headers['Cache-Control'])
                self.assertTrue(self.n("SELECT flyer_filename FROM events WHERE id=?", eid).endswith('.' + filename.rsplit('.', 1)[1]))

    def test_browsers_can_cache_it_and_get_a_304(self):
        eid = self.add(flyer=PNG)
        first = m.app.test_client().get(f'/events/{eid}/flyer')
        again = m.app.test_client().get(f'/events/{eid}/flyer', headers={'If-None-Match': first.headers['ETag']})
        self.assertEqual(again.status_code, 304)

    def test_nothing_is_written_to_the_server_disk(self):
        folder = os.path.join(os.path.dirname(m.__file__), 'static', 'uploads', 'events')
        before = set(os.listdir(folder)) if os.path.isdir(folder) else set()
        self.add(flyer=PNG)
        after = set(os.listdir(folder)) if os.path.isdir(folder) else set()
        self.assertEqual(before, after)

    def test_an_event_without_a_flyer_has_none(self):
        eid = self.add('FLY-Plain')
        self.assertEqual(m.app.test_client().get(f'/events/{eid}/flyer').status_code, 404)
        self.assertIsNone(self.n("SELECT flyer_filename FROM events WHERE id=?", eid))
        self.assertEqual(m.app.test_client().get('/events/999999/flyer').status_code, 404)

    def test_deleting_the_event_removes_its_flyer(self):
        eid = self.add(flyer=PNG)
        self.assertEqual(self.n("SELECT COUNT(*) FROM event_flyers WHERE event_id=?", eid), 1)
        self.admin.post(f'/events/{eid}/delete')
        self.assertEqual(self.n("SELECT COUNT(*) FROM event_flyers WHERE event_id=?", eid), 0)
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE id=?", eid), 0)

    def test_pages_point_at_the_database_copy_never_the_old_disk_path(self):
        eid = self.add(flyer=PNG)
        for path in ('/events', f'/events/{eid}'):
            h = self.client('member_u').get(path).get_data(as_text=True)
            self.assertIn(f'/events/{eid}/flyer', h, path)
            self.assertNotIn('static/uploads/events', h, path)


class Rules(FlyerCase):
    def test_bad_files_are_refused_and_no_event_is_created(self):
        cases = [('page.html', b'<script>alert(1)</script>'), ('pic.svg', b'<svg onload=alert(1)></svg>'), ('run.exe', b'MZ\x90\x00'),
                 ('fake.png', b'this is not a png'), ('fake.pdf', PNG), ('fake.jpg', PDF), ('empty.png', b''),
                 ('noext', PNG), ('big.png', b'\x89PNG\r\n\x1a\n' + b'0' * (5 * 1024 * 1024))]
        for filename, data in cases:
            with self.subTest(filename=filename):
                eid = self.add(f'FLY-bad-{filename}', flyer=data, filename=filename)
                self.assertIsNone(eid, filename)
        self.assertEqual(self.n("SELECT COUNT(*) FROM event_flyers"), 0)

    def test_an_event_needs_a_title_and_a_real_date(self):
        for data in ({'title': '', 'event_date': '2099-01-01'}, {'title': 'FLY-NoDate', 'event_date': ''}, {'title': 'FLY-BadDate', 'event_date': '31/12/2099'},
                     {'title': 'FLY-Junk', 'event_date': "2099-01-01'; DROP TABLE events;--"}):
            self.admin.post('/events/add', data=data)
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE title LIKE ?", 'FLY-%'), 0)
        self.assertGreater(self.n("SELECT COUNT(*) FROM events"), -1)                      # and the events table is still there

    def test_only_events_admins_can_add_or_delete(self):
        eid = self.add(flyer=PNG)
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            if r in EVENTS:
                continue
            import io
            resp = c.post('/events/add', data={'title': 'FLY-Hack', 'event_date': '2099-01-01', 'flyer': (io.BytesIO(PNG), 'x.png')}, content_type='multipart/form-data')
            self.assertTrue(is_blocked(resp), r)
            self.assertTrue(is_blocked(c.post(f'/events/{eid}/delete')), r)
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE title='FLY-Hack'"), 0)
        self.assertEqual(self.n("SELECT COUNT(*) FROM event_flyers WHERE event_id=?", eid), 1)


class MovingOldFlyersIn(FlyerCase):
    def test_flyers_still_on_disk_are_copied_in_and_dead_references_are_cleared(self):
        folder = os.path.join(os.path.dirname(m.__file__), 'static', 'uploads', 'events')
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, 'event_legacytest1.png')
        with open(path, 'wb') as fh:
            fh.write(PNG)
        try:
            with m.app.app_context():
                m.execute_db("INSERT INTO events (title,event_date,flyer_filename) VALUES ('FLY-Legacy','2099-07-01','event_legacytest1.png')")
                m.execute_db("INSERT INTO events (title,event_date,flyer_filename) VALUES ('FLY-Lost','2099-07-02','event_gone_forever.jpg')")
                m.execute_db("INSERT INTO events (title,event_date,flyer_filename) VALUES ('FLY-Fake','2099-07-03','event_legacytest2.png')")
            with open(os.path.join(folder, 'event_legacytest2.png'), 'wb') as fh:
                fh.write(b'not really a png')
            m.init_db()
            legacy = self.n("SELECT id FROM events WHERE title='FLY-Legacy'")
            self.assertEqual(m.app.test_client().get(f'/events/{legacy}/flyer').get_data(), PNG)
            self.assertEqual(self.n("SELECT flyer_filename FROM events WHERE id=?", legacy), 'event_legacytest1.png')
            for title in ('FLY-Lost', 'FLY-Fake'):
                self.assertIsNone(self.n("SELECT flyer_filename FROM events WHERE title=?", title), title)        # no broken image left behind
            m.init_db()                                                                                           # safe to run again
            self.assertEqual(self.n("SELECT COUNT(*) FROM event_flyers WHERE event_id=?", legacy), 1)
        finally:
            for name in ('event_legacytest1.png', 'event_legacytest2.png'):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass


if __name__ == '__main__':
    unittest.main()
