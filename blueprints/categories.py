"""
Giving & expense categories

Finance admins add and manage the categories used when recording gifts and expenses and when members give
online: Tithes, Offerings, Building Project, and so on.

  * kind: used for GIVING (gifts), EXPENSES, or BOTH. A category only appears in the dropdowns it is meant for.
  * Hide, don't delete: hiding stops a category being chosen for new entries, while every earlier gift, expense,
    report and receipt keeps showing it. A category can only be deleted if nothing has ever used it.
  * "On tax receipts": untick this for money that is NOT a charitable gift (for example dues that buy a benefit).
    Gifts in such a category are left off official receipts. Your treasurer or accountant should decide which
    categories qualify.
  * Renaming changes how the category shows from now on. Receipts already issued keep the name they were issued with.

Like the other modules, helpers from app.py are imported lazily.
"""

import re
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session

from finance_validation import clean_text, change_summary

categories_bp = Blueprint('categories', __name__)

KINDS = ('giving', 'expense', 'both')
KIND_LABELS = {'giving': 'Giving (gifts)', 'expense': 'Expenses', 'both': 'Both'}
_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
_FIELDS = ('name', 'description', 'color', 'kind', 'receiptable')


def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def _finance_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        if not _app().is_finance_admin():
            flash('Access denied — finance access required.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated


# ───────────── used by the finance page, the Give page and the receipts ─────────────

def categories_for(kind):
    """Active categories offered when recording/giving: kind is 'giving' or 'expense'."""
    return _app().query_db("SELECT * FROM finance_categories WHERE is_active=1 AND kind IN (?, 'both') ORDER BY name", [kind])


def all_categories():
    return _app().query_db("SELECT * FROM finance_categories ORDER BY name")


def category_open_for(category_id, kind):
    """Can a NEW entry of this kind (giving/expense) use this category?"""
    row = _app().query_db("SELECT id FROM finance_categories WHERE id=? AND is_active=1 AND kind IN (?, 'both')",
                          [category_id, kind], one=True)
    return row is not None


# ───────────────────────── the screen ─────────────────────────

def _read_form():
    name, err = clean_text(request.form.get('name'), 'The name', 60)
    if not err and not name:
        err = 'Please give the category a name.'
    desc = None
    if not err:
        desc, err = clean_text(request.form.get('description'), 'The description', 200)
    kind = request.form.get('kind', 'giving')
    if not err and kind not in KINDS:
        err = 'Please choose what the category is for.'
    color = (request.form.get('color') or '#6366f1').strip()
    if not err and not _COLOR_RE.match(color):
        err = 'Please pick a colour from the colour box.'
    return {'name': name, 'description': desc, 'color': color, 'kind': kind,
            'receiptable': 1 if request.form.get('receiptable') else 0}, err


@categories_bp.route('/finance/categories')
@_finance_required
def index():
    a = _app()
    used_gifts = {r['category_id']: r['n'] for r in a.query_db("SELECT category_id, COUNT(*) AS n FROM donations WHERE category_id IS NOT NULL GROUP BY category_id")}
    used_exp = {r['category_id']: r['n'] for r in a.query_db("SELECT category_id, COUNT(*) AS n FROM expenses WHERE category_id IS NOT NULL GROUP BY category_id")}
    rows = []
    for c in all_categories():
        c = dict(c)
        c['gifts'], c['expenses'] = used_gifts.get(c['id'], 0), used_exp.get(c['id'], 0)
        rows.append(c)
    return render_template('categories.html', rows=rows, kinds=KINDS, labels=KIND_LABELS)


@categories_bp.route('/finance/categories/add', methods=['POST'])
@_finance_required
def add():
    a = _app()
    v, err = _read_form()
    if not err and a.query_db("SELECT id FROM finance_categories WHERE LOWER(name)=?", [v['name'].lower()], one=True):
        err = 'A category with that name already exists.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('categories.index'))
    cid = a.execute_db_get_id(
        "INSERT INTO finance_categories (name, description, color, kind, receiptable, is_active) VALUES (?,?,?,?,?,1)",
        [v['name'], v['description'], v['color'], v['kind'], v['receiptable']])
    a.audit('CATEGORY_ADDED', 'finance_category', cid, v['name'],
            f"{KIND_LABELS[v['kind']]}; {'on' if v['receiptable'] else 'NOT on'} tax receipts")
    flash(f"Category “{v['name']}” added.", 'success')
    return redirect(url_for('categories.index'))


@categories_bp.route('/finance/categories/<int:cat_id>/edit', methods=['POST'])
@_finance_required
def edit(cat_id):
    a = _app()
    old = a.query_db("SELECT * FROM finance_categories WHERE id=?", [cat_id], one=True)
    if not old:
        flash('That category could not be found.', 'danger')
        return redirect(url_for('categories.index'))
    v, err = _read_form()
    if not err and a.query_db("SELECT id FROM finance_categories WHERE LOWER(name)=? AND id<>?", [v['name'].lower(), cat_id], one=True):
        err = 'Another category already has that name.'
    if not err:
        gifts = a.query_db("SELECT COUNT(*) AS n FROM donations WHERE category_id=?", [cat_id], one=True)['n']
        spent = a.query_db("SELECT COUNT(*) AS n FROM expenses WHERE category_id=?", [cat_id], one=True)['n']
        if v['kind'] == 'expense' and gifts:
            err = f'{gifts} gift(s) already use this category, so it can’t become expenses-only. Choose Both, or create a new category.'
        elif v['kind'] == 'giving' and spent:
            err = f'{spent} expense(s) already use this category, so it can’t become giving-only. Choose Both, or create a new category.'
    if err:
        flash(err, 'danger')
        return redirect(url_for('categories.index'))
    a.execute_db("UPDATE finance_categories SET name=?, description=?, color=?, kind=?, receiptable=? WHERE id=?",
                 [v['name'], v['description'], v['color'], v['kind'], v['receiptable'], cat_id])
    a.audit('CATEGORY_EDITED', 'finance_category', cat_id, v['name'], change_summary(dict(old), v, _FIELDS))
    flash('Category updated.', 'success')
    return redirect(url_for('categories.index'))


@categories_bp.route('/finance/categories/<int:cat_id>/toggle', methods=['POST'])
@_finance_required
def toggle(cat_id):
    a = _app()
    c = a.query_db("SELECT * FROM finance_categories WHERE id=?", [cat_id], one=True)
    if c:
        now = 0 if c['is_active'] else 1
        a.execute_db("UPDATE finance_categories SET is_active=? WHERE id=?", [now, cat_id])
        a.audit('CATEGORY_TOGGLED', 'finance_category', cat_id, c['name'], 'shown' if now else 'hidden')
        flash(f"“{c['name']}” is now {'available' if now else 'hidden'} for new entries.", 'success')
    return redirect(url_for('categories.index'))


@categories_bp.route('/finance/categories/<int:cat_id>/delete', methods=['POST'])
@_finance_required
def delete(cat_id):
    a = _app()
    c = a.query_db("SELECT * FROM finance_categories WHERE id=?", [cat_id], one=True)
    if not c:
        return redirect(url_for('categories.index'))
    used = (a.query_db("SELECT COUNT(*) AS n FROM donations WHERE category_id=?", [cat_id], one=True)['n']
            + a.query_db("SELECT COUNT(*) AS n FROM expenses WHERE category_id=?", [cat_id], one=True)['n'])
    if used:
        flash(f"“{c['name']}” has {used} record(s), so it can’t be deleted. Hide it instead and the history stays intact.", 'danger')
    else:
        a.audit('CATEGORY_DELETED', 'finance_category', cat_id, c['name'], 'never used')
        a.execute_db("DELETE FROM finance_categories WHERE id=?", [cat_id])
        flash(f"“{c['name']}” was deleted.", 'info')
    return redirect(url_for('categories.index'))
