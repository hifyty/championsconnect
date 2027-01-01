"""
Official donation receipts (Canada Revenue Agency)

A receipt is ISSUED once and then locked:
  * it gets its own unique serial number (YEAR-00001, YEAR-00002, ...), never reused
  * everything printed on it is copied (a "snapshot") at the moment of issue -- the
    charity details, the donor's name and address, and the list of gifts -- so editing or
    deleting a donation later can never silently change a receipt that was already issued
  * there is no edit and no delete. A mistake is fixed by CANCELLING the receipt (with a
    reason) and, usually, issuing a REPLACEMENT that shows both serial numbers. The cancelled
    receipt is kept and stamped CANCELLED.
  * a fingerprint (SHA-256) of the locked fields is stored, so a receipt whose stored data
    was altered behind the app's back is flagged in the register
  * the register also flags receipts whose year's gifts have changed since issue

What CRA asks for on an official receipt (cash gifts, annual receipt per donor):
  the statement "Official receipt for income tax purposes"; the charity's name and address as
  on file with CRA; its registration number; a unique serial number; the place where the receipt
  was issued; the date or year the gift was received (and the date issued); the donor's full name
  and address; the amount of the gift; the value and description of any advantage; the eligible
  amount; the signature of an authorised individual; and the name and website of the CRA.
  Always have your treasurer or accountant confirm the receipt wording and the details entered
  under Receipt Settings. This module is a tool, not tax advice.

Like the other modules, helpers from app.py are imported lazily.
"""

import hashlib
import io
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from xml.sax.saxutils import escape as xml_escape

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, Response

from finance_validation import clean_text, clean_year

receipts_bp = Blueprint('receipts', __name__)

# This app issues official receipts from 2027 onward. Gifts of earlier years were receipted outside the app, and the
# two numbering schemes must never mix. A super admin can change the year under Receipt settings.
DEFAULT_FIRST_RECEIPT_YEAR = 2027
OFFICIAL_STATEMENT = 'Official receipt for income tax purposes'
CRA_WEBSITE = 'canada.ca/charities-giving'
_REG_RE = re.compile(r'^[0-9]{9}RR[0-9]{4}$')
_ISO = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')

HASH_FIELDS = ('serial', 'receipt_year', 'donor_name', 'donor_address', 'charity_name', 'charity_address',
               'registration_number', 'place_issued', 'signer_name', 'signer_title', 'gift_total',
               'advantage_amount', 'advantage_description', 'eligible_amount', 'gifts_json', 'issued_on', 'replaces_id')


# ───────────────────────── helpers ─────────────────────────

def _app():
    import app as a  # deferred: app.py is fully loaded by the time a request arrives
    return a


def _login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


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


def _super_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.', 'warning')
            return redirect(url_for('login'))
        if not _app().is_super_admin():
            flash('Access denied — super admin required.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated


def _today():
    return date.today().isoformat()


def _money(value):
    return float(Decimal(str(value)).quantize(Decimal('0.01'), ROUND_HALF_UP))


def _me():
    if 'user_id' not in session:
        return None
    return _app().query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)


def _pretty(iso):
    try:
        return datetime.strptime(str(iso)[:10], '%Y-%m-%d').strftime('%B %d, %Y')
    except ValueError:
        return str(iso)


def normalize_registration(raw):
    return re.sub(r'\s+', '', (raw or '').upper())


def _valid_date(text):
    if not _ISO.match(text or ''):
        return False
    try:
        datetime.strptime(text, '%Y-%m-%d')
        return True
    except ValueError:
        return False


# ───────────────────────── settings ─────────────────────────

SETTING_LABELS = {
    'charity_name': "Charity name (as on file with CRA)",
    'charity_address': 'Charity address (Church Settings)',
    'registration_number': 'CRA registration number (Church Settings)',
    'place_issued': 'Place where receipts are issued',
    'signer_name': 'Authorised signatory: name',
    'signer_title': 'Authorised signatory: title',
}


