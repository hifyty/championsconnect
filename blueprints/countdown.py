"""
"Next up" countdown

Shows members and visitors how long until the next service (and, optionally, one featured event) on Home, the public
Contact page and the Events page, ticking live in the browser.

  * Services come from the Service Schedule. Tick "Include in the countdown" on the rows that should count (for example
    Sunday Worship Service) and, for monthly ones, which weeks of the month they fall on (1st, 2nd ... or Last). A service
    that is on right now shows as "Happening now" instead of a timer.
  * One featured event: an events admin ticks "Show a countdown" on an event (a convention, a conference ...). The
    nearest upcoming one appears with its flyer.
  * Everything is worked out in the church's own time zone (America/Edmonton) from the time-zone database, so it follows
    the law: Alberta moved to permanent daylight time ("Alberta Time", UTC-6 all year) in 2026.

Times are sent to the browser with their UTC offset, so the countdown is right wherever the person is reading it.
"""

import calendar
from datetime import date, datetime, time, timedelta

from datetime import timezone


def _fixed_alberta_time():
    """Alberta Time: UTC-6 all year (Alberta stopped changing its clocks in 2026). Only used if no time-zone data is available."""
    return timezone(timedelta(hours=-6), 'ABT')


def _load_tz():
    """The church's time zone, taken from the time-zone database so the countdown follows whatever the law says.
    (Alberta moved to permanent UTC-6 in 2026, and the database knows. Never hard-code daylight-saving rules here.)"""
    try:
        from zoneinfo import ZoneInfo
        try:                                           # the pip 'tzdata' package first: it is installed fresh with each deploy
            import importlib.resources as resources
            with resources.files('tzdata.zoneinfo.America').joinpath('Edmonton').open('rb') as fh:
                return ZoneInfo.from_file(fh, key='America/Edmonton')
        except Exception:
            pass
        return ZoneInfo('America/Edmonton')            # then the operating system's copy
    except Exception:
        print("[countdown] no time-zone data found; using Alberta Time (UTC-6). Add 'tzdata' to requirements.txt.")
        return _fixed_alberta_time()


TZ = _load_tz()

from flask import Blueprint, url_for, session

countdown_bp = Blueprint('countdown', __name__)

_WEEKDAYS = {'Monday': 0, 'Tuesday': 1, 'Wednesday': 2, 'Thursday': 3, 'Friday': 4, 'Saturday': 5, 'Sunday': 6}
SEARCH_DAYS = 40             # far enough ahead to find a "last Friday of the month" from any day
DEFAULT_LENGTH = timedelta(hours=2)
WEEK_CHOICES = (('1', '1st'), ('2', '2nd'), ('3', '3rd'), ('4', '4th'), ('L', 'Last'))


def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def parse_weeks(text):
    """'2,3,4' or 'L' -> {'2','3','4'} / {'L'}; blank means every week."""
    return {p.strip().upper() for p in (text or '').split(',') if p.strip().upper() in {'1', '2', '3', '4', 'L'}}


def occurs_on(row, day):
    """Does this schedule row take place on the calendar date `day`?"""
    name = row['day']
    if name != 'Every day' and _WEEKDAYS.get(name) != day.weekday():
        return False
    weeks = parse_weeks(row.get('weeks') if isinstance(row, dict) else row['weeks'])
    if not weeks:
        return True
    nth = (day.day - 1) // 7 + 1
    is_last = day.day + 7 > calendar.monthrange(day.year, day.month)[1]
    return str(nth) in weeks or ('L' in weeks and is_last)


def _clock(text):
    hh, mm = text.split(':')
    return time(int(hh), int(mm))


def _friendly(dt):
    hour = dt.hour % 12 or 12
    return f"{dt.strftime('%A, %B')} {dt.day} · {hour}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def next_service(now=None):
    """The service that is on now, or the next one to start: a dict, or None."""
    a = _app()
    now = now or datetime.now(TZ)
    rows = [dict(r) for r in a.query_db("SELECT * FROM service_schedule WHERE is_active=1 AND countdown=1")]
    best = None
    for offset in range(-1, SEARCH_DAYS):
        day = now.date() + timedelta(days=offset)
        for row in rows:
            if not row['start_time'] or not occurs_on(row, day):
                continue
            start = datetime.combine(day, _clock(row['start_time']), tzinfo=TZ)
            end = datetime.combine(day, _clock(row['end_time']), tzinfo=TZ) if row['end_time'] else start + DEFAULT_LENGTH
            if end <= start:
                end += timedelta(days=1)                      # runs past midnight
            ongoing = start <= now < end
            if not ongoing and start <= now:
                continue
            key = (0 if ongoing else 1, start)
            if best is None or key < best[0]:
                best = (key, row, start, end, ongoing)
    if best is None:
        return None
    _, row, start, end, ongoing = best
    plan = a.query_db("SELECT id FROM service_plans WHERE service_date=? AND is_published=1 ORDER BY id LIMIT 1", [start.date().isoformat()], one=True)
    return {
        'name': row['name'], 'start_iso': start.isoformat(), 'end_iso': end.isoformat(), 'label': _friendly(start),
        'ongoing': ongoing, 'details': row['details'], 'join_link': row['join_link'],
        'streamed': bool(row['streamed']), 'zoom': bool(row['zoom']), 'in_person': bool(row['in_person']),
        'plan_id': plan['id'] if plan else None,
    }


def featured_event(now=None):
    """The nearest upcoming event an events admin marked 'show a countdown': a dict, or None."""
    a = _app()
    now = now or datetime.now(TZ)
    for ev in a.query_db("SELECT * FROM events WHERE show_countdown=1 AND event_date>=? ORDER BY event_date, start_time, id",
                         [(now.date() - timedelta(days=1)).isoformat()]):
        try:
            day = datetime.strptime(ev['event_date'], '%Y-%m-%d').date()
            start = datetime.combine(day, _clock(ev['start_time']) if ev['start_time'] and ':' in ev['start_time'] and ev['start_time'][:2].isdigit() else time(0, 0), tzinfo=TZ)
        except (ValueError, TypeError):
            continue
        if start + timedelta(hours=12) < now:                  # an event day that has passed stays up until mid-day
            continue
        flyer = (ev['flyer_filename'] or '').rsplit('.', 1)[-1].lower()
        return {'id': ev['id'], 'title': ev['title'], 'start_iso': start.isoformat(), 'label': _friendly(start) if ev['start_time'] else start.strftime('%A, %B ') + str(start.day),
                'location': ev['location'], 'flyer_is_image': flyer in ('jpg', 'jpeg', 'png', 'gif', 'webp'), 'started': start <= now}
    return None


def _can_open_plan(plan_id):
    from blueprints import service
    plan = service._get_plan(plan_id)
    return bool(plan and 'user_id' in session and service._can_view(plan))


def get_countdown():
    """What the 'Next up' card needs (called from the template, so it only runs on pages that show it)."""
    svc, ev = next_service(), featured_event()
    if svc:
        svc['plan_link'] = url_for('service.view', plan_id=svc['plan_id']) if svc['plan_id'] and _can_open_plan(svc['plan_id']) else None
    return {'service': svc, 'event': ev} if (svc or ev) else None


@countdown_bp.app_context_processor
def _inject():
    return {'countdown': get_countdown}
