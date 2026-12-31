"""
Departments (serving teams)

Ministries (Zoe, Teenagers, Men of Valour, Blessed Women, Prayer Band, Children's) are the
groups people BELONG to -- who gathers. Departments (Choir, Media, Technical, Ushering,
Protocol, Welfare ...) are the teams that make services and church life happen -- who serves.
Church software generally keeps these two ideas apart: a group is who gathers; a serving team
is who makes it happen. Both show on one "Ministries & Departments" page.

  * Public: each department has a page (what it does, when it meets, how to serve, a contact
    address). Names of the people on a team are NEVER shown to the public; signed-in members
    see the department heads.
  * Events admins and super admins create and edit departments and manage each team's roster
    (head / assistant / member).
  * A department can be picked in the Order of Service editor to add its whole team to a part.
  * Members see the departments they serve in on their Home page.

Like the other modules, helpers from app.py are imported lazily.
"""

import re
from datetime import date
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, abort

from finance_validation import clean_text

departments_bp = Blueprint('departments', __name__)

ROLES = ('head', 'assistant', 'member')
ROLE_LABELS = {'head': 'Head', 'assistant': 'Assistant', 'member': 'Member'}
RESERVED_SLUGS = {'manage', 'new', 'add'}
_EMAIL_RE = re.compile(r'^[^@\s<>"]+@[^@\s<>"]+\.[^@\s<>"]+$')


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


def _me():
    if 'user_id' not in session:
        return None
    return _app().query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)


def _slugify(name):
    slug = re.sub(r'[^a-z0-9]+', '-', (name or '').lower()).strip('-')[:40] or 'department'
    return slug + '-team' if slug in RESERVED_SLUGS else slug


def _unique_slug(name, exclude_id=None):
    a = _app()
    base, n = _slugify(name), 1
    while True:
        slug = base if n == 1 else f'{base}-{n}'
        row = a.query_db("SELECT id FROM departments WHERE slug=?", [slug], one=True)
        if not row or row['id'] == exclude_id:
            return slug
        n += 1


def my_departments(member_id):
    """The active departments a member serves in, for the Home page."""
    if not member_id:
        return []
    return [dict(r) for r in _app().query_db(
        """SELECT d.name, d.slug, d.icon, dm.role FROM department_members dm
           JOIN departments d ON dm.department_id = d.id
           WHERE dm.member_id=? AND d.is_active=1 ORDER BY d.sort_order, d.name""", [member_id])]


def active_departments():
    return [dict(r) for r in _app().query_db(
        "SELECT * FROM departments WHERE is_active=1 ORDER BY sort_order, name")]


# ───────────────────────── public page ─────────────────────────

@departments_bp.route('/departments/<slug>')
def page(slug):
    a = _app()
    dept = a.query_db("SELECT * FROM departments WHERE slug=? AND is_active=1", [slug], one=True)
    if not dept:
        abort(404)
    signed_in = 'user_id' in session
    leaders, my_role = [], None
    if signed_in:                                     # names are for signed-in members only
        leaders = [dict(r) for r in a.query_db(
            """SELECT m.first_name, m.last_name, dm.role FROM department_members dm JOIN members m ON dm.member_id = m.id
               WHERE dm.department_id=? AND dm.role IN ('head','assistant')
               ORDER BY CASE dm.role WHEN 'head' THEN 0 ELSE 1 END, m.first_name""", [dept['id']])]
        me = _me()
        if me:
            row = a.query_db("SELECT role FROM department_members WHERE department_id=? AND member_id=?", [dept['id'], me['id']], one=True)
            my_role = row['role'] if row else None
    return render_template('department.html', dept=dept, leaders=leaders, my_role=my_role, labels=ROLE_LABELS,
                           settings=a.get_church_settings(), is_logged_in=signed_in)


# ───────────────────────── events admins: departments ─────────────────────────

