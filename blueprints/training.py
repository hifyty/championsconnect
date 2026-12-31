"""
Spiritual Development Training

Classes such as "Believers Class" and "Workers in Training", run in intakes
(cohorts, e.g. "Spring 2027"). The Training Admin (and super admin) manage
classes, intakes, students and the class manuals; members see the classes,
ask to join, and download the manuals of the classes they are in.

WHO CAN DO WHAT
  * Any signed-in member: see the classes, request a place in an open intake,
    withdraw their own request/registration, and download the manuals of a
    class they are registered in (status registered / active / completed).
    They never see other students.
  * Training admins / super admins: everything else -- classes, intakes,
    registrations (approve, decline, add a student directly, change status),
    manuals, reports and CSV exports. Every decision is audit-logged.

REGISTRATION STATUS
  requested  -> asked to join, waiting for a training admin
  registered -> has a place (counts toward capacity, can download manuals)
  active     -> currently attending (same access)
  completed  -> finished (keeps access to the manuals)
  dropped    -> left, or withdrew        declined -> request not accepted

MANUALS are stored inside the database (not on the server's disk, which Render's
free plan wipes on every redeploy). Only a short list of document types is
accepted; the file's first bytes must match its extension; size is capped; and a
download is always sent as an attachment so a file can never run in the browser.

Like the other modules, helpers from app.py are imported lazily.
"""

import csv  # noqa: F401  (SafeCsvWriter wraps csv.writer)
import io
import re
from datetime import date
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, Response

from finance_validation import clean_text, parse_iso_date, SafeCsvWriter

training_bp = Blueprint('training', __name__)

ALL_STATUSES = ('requested', 'registered', 'active', 'completed', 'dropped', 'declined')
ACCESS_STATUSES = ('registered', 'active', 'completed')     # may download manuals
SEAT_STATUSES = ('registered', 'active')                    # count toward an intake's capacity
STATUS_LABELS = {'requested': 'Requested', 'registered': 'Registered', 'active': 'Active',
                 'completed': 'Completed', 'dropped': 'Dropped', 'declined': 'Declined'}

MAX_MATERIAL_BYTES = 15 * 1024 * 1024
_OLE = (b'\xd0\xcf\x11\xe0',)
_ZIP = (b'PK\x03\x04',)
ALLOWED_TYPES = {      # extension: (content type sent on download, accepted first bytes or None for text)
    'pdf':  ('application/pdf', (b'%PDF',)),
    'docx': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', _ZIP),
    'doc':  ('application/msword', _OLE),
    'pptx': ('application/vnd.openxmlformats-officedocument.presentationml.presentation', _ZIP),
    'ppt':  ('application/vnd.ms-powerpoint', _OLE),
    'xlsx': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', _ZIP),
    'xls':  ('application/vnd.ms-excel', _OLE),
    'txt':  ('text/plain; charset=utf-8', None),
}


# ───────────────────────── helpers ─────────────────────────

def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def _today():
    return date.today().isoformat()


def _login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def _training_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        if not _app().is_training_admin():
            flash('Access denied — training admin required.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated


def _me():
    """The members row linked to the logged-in user (strictly by user_id, never by email)."""
    if 'user_id' not in session:
        return None
    return _app().query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)


def _blob(data):
    a = _app()
    if a.USE_POSTGRES:
        import psycopg2
        return psycopg2.Binary(data)
    return data


def _as_bytes(value):
    return bytes(value) if value is not None else b''


def _name(member):
    return f"{member['first_name']} {member['last_name']}".strip()


def _in(values):
    return ','.join('?' * len(values))


def _safe_filename(name, ext):
    base = re.sub(r'[^A-Za-z0-9._ -]+', '_', name or '').strip(' ._')[:80] or 'manual'
    return base if base.lower().endswith('.' + ext) else f'{base}.{ext}'


def _course_or_none(course_id):
    return _app().query_db("SELECT * FROM training_courses WHERE id=?", [course_id], one=True)


def _cohort_or_none(cohort_id):
    return _app().query_db(
        """SELECT c.*, k.name AS course_name FROM training_cohorts c
           JOIN training_courses k ON c.course_id = k.id WHERE c.id=?""", [cohort_id], one=True)


