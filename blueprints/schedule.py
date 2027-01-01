"""
Service Schedule

The church's weekly schedule (Sunday School, worship service, midweek
prayer, Zoe, ...) as structured rows instead of one free-text box. The public
Contact page, the FAQ assistant and anything else that needs "when do you
meet?" all read from here, so times are updated in ONE place.

Each row: a day (Sunday ... Saturday, or "Every day"), optional start/end
time, a name, optional details, an optional "when" note for patterns like
"2nd, 3rd & 4th Sunday of each month", how people can take part (in person /
Zoom / streamed live), an optional Zoom/join link, and an active switch.

Editing is for events admins and super admins (same people who run the
order of service). Reading is public (it is on the public Contact page).

Like giving.py and service.py, helpers from app.py are imported lazily.
"""

import re
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse

from flask import Blueprint, render_template, request, redirect, url_for, flash, session

from blueprints.countdown import WEEK_CHOICES

schedule_bp = Blueprint('schedule', __name__)

DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Every day']
_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


# ───────────────────────── helpers ─────────────────────────

def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def _events_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        if not _app().is_events_admin():
            flash('Access denied — events admin required.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated


def _t(value):
    """'HH:MM' (24h) -> datetime, or None."""
    try:
        return datetime.strptime(value, '%H:%M')
    except (TypeError, ValueError):
        return None


def _clock(d):
    return d.strftime('%I:%M %p').lstrip('0')      # 9:30 AM


@schedule_bp.app_template_filter('time_range')
def time_range(row):
    """'9:30–10:00 AM', '11:30 AM – 1:00 PM', '6:00 PM' or ''."""
    s, e = _t(row['start_time']), _t(row['end_time'])
    if not s:
        return ''
    if not e:
        return _clock(s)
    if s.strftime('%p') == e.strftime('%p'):
        return f"{s.strftime('%I:%M').lstrip('0')}–{_clock(e)}"
    return f"{_clock(s)} – {_clock(e)}"


def _modes(row):
    out = []
    if row['in_person']:
        out.append('In person')
    if row['zoom']:
        out.append('Zoom')
    if row['streamed']:
        out.append('Streamed live')
    return out


def schedule_groups():
    """Active rows grouped by day, in week order: [(day, [row, ...]), ...]."""
    rows = [dict(r) for r in _app().query_db("SELECT * FROM service_schedule WHERE is_active=1")]
    by_day = {}
    for r in sorted(rows, key=lambda r: (r['start_time'] or '99:99', r['id'])):
        by_day.setdefault(r['day'], []).append(r)
    return [(d, by_day[d]) for d in DAYS if d in by_day]


def schedule_as_text():
    """Plain-text version, for the FAQ assistant. '' if nothing is published."""
    lines = []
    for day, rows in schedule_groups():
        for r in rows:
            when = r['when_text'] or ('Every day' if day == 'Every day' else f'{day}s')
            bits = [f"{when}"]
            tr = time_range(r)
            if tr:
                bits.append(tr)
            line = f"• {r['name']} — " + ', '.join(bits)
            modes = _modes(r)
            if modes:
                line += f" ({' / '.join(modes)})"
            lines.append(line)
    return '\n'.join(lines)


def _safe_link(url):
    """Only http(s) links are kept (never javascript: or data: URLs)."""
    url = (url or '').strip()
    if not url:
        return None
    parts = urlparse(url)
    return url if parts.scheme in ('http', 'https') and parts.netloc else False


def _form_values():
    """Validated form fields, or (None, 'error message')."""
    name = request.form.get('name', '').strip()
    day = request.form.get('day', '')
    start = request.form.get('start_time', '').strip() or None
    end = request.form.get('end_time', '').strip() or None
    if not name:
        return None, 'Please give the service or meeting a name.'
    if day not in DAYS:
        return None, 'Please choose a day.'
    for label, v in (('start', start), ('end', end)):
        if v and not _TIME_RE.match(v):
            return None, f'The {label} time isn’t valid.'
    if end and not start:
        return None, 'Add a start time too, or clear the end time.'
    picked = request.form.getlist('weeks')
    weeks = ','.join(code for code, _ in WEEK_CHOICES if code in picked) or None
    countdown = 1 if request.form.get('countdown') else 0
    if countdown and not start:
        return None, 'Add a start time so the countdown knows when this begins.'
    link = _safe_link(request.form.get('join_link'))
    if link is False:
        return None, 'The join link must start with http:// or https://.'
    return {
        'name': name, 'day': day, 'start_time': start, 'end_time': end,
        'when_text': request.form.get('when_text', '').strip() or None,
        'details': request.form.get('details', '').strip() or None,
        'join_link': link, 'weeks': weeks, 'countdown': countdown,
        'in_person': 1 if request.form.get('in_person') else 0,
        'zoom': 1 if request.form.get('zoom') else 0,
        'streamed': 1 if request.form.get('streamed') else 0,
        'is_active': 1 if request.form.get('is_active') else 0,
    }, None


# ───────────────────────── admin screen ─────────────────────────

@schedule_bp.route('/schedule')
@_events_required
def index():
    a = _app()
    rows = [dict(r) for r in a.query_db("SELECT * FROM service_schedule")]
    order = {d: i for i, d in enumerate(DAYS)}
    rows.sort(key=lambda r: (order.get(r['day'], 99), r['start_time'] or '99:99', r['id']))
    for r in rows:
        r['modes'] = _modes(r)
    # The previous free-text schedule, shown for reference so nothing from it is lost
    # when the list above was created (it is still editable under Church Settings).
    legacy = a.get_church_settings()['service_times']
    return render_template('schedule.html', rows=rows, days=DAYS, week_choices=WEEK_CHOICES, legacy_text=(legacy or '').strip())


@schedule_bp.route('/schedule/add', methods=['POST'])
@_events_required
def add():
    a = _app()
    v, err = _form_values()
    if err:
        flash(err, 'danger')
        return redirect(url_for('schedule.index'))
    new_id = a.execute_db_get_id(
        """INSERT INTO service_schedule
           (name, day, start_time, end_time, when_text, details, join_link, in_person, zoom, streamed, is_active, weeks, countdown)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [v['name'], v['day'], v['start_time'], v['end_time'], v['when_text'], v['details'],
         v['join_link'], v['in_person'], v['zoom'], v['streamed'], v['is_active'], v['weeks'], v['countdown']])
    a.audit('SCHEDULE_ADDED', 'service_schedule', new_id, v['name'])
    flash('Added to the schedule.', 'success')
    return redirect(url_for('schedule.index'))


@schedule_bp.route('/schedule/<int:row_id>/edit', methods=['POST'])
@_events_required
def edit(row_id):
    a = _app()
    if not a.query_db("SELECT id FROM service_schedule WHERE id=?", [row_id], one=True):
        return redirect(url_for('schedule.index'))
    v, err = _form_values()
    if err:
        flash(err, 'danger')
        return redirect(url_for('schedule.index'))
    a.execute_db(
        """UPDATE service_schedule SET name=?, day=?, start_time=?, end_time=?, when_text=?, details=?,
           join_link=?, in_person=?, zoom=?, streamed=?, is_active=?, weeks=?, countdown=? WHERE id=?""",
        [v['name'], v['day'], v['start_time'], v['end_time'], v['when_text'], v['details'],
         v['join_link'], v['in_person'], v['zoom'], v['streamed'], v['is_active'], v['weeks'], v['countdown'], row_id])
    a.audit('SCHEDULE_EDITED', 'service_schedule', row_id, v['name'])
    flash('Schedule updated.', 'success')
    return redirect(url_for('schedule.index'))


@schedule_bp.route('/schedule/<int:row_id>/toggle', methods=['POST'])
@_events_required
def toggle(row_id):
    a = _app()
    row = a.query_db("SELECT * FROM service_schedule WHERE id=?", [row_id], one=True)
    if row:
        a.execute_db("UPDATE service_schedule SET is_active=? WHERE id=?", [0 if row['is_active'] else 1, row_id])
        a.audit('SCHEDULE_TOGGLED', 'service_schedule', row_id, row['name'])
    return redirect(url_for('schedule.index'))


@schedule_bp.route('/schedule/<int:row_id>/delete', methods=['POST'])
@_events_required
def delete(row_id):
    a = _app()
    row = a.query_db("SELECT * FROM service_schedule WHERE id=?", [row_id], one=True)
    if row:
        a.execute_db("DELETE FROM service_schedule WHERE id=?", [row_id])
        a.audit('SCHEDULE_DELETED', 'service_schedule', row_id, row['name'])
        flash('Removed from the schedule.', 'info')
    return redirect(url_for('schedule.index'))