def _fields():
    name, err = clean_text(request.form.get('name'), 'The name', 80)
    if not err and not name:
        err = 'Please give the department a name.'
    out = {'name': name}
    for field, label, limit in (('tagline', 'The tagline', 140), ('description', 'The description', 1500),
                                ('meets', '"When we meet"', 200), ('how_to_join', '"How to serve"', 500), ('icon', 'The icon', 8)):
        if err:
            break
        out[field], err = clean_text(request.form.get(field), label, limit)
    if not err:
        email, err = clean_text(request.form.get('contact_email'), 'The contact email', 120)
        if not err and email and not _EMAIL_RE.match(email):
            err = 'That contact email does not look right.'
        out['contact_email'] = email
    out['icon'] = out.get('icon') or '🙌'
    return out, err


@departments_bp.route('/departments/manage')
@_events_required
def manage():
    a = _app()
    rows = [dict(r) for r in a.query_db(
        """SELECT d.*, (SELECT COUNT(*) FROM department_members x WHERE x.department_id = d.id) AS people
           FROM departments d ORDER BY d.sort_order, d.name""")]
    return render_template('departments_manage.html', departments=rows)


@departments_bp.route('/departments/manage/add', methods=['POST'])
@_events_required
def add():
    a = _app()
    v, err = _fields()
    if not err and a.query_db("SELECT id FROM departments WHERE LOWER(name)=?", [v['name'].lower()], one=True):
        err = 'A department with that name already exists.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('departments.manage'))
    top = a.query_db("SELECT COALESCE(MAX(sort_order),0) AS m FROM departments", one=True)['m']
    did = a.execute_db_get_id(
        """INSERT INTO departments (name, slug, tagline, description, meets, how_to_join, contact_email, icon, is_active, sort_order, created_on)
           VALUES (?,?,?,?,?,?,?,?,1,?,?)""",
        [v['name'], _unique_slug(v['name']), v['tagline'], v['description'], v['meets'], v['how_to_join'], v['contact_email'], v['icon'],
         top + 1, date.today().isoformat()])
    a.audit('DEPARTMENT_ADDED', 'department', did, v['name'])
    flash('Department added. Add its details and team below.', 'success')
    return redirect(url_for('departments.edit_page', dept_id=did))


@departments_bp.route('/departments/manage/<int:dept_id>')
@_events_required
def edit_page(dept_id):
    a = _app()
    dept = a.query_db("SELECT * FROM departments WHERE id=?", [dept_id], one=True)
    if not dept:
        flash('That department could not be found.', 'danger')
        return redirect(url_for('departments.manage'))
    roster = [dict(r) for r in a.query_db(
        """SELECT dm.id, dm.role, dm.joined_on, m.first_name, m.last_name, m.user_id FROM department_members dm
           JOIN members m ON dm.member_id = m.id WHERE dm.department_id=?
           ORDER BY CASE dm.role WHEN 'head' THEN 0 WHEN 'assistant' THEN 1 ELSE 2 END, m.first_name, m.last_name""", [dept_id])]
    available = [dict(r) for r in a.query_db(
        """SELECT id, first_name, last_name, user_id FROM members WHERE status='active'
           AND id NOT IN (SELECT member_id FROM department_members WHERE department_id=?) ORDER BY first_name, last_name""", [dept_id])]
    return render_template('department_edit.html', dept=dept, roster=roster, available=available, roles=ROLES, labels=ROLE_LABELS)


@departments_bp.route('/departments/manage/<int:dept_id>/edit', methods=['POST'])
@_events_required
def edit(dept_id):
    a = _app()
    dept = a.query_db("SELECT * FROM departments WHERE id=?", [dept_id], one=True)
    if not dept:
        return redirect(url_for('departments.manage'))
    v, err = _fields()
    if not err and a.query_db("SELECT id FROM departments WHERE LOWER(name)=? AND id<>?", [v['name'].lower(), dept_id], one=True):
        err = 'Another department already has that name.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('departments.edit_page', dept_id=dept_id))
    slug = dept['slug'] if v['name'] == dept['name'] else _unique_slug(v['name'], exclude_id=dept_id)
    a.execute_db("""UPDATE departments SET name=?, slug=?, tagline=?, description=?, meets=?, how_to_join=?, contact_email=?, icon=? WHERE id=?""",
                 [v['name'], slug, v['tagline'], v['description'], v['meets'], v['how_to_join'], v['contact_email'], v['icon'], dept_id])
    a.audit('DEPARTMENT_EDITED', 'department', dept_id, v['name'])
    flash('Department updated.', 'success')
    return redirect(url_for('departments.edit_page', dept_id=dept_id))