def _seats_used(cohort_id, excluding_registration=None):
    a = _app()
    sql = f"SELECT COUNT(*) AS n FROM training_registrations WHERE cohort_id=? AND status IN ({_in(SEAT_STATUSES)})"
    args = [cohort_id, *SEAT_STATUSES]
    if excluding_registration:
        sql += " AND id<>?"
        args.append(excluding_registration)
    return a.query_db(sql, args, one=True)['n']


def _has_seat(cohort, excluding_registration=None):
    return not cohort['capacity'] or _seats_used(cohort['id'], excluding_registration) < cohort['capacity']


def _can_download(material, member_id):
    a = _app()
    if a.is_training_admin():
        return True
    if not material['is_active'] or not member_id:
        return False
    row = a.query_db(
        f"""SELECT r.id FROM training_registrations r JOIN training_cohorts c ON r.cohort_id = c.id
            WHERE c.course_id=? AND r.member_id=? AND r.status IN ({_in(ACCESS_STATUSES)}) LIMIT 1""",
        [material['course_id'], member_id, *ACCESS_STATUSES], one=True)
    return row is not None


def _back(default_endpoint, **kw):
    return redirect(request.referrer or url_for(default_endpoint, **kw))


# ───────────────────────── members ─────────────────────────

@training_bp.route('/training')
@_login_required
def index():
    a = _app()
    me = _me()
    admin = a.is_training_admin()

    courses = [dict(c) for c in a.query_db(
        "SELECT * FROM training_courses WHERE is_active=1 ORDER BY sort_order, name")]
    my_regs = {}
    if me:
        for r in a.query_db("SELECT * FROM training_registrations WHERE member_id=?", [me['id']]):
            my_regs[r['cohort_id']] = dict(r)

    open_by_course, mine = {}, []
    for c in a.query_db("""SELECT c.*, k.name AS course_name FROM training_cohorts c
                           JOIN training_courses k ON c.course_id = k.id
                           WHERE c.is_active=1 AND k.is_active=1 ORDER BY c.start_date, c.name"""):
        c = dict(c)
        c['mine'] = my_regs.get(c['id'])
        c['full'] = bool(c['capacity']) and _seats_used(c['id']) >= c['capacity']
        if c['registration_open'] and not c['mine']:
            open_by_course.setdefault(c['course_id'], []).append(c)
        elif c['registration_open'] and c['mine'] and c['mine']['status'] in ('dropped', 'declined'):
            open_by_course.setdefault(c['course_id'], []).append(c)     # may ask again
        if c['mine']:
            mine.append(c)
    for c in courses:
        c['open_cohorts'] = open_by_course.get(c['id'], [])

    materials = []
    if me:
        course_ids = sorted({c['course_id'] for c in mine if c['mine']['status'] in ACCESS_STATUSES})
        if course_ids:
            materials = [dict(m_) for m_ in a.query_db(
                f"""SELECT m.id, m.course_id, m.title, m.description, m.version_label, m.filename, m.size_bytes,
                           k.name AS course_name
                    FROM training_materials m JOIN training_courses k ON m.course_id = k.id
                    WHERE m.is_active=1 AND m.course_id IN ({_in(course_ids)}) ORDER BY k.name, m.title""", course_ids)]

    pending = []
    if admin:
        pending = a.query_db(
            """SELECT r.id, r.requested_on, m.first_name, m.last_name, c.name AS cohort_name, c.id AS cohort_id, k.name AS course_name
               FROM training_registrations r JOIN members m ON r.member_id = m.id
               JOIN training_cohorts c ON r.cohort_id = c.id JOIN training_courses k ON c.course_id = k.id
               WHERE r.status='requested' ORDER BY r.requested_on, r.id LIMIT 50""")
    all_courses = [dict(c) for c in a.query_db("SELECT * FROM training_courses ORDER BY sort_order, name")] if admin else []
    return render_template('training_index.html', courses=courses, mine=mine, materials=materials, me=me,
                           admin=admin, pending=pending, all_courses=all_courses, labels=STATUS_LABELS,
                           access_statuses=ACCESS_STATUSES)


