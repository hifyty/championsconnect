"""
Order of Service

An events admin (or super admin) builds the order of service for a service
-- an ordered list of parts ("Opening prayer", "Offering", "Sermon" ...) --
and assigns people to each part.

WHO SEES WHAT
  * Events admins / super admins: every plan, with editing controls.
  * Everyone else: ONLY a published plan in which they are assigned to at
    least one part. They see the WHOLE order of service, with their own
    part(s) picked out in bold red. People who aren't assigned don't see
    the plan, and the "Order of Service" menu item doesn't appear for them.

A person is matched to an assignment through the members row linked to
their login (members.user_id) -- never by email -- so someone who signs up
with another person's email can't see that person's assignments. If a
member has no login linked, the editor shows a "no login" flag so an admin
can link them (Accounts & Roles -> link member).

Like giving.py, this module imports helpers from app.py lazily (inside
functions) to avoid a circular import at load time.
"""

from datetime import date, datetime
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, g

service_bp = Blueprint('service', __name__)


# ───────────────────────── helpers ─────────────────────────

def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def _today():
    return date.today().isoformat()


def _clean_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError:
        return None


@service_bp.app_template_filter('pretty_date')
def pretty_date(value):
    try:
        return datetime.strptime(str(value)[:10], '%Y-%m-%d').strftime('%A, %B %d, %Y')
    except ValueError:
        return value


def _login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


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
    """The members row linked to the logged-in user (strictly by user_id)."""
    if 'user_id' not in session:
        return None
    return _app().query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)


def _get_plan(plan_id):
    return _app().query_db("SELECT * FROM service_plans WHERE id=?", [plan_id], one=True)


def _is_assigned(plan_id, member_id):
    if not member_id:
        return False
    row = _app().query_db(
        """SELECT sa.id FROM service_assignments sa
           JOIN service_items si ON sa.item_id = si.id
           WHERE si.plan_id=? AND sa.member_id=? LIMIT 1""", [plan_id, member_id], one=True)
    return row is not None


def _can_view(plan):
    if _app().is_events_admin():
        return True
    if not plan['is_published']:
        return False
    me = _me()
    return bool(me) and _is_assigned(plan['id'], me['id'])


def upcoming_parts(member_id, limit=6):
    """A member's own upcoming parts in PUBLISHED plans (used by the sidebar
    and the Home page card)."""
    if not member_id:
        return []
    rows = _app().query_db(
        """SELECT p.id AS plan_id, p.title AS plan_title, p.service_date, p.start_time,
                  i.title AS part, i.item_time
           FROM service_assignments sa
           JOIN service_items i ON sa.item_id = i.id
           JOIN service_plans p ON i.plan_id = p.id
           WHERE sa.member_id=? AND p.is_published=1 AND p.service_date>=?
           ORDER BY p.service_date, p.start_time, i.sort_order""", [member_id, _today()])
    return [dict(r) for r in rows][:limit]


@service_bp.app_context_processor
def _inject_service():
    def has_service_access():
        """Show the menu item to events admins and to people who have an
        upcoming assignment -- nobody else."""
        if 'user_id' not in session:
            return False
        cached = getattr(g, '_has_service_access', None)
        if cached is not None:
            return cached
        ok = bool(_app().is_events_admin())
        if not ok:
            me = _me()
            ok = bool(me) and bool(upcoming_parts(me['id'], limit=1))
        g._has_service_access = ok
        return ok
    return {'has_service_access': has_service_access}


def _set_people(item_id, raw_ids):
    a = _app()
    ids = []
    for r in raw_ids:
        try:
            v = int(r)
        except (TypeError, ValueError):
            continue
        if v not in ids:
            ids.append(v)
    a.execute_db("DELETE FROM service_assignments WHERE item_id=?", [item_id])
    if ids:
        placeholders = ','.join('?' * len(ids))
        valid = [r['id'] for r in a.query_db(f"SELECT id FROM members WHERE id IN ({placeholders})", ids)]
        for mid in valid:
            a.execute_db("INSERT INTO service_assignments (item_id, member_id) VALUES (?,?)", [item_id, mid])


