"""Service Schedule + the public Contact page.

Run with the rest of the suite:  python3 -m unittest discover -s tests -v
"""
import json
import re
import unittest

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

EDITORS = SUPER | {'events_admin'}
ADDRESS = '1 Test Street, Edmonton, AB'


class ScheduleAndContact(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM service_schedule")
            m.execute_db("""UPDATE church_settings SET org_address=?, phone=?, admin_email=?, service_times=?,
                            youtube_url=?, facebook_url=?""",
                         [ADDRESS, '(780) 555-0100', 'office@test.ca', 'LEGACY TEXT', 'https://youtube.com/live', 'https://facebook.com/live'])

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
    def admin(self):
        return self.client('events_admin_u')

    def add(self, name, day='Sunday', start='', end='', **extra):
        data = {'name': name, 'day': day, 'start_time': start, 'end_time': end, 'is_active': 'on'}
        data.update(extra)
        return self.admin().post('/schedule/add', data=data)

    def rows(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM service_schedule ORDER BY id")]

    def contact(self):
        return m.app.test_client().get('/contact').get_data(as_text=True)

    @staticmethod
    def visible_text(html):
        body = re.sub(r'<(style|script|svg)\b.*?</\1>', '', html, flags=re.S)
        return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', body))

    # ---- the public page ----
    def test_days_in_week_order_times_sorted_with_badges(self):
        self.add('Wed Study', 'Wednesday', '19:00', '20:00', zoom='on')
        self.add('Late Service', 'Sunday', '11:30', '13:00', in_person='on')
        self.add('Sunday School', 'Sunday', '09:30', '10:00')
        self.add('Dawn Prayer', 'Every day', '05:00', '06:00', zoom='on')
        self.add('Youth', 'Thursday', '18:00', None, streamed='on')
        h = self.contact()
        order = [h.index(x) for x in ('Sundays', 'Wednesdays', 'Thursdays', 'Every day')]
        self.assertEqual(order, sorted(order))
        self.assertTrue(h.index('Sunday School') < h.index('Late Service'))
        for shown in ('9:30–10:00 AM', '11:30 AM – 1:00 PM', '7:00–8:00 PM', '5:00–6:00 AM', '6:00 PM'):
            self.assertIn(shown, h)
        self.assertEqual(h.count('class="tag inperson"'), 1)
        self.assertEqual(h.count('class="tag zoom"'), 2)
        self.assertEqual(h.count('class="tag streamed"'), 1)
        self.assertNotIn('LEGACY TEXT', h)

    def test_a_time_is_optional_and_a_note_can_explain_the_weeks(self):
        self.add('Zoe Young Adults', 'Sunday', when_text='2nd, 3rd & 4th Sunday of each month', details='Ages 17–35')
        h = self.contact()
        self.assertIn('Zoe Young Adults', h)
        self.assertIn('2nd, 3rd &amp; 4th Sunday of each month', h)
        self.assertIn('Ages 17–35', h)

    def test_hidden_items_are_not_public_and_can_come_back(self):
        self.add('Secret Meeting')
        rid = self.rows()[0]['id']
        self.assertIn('Secret Meeting', self.contact())
        self.admin().post(f'/schedule/{rid}/toggle')
        self.assertNotIn('Secret Meeting', self.contact())
        self.assertIn('Hidden', self.admin().get('/schedule').get_data(as_text=True))
        self.admin().post(f'/schedule/{rid}/toggle')
        self.assertIn('Secret Meeting', self.contact())

    def test_old_text_box_is_only_a_fallback(self):
        self.assertIn('LEGACY TEXT', self.contact())              # schedule empty -> the old text still shows
        self.add('Real Service')
        self.assertNotIn('LEGACY TEXT', self.contact())

    def test_action_buttons_real_map_and_single_address(self):
        h = self.contact()
        self.assertIn('href="tel:7805550100"', h)
        self.assertIn('href="mailto:office@test.ca"', h)
        self.assertIn('destination=1%20Test%20Street%2C%20Edmonton%2C%20AB', h)
        self.assertIn('Watch live', h)
        self.assertIn('href="https://youtube.com/live"', h)         # YouTube preferred over Facebook
        self.assertIn('<iframe', h)
        self.assertIn('output=embed', h)
        self.assertEqual(self.visible_text(h).count(ADDRESS), 1)     # the address is shown once, not twice
        self.assertNotIn('map-pin', h)                               # the fake map is gone

    def test_watch_live_falls_back_and_hides(self):
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET youtube_url=''")
        self.assertIn('href="https://facebook.com/live"', self.contact())
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET facebook_url=''")
        self.assertNotIn('Watch live', self.contact())

    def test_missing_details_hide_their_buttons_and_map(self):
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET phone='', admin_email='', org_address='', youtube_url='', facebook_url=''")
        h = self.contact()
        for gone in ('Call us', 'Email us', 'Get directions', 'Watch live', '<iframe'):
            self.assertNotIn(gone, h)
        self.assertIn('Address not set yet', h)

    def test_text_from_the_admin_screen_is_escaped(self):
        self.add('<img src=x onerror=alert(1)>', details='<script>alert(2)</script>')
        h = self.contact()
        self.assertNotIn('<img src=x', h)
        self.assertNotIn('<script>alert(2)</script>', h)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', h)

    # ---- links must be safe ----
    def test_join_link_only_accepts_http_and_https(self):
        for bad in ('javascript:alert(1)', 'data:text/html,hi', '//evil.example/x', 'ftp://x.example/f', 'zoom.us/j/1'):
            with self.subTest(link=bad):
                self.add('Bad Link', join_link=bad)
        self.assertEqual(len(self.rows()), 0)
        self.add('Good Link', 'Wednesday', '19:00', zoom='on', join_link='https://zoom.us/j/123')
        h = self.contact()
        self.assertIn('href="https://zoom.us/j/123"', h)
        self.assertIn('Join →', h)
        self.assertIn('noopener', h)

    # ---- validation ----
    def test_bad_input_is_rejected(self):
        self.add('', 'Sunday')
        self.add('No Day', 'Someday')
        self.add('Bad Time', 'Sunday', '25:99')
        self.add('End Only', 'Sunday', '', '11:00')
        self.assertEqual(len(self.rows()), 0)

    def test_edit_and_delete(self):
        self.add('Original', 'Sunday', '09:00', zoom='on')
        rid = self.rows()[0]['id']
        self.admin().post(f'/schedule/{rid}/edit', data={'name': 'Renamed', 'day': 'Friday', 'start_time': '18:30',
                                                         'in_person': 'on', 'is_active': 'on'})
        row = self.rows()[0]
        self.assertEqual((row['name'], row['day'], row['start_time'], row['zoom'], row['in_person']), ('Renamed', 'Friday', '18:30', 0, 1))
        self.admin().post(f'/schedule/{rid}/delete')
        self.assertEqual(len(self.rows()), 0)

    # ---- who may edit ----
    def test_only_events_admins_and_super_admins_edit(self):
        self.add('Keep Me')
        rid = self.rows()[0]['id']
        for r in ALL_ROLES:
            key = r + '_u'
            c = self.client(key)
            if r in EDITORS:
                self.assertEqual(c.get('/schedule').status_code, 200, r)
                continue
            for path, data in (('/schedule', None), ('/schedule/add', {'name': 'X', 'day': 'Sunday'}),
                               (f'/schedule/{rid}/edit', {'name': 'Hacked', 'day': 'Sunday'}),
                               (f'/schedule/{rid}/toggle', {}), (f'/schedule/{rid}/delete', {})):
                with self.subTest(role=r, path=path):
                    resp = c.get(path) if data is None else c.post(path, data=data)
                    self.assertTrue(is_blocked(resp), f'{r} must not use {path}')
        self.assertEqual([x['name'] for x in self.rows()], ['Keep Me'])

    def test_sidebar_link_for_events_admins_only(self):
        self.assertIn('Service Schedule', self.client('events_admin_u').get('/').get_data(as_text=True))
        for who in ('member_u', 'finance_admin_u', 'choir_admin_u', 'content_admin_u'):
            self.assertNotIn('Service Schedule', self.client(who).get('/').get_data(as_text=True))

    # ---- the FAQ assistant ----
    def ask(self, text):
        r = m.app.test_client().post('/api/faq-bot', data=json.dumps({'message': text}), content_type='application/json')
        return json.loads(r.data)['answer']

    def test_assistant_reads_the_schedule(self):
        self.add('Sunday Worship', 'Sunday', '10:10', '11:45', in_person='on', streamed='on')
        a = self.ask('What time is your service?')
        self.assertIn('Sunday Worship', a)
        self.assertIn('10:10–11:45 AM', a)
        self.assertIn('Streamed live', a)
        self.assertNotIn('LEGACY TEXT', a)

    def test_assistant_falls_back_to_the_old_text(self):
        self.assertIn('LEGACY TEXT', self.ask('What time is your service?'))

    def test_assistant_directions_wording_matches_the_page(self):
        self.assertIn('Get directions', self.ask('Where are you located?'))

    # ---- the one-time starter data ----
    def test_starter_schedule_matches_what_was_published(self):
        db = m._raw_connect()
        m._seed_service_schedule(db)
        db.commit()
        db.close()
        rows = {r['name']: r for r in self.rows()}
        self.assertEqual(len(rows), 8)
        w = rows['Sunday Worship Service']
        self.assertEqual((w['day'], w['start_time'], w['end_time'], w['in_person'], w['streamed']), ('Sunday', '10:10', '11:45', 1, 1))
        z = rows['Zoe Young Adults Church']
        self.assertEqual((z['start_time'], z['when_text'], z['details']), (None, '2nd, 3rd & 4th Sunday of each month', 'Ages 17–35'))
        for name in ('Midweek Prayer', 'Midweek Bible Study', 'Pre-Teen Bible Study', 'Daily Early Morning Prayer'):
            self.assertEqual(rows[name]['zoom'], 1, name)
        self.assertEqual(rows['Daily Early Morning Prayer']['day'], 'Every day')
        v = rows['Last Friday Vigil']
        self.assertEqual((v['day'], v['start_time'], v['end_time'], v['when_text']), ('Friday', '22:00', '23:00', 'Last Friday of each month'))

    def test_old_text_is_shown_to_admins_for_reference_until_cleared(self):
        h = self.admin().get('/schedule').get_data(as_text=True)
        self.assertIn('LEGACY TEXT', h)
        self.assertIn('previous service-times text', h)
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET service_times=''")
        self.assertNotIn('previous service-times text', self.admin().get('/schedule').get_data(as_text=True))

    def test_friday_group_sits_between_thursday_and_every_day(self):
        self.add('Thu', 'Thursday', '19:00'); self.add('Vigil', 'Friday', '22:00', when_text='Last Friday of each month'); self.add('Daily', 'Every day', '05:00')
        h = self.contact()
        self.assertTrue(h.index('Thursdays') < h.index('Fridays') < h.index('Every day'))
        self.assertIn('Last Friday of each month', h)
        self.assertIn('10:00 PM', h)


if __name__ == '__main__':
    unittest.main()