def first_receipt_year(cs=None):
    """The first year this app issues official receipts for (default 2027)."""
    cs = cs if cs is not None else dict(_app().get_church_settings())
    try:
        year = int(cs.get('receipt_first_year') or 0)
    except (TypeError, ValueError):
        year = 0
    return year if 2000 <= year <= 2100 else DEFAULT_FIRST_RECEIPT_YEAR


def receipt_settings():
    """(values, missing): what will be printed on every receipt, and what is still needed."""
    cs = dict(_app().get_church_settings())
    reg = normalize_registration(cs.get('cra_number'))
    values = {
        'charity_name': (cs.get('receipt_charity_name') or cs.get('org_name') or '').strip(),
        'charity_address': (cs.get('org_address') or '').strip(),
        'registration_number': reg,
        'place_issued': (cs.get('receipt_place') or cs.get('org_city') or '').strip(),
        'signer_name': (cs.get('receipt_signer_name') or '').strip(),
        'signer_title': (cs.get('receipt_signer_title') or '').strip(),
    }
    missing = [SETTING_LABELS[k] for k, v in values.items() if not v]
    if reg and not _REG_RE.match(reg):
        missing.append('CRA registration number looks wrong (expected 9 digits, "RR", 4 digits)')
    values['first_year'] = first_receipt_year(cs)
    return values, missing


# ───────────────────────── gifts, hashing, state ─────────────────────────

def gifts_for(member_id, year):
    """The gifts that go on a receipt: this donor's positive, valid gifts dated in `year`."""
    rows = _app().query_db(
        """SELECT d.id, d.donation_date, d.amount, fc.name AS category FROM donations d
           LEFT JOIN finance_categories fc ON d.category_id=fc.id
           WHERE d.member_id=? AND strftime('%Y', d.donation_date)=? AND COALESCE(fc.receiptable, 1)=1
           ORDER BY d.donation_date, d.id""",
        [member_id, str(year)])
    gifts = []
    for r in rows:
        try:
            amount = float(r['amount'])
        except (TypeError, ValueError):
            continue
        if math.isfinite(amount) and amount > 0:
            gifts.append({'id': r['id'], 'date': r['donation_date'], 'amount': _money(amount),
                          'category': r['category'] or 'General'})
    return gifts


def _gift_key(gifts):
    return [[g['id'], g['date'], f"{float(g['amount']):.2f}"] for g in gifts]


def _norm(v):
    if v is None:
        return ''
    if isinstance(v, float):
        return f'{v:.2f}'
    return str(v)