@training_bp.route('/training/cohorts/<int:cohort_id>/request', methods=['POST'])
@_login_required
def request_place(cohort_id):
    a = _app()
    me = _me()
    if not me:
        flash("Your login isn't linked to a member profile yet. Please ask an admin to link it, then try again.", 'warning')
        return redirect(url_for('training.index'))
    cohort = _cohort_or_none(cohort_id)
    if not cohort or not cohort['is_active'] or not cohort['registration_open']:
        flash('Registration for that class is not open.', 'warning')
        return redirect(url_for('training.index'))
    existing = a.query_db("SELECT * FROM training_registrations WHERE cohort_id=? AND member_id=?", [cohort_id, me['id']], one=True)
    if existing and existing['status'] not in ('dropped', 'declined'):
        flash(f"You already have a place or a pending request for {cohort['course_name']} ({cohort['name']}).", 'info')
        return redirect(url_for('training.index'))
    if existing:
        a.execute_db("UPDATE training_registrations SET status='requested', requested_on=?, decided_on=NULL, decided_by=NULL WHERE id=?",
                     [_today(), existing['id']])
        reg_id = existing['id']
    else:
        reg_id = a.execute_db_get_id(
            "INSERT INTO training_registrations (cohort_id, member_id, status, requested_on) VALUES (?,?,'requested',?)",
            [cohort_id, me['id'], _today()])
    a.audit('TRAINING_REQUESTED', 'training_registration', reg_id, _name(me), f"{cohort['course_name']} — {cohort['name']}")
    flash(f"Your request for {cohort['course_name']} ({cohort['name']}) has been sent. A training admin will confirm it.", 'success')
    return redirect(url_for('training.index'))


@training_bp.route('/training/registrations/<int:reg_id>/withdraw', methods=['POST'])
@_login_required
def withdraw(reg_id):
    a = _app()
    me = _me()
    reg = a.query_db("SELECT * FROM training_registrations WHERE id=?", [reg_id], one=True)
    if not reg or not me or reg['member_id'] != me['id']:
        flash("That registration isn't yours.", 'danger')
        return redirect(url_for('training.index'))
    if reg['status'] in ('requested', 'registered', 'active'):
        a.execute_db("UPDATE training_registrations SET status='dropped', decided_on=?, note=? WHERE id=?",
                     [_today(), 'Withdrawn by the student', reg_id])
        cohort = _cohort_or_none(reg['cohort_id'])
        a.audit('TRAINING_WITHDRAWN', 'training_registration', reg_id, _name(me),
                f"{cohort['course_name']} — {cohort['name']}" if cohort else '')
        flash('You have withdrawn from that class.', 'info')
    return redirect(url_for('training.index'))


@training_bp.route('/training/materials/<int:material_id>/download')
@_login_required
def download(material_id):
    a = _app()
    mat = a.query_db("SELECT * FROM training_materials WHERE id=?", [material_id], one=True)
    me = _me()
    if not mat or not _can_download(mat, me['id'] if me else None):
        flash("That file isn't available to you. Manuals are for registered students of the class.", 'warning')
        return redirect(url_for('training.index'))
    a.execute_db("INSERT INTO training_downloads (material_id, user_id, member_id, downloaded_on) VALUES (?,?,?,?)",
                 [material_id, session['user_id'], me['id'] if me else None, _today()])
    return Response(_as_bytes(mat['data']), mimetype=mat['content_type'], headers={
        'Content-Disposition': f'attachment; filename="{mat["filename"]}"',
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'private, no-store',
    })


# ───────────────────────── training admins: classes & intakes ─────────────────────────

def _course_fields():
    name, err = clean_text(request.form.get('name'), 'The class name', 100)
    if not err and not name:
        err = 'Please give the class a name.'
    desc = None
    if not err:
        desc, err = clean_text(request.form.get('description'), 'The description', 500)
    return name, desc, err