@departments_bp.route('/departments/manage/<int:dept_id>/toggle', methods=['POST'])
@_events_required
def toggle(dept_id):
    a = _app()
    d = a.query_db("SELECT * FROM departments WHERE id=?", [dept_id], one=True)
    if d:
        a.execute_db("UPDATE departments SET is_active=? WHERE id=?", [0 if d['is_active'] else 1, dept_id])
        a.audit('DEPARTMENT_TOGGLED', 'department', dept_id, d['name'], 'hidden' if d['is_active'] else 'shown')
    return redirect(url_for('departments.edit_page', dept_id=dept_id))


# ───────────────────────── events admins: the team ─────────────────────────

@departments_bp.route('/departments/manage/<int:dept_id>/members/add', methods=['POST'])
@_events_required
def add_member(dept_id):
    a = _app()
    d = a.query_db("SELECT * FROM departments WHERE id=?", [dept_id], one=True)
    if not d:
        return redirect(url_for('departments.manage'))
    back = redirect(url_for('departments.edit_page', dept_id=dept_id))
    role = request.form.get('role', 'member')
    try:
        member_id = int(request.form.get('member_id', ''))
    except ValueError:
        member_id = None
    member = a.query_db("SELECT * FROM members WHERE id=?", [member_id], one=True) if member_id else None
    if not member or role not in ROLES:
        flash('Please choose a member and a role from the lists.', 'danger')
        return back
    if a.query_db("SELECT id FROM department_members WHERE department_id=? AND member_id=?", [dept_id, member_id], one=True):
        flash(f"{member['first_name']} {member['last_name']} is already on this team.", 'info')
        return back
    rid = a.execute_db_get_id("INSERT INTO department_members (department_id, member_id, role, joined_on) VALUES (?,?,?,?)",
                              [dept_id, member_id, role, date.today().isoformat()])
    a.audit('DEPARTMENT_MEMBER_ADDED', 'department_member', rid, f"{member['first_name']} {member['last_name']}", f"{d['name']} as {role}")
    flash(f"{member['first_name']} {member['last_name']} was added as {ROLE_LABELS[role].lower()}.", 'success')
    return back


@departments_bp.route('/departments/manage/members/<int:dm_id>/role', methods=['POST'])
@_events_required
def set_role(dm_id):
    a = _app()
    row = a.query_db("SELECT * FROM department_members WHERE id=?", [dm_id], one=True)
    if not row:
        return redirect(url_for('departments.manage'))
    role = request.form.get('role', '')
    if role in ROLES:
        a.execute_db("UPDATE department_members SET role=? WHERE id=?", [role, dm_id])
        m_ = a.query_db("SELECT first_name, last_name FROM members WHERE id=?", [row['member_id']], one=True)
        d = a.query_db("SELECT name FROM departments WHERE id=?", [row['department_id']], one=True)
        a.audit('DEPARTMENT_MEMBER_ROLE', 'department_member', dm_id, f"{m_['first_name']} {m_['last_name']}", f"{d['name']}: {row['role']} → {role}")
    else:
        flash('Please choose a role from the list.', 'danger')
    return redirect(url_for('departments.edit_page', dept_id=row['department_id']))


@departments_bp.route('/departments/manage/members/<int:dm_id>/remove', methods=['POST'])
@_events_required
def remove_member(dm_id):
    a = _app()
    row = a.query_db("SELECT * FROM department_members WHERE id=?", [dm_id], one=True)
    if not row:
        return redirect(url_for('departments.manage'))
    m_ = a.query_db("SELECT first_name, last_name FROM members WHERE id=?", [row['member_id']], one=True)
    d = a.query_db("SELECT name FROM departments WHERE id=?", [row['department_id']], one=True)
    a.audit('DEPARTMENT_MEMBER_REMOVED', 'department_member', dm_id, f"{m_['first_name']} {m_['last_name']}", f"{d['name']} (was {row['role']})")
    a.execute_db("DELETE FROM department_members WHERE id=?", [dm_id])
    flash(f"{m_['first_name']} {m_['last_name']} was removed from the team.", 'info')
    return redirect(url_for('departments.edit_page', dept_id=row['department_id']))