def compute_hash(rec):
    payload = json.dumps([[f, _norm(rec.get(f))] for f in HASH_FIELDS], ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def integrity_ok(r):
    return compute_hash(dict(r)) == r['content_hash']


def is_stale(r):
    """True if the donor's gifts for that year are no longer what the receipt was issued for."""
    if not r['member_id']:
        return False
    try:
        issued = json.loads(r['gifts_json'])
    except ValueError:
        return True
    return _gift_key(issued) != _gift_key(gifts_for(r['member_id'], r['receipt_year']))


def active_receipt(member_id, year):
    if not member_id:
        return None
    return _app().query_db("SELECT * FROM receipts WHERE member_id=? AND receipt_year=? AND status='issued'",
                           [member_id, int(year)], one=True)


def warn_if_receipted(member_id, donation_date, action):
    """Called after a gift is added/edited/deleted: tell finance if it touches an issued receipt."""
    year = str(donation_date or '')[:4]
    if not member_id or not year.isdigit():
        return
    r = active_receipt(member_id, year)
    if r:
        flash(f"Heads up: official receipt {r['serial']} was already issued to {r['donor_name']} for {year}. "
              f"This gift was {action}, so that receipt no longer matches your records. "
              f"Open Receipts and choose Cancel / replace.", 'warning')


# ───────────────────────── issuing and cancelling ─────────────────────────

_COLUMNS = ('receipt_year', 'seq', 'serial', 'member_id', 'donor_name', 'donor_address', 'charity_name', 'charity_address',
            'registration_number', 'place_issued', 'signer_name', 'signer_title', 'gift_total', 'advantage_amount',
            'advantage_description', 'eligible_amount', 'gifts_json', 'gifts_count', 'issued_on', 'issued_by',
            'status', 'replaces_id', 'content_hash')


def _insert(rec):
    a = _app()
    last = None
    for _ in range(6):
        top = a.query_db("SELECT COALESCE(MAX(seq),0) AS m FROM receipts WHERE receipt_year=?", [rec['receipt_year']], one=True)['m']
        rec['seq'] = (top or 0) + 1
        rec['serial'] = f"{rec['receipt_year']}-{rec['seq']:05d}"
        rec['content_hash'] = compute_hash(rec)
        try:
            return a.execute_db_get_id(
                f"INSERT INTO receipts ({','.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})",
                [rec[c] for c in _COLUMNS])
        except Exception as e:              # most likely someone issued at the same moment and took this number
            last = e
    raise last


def issue_receipt(member_id, year, user_id, replaces=None):
    """Issue one annual receipt. Returns (receipt_id, None) or (None, 'what went wrong')."""
    a = _app()
    try:
        year = int(year)
    except (TypeError, ValueError):
        return None, 'Please choose a valid year.'
    if year < 2000 or year > date.today().year:
        return None, 'Receipts can only be issued for a year that has started.'
    first = first_receipt_year()
    if year < first:
        return None, f'This app issues official receipts from {first} onward. Receipts for earlier years are handled outside the app.'
    values, missing = receipt_settings()
    if missing:
        return None, 'Receipt settings are incomplete: ' + '; '.join(missing) + '.'
    member = a.query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if not member:
        return None, 'That member could not be found.'
    name = f"{member['first_name']} {member['last_name']}".strip()
    address = (member['address'] or '').strip()
    if not address:
        return None, f"{name} has no address on file. CRA requires the donor's address on the receipt."
    gifts = gifts_for(member_id, year)
    if not gifts:
        return None, f'{name} has no gifts recorded for {year}.'
    existing = active_receipt(member_id, year)
    if existing and existing['id'] != replaces:
        return None, f"{name} already has receipt {existing['serial']} for {year}. Cancel it first if it needs correcting."
    total = _money(sum(g['amount'] for g in gifts))
    rec = {
        'receipt_year': year, 'member_id': member_id, 'donor_name': name, 'donor_address': address,
        'charity_name': values['charity_name'], 'charity_address': values['charity_address'],
        'registration_number': values['registration_number'], 'place_issued': values['place_issued'],
        'signer_name': values['signer_name'], 'signer_title': values['signer_title'],
        'gift_total': total, 'advantage_amount': 0.0, 'advantage_description': None, 'eligible_amount': total,
        'gifts_json': json.dumps(gifts, ensure_ascii=False), 'gifts_count': len(gifts),
        'issued_on': _today(), 'issued_by': user_id, 'status': 'issued', 'replaces_id': replaces,
    }
    new_id = _insert(rec)
    a.audit('RECEIPT_ISSUED', 'receipt', new_id, name,
            f"No. {rec['serial']}: ${total:.2f} for {year}, {len(gifts)} gift(s)" + (f", replacing receipt id {replaces}" if replaces else ''))
    return new_id, None


def cancel_receipt(receipt_id, reason, replace, user_id):
    """Cancel an issued receipt; optionally issue its replacement first. Returns (message, error)."""
    a = _app()
    r = a.query_db("SELECT * FROM receipts WHERE id=?", [receipt_id], one=True)
    if not r:
        return None, 'That receipt could not be found.'
    if r['status'] != 'issued':
        return None, f"Receipt {r['serial']} is already cancelled."
    new_id = None
    if replace:
        new_id, err = issue_receipt(r['member_id'], r['receipt_year'], user_id, replaces=r['id'])
        if err:
            return None, f"Nothing was changed. The replacement could not be issued: {err}"
    a.execute_db("""UPDATE receipts SET status='cancelled', cancelled_on=?, cancelled_by=?, cancel_reason=?, replaced_by_id=?
                    WHERE id=? AND status='issued'""", [_today(), user_id, reason, new_id, receipt_id])
    a.audit('RECEIPT_CANCELLED', 'receipt', receipt_id, r['donor_name'],
            f"No. {r['serial']} cancelled. Reason: {reason}" + (f". Replaced by receipt id {new_id}" if new_id else ''))
    if new_id:
        nr = a.query_db("SELECT serial FROM receipts WHERE id=?", [new_id], one=True)
        return f"Receipt {r['serial']} was cancelled and replaced by {nr['serial']}.", None
    return f"Receipt {r['serial']} was cancelled.", None


# ───────────────────────── the PDF ─────────────────────────

def build_pdf(r):
    """The receipt as a PDF, made only from the locked snapshot (never from live data)."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable

    a = _app()
    gifts = json.loads(r['gifts_json'])
    NAVY, SLATE, RED, LINE = colors.HexColor('#1a2744'), colors.HexColor('#64748b'), colors.HexColor('#b91c1c'), colors.HexColor('#d9d3c3')

    def style(name, **kw):
        base = dict(fontName='Helvetica', fontSize=10, leading=13, textColor=NAVY)
        base.update(kw)
        return ParagraphStyle(name, **base)

    s_name = style('name', fontName='Helvetica-Bold', fontSize=16, leading=20)
    s_small = style('small', fontSize=9, textColor=SLATE)
    s_title = style('title', fontName='Helvetica-Bold', fontSize=14, leading=18, alignment=TA_CENTER)
    s_lbl = style('lbl', fontName='Helvetica-Bold', fontSize=9, textColor=SLATE)
    s_val = style('val')
    s_big = style('big', fontName='Helvetica-Bold', fontSize=12)
    s_right = style('right', alignment=TA_RIGHT)
    s_note = style('note', fontSize=9, textColor=SLATE, leading=12)
    s_warn = style('warn', fontName='Helvetica-Bold', textColor=RED)

    def p(text, st):
        return Paragraph(xml_escape(str(text)).replace('\n', '<br/>'), st)

    story = [p(r['charity_name'], s_name), p(r['charity_address'], s_small),
             p(f"Registered charity no. {r['registration_number']}", s_small),
             Spacer(1, 6), HRFlowable(width='100%', thickness=1.2, color=NAVY), Spacer(1, 8),
             p(OFFICIAL_STATEMENT.upper(), s_title), Spacer(1, 10)]

    if r['status'] == 'cancelled':
        replaced = ''
        if r['replaced_by_id']:
            nr = a.query_db("SELECT serial FROM receipts WHERE id=?", [r['replaced_by_id']], one=True)
            replaced = f" It was replaced by receipt no. {nr['serial']}." if nr else ''
        story += [p(f"CANCELLED on {_pretty(r['cancelled_on'])}. Reason: {r['cancel_reason'] or '—'}.{replaced} This receipt is no longer valid for tax purposes.", s_warn), Spacer(1, 8)]
    if r['replaces_id']:
        old = a.query_db("SELECT serial, issued_on FROM receipts WHERE id=?", [r['replaces_id']], one=True)
        if old:
            story += [p(f"This receipt replaces receipt no. {old['serial']}, issued on {_pretty(old['issued_on'])}.", s_warn), Spacer(1, 8)]

    when = (f"Year {r['receipt_year']}" if len(gifts) != 1 else _pretty(gifts[0]['date']))
    facts = Table([
        [p('Receipt number', s_lbl), p(r['serial'], s_big), p('Date issued', s_lbl), p(_pretty(r['issued_on']), s_val)],
        [p('Place issued', s_lbl), p(r['place_issued'], s_val), p('Gift(s) received', s_lbl), p(when, s_val)],
    ], colWidths=[1.25 * inch, 2.1 * inch, 1.2 * inch, 2.3 * inch])
    facts.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
    story += [facts, Spacer(1, 6), p('Received from', s_lbl), p(r['donor_name'], s_big), p(r['donor_address'], s_val), Spacer(1, 12)]

    amounts = Table([
        [p('Amount of gift', s_val), p(f"${float(r['gift_total']):,.2f}", s_right)],
        [p('Value of any advantage received by the donor', s_val), p(f"${float(r['advantage_amount']):,.2f}", s_right)],
        [p('ELIGIBLE AMOUNT OF GIFT', s_big), p(f"${float(r['eligible_amount']):,.2f}", style('eligible', fontName='Helvetica-Bold', fontSize=12, alignment=TA_RIGHT))],
    ], colWidths=[5.0 * inch, 1.85 * inch])
    amounts.setStyle(TableStyle([('LINEABOVE', (0, 2), (-1, 2), 1, NAVY), ('LINEBELOW', (0, 0), (-1, 1), 0.4, LINE),
                                 ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
    story += [amounts]
    desc = r['advantage_description'] or 'None. No advantage was received in return for these gifts.'
    story += [Spacer(1, 4), p(f"Description of advantage: {desc}", s_note), Spacer(1, 12)]

    rows = [[p('Date received', s_lbl), p('Designation', s_lbl), p('Amount', style('lblr', fontName='Helvetica-Bold', fontSize=9, textColor=SLATE, alignment=TA_RIGHT))]]
    rows += [[p(_pretty(g['date']), s_val), p(g['category'], s_val), p(f"${float(g['amount']):,.2f}", s_right)] for g in gifts]
    detail = Table(rows, colWidths=[2.0 * inch, 3.3 * inch, 1.55 * inch], repeatRows=1)
    detail.setStyle(TableStyle([('LINEBELOW', (0, 0), (-1, 0), 0.8, NAVY), ('LINEBELOW', (0, 1), (-1, -1), 0.25, LINE),
                                ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 3)]))
    story += [detail, Spacer(1, 26)]

    sig = Table([[p('', s_val), p(r['signer_name'], s_big)], [HRFlowable(width='100%', thickness=0.8, color=NAVY), p(f"{r['signer_title']}, authorised to acknowledge gifts", s_note)]],
                colWidths=[3.2 * inch, 3.65 * inch])
    sig.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'BOTTOM')]))
    story += [Table([[p('Signature of authorised individual', s_lbl)], [Spacer(1, 22)], [sig]], colWidths=[6.85 * inch]),
              Spacer(1, 16), HRFlowable(width='100%', thickness=0.5, color=LINE), Spacer(1, 4),
              p(f"Canada Revenue Agency: {CRA_WEBSITE}", s_note),
              p('Please keep this receipt with your tax records.', s_note)]

    def decorate(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(SLATE)
        canvas.drawString(0.8 * inch, 0.45 * inch, f"Receipt no. {r['serial']}")
        canvas.drawRightString(letter[0] - 0.8 * inch, 0.45 * inch, f'Page {doc.page}')
        if r['status'] == 'cancelled':
            canvas.setFillColor(colors.Color(0.72, 0.11, 0.11, alpha=0.18))
            canvas.setFont('Helvetica-Bold', 90)
            canvas.translate(letter[0] / 2, letter[1] / 2)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, 'CANCELLED')
        canvas.restoreState()

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.8 * inch, rightMargin=0.8 * inch, topMargin=0.7 * inch, bottomMargin=0.8 * inch,
                      title=f"Official donation receipt {r['serial']}", author=r['charity_name'], pageCompression=0
                      ).build(story, onFirstPage=decorate, onLaterPages=decorate)
    return buf.getvalue()


# ───────────────────────── finance: register and issuing ─────────────────────────

def _bad_gift_rows():
    """Donations that cannot go on any receipt: unreadable date, or an amount that isn't a positive number.
    Gifts dated before the first receipt year are handled outside the app, so they are not reported."""
    bad = []
    first = str(first_receipt_year())
    for r in _app().query_db("SELECT id, donation_date, amount, donor_name FROM donations"):
        try:
            amount = float(r['amount'])
        except (TypeError, ValueError):
            amount = float('nan')
        reasons = []
        if _valid_date(str(r['donation_date'] or '')) and str(r['donation_date'])[:4] < first:
            continue
        if not _valid_date(str(r['donation_date'] or '')):
            reasons.append(f"date '{r['donation_date']}' is not a real date")
        if not math.isfinite(amount) or amount <= 0:
            reasons.append(f"amount {r['amount']} is not a positive number")
        if reasons:
            bad.append({'id': r['id'], 'donor': r['donor_name'] or '(no name)', 'reasons': '; '.join(reasons)})
    return bad


@receipts_bp.route('/receipts')
@_finance_required
def index():
    a = _app()
    today = date.today()
    first = first_receipt_year()
    default_year = str(max(first, today.year - 1 if today.month <= 3 else today.year))
    year = clean_year(request.args.get('year', default_year))
    if int(year) < first:
        if 'year' in request.args:
            flash(f'This app issues official receipts from {first} onward, so that is where we start.', 'info')
        year = str(first)
    years = sorted({y for y in ({int(r['yr']) for r in a.query_db("SELECT DISTINCT strftime('%Y',donation_date) AS yr FROM donations")
                                 if str(r['yr'] or '').isdigit()} | {today.year, first, int(year)}) if y >= first}, reverse=True)

    donors = a.query_db(
        """SELECT d.member_id, COUNT(*) AS n, SUM(d.amount) AS total FROM donations d
           LEFT JOIN finance_categories fc ON d.category_id=fc.id
           WHERE d.member_id IS NOT NULL AND d.amount > 0 AND COALESCE(fc.receiptable, 1)=1
             AND strftime('%Y', d.donation_date)=? GROUP BY d.member_id""", [year])
    to_issue, no_address = [], 0
    for d in donors:
        if active_receipt(d['member_id'], year):
            continue
        mem = a.query_db("SELECT id, first_name, last_name, address FROM members WHERE id=?", [d['member_id']], one=True)
        if not mem:
            continue
        ok = bool((mem['address'] or '').strip())
        no_address += 0 if ok else 1
        to_issue.append({'member_id': mem['id'], 'name': f"{mem['first_name']} {mem['last_name']}", 'n': d['n'],
                         'total': _money(d['total'] or 0), 'address_ok': ok})
    to_issue.sort(key=lambda x: x['name'].lower())

    receipts = []
    for r in a.query_db("SELECT * FROM receipts WHERE receipt_year=? ORDER BY seq", [int(year)]):
        r = dict(r)
        r['stale'] = r['status'] == 'issued' and is_stale(r)
        r['intact'] = integrity_ok(r)
        receipts.append(r)

    unattached = a.query_db(
        """SELECT COUNT(*) AS n, COALESCE(SUM(d.amount),0) AS total FROM donations d
           LEFT JOIN finance_categories fc ON d.category_id=fc.id
           WHERE d.member_id IS NULL AND d.amount > 0 AND COALESCE(fc.receiptable, 1)=1
             AND strftime('%Y', d.donation_date)=?""", [year], one=True)
    excluded = a.query_db(
        """SELECT COUNT(*) AS n, COALESCE(SUM(d.amount),0) AS total FROM donations d
           JOIN finance_categories fc ON d.category_id=fc.id
           WHERE fc.receiptable=0 AND d.amount > 0 AND strftime('%Y', d.donation_date)=?""", [year], one=True)
    values, missing = receipt_settings()
    return render_template('receipts_index.html', year=year, years=years, values=values, missing=missing,
                           to_issue=to_issue, no_address=no_address, receipts=receipts, bad=_bad_gift_rows()[:25],
                           unattached=unattached, excluded=excluded, first_year=first, ready_count=sum(1 for t in to_issue if t['address_ok']),
                           email_ready=_app().email_is_configured(_app()._fetch_one_standalone("SELECT * FROM email_settings LIMIT 1")),
                           is_super=a.is_super_admin())


@receipts_bp.route('/receipts/issue', methods=['POST'])
@_finance_required
def issue():
    a = _app()
    year = clean_year(request.form.get('year'))
    target = request.form.get('member_id', '')
    back = redirect(url_for('receipts.index', year=year))
    if target == 'all':
        issued, problems = 0, []
        rows = a.query_db(
            """SELECT DISTINCT d.member_id FROM donations d LEFT JOIN finance_categories fc ON d.category_id=fc.id
               WHERE d.member_id IS NOT NULL AND d.amount > 0 AND COALESCE(fc.receiptable, 1)=1
               AND strftime('%Y', d.donation_date)=?""", [year])
        for r in rows:
            if active_receipt(r['member_id'], year):
                continue
            rid, err = issue_receipt(r['member_id'], year, session['user_id'])
            if err:
                problems.append(err)
                if err.startswith('Receipt settings'):
                    break
            else:
                issued += 1
        if issued:
            flash(f"Issued {issued} receipt{'s' if issued != 1 else ''} for {year}.", 'success')
        if problems:
            flash(f"{len(problems)} could not be issued. First problem: {problems[0]}", 'warning')
        if not issued and not problems:
            flash(f'Every donor with gifts in {year} already has a receipt.', 'info')
        return back
    try:
        member_id = int(target)
    except ValueError:
        flash('Please choose a donor.', 'danger')
        return back
    rid, err = issue_receipt(member_id, year, session['user_id'])
    if err:
        flash(err, 'danger')
    else:
        r = a.query_db("SELECT serial, donor_name FROM receipts WHERE id=?", [rid], one=True)
        flash(f"Receipt {r['serial']} issued to {r['donor_name']}.", 'success')
    return back


@receipts_bp.route('/receipts/<int:receipt_id>/cancel', methods=['POST'])
@_finance_required
def cancel(receipt_id):
    a = _app()
    r = a.query_db("SELECT receipt_year FROM receipts WHERE id=?", [receipt_id], one=True)
    year = r['receipt_year'] if r else date.today().year
    reason, err = clean_text(request.form.get('reason'), 'The reason', 200)
    if not err and not reason:
        err = 'Please give the reason. It is kept with the cancelled receipt.'
    if err:
        flash(err, 'danger')
    else:
        msg, err = cancel_receipt(receipt_id, reason, bool(request.form.get('replace')), session['user_id'])
        flash(err or msg, 'danger' if err else 'success')
    return redirect(url_for('receipts.index', year=year))


@receipts_bp.route('/receipts/<int:receipt_id>/pdf')
@_login_required
def pdf(receipt_id):
    a = _app()
    r = a.query_db("SELECT * FROM receipts WHERE id=?", [receipt_id], one=True)
    if not r:
        flash('That receipt could not be found.', 'danger')
        return redirect(url_for('dashboard'))
    if not a.is_finance_admin():
        me = _me()
        if not me or r['member_id'] != me['id'] or r['status'] != 'issued':
            flash("That receipt isn't available to you.", 'danger')
            return redirect(url_for('receipts.mine'))
    return Response(build_pdf(dict(r)), mimetype='application/pdf', headers={
        'Content-Disposition': f'attachment; filename="Receipt-{r["serial"]}.pdf"',
        'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store'})


# ───────────────────────── members ─────────────────────────

@receipts_bp.route('/my-receipts')
@_login_required
def mine():
    a = _app()
    me = _me()
    rows = []
    if me:
        rows = a.query_db("SELECT * FROM receipts WHERE member_id=? AND status='issued' ORDER BY receipt_year DESC, seq DESC", [me['id']])
    return render_template('receipts_mine.html', receipts=rows, me=me)


# ───────────────────────── email notification ─────────────────────────

def notify_donor(r):
    """Tell the donor their receipt is ready (they download the PDF after signing in). Returns True if sent."""
    a = _app()
    m_ = a.query_db("SELECT email, first_name FROM members WHERE id=?", [r['member_id']], one=True) if r['member_id'] else None
    if not m_ or not (m_['email'] or '').strip():
        return False
    from html import escape
    link = f"{a._reset_base_url()}{url_for('receipts.mine')}"
    html = f"""<html><body style="font-family:Georgia,serif;max-width:600px;margin:auto;color:#1a2744;">
      <div style="background:#1a2744;padding:22px;text-align:center;"><h1 style="color:#c9a84c;margin:0;font-size:22px;">{escape(r['charity_name'])}</h1></div>
      <div style="padding:26px;background:#fff;border:1px solid #f0ece0;">
        <p>Dear {escape(m_['first_name'])},</p>
        <p>Thank you for your generous giving in {r['receipt_year']}. Your official donation receipt for income tax purposes is ready.</p>
        <table style="margin:14px 0;font-size:15px;"><tr><td style="padding:3px 18px 3px 0;color:#64748b;">Receipt number</td><td><strong>{escape(r['serial'])}</strong></td></tr>
        <tr><td style="padding:3px 18px 3px 0;color:#64748b;">Eligible amount</td><td><strong>${float(r['eligible_amount']):,.2f}</strong></td></tr></table>
        <p style="text-align:center;margin:24px 0;"><a href="{escape(link)}" style="background:#1a2744;color:#fff;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:bold;">Sign in to download your receipt</a></p>
        <p style="font-size:13px;color:#64748b;">Please keep the PDF with your tax records. God bless you!</p>
      </div></body></html>"""
    return bool(a.send_notification_email([m_['email']], f"Your {r['receipt_year']} official donation receipt ({r['serial']})", html))


@receipts_bp.route('/receipts/<int:receipt_id>/email', methods=['POST'])
@_finance_required
def email_one(receipt_id):
    a = _app()
    r = a.query_db("SELECT * FROM receipts WHERE id=?", [receipt_id], one=True)
    if not r or r['status'] != 'issued':
        flash('Only an issued receipt can be emailed.', 'danger')
        return redirect(url_for('receipts.index'))
    if notify_donor(dict(r)):
        a.execute_db("UPDATE receipts SET emailed_on=? WHERE id=?", [_today(), receipt_id])
        flash(f"Notification sent to {r['donor_name']}.", 'success')
    else:
        flash(f"Could not email {r['donor_name']}. Check that they have an email address and that email sending is set up.", 'danger')
    return redirect(url_for('receipts.index', year=r['receipt_year']))


def email_year(year):
    """Email every issued receipt of `year` that hasn't been emailed yet. Returns (sent, failed)."""
    a = _app()
    sent = failed = 0
    for r in a.query_db("SELECT * FROM receipts WHERE receipt_year=? AND status='issued' AND emailed_on IS NULL ORDER BY seq", [int(year)]):
        if notify_donor(dict(r)):
            a.execute_db("UPDATE receipts SET emailed_on=? WHERE id=?", [_today(), r['id']])
            sent += 1
        else:
            failed += 1
    return sent, failed


# ───────────────────────── settings (super admin) ─────────────────────────

@receipts_bp.route('/receipts/settings', methods=['GET', 'POST'])
@_super_required
def settings():
    a = _app()
    if request.method == 'POST':
        vals, errs = {}, []
        for field, label in (('receipt_charity_name', "The charity name"), ('receipt_place', 'The place issued'),
                             ('receipt_signer_name', "The signatory's name"), ('receipt_signer_title', "The signatory's title")):
            v, err = clean_text(request.form.get(field), label, 120)
            if err:
                errs.append(err)
            vals[field] = v
        if errs:
            flash(errs[0], 'danger')
            return redirect(url_for('receipts.settings'))
        raw_year = (request.form.get('receipt_first_year') or '').strip()
        if raw_year and (not raw_year.isdigit() or not 2000 <= int(raw_year) <= 2100):
            flash('The first receipt year must be a year between 2000 and 2100 (or leave it blank for 2027).', 'danger')
            return redirect(url_for('receipts.settings'))
        vals['receipt_first_year'] = int(raw_year) if raw_year else None
        before = dict(a.get_church_settings())
        a.execute_db("UPDATE church_settings SET receipt_charity_name=?, receipt_place=?, receipt_signer_name=?, receipt_signer_title=?, receipt_first_year=?",
                     [vals['receipt_charity_name'], vals['receipt_place'], vals['receipt_signer_name'], vals['receipt_signer_title'], vals['receipt_first_year']])
        changed = '; '.join(f"{k}: {before.get(k) or '(blank)'} → {v or '(blank)'}" for k, v in vals.items() if (before.get(k) or None) != v)
        a.audit('RECEIPT_SETTINGS_CHANGED', 'church_settings', None, None, changed or 'nothing changed')
        flash('Receipt settings saved.', 'success')
        return redirect(url_for('receipts.settings'))
    values, missing = receipt_settings()
    return render_template('receipts_settings.html', values=values, missing=missing, cs=dict(a.get_church_settings()))