@training_bp.route('/training/courses/add', methods=['POST'])
@_training_required
def add_course():
    a = _app()
    name, desc, err = _course_fields()
    if not err and a.query_db("SELECT id FROM training_courses WHERE LOWER(name)=?", [name.lower()], one=True):
        err = 'A class with that name already exists.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('training.index'))
    top = a.query_db("SELECT COALESCE(MAX(sort_order),0) AS m FROM training_courses", one=True)['m']
    cid = a.execute_db_get_id("INSERT INTO training_courses (name, description, is_active, sort_order, created_on) VALUES (?,?,1,?,?)",
                              [name, desc, top + 1, _today()])
    a.audit('TRAINING_COURSE_ADDED', 'training_course', cid, name)
    flash('Class added. Now add an intake and upload its manuals.', 'success')
    return redirect(url_for('training.course', course_id=cid))


@training_bp.route('/training/courses/<int:course_id>/edit', methods=['POST'])
@_training_required
def edit_course(course_id):
    a = _app()
    if not _course_or_none(course_id):
        return redirect(url_for('training.index'))
    name, desc, err = _course_fields()
    if not err and a.query_db("SELECT id FROM training_courses WHERE LOWER(name)=? AND id<>?", [name.lower(), course_id], one=True):
        err = 'Another class already has that name.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('training.course', course_id=course_id))
    a.execute_db("UPDATE training_courses SET name=?, description=? WHERE id=?", [name, desc, course_id])
    a.audit('TRAINING_COURSE_EDITED', 'training_course', course_id, name)
    flash('Class updated.', 'success')
    return redirect(url_for('training.course', course_id=course_id))


@training_bp.route('/training/courses/<int:course_id>/toggle', methods=['POST'])
@_training_required
def toggle_course(course_id):
    a = _app()
    c = _course_or_none(course_id)
    if c:
        a.execute_db("UPDATE training_courses SET is_active=? WHERE id=?", [0 if c['is_active'] else 1, course_id])
        a.audit('TRAINING_COURSE_TOGGLED', 'training_course', course_id, c['name'], 'hidden' if c['is_active'] else 'shown')
    return redirect(url_for('training.course', course_id=course_id))