def _renumber(plan_id, ordered_ids):
    a = _app()
    for pos, iid in enumerate(ordered_ids, 1):
        a.execute_db("UPDATE service_items SET sort_order=? WHERE id=? AND plan_id=?", [pos, iid, plan_id])


# ───────────────────────── pages ─────────────────────────

@service_bp.route('/service')
@_login_required
def index():
    a = _app()
    today = _today()
    if a.is_events_admin():
        upcoming = a.query_db(
            """SELECT p.*, (SELECT COUNT(*) FROM service_items i WHERE i.plan_id=p.id) AS item_count
               FROM service_plans p WHERE p.service_date>=? ORDER BY p.service_date, p.start_time""", [today])
        past = a.query_db(
            """SELECT p.*, (SELECT COUNT(*) FROM service_items i WHERE i.plan_id=p.id) AS item_count
               FROM service_plans p WHERE p.service_date<? ORDER BY p.service_date DESC LIMIT 12""", [today])
        return render_template('service_index.html', admin=True, upcoming=upcoming, past=past, today=today)

    me = _me()
    plans = {}
    if me:
        rows = a.query_db(
            """SELECT p.id AS plan_id, p.title AS plan_title, p.service_date, p.start_time,
                      i.title AS part, i.item_time
               FROM service_assignments sa
               JOIN service_items i ON sa.item_id = i.id
               JOIN service_plans p ON i.plan_id = p.id
               WHERE sa.member_id=? AND p.is_published=1 AND p.service_date>=?
               ORDER BY p.service_date, p.start_time, i.sort_order""", [me['id'], today])
        for r in rows:
            r = dict(r)
            plans.setdefault(r['plan_id'], {'id': r['plan_id'], 'title': r['plan_title'],
                                            'service_date': r['service_date'],
                                            'start_time': r['start_time'], 'parts': []})
            plans[r['plan_id']]['parts'].append(r)
    return render_template('service_index.html', admin=False, my_plans=list(plans.values()), today=today)


@service_bp.route('/service/<int:plan_id>')
@_login_required
def view(plan_id):
    a = _app()
    plan = _get_plan(plan_id)
    if not plan or not _can_view(plan):
        flash('That order of service isn’t available to you.', 'warning')
        return redirect(url_for('dashboard'))

    items = [dict(r) for r in a.query_db(
        "SELECT * FROM service_items WHERE plan_id=? ORDER BY sort_order, id", [plan_id])]
    people = a.query_db(
        """SELECT sa.item_id, sa.member_id, m.first_name, m.last_name, m.user_id
           FROM service_assignments sa
           JOIN service_items si ON sa.item_id = si.id
           JOIN members m ON sa.member_id = m.id
           WHERE si.plan_id=? ORDER BY m.first_name, m.last_name""", [plan_id])
    by_item = {}
    for p in people:
        by_item.setdefault(p['item_id'], []).append(dict(p))

    me = _me()
    my_id = me['id'] if me else None
    my_parts = []
    for it in items:
        it['people'] = by_item.get(it['id'], [])
        it['is_mine'] = bool(my_id) and any(p['member_id'] == my_id for p in it['people'])
        for p in it['people']:
            p['is_me'] = bool(my_id) and p['member_id'] == my_id
        if it['is_mine']:
            my_parts.append(it)

    admin = a.is_events_admin()
    all_members, departments, dept_members = [], [], {}
    if admin:
        all_members = [dict(r) for r in a.query_db(
            "SELECT id, first_name, last_name, user_id FROM members WHERE status='active' ORDER BY first_name, last_name")]
        departments = [dict(r) for r in a.query_db("SELECT id, name FROM departments WHERE is_active=1 ORDER BY sort_order, name")]
        for r in a.query_db("SELECT department_id, member_id FROM department_members"):
            dept_members.setdefault(str(r['department_id']), []).append(r['member_id'])
    return render_template('service_plan.html', plan=plan, items=items, my_parts=my_parts,
                           admin=admin, all_members=all_members, departments=departments, dept_members=dept_members)


# ───────────────────────── editing (events admin) ─────────────────────────

