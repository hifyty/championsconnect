"""The "Next up" countdown: next service, featured event, time zones, and the admin controls."""
import unittest
from datetime import datetime, timedelta, timezone

from blueprints import countdown as cd
from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

EVENTS = SUPER | {'events_admin'}
ALBERTA_TIME = timezone(timedelta(hours=-6))            # what the law says since 2026: UTC-6 all year


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=cd.TZ)


class CountdownCase(Base):
    def setUp(self):
        self._zone, cd.TZ = cd.TZ, ALBERTA_TIME                    # tests use a fixed, known zone
        with m.app.app_context():
            self._saved = [dict(r) for r in m.query_db("SELECT * FROM service_schedule")]
            m.execute_db("DELETE FROM service_schedule")
            m.execute_db("DELETE FROM events WHERE title LIKE ?", ['CD-%'])
        self.admin = self.client('events_admin_u')

    def tearDown(self):
        cd.TZ = self._zone
        with m.app.app_context():
            m.execute_db("DELETE FROM service_schedule")
            for r in self._saved:
                cols = list(r)
                m.execute_db(f"INSERT INTO service_schedule ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [r[c] for c in cols])
            m.execute_db("DELETE FROM events WHERE title LIKE ?", ['CD-%'])

    def row(self, name, day, start, end=None, weeks=None, countdown=1, active=1, **kw):
        with m.app.app_context():
            m.execute_db("""INSERT INTO service_schedule (name, day, start_time, end_time, weeks, countdown, is_active, streamed, zoom, in_person, join_link, details)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                         [name, day, start, end, weeks, countdown, active, kw.get('streamed', 0), kw.get('zoom', 0), kw.get('in_person', 0), kw.get('join_link'), kw.get('details')])

    def next(self, now):
        with m.app.test_request_context('/'):
            return cd.next_service(now)

    def featured(self, now):
        with m.app.test_request_context('/'):
            return cd.featured_event(now)

    def event(self, title, date, start=None, flag=1, flyer=None, location=None):
        with m.app.app_context():
            m.execute_db("INSERT INTO events (title,event_date,start_time,location,flyer_filename,show_countdown) VALUES (?,?,?,?,?,?)",
                         [title, date, start, location, flyer, flag])

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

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


class WhichServiceIsNext(CountdownCase):
    def test_a_weekly_service_counts_down_to_the_coming_sunday(self):
        self.row('Sunday Worship Service', 'Sunday', '10:10', '11:45', streamed=1, join_link='https://live.example/watch')
        s = self.next(at(2026, 12, 31, 23, 0))                                        # Thursday night
        self.assertEqual(s['name'], 'Sunday Worship Service')
        self.assertEqual(s['label'], 'Sunday, January 3 · 10:10 AM')
        self.assertFalse(s['ongoing'])
        self.assertEqual(datetime.fromisoformat(s['start_iso']).utcoffset(), timedelta(hours=-6))
        self.assertTrue(s['streamed']); self.assertEqual(s['join_link'], 'https://live.example/watch')

    def test_during_the_service_it_is_happening_now_and_afterwards_it_moves_on(self):
        self.row('Sunday Worship Service', 'Sunday', '10:10', '11:45')
        self.assertTrue(self.next(at(2027, 1, 3, 10, 10))['ongoing'])                   # the very minute it starts
        self.assertTrue(self.next(at(2027, 1, 3, 11, 44))['ongoing'])
        after = self.next(at(2027, 1, 3, 11, 45))                                        # the very minute it ends
        self.assertFalse(after['ongoing']); self.assertEqual(after['label'], 'Sunday, January 10 · 10:10 AM')
        self.assertEqual(self.next(at(2027, 1, 3, 10, 9))['label'], 'Sunday, January 3 · 10:10 AM')

    def test_last_friday_of_the_month_even_in_a_month_with_five_fridays(self):
        self.row('Last Friday Vigil', 'Friday', '22:00', '23:00', weeks='L')
        self.assertEqual(self.next(at(2027, 1, 5, 9))['label'], 'Friday, January 29 · 10:00 PM')      # January 2027 has Fridays 1,8,15,22,29
        self.assertEqual(self.next(at(2027, 1, 15, 23, 59))['label'], 'Friday, January 29 · 10:00 PM')   # not the 22nd
        self.assertEqual(self.next(at(2027, 1, 29, 23, 30))['label'], 'Friday, February 26 · 10:00 PM')
        self.assertTrue(self.next(at(2027, 1, 29, 22, 30))['ongoing'])

    def test_second_third_and_fourth_sunday_skip_the_first_and_fifth(self):
        self.row('Zoe', 'Sunday', '13:00', '14:30', weeks='2,3,4')
        self.assertEqual(self.next(at(2027, 1, 1, 9))['label'], 'Sunday, January 10 · 1:00 PM')     # Jan 3 is the 1st Sunday
        self.assertEqual(self.next(at(2027, 1, 25, 9))['label'], 'Sunday, February 14 · 1:00 PM')    # Jan 31 is the 5th, Feb 7 the 1st

    def test_alberta_time_has_no_clock_change(self):
        """Alberta stopped changing its clocks in 2026: 10:10 is 16:10 UTC in January, in March and in July."""
        self.row('Sunday Worship Service', 'Sunday', '10:10', '11:45')
        for now in (at(2027, 1, 1, 9), at(2027, 3, 8, 9), at(2027, 7, 1, 9)):
            start = datetime.fromisoformat(self.next(now)['start_iso'])
            self.assertEqual((start.utcoffset(), start.astimezone(timezone.utc).hour, start.astimezone(timezone.utc).minute), (timedelta(hours=-6), 16, 10))

    def test_a_zone_that_does_change_its_clocks_is_still_handled_correctly(self):
        """The code follows whatever zone it is given, so if the law changes again nothing here needs editing."""
        try:
            from zoneinfo import ZoneInfo
            denver = ZoneInfo('America/Denver')                                  # Mountain time WITH daylight saving: clocks go forward March 14, 2027
            datetime(2027, 1, 1, tzinfo=denver).utcoffset()
        except Exception:
            self.skipTest('no time-zone data on this machine')
        cd.TZ = denver
        self.row('Sunday Worship Service', 'Sunday', '10:10', '11:45')
        winter, summer = self.next(at(2027, 3, 1, 9)), self.next(at(2027, 3, 8, 9))
        w, s = datetime.fromisoformat(winter['start_iso']), datetime.fromisoformat(summer['start_iso'])
        self.assertEqual((winter['label'], summer['label']), ('Sunday, March 7 · 10:10 AM', 'Sunday, March 14 · 10:10 AM'))
        self.assertEqual((w.utcoffset(), s.utcoffset()), (timedelta(hours=-7), timedelta(hours=-6)))
        self.assertEqual((w.astimezone(timezone.utc).hour, s.astimezone(timezone.utc).hour), (17, 16))

    def test_a_service_that_runs_past_midnight_is_still_on_after_midnight(self):
        self.row('Night Vigil', 'Friday', '22:00', '01:00')
        self.assertTrue(self.next(at(2027, 1, 30, 0, 30))['ongoing'])                    # Saturday 00:30 is still Friday's vigil
        self.assertFalse(self.next(at(2027, 1, 30, 1, 5))['ongoing'])

    def test_a_daily_service_and_a_service_with_no_end_time(self):
        self.row('Early Morning Prayer', 'Every day', '05:00', '06:00')
        self.assertTrue(self.next(at(2027, 1, 4, 5, 30))['ongoing'])
        self.assertEqual(self.next(at(2027, 1, 4, 7, 0))['label'], 'Tuesday, January 5 · 5:00 AM')
        with m.app.app_context():
            m.execute_db("DELETE FROM service_schedule")
        self.row('Open-ended', 'Sunday', '10:00')                                        # no end: assumed to last two hours
        self.assertTrue(self.next(at(2027, 1, 3, 11, 59))['ongoing'])
        self.assertFalse(self.next(at(2027, 1, 3, 12, 0))['ongoing'])

    def test_only_flagged_active_rows_with_a_start_time_count_and_the_earliest_wins(self):
        self.row('Not flagged', 'Sunday', '08:00', countdown=0)
        self.row('Hidden', 'Sunday', '08:30', active=0)
        self.row('No time', 'Sunday', None)
        self.row('Later', 'Sunday', '12:00', '13:00')
        self.row('Earlier', 'Sunday', '09:00', '10:00')
        self.assertEqual(self.next(at(2027, 1, 1, 9))['name'], 'Earlier')
        self.assertEqual(self.next(at(2027, 1, 3, 12, 30))['name'], 'Later')             # 'Later' is on while 'Earlier' has finished
        with m.app.app_context():
            m.execute_db("DELETE FROM service_schedule")
        self.row('Nothing flagged', 'Sunday', '10:00', countdown=0)
        self.assertIsNone(self.next(at(2027, 1, 1, 9)))

    def test_week_choices_ignore_junk(self):
        self.assertEqual(cd.parse_weeks('2, 3,4'), {'2', '3', '4'})
        self.assertEqual(cd.parse_weeks('l'), {'L'})
        self.assertEqual(cd.parse_weeks('7,x,  ,2'), {'2'})
        self.assertEqual(cd.parse_weeks(None), set())


class TheTimeZone(unittest.TestCase):
    """The countdown follows the time-zone database and never guesses."""
    def test_the_zone_in_use_gives_sensible_offsets_for_edmonton(self):
        for month in (1, 7):
            off = datetime(2027, month, 15, 12, tzinfo=cd.TZ).utcoffset()
            self.assertIn(off, (timedelta(hours=-6), timedelta(hours=-7)))      # UTC-6 since 2026; UTC-7/-6 on an older computer's data

    def test_without_any_time_zone_data_it_falls_back_to_alberta_time(self):
        import sys
        from unittest import mock
        with mock.patch.dict(sys.modules, {'zoneinfo': None}):                 # as if the module could not be imported
            zone = cd._load_tz()
        self.assertEqual(datetime(2027, 1, 3, 10, 10, tzinfo=zone).utcoffset(), timedelta(hours=-6))
        self.assertEqual(datetime(2027, 7, 3, 10, 10, tzinfo=zone).utcoffset(), timedelta(hours=-6))
        self.assertEqual(cd._fixed_alberta_time().tzname(None), 'ABT')

    def test_no_daylight_saving_rules_are_hard_coded(self):
        src = open(cd.__file__, encoding='utf-8').read()
        for forbidden in ('_is_dst', 'second Sunday', 'first Sunday of November'):
            self.assertNotIn(forbidden, src)


class TheFeaturedEvent(CountdownCase):
    def test_only_flagged_upcoming_events_and_the_nearest_wins(self):
        self.event('CD-Not flagged', '2027-02-01', flag=0)
        self.event('CD-Later', '2027-05-01', '09:00')
        self.event('CD-Convention', '2027-03-20', '18:30', flyer='event_abc.png', location='Main Hall')
        e = self.featured(at(2027, 1, 1))
        self.assertEqual(e['title'], 'CD-Convention')
        self.assertEqual(e['label'], 'Saturday, March 20 · 6:30 PM')
        self.assertTrue(e['flyer_is_image']); self.assertEqual(e['location'], 'Main Hall')
        self.assertEqual(datetime.fromisoformat(e['start_iso']).utcoffset(), timedelta(hours=-6))
        self.assertIsNone(self.featured(at(2027, 6, 1)))

    def test_a_pdf_flyer_is_not_shown_as_a_picture_and_an_event_without_a_time_counts_from_midnight(self):
        self.event('CD-Program', '2027-04-10', flyer='event_abc.pdf')
        e = self.featured(at(2027, 4, 1))
        self.assertFalse(e['flyer_is_image'])
        self.assertTrue(e['start_iso'].startswith('2027-04-10T00:00:00'))
        self.assertEqual(e['label'], 'Saturday, April 10')

    def test_a_past_event_goes_away_half_a_day_after_it_starts(self):
        self.event('CD-Today', '2027-04-10', '09:00')
        self.assertTrue(self.featured(at(2027, 4, 10, 9, 30))['started'])                  # on the day: shown as "Today"
        self.assertIsNotNone(self.featured(at(2027, 4, 10, 20, 0)))
        self.assertIsNone(self.featured(at(2027, 4, 10, 21, 30)))


class OnThePages(CountdownCase):
    def test_the_card_appears_on_home_contact_and_events(self):
        self.row('Daily Prayer', 'Every day', '12:00', '14:00')                              # always either 'live' or counting down
        for client, path in ((self.client('member_u'), '/'), (m.app.test_client(), '/contact'), (self.client('member_u'), '/events')):
            h = client.get(path).get_data(as_text=True)
            self.assertIn('Daily Prayer', h, path)
            self.assertIn('cdx-card', h, path)
            self.assertIn('Edmonton time', h, path)
            self.assertTrue('data-cd-target=' in h or 'LIVE NOW' in h, path)
        h = self.client('member_u').get('/').get_data(as_text=True)
        self.assertIn('Times &amp; directions', h)

    def test_nothing_is_drawn_when_nothing_is_flagged(self):
        self.row('Unflagged', 'Sunday', '10:00', countdown=0)
        for client, path in ((self.client('member_u'), '/'), (m.app.test_client(), '/contact'), (self.client('member_u'), '/events')):
            r = client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn('cdx-card', r.get_data(as_text=True), path)

    def test_the_featured_event_shows_with_its_flyer_on_the_pages(self):
        future = (datetime.now(cd.TZ) + timedelta(days=30)).strftime('%Y-%m-%d')
        self.event('CD-Harvest Convention', future, '18:00', flyer='event_x.png')
        with m.app.app_context():
            eid = m.query_db("SELECT id FROM events WHERE title='CD-Harvest Convention'", one=True)['id']
        h = self.client('member_u').get('/').get_data(as_text=True)
        self.assertIn('CD-Harvest Convention', h)
        self.assertIn(f'/events/{eid}/flyer', h)
        self.assertIn('Coming up', h)
        self.assertNotIn('CD-Harvest', m.app.test_client().get('/login').get_data(as_text=True))    # not on pages that don't show it

    def test_names_are_escaped_and_links_are_not_invented(self):
        self.row('<script>alert(1)</script>', 'Every day', '12:00', '14:00', details='x')
        h = m.app.test_client().get('/contact').get_data(as_text=True)
        self.assertNotIn('<script>alert(1)</script>', h)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', h)
        self.assertNotIn('Order of service', h)                                              # no plan, so no link to one


class ManagingIt(CountdownCase):
    def test_schedule_form_saves_weeks_and_the_countdown_flag(self):
        self.admin.post('/schedule/add', data={'name': 'Monthly Vigil', 'day': 'Friday', 'start_time': '22:00', 'end_time': '23:00',
                                               'weeks': ['L', '1', 'junk'], 'countdown': 'on', 'is_active': 'on'})
        rid = self.n("SELECT MAX(id) FROM service_schedule")
        self.assertEqual(self.n("SELECT weeks FROM service_schedule WHERE id=?", rid), '1,L')            # tidy order, junk dropped
        self.assertEqual(self.n("SELECT countdown FROM service_schedule WHERE id=?", rid), 1)
        self.admin.post(f'/schedule/{rid}/edit', data={'name': 'Monthly Vigil', 'day': 'Friday', 'start_time': '22:00', 'is_active': 'on'})
        self.assertIsNone(self.n("SELECT weeks FROM service_schedule WHERE id=?", rid))
        self.assertEqual(self.n("SELECT countdown FROM service_schedule WHERE id=?", rid), 0)
        self.assertIn('data-weeks=', self.admin.get('/schedule').get_data(as_text=True))
        self.assertIn('Include in the “Next up” countdown', self.admin.get('/schedule').get_data(as_text=True))

    def test_a_countdown_needs_a_start_time(self):
        before = self.n("SELECT COUNT(*) FROM service_schedule")
        r = self.admin.post('/schedule/add', data={'name': 'No start', 'day': 'Sunday', 'countdown': 'on', 'is_active': 'on'}, follow_redirects=True)
        self.assertIn('start time so the countdown', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM service_schedule"), before)

    def test_the_starter_rows_get_their_weeks_and_the_worship_service_is_flagged(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO service_schedule (name, day, start_time, when_text, is_active) VALUES ('Last Friday Vigil','Friday','22:00','Last Friday of each month',1)")
            m.execute_db("INSERT INTO service_schedule (name, day, when_text, is_active) VALUES ('Zoe Young Adults Church','Sunday','2nd, 3rd & 4th Sunday of each month',1)")
            m.execute_db("INSERT INTO service_schedule (name, day, start_time, when_text, weeks, is_active) VALUES ('Custom','Sunday','10:00','Last Friday of each month','2',1)")
        m.init_db()
        self.assertEqual(self.n("SELECT weeks FROM service_schedule WHERE name='Last Friday Vigil'"), 'L')
        self.assertEqual(self.n("SELECT weeks FROM service_schedule WHERE name='Zoe Young Adults Church'"), '2,3,4')
        self.assertEqual(self.n("SELECT weeks FROM service_schedule WHERE name='Custom'"), '2')                   # someone's own setting is left alone

    def test_events_admins_can_feature_an_event_and_nobody_else_can(self):
        import io
        self.admin.post('/events/add', data={'title': 'CD-Featured', 'event_date': '2099-06-01', 'show_countdown': 'on'})
        eid = self.n("SELECT MAX(id) FROM events WHERE title='CD-Featured'")
        self.assertEqual(self.n("SELECT show_countdown FROM events WHERE id=?", eid), 1)
        self.admin.post(f'/events/{eid}/countdown')
        self.assertEqual(self.n("SELECT show_countdown FROM events WHERE id=?", eid), 0)
        self.admin.post(f'/events/{eid}/countdown')
        self.assertEqual(self.n("SELECT show_countdown FROM events WHERE id=?", eid), 1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM audit_log WHERE action='EVENT_COUNTDOWN' AND target_name='CD-Featured'"), 2)
        self.assertIn('Countdown on', self.admin.get('/events').get_data(as_text=True))
        for r in ALL_ROLES:
            if r not in EVENTS:
                self.assertTrue(is_blocked(self.client(r + '_u').post(f'/events/{eid}/countdown')), r)
        self.assertEqual(self.n("SELECT show_countdown FROM events WHERE id=?", eid), 1)
        self.assertNotIn('Countdown on', self.client('member_u').get('/events').get_data(as_text=True))       # members don't get the admin button


if __name__ == '__main__':
    unittest.main()
