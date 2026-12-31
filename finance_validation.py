"""
Input checks for the money screens (donations, expenses, CSV import, online giving).

Plain functions with no Flask or database code, so they are easy to test.
Each parser returns (value, None) on success or (None, "friendly message") on
failure -- the page shows the message instead of crashing.
"""
import csv
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

MAX_AMOUNT = Decimal('1000000')
_AMOUNT_RE = re.compile(r'^[0-9]{1,9}(\.[0-9]{1,2})?$')   # plain 0-9 only (no full-width or other-script digits)
_ISO_DATE_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')


def parse_amount(raw, minimum=Decimal('0.01'), maximum=MAX_AMOUNT):
    """'$1,250.50' -> (1250.5, None).  Rejects blanks, letters, nan/inf, 1e9
    notation, negatives, zero, more than 2 decimals, and absurdly large values."""
    text = (raw or '').strip().replace('$', '').replace(',', '').replace(' ', '')
    if not text:
        return None, 'Please enter an amount.'
    if text.startswith('-'):
        return None, 'An amount cannot be negative. To fix a mistake, edit or delete the entry instead.'
    if not _AMOUNT_RE.match(text):
        return None, 'The amount must be a plain number such as 50 or 50.25.'
    value = Decimal(text)
    if value < minimum:
        return None, f'The amount must be at least ${minimum:,.2f}.'
    if value > maximum:
        return None, f'The amount cannot be more than ${maximum:,.0f}. Please check it.'
    return float(value), None


def parse_iso_date(raw, allow_blank_today=False, max_future_days=1):
    """'2026-03-01' -> ('2026-03-01', None).  Must be a real date, not before 2000 and
    not in the future (one day of slack for time zones)."""
    text = (raw or '').strip()
    if not text:
        if allow_blank_today:
            return date.today().isoformat(), None
        return None, 'Please enter a date.'
    if not _ISO_DATE_RE.match(text):
        return None, 'Please enter the date as YYYY-MM-DD.'
    try:
        d = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None, 'That date does not exist.'
    if d.year < 2000:
        return None, 'That date is too far in the past. Please check it.'
    if d > date.today() + timedelta(days=max_future_days):
        return None, 'The date cannot be in the future.'
    return d.isoformat(), None


def clean_text(raw, label, maxlen):
    """Trim; '' -> None; reject over-long text rather than silently cutting it."""
    text = (raw or '').strip()
    if not text:
        return None, None
    if len(text) > maxlen:
        return None, f'{label} is limited to {maxlen} characters.'
    return text, None


def clean_year(raw):
    """A 4-digit year between 2000 and next year, else the current year (as text)."""
    try:
        y = int(str(raw).strip())
    except (TypeError, ValueError):
        return str(date.today().year)
    return str(y) if 2000 <= y <= date.today().year + 1 else str(date.today().year)


_NUMBERISH = re.compile(r'^[+-]?[\d\s().\-]+$')          # 12.50, -3, +1 (587) 937-5270


def csv_safe(value):
    """Stop spreadsheet formula injection. A cell that starts with = + - @ (or a
    tab/return) can run as a formula when opened in Excel or Sheets, and names and
    notes come from people typing into forms. Prefix those with an apostrophe.
    Plain numbers and phone numbers are left alone."""
    if value is None:
        return ''
    if not isinstance(value, str):
        return value
    if value and value[0] in ('=', '@', '\t', '\r'):
        return "'" + value
    if value and value[0] in ('+', '-') and not _NUMBERISH.match(value):
        return "'" + value
    return value


class SafeCsvWriter:
    """csv.writer that neutralises formula-looking text in every cell."""
    def __init__(self, fileobj):
        self._w = csv.writer(fileobj)

    def writerow(self, row):
        self._w.writerow([csv_safe(c) for c in row])


def _norm(v):
    if v is None or v == '':
        return '(blank)'
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f'{float(v):.2f}' if isinstance(v, float) else str(v)
    return str(v)


def change_summary(old, new, fields):
    """'amount: 100.00 → 150.00; notes: (blank) → paid in cash'"""
    parts = []
    for f in fields:
        a, b = _norm(old.get(f)), _norm(new.get(f))
        if a != b:
            parts.append(f'{f}: {a} → {b}')
    return '; '.join(parts) or 'nothing changed'