@service_bp.route('/service/new', methods=['POST'])
@_events_required
def new_plan():
    a = _app()
    title = request.form.get('title', '').strip() or 'Sunday Service'
    sdate = _clean_date(request.form.get('service_date'))
    if not sdate:
        flash('Please choose a valid date.', 'danger')
        return redirect(url_for('service.index'))
    plan_id = a.execute_db_get_id(
        "INSERT INTO service_plans (service_date, title, start_time, notes, created_by) VALUES (?,?,?,?,?)",
        [sdate, title, request.form.get('start_time', '').strip() or None,
         request.form.get('notes', '').strip() or None, session['user_id']])
    a.audit('SERVICE_PLAN_CREATED', 'service_plan', plan_id, title, sdate)
    flash('Order of service created. Add the parts below, then publish it.', 'success')
    return redirect(url_for('service.view', plan_id=plan_id))


@service_bp.route('/service/<int:plan_id>/edit', methods=['POST'])
@_events_required
def edit_plan(plan_id):
    a = _app()
    plan = _get_plan(plan_id)
    if not plan:
        return redirect(url_for('service.index'))
    sdate = _clean_date(request.form.get('service_date'))
    if not sdate:
        flash('Please choose a valid date.', 'danger')
        return redirect(url_for('service.view', plan_id=plan_id))
    a.execute_db("UPDATE service_plans SET title=?, service_date=?, start_time=?, notes=? WHERE id=?",
                 [request.form.get('title', '').strip() or plan['title'], sdate,
                  request.form.get('start_time', '').strip() or None,
                  request.form.get('notes', '').strip() or None, plan_id])
    flash('Details updated.', 'success')
    return redirect(url_for('service.view', plan_id=plan_id))


@service_bp.route('/service/<int:plan_id>/publish', methods=['POST'])
@_events_required
def publish(plan_id):
    a = _app()
    plan = _get_plan(plan_id)
    if plan:
        a.execute_db("UPDATE service_plans SET is_published=1 WHERE id=?", [plan_id])
        a.audit('SERVICE_PLAN_PUBLISHED', 'service_plan', plan_id, plan['title'])
        flash('Published. The people assigned to a part can now see it.', 'success')
    return redirect(url_for('service.view', plan_id=plan_id))


@service_bp.route('/service/<int:plan_id>/unpublish', methods=['POST'])
@_events_required
def unpublish(plan_id):
    a = _app()
    plan = _get_plan(plan_id)
    if plan:
        a.execute_db("UPDATE service_plans SET is_published=0 WHERE id=?", [plan_id])
        a.audit('SERVICE_PLAN_UNPUBLISHED', 'service_plan', plan_id, plan['title'])
        flash('Unpublished. It is hidden from everyone except events admins.', 'info')
    return redirect(url_for('service.view', plan_id=plan_id))


@service_bp.route('/service/<int:plan_id>/delete', methods=['POST'])
@_events_required
def delete_plan(plan_id):
    a = _app()
    plan = _get_plan(plan_id)
    if plan:
        a.execute_db("DELETE FROM service_assignments WHERE item_id IN (SELECT id FROM service_items WHERE plan_id=?)", [plan_id])
        a.execute_db("DELETE FROM service_items WHERE plan_id=?", [plan_id])
        a.execute_db("DELETE FROM service_plans WHERE id=?", [plan_id])
        a.audit('SERVICE_PLAN_DELETED', 'service_plan', plan_id, plan['title'])
        flash('Order of service deleted.', 'info')
    return redirect(url_for('service.index'))


@service_bp.route('/service/<int:plan_id>/copy', methods=['POST'])
@_events_required
def copy_plan(plan_id):
    """Duplicate a plan (parts AND people) onto a new date, as a draft."""
    a = _app()
    plan = _get_plan(plan_id)
    sdate = _clean_date(request.form.get('service_date'))
    if not plan:
        return redirect(url_for('service.index'))
    if not sdate:
        flash('Please choose a valid date for the copy.', 'danger')
        return redirect(url_for('service.view', plan_id=plan_id))
    new_id = a.execute_db_get_id(
        "INSERT INTO service_plans (service_date, title, start_time, notes, created_by) VALUES (?,?,?,?,?)",
        [sdate, plan['title'], plan['start_time'], plan['notes'], session['user_id']])
    for it in a.query_db("SELECT * FROM service_items WHERE plan_id=? ORDER BY sort_order, id", [plan_id]):
        nid = a.execute_db_get_id(
            "INSERT INTO service_items (plan_id, sort_order, item_time, title, details, assignee_text) VALUES (?,?,?,?,?,?)",
            [new_id, it['sort_order'], it['item_time'], it['title'], it['details'], it['assignee_text']])
        for r in a.query_db("SELECT member_id FROM service_assignments WHERE item_id=?", [it['id']]):
            a.execute_db("INSERT INTO service_assignments (item_id, member_id) VALUES (?,?)", [nid, r['member_id']])
    a.audit('SERVICE_PLAN_COPIED', 'service_plan', new_id, plan['title'], f"from plan {plan_id}")
    flash('Copied as a draft. Check the people, then publish it.', 'success')
    return redirect(url_for('service.view', plan_id=new_id))