@training_bp.route('/training/courses/<int:course_id>')
@_training_required
def course(course_id):
    a = _app()
    c = _course_or_none(course_id)
    if not c:
        flash('That class could not be found.', 'danger')
        return redirect(url_for('training.index'))
    cohorts = []
    for k in a.query_db("SELECT * FROM training_cohorts WHERE course_id=? ORDER BY start_date DESC, id DESC", [course_id]):
        k = dict(k)
        counts = {s: 0 for s in ALL_STATUSES}
        for r in a.query_db("SELECT status, COUNT(*) AS n FROM training_registrations WHERE cohort_id=? GROUP BY status", [k['id']]):
            counts[r['status']] = r['n']
        k['counts'] = counts
        cohorts.append(k)
    materials = [dict(x) for x in a.query_db(
        """SELECT m.id, m.title, m.description, m.version_label, m.filename, m.size_bytes, m.is_active, m.uploaded_on,
                  (SELECT COUNT(*) FROM training_downloads d WHERE d.material_id = m.id) AS downloads
           FROM training_materials m WHERE m.course_id=? ORDER BY m.title""", [course_id])]
    return render_template('training_course.html', course=c, cohorts=cohorts, materials=materials,
                           max_mb=MAX_MATERIAL_BYTES // (1024 * 1024), types=sorted(ALLOWED_TYPES))


def _cohort_fields():
    name, err = clean_text(request.form.get('name'), 'The intake name', 100)
    if not err and not name:
        err = 'Please name the intake, for example "Spring 2027".'
    start = end = capacity = notes = None
    if not err and request.form.get('start_date', '').strip():
        start, err = parse_iso_date(request.form.get('start_date'), max_future_days=3650)
    if not err and request.form.get('end_date', '').strip():
        end, err = parse_iso_date(request.form.get('end_date'), max_future_days=3650)
    if not err and start and end and end < start:
        err = 'The end date cannot be before the start date.'
    raw_cap = request.form.get('capacity', '').strip()
    if not err and raw_cap:
        if not raw_cap.isascii() or not raw_cap.isdigit() or not 1 <= int(raw_cap) <= 1000:
            err = 'Capacity must be a whole number from 1 to 1000 (or leave it blank for no limit).'
        else:
            capacity = int(raw_cap)
    if not err:
        notes, err = clean_text(request.form.get('notes'), 'Notes', 300)
    return {'name': name, 'start_date': start, 'end_date': end, 'capacity': capacity, 'notes': notes,
            'registration_open': 1 if request.form.get('registration_open') else 0}, err


@training_bp.route('/training/courses/<int:course_id>/cohorts/add', methods=['POST'])
@_training_required
def add_cohort(course_id):
    a = _app()
    c = _course_or_none(course_id)
    if not c:
        return redirect(url_for('training.index'))
    v, err = _cohort_fields()
    if err:
        flash(err, 'danger')
        return redirect(url_for('training.course', course_id=course_id))
    kid = a.execute_db_get_id(
        """INSERT INTO training_cohorts (course_id, name, start_date, end_date, capacity, registration_open, is_active, notes, created_on)
           VALUES (?,?,?,?,?,?,1,?,?)""",
        [course_id, v['name'], v['start_date'], v['end_date'], v['capacity'], v['registration_open'], v['notes'], _today()])
    a.audit('TRAINING_COHORT_ADDED', 'training_cohort', kid, f"{c['name']} — {v['name']}")
    flash('Intake added.', 'success')
    return redirect(url_for('training.cohort', cohort_id=kid))


@training_bp.route('/training/cohorts/<int:cohort_id>/edit', methods=['POST'])
@_training_required
def edit_cohort(cohort_id):
    a = _app()
    k = _cohort_or_none(cohort_id)
    if not k:
        return redirect(url_for('training.index'))
    v, err = _cohort_fields()
    if not err and v['capacity'] and v['capacity'] < _seats_used(cohort_id):
        err = f"{_seats_used(cohort_id)} students already hold a place, so the capacity can't be lower than that."
    if err:
        flash(err, 'danger')
        return redirect(url_for('training.cohort', cohort_id=cohort_id))
    a.execute_db("""UPDATE training_cohorts SET name=?, start_date=?, end_date=?, capacity=?, registration_open=?, notes=?
                    WHERE id=?""",
                 [v['name'], v['start_date'], v['end_date'], v['capacity'], v['registration_open'], v['notes'], cohort_id])
    a.audit('TRAINING_COHORT_EDITED', 'training_cohort', cohort_id, f"{k['course_name']} — {v['name']}")
    flash('Intake updated.', 'success')
    return redirect(url_for('training.cohort', cohort_id=cohort_id))


@training_bp.route('/training/cohorts/<int:cohort_id>')
@_training_required
def cohort(cohort_id):
    a = _app()
    k = _cohort_or_none(cohort_id)
    if not k:
        flash('That intake could not be found.', 'danger')
        return redirect(url_for('training.index'))
    roster = [dict(r) for r in a.query_db(
        """SELECT r.*, m.first_name, m.last_name, m.email, m.phone, m.user_id
           FROM training_registrations r JOIN members m ON r.member_id = m.id
           WHERE r.cohort_id=? ORDER BY m.first_name, m.last_name""", [cohort_id])]
    counts = {s: 0 for s in ALL_STATUSES}
    for r in roster:
        counts[r['status']] += 1
    available = [dict(m_) for m_ in a.query_db(
        """SELECT id, first_name, last_name, user_id FROM members
           WHERE status='active' AND id NOT IN (SELECT member_id FROM training_registrations WHERE cohort_id=?)
           ORDER BY first_name, last_name""", [cohort_id])]
    return render_template('training_cohort.html', cohort=k, roster=roster, counts=counts, available=available,
                           labels=STATUS_LABELS, statuses=ALL_STATUSES, seats=_seats_used(cohort_id))


# ───────────────────────── training admins: students ─────────────────────────

def _set_status(reg, new_status, note=None):
    """Apply a status change with the capacity rule. Returns an error message or None."""
    a = _app()
    cohort = _cohort_or_none(reg['cohort_id'])
    if new_status in SEAT_STATUSES and reg['status'] not in SEAT_STATUSES and not _has_seat(cohort, reg['id']):
        return f"This intake is full (capacity {cohort['capacity']}). Raise the capacity first, or choose another intake."
    completed_on = _today() if new_status == 'completed' else None
    a.execute_db("""UPDATE training_registrations SET status=?, decided_on=?, decided_by=?, completed_on=?, note=COALESCE(?, note)
                    WHERE id=?""", [new_status, _today(), session['user_id'], completed_on, note, reg['id']])
    return None


@training_bp.route('/training/registrations/<int:reg_id>/status', methods=['POST'])
@_training_required
def set_status(reg_id):
    a = _app()
    reg = a.query_db("SELECT * FROM training_registrations WHERE id=?", [reg_id], one=True)
    if not reg:
        flash('That registration could not be found.', 'danger')
        return redirect(url_for('training.index'))
    new_status = request.form.get('status', '')
    if new_status not in ALL_STATUSES:
        flash('Please choose a status from the list.', 'danger')
        return _back('training.cohort', cohort_id=reg['cohort_id'])
    err = _set_status(reg, new_status)
    member = a.query_db("SELECT * FROM members WHERE id=?", [reg['member_id']], one=True)
    k = _cohort_or_none(reg['cohort_id'])
    if err:
        flash(err, 'danger')
    else:
        a.audit('TRAINING_STATUS_CHANGED', 'training_registration', reg_id, _name(member),
                f"{k['course_name']} — {k['name']}: {reg['status']} → {new_status}")
        flash(f"{_name(member)} is now {STATUS_LABELS[new_status].lower()}.", 'success')
    return _back('training.cohort', cohort_id=reg['cohort_id'])


@training_bp.route('/training/cohorts/<int:cohort_id>/students/add', methods=['POST'])
@_training_required
def add_student(cohort_id):
    a = _app()
    k = _cohort_or_none(cohort_id)
    if not k:
        return redirect(url_for('training.index'))
    try:
        member_id = int(request.form.get('member_id', ''))
    except ValueError:
        member_id = None
    member = a.query_db("SELECT * FROM members WHERE id=?", [member_id], one=True) if member_id else None
    if not member:
        flash('Please choose a member from the list.', 'danger')
        return redirect(url_for('training.cohort', cohort_id=cohort_id))
    existing = a.query_db("SELECT * FROM training_registrations WHERE cohort_id=? AND member_id=?", [cohort_id, member_id], one=True)
    if existing and existing['status'] in ACCESS_STATUSES + ('requested',):
        flash(f"{_name(member)} is already on this intake ({STATUS_LABELS[existing['status']].lower()}). Change their status from the list instead.", 'info')
        return redirect(url_for('training.cohort', cohort_id=cohort_id))
    if not _has_seat(k):
        flash(f"This intake is full (capacity {k['capacity']}). Raise the capacity first.", 'danger')
        return redirect(url_for('training.cohort', cohort_id=cohort_id))
    if existing:
        a.execute_db("UPDATE training_registrations SET status='registered', decided_on=?, decided_by=?, completed_on=NULL WHERE id=?",
                     [_today(), session['user_id'], existing['id']])
        reg_id = existing['id']
    else:
        reg_id = a.execute_db_get_id(
            """INSERT INTO training_registrations (cohort_id, member_id, status, requested_on, decided_on, decided_by)
               VALUES (?,?,'registered',?,?,?)""", [cohort_id, member_id, _today(), _today(), session['user_id']])
    a.audit('TRAINING_STUDENT_ADDED', 'training_registration', reg_id, _name(member), f"{k['course_name']} — {k['name']}")
    flash(f"{_name(member)} was added as a registered student.", 'success')
    return redirect(url_for('training.cohort', cohort_id=cohort_id))


@training_bp.route('/training/registrations/<int:reg_id>/remove', methods=['POST'])
@_training_required
def remove_registration(reg_id):
    a = _app()
    reg = a.query_db("SELECT * FROM training_registrations WHERE id=?", [reg_id], one=True)
    if reg:
        member = a.query_db("SELECT * FROM members WHERE id=?", [reg['member_id']], one=True)
        k = _cohort_or_none(reg['cohort_id'])
        a.audit('TRAINING_REGISTRATION_REMOVED', 'training_registration', reg_id, _name(member),
                f"{k['course_name']} — {k['name']} (was {reg['status']})")
        a.execute_db("DELETE FROM training_registrations WHERE id=?", [reg_id])
        flash(f"{_name(member)} was removed from the intake.", 'info')
        return redirect(url_for('training.cohort', cohort_id=reg['cohort_id']))
    return redirect(url_for('training.index'))


# ───────────────────────── training admins: manuals ─────────────────────────

@training_bp.route('/training/courses/<int:course_id>/materials/add', methods=['POST'])
@_training_required
def add_material(course_id):
    a = _app()
    c = _course_or_none(course_id)
    if not c:
        return redirect(url_for('training.index'))
    back = redirect(url_for('training.course', course_id=course_id))
    file = request.files.get('file')
    if not file or not (file.filename or '').strip():
        flash('Please choose a file to upload.', 'danger')
        return back
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in ALLOWED_TYPES:
        flash(f"That file type isn't accepted. Allowed: {', '.join(sorted(ALLOWED_TYPES))}.", 'danger')
        return back
    data = file.read(MAX_MATERIAL_BYTES + 1)
    if not data:
        flash('That file is empty.', 'danger')
        return back
    if len(data) > MAX_MATERIAL_BYTES:
        flash(f'That file is too large. The limit is {MAX_MATERIAL_BYTES // (1024 * 1024)} MB.', 'danger')
        return back
    content_type, magics = ALLOWED_TYPES[ext]
    if magics is not None and not any(data.startswith(mg) for mg in magics):
        flash(f"That file doesn't look like a real .{ext} document, so it wasn't uploaded.", 'danger')
        return back
    if magics is None:
        try:
            data.decode('utf-8')
        except UnicodeDecodeError:
            flash('Text files must be saved as UTF-8.', 'danger')
            return back
    title, err = clean_text(request.form.get('title'), 'The title', 150)
    desc = version = None
    if not err:
        desc, err = clean_text(request.form.get('description'), 'The description', 300)
    if not err:
        version, err = clean_text(request.form.get('version_label'), 'The version', 40)
    if err:
        flash(err, 'danger')
        return back
    filename = _safe_filename(file.filename.rsplit('.', 1)[0], ext)
    title = title or filename.rsplit('.', 1)[0]
    mid = a.execute_db_get_id(
        """INSERT INTO training_materials (course_id, title, description, version_label, filename, content_type, size_bytes, data, is_active, uploaded_by, uploaded_on)
           VALUES (?,?,?,?,?,?,?,?,1,?,?)""",
        [course_id, title, desc, version, filename, content_type, len(data), _blob(data), session['user_id'], _today()])
    a.audit('TRAINING_MATERIAL_ADDED', 'training_material', mid, title, f"{c['name']}: {filename}, {len(data) // 1024} KB")
    flash('Manual uploaded. Registered students of this class can now download it.', 'success')
    return back


@training_bp.route('/training/materials/<int:material_id>/toggle', methods=['POST'])
@_training_required
def toggle_material(material_id):
    a = _app()
    m_ = a.query_db("SELECT id, course_id, title, is_active FROM training_materials WHERE id=?", [material_id], one=True)
    if not m_:
        return redirect(url_for('training.index'))
    a.execute_db("UPDATE training_materials SET is_active=? WHERE id=?", [0 if m_['is_active'] else 1, material_id])
    a.audit('TRAINING_MATERIAL_TOGGLED', 'training_material', material_id, m_['title'], 'hidden' if m_['is_active'] else 'shown')
    return redirect(url_for('training.course', course_id=m_['course_id']))


@training_bp.route('/training/materials/<int:material_id>/delete', methods=['POST'])
@_training_required
def delete_material(material_id):
    a = _app()
    m_ = a.query_db("SELECT id, course_id, title, filename FROM training_materials WHERE id=?", [material_id], one=True)
    if not m_:
        return redirect(url_for('training.index'))
    a.audit('TRAINING_MATERIAL_DELETED', 'training_material', material_id, m_['title'], m_['filename'])
    a.execute_db("DELETE FROM training_downloads WHERE material_id=?", [material_id])
    a.execute_db("DELETE FROM training_materials WHERE id=?", [material_id])
    flash('Manual deleted.', 'info')
    return redirect(url_for('training.course', course_id=m_['course_id']))


# ───────────────────────── training admins: reports ─────────────────────────

def _report_rows():
    a = _app()
    rows = []
    for k in a.query_db("""SELECT c.*, k.name AS course_name FROM training_cohorts c
                           JOIN training_courses k ON c.course_id = k.id ORDER BY c.start_date DESC, c.id DESC"""):
        k = dict(k)
        counts = {s: 0 for s in ALL_STATUSES}
        for r in a.query_db("SELECT status, COUNT(*) AS n FROM training_registrations WHERE cohort_id=? GROUP BY status", [k['id']]):
            counts[r['status']] = r['n']
        k['counts'] = counts
        k['ever'] = counts['registered'] + counts['active'] + counts['completed'] + counts['dropped']
        rows.append(k)
    return rows


@training_bp.route('/training/reports')
@_training_required
def reports():
    a = _app()
    rows = _report_rows()
    months = {}
    for r in a.query_db("SELECT requested_on, completed_on, status FROM training_registrations"):
        if r['requested_on']:
            months.setdefault(str(r['requested_on'])[:7], {'requests': 0, 'completed': 0})['requests'] += 1
        if r['completed_on']:
            months.setdefault(str(r['completed_on'])[:7], {'requests': 0, 'completed': 0})['completed'] += 1
    by_month = [(k, v) for k, v in sorted(months.items(), reverse=True)]
    totals = {s: sum(r['counts'][s] for r in rows) for s in ALL_STATUSES}
    totals['ever'] = sum(r['ever'] for r in rows)
    return render_template('training_reports.html', rows=rows, by_month=by_month, totals=totals, labels=STATUS_LABELS)


@training_bp.route('/training/reports.csv')
@_training_required
def reports_csv():
    a = _app()
    out = io.StringIO()
    w = SafeCsvWriter(out)
    w.writerow(['Class', 'Intake', 'Starts', 'Ends', 'Capacity'] + [STATUS_LABELS[s] for s in ALL_STATUSES] + ['Ever registered'])
    for r in _report_rows():
        w.writerow([r['course_name'], r['name'], r['start_date'] or '', r['end_date'] or '', r['capacity'] or ''] +
                   [r['counts'][s] for s in ALL_STATUSES] + [r['ever']])
    a.audit('TRAINING_REPORT_EXPORTED', 'training_report', None, None, 'summary')
    return Response(out.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename=training_summary.csv'})


@training_bp.route('/training/cohorts/<int:cohort_id>/export.csv')
@_training_required
def cohort_csv(cohort_id):
    a = _app()
    k = _cohort_or_none(cohort_id)
    if not k:
        return redirect(url_for('training.index'))
    out = io.StringIO()
    w = SafeCsvWriter(out)
    w.writerow(['Class', 'Intake', 'Student', 'Email', 'Phone', 'Status', 'Requested on', 'Decided on', 'Completed on'])
    for r in a.query_db(
            """SELECT r.*, m.first_name, m.last_name, m.email, m.phone FROM training_registrations r
               JOIN members m ON r.member_id = m.id WHERE r.cohort_id=? ORDER BY m.first_name, m.last_name""", [cohort_id]):
        w.writerow([k['course_name'], k['name'], f"{r['first_name']} {r['last_name']}", r['email'] or '', r['phone'] or '',
                    STATUS_LABELS.get(r['status'], r['status']), r['requested_on'] or '', r['decided_on'] or '', r['completed_on'] or ''])
    a.audit('TRAINING_ROSTER_EXPORTED', 'training_cohort', cohort_id, f"{k['course_name']} — {k['name']}")
    return Response(out.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename=training_roster_{cohort_id}.csv'})
