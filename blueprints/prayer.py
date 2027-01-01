"""
Prayer Wall

Members share prayer requests and pray for one another; a small Prayer Team (role: Prayer Team, plus super admins) cares
for them. Privacy is the point, so the person chooses two separate things:

  WHERE it goes
    * Prayer wall  -- other signed-in members see it, but only after the Prayer Team approves it
    * Private      -- only the Prayer Team sees it

  HOW their name is treated
    * first name            -- the wall shows their first name; the team sees who they are
    * anonymous             -- the wall says "Anonymous"; the team can still see who they are, so they can follow up
    * completely anonymous  -- NOTHING links the request to them: no member is stored, no audit entry is written, and it
                               does not appear under "My requests". The team cannot follow up.

Other rules
  * The wall is for signed-in members only (never public), and members can tap "I'm praying" (counts only, never who).
  * Request text is never put in the audit log or in the emails to the team (the email just says one is waiting).
  * The owner can mark a request answered (with a short praise note) or withdraw it. The team can take anything down.

Like the other modules, helpers from app.py are imported lazily.
"""

import threading
import time
from datetime import date, timedelta
from functools import wraps
from html import escape

from flask import Blueprint, render_template, request, redirect, url_for, flash, session

from finance_validation import clean_text

prayer_bp = Blueprint('prayer', __name__)

CATEGORIES = ('Healing', 'Family', 'Work & finances', 'Guidance', 'Thanksgiving', 'Other')
AUDIENCES = ('wall', 'private')
NAME_MODES = ('first_name', 'anonymous', 'hidden')
MAX_PER_DAY = 5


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