def _item_fields():
    return (request.form.get('item_time', '').strip() or None,
            request.form.get('title', '').strip(),
            request.form.get('details', '').strip() or None,
            request.form.get('assignee_text', '').strip() or None)


@service_bp.route('/service/<int:plan_id>/items/add', methods=['POST'])
@_events_required
def add_item(plan_id):
    a = _app()
    if not _get_plan(plan_id):
        return redirect(url_for('service.index'))
    item_time, title, details, assignee_text = _item_fields()
    if not title:
        flash('Each part needs a title.', 'danger')
        return redirect(url_for('service.view', plan_id=plan_id))
    top = a.query_db("SELECT COALESCE(MAX(sort_order),0) AS m FROM service_items WHERE plan_id=?", [plan_id], one=True)['m']
    item_id = a.execute_db_get_id(
        "INSERT INTO service_items (plan_id, sort_order, item_time, title, details, assignee_text) VALUES (?,?,?,?,?,?)",
        [plan_id, top + 1, item_time, title, details, assignee_text])
    _set_people(item_id, request.form.getlist('member_ids'))
    return redirect(url_for('service.view', plan_id=plan_id) + '#item-' + str(item_id))


@service_bp.route('/service/<int:plan_id>/items/<int:item_id>/edit', methods=['POST'])
@_events_required
def edit_item(plan_id, item_id):
    a = _app()
    if not a.query_db("SELECT id FROM service_items WHERE id=? AND plan_id=?", [item_id, plan_id], one=True):
        return redirect(url_for('service.view', plan_id=plan_id))
    item_time, title, details, assignee_text = _item_fields()
    if not title:
        flash('Each part needs a title.', 'danger')
        return redirect(url_for('service.view', plan_id=plan_id))
    a.execute_db("UPDATE service_items SET item_time=?, title=?, details=?, assignee_text=? WHERE id=? AND plan_id=?",
                 [item_time, title, details, assignee_text, item_id, plan_id])
    _set_people(item_id, request.form.getlist('member_ids'))
    return redirect(url_for('service.view', plan_id=plan_id) + '#item-' + str(item_id))


@service_bp.route('/service/<int:plan_id>/items/<int:item_id>/delete', methods=['POST'])
@_events_required
def delete_item(plan_id, item_id):
    a = _app()
    if a.query_db("SELECT id FROM service_items WHERE id=? AND plan_id=?", [item_id, plan_id], one=True):
        a.execute_db("DELETE FROM service_assignments WHERE item_id=?", [item_id])
        a.execute_db("DELETE FROM service_items WHERE id=? AND plan_id=?", [item_id, plan_id])
        remaining = [r['id'] for r in a.query_db(
            "SELECT id FROM service_items WHERE plan_id=? ORDER BY sort_order, id", [plan_id])]
        _renumber(plan_id, remaining)
    return redirect(url_for('service.view', plan_id=plan_id))


@service_bp.route('/service/<int:plan_id>/items/<int:item_id>/move', methods=['POST'])
@_events_required
def move_item(plan_id, item_id):
    a = _app()
    ids = [r['id'] for r in a.query_db(
        "SELECT id FROM service_items WHERE plan_id=? ORDER BY sort_order, id", [plan_id])]
    if item_id in ids:
        i = ids.index(item_id)
        j = i - 1 if request.form.get('direction') == 'up' else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            _renumber(plan_id, ids)
    return redirect(url_for('service.view', plan_id=plan_id) + '#item-' + str(item_id))