def _team_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        if not _app().is_prayer_admin():
            flash('Access denied — the Prayer Team only.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated


def _me():
    if 'user_id' not in session:
        return None
    return _app().query_db("SELECT id, first_name, last_name FROM members WHERE user_id=?", [session['user_id']], one=True)


def _run_in_background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def _send_all(messages):
    a = _app()
    for to, subject, html in messages:
        try:
            a.send_notification_email([to], subject, html)
        except Exception as e:
            print(f"[prayer email] could not send to {to}: {e}")


# ───────────────────────── counts used by the menus and Home ─────────────────────────

def waiting_count():
    return _app().query_db("SELECT COUNT(*) AS n FROM prayer_requests WHERE status='new'", one=True)['n']


def week_count():
    since = (date.today() - timedelta(days=7)).isoformat()
    return _app().query_db("SELECT COUNT(*) AS n FROM prayer_requests WHERE audience='wall' AND status='approved' AND created_on>=?", [since], one=True)['n']


@prayer_bp.app_context_processor
def _inject():
    return {'prayer_waiting': waiting_count, 'prayer_week_count': week_count}


# ───────────────────────── members ─────────────────────────

@prayer_bp.route('/prayer')
@_login_required
def index():
    a = _app()
    me = _me()
    prayed = {r['request_id'] for r in a.query_db("SELECT request_id FROM prayer_prayed WHERE member_id=?", [me['id']])} if me else set()
    wall = []
    for r in a.query_db(
            """SELECT r.id, r.body, r.category, r.name_mode, r.created_on, r.is_answered, r.answer_note, m.first_name,
                      (SELECT COUNT(*) FROM prayer_prayed p WHERE p.request_id = r.id) AS prayed
               FROM prayer_requests r LEFT JOIN members m ON r.member_id = m.id
               WHERE r.audience='wall' AND r.status='approved' ORDER BY r.created_on DESC, r.id DESC LIMIT 100"""):
        wall.append({'id': r['id'], 'body': r['body'], 'category': r['category'], 'created_on': r['created_on'], 'answered': bool(r['is_answered']),
                     'answer_note': r['answer_note'], 'prayed': r['prayed'], 'i_prayed': r['id'] in prayed,
                     'name': r['first_name'] if r['name_mode'] == 'first_name' and r['first_name'] else 'Anonymous'})   # never a last name or an id
    mine = []
    if me:
        mine = [dict(r) for r in a.query_db(
            """SELECT id, body, category, audience, name_mode, status, is_answered, answer_note, created_on FROM prayer_requests
               WHERE member_id=? AND status<>'archived' ORDER BY id DESC LIMIT 30""", [me['id']])]
    return render_template('prayer.html', wall=wall, mine=mine, me=me, categories=CATEGORIES, is_team=a.is_prayer_admin())


def _notify_team(audience):
    a = _app()
    if not a.email_is_configured(a.query_db("SELECT * FROM email_settings LIMIT 1", one=True)):
        return
    rows = a.query_db("SELECT email FROM users WHERE role='prayer_admin' AND COALESCE(account_status,'active')<>'deleted'")
    emails = [r['email'] for r in rows if r['email']]
    if not emails:                                  # nobody has been given the Prayer Team role yet: tell the super admins
        emails = [r['email'] for r in a.query_db("SELECT email FROM users WHERE role IN ('super_admin','admin') AND COALESCE(account_status,'active')<>'deleted'") if r['email']]
    if not emails:
        return
    what = 'A new private prayer request is waiting for the Prayer Team.' if audience == 'private' else 'A new prayer request is waiting for your approval.'
    link = a._reset_base_url() + url_for('prayer.team')
    org = a.get_church_settings()['org_name'] or 'RCCG Champions Parish'
    html = f"""<html><body style="font-family:Georgia,serif;max-width:560px;margin:auto;color:#1a2744;">
      <div style="background:#1a2744;padding:20px;text-align:center;"><h1 style="color:#c9a84c;margin:0;font-size:20px;">{escape(org)}</h1></div>
      <div style="padding:24px;background:#fff;border:1px solid #f0ece0;"><p>{escape(what)}</p>
      <p style="text-align:center;margin:22px 0;"><a href="{escape(link)}" style="background:#1a2744;color:#fff;padding:11px 22px;border-radius:8px;text-decoration:none;font-weight:bold;">Open the Prayer Team page</a></p>
      <p style="font-size:12px;color:#64748b;">For privacy, prayer requests are never included in emails. Please sign in to read it.</p></div></body></html>"""
    _run_in_background(_send_all, [(e, 'A prayer request is waiting', html) for e in emails])


@prayer_bp.route('/prayer/submit', methods=['POST'])
@_login_required
def submit():
    a = _app()
    body, err = clean_text(request.form.get('body'), 'Your request', 1000)
    if not err and (not body or len(body) < 5):
        err = 'Please write your prayer request (a few words at least).'
    category = (request.form.get('category') or '').strip() or None
    audience = request.form.get('audience', '')
    name_mode = request.form.get('name_mode', '')
    if not err and (category not in CATEGORIES + (None,) or audience not in AUDIENCES or name_mode not in NAME_MODES):
        err = 'Please choose from the options shown.'
    me = _me()
    if not err and name_mode != 'hidden' and not me:
        err = ("Your login isn't linked to a member profile yet, so you can only send a completely anonymous request. "
               "Choose that option, or ask an admin to link your account.")
    now = time.time()
    recent = [t for t in session.get('prayer_times', []) if now - t < 86400]      # kept in the cookie, never in the database
    if not err and len(recent) >= MAX_PER_DAY:
        err = f'You have sent {MAX_PER_DAY} requests today. Please try again tomorrow.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('prayer.index'))
    rid = a.execute_db_get_id(
        """INSERT INTO prayer_requests (member_id, body, category, audience, name_mode, status, created_on)
           VALUES (?,?,?,?,?,'new',?)""", [None if name_mode == 'hidden' else me['id'], body, category, audience, name_mode, _today()])
    session['prayer_times'] = recent + [now]
    if name_mode != 'hidden':                        # a completely anonymous request leaves no trace of who sent it
        a.audit('PRAYER_SUBMITTED', 'prayer_request', rid, None, audience)
    _notify_team(audience)
    if audience == 'private':
        flash('Your request was sent privately to the Prayer Team. We are praying with you. 🙏', 'success')
    else:
        flash('Thank you. Your request will appear on the prayer wall once the Prayer Team has approved it. 🙏', 'success')
    if name_mode == 'hidden':
        flash("Because you chose to be completely anonymous, it won't appear under “My requests”.", 'info')
    return redirect(url_for('prayer.index'))


@prayer_bp.route('/prayer/<int:req_id>/pray', methods=['POST'])
@_login_required
def pray(req_id):
    a = _app()
    me = _me()
    r = a.query_db("SELECT id FROM prayer_requests WHERE id=? AND audience='wall' AND status='approved'", [req_id], one=True)
    if not r or not me:
        flash("You can only pray for requests on the wall, and your login must be linked to a member profile.", 'warning')
        return redirect(url_for('prayer.index'))
    if a.query_db("SELECT id FROM prayer_prayed WHERE request_id=? AND member_id=?", [req_id, me['id']], one=True):
        a.execute_db("DELETE FROM prayer_prayed WHERE request_id=? AND member_id=?", [req_id, me['id']])
    else:
        a.execute_db("INSERT INTO prayer_prayed (request_id, member_id) VALUES (?,?)", [req_id, me['id']])
    return redirect(url_for('prayer.index') + f'#r{req_id}')


def _mine_or_none(req_id):
    a = _app()
    me = _me()
    if not me:
        return None
    return a.query_db("SELECT * FROM prayer_requests WHERE id=? AND member_id=?", [req_id, me['id']], one=True)


@prayer_bp.route('/prayer/<int:req_id>/answered', methods=['POST'])
@_login_required
def answered(req_id):
    a = _app()
    r = _mine_or_none(req_id)
    if not r:
        flash("That request isn't yours.", 'danger')
        return redirect(url_for('prayer.index'))
    note, err = clean_text(request.form.get('answer_note'), 'The praise note', 300)
    if err:
        flash(err, 'danger')
        return redirect(url_for('prayer.index'))
    a.execute_db("UPDATE prayer_requests SET is_answered=1, answer_note=?, answered_on=? WHERE id=?", [note, _today(), req_id])
    a.audit('PRAYER_ANSWERED', 'prayer_request', req_id)
    flash('Praise God! 🎉 Marked as answered.', 'success')
    return redirect(url_for('prayer.index'))


@prayer_bp.route('/prayer/<int:req_id>/withdraw', methods=['POST'])
@_login_required
def withdraw(req_id):
    a = _app()
    r = _mine_or_none(req_id)
    if not r:
        flash("That request isn't yours.", 'danger')
        return redirect(url_for('prayer.index'))
    a.execute_db("UPDATE prayer_requests SET status='archived', reviewed_on=? WHERE id=?", [_today(), req_id])
    a.audit('PRAYER_WITHDRAWN', 'prayer_request', req_id)
    flash('Your request was withdrawn.', 'info')
    return redirect(url_for('prayer.index'))


# ───────────────────────── the Prayer Team ─────────────────────────

@prayer_bp.route('/prayer/team')
@_team_required
def team():
    a = _app()
    rows = []
    for r in a.query_db(
            """SELECT r.*, m.first_name, m.last_name, m.email, m.phone,
                      (SELECT COUNT(*) FROM prayer_prayed p WHERE p.request_id = r.id) AS prayed
               FROM prayer_requests r LEFT JOIN members m ON r.member_id = m.id ORDER BY r.created_on DESC, r.id DESC LIMIT 300"""):
        r = dict(r)
        r['who'] = f"{r['first_name']} {r['last_name']}" if r['member_id'] else None       # None = completely anonymous
        rows.append(r)
    waiting = [r for r in rows if r['audience'] == 'wall' and r['status'] == 'new']
    private = [r for r in rows if r['audience'] == 'private' and r['status'] == 'new']
    on_wall = [r for r in rows if r['audience'] == 'wall' and r['status'] == 'approved']
    closed = [r for r in rows if r['status'] in ('declined', 'archived')][:30]
    return render_template('prayer_team.html', waiting=waiting, private=private, on_wall=on_wall, closed=closed)


_TRANSITIONS = {   # action: (allowed from status, audience rule, new status)
    'approve': ({'new'}, 'wall', 'approved'),
    'decline': ({'new'}, 'wall', 'declined'),
    'archive': ({'new', 'approved'}, None, 'archived'),
    'reopen': ({'archived', 'declined'}, None, 'new'),
}


@prayer_bp.route('/prayer/<int:req_id>/review', methods=['POST'])
@_team_required
def review(req_id):
    a = _app()
    r = a.query_db("SELECT * FROM prayer_requests WHERE id=?", [req_id], one=True)
    action = request.form.get('action', '')
    if not r or action not in _TRANSITIONS:
        flash('That could not be done.', 'danger')
        return redirect(url_for('prayer.team'))
    allowed_from, audience_rule, new_status = _TRANSITIONS[action]
    if r['status'] not in allowed_from or (audience_rule and r['audience'] != audience_rule):
        flash(f"That request can't be {action}d right now.", 'warning')
        return redirect(url_for('prayer.team'))
    note, err = clean_text(request.form.get('team_note'), 'The note', 300)
    if err:
        flash(err, 'danger')
        return redirect(url_for('prayer.team'))
    a.execute_db("UPDATE prayer_requests SET status=?, reviewed_by=?, reviewed_on=?, team_note=COALESCE(?, team_note) WHERE id=?",
                 [new_status, session['user_id'], _today(), note, req_id])
    a.audit('PRAYER_REVIEWED', 'prayer_request', req_id, None, f'{action}: {r["status"]} → {new_status}')   # never the request text
    flash({'approve': 'Approved: it is now on the prayer wall.', 'decline': 'Declined: it will not appear on the wall.',
           'archive': 'Closed.', 'reopen': 'Reopened.'}[action], 'success')
    return redirect(url_for('prayer.team'))
