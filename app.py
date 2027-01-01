"""
Champions Connect — Church Management App
Built with Flask + SQLite
"""

from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, g, make_response
import sqlite3, os, hashlib, secrets, smtplib, re, threading, json, urllib.request, urllib.error
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, date, timedelta, timezone
from functools import wraps
from html import escape as html_escape
from urllib.parse import urlparse
from finance_validation import (parse_amount, parse_iso_date, clean_text, clean_year,
                                change_summary, SafeCsvWriter)

try:
    from dotenv import load_dotenv
    load_dotenv()  # loads .env in local dev; no-op if the file doesn't exist
except ImportError:
    pass

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024   # biggest request accepted (class manuals are limited to 15 MB each)
# SECRET_KEY should be set in the environment (.env locally, Render env vars
# in production) so sessions survive restarts/redeploys and stay consistent
# across gunicorn workers. Falls back to a random key (old behavior) if unset.
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
DATABASE = os.environ.get('DATABASE_PATH') or os.path.join(os.path.dirname(__file__), 'church.db')

# ── Security settings ──────────────────────────────────────────────────
# Render (and any host that sets SECURE_COOKIES / TRUST_PROXY) puts a proxy in front of the app. We then
#  * trust ONE proxy hop for the visitor's real IP and for http/https, so rate limits and the audit log see the
#    visitor and not Render's proxy, and the site knows it is being served over https;
#  * mark the session cookie "Secure" (https only). Locally (plain http) both stay off so development still works.
def _trust_proxy(environ):
    return bool(environ.get('RENDER') or environ.get('TRUST_PROXY'))

def _secure_cookies(environ):
    return bool(environ.get('RENDER') or environ.get('SECURE_COOKIES'))

if not os.environ.get('SECRET_KEY'):
    print("[security] WARNING: SECRET_KEY is not set. A random key is used, so everyone is signed out whenever the "
          "app restarts. Set SECRET_KEY in the environment (Render > Environment).")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,            # JavaScript can't read the session cookie
    SESSION_COOKIE_SAMESITE='Lax',           # not sent with cross-site POSTs (a second CSRF layer)
    SESSION_COOKIE_SECURE=_secure_cookies(os.environ),
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),   # sign-in expires after 14 days without use
)
if _trust_proxy(os.environ):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# CSRF protection on every POST/PUT/PATCH/DELETE request -- every <form> in
# templates/ carries a hidden csrf_token field (added app-wide; see git log).
# A few endpoints are deliberately exempted below because they can't carry a
# form-rendered token: a Stripe server-to-server webhook, and public JS fetch()
# calls that have their own narrower protections (unique-constraint on
# votes/likes, and the QA join flow is meant to be usable by anyone with the
# join code, logged in or not). The Q&A moderator action is NOT exempt any more:
# its fetch() sends the token in an X-CSRFToken header.
from flask_wtf import CSRFProtect
csrf = CSRFProtect(app)

# Rate limiting -- mainly to slow down brute-force login attempts. In-memory
# storage is fine here since Render's free-tier Procfile runs a single
# gunicorn worker (no shared state needed across processes).
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
limiter = Limiter(key_func=get_remote_address, app=app, default_limits=[])


# ─────────────────────────────────────────────
# DATABASE HELPERS
# ─────────────────────────────────────────────

# ── Engine selection ────────────────────────────────────────────────
# SQLite (default, zero setup) unless DATABASE_URL is set, in which case we
# use Postgres -- e.g. a free Neon/Supabase database in production, since
# Render's filesystem is wiped on every deploy and a local SQLite file
# can't survive that.
DATABASE_URL = os.environ.get('DATABASE_URL')
USE_POSTGRES = bool(DATABASE_URL)

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras


def _adapt_sql(query):
    """Rewrite the SQLite-only bits of a query so it also runs on Postgres,
    and (only for Postgres) swap ? placeholders for %s. This is centralized
    here so the ~150 queries elsewhere in this file never had to change.

    SQLite-only pieces handled:
      - strftime('%Y-%m', col) / strftime('%Y', col)  -> SUBSTR(col,1,7 or 4)
      - strftime('%Y-%m','now') / strftime('%Y','now') -> a quoted literal
      - date('now') / datetime('now')                  -> a quoted literal
      - INSERT OR REPLACE / INSERT OR IGNORE            -> ON CONFLICT ... (two
        specific known statements in this codebase; see below)

    The SUBSTR()/quoted-literal rewrites are applied on *both* engines --
    they're valid, correct SQLite too, so this is exercised by every
    existing SQLite-based test rather than only running under Postgres.
    """
    if "strftime(" in query or "date('now')" in query or "datetime('now')" in query:
        today = date.today()
        query = query.replace("strftime('%Y-%m','now')", f"'{today:%Y-%m}'")
        query = query.replace("strftime('%Y','now')", f"'{today:%Y}'")
        # members.created_at is a real TIMESTAMP column on Postgres (unlike
        # donation_date/event_date/scheduled_date, which are TEXT). Postgres
        # has no SUBSTR(timestamp,...) overload, so cast to ::text first --
        # but only on the Postgres branch, since ::text is Postgres-only
        # syntax and would break SQLite.
        if USE_POSTGRES:
            query = re.sub(r"strftime\('%Y-%m',\s*([\w\.]+)\)", r"SUBSTR(\1::text,1,7)", query)
            query = re.sub(r"strftime\('%Y',\s*([\w\.]+)\)", r"SUBSTR(\1::text,1,4)", query)
        else:
            query = re.sub(r"strftime\('%Y-%m',\s*([\w\.]+)\)", r"SUBSTR(\1,1,7)", query)
            query = re.sub(r"strftime\('%Y',\s*([\w\.]+)\)", r"SUBSTR(\1,1,4)", query)
        query = query.replace("date('now')", f"'{today.isoformat()}'")
        query = query.replace("datetime('now')", f"'{datetime.now():%Y-%m-%d %H:%M:%S}'")

    if USE_POSTGRES:
        # SQLite upsert shorthand -> Postgres ON CONFLICT, before the ? -> %s
        # swap below (matched against the original ? placeholders).
        query = query.replace(
            "INSERT OR REPLACE INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,'member')",
            "INSERT INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,'member') "
            "ON CONFLICT (member_id) DO UPDATE SET fellowship_id=EXCLUDED.fellowship_id, role=EXCLUDED.role")
        query = query.replace(
            "INSERT OR IGNORE INTO fellowship_attendance_records (session_id, member_id, status) VALUES (?,?,?)",
            "INSERT INTO fellowship_attendance_records (session_id, member_id, status) VALUES (?,?,?) "
            "ON CONFLICT (session_id, member_id) DO NOTHING")
        # CREATE TABLE ... id INTEGER PRIMARY KEY AUTOINCREMENT -- covers both
        # the big multi-statement schema scripts and the handful of
        # standalone CREATE TABLE statements added later (qb_settings,
        # audit_log, church_settings, etc.)
        query = query.replace('INTEGER PRIMARY KEY AUTOINCREMENT', 'SERIAL PRIMARY KEY')
        query = query.replace('?', '%s')

    return query


def _raw_connect():
    """Open a fresh DB connection for the configured engine. Rows come back
    as real dicts either way (sqlite3.Row supports dict()/['col'] access
    already; psycopg2's RealDictCursor is the Postgres equivalent), since
    the rest of this file uses row['col'] / dict(row) / row.get() patterns
    throughout, not positional indexing."""
    if USE_POSTGRES:
        conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
        # Autocommit so one failed statement (e.g. an "ALTER TABLE ADD COLUMN"
        # migration that already ran before) doesn't poison every statement
        # after it for the rest of the connection the way a Postgres
        # transaction normally would -- init_db() below relies on being able
        # to keep going after an expected failure, the same way it already
        # does under SQLite.
        conn.autocommit = True
        return conn
    else:
        conn = sqlite3.connect(DATABASE)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


def get_db():
    if 'db' not in g:
        g.db = _raw_connect()
    return g.db

@app.teardown_appcontext
def close_db(error):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def query_db(query, args=(), one=False):
    query = _adapt_sql(query)
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute(query, args)
        rv = cur.fetchall()
        cur.close()
    else:
        cur = db.execute(query, args)
        rv = cur.fetchall()
    return (rv[0] if rv else None) if one else rv

def execute_db(query, args=()):
    query = _adapt_sql(query)
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute(query, args)
        return cur
    else:
        cur = db.execute(query, args)
        db.commit()
        return cur

def execute_db_get_id(query, args=()):
    """Like execute_db, but returns the new row's id. Needed because
    psycopg2 cursors don't support sqlite3's cursor.lastrowid."""
    if USE_POSTGRES:
        query = _adapt_sql(query.rstrip().rstrip(';') + ' RETURNING id')
        db = get_db()
        cur = db.cursor()
        cur.execute(query, args)
        row = cur.fetchone()
        cur.close()
        return row['id'] if row else None
    else:
        return execute_db(query, args).lastrowid

def _fetch_one_standalone(sql):
    """Run a single no-param SELECT on a fresh connection outside of a
    Flask request/app context (e.g. from a route that isn't login_required
    but still needs settings), and return one row as a plain dict, or None."""
    db = _raw_connect()
    try:
        if USE_POSTGRES:
            cur = db.cursor()
            cur.execute(sql)
            row = cur.fetchone()
            cur.close()
        else:
            row = db.execute(sql).fetchone()
        return dict(row) if row else None
    finally:
        db.close()

def _exec(db, sql, params=()):
    """Engine-aware version of db.execute(), for the many raw db.execute()
    calls in init_db() below (which uses its own connection, not get_db()).
    Returns a cursor supporting .fetchone()/.fetchall() on both engines."""
    sql = _adapt_sql(sql)
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute(sql, params)
        return cur
    else:
        return db.execute(sql, params)

def _exec_script(db, sql):
    """Engine-aware version of db.executescript() for the CREATE TABLE
    blocks in init_db()."""
    if USE_POSTGRES:
        sql = re.sub(r'\bREAL\b', 'DOUBLE PRECISION', _adapt_sql(sql))   # plain REAL is single precision on Postgres
        cur = db.cursor()
        cur.execute(sql)
        cur.close()
    else:
        db.executescript(sql)

# New feature modules live in blueprints/ instead of this file, so a bug in a
# new module (giving, QuickBooks auto-sync, etc.) can't take down core routes
# the way one dropped line in this file once broke every login page.
from blueprints.giving import giving_bp
app.register_blueprint(giving_bp)
from blueprints.service import service_bp   # Order of Service
app.register_blueprint(service_bp)
from blueprints.schedule import schedule_bp  # weekly Service Schedule (feeds the Contact page)
app.register_blueprint(schedule_bp)
from blueprints.training import training_bp  # Spiritual Development Training
app.register_blueprint(training_bp)
from blueprints.receipts import receipts_bp  # Official donation receipts (CRA)
app.register_blueprint(receipts_bp)
from blueprints.departments import departments_bp  # Departments (serving teams)
app.register_blueprint(departments_bp)
from blueprints.categories import categories_bp  # Giving & expense categories
app.register_blueprint(categories_bp)
from blueprints.countdown import countdown_bp  # "Next up" countdown card
app.register_blueprint(countdown_bp)
from blueprints.prayer import prayer_bp  # Prayer Wall
app.register_blueprint(prayer_bp)
csrf.exempt(app.view_functions['giving.give_webhook'])  # Stripe server-to-server call, no session/form

# Salted, slow password hashing (see passwords.py). Older unsalted SHA-256 passwords still work and are
# upgraded to the new format the next time each person signs in.
from passwords import hash_password, verify_password, is_legacy_hash, validate_new_password, DUMMY_HASH


def set_password(user_id, new_password, keep_session=False):
    """Save a new password and record WHEN, which signs the person out of every other device.
    keep_session=True is for someone changing their OWN password: this device stays signed in."""
    stamp = _utcnow().isoformat()
    execute_db("UPDATE users SET password_hash=?, password_changed_at=? WHERE id=?", [hash_password(new_password), stamp, user_id])
    if keep_session and session.get('user_id') == user_id:
        session['pw_stamp'] = stamp


def safe_back(default_url):
    """Where to send someone 'back': the page they came from, but ONLY if it is this site."""
    ref = request.referrer
    if ref:
        p = urlparse(ref)
        if p.scheme in ('http', 'https') and p.netloc == request.host:
            return ref
    return default_url

def audit(action, target_type=None, target_id=None, target_name=None, detail=None):
    """Write an entry to the audit log. Call after any significant action."""
    try:
        from flask import request as freq
        uid   = session.get('user_id')
        uname = session.get('name', 'Unknown')
        ip    = freq.remote_addr
        execute_db(
            """INSERT INTO audit_log
               (user_id, user_name, action, target_type, target_id, target_name, detail, ip_address)
               VALUES (?,?,?,?,?,?,?,?)""",
            [uid, uname, action, target_type, target_id, target_name, detail, ip])
    except Exception as e:
        print(f"[Audit] Failed to log: {e}")


def get_church_settings():
    """Return church settings row, with safe defaults if not configured."""
    row = _fetch_one_standalone("SELECT * FROM church_settings LIMIT 1")
    if row:
        return row
    return {
        'org_name':    'RCCG Champions Parish',
        'org_address': '18811 - 111 Avenue NW, Edmonton, AB T5S 2X4',
        'org_city':    'Edmonton, Alberta, Canada',
        'cra_number':  '844574376 RR0001',
        'admin_email': 'rccgchampionsparish@gmail.com', 'website': '', 'phone': '',
        'service_times': '', 'facebook_url': 'https://facebook.com/rccg.champions',
        'instagram_url': 'https://www.instagram.com/rccgchampionsparishedmonton/',
        'youtube_url': 'https://www.youtube.com/@RCCGChampionsParishEdmonton'
    }


def mail_from_address(settings):
    """Address to use in the From header and as the envelope sender.

    Defaults to the SMTP login, which is what Gmail needs. Providers like
    Brevo log in with a technical ID (e.g. 1234@smtp-brevo.com) that is NOT
    a valid sender, so set MAIL_FROM_ADDRESS (in the environment) to a
    sender/domain verified with the provider. Unset = old behaviour."""
    return (os.environ.get('MAIL_FROM_ADDRESS') or '').strip() or settings['smtp_user']


SMTP_TIMEOUT = 10   # seconds. A slow or blocked mail server must never hang a page.


def _brevo_api_key():
    return (os.environ.get('BREVO_API_KEY') or '').strip()


def email_is_configured(settings):
    """True if we can send mail: Brevo's web API key is set (BREVO_API_KEY), or
    SMTP login details are saved in Email Settings."""
    if _brevo_api_key():
        return True
    return bool(settings and settings['smtp_user'] and settings['smtp_password'])


def _sender_name(settings):
    try:
        return settings['sender_name'] or 'Champions Connect'
    except (KeyError, IndexError, TypeError):
        return 'Champions Connect'


def _brevo_send(settings, to_email, subject, html_body, text_body=None):
    """Send ONE message through Brevo's web API (HTTPS, port 443). Unlike SMTP this
    is NOT blocked on Render's free plan. Needs BREVO_API_KEY and MAIL_FROM_ADDRESS
    (a sender verified in Brevo). Raises RuntimeError on failure."""
    sender_email = (os.environ.get('MAIL_FROM_ADDRESS') or '').strip()
    if not sender_email:
        raise RuntimeError('MAIL_FROM_ADDRESS must be set to a sender verified in Brevo when BREVO_API_KEY is used')
    payload = {'sender': {'name': _sender_name(settings), 'email': sender_email},
               'to': [{'email': to_email}], 'subject': subject, 'htmlContent': html_body}
    if text_body:
        payload['textContent'] = text_body
    req = urllib.request.Request(
        'https://api.brevo.com/v3/smtp/email', data=json.dumps(payload).encode('utf-8'), method='POST',
        headers={'api-key': _brevo_api_key(), 'content-type': 'application/json', 'accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=SMTP_TIMEOUT) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'ignore')[:300]
        raise RuntimeError(f'Brevo API error {e.code}: {detail}')
    except urllib.error.URLError as e:
        raise RuntimeError(f'Could not reach Brevo: {e.reason}')


def deliver_email(settings, to_email, subject, html_body, text_body=None):
    """Send ONE message to ONE person. Uses Brevo's web API when BREVO_API_KEY is
    set, otherwise SMTP (with a timeout). Raises on failure so callers can report it."""
    if _brevo_api_key():
        return _brevo_send(settings, to_email, subject, html_body, text_body)
    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From']    = f"{_sender_name(settings)} <{mail_from_address(settings)}>"
    msg['To']      = to_email
    if text_body:
        msg.attach(MIMEText(text_body, 'plain'))
    msg.attach(MIMEText(html_body, 'html'))
    srv = smtplib.SMTP(settings['smtp_host'], settings['smtp_port'], timeout=SMTP_TIMEOUT)
    try:
        srv.ehlo(); srv.starttls(); srv.ehlo()
        srv.login(settings['smtp_user'], settings['smtp_password'])
        srv.sendmail(mail_from_address(settings), to_email, msg.as_string())
    finally:
        try:
            srv.quit()
        except Exception:
            pass


def send_notification_email(to_emails, subject, html_body):
    """Email one or more people. Returns True only if every send succeeded; logs
    and returns False if email isn't set up or something fails. Safe to call from
    a background thread (it opens its own database connection)."""
    try:
        settings = _fetch_one_standalone("SELECT * FROM email_settings LIMIT 1")
        if not email_is_configured(settings):
            return False  # not configured: skip silently
        ok = True
        for to_email in (to_emails if isinstance(to_emails, list) else [to_emails]):
            try:
                deliver_email(settings, to_email, subject, html_body)
            except Exception as e:
                ok = False
                print(f"[Email] Failed to send to {to_email}: {e}")
        return ok
    except Exception as e:
        print(f"[Email] Failed to send: {e}")
        return False


def get_daily_verse():
    verses = query_db("SELECT * FROM prayer_verses WHERE is_active=1")
    if not verses:
        return None
    day_index = date.today().timetuple().tm_yday
    return verses[day_index % len(verses)]

def _table_exists(db, name):
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute("SELECT to_regclass(%s) AS r", ('public.' + name,))
        row = cur.fetchone()
        cur.close()
        return row['r'] is not None
    return db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


# The schedule as it was published on the Contact page when it became structured.
# (name, day, start, end, when_text, details, in_person, zoom, streamed)
STARTER_SCHEDULE = [
    ('Sunday School',               'Sunday',    '09:30', '10:00', None, None, 0, 0, 0),
    ('Sunday Worship Service',      'Sunday',    '10:10', '11:45', None, 'Streamed live on Facebook & YouTube', 1, 0, 1),
    ('Zoe Young Adults Church',     'Sunday',    None,    None,    '2nd, 3rd & 4th Sunday of each month', 'Ages 17–35', 0, 0, 0),
    ('Midweek Prayer',              'Wednesday', '18:00', '18:45', None, None, 0, 1, 0),
    ('Midweek Bible Study',         'Wednesday', '19:00', '20:00', None, None, 0, 1, 0),
    ('Pre-Teen Bible Study',        'Thursday',  '19:00', '20:00', None, None, 0, 1, 0),
    ('Last Friday Vigil',           'Friday',    '22:00', '23:00', 'Last Friday of each month', None, 0, 0, 0),
    ('Daily Early Morning Prayer',  'Every day', '05:00', '06:00', None, None, 0, 1, 0),
]

# ── Event flyers live in the DATABASE (the server's disk is wiped on every redeploy) ──
FLYER_TYPES = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif',
               'webp': 'image/webp', 'pdf': 'application/pdf'}
FLYER_MAX_BYTES = 5 * 1024 * 1024
_OLD_FLYER_MAX_BYTES = 10 * 1024 * 1024       # the old upload screen allowed 10 MB; honour those when copying them in


def _flyer_ok(ext, data):
    """Do the file's first bytes match what its extension says it is?"""
    if ext in ('jpg', 'jpeg'):
        return data[:3] == b'\xff\xd8\xff'
    if ext == 'png':
        return data[:8] == b'\x89PNG\r\n\x1a\n'
    if ext == 'gif':
        return data[:6] in (b'GIF87a', b'GIF89a')
    if ext == 'webp':
        return data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    if ext == 'pdf':
        return data[:4] == b'%PDF'
    return False


def _binary(data):
    """Wrap raw bytes for a database parameter (Postgres needs psycopg2.Binary; SQLite takes bytes)."""
    return psycopg2.Binary(data) if USE_POSTGRES else data


def _migrate_flyers_to_db(db):
    """Copy flyers that are still on disk into the database, then forget references to files that no longer exist."""
    upload_dir = os.path.join(os.path.dirname(__file__), 'static', 'uploads', 'events')
    try:
        rows = _exec(db, "SELECT id, flyer_filename FROM events WHERE flyer_filename IS NOT NULL "
                         "AND id NOT IN (SELECT event_id FROM event_flyers)").fetchall()
        for r in rows:
            name = os.path.basename(r['flyer_filename'])
            ext = os.path.splitext(name)[1].lower().lstrip('.')
            try:
                with open(os.path.join(upload_dir, name), 'rb') as fh:
                    data = fh.read(_OLD_FLYER_MAX_BYTES + 1)
            except OSError:
                continue
            if ext in FLYER_TYPES and data and len(data) <= _OLD_FLYER_MAX_BYTES and _flyer_ok(ext, data):
                _exec(db, "INSERT INTO event_flyers (event_id, content_type, size_bytes, data, uploaded_on) VALUES (?,?,?,?,?)",
                      (r['id'], FLYER_TYPES[ext], len(data), _binary(data), date.today().isoformat()))
        _exec(db, "UPDATE events SET flyer_filename=NULL WHERE flyer_filename IS NOT NULL AND id NOT IN (SELECT event_id FROM event_flyers)")
        db.commit()
    except Exception as e:
        print(f"[flyers] could not move old flyers into the database: {e}")


# Starter departments (name, icon, one-line description). Generic and editable; no leaders or times are assumed.
STARTER_DEPARTMENTS = [
    ('Choir',     '🎵', 'Leading the church in worship through song.'),
    ('Media',     '🎥', 'Capturing, streaming and sharing our services and programmes.'),
    ('Technical', '🎚️', 'Sound, projection and equipment that keep services running smoothly.'),
    ('Ushering',  '🤝', 'Welcoming everyone and helping our services run in good order.'),
    ('Protocol',  '🛡️', 'Hosting guests and special visitors and supporting order at services.'),
    ('Welfare',   '💛', 'Caring for members and families in need.'),
]


def _seed_service_schedule(db):
    for name, day, start, end, when, details, inp, zoom, streamed in STARTER_SCHEDULE:
        _exec(db, "INSERT INTO service_schedule (name,day,start_time,end_time,when_text,details,in_person,zoom,streamed,is_active) "
                  "VALUES (?,?,?,?,?,?,?,?,?,1)", (name, day, start, end, when, details, inp, zoom, streamed))


def init_db():
    db = _raw_connect()
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            signup_status TEXT DEFAULT 'approved',
            has_seen_welcome INTEGER DEFAULT 0,
            pending_fellowship_id INTEGER,
            phone TEXT,
            reason_for_joining TEXT,
            account_status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS email_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            smtp_host TEXT DEFAULT 'smtp.gmail.com',
            smtp_port INTEGER DEFAULT 587,
            smtp_user TEXT,
            smtp_password TEXT,
            sender_name TEXT DEFAULT 'Champions Connect',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            user_name TEXT,
            action TEXT NOT NULL,
            target_type TEXT,
            target_id INTEGER,
            target_name TEXT,
            detail TEXT,
            ip_address TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS church_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_name TEXT DEFAULT 'RCCG Champions Parish',
            org_address TEXT DEFAULT '18811 - 111 Avenue NW, Edmonton, AB T5S 2X4',
            org_city TEXT DEFAULT 'Edmonton, Alberta, Canada',
            cra_number TEXT DEFAULT '844574376 RR0001',
            admin_email TEXT,
            website TEXT,
            phone TEXT,
            service_times TEXT,
            facebook_url TEXT,
            instagram_url TEXT,
            youtube_url TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            email TEXT,
            phone TEXT,
            address TEXT,
            date_of_birth TEXT,
            join_date TEXT,
            voice_part TEXT,
            section TEXT,
            status TEXT DEFAULT 'active',
            emergency_contact_name TEXT,
            emergency_contact_phone TEXT,
            notes TEXT,
            on_mailing_list INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS duty_roster (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            duty_type TEXT NOT NULL,
            scheduled_date TEXT NOT NULL,
            service_type TEXT,
            status TEXT DEFAULT 'scheduled',
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            event_date TEXT NOT NULL,
            start_time TEXT,
            end_time TEXT,
            location TEXT,
            description TEXT,
            event_type TEXT,
            status TEXT DEFAULT 'upcoming',
            flyer_filename TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- DUTY REMINDERS
        CREATE TABLE IF NOT EXISTS duty_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            duty_id INTEGER NOT NULL REFERENCES duty_roster(id) ON DELETE CASCADE,
            reminder_type TEXT NOT NULL,   -- 'email', 'sms', 'both'
            remind_when TEXT NOT NULL,     -- 'same_day_morning', '1_day_before', '3_days_before', '1_week_before'
            sent INTEGER DEFAULT 0,
            sent_at TIMESTAMP,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- SMS SETTINGS
        CREATE TABLE IF NOT EXISTS sms_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            twilio_account_sid TEXT,
            twilio_auth_token TEXT,
            twilio_phone_number TEXT,
            is_enabled INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- CHOIR MEMBERSHIP (subset of members)
        CREATE TABLE IF NOT EXISTS choir_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER NOT NULL UNIQUE REFERENCES members(id) ON DELETE CASCADE,
            voice_part TEXT,
            section TEXT DEFAULT 'General',
            join_date TEXT,
            is_active INTEGER DEFAULT 1,
            notes TEXT,
            added_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS news_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            category TEXT DEFAULT 'announcement',
            is_published INTEGER DEFAULT 1,
            pinned INTEGER DEFAULT 0,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- BLOG POST LIKES
        CREATE TABLE IF NOT EXISTS post_likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL REFERENCES news_posts(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(post_id, user_id)
        );

        -- BLOG POST COMMENTS
        CREATE TABLE IF NOT EXISTS post_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL REFERENCES news_posts(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            comment_text TEXT NOT NULL,
            is_approved INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- SOCIAL MEDIA FEED SETTINGS
        CREATE TABLE IF NOT EXISTS social_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            page_id TEXT,
            access_token TEXT,
            handle TEXT,
            is_enabled INTEGER DEFAULT 0,
            last_fetched_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- CACHED SOCIAL FEED POSTS
        CREATE TABLE IF NOT EXISTS social_feed_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            post_id TEXT NOT NULL UNIQUE,
            message TEXT,
            image_url TEXT,
            post_url TEXT,
            posted_at TIMESTAMP,
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- USER MODULE PERMISSIONS (for module-level role assignments)
        CREATE TABLE IF NOT EXISTS user_module_roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            module TEXT NOT NULL,
            role TEXT NOT NULL,
            assigned_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, module)
        );

        CREATE TABLE IF NOT EXISTS finance_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            color TEXT DEFAULT '#6366f1'
        );

        CREATE TABLE IF NOT EXISTS donations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
            donor_name TEXT,
            amount REAL NOT NULL,
            category_id INTEGER REFERENCES finance_categories(id),
            donation_date TEXT NOT NULL,
            payment_method TEXT DEFAULT 'cash',
            reference_number TEXT,
            notes TEXT,
            recorded_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS stripe_donors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            stripe_customer_id TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER REFERENCES finance_categories(id),
            description TEXT NOT NULL,
            amount REAL NOT NULL,
            expense_date TEXT NOT NULL,
            payment_method TEXT DEFAULT 'cash',
            receipt_number TEXT,
            approved_by INTEGER REFERENCES users(id),
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS prayer_verses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reference TEXT NOT NULL,
            verse_text TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            added_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS scripture_month (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month_year TEXT NOT NULL UNIQUE,
            reference TEXT NOT NULL,
            scripture_text TEXT NOT NULL,
            theme TEXT,
            set_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS email_blasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            recipient_count INTEGER DEFAULT 0,
            sent_by INTEGER REFERENCES users(id),
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'sent',
            error_msg TEXT
        );
        -- REHEARSALS
        CREATE TABLE IF NOT EXISTS rehearsals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            rehearsal_date TEXT NOT NULL,
            start_time TEXT,
            end_time TEXT,
            location TEXT DEFAULT 'Main Hall',
            notes TEXT,
            status TEXT DEFAULT 'scheduled',
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- REHEARSAL ATTENDANCE
        CREATE TABLE IF NOT EXISTS rehearsal_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rehearsal_id INTEGER NOT NULL REFERENCES rehearsals(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            status TEXT DEFAULT 'present',
            notes TEXT,
            UNIQUE(rehearsal_id, member_id)
        );

        -- SERVICE ATTENDANCE
        CREATE TABLE IF NOT EXISTS service_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_date TEXT NOT NULL,
            service_type TEXT DEFAULT 'Sunday Service',
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            status TEXT DEFAULT 'present',
            notes TEXT,
            recorded_by INTEGER REFERENCES users(id),
            UNIQUE(service_date, member_id)
        );

        -- SONG LIBRARY
        CREATE TABLE IF NOT EXISTS songs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            artist TEXT,
            key_signature TEXT,
            tempo TEXT,
            genre TEXT,
            youtube_url TEXT,
            lyrics_notes TEXT,
            status TEXT DEFAULT 'active',
            added_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- PASSWORD RESET TOKENS
        CREATE TABLE IF NOT EXISTS password_resets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token TEXT NOT NULL UNIQUE,
            expires_at TIMESTAMP NOT NULL,
            used INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

    """)

    # Admin user
    if not _exec(db, "SELECT id FROM users WHERE email='admin@championschoir.ca'").fetchone():
        _exec(db, "INSERT INTO users (email,password_hash,first_name,last_name,role) VALUES (?,?,?,?,?)",
            ('admin@championschoir.ca', hash_password('admin123'), 'Admin', 'User', 'admin'))

    # Finance categories
    if _exec(db, "SELECT COUNT(*) as c FROM finance_categories").fetchone()['c'] == 0:
        for cat in [
            ('Tithes','Regular tithing','#6366f1'),
            ('Offerings','General offerings','#22c55e'),
            ('Special Donations','One-time gifts','#f59e0b'),
            ('Choir Dues','Monthly dues','#3b82f6'),
            ('Fundraising','Fundraising proceeds','#ec4899'),
            ('Miscellaneous','Other','#94a3b8'),
        ]:
            _exec(db, "INSERT INTO finance_categories (name,description,color) VALUES (?,?,?)", cat)

    # Members
    if _exec(db, "SELECT COUNT(*) as c FROM members").fetchone()['c'] == 0:
        for m in [
            ('Grace','Osei','grace.osei@email.com','780-555-0101','Soprano','Lead','active','2021-01-15'),
            ('Emmanuel','Tetteh','etetteh@email.com','780-555-0102','Tenor','General','active','2020-06-01'),
            ('Abena','Mensah','abena.m@email.com','780-555-0103','Alto','Deputy','active','2019-03-20'),
            ('Kofi','Asante','kofi.a@email.com','780-555-0104','Bass','General','active','2022-02-10'),
            ('Adjoa','Boateng','adjoa.b@email.com','780-555-0105','Soprano','General','active','2021-08-14'),
            ('Kwame','Darko','kwame.d@email.com','780-555-0106','Bass','General','inactive','2020-11-05'),
            ('Efua','Amponsah','efua.a@email.com','780-555-0107','Alto','General','active','2023-01-22'),
            ('Nana','Owusu','nana.o@email.com','780-555-0108','Tenor','Lead','active','2018-09-30'),
        ]:
            _exec(db, """INSERT INTO members
                (first_name,last_name,email,phone,voice_part,section,status,join_date,on_mailing_list)
                VALUES (?,?,?,?,?,?,?,?,1)""", m)

    # Duties
    if _exec(db, "SELECT COUNT(*) as c FROM duty_roster").fetchone()['c'] == 0:
        for d in [
            (1,'Worship Leader','2025-02-16','Sunday Service'),
            (2,'Keyboard','2025-02-16','Sunday Service'),
            (3,'Announcements','2025-02-16','Sunday Service'),
            (4,'Drums','2025-02-16','Sunday Service'),
            (5,'Offering','2025-02-16','Sunday Service'),
            (6,'Worship Leader','2025-02-23','Sunday Service'),
            (7,'Keyboard','2025-02-23','Sunday Service'),
            (8,'Announcements','2025-02-23','Sunday Service'),
        ]:
            _exec(db, "INSERT INTO duty_roster (member_id,duty_type,scheduled_date,service_type) VALUES (?,?,?,?)", d)

    # Donations
    if _exec(db, "SELECT COUNT(*) as c FROM donations").fetchone()['c'] == 0:
        for d in [
            (1,None,250.00,1,'2025-01-05','e-transfer'),
            (2,None,100.00,2,'2025-01-05','cash'),
            (3,None,150.00,1,'2025-01-12','cheque'),
            (4,None,80.00,4,'2025-01-12','cash'),
            (5,None,200.00,1,'2025-01-19','e-transfer'),
            (None,'Anonymous Donor',500.00,3,'2025-01-26','cash'),
            (1,None,250.00,1,'2025-02-02','e-transfer'),
        ]:
            _exec(db, "INSERT INTO donations (member_id,donor_name,amount,category_id,donation_date,payment_method) VALUES (?,?,?,?,?,?)", d)

    # News posts
    if _exec(db, "SELECT COUNT(*) as c FROM news_posts").fetchone()['c'] == 0:
        for post in [
            ('Welcome to Champions Connect! 🎉',
             'We are thrilled to launch our new church management platform. Champions Connect brings our community closer together — track events, duties, donations and more all in one place. To God be the glory!',
             'announcement', 1, 1),
            ('Choir Rehearsal This Saturday',
             'Reminder that our weekly choir rehearsal takes place this Saturday at 10am in the main hall. Please bring your music sheets. Director Nana Owusu will be leading the session. Attendance is important — see you there!',
             'event', 1, 0),
            ('Praise Report — Fundraiser Success! 🙌',
             'Glory to God! Our recent fundraising concert raised over $3,200 for our building renovation fund. Thank you to everyone who contributed and attended. God bless you all abundantly!',
             'praise_report', 1, 0),
        ]:
            _exec(db, "INSERT INTO news_posts (title,body,category,is_published,pinned) VALUES (?,?,?,?,?)", post)

    # Prayer verses
    if _exec(db, "SELECT COUNT(*) as c FROM prayer_verses").fetchone()['c'] == 0:
        verses = [
            ('Philippians 4:13','I can do all things through Christ who strengthens me.'),
            ('Psalm 46:1','God is our refuge and strength, an ever-present help in trouble.'),
            ('Jeremiah 29:11','For I know the plans I have for you, declares the Lord, plans to prosper you and not to harm you, plans to give you hope and a future.'),
            ('Isaiah 40:31','But those who hope in the Lord will renew their strength. They will soar on wings like eagles; they will run and not grow weary, they will walk and not be faint.'),
            ('Proverbs 3:5-6','Trust in the Lord with all your heart and lean not on your own understanding; in all your ways submit to him, and he will make your paths straight.'),
            ('Romans 8:28','And we know that in all things God works for the good of those who love him, who have been called according to his purpose.'),
            ('Psalm 23:1','The Lord is my shepherd, I lack nothing.'),
            ('John 3:16','For God so loved the world that he gave his one and only Son, that whoever believes in him shall not perish but have eternal life.'),
            ('Matthew 6:33','But seek first his kingdom and his righteousness, and all these things will be given to you as well.'),
            ('Psalm 150:6','Let everything that has breath praise the Lord. Praise the Lord!'),
            ('Colossians 3:16','Let the message of Christ dwell among you richly as you teach and admonish one another with all wisdom through psalms, hymns, and songs from the Spirit.'),
            ('Ephesians 5:19','Speaking to one another with psalms, hymns, and songs from the Spirit. Sing and make music from your heart to the Lord.'),
        ]
        for v in verses:
            _exec(db, "INSERT INTO prayer_verses (reference,verse_text,is_active) VALUES (?,?,1)", v)

    # Scripture of month
    if _exec(db, "SELECT COUNT(*) as c FROM scripture_month").fetchone()['c'] == 0:
        _exec(db, "INSERT INTO scripture_month (month_year,reference,scripture_text,theme) VALUES (?,?,?,?)", (
            datetime.now().strftime('%Y-%m'),
            'Psalm 100:1-2',
            'Shout for joy to the Lord, all the earth. Worship the Lord with gladness; come before him with joyful songs.',
            'Joyful Worship'))


    # Rehearsals seed
    if _exec(db, "SELECT COUNT(*) as c FROM rehearsals").fetchone()['c'] == 0:
        for r in [
            ('Weekly Choir Practice','2025-02-15','10:00','12:00','Main Hall','Bring sheet music for Sunday service'),
            ('Weekly Choir Practice','2025-02-22','10:00','12:00','Main Hall','Focus on praise section'),
            ('Special Rehearsal — Easter Prep','2025-03-01','09:00','13:00','Main Hall','Full run-through of Easter program'),
        ]:
            _exec(db, "INSERT INTO rehearsals (title,rehearsal_date,start_time,end_time,location,notes) VALUES (?,?,?,?,?,?)", r)

    # Songs seed
    if _exec(db, "SELECT COUNT(*) as c FROM songs").fetchone()['c'] == 0:
        for s in [
            ('Way Maker','Sinach','G','Medium','Gospel','https://youtube.com/watch?v=iom5tMCWFpA','Key change at bridge'),
            ('Goodness of God','Bethel Music','A','Slow','Contemporary Worship',None,'Beautiful for offering time'),
            ('Great Is Thy Faithfulness','Traditional','F','Moderate','Hymn',None,'Full choir arrangement'),
            ('Yes and Amen','Housefires','D','Upbeat','Contemporary Worship',None,'Great opener'),
            ('The Blessing','Elevation Worship','G','Slow','Contemporary Worship','https://youtube.com/watch?v=DXDH9GnpKGs','4-part harmony'),
            ('Joyful Joyful','Traditional','Bb','Upbeat','Hymn',None,'Christmas and special occasions'),
        ]:
            _exec(db, "INSERT INTO songs (title,artist,key_signature,tempo,genre,youtube_url,lyrics_notes) VALUES (?,?,?,?,?,?,?)", s)

    # Email settings
    if _exec(db, "SELECT COUNT(*) as c FROM email_settings").fetchone()['c'] == 0:
        _exec(db, "INSERT INTO email_settings (smtp_host,smtp_port,sender_name) VALUES ('smtp.gmail.com',587,'RCCG Champions Parish')")

    if _exec(db, "SELECT COUNT(*) as c FROM church_settings").fetchone()['c'] == 0:
        _exec(db, """INSERT INTO church_settings
            (org_name, org_address, org_city, cra_number, admin_email, facebook_url, instagram_url, youtube_url)
            VALUES ('RCCG Champions Parish','18811 - 111 Avenue NW, Edmonton, AB T5S 2X4','Edmonton, Alberta, Canada','844574376 RR0001',
                'rccgchampionsparish@gmail.com','https://facebook.com/rccg.champions',
                'https://www.instagram.com/rccgchampionsparishedmonton/','https://www.youtube.com/@RCCGChampionsParishEdmonton')"""  )

    # SMS settings
    if _exec(db, "SELECT COUNT(*) as c FROM sms_settings").fetchone()['c'] == 0:
        _exec(db, "INSERT INTO sms_settings (twilio_account_sid,twilio_auth_token,twilio_phone_number,is_enabled) VALUES (NULL,NULL,NULL,0)")

    # QuickBooks settings
    try:
        _exec(db, """CREATE TABLE IF NOT EXISTS qb_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT,
            client_secret TEXT,
            redirect_uri TEXT DEFAULT 'http://localhost:5000/quickbooks/callback',
            realm_id TEXT,
            access_token TEXT,
            refresh_token TEXT,
            token_expires_at TIMESTAMP,
            company_name TEXT,
            is_connected INTEGER DEFAULT 0,
            last_sync_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        _exec(db, """CREATE TABLE IF NOT EXISTS qb_sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            records_synced INTEGER DEFAULT 0,
            records_failed INTEGER DEFAULT 0,
            status TEXT DEFAULT 'success',
            notes TEXT,
            synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        _exec(db, """ALTER TABLE members ADD COLUMN qb_customer_id TEXT""")
        _exec(db, """ALTER TABLE donations ADD COLUMN qb_transaction_id TEXT""")
        _exec(db, """ALTER TABLE expenses ADD COLUMN qb_expense_id TEXT""")
    except Exception:
        pass
    if _exec(db, "SELECT COUNT(*) as c FROM qb_settings").fetchone()['c'] == 0:
        _exec(db, "INSERT INTO qb_settings (client_id,client_secret,is_connected) VALUES (NULL,NULL,0)")

    # Migrate legacy roles
    _exec(db, "UPDATE users SET role='super_admin' WHERE role='admin'")
    _exec(db, "UPDATE users SET role='finance_admin' WHERE role='finance'")

    # House Fellowship tables
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS house_fellowships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            location TEXT,
            meeting_day TEXT,
            meeting_time TEXT,
            is_active INTEGER DEFAULT 1,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS fellowship_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            role TEXT DEFAULT 'member',
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(member_id)
        );
        CREATE TABLE IF NOT EXISTS fellowship_announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS fellowship_prayer_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id) ON DELETE CASCADE,
            request_text TEXT NOT NULL,
            submitted_by INTEGER REFERENCES users(id),
            submitter_name TEXT,
            is_answered INTEGER DEFAULT 0,
            is_private INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS fellowship_attendance_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id) ON DELETE CASCADE,
            session_date TEXT NOT NULL,
            session_type TEXT DEFAULT 'Regular Meeting',
            notes TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS fellowship_attendance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES fellowship_attendance_sessions(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            status TEXT DEFAULT 'present',
            UNIQUE(session_id, member_id)
        );
        CREATE TABLE IF NOT EXISTS fellowship_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            event_date TEXT NOT NULL,
            start_time TEXT,
            location TEXT,
            description TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # Fellowship transfer requests table
    _exec_script(db, '''
        CREATE TABLE IF NOT EXISTS fellowship_transfer_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            from_fellowship_id INTEGER REFERENCES house_fellowships(id),
            to_fellowship_id INTEGER NOT NULL REFERENCES house_fellowships(id),
            reason TEXT,
            status TEXT DEFAULT 'pending',
            reviewed_by INTEGER REFERENCES users(id),
            reviewed_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')

    # Migration: create audit_log if not exists (for existing databases)
    try:
        _exec(db, """CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, user_name TEXT, action TEXT NOT NULL,
            target_type TEXT, target_id INTEGER, target_name TEXT,
            detail TEXT, ip_address TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.commit()
    except Exception:
        pass

    # Migration: create church_settings if not exists (for existing databases)
    try:
        _exec(db, """CREATE TABLE IF NOT EXISTS church_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_name TEXT DEFAULT 'RCCG Champions Parish',
            org_address TEXT DEFAULT '18811 - 111 Avenue NW, Edmonton, AB T5S 2X4',
            org_city TEXT DEFAULT 'Edmonton, Alberta, Canada',
            cra_number TEXT DEFAULT '844574376 RR0001',
            admin_email TEXT, website TEXT, phone TEXT, service_times TEXT,
            facebook_url TEXT, instagram_url TEXT, youtube_url TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.commit()
        if _exec(db, "SELECT COUNT(*) as c FROM church_settings").fetchone()['c'] == 0:
            _exec(db, """INSERT INTO church_settings (org_name,org_address,org_city,cra_number,admin_email,facebook_url,instagram_url,youtube_url)
                VALUES ('RCCG Champions Parish','18811 - 111 Avenue NW, Edmonton, AB T5S 2X4',
                'Edmonton, Alberta, Canada','844574376 RR0001','rccgchampionsparish@gmail.com',
                'https://facebook.com/rccg.champions','https://www.instagram.com/rccgchampionsparishedmonton/',
                'https://www.youtube.com/@RCCGChampionsParishEdmonton')""")
            db.commit()
    except Exception:
        pass

    # Migration: add new columns to church_settings if they don't exist yet (existing DBs)
    for col, definition in [
        ('service_times',  'TEXT'),
        ('facebook_url',   'TEXT'),
        ('instagram_url',  'TEXT'),
        ('youtube_url',    'TEXT'),
        ('receipt_charity_name', 'TEXT'),
        ('receipt_place',        'TEXT'),
        ('receipt_signer_name',  'TEXT'),
        ('receipt_signer_title', 'TEXT'),
        ('receipt_first_year',   'INTEGER'),
    ]:
        try:
            _exec(db, f"ALTER TABLE church_settings ADD COLUMN {col} {definition}")
            db.commit()
        except Exception:
            pass  # Column already exists

    # Migration: seed the Zoe Young Adults giving category if it's not there yet
    try:
        if not _exec(db, "SELECT id FROM finance_categories WHERE name='Zoe Young Adults'").fetchone():
            _exec(db, "INSERT INTO finance_categories (name,description,color) VALUES (?,?,?)",
                  ('Zoe Young Adults', 'Giving designated for the Zoe Young Adults ministry', '#8b5cf6'))
            db.commit()
    except Exception:
        pass

    # Money columns made earlier on Postgres are single precision (about 7 significant digits: cents are lost above
    # roughly $100,000 and sums drift). Convert them once to double precision, rounding to cents. (Going through
    # double precision first matters: a direct real->numeric cast keeps only 6 digits, turning 99,999.99 into 100,000.00.)
    if USE_POSTGRES:
        for _tbl in ('donations', 'expenses'):
            try:
                _row = _exec(db, "SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name=? AND column_name='amount'", (_tbl,)).fetchone()
                if _row and _row['data_type'] == 'real':
                    _exec(db, f"ALTER TABLE {_tbl} ALTER COLUMN amount TYPE DOUBLE PRECISION USING ROUND(amount::double precision::numeric, 2)::double precision")
                    db.commit()
            except Exception as _e:
                print(f"[money] could not convert {_tbl}.amount: {_e}")

    # Giving categories can now be managed in the app: add the columns that support hiding, giving/expense use, and
    # leaving a category off tax receipts. Existing categories keep working exactly as before (shown, both, on receipts).
    for _col, _definition in [('is_active', 'INTEGER DEFAULT 1'), ('kind', "TEXT DEFAULT 'both'"), ('receiptable', 'INTEGER DEFAULT 1')]:
        try:
            _exec(db, f"ALTER TABLE finance_categories ADD COLUMN {_col} {_definition}")
            db.commit()
        except Exception:
            pass                                              # already there

    # Rename the giving category Women of Zion -> Blessed Women. This MUST come before the defaults below are
    # seeded, otherwise a brand-new empty "Blessed Women" category would be created first and block the rename.
    try:
        _exec(db, "UPDATE finance_categories SET name='Blessed Women', description='Giving designated for the Blessed Women ministry' WHERE name='Women of Zion'")
        db.commit()
    except Exception as _e:            # a "Blessed Women" category already exists: leave both as they are
        print(f"[rename] category skipped: {_e}")

    # Migration: seed giving categories for the other 4 ministry pages
    for cat_name, cat_desc, cat_color in [
        ('Teenagers\' Ministry', 'Giving designated for the Teenagers\' Ministry', '#2563eb'),
        ('Men of Valour',        'Giving designated for the Men of Valour ministry', '#334155'),
        ('Blessed Women',        'Giving designated for the Blessed Women ministry', '#be185d'),
        ('Prayer Band',          'Giving designated for the Prayer Band ministry', '#0f766e'),
    ]:
        try:
            if not _exec(db, "SELECT id FROM finance_categories WHERE name=?", [cat_name]).fetchone():
                _exec(db, "INSERT INTO finance_categories (name,description,color) VALUES (?,?,?)",
                      (cat_name, cat_desc, cat_color))
                db.commit()
        except Exception:
            pass

    # Migration: add new columns to users if they don't exist yet
    for col, definition in [
        ('has_seen_welcome',      'INTEGER DEFAULT 0'),
        ('signup_status',        "TEXT DEFAULT 'approved'"),
        ('pending_fellowship_id','INTEGER'),
        ('phone',                'TEXT'),
        ('reason_for_joining',   'TEXT'),
        ('account_status',       "TEXT DEFAULT 'active'"),
        ('password_changed_at',  'TEXT'),
    ]:
        try:
            _exec(db, f"ALTER TABLE users ADD COLUMN {col} {definition}")
            db.commit()
        except Exception:
            pass  # Column already exists

    # Seed 3 house fellowships
    if _exec(db, "SELECT COUNT(*) as c FROM house_fellowships").fetchone()['c'] == 0:
        for name in [
            'Champions Westerners House Fellowship',
            'Champions Northside House Fellowship',
            'Champions Southside House Fellowship',
        ]:
            _exec(db, "INSERT INTO house_fellowships (name) VALUES (?)", (name,))

    # Q&A tables
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS qa_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            join_code TEXT NOT NULL UNIQUE,
            status TEXT DEFAULT 'active',
            moderation INTEGER DEFAULT 0,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS qa_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES qa_sessions(id) ON DELETE CASCADE,
            question_text TEXT NOT NULL,
            submitter_name TEXT DEFAULT 'Anonymous',
            vote_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'visible',
            is_featured INTEGER DEFAULT 0,
            is_answered INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS qa_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER NOT NULL REFERENCES qa_questions(id) ON DELETE CASCADE,
            voter_token TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(question_id, voter_token)
        );

        -- CONTACT PAGE FAQ BOT -- simple keyword-matched FAQ today; the
        -- matching logic lives in one place (answer_faq_question() in
        -- app.py) so it can be swapped for an AI model later without
        -- changing this schema, the /api/faq-bot route, or the widget.
        CREATE TABLE IF NOT EXISTS faq_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            keywords TEXT,
            display_order INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- CHILDREN'S MINISTRY -- Phase 6
        CREATE TABLE IF NOT EXISTS children_classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age_range TEXT,
            leader_name TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS children (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            date_of_birth TEXT,
            class_id INTEGER REFERENCES children_classes(id) ON DELETE SET NULL,
            allergy_notes TEXT,
            medical_notes TEXT,
            emergency_contact_name TEXT,
            emergency_contact_phone TEXT,
            photo_consent INTEGER DEFAULT 1,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS guardians (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            phone TEXT,
            email TEXT,
            member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- Approved pickup list: which guardians may pick up which child.
        -- Checkout (for now) is verified against this list by staff; the
        -- pickup_code on children_checkins is captured for a future
        -- stricter mode where the code is also required, not just the name.
        CREATE TABLE IF NOT EXISTS child_guardians (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
            guardian_id INTEGER NOT NULL REFERENCES guardians(id) ON DELETE CASCADE,
            relationship TEXT,
            is_primary INTEGER DEFAULT 0,
            UNIQUE(child_id, guardian_id)
        );

        CREATE TABLE IF NOT EXISTS children_checkins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
            class_id INTEGER NOT NULL REFERENCES children_classes(id) ON DELETE CASCADE,
            session_date TEXT NOT NULL,
            pickup_code TEXT,
            checked_in_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            checked_in_by INTEGER REFERENCES users(id),
            dropoff_guardian_id INTEGER REFERENCES guardians(id),
            checked_out_at TIMESTAMP,
            checked_out_by INTEGER REFERENCES users(id),
            pickup_guardian_id INTEGER REFERENCES guardians(id),
            notes TEXT,
            UNIQUE(child_id, session_date)
        );
    """)

    # Service Schedule (see blueprints/schedule.py). Seeded ONCE, only when the
    # table is first created, with the schedule that used to live in one text box.
    schedule_existed = _table_exists(db, 'service_schedule')
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS service_schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            day TEXT NOT NULL,
            start_time TEXT,
            end_time TEXT,
            when_text TEXT,
            details TEXT,
            join_link TEXT,
            in_person INTEGER DEFAULT 0,
            zoom INTEGER DEFAULT 0,
            streamed INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    if not schedule_existed:
        _seed_service_schedule(db)

    # Rename: Women of Zion -> Blessed Women. Updates data that already exists; harmless on every later start.
    for _sql, _args in [
            ("UPDATE events SET event_type='Blessed Women' WHERE event_type='Women of Zion'", ()),
            ("UPDATE news_posts SET category='blessedwomen' WHERE category='zion'", ()),
            ("UPDATE faq_entries SET answer=REPLACE(answer,'Women of Zion','Blessed Women') WHERE answer LIKE ?", ('%Women of Zion%',)),
            ("UPDATE faq_entries SET question=REPLACE(question,'Women of Zion','Blessed Women') WHERE question LIKE ?", ('%Women of Zion%',)),
            ("UPDATE faq_entries SET keywords=REPLACE(keywords,'Women of Zion','Blessed Women') WHERE keywords LIKE ?", ('%Women of Zion%',))]:
        try:
            _exec(db, _sql, _args)
        except Exception as _e:        # e.g. a "Blessed Women" category already exists: leave it as is
            print(f"[rename] skipped: {_e}")

    # Prayer Wall (see blueprints/prayer.py). member_id is NULL for a "completely anonymous" request: nothing links it to anyone.
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS prayer_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
            body TEXT NOT NULL,
            category TEXT,
            audience TEXT NOT NULL DEFAULT 'wall',
            name_mode TEXT NOT NULL DEFAULT 'first_name',
            status TEXT NOT NULL DEFAULT 'new',
            is_answered INTEGER DEFAULT 0,
            answer_note TEXT,
            answered_on TEXT,
            team_note TEXT,
            reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            reviewed_on TEXT,
            created_on TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS prayer_prayed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL REFERENCES prayer_requests(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            UNIQUE(request_id, member_id)
        );
    """)

    # Event flyers (images / PDFs), stored in the database so a redeploy can't delete them.
    _exec_script(db, f"""
        CREATE TABLE IF NOT EXISTS event_flyers (
            event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            data {'BYTEA' if USE_POSTGRES else 'BLOB'} NOT NULL,
            uploaded_on TEXT
        );
    """)
    _migrate_flyers_to_db(db)

    # Departments = serving teams (see blueprints/departments.py). The six below are created ONCE, when the table
    # is first made; after that they are yours to edit, hide or delete and are never re-added.
    departments_existed = _table_exists(db, 'departments')
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS departments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            slug TEXT NOT NULL UNIQUE,
            tagline TEXT,
            description TEXT,
            meets TEXT,
            how_to_join TEXT,
            contact_email TEXT,
            icon TEXT,
            is_active INTEGER DEFAULT 1,
            sort_order INTEGER DEFAULT 0,
            created_on TEXT
        );
        CREATE TABLE IF NOT EXISTS department_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            department_id INTEGER NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'member',
            joined_on TEXT,
            UNIQUE(department_id, member_id)
        );
    """)
    if not departments_existed:
        for i, (nm, icon, tag) in enumerate(STARTER_DEPARTMENTS, 1):
            _exec(db, "INSERT INTO departments (name, slug, tagline, icon, is_active, sort_order, created_on) VALUES (?,?,?,?,1,?,?)",
                  (nm, nm.lower(), tag, icon, i, date.today().isoformat()))

    # Wrong-password log, used to pause sign-in for one email after too many wrong guesses.
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS login_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL,
            failed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_login_failures_email ON login_failures (email, failed_at);
    """)

    # Official donation receipts (see blueprints/receipts.py): issued once, then locked.
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_year INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            serial TEXT NOT NULL UNIQUE,
            member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
            donor_name TEXT NOT NULL,
            donor_address TEXT NOT NULL,
            charity_name TEXT NOT NULL,
            charity_address TEXT NOT NULL,
            registration_number TEXT NOT NULL,
            place_issued TEXT NOT NULL,
            signer_name TEXT NOT NULL,
            signer_title TEXT NOT NULL,
            gift_total REAL NOT NULL,
            advantage_amount REAL NOT NULL DEFAULT 0,
            advantage_description TEXT,
            eligible_amount REAL NOT NULL,
            gifts_json TEXT NOT NULL,
            gifts_count INTEGER NOT NULL,
            issued_on TEXT NOT NULL,
            issued_by INTEGER REFERENCES users(id),
            status TEXT NOT NULL DEFAULT 'issued',
            replaces_id INTEGER,
            replaced_by_id INTEGER,
            cancelled_on TEXT,
            cancelled_by INTEGER,
            cancel_reason TEXT,
            emailed_on TEXT,
            content_hash TEXT NOT NULL,
            UNIQUE(receipt_year, seq)
        );
    """)

    # Spiritual Development Training (see blueprints/training.py). Manuals are stored IN the
    # database (BLOB / BYTEA), because the server's own disk is wiped on every redeploy.
    training_existed = _table_exists(db, 'training_courses')
    _exec_script(db, f"""
        CREATE TABLE IF NOT EXISTS training_courses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            is_active INTEGER DEFAULT 1,
            sort_order INTEGER DEFAULT 0,
            created_on TEXT
        );
        CREATE TABLE IF NOT EXISTS training_cohorts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL REFERENCES training_courses(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            start_date TEXT,
            end_date TEXT,
            capacity INTEGER,
            registration_open INTEGER DEFAULT 1,
            is_active INTEGER DEFAULT 1,
            notes TEXT,
            created_on TEXT
        );
        CREATE TABLE IF NOT EXISTS training_registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cohort_id INTEGER NOT NULL REFERENCES training_cohorts(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'requested',
            requested_on TEXT,
            decided_on TEXT,
            completed_on TEXT,
            decided_by INTEGER REFERENCES users(id),
            note TEXT,
            UNIQUE(cohort_id, member_id)
        );
        CREATE TABLE IF NOT EXISTS training_materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL REFERENCES training_courses(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT,
            version_label TEXT,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            data {'BYTEA' if USE_POSTGRES else 'BLOB'} NOT NULL,
            is_active INTEGER DEFAULT 1,
            uploaded_by INTEGER REFERENCES users(id),
            uploaded_on TEXT
        );
        CREATE TABLE IF NOT EXISTS training_downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_id INTEGER NOT NULL REFERENCES training_materials(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
            downloaded_on TEXT
        );
    """)
    if not training_existed:
        for i, (nm, desc) in enumerate([
                ('Believers Class', 'Foundations of the Christian faith for new believers.'),
                ('Workers in Training', 'Preparation for serving in a church department.')], 1):
            _exec(db, "INSERT INTO training_courses (name, description, is_active, sort_order, created_on) VALUES (?,?,1,?,?)",
                  (nm, desc, i, date.today().isoformat()))

    # Order of Service tables (see blueprints/service.py)
    _exec_script(db, """
        CREATE TABLE IF NOT EXISTS service_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_date TEXT NOT NULL,
            title TEXT NOT NULL,
            start_time TEXT,
            notes TEXT,
            is_published INTEGER DEFAULT 0,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS service_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id INTEGER NOT NULL REFERENCES service_plans(id) ON DELETE CASCADE,
            sort_order INTEGER NOT NULL DEFAULT 0,
            item_time TEXT,
            title TEXT NOT NULL,
            details TEXT,
            assignee_text TEXT
        );

        CREATE TABLE IF NOT EXISTS service_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES service_items(id) ON DELETE CASCADE,
            member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
            UNIQUE(item_id, member_id)
        );
    """)

    # "Next up" countdown: which schedule rows count, which weeks of the month they fall on, and which event is featured.
    try:
        _exec(db, "ALTER TABLE service_schedule ADD COLUMN countdown INTEGER DEFAULT 0")
        _exec(db, "UPDATE service_schedule SET countdown=1 WHERE day='Sunday' AND name LIKE ?", ('%Worship%',))   # the first time only
        db.commit()
    except Exception:
        pass
    try:
        _exec(db, "ALTER TABLE service_schedule ADD COLUMN weeks TEXT")
        db.commit()
    except Exception:
        pass
    for _when, _weeks in (('Last Friday of each month', 'L'), ('2nd, 3rd & 4th Sunday of each month', '2,3,4')):
        try:                                       # turn the starter rows' wording into structure, unless someone already set it
            _exec(db, "UPDATE service_schedule SET weeks=? WHERE weeks IS NULL AND when_text=?", (_weeks, _when))
            db.commit()
        except Exception:
            pass
    try:
        _exec(db, "ALTER TABLE events ADD COLUMN show_countdown INTEGER DEFAULT 0")
        db.commit()
    except Exception:
        pass

    # Remember who has already been emailed about their part in a published order of service. The first time the column
    # is added, everyone on a plan that is ALREADY published counts as told, so turning this on never mass-emails old plans.
    try:
        _exec(db, "ALTER TABLE service_assignments ADD COLUMN notified_on TEXT")
        _exec(db, "UPDATE service_assignments SET notified_on='before-emails' WHERE item_id IN "
                  "(SELECT i.id FROM service_items i JOIN service_plans p ON i.plan_id=p.id WHERE p.is_published=1)")
        db.commit()
    except Exception:
        pass                                                   # column already there
    # Migration: seed a starter set of FAQ bot entries if the table is empty.
    # Admins can add/edit/remove these from Contact Page FAQs in the sidebar.
    try:
        if _exec(db, "SELECT COUNT(*) as c FROM faq_entries").fetchone()['c'] == 0:
            starter_faqs = [
                ("How do I become a member?",
                 "Welcome! You can create a free account from the Log In page (tap \"Sign Up\"). "
                 "Your account activates immediately -- no waiting for approval.",
                 "member membership join account signup register", 1),
                ("How do I join a House Fellowship?",
                 "Once you're logged in, go to My Portal and tap \"Request to Join a Fellowship.\" "
                 "A fellowship leader or admin will review your request.",
                 "fellowship house group join small", 2),
                ("How can I give or donate online?",
                 "Tap the \"Give Online\" button on this page, or on your Dashboard once logged in. "
                 "Giving is processed securely by Stripe.", 
                 "give giving donate donation tithe offering pay stripe", 3),
                ("I'm interested in the choir -- how do I get involved?",
                 "Choir members are linked to the Choir Hub by a Choir Admin. Reach out to us using the "
                 "contact details on this page and we'll connect you with the choir team.",
                 "choir sing singing music duty roster", 4),
                ("Do you have a ministry for young adults or teens?",
                 "Yes! Visit the Ministries page to see Zoe Young Adults, Teenagers' Ministry, Men of "
                 "Valour, Blessed Women and Prayer Band -- each has its own page with more detail.",
                 "ministry ministries youth teen teenager young adult ", 5),
                ("How do I reset or change my password?",
                 "If you're logged in, go to your Dashboard and tap \"Change Password.\" If you're locked "
                 "out, use the contact details on this page to reach an admin.",
                 "password reset forgot login locked", 6),
            ]
            for q, a, kw, order in starter_faqs:
                _exec(db, "INSERT INTO faq_entries (question,answer,keywords,display_order) VALUES (?,?,?,?)",
                      (q, a, kw, order))
            db.commit()
    except Exception:
        pass

    # Social settings stubs
    if _exec(db, "SELECT COUNT(*) as c FROM social_settings").fetchone()['c'] == 0:
        for platform in ['facebook','instagram']:
            _exec(db, "INSERT INTO social_settings (platform,is_enabled) VALUES (?,0)", (platform,))

    # Choir membership — add existing members who have voice_part set
    if _exec(db, "SELECT COUNT(*) as c FROM choir_members").fetchone()['c'] == 0:
        members_with_voice = _exec(db, "SELECT id,voice_part,section,join_date FROM members WHERE voice_part IS NOT NULL AND voice_part != ''").fetchall()
        for m in members_with_voice:
            try:
                _exec(db, "INSERT INTO choir_members (member_id,voice_part,section,join_date,is_active) VALUES (?,?,?,?,1)",
                    (m['id'], m['voice_part'], m['section'] or 'General', m['join_date']))
            except Exception:
                pass

    # Migration safety columns
    for col_sql in [
        "ALTER TABLE members ADD COLUMN is_choir_member INTEGER DEFAULT 0",
        "ALTER TABLE news_posts ADD COLUMN allow_comments INTEGER DEFAULT 1",
        "ALTER TABLE news_posts ADD COLUMN likes_count INTEGER DEFAULT 0",
        "ALTER TABLE news_posts ADD COLUMN comments_count INTEGER DEFAULT 0",
    ]:
        try: _exec(db, col_sql)
        except Exception: pass

    # Sync is_choir_member flag
    _exec(db, "UPDATE members SET is_choir_member=1 WHERE id IN (SELECT member_id FROM choir_members WHERE is_active=1)")

    # Add flyer_filename column to existing events tables (migration safety)
    try:
        _exec(db, "ALTER TABLE events ADD COLUMN flyer_filename TEXT")
    except Exception:
        pass

    db.commit()
    db.close()


# ─────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# ROLE SYSTEM
# Roles: super_admin (alias: admin), finance_admin (alias: finance),
#        choir_admin, content_admin, events_admin, children_admin, training_admin, prayer_admin, member.
#        "Fellowship leader" is not a user role: it is a person's role
#        inside a house fellowship (fellowship_members.role = 'leader').
# Rule: a super admin can do everything; every other admin role manages
# ONLY its own module. The sidebar (templates/base.html) must never show
# something the server wouldn't allow, and the server must never allow
# something the sidebar hides -- tests/test_access_control.py checks both.
# ─────────────────────────────────────────────

ROLE_HIERARCHY = {
    'super_admin':    100,
    'admin':          100,  # legacy alias
    'finance_admin':  50,
    'finance':        50,   # legacy alias
    'choir_admin':    50,
    'content_admin':  50,
    'events_admin':   50,
    'children_admin': 50,
    'training_admin': 50,
    'prayer_admin':   50,
    'member':         10,
}
ASSIGNABLE_ROLES = ['super_admin', 'finance_admin', 'choir_admin', 'content_admin', 'events_admin',
                    'children_admin', 'training_admin', 'prayer_admin', 'member']


def get_role_level(role): return ROLE_HIERARCHY.get(role or 'member', 10)

def is_super_admin():    return session.get('role') in ('super_admin','admin')
def is_finance_admin():  return session.get('role') in ('super_admin','admin','finance_admin','finance')
def is_choir_admin():    return session.get('role') in ('super_admin','admin','choir_admin')
def is_content_admin():  return session.get('role') in ('super_admin','admin','content_admin')
def is_events_admin():   return session.get('role') in ('super_admin','admin','events_admin')
def is_children_admin(): return session.get('role') in ('super_admin','admin','children_admin')
def is_training_admin(): return session.get('role') in ('super_admin','admin','training_admin')   # Spiritual Development
def is_prayer_admin():   return session.get('role') in ('super_admin','admin','prayer_admin')     # the Prayer Team
def is_comms_admin():    return session.get('role') in ('super_admin','admin','events_admin')  # mass email / SMS (events admin, not finance)
def is_choir_viewer():   return is_choir_admin() or bool(session.get('is_choir_member'))

def is_fellowship_admin():
    return session.get('role') in ('super_admin', 'admin', 'fellowship_leader')

def get_user_fellowship(user_id):
    """Return the fellowship where this user's linked member is a leader or member."""
    return query_db("""SELECT hf.*, fm.role as fm_role FROM house_fellowships hf
        JOIN fellowship_members fm ON hf.id=fm.fellowship_id
        JOIN members m ON fm.member_id=m.id
        WHERE m.user_id=?""", [user_id], one=True)

def fellowship_access(fellowship_id, leader_only=False):
    """True if the current user may act inside this house fellowship:
    super admins always; otherwise only a member (or, with leader_only,
    a leader) of THAT fellowship -- not of any other one."""
    if is_super_admin():
        return True
    my = get_user_fellowship(session.get('user_id'))
    if not my or my['id'] != fellowship_id:
        return False
    return (not leader_only) or my['fm_role'] == 'leader'

def _can_list_members():
    """Who may fetch the member-name list (used by the 'add member' box on a
    fellowship page): directory viewers and fellowship leaders."""
    if session.get('role') in ('super_admin','admin','finance_admin','finance','choir_admin'):
        return True
    my = get_user_fellowship(session.get('user_id'))
    return bool(my and my['fm_role'] == 'leader')

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in.','warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

@app.after_request
def _security_headers(resp):
    h = resp.headers
    h.setdefault('X-Content-Type-Options', 'nosniff')
    h.setdefault('X-Frame-Options', 'SAMEORIGIN')                       # nobody else can put our pages in a frame
    h.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    h.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    h.setdefault('Content-Security-Policy', "frame-ancestors 'self'; base-uri 'self'; object-src 'none'")
    if request.is_secure:
        h.setdefault('Strict-Transport-Security', 'max-age=31536000')   # browsers insist on https from now on
    # Pages shown to a signed-in person are private: never keep them in a browser or proxy cache, so the Back
    # button on a shared phone can't show someone else's giving or receipts after they sign out.
    if request.endpoint != 'static' and 'user_id' in session and 'Cache-Control' not in h:
        h['Cache-Control'] = 'private, no-store'
    return resp


@app.before_request
def _sync_session_with_database():
    """Check the signed-in person against the database on every request, so that:
      * changing someone's role (e.g. removing Finance Admin) takes effect at once, not at their next login
      * a deleted account is signed out immediately
      * after a password change or reset, every OTHER device is signed out"""
    if 'user_id' not in session or request.endpoint in (None, 'static'):
        return
    user = query_db("SELECT id, role, first_name, last_name, account_status, password_changed_at FROM users WHERE id=?",
                    [session['user_id']], one=True)
    if not user or user['account_status'] == 'deleted':
        session.clear()
        flash('Please sign in again.', 'warning')
        return redirect(url_for('login'))
    stamp = user['password_changed_at'] or ''
    if 'pw_stamp' not in session:                      # a session from before this check existed: adopt the current stamp
        session['pw_stamp'] = stamp
    elif session['pw_stamp'] != stamp:
        session.clear()
        flash('Your password was changed, so please sign in again.', 'info')
        return redirect(url_for('login'))
    if session.get('role') != user['role']:
        session['role'] = user['role']
    full_name = f"{user['first_name']} {user['last_name']}"
    if session.get('name') != full_name:
        session['name'] = full_name


@app.before_request
def _force_default_password_change():
    """If this session logged in with the published default admin
    credential, lock navigation to Church Settings (where they can change
    it) and logout, until it's rotated. Static assets, the webhook, and
    public pages stay reachable so the rest of the site keeps working for
    everyone else while the admin fixes this."""
    if not session.get('force_password_change'):
        return
    allowed = {'church_settings_page', 'admin_change_own_password', 'logout', 'static', None}
    if request.endpoint in allowed or (request.endpoint or '').startswith('giving.'):
        return
    flash('Please change the default admin password before continuing.', 'danger')
    return redirect(url_for('church_settings_page'))

def admin_required(f):
    """Super admin only. (It used to mean "any role at level 50+", which let
    every module admin into mass email, exports and QuickBooks. Prefer the
    specific per-module decorators below.)"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_super_admin():
            flash('Access denied — admin role required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def super_admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_super_admin():
            flash('Access denied — super admin only.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def directory_view_required(f):
    """View the Member Directory (list/detail/JSON). Super Admin, Finance
    Admin, and Choir Admin -- Choir Admin gets view-only, not add/edit/delete
    (see directory_edit_required below). Everyone else (Content Admin,
    Events Admin, plain members) loses directory access entirely, per
    QA feedback that it was too widely reachable."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not (is_finance_admin() or is_choir_admin()):
            flash('Access denied — you do not have permission to view the member directory.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def directory_edit_required(f):
    """Add/edit/delete a member record. Super Admin + Finance Admin only --
    narrower than directory_view_required on purpose."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_finance_admin():
            flash('Access denied — only Super Admin or Finance Admin can add, edit, or remove member records.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def finance_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_finance_admin():
            flash('Access denied — finance admin required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def choir_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_choir_admin():
            flash('Access denied — choir admin required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def content_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_content_admin():
            flash('Access denied — content admin required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def events_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_events_admin():
            flash('Access denied — events admin required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def children_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_children_admin():
            flash('Access denied — children\'s ministry admin required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def comms_required(f):
    """Mass Email page (compose, send, mailing list): super admin and events admin.
    Changing the SMTP / Twilio credentials is super admin only."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_comms_admin():
            flash('Access denied — communications access required.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def choir_view_required(f):
    """Choir admins and active choir members (e.g. to see the duty roster)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        if not is_choir_viewer():
            flash('Access denied — choir members only.','danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

def get_current_user():
    if 'user_id' in session:
        if getattr(g, '_current_user', None) is None:
            g._current_user = query_db("SELECT * FROM users WHERE id=?", [session['user_id']], one=True)
        return g._current_user
    return None

@app.context_processor
def inject_globals():
    return dict(
        current_user=get_current_user(), now=datetime.now(), date=date,
        is_super_admin=is_super_admin, is_finance_admin=is_finance_admin,
        is_choir_admin=is_choir_admin, is_content_admin=is_content_admin,
        is_events_admin=is_events_admin, is_children_admin=is_children_admin,
        is_comms_admin=is_comms_admin, is_choir_viewer=is_choir_viewer, is_training_admin=is_training_admin, is_prayer_admin=is_prayer_admin,
    )


# ─────────── AUTH ROUTES ───────────

LOGIN_LOCK_THRESHOLD = 8       # wrong passwords for ONE email within the window ...
LOGIN_LOCK_MINUTES   = 15      # ... and sign-in for that email pauses (Forgot password still works)


def _recent_login_failures(email):
    cutoff = (_utcnow() - timedelta(minutes=LOGIN_LOCK_MINUTES)).strftime('%Y-%m-%d %H:%M:%S')
    return query_db("SELECT COUNT(*) AS n FROM login_failures WHERE email=? AND failed_at>=?", [email, cutoff], one=True)['n']


def _record_login_failure(email):
    if not email:
        return
    now = _utcnow()
    execute_db("INSERT INTO login_failures (email, failed_at) VALUES (?,?)", [email, now.strftime('%Y-%m-%d %H:%M:%S')])
    execute_db("DELETE FROM login_failures WHERE failed_at<?", [(now - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')])
    if _recent_login_failures(email) == LOGIN_LOCK_THRESHOLD:
        audit('LOGIN_LOCKED', 'user', None, email, f'{LOGIN_LOCK_THRESHOLD} wrong passwords in {LOGIN_LOCK_MINUTES} minutes')


@app.route('/login', methods=['GET','POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        email    = request.form.get('email', '').strip().lower()[:120]
        password = request.form.get('password', '')
        user     = query_db("SELECT * FROM users WHERE email=?", [email], one=True)
        if email and _recent_login_failures(email) >= LOGIN_LOCK_THRESHOLD:
            verify_password(DUMMY_HASH, password)          # do the same work as a normal attempt
            flash(f'Too many sign-in attempts. Please wait {LOGIN_LOCK_MINUTES} minutes, or use "Forgot password?".', 'danger')
            return render_template('login.html')
        # Always check a hash -- a real one, or a dummy -- so a wrong email and a wrong password look and feel the same.
        valid = verify_password(user['password_hash'] if user else DUMMY_HASH, password)
        if user and valid and user['account_status'] != 'deleted':
            session.clear()                                # a fresh session on every sign-in (blocks session fixation)
            session.permanent = True
            session['user_id']  = user['id']
            session['role']     = user['role']
            session['name']     = f"{user['first_name']} {user['last_name']}"
            session['pw_stamp'] = user['password_changed_at'] or ''
            execute_db("DELETE FROM login_failures WHERE email=?", [email])
            if is_legacy_hash(user['password_hash']):      # upgrade an old unsalted hash while we hold the password
                execute_db("UPDATE users SET password_hash=? WHERE id=?", [hash_password(password), user['id']])
            # Check if this user is a choir member — used to show/hide choir nav
            choir_check = query_db("""SELECT cm.id FROM choir_members cm
                JOIN members m ON cm.member_id=m.id
                WHERE (m.user_id=? OR m.email=?) AND cm.is_active=1""",
                [user['id'], user['email']], one=True)
            session['is_choir_member'] = choir_check is not None
            audit('LOGIN', 'user', user['id'], f"{user['first_name']} {user['last_name']}")
            # The default admin password used to be published in the README: force a change, every time, until rotated.
            if user['email'] == 'admin@championschoir.ca' and password == 'admin123':
                session['force_password_change'] = True
                flash('You are signed in with the published default password. For security, please change it now before continuing.', 'danger')
                return redirect(url_for('church_settings_page'))
            flash(f"Welcome back, {user['first_name']}! 🙌", 'success')
            return redirect(url_for('dashboard'))
        _record_login_failure(email)
        flash('Invalid email or password.', 'danger')
    return render_template('login.html')

@app.route('/signup', methods=['GET','POST'])
@limiter.limit("10 per minute", methods=["POST"])
def signup():
    fellowships = query_db("SELECT id, name FROM house_fellowships WHERE is_active=1 ORDER BY name")
    if request.method == 'POST':
        email      = request.form.get('email','').strip().lower()
        first      = request.form.get('first_name','').strip()
        last       = request.form.get('last_name','').strip()
        pw         = request.form.get('password','')
        phone      = request.form.get('phone','').strip()
        fellowship = request.form.get('fellowship_id','').strip()
        reason     = request.form.get('reason_for_joining','').strip()

        if not all([email, pw, first, last]):
            flash('First name, last name, email and password are required.', 'danger')
            return render_template('signup.html', fellowships=fellowships)
        pw_problem = validate_new_password(pw, email)
        if pw_problem:
            flash(pw_problem, 'danger')
            return render_template('signup.html', fellowships=fellowships)
        if query_db("SELECT id FROM users WHERE email=?", [email], one=True):
            flash('That email is already registered. Please log in.', 'danger')
            return render_template('signup.html', fellowships=fellowships)

        # Create user — active immediately
        execute_db(
            "INSERT INTO users (email,password_hash,first_name,last_name,role,"
            "signup_status,pending_fellowship_id,phone,reason_for_joining) VALUES (?,?,?,?,?,?,?,?,?)",
            (email, hash_password(pw), first, last, 'member',
             'approved', fellowship or None, phone or None, reason or None))

        # Create active member record right away
        new_user = query_db("SELECT id FROM users WHERE email=?", [email], one=True)
        execute_db(
            "INSERT INTO members (first_name,last_name,email,phone,status,user_id) VALUES (?,?,?,?,?,?)",
            (first, last, email, phone or None, 'active', new_user['id']))

        new_member = query_db("SELECT id FROM members WHERE user_id=?", [new_user['id']], one=True)

        # Fellowship: assign immediately if chosen
        joined_fellowship = None
        if fellowship:
            joined_fellowship = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship], one=True)
            if joined_fellowship:
                execute_db(
                    "INSERT OR REPLACE INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,'member')",
                    [fellowship, new_member['id']])

        # Notify super admins + fellowship leader by email
        notify_emails = []
        super_admins = query_db("SELECT email FROM users WHERE role='super_admin' AND email IS NOT NULL")
        notify_emails += [u['email'] for u in super_admins]
        if joined_fellowship:
            leader = query_db("""SELECT u.email FROM users u
                JOIN members m ON m.user_id=u.id
                JOIN fellowship_members fm ON fm.member_id=m.id
                WHERE fm.fellowship_id=? AND fm.role='leader' AND u.email IS NOT NULL""",
                [fellowship], one=True)
            if leader and leader['email'] not in notify_emails:
                notify_emails.append(leader['email'])

        if notify_emails:
            app_url = request.host_url.rstrip('/')
            cs = get_church_settings()  # pre-existing bug: this was referenced below but never assigned, so this email 500'd on every signup
            fellowship_name = joined_fellowship['name'] if joined_fellowship else 'None selected'
            email_html = f"""
            <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;">
              <div style="background:#1a2744;padding:24px 28px;border-radius:8px 8px 0 0;">
                <h2 style="color:#c9a84c;margin:0;">✝ Champions Connect</h2>
                <p style="color:rgba(255,255,255,.7);margin:4px 0 0;font-size:13px;">New Member Registration</p>
              </div>
              <div style="background:#fff;padding:28px;border:1px solid #e2e8f0;border-top:none;">
                <h3 style="color:#1a2744;margin-top:0;">New member joined</h3>
                <table style="width:100%;border-collapse:collapse;font-size:14px;">
                  <tr><td style="padding:8px 0;color:#64748b;width:140px;">Name</td><td style="padding:8px 0;font-weight:700;">{html_escape(first)} {html_escape(last)}</td></tr>
                  <tr><td style="padding:8px 0;color:#64748b;">Email</td><td style="padding:8px 0;">{html_escape(email)}</td></tr>
                  <tr><td style="padding:8px 0;color:#64748b;">Phone</td><td style="padding:8px 0;">{html_escape(phone) if phone else '—'}</td></tr>
                  <tr><td style="padding:8px 0;color:#64748b;">Fellowship</td><td style="padding:8px 0;">{html_escape(fellowship_name or '')}</td></tr>
                </table>
                <p style="color:#64748b;font-size:13px;margin-top:16px;">
                  Member is active and can log in immediately.
                </p>
                <a href="{app_url}/admin/users" style="background:#1a2744;color:#fff;padding:12px 24px;border-radius:6px;text-decoration:none;font-weight:700;font-size:14px;display:inline-block;margin-top:8px;">
                  View in Admin →
                </a>
              </div>
              <div style="background:#f8f8f8;padding:14px 28px;border-radius:0 0 8px 8px;font-size:11px;color:#94a3b8;border:1px solid #e2e8f0;border-top:none;">
                {html_escape(cs['org_name'] or '')} · {html_escape(cs['org_city'] or '')}
              </div>
            </div>"""
            # Send in the background: a slow mail server must never keep a new member waiting
            # on a blank page (the account is already saved at this point).
            threading.Thread(target=send_notification_email,
                             args=(notify_emails, f"New member joined: {first} {last}", email_html),
                             daemon=True).start()

        audit('USER_SIGNUP', 'user', new_user['id'], f'{first} {last}', f'Fellowship: {fellowship or "none"}')
        flash(f'Welcome to Champions Connect, {first}! ✅ Log in below.', 'success')
        return redirect(url_for('login'))
    return render_template('signup.html', fellowships=fellowships)

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out.','info')
    return redirect(url_for('login'))


# ─────────── DASHBOARD ───────────

@app.route('/')
@login_required
def dashboard():
    daily_verse  = get_daily_verse()
    pinned_news  = query_db("SELECT * FROM news_posts WHERE is_published=1 AND pinned=1 ORDER BY created_at DESC LIMIT 2")

    if is_super_admin():
        # ── Super Admin: command-centre view ──
        total_members   = query_db("SELECT COUNT(*) as c FROM members", one=True)['c']
        active_members  = query_db("SELECT COUNT(*) as c FROM members WHERE status='active'", one=True)['c']
        new_this_month  = query_db("""SELECT COUNT(*) as c FROM members
            WHERE strftime('%Y-%m', created_at)=strftime('%Y-%m','now')""", one=True)['c']
        total_users     = query_db("SELECT COUNT(*) as c FROM users", one=True)['c']
        # Pending user approvals: users with no linked member profile & role=member signed up in last 30 days
        pending_users   = query_db("""SELECT u.id, u.first_name, u.last_name, u.email, u.role, u.created_at
            FROM users u WHERE u.role='member'
            ORDER BY u.created_at DESC LIMIT 10""")
        pending_count   = query_db("""SELECT COUNT(*) as c FROM users
            WHERE role NOT IN ('super_admin','admin') AND
            id NOT IN (SELECT DISTINCT user_id FROM members WHERE user_id IS NOT NULL)""", one=True)['c']
        # Recent activity: last 10 user or member events
        recent_activity = query_db("""
            SELECT 'New Member' as activity_type, first_name||' '||last_name as name,
                   created_at, '' as detail FROM members
            UNION ALL
            SELECT 'New User', first_name||' '||last_name, created_at, role FROM users
            ORDER BY created_at DESC LIMIT 12""")
        # Role breakdown
        role_breakdown  = query_db("SELECT role, COUNT(*) as count FROM users GROUP BY role ORDER BY count DESC")
        # Fellowship summary
        fellowship_summary = query_db("""SELECT hf.id, hf.name,
            COUNT(fm.id) as member_count
            FROM house_fellowships hf
            LEFT JOIN fellowship_members fm ON hf.id=fm.fellowship_id
            GROUP BY hf.id ORDER BY hf.name""")
        total_fellowships = query_db("SELECT COUNT(*) as c FROM house_fellowships", one=True)['c']

        return render_template('dashboard.html',
            view='super_admin',
            total_members=total_members, active_members=active_members,
            new_this_month=new_this_month, total_users=total_users,
            pending_users=pending_users, pending_count=pending_count,
            recent_activity=recent_activity, role_breakdown=role_breakdown,
            fellowship_summary=fellowship_summary, total_fellowships=total_fellowships,
            daily_verse=daily_verse, pinned_news=pinned_news,
            total_donations=0, upcoming_duties=[], recent_donations=[], member_breakdown=[])

    else:
        # ── Standard / member dashboard — scoped to THIS user only ──
        user = get_current_user()
        my_member = query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)
        if not my_member:
            my_member = query_db("SELECT * FROM members WHERE email=?", [user['email']], one=True)
            if my_member:
                execute_db("UPDATE members SET user_id=? WHERE id=?", [session['user_id'], my_member['id']])

        # My upcoming duties (only mine)
        my_duties = []
        my_donations = []
        my_total_given = 0
        this_year_given = 0
        my_fellowship = None
        pending_fellowship_req = None

        if my_member:
            my_duties = query_db("""SELECT dr.* FROM duty_roster dr
                WHERE dr.member_id=? AND dr.scheduled_date>=date('now')
                ORDER BY dr.scheduled_date ASC LIMIT 5""", [my_member['id']])
            my_donations = query_db("""SELECT d.*,fc.name as category_name,fc.color
                FROM donations d LEFT JOIN finance_categories fc ON d.category_id=fc.id
                WHERE d.member_id=? ORDER BY d.donation_date DESC LIMIT 5""", [my_member['id']])
            my_total_given = query_db(
                "SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE member_id=?",
                [my_member['id']], one=True)['t']
            this_year_given = query_db(
                "SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE member_id=? AND strftime('%Y',donation_date)=strftime('%Y','now')",
                [my_member['id']], one=True)['t']
            my_fellowship = query_db("""SELECT hf.*, fm.role as fm_role
                FROM house_fellowships hf JOIN fellowship_members fm ON hf.id=fm.fellowship_id
                WHERE fm.member_id=?""", [my_member['id']], one=True)
            pending_fellowship_req = None
            if not my_fellowship:
                pending_fellowship_req = query_db("""SELECT ftr.*, hf.name as to_name
                    FROM fellowship_transfer_requests ftr
                    JOIN house_fellowships hf ON ftr.to_fellowship_id=hf.id
                    WHERE ftr.member_id=? AND ftr.status='pending'
                    ORDER BY ftr.created_at DESC LIMIT 1""", [my_member['id']], one=True)

        # Is this member a choir member?
        is_choir = my_member and query_db(
            "SELECT id FROM choir_members WHERE member_id=? AND is_active=1",
            [my_member['id']], one=True) is not None if my_member else False

        # Parts this member is serving in (published orders of service only)
        from blueprints.service import upcoming_parts
        my_service_parts = upcoming_parts(my_member['id']) if my_member else []

        # Teams this member serves in
        from blueprints.departments import my_departments
        my_depts = my_departments(my_member['id']) if my_member else []

        # What's coming up (shown near the top of Home)
        upcoming_events = query_db(
            "SELECT * FROM events WHERE event_date>=? ORDER BY event_date, start_time LIMIT 3",
            [date.today().isoformat()])

        # First-login welcome flag
        # sqlite3.Row has no .get() -- calling it here crashed every member's
        # dashboard load (AttributeError). Use dict() so a missing/None value
        # falls back safely instead of raising.
        _current_user_row = get_current_user()
        show_welcome = not dict(_current_user_row).get('has_seen_welcome', 1) if _current_user_row else False
        if show_welcome:
            execute_db("UPDATE users SET has_seen_welcome=1 WHERE id=?", [session['user_id']])

        return render_template('dashboard.html',
            view='standard',
            show_welcome=show_welcome,
            my_member=my_member, my_duties=my_duties,
            my_donations=my_donations, my_total_given=my_total_given,
            this_year_given=this_year_given,
            pinned_news=pinned_news, daily_verse=daily_verse,
            my_fellowship=my_fellowship,
        pending_fellowship_req=pending_fellowship_req, is_choir=is_choir,
            my_service_parts=my_service_parts, upcoming_events=upcoming_events, my_departments=my_depts,
            total_donations=0, upcoming_duties=[], recent_donations=[], member_breakdown=[])


# ─────────── MEMBERS ───────────

@app.route('/members/json')
@login_required
def members_json():
    if not _can_list_members():
        return jsonify([]), 403
    members = query_db("SELECT id,first_name,last_name,voice_part FROM members WHERE status='active' ORDER BY last_name")
    return jsonify([dict(m) for m in members])

@app.route('/members')
@directory_view_required
def members():
    search = request.args.get('search','')
    status = request.args.get('status','active')
    q = "SELECT * FROM members WHERE 1=1"; params = []
    if search:
        q += " AND (first_name LIKE ? OR last_name LIKE ? OR email LIKE ?)"; params += [f'%{search}%']*3
    if status:
        q += " AND status=?"; params.append(status)
    q += " ORDER BY last_name,first_name"
    return render_template('members.html', members=query_db(q,params), search=search, status=status)

@app.route('/members/add', methods=['GET','POST'])
@directory_edit_required
def add_member():
    if request.method == 'POST':
        email = request.form.get('email','').strip()
        execute_db("""INSERT INTO members
            (first_name,last_name,email,phone,address,date_of_birth,join_date,voice_part,section,status,
             emergency_contact_name,emergency_contact_phone,notes,on_mailing_list) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            request.form.get('first_name'), request.form.get('last_name'), email,
            request.form.get('phone'), request.form.get('address'),
            request.form.get('date_of_birth'), request.form.get('join_date') or date.today().isoformat(),
            request.form.get('voice_part'), request.form.get('section'), request.form.get('status','active'),
            request.form.get('emergency_contact_name'), request.form.get('emergency_contact_phone'),
            request.form.get('notes'), 1 if email else 0))
        flash('Member added and automatically added to the mailing list! ✅','success')
        audit('MEMBER_ADDED', 'member', None, request.form.get('first_name','') + ' ' + request.form.get('last_name',''))
        return redirect(url_for('members'))
    return render_template('member_form.html', member=None)

@app.route('/members/<int:member_id>')
@directory_view_required
def member_detail(member_id):
    member = query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if not member:
        flash('Member not found.','danger'); return redirect(url_for('members'))
    duties     = query_db("SELECT * FROM duty_roster WHERE member_id=? ORDER BY scheduled_date DESC LIMIT 10", [member_id])
    donations  = query_db("""SELECT d.*,fc.name as category_name,fc.color FROM donations d
        LEFT JOIN finance_categories fc ON d.category_id=fc.id WHERE d.member_id=? ORDER BY d.donation_date DESC LIMIT 10""", [member_id])
    total_given = query_db("SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE member_id=?", [member_id], one=True)['t']
    return render_template('member_detail.html', member=member, duties=duties, donations=donations, total_given=total_given)

@app.route('/members/<int:member_id>/edit', methods=['GET','POST'])
@directory_edit_required
def edit_member(member_id):
    member = query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if not member:
        flash('Not found.','danger'); return redirect(url_for('members'))
    if request.method == 'POST':
        email = request.form.get('email','').strip()
        execute_db("""UPDATE members SET first_name=?,last_name=?,email=?,phone=?,address=?,date_of_birth=?,
            join_date=?,voice_part=?,section=?,status=?,emergency_contact_name=?,emergency_contact_phone=?,
            notes=?,on_mailing_list=? WHERE id=?""", (
            request.form.get('first_name'), request.form.get('last_name'), email,
            request.form.get('phone'), request.form.get('address'), request.form.get('date_of_birth'),
            request.form.get('join_date'), request.form.get('voice_part'), request.form.get('section'),
            request.form.get('status'), request.form.get('emergency_contact_name'),
            request.form.get('emergency_contact_phone'), request.form.get('notes'),
            1 if request.form.get('on_mailing_list') else 0, member_id))
        flash('Member updated!','success')
        return redirect(url_for('member_detail', member_id=member_id))
    return render_template('member_form.html', member=member)

@app.route('/members/<int:member_id>/delete', methods=['POST'])
@directory_edit_required
def delete_member(member_id):
    execute_db("DELETE FROM members WHERE id=?", [member_id])
    flash('Member removed.','info'); return redirect(url_for('members'))


# ─────────── ROSTER ───────────

@app.route('/roster')
@choir_view_required
def roster():
    upcoming = query_db("""SELECT dr.*,m.first_name,m.last_name,m.voice_part,m.section FROM duty_roster dr
        JOIN members m ON dr.member_id=m.id WHERE dr.scheduled_date>=date('now')
        ORDER BY dr.scheduled_date ASC,dr.duty_type ASC""")
    past = query_db("""SELECT dr.*,m.first_name,m.last_name,m.voice_part FROM duty_roster dr
        JOIN members m ON dr.member_id=m.id WHERE dr.scheduled_date<date('now')
        ORDER BY dr.scheduled_date DESC LIMIT 20""")
    members_list = query_db("SELECT id,first_name,last_name,voice_part FROM members WHERE status='active' ORDER BY last_name")
    grouped = {}
    for d in upcoming:
        grouped.setdefault(d['scheduled_date'], []).append(d)
    return render_template('roster.html', grouped=grouped, past=past, members_list=members_list)

@app.route('/roster/add', methods=['POST'])
@choir_required
def add_duty():
    execute_db("INSERT INTO duty_roster (member_id,duty_type,scheduled_date,service_type,notes) VALUES (?,?,?,?,?)", (
        request.form.get('member_id'), request.form.get('duty_type'),
        request.form.get('scheduled_date'), request.form.get('service_type'), request.form.get('notes')))
    flash('Duty assigned!','success'); return redirect(url_for('roster'))

@app.route('/roster/<int:duty_id>/delete', methods=['POST'])
@choir_required
def delete_duty(duty_id):
    execute_db("DELETE FROM duty_roster WHERE id=?", [duty_id])
    flash('Duty removed.','info'); return redirect(url_for('roster'))


# ─────────── NEWS & PRAYER ───────────

@app.route('/news')
@login_required
def news():
    posts = query_db("""SELECT np.*,u.first_name,u.last_name FROM news_posts np
        LEFT JOIN users u ON np.created_by=u.id WHERE np.is_published=1
        ORDER BY np.pinned DESC,np.created_at DESC""")
    daily_verse  = get_daily_verse()
    current_month = datetime.now().strftime('%Y-%m')
    scripture    = query_db("SELECT * FROM scripture_month WHERE month_year=?", [current_month], one=True)
    verses_pool  = query_db("SELECT * FROM prayer_verses ORDER BY created_at DESC") if session.get('role') == 'admin' else []
    return render_template('news.html', posts=posts, daily_verse=daily_verse,
                           scripture=scripture, verses_pool=verses_pool)

@app.route('/news/add', methods=['POST'])
@content_required
def add_news():
    execute_db("INSERT INTO news_posts (title,body,category,is_published,pinned,created_by) VALUES (?,?,?,?,?,?)", (
        request.form.get('title'), request.form.get('body'), request.form.get('category','announcement'),
        1 if request.form.get('is_published') else 0, 1 if request.form.get('pinned') else 0, session.get('user_id')))
    flash('Post published! ✅','success'); return redirect(url_for('news'))

@app.route('/news/<int:post_id>/delete', methods=['POST'])
@content_required
def delete_news(post_id):
    execute_db("DELETE FROM news_posts WHERE id=?", [post_id])
    flash('Post deleted.','info'); return redirect(url_for('news'))

@app.route('/news/verse/add', methods=['POST'])
@content_required
def add_verse():
    execute_db("INSERT INTO prayer_verses (reference,verse_text,is_active,added_by) VALUES (?,?,1,?)", (
        request.form.get('reference'), request.form.get('verse_text'), session.get('user_id')))
    flash('Verse added to prayer pool!','success'); return redirect(url_for('news'))

@app.route('/news/verse/<int:verse_id>/delete', methods=['POST'])
@content_required
def delete_verse(verse_id):
    execute_db("DELETE FROM prayer_verses WHERE id=?", [verse_id])
    flash('Verse removed.','info'); return redirect(url_for('news'))

@app.route('/news/scripture/set', methods=['POST'])
@content_required
def set_scripture():
    my = request.form.get('month_year') or datetime.now().strftime('%Y-%m')
    if query_db("SELECT id FROM scripture_month WHERE month_year=?", [my], one=True):
        execute_db("UPDATE scripture_month SET reference=?,scripture_text=?,theme=?,set_by=? WHERE month_year=?", (
            request.form.get('reference'), request.form.get('scripture_text'),
            request.form.get('theme'), session.get('user_id'), my))
    else:
        execute_db("INSERT INTO scripture_month (month_year,reference,scripture_text,theme,set_by) VALUES (?,?,?,?,?)", (
            my, request.form.get('reference'), request.form.get('scripture_text'),
            request.form.get('theme'), session.get('user_id')))
    flash('Scripture of the month updated!','success'); return redirect(url_for('news'))


# ─────────── MASS EMAIL ───────────

@app.route('/email', methods=['GET'])
@comms_required
def email_blast():
    settings      = query_db("SELECT * FROM email_settings LIMIT 1", one=True)
    blast_history = query_db("""SELECT eb.*,u.first_name,u.last_name FROM email_blasts eb
        LEFT JOIN users u ON eb.sent_by=u.id ORDER BY eb.sent_at DESC LIMIT 20""")
    mailing_list  = query_db("""SELECT * FROM members WHERE status='active' AND on_mailing_list=1
        AND email IS NOT NULL AND email!='' ORDER BY last_name""")
    all_with_email = query_db("SELECT COUNT(*) as c FROM members WHERE email IS NOT NULL AND email!=''", one=True)['c']
    return render_template('email_blast.html', settings=settings,
        blast_history=blast_history, mailing_list=mailing_list, all_with_email=all_with_email)

@app.route('/email/settings', methods=['POST'])
@super_admin_required
def save_email_settings():
    # The password box is never pre-filled, so a blank box means "keep the saved one".
    current = query_db("SELECT smtp_password FROM email_settings WHERE id=1", one=True)
    new_pw  = request.form.get('smtp_password') or (current['smtp_password'] if current else None)
    execute_db("""UPDATE email_settings SET smtp_host=?,smtp_port=?,smtp_user=?,smtp_password=?,
        sender_name=?,updated_at=CURRENT_TIMESTAMP WHERE id=1""", (
        request.form.get('smtp_host','smtp.gmail.com'), int(request.form.get('smtp_port',587)),
        request.form.get('smtp_user'), new_pw,
        request.form.get('sender_name','Champions Connect')))
    flash('Email settings saved! ✅','success'); return redirect(url_for('email_blast'))

@app.route('/email/send', methods=['POST'])
@comms_required
def send_blast():
    subject = request.form.get('subject','').strip()
    body    = request.form.get('body','').strip()
    target  = request.form.get('target','active')

    if not subject or not body:
        flash('Subject and message are required.','danger')
        return redirect(url_for('email_blast'))

    if target == 'all':
        recipients = query_db("SELECT * FROM members WHERE on_mailing_list=1 AND email IS NOT NULL AND email!=''")
    else:
        recipients = query_db("SELECT * FROM members WHERE status='active' AND on_mailing_list=1 AND email IS NOT NULL AND email!=''")

    if not recipients:
        flash('No recipients with email addresses found.','warning')
        return redirect(url_for('email_blast'))

    settings = query_db("SELECT * FROM email_settings LIMIT 1", one=True)

    if not email_is_configured(settings):
        execute_db("INSERT INTO email_blasts (subject,body,recipient_count,sent_by,status,error_msg) VALUES (?,?,?,?,?,?)", (
            subject, body, len(recipients), session.get('user_id'), 'simulated',
            'Email sending is not set up. Email logged but not sent.'))
        flash(f'⚠️ Email sending is not set up. Email logged for {len(recipients)} recipient(s). A super admin needs to finish Email Settings.','warning')
        return redirect(url_for('email_blast'))

    # Build branded HTML email
    html_body = body.replace('\n','<br>')
    full_html = f"""<html><body style="font-family:Georgia,serif;max-width:600px;margin:auto;color:#1a2744;">
    <div style="background:#1a2744;padding:28px;text-align:center;">
        <h1 style="color:#c9a84c;margin:0;font-size:26px;">Champions Connect</h1>
        <p style="color:rgba(255,255,255,.6);margin:4px 0 0;font-size:12px;letter-spacing:2px;">CHAMPIONS CHOIR · EDMONTON</p>
    </div>
    <div style="padding:36px 32px;background:#fff;border:1px solid #f0ece0;">
        <h2 style="color:#1a2744;margin-top:0;">{subject}</h2>
        <div style="line-height:1.8;color:#374151;font-size:15px;">{html_body}</div>
    </div>
    <div style="background:#f0ece0;padding:16px 32px;font-size:11px;color:#64748b;text-align:center;">
        &copy; {datetime.now().year} Champions Connect Edmonton &mdash; You received this as a member of our mailing list.
    </div></body></html>"""

    sent_count = 0; error_msg = None; status = 'sent'
    try:
        for r in recipients:
            try:
                deliver_email(settings, r['email'], subject, full_html, text_body=body)
                sent_count += 1
            except Exception as e:
                error_msg = str(e)
        flash(f'✅ Email sent to {sent_count} of {len(recipients)} recipients!','success')
    except Exception as e:
        status = 'failed'; error_msg = str(e)
        flash(f'❌ Email failed: {e}','danger')

    execute_db("INSERT INTO email_blasts (subject,body,recipient_count,sent_by,status,error_msg) VALUES (?,?,?,?,?,?)",
        (subject, body, sent_count, session.get('user_id'), status, error_msg))
    return redirect(url_for('email_blast'))

@app.route('/email/member/<int:member_id>/toggle', methods=['POST'])
@comms_required
def toggle_mailing_list(member_id):
    member = query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if member:
        new_val = 0 if member['on_mailing_list'] else 1
        execute_db("UPDATE members SET on_mailing_list=? WHERE id=?", [new_val, member_id])
        flash(f'{member["first_name"]} {"added to" if new_val else "removed from"} mailing list.','success')
    return redirect(safe_back(url_for('email_blast')))


# ─────────── FINANCE ───────────

@app.route('/finance')
@login_required
def finance():
    role = session.get('role','member')
    user_is_finance_admin = role in ('admin','finance','super_admin','finance_admin')

    if user_is_finance_admin:
        # Full view — all donations, all members
        total_donations_all  = query_db("SELECT COALESCE(SUM(amount),0) as t FROM donations", one=True)['t']
        total_expenses_all   = query_db("SELECT COALESCE(SUM(amount),0) as t FROM expenses", one=True)['t']
        this_month_donations = query_db("SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE strftime('%Y-%m',donation_date)=strftime('%Y-%m','now')", one=True)['t']
        this_month_expenses  = query_db("SELECT COALESCE(SUM(amount),0) as t FROM expenses WHERE strftime('%Y-%m',expense_date)=strftime('%Y-%m','now')", one=True)['t']
        donations   = query_db("""SELECT d.*,m.first_name,m.last_name,fc.name as category_name,fc.color
            FROM donations d LEFT JOIN members m ON d.member_id=m.id
            LEFT JOIN finance_categories fc ON d.category_id=fc.id ORDER BY d.donation_date DESC LIMIT 30""")
        by_category = query_db("""SELECT fc.name,fc.color,COALESCE(SUM(d.amount),0) as total,COUNT(d.id) as count
            FROM finance_categories fc LEFT JOIN donations d ON d.category_id=fc.id GROUP BY fc.id ORDER BY total DESC""")
        monthly     = query_db("SELECT strftime('%Y-%m',donation_date) as month,SUM(amount) as total FROM donations GROUP BY month ORDER BY month DESC LIMIT 6")
        members_list = query_db("SELECT id,first_name,last_name FROM members WHERE status='active' ORDER BY last_name")
        from blueprints.categories import categories_for, all_categories
        categories   = categories_for('giving')          # offered when recording a gift
        return render_template('finance.html',
            fin_admin=True,
            total_donations_all=total_donations_all, total_expenses_all=total_expenses_all,
            this_month_donations=this_month_donations, this_month_expenses=this_month_expenses,
            net_balance=total_donations_all-total_expenses_all,
            donations=donations, by_category=by_category, monthly=monthly,
            members_list=members_list, categories=categories,
            expense_categories=categories_for('expense'), edit_categories=all_categories())
    else:
        # Member view — own donations only
        user  = get_current_user()
        member = None
        if user:
            member = query_db("SELECT * FROM members WHERE email=?", [user['email']], one=True)
            if not member:
                member = query_db("SELECT * FROM members WHERE user_id=?", [user['id']], one=True)
        if member:
            my_donations = query_db("""SELECT d.*,fc.name as category_name,fc.color
                FROM donations d LEFT JOIN finance_categories fc ON d.category_id=fc.id
                WHERE d.member_id=? ORDER BY d.donation_date DESC""", [member['id']])
            my_total = query_db("SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE member_id=?",
                [member['id']], one=True)['t']
            this_year_total = query_db("""SELECT COALESCE(SUM(amount),0) as t FROM donations
                WHERE member_id=? AND strftime('%Y',donation_date)=strftime('%Y','now')""",
                [member['id']], one=True)['t']
        else:
            my_donations = []; my_total = 0; this_year_total = 0
        return render_template('finance.html',
            fin_admin=False, member=member,
            my_donations=my_donations, my_total=my_total,
            this_year_total=this_year_total)

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS  = 5000
DONATION_METHODS = ('cash', 'e-transfer', 'cheque', 'card', 'online', 'import', 'stripe')  # form offers the first five
EXPENSE_METHODS  = ('cash', 'e-transfer', 'cheque', 'card', 'online')
DONATION_FIELDS  = ('member_id', 'donor_name', 'amount', 'category_id', 'donation_date',
                    'payment_method', 'reference_number', 'notes')


def _optional_id(raw, table, label):
    """'' -> (None, None); a number that exists in `table` -> (id, None); else (None, message)."""
    raw = (raw or '').strip()
    if not raw:
        return None, None
    try:
        value = int(raw)
    except ValueError:
        return None, f'Please choose a {label} from the list.'
    if not query_db(f"SELECT id FROM {table} WHERE id=?", [value], one=True):   # table name is internal, never user input
        return None, f'That {label} could not be found.'
    return value, None


def _reason_required():
    reason, err = clean_text(request.form.get('reason'), 'The reason', 200)
    if not err and not reason:
        err = 'Please give a short reason. It is kept in the audit log.'
    return reason, err


def _donation_form(editing=False, keep_category=None):
    """Check the donation form. Returns (clean_values, None) or (None, message)."""
    amount, err = parse_amount(request.form.get('amount'))
    if err: return None, err
    when, err = parse_iso_date(request.form.get('donation_date'), allow_blank_today=not editing)
    if err: return None, err
    member_id, err = _optional_id(request.form.get('member_id'), 'members', 'member')
    if err: return None, err
    category_id, err = _optional_id(request.form.get('category_id'), 'finance_categories', 'category')
    if err: return None, err
    if category_id and category_id != keep_category:
        from blueprints.categories import category_open_for
        if not category_open_for(category_id, 'giving'):
            return None, 'That category is not available for gifts. Please choose another one.'
    method = request.form.get('payment_method', 'cash')
    if method not in DONATION_METHODS:
        return None, 'Please choose a payment method from the list.'
    donor_name, err = clean_text(request.form.get('donor_name'), 'The donor name', 120)
    if err: return None, err
    reference, err = clean_text(request.form.get('reference_number'), 'The reference number', 100)
    if err: return None, err
    notes, err = clean_text(request.form.get('notes'), 'Notes', 500)
    if err: return None, err
    return {'member_id': member_id, 'donor_name': donor_name, 'amount': amount, 'category_id': category_id,
            'donation_date': when, 'payment_method': method, 'reference_number': reference, 'notes': notes}, None


def _donation_label(d):
    if d.get('member_id'):
        m_ = query_db("SELECT first_name,last_name FROM members WHERE id=?", [d['member_id']], one=True)
        if m_:
            return f"{m_['first_name']} {m_['last_name']}"
    return d.get('donor_name') or 'Anonymous donor'


def _donation_summary(d):
    ref = f", ref {d['reference_number']}" if d.get('reference_number') else ''
    return f"${float(d['amount']):.2f} on {d['donation_date']} from {_donation_label(d)} ({d['payment_method']}{ref})"


@app.route('/finance/donate', methods=['POST'])
@finance_required
def add_donation():
    v, err = _donation_form()
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    new_id = execute_db_get_id(
        """INSERT INTO donations (member_id,donor_name,amount,category_id,donation_date,payment_method,reference_number,notes,recorded_by)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (v['member_id'], v['donor_name'], v['amount'], v['category_id'], v['donation_date'],
         v['payment_method'], v['reference_number'], v['notes'], session.get('user_id')))
    audit('DONATION_ADDED', 'donation', new_id, _donation_label(v), _donation_summary(v))
    flash('Donation recorded!', 'success')
    from blueprints.receipts import warn_if_receipted
    warn_if_receipted(v['member_id'], v['donation_date'], 'added')
    return redirect(url_for('finance'))

@app.route('/finance/donation/<int:donation_id>/edit', methods=['POST'])
@finance_required
def edit_donation(donation_id):
    old = query_db("SELECT * FROM donations WHERE id=?", [donation_id], one=True)
    if not old:
        flash('That donation could not be found.', 'danger')
        return redirect(url_for('finance'))
    reason, err = _reason_required()
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    v, err = _donation_form(editing=True, keep_category=old['category_id'])
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    execute_db("""UPDATE donations SET member_id=?,donor_name=?,amount=?,category_id=?,
        donation_date=?,payment_method=?,reference_number=?,notes=? WHERE id=?""",
        (v['member_id'], v['donor_name'], v['amount'], v['category_id'], v['donation_date'],
         v['payment_method'], v['reference_number'], v['notes'], donation_id))
    audit('DONATION_EDITED', 'donation', donation_id, _donation_label(v),
          f"Reason: {reason}. Changed: {change_summary(dict(old), v, DONATION_FIELDS)}")
    flash('Donation updated. The change and your reason were saved in the audit log.', 'success')
    from blueprints.receipts import warn_if_receipted
    warn_if_receipted(old['member_id'], old['donation_date'], 'edited')
    if (v['member_id'], str(v['donation_date'])[:4]) != (old['member_id'], str(old['donation_date'])[:4]):
        warn_if_receipted(v['member_id'], v['donation_date'], 'edited')
    return redirect(url_for('finance'))

@app.route('/finance/donation/<int:donation_id>/delete', methods=['POST'])
@finance_required
def delete_donation(donation_id):
    old = query_db("SELECT * FROM donations WHERE id=?", [donation_id], one=True)
    if not old:
        flash('That donation could not be found.', 'danger')
        return redirect(url_for('finance'))
    reason, err = _reason_required()
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    old = dict(old)
    # Written BEFORE the delete, with the full record, so a deleted gift can always be reconstructed.
    audit('DONATION_DELETED', 'donation', donation_id, _donation_label(old),
          f"Reason: {reason}. Record deleted: {_donation_summary(old)}; category_id={old.get('category_id')}; notes={old.get('notes') or '(none)'}")
    execute_db("DELETE FROM donations WHERE id=?", [donation_id])
    flash('Donation deleted. The record and your reason were saved in the audit log.', 'info')
    from blueprints.receipts import warn_if_receipted
    warn_if_receipted(old.get('member_id'), old.get('donation_date'), 'deleted')
    return redirect(url_for('finance'))

@app.route('/finance/expense', methods=['POST'])
@finance_required
def add_expense():
    desc, err = clean_text(request.form.get('description'), 'The description', 200)
    if not err and not desc:
        err = 'Please describe the expense.'
    amount = when = category_id = receipt_no = notes = None
    if not err:
        amount, err = parse_amount(request.form.get('amount'))
    if not err:
        when, err = parse_iso_date(request.form.get('expense_date'), allow_blank_today=True)
    if not err:
        category_id, err = _optional_id(request.form.get('category_id'), 'finance_categories', 'category')
    if not err and category_id:
        from blueprints.categories import category_open_for
        if not category_open_for(category_id, 'expense'):
            err = 'That category is not available for expenses. Please choose another one.'
    method = request.form.get('payment_method', 'cash')
    if not err and method not in EXPENSE_METHODS:
        err = 'Please choose a payment method from the list.'
    if not err:
        receipt_no, err = clean_text(request.form.get('receipt_number'), 'The receipt number', 100)
    if not err:
        notes, err = clean_text(request.form.get('notes'), 'Notes', 500)
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    new_id = execute_db_get_id(
        """INSERT INTO expenses (category_id,description,amount,expense_date,payment_method,receipt_number,notes,approved_by)
           VALUES (?,?,?,?,?,?,?,?)""",
        (category_id, desc, amount, when, method, receipt_no, notes, session.get('user_id')))
    audit('EXPENSE_ADDED', 'expense', new_id, desc, f"${amount:.2f} on {when} ({method})")
    flash('Expense recorded.', 'success')
    return redirect(url_for('finance'))

@app.route('/finance/expense/<int:expense_id>/delete', methods=['POST'])
@finance_required
def delete_expense(expense_id):
    old = query_db("SELECT * FROM expenses WHERE id=?", [expense_id], one=True)
    if not old:
        flash('That expense could not be found.', 'danger')
        return redirect(url_for('finance'))
    reason, err = _reason_required()
    if err:
        flash(err, 'danger')
        return redirect(url_for('finance'))
    old = dict(old)
    audit('EXPENSE_DELETED', 'expense', expense_id, old.get('description'),
          f"Reason: {reason}. Record deleted: ${float(old['amount']):.2f} on {old['expense_date']} ({old.get('payment_method')}); notes={old.get('notes') or '(none)'}")
    execute_db("DELETE FROM expenses WHERE id=?", [expense_id])
    flash('Expense deleted. The record and your reason were saved in the audit log.', 'info')
    return redirect(url_for('finance'))

@app.route('/finance/import', methods=['GET','POST'])
@finance_required
def finance_import():
    """Import donations from a CSV (generic format, or a QuickBooks export).

    Built so a bad file cannot quietly damage anyone's tax receipt:
      * a gift is credited to a member only on an EXACT email match, or an exact full-name
        match that is unique -- otherwise it is saved under the donor name for you to assign
      * negative amounts (refunds) are NOT turned into donations; they are listed for review
      * rows with an unreadable date or amount are listed, not saved
      * a row already imported earlier is skipped, so uploading the same file twice is safe
      * the whole import is written to the audit log
    """
    import csv, io
    from collections import Counter
    results = None
    if request.method == 'POST':
        file = request.files.get('csv_file')
        import_type = request.form.get('import_type', 'generic')
        if not file or not (file.filename or '').lower().endswith('.csv'):
            flash('Please upload a CSV file.', 'danger')
            return redirect(url_for('finance_import'))
        raw = file.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            flash('That file is too large (the limit is 2 MB).', 'danger')
            return redirect(url_for('finance_import'))
        try:
            content = raw.decode('utf-8-sig')      # utf-8-sig strips the BOM QuickBooks adds
        except UnicodeDecodeError:
            flash('Could not read that file. Please save it as CSV (UTF-8) and try again.', 'danger')
            return redirect(url_for('finance_import'))
        rows = list(csv.DictReader(io.StringIO(content)))
        if len(rows) > MAX_IMPORT_ROWS:
            flash(f'That file has too many rows (the limit is {MAX_IMPORT_ROWS}). Please split it.', 'danger')
            return redirect(url_for('finance_import'))

        categories = {c['name'].lower(): c['id'] for c in query_db("SELECT * FROM finance_categories WHERE is_active=1 AND kind IN ('giving','both')")}
        by_email, by_name = {}, {}
        for mem in query_db("SELECT id, first_name, last_name, email FROM members"):
            if mem['email']:
                by_email[mem['email'].strip().lower()] = mem['id']
            by_name.setdefault(f"{mem['first_name']} {mem['last_name']}".strip().lower(), []).append(mem['id'])
        # what is already in the database from earlier imports (to spot a file uploaded twice)
        already = Counter(
            (r['donation_date'], round(float(r['amount']), 2), (r['donor_name'] or '').strip().lower(), (r['notes'] or '').strip().lower())
            for r in query_db("SELECT donation_date, amount, donor_name, notes FROM donations WHERE payment_method='import'"))

        imported = skipped = duplicates = unmatched = 0
        errors = []
        for i, row in enumerate(rows):
            line = i + 2
            try:
                row = {(k or '').strip(): (v or '').strip() for k, v in row.items()}
                if import_type == 'quickbooks':
                    amount_str = row.get('Amount', '')
                    don_date   = row.get('Date', '') or row.get('Txn Date', '')
                    donor_name = row.get('Name', '') or row.get('Customer', '')
                    memo       = row.get('Memo', '') or row.get('Description', '')
                    cat_name   = row.get('Account', '') or row.get('Class', '')
                    email      = row.get('Email', '')
                else:
                    amount_str = row.get('amount', '')
                    don_date   = row.get('date', '') or row.get('donation_date', '')
                    donor_name = row.get('donor_name', '') or row.get('name', '')
                    memo       = row.get('notes', '') or row.get('memo', '')
                    cat_name   = row.get('category', '')
                    email      = row.get('email', '') or row.get('donor_email', '')

                if not amount_str and not don_date:
                    skipped += 1; continue                                     # empty line
                if amount_str.replace('$', '').replace(',', '').strip().startswith('-'):
                    errors.append(f"Row {line}: negative amount ({amount_str}) looks like a refund -- not imported. Handle it by hand.")
                    skipped += 1; continue
                amount, err = parse_amount(amount_str)
                if err:
                    errors.append(f"Row {line}: {err} (amount was '{amount_str}') -- not imported.")
                    skipped += 1; continue
                parsed_date = None
                for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    try:
                        parsed_date = datetime.strptime(don_date, fmt).strftime('%Y-%m-%d')
                        break
                    except ValueError:
                        pass
                if not parsed_date:
                    errors.append(f"Row {line}: could not read the date '{don_date}' -- not imported.")
                    skipped += 1; continue
                if len(donor_name) > 120 or len(memo) > 500:
                    errors.append(f"Row {line}: donor name or notes too long -- not imported.")
                    skipped += 1; continue

                cat_id = None
                for k, v in categories.items():
                    if cat_name and k in cat_name.lower():
                        cat_id = v; break

                member_id = by_email.get(email.lower()) if email else None
                if member_id is None and donor_name:
                    candidates = by_name.get(donor_name.strip().lower(), [])
                    if len(candidates) == 1:
                        member_id = candidates[0]
                if member_id is None:
                    unmatched += 1

                key = (parsed_date, round(amount, 2), donor_name.strip().lower(), memo.strip().lower())
                if already[key] > 0:
                    already[key] -= 1
                    duplicates += 1; continue

                execute_db("""INSERT INTO donations (member_id,donor_name,amount,category_id,donation_date,payment_method,notes,recorded_by)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (member_id, donor_name or None, amount, cat_id, parsed_date, 'import', memo or None, session.get('user_id')))
                imported += 1
            except Exception as e:
                errors.append(f"Row {line}: {e}")
                skipped += 1

        audit('DONATIONS_IMPORTED', 'donation', None, file.filename,
              f"{imported} imported, {duplicates} already imported (skipped), {skipped} not imported, {unmatched} saved without a member")
        results = {'imported': imported, 'skipped': skipped + duplicates, 'duplicates': duplicates,
                   'unmatched': unmatched, 'errors': errors[:25], 'total': len(rows)}
        if imported:
            flash(f"✅ Imported {imported} donations. {unmatched} were saved without a member and need to be assigned on the Finance page.", 'success')
        elif duplicates and not skipped:
            flash('Nothing new to import: every row in that file was already imported.', 'info')
    return render_template('finance_import.html', results=results)


# ─────────── EVENTS ───────────

@app.route('/events')
@login_required
def events():
    upcoming = query_db("SELECT * FROM events WHERE event_date>=date('now') ORDER BY event_date ASC")
    past     = query_db("SELECT * FROM events WHERE event_date<date('now') ORDER BY event_date DESC LIMIT 10")
    return render_template('events.html', upcoming=upcoming, past=past)

@app.route('/events/add', methods=['POST'])
@events_required
def add_event():
    import uuid
    from datetime import datetime as _dt
    title = (request.form.get('title') or '').strip()
    event_date = (request.form.get('event_date') or '').strip()
    try:
        _dt.strptime(event_date, '%Y-%m-%d')
    except ValueError:
        event_date = ''
    if not title or not event_date:
        flash('Please give the event a title and a valid date.', 'danger')
        return redirect(url_for('events'))
    flyer_filename, flyer_data = None, None
    file = request.files.get('flyer')
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower().lstrip('.')
        if ext not in FLYER_TYPES:
            flash('Invalid file type. Allowed: JPG, PNG, GIF, WEBP, PDF', 'danger')
            return redirect(url_for('events'))
        flyer_data = file.read(FLYER_MAX_BYTES + 1)
        if not flyer_data:
            flash('That flyer file is empty.', 'danger')
            return redirect(url_for('events'))
        if len(flyer_data) > FLYER_MAX_BYTES:
            flash(f'That flyer is too large. The limit is {FLYER_MAX_BYTES // (1024 * 1024)} MB.', 'danger')
            return redirect(url_for('events'))
        if not _flyer_ok(ext, flyer_data):
            flash(f"That file doesn't look like a real .{ext} file, so it wasn't uploaded.", 'danger')
            return redirect(url_for('events'))
        flyer_filename = f"event_{uuid.uuid4().hex[:12]}.{ext}"
    event_id = execute_db_get_id(
        "INSERT INTO events (title,event_date,start_time,end_time,location,description,event_type,flyer_filename,show_countdown,created_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [title, event_date, request.form.get('start_time'), request.form.get('end_time'), request.form.get('location'),
         request.form.get('description'), request.form.get('event_type'), flyer_filename,
         1 if request.form.get('show_countdown') else 0, session.get('user_id')])
    if flyer_data:
        ext = flyer_filename.rsplit('.', 1)[1]
        execute_db("INSERT INTO event_flyers (event_id, content_type, size_bytes, data, uploaded_on) VALUES (?,?,?,?,?)",
                   [event_id, FLYER_TYPES[ext], len(flyer_data), _binary(flyer_data), date.today().isoformat()])
    audit('EVENT_ADDED', 'event', event_id, title, 'with flyer' if flyer_data else None)
    flash('Event created!' + (' Flyer uploaded ✅' if flyer_data else ''), 'success')
    return redirect(url_for('events'))

@app.route('/events/<int:event_id>/delete', methods=['POST'])
@events_required
def delete_event(event_id):
    ev = query_db("SELECT title FROM events WHERE id=?", [event_id], one=True)
    execute_db("DELETE FROM event_flyers WHERE event_id=?", [event_id])
    execute_db("DELETE FROM events WHERE id=?", [event_id])
    if ev:
        audit('EVENT_DELETED', 'event', event_id, ev['title'])
    flash('Event deleted.','info'); return redirect(url_for('events'))

@app.route('/events/<int:event_id>/countdown', methods=['POST'])
@events_required
def toggle_event_countdown(event_id):
    """Feature (or stop featuring) an event in the 'Next up' countdown on Home, Contact and Events."""
    ev = query_db("SELECT title, show_countdown FROM events WHERE id=?", [event_id], one=True)
    if ev:
        now = 0 if ev['show_countdown'] else 1
        execute_db("UPDATE events SET show_countdown=? WHERE id=?", [now, event_id])
        audit('EVENT_COUNTDOWN', 'event', event_id, ev['title'], 'featured' if now else 'not featured')
        flash(f"“{ev['title']}” {'now has a countdown on Home.' if now else 'no longer has a countdown.'}", 'success')
    return redirect(url_for('events'))


@app.route('/events/<int:event_id>/flyer')
def event_flyer(event_id):
    """The event's flyer. Public on purpose: flyers are promotional material that members share with friends."""
    from flask import abort, Response
    row = query_db("SELECT content_type, data FROM event_flyers WHERE event_id=?", [event_id], one=True)
    if not row:
        abort(404)
    data = bytes(row['data'])
    resp = Response(data, mimetype=row['content_type'])
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    resp.set_etag(hashlib.md5(data).hexdigest())
    return resp.make_conditional(request)


@app.route('/events/<int:event_id>')
@login_required
def event_detail(event_id):
    ev = query_db("SELECT * FROM events WHERE id=?", [event_id], one=True)
    if not ev:
        flash('Event not found.','danger'); return redirect(url_for('events'))
    return render_template('event_detail.html', ev=ev)



# ─────────── ATTENDANCE ───────────

@app.route('/attendance')
@choir_required
def attendance():
    # Service attendance summary — group by date
    services = query_db("""
        SELECT service_date, service_type,
               COUNT(*) as total,
               SUM(CASE WHEN status='present' THEN 1 ELSE 0 END) as present,
               SUM(CASE WHEN status='absent' THEN 1 ELSE 0 END) as absent,
               SUM(CASE WHEN status='excused' THEN 1 ELSE 0 END) as excused
        FROM service_attendance
        GROUP BY service_date, service_type ORDER BY service_date DESC LIMIT 20
    """)
    rehearsals = query_db("""
        SELECT r.*,
               COUNT(ra.id) as recorded,
               SUM(CASE WHEN ra.status='present' THEN 1 ELSE 0 END) as present
        FROM rehearsals r
        LEFT JOIN rehearsal_attendance ra ON ra.rehearsal_id=r.id
        GROUP BY r.id ORDER BY r.rehearsal_date DESC
    """)
    active_members = query_db("SELECT * FROM members WHERE status='active' ORDER BY last_name")
    # Member attendance rates (last 3 months)
    member_rates = query_db("""
        SELECT m.id, m.first_name, m.last_name, m.voice_part,
               COUNT(sa.id) as total_services,
               SUM(CASE WHEN sa.status='present' THEN 1 ELSE 0 END) as attended
        FROM members m
        LEFT JOIN service_attendance sa ON sa.member_id=m.id
        WHERE m.status='active'
        GROUP BY m.id ORDER BY m.last_name
    """)
    return render_template('attendance.html',
        services=services, rehearsals=rehearsals,
        active_members=active_members, member_rates=member_rates)

@app.route('/attendance/service/record', methods=['POST'])
@choir_required
def record_service_attendance():
    service_date = request.form.get('service_date')
    service_type = request.form.get('service_type', 'Sunday Service')
    member_ids   = request.form.getlist('member_ids')
    statuses     = request.form.getlist('statuses')
    for mid, stat in zip(member_ids, statuses):
        execute_db("""INSERT INTO service_attendance (service_date,service_type,member_id,status,recorded_by)
            VALUES (?,?,?,?,?)
            ON CONFLICT(service_date,member_id) DO UPDATE SET status=excluded.status""",
            (service_date, service_type, mid, stat, session.get('user_id')))
    flash(f'Attendance recorded for {len(member_ids)} members!', 'success')
    return redirect(url_for('attendance'))

@app.route('/attendance/service/quick', methods=['POST'])
@choir_required
def quick_service_attendance():
    """Quick mark — check present members from a checkbox list"""
    service_date  = request.form.get('service_date')
    service_type  = request.form.get('service_type', 'Sunday Service')
    present_ids   = set(request.form.getlist('present'))
    all_members   = query_db("SELECT id FROM members WHERE status='active'")
    for m in all_members:
        stat = 'present' if str(m['id']) in present_ids else 'absent'
        execute_db("""INSERT INTO service_attendance (service_date,service_type,member_id,status,recorded_by)
            VALUES (?,?,?,?,?)
            ON CONFLICT(service_date,member_id) DO UPDATE SET status=excluded.status""",
            (service_date, service_type, m['id'], stat, session.get('user_id')))
    flash(f'Service attendance saved!', 'success')
    return redirect(url_for('attendance'))

@app.route('/attendance/rehearsal/add', methods=['POST'])
@choir_required
def add_rehearsal():
    execute_db("""INSERT INTO rehearsals (title,rehearsal_date,start_time,end_time,location,notes,created_by)
        VALUES (?,?,?,?,?,?,?)""", (
        request.form.get('title','Weekly Choir Practice'),
        request.form.get('rehearsal_date'),
        request.form.get('start_time'),
        request.form.get('end_time'),
        request.form.get('location','Main Hall'),
        request.form.get('notes'),
        session.get('user_id')))
    flash('Rehearsal scheduled!', 'success')
    return redirect(url_for('attendance'))

@app.route('/attendance/rehearsal/<int:rehearsal_id>/mark', methods=['POST'])
@choir_required
def mark_rehearsal_attendance(rehearsal_id):
    present_ids = set(request.form.getlist('present'))
    all_members = query_db("SELECT id FROM members WHERE status='active'")
    for m in all_members:
        stat = 'present' if str(m['id']) in present_ids else 'absent'
        execute_db("""INSERT INTO rehearsal_attendance (rehearsal_id,member_id,status)
            VALUES (?,?,?)
            ON CONFLICT(rehearsal_id,member_id) DO UPDATE SET status=excluded.status""",
            (rehearsal_id, m['id'], stat))
    flash('Rehearsal attendance saved!', 'success')
    return redirect(url_for('attendance'))

@app.route('/attendance/rehearsal/<int:rehearsal_id>/delete', methods=['POST'])
@choir_required
def delete_rehearsal(rehearsal_id):
    execute_db("DELETE FROM rehearsals WHERE id=?", [rehearsal_id])
    flash('Rehearsal deleted.', 'info')
    return redirect(url_for('attendance'))


# ─────────── MEMBER PORTAL ───────────

@app.route('/portal')
@login_required
def member_portal():
    """Personal portal — member sees their own profile, duties, donations, attendance, fellowship"""
    user = get_current_user()
    # Find member record linked to this user, or by email match
    member = query_db("SELECT * FROM members WHERE user_id=?", [user['id']], one=True)
    if not member:
        member = query_db("SELECT * FROM members WHERE email=?", [user['email']], one=True)
        # Auto-link if found by email
        if member:
            execute_db("UPDATE members SET user_id=? WHERE id=?", [user['id'], member['id']])
    if member:
        duties = query_db("""SELECT * FROM duty_roster WHERE member_id=?
            ORDER BY scheduled_date DESC LIMIT 10""", [member['id']])
        upcoming_duties = query_db("""SELECT * FROM duty_roster WHERE member_id=? AND scheduled_date>=date('now')
            ORDER BY scheduled_date ASC""", [member['id']])
        donations = query_db("""SELECT d.*,fc.name as category_name,fc.color FROM donations d
            LEFT JOIN finance_categories fc ON d.category_id=fc.id
            WHERE d.member_id=? ORDER BY d.donation_date DESC LIMIT 12""", [member['id']])
        total_given = query_db("SELECT COALESCE(SUM(amount),0) as t FROM donations WHERE member_id=?",
            [member['id']], one=True)['t']
        attendance_rate = query_db("""
            SELECT COUNT(*) as total_services,
                   SUM(CASE WHEN status='present' THEN 1 ELSE 0 END) as present
            FROM service_attendance WHERE member_id=?""", [member['id']], one=True)
        # Fellowship info
        my_fellowship = query_db("""SELECT hf.*, fm.role as fm_role
            FROM house_fellowships hf
            JOIN fellowship_members fm ON hf.id=fm.fellowship_id
            WHERE fm.member_id=?""", [member['id']], one=True)
        fellowship_announcements = []
        fellowship_events = []
        fellowship_prayer = []
        if my_fellowship:
            fellowship_announcements = query_db("""SELECT fa.*, u.first_name||' '||u.last_name as author
                FROM fellowship_announcements fa LEFT JOIN users u ON fa.created_by=u.id
                WHERE fa.fellowship_id=? ORDER BY fa.created_at DESC LIMIT 3""", [my_fellowship['id']])
            fellowship_events = query_db("""SELECT * FROM fellowship_events
                WHERE fellowship_id=? AND event_date>=date('now')
                ORDER BY event_date ASC LIMIT 3""", [my_fellowship['id']])
            fellowship_prayer = query_db("""SELECT * FROM fellowship_prayer_requests
                WHERE fellowship_id=? AND is_answered=0 AND is_private=0
                ORDER BY created_at DESC LIMIT 5""", [my_fellowship['id']])
    else:
        duties = upcoming_duties = donations = []
        total_given = 0
        attendance_rate = None
        my_fellowship = None
        fellowship_announcements = fellowship_events = fellowship_prayer = []

    # Pending transfer request
    pending_transfer = None
    if member:
        pending_transfer = query_db("""SELECT ftr.*, hf.name as to_name
            FROM fellowship_transfer_requests ftr
            JOIN house_fellowships hf ON ftr.to_fellowship_id=hf.id
            WHERE ftr.member_id=? AND ftr.status='pending'
            ORDER BY ftr.created_at DESC LIMIT 1""", [member['id']], one=True)
    all_fellowships = query_db("SELECT id, name FROM house_fellowships WHERE is_active=1 ORDER BY name")

    daily_verse = get_daily_verse()
    return render_template('portal.html', member=member, duties=duties,
        upcoming_duties=upcoming_duties, donations=donations,
        total_given=total_given, attendance_rate=attendance_rate,
        daily_verse=daily_verse, user=user,
        my_fellowship=my_fellowship,
        fellowship_announcements=fellowship_announcements,
        fellowship_events=fellowship_events,
        fellowship_prayer=fellowship_prayer,
        pending_transfer=pending_transfer,
        all_fellowships=all_fellowships)


@app.route('/portal/delete-account', methods=['POST'])
@login_required
def delete_my_account():
    """Self-service account deletion, required by app store policies. We
    deliberately don't hard-delete the users/members rows: donation records
    reference member_id and churches are required to keep those for CRA tax
    receipt purposes even after someone leaves. Instead this disables login
    (random unusable password hash + account_status='deleted') and clears
    optional personal-contact fields, while giving/attendance history stays
    intact and attributed. An admin can still see the member record if
    historical donations need to be reconciled, but the person can never log
    in again and their phone/reason-for-joining are wiped."""
    user = get_current_user()
    if not user or not verify_password(user['password_hash'], request.form.get('password', '')):
        flash('Incorrect password — account not deleted.', 'danger')
        return redirect(url_for('member_portal'))

    execute_db("""UPDATE users SET
        account_status='deleted',
        password_hash=?,
        phone=NULL,
        reason_for_joining=NULL
        WHERE id=?""", [hash_password(secrets.token_hex(32)), user['id']])
    audit('ACCOUNT_DELETED', 'user', user['id'], f"{user['first_name']} {user['last_name']}",
          'Self-service deletion from Member Portal')
    session.clear()
    flash('Your account has been deleted. Giving records are retained for tax purposes as explained.', 'info')
    return redirect(url_for('login'))


# ─────────── PASSWORD MANAGEMENT ───────────

@app.route('/profile/change-password', methods=['GET','POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current = request.form.get('current_password','')
        new_pw  = request.form.get('new_password','')
        confirm = request.form.get('confirm_password','')
        user    = get_current_user()
        if not verify_password(user['password_hash'], current):
            flash('Current password is incorrect.', 'danger')
            return render_template('change_password.html')
        problem = validate_new_password(new_pw, user['email'])
        if problem:
            flash(problem, 'danger')
            return render_template('change_password.html')
        if new_pw != confirm:
            flash('New passwords do not match.', 'danger')
            return render_template('change_password.html')
        set_password(session['user_id'], new_pw, keep_session=True)
        flash('Password changed successfully! ✅', 'success')
        return redirect(url_for('member_portal'))
    return render_template('change_password.html')

@app.route('/admin/reset-password/<int:user_id>', methods=['POST'])
@super_admin_required
def admin_reset_password(user_id):
    new_pw = request.form.get('new_password','')
    target = query_db("SELECT email FROM users WHERE id=?", [user_id], one=True)
    problem = validate_new_password(new_pw, target['email'] if target else None)
    if problem:
        flash(problem, 'danger')
        return redirect(url_for('members'))
    set_password(user_id, new_pw, keep_session=(user_id == session.get('user_id')))
    audit('PASSWORD_RESET_BY_ADMIN', 'user', user_id, None, 'Set by a super admin')
    flash('Password reset successfully!', 'success')
    return redirect(url_for('members'))


# ─────────── FORGOT / RESET PASSWORD (email link) ───────────
# Flow: /forgot-password (enter email) -> emailed one-time link ->
# /reset-password/<token> (choose new password). Only a SHA-256 hash of the
# token is stored, links expire after 1 hour, are single-use, and the
# request page never reveals whether an email has an account.

RESET_TOKEN_TTL_MIN   = 60   # link lifetime
RESET_COOLDOWN_SEC    = 60   # min gap between emails for one account
RESET_MAX_PER_HOUR    = 3    # max reset emails per account per hour


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_dt(value):
    """SQLite hands back TIMESTAMP columns as strings, Postgres as datetimes."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return datetime.fromisoformat(str(value).replace('Z', ''))


def _hash_reset_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _reset_base_url():
    """Base URL for links in reset emails. Never built from the request's
    Host header in production (a forged Host could point the link at an
    attacker's site). Set APP_BASE_URL in the environment to change it, e.g.
    when a custom domain is added."""
    host = request.host.split(':')[0]
    if host in ('localhost', '127.0.0.1'):
        return request.host_url.rstrip('/')
    return (os.environ.get('APP_BASE_URL') or 'https://champions-connect.onrender.com').rstrip('/')


def _send_reset_email(to_email, first_name, link):
    settings = get_church_settings()
    org = settings['org_name'] if settings else 'RCCG Champions Parish'
    html = f"""<html><body style="font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:auto;color:#1a2744;">
    <div style="background:#1a2744;padding:22px;text-align:center;">
      <h1 style="color:#c9a84c;margin:0;font-size:22px;">Champions Connect</h1>
    </div>
    <div style="padding:28px;background:#ffffff;border:1px solid #f0ece0;">
      <p>Hi {html_escape(first_name)},</p>
      <p>We received a request to reset the password for your Champions Connect account.
         Click the button below to choose a new password. This link works once and expires in {RESET_TOKEN_TTL_MIN} minutes.</p>
      <p style="text-align:center;margin:28px 0;">
        <a href="{link}" style="background:#1a2744;color:#ffffff;padding:13px 26px;border-radius:8px;text-decoration:none;font-weight:bold;">Reset my password</a>
      </p>
      <p style="font-size:13px;color:#64748b;">If the button doesn't work, copy this address into your browser:<br>
         <span style="word-break:break-all;">{link}</span></p>
      <p style="font-size:13px;color:#64748b;">If you didn't ask for this, you can ignore this email &mdash; your password won't change.</p>
    </div>
    <div style="background:#f0ece0;padding:12px;font-size:11px;color:#64748b;text-align:center;">{html_escape(org)}</div>
    </body></html>"""
    ok = send_notification_email([to_email], 'Reset your Champions Connect password', html)
    if not ok:
        print('[Reset] Email NOT sent (SMTP not configured or send failed). Check Email Settings.')


@app.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit("20 per hour", methods=["POST"])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        try:
            user = query_db("SELECT * FROM users WHERE email=?", [email], one=True) if email else None
            if user and user['account_status'] != 'deleted':
                now = _utcnow()
                recent = [_to_naive_dt(r['expires_at']) for r in query_db(
                    "SELECT expires_at FROM password_resets WHERE user_id=? ORDER BY id DESC LIMIT 10",
                    [user['id']])]
                # A token issued N seconds ago expires at (issued + TTL), so
                # "issued within the last hour" == "not yet expired".
                issued_last_hour = [e for e in recent if e > now]
                newest_issued = (max(recent) - timedelta(minutes=RESET_TOKEN_TTL_MIN)) if recent else None
                too_soon = newest_issued and (now - newest_issued).total_seconds() < RESET_COOLDOWN_SEC
                if len(issued_last_hour) < RESET_MAX_PER_HOUR and not too_soon:
                    token = secrets.token_urlsafe(32)
                    expires = now + timedelta(minutes=RESET_TOKEN_TTL_MIN)
                    execute_db("UPDATE password_resets SET used=1 WHERE user_id=? AND used=0", [user['id']])
                    execute_db("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?,?,?)",
                               [user['id'], _hash_reset_token(token), expires.strftime('%Y-%m-%d %H:%M:%S')])
                    audit('PASSWORD_RESET_REQUESTED', 'user', user['id'],
                          f"{user['first_name']} {user['last_name']}")
                    link = f"{_reset_base_url()}{url_for('reset_password', token=token)}"
                    # Send in the background so response time doesn't reveal
                    # whether the account exists (and the page isn't slowed by SMTP).
                    threading.Thread(target=_send_reset_email,
                                     args=(user['email'], user['first_name'], link),
                                     daemon=True).start()
        except Exception as e:
            print(f"[Reset] Error handling forgot-password request: {e}")
        # Same answer whether or not the account exists.
        return render_template('forgot_password.html', sent=True, email=email)
    return render_template('forgot_password.html', sent=False, email='')


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
@limiter.limit("20 per hour", methods=["POST"])
def reset_password(token):
    def _lookup():
        row = query_db("SELECT * FROM password_resets WHERE token=?",
                       [_hash_reset_token(token)], one=True)
        if not row or row['used'] or _to_naive_dt(row['expires_at']) <= _utcnow():
            return None, None
        user = query_db("SELECT * FROM users WHERE id=?", [row['user_id']], one=True)
        if not user or user['account_status'] == 'deleted':
            return None, None
        return row, user

    def _page(**kw):
        resp = make_response(render_template('reset_password.html', **kw))
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        return resp

    row, user = _lookup()
    if not row:
        return _page(valid=False, token=token)

    if request.method == 'POST':
        new_pw  = request.form.get('new_password', '')
        confirm = request.form.get('confirm_password', '')
        problem = validate_new_password(new_pw, user['email'])
        if problem:
            flash(problem, 'danger')
            return _page(valid=True, token=token)
        if new_pw != confirm:
            flash('Passwords do not match.', 'danger')
            return _page(valid=True, token=token)
        set_password(user['id'], new_pw)             # signs the person out everywhere else
        execute_db("UPDATE password_resets SET used=1 WHERE user_id=?", [user['id']])
        audit('PASSWORD_RESET_COMPLETED', 'user', user['id'],
              f"{user['first_name']} {user['last_name']}", 'via emailed link')
        flash('Your password has been updated. Please sign in.', 'success')
        return redirect(url_for('login'))

    return _page(valid=True, token=token)


# ─────────── SONG LIBRARY ───────────

@app.route('/songs')
@choir_required
def songs():
    search = request.args.get('search','')
    status = request.args.get('status','active')
    q = "SELECT * FROM songs WHERE 1=1"; params = []
    if search:
        q += " AND (title LIKE ? OR artist LIKE ? OR genre LIKE ?)"; params += [f'%{search}%']*3
    if status:
        q += " AND status=?"; params.append(status)
    q += " ORDER BY title"
    all_songs = query_db(q, params)
    return render_template('songs.html', songs=all_songs, search=search, status=status)

@app.route('/songs/add', methods=['POST'])
@choir_required
def add_song():
    execute_db("""INSERT INTO songs (title,artist,key_signature,tempo,genre,youtube_url,lyrics_notes,status,added_by)
        VALUES (?,?,?,?,?,?,?,?,?)""", (
        request.form.get('title'), request.form.get('artist'),
        request.form.get('key_signature'), request.form.get('tempo'),
        request.form.get('genre'), request.form.get('youtube_url'),
        request.form.get('lyrics_notes'),
        request.form.get('status','active'), session.get('user_id')))
    flash('Song added to library!', 'success')
    return redirect(url_for('songs'))

@app.route('/songs/<int:song_id>/edit', methods=['POST'])
@choir_required
def edit_song(song_id):
    execute_db("""UPDATE songs SET title=?,artist=?,key_signature=?,tempo=?,genre=?,
        youtube_url=?,lyrics_notes=?,status=? WHERE id=?""", (
        request.form.get('title'), request.form.get('artist'),
        request.form.get('key_signature'), request.form.get('tempo'),
        request.form.get('genre'), request.form.get('youtube_url'),
        request.form.get('lyrics_notes'), request.form.get('status'), song_id))
    flash('Song updated!', 'success')
    return redirect(url_for('songs'))

@app.route('/songs/<int:song_id>/delete', methods=['POST'])
@choir_required
def delete_song(song_id):
    execute_db("DELETE FROM songs WHERE id=?", [song_id])
    flash('Song removed.', 'info')
    return redirect(url_for('songs'))


# ─────────── DONATION RECEIPTS ───────────

@app.route('/finance/receipt/<int:member_id>')
@login_required
def donation_receipt(member_id):
    member = query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if not member:
        flash('Member not found.', 'danger')
        return redirect(url_for('finance'))
    # Security: members can only view their own receipt
    if not is_finance_admin() and not is_super_admin():
        my_member = query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)
        if not my_member or my_member['id'] != member_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('member_portal'))
    year = clean_year(request.args.get('year'))
    donations = query_db("""
        SELECT d.*, fc.name as category_name FROM donations d
        LEFT JOIN finance_categories fc ON d.category_id=fc.id
        WHERE d.member_id=? AND strftime('%Y', d.donation_date)=?
        ORDER BY d.donation_date ASC""", [member_id, str(year)])
    total = query_db("""SELECT COALESCE(SUM(amount),0) as t FROM donations
        WHERE member_id=? AND strftime('%Y',donation_date)=?""", [member_id, str(year)], one=True)['t']
    years = query_db("""SELECT DISTINCT strftime('%Y',donation_date) as yr FROM donations
        WHERE member_id=? ORDER BY yr DESC""", [member_id])
    by_category = query_db("""SELECT fc.name as category_name,
        COALESCE(SUM(d.amount),0) as cat_total, COUNT(d.id) as count
        FROM donations d LEFT JOIN finance_categories fc ON d.category_id=fc.id
        WHERE d.member_id=? AND strftime('%Y',d.donation_date)=?
        GROUP BY fc.name ORDER BY cat_total DESC""", [member_id, str(year)])
    year_summary = query_db("""SELECT strftime('%Y',donation_date) as yr,
        COALESCE(SUM(amount),0) as yr_total, COUNT(*) as count
        FROM donations WHERE member_id=? GROUP BY yr ORDER BY yr DESC""", [member_id])
    return render_template('donation_receipt.html',
        member=member, donations=donations, total=total,
        year=year, years=years, by_category=by_category, year_summary=year_summary)


@app.route('/finance/receipt/<int:member_id>/pdf')
@login_required
def donation_receipt_pdf(member_id):
    """Official receipts are issued once and locked (see blueprints/receipts.py); they are never built from
    live data. This older address now just takes the person to their issued receipt, if there is one."""
    from blueprints.receipts import active_receipt
    member = query_db("SELECT * FROM members WHERE id=?", [member_id], one=True)
    if not member:
        flash('Member not found.', 'danger')
        return redirect(url_for('finance'))
    admin = is_finance_admin() or is_super_admin()
    if not admin:
        my_member = query_db("SELECT * FROM members WHERE user_id=?", [session['user_id']], one=True)
        if not my_member or my_member['id'] != member_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('member_portal'))
    year = clean_year(request.args.get('year'))
    r = active_receipt(member_id, year)
    if r:
        return redirect(url_for('receipts.pdf', receipt_id=r['id']))
    flash(f"No official receipt has been issued for {year} yet. The church issues them after year-end and will let you know.", 'info')
    return redirect(url_for('receipts.index', year=year) if admin else url_for('receipts.mine'))



# ─────────── EXPORT ───────────

@app.route('/export/members')
@finance_required
def export_members():
    import csv, io
    members = query_db("SELECT * FROM members ORDER BY last_name,first_name")
    output = io.StringIO()
    writer = SafeCsvWriter(output)
    writer.writerow(['First Name','Last Name','Email','Phone','Voice Part','Section',
                     'Status','Join Date','Address','Date of Birth','Emergency Contact','Emergency Phone','Notes'])
    for m in members:
        writer.writerow([m['first_name'],m['last_name'],m['email'],m['phone'],
                         m['voice_part'],m['section'],m['status'],m['join_date'],
                         m['address'],m['date_of_birth'],m['emergency_contact_name'],
                         m['emergency_contact_phone'],m['notes']])
    from flask import Response
    return Response(output.getvalue(), mimetype='text/csv',
        headers={'Content-Disposition': f'attachment;filename=champions_connect_members_{date.today()}.csv'})

@app.route('/export/donations')
@finance_required
def export_donations():
    import csv, io
    year = clean_year(request.args.get('year'))
    donations = query_db("""
        SELECT d.donation_date, m.first_name, m.last_name, d.donor_name,
               fc.name as category, d.amount, d.payment_method, d.reference_number, d.notes
        FROM donations d
        LEFT JOIN members m ON d.member_id=m.id
        LEFT JOIN finance_categories fc ON d.category_id=fc.id
        WHERE strftime('%Y',d.donation_date)=?
        ORDER BY d.donation_date""", [str(year)])
    output = io.StringIO()
    writer = SafeCsvWriter(output)
    writer.writerow(['Date','First Name','Last Name','Donor Name','Category','Amount','Payment Method','Reference','Notes'])
    for d in donations:
        writer.writerow([d['donation_date'],d['first_name'],d['last_name'],
                         d['donor_name'],d['category'],f"{d['amount']:.2f}",
                         d['payment_method'],d['reference_number'],d['notes']])
    audit('DONATIONS_EXPORTED', 'donation', None, None, f'Year {year}: {len(donations)} rows downloaded')
    from flask import Response
    return Response(output.getvalue(), mimetype='text/csv',
        headers={'Content-Disposition': f'attachment;filename=champions_connect_donations_{year}.csv'})

@app.route('/export/roster')
@choir_required
def export_roster():
    import csv, io
    duties = query_db("""SELECT dr.scheduled_date,dr.duty_type,dr.service_type,
        m.first_name,m.last_name,m.voice_part,dr.status,dr.notes
        FROM duty_roster dr JOIN members m ON dr.member_id=m.id
        WHERE dr.scheduled_date >= date('now')
        ORDER BY dr.scheduled_date,dr.duty_type""")
    output = io.StringIO()
    writer = SafeCsvWriter(output)
    writer.writerow(['Date','Duty','Service','First Name','Last Name','Voice Part','Status','Notes'])
    for d in duties:
        writer.writerow([d['scheduled_date'],d['duty_type'],d['service_type'],
                         d['first_name'],d['last_name'],d['voice_part'],d['status'],d['notes']])
    from flask import Response
    return Response(output.getvalue(), mimetype='text/csv',
        headers={'Content-Disposition': f'attachment;filename=champions_connect_roster_{date.today()}.csv'})



# ─────────── DUTY REMINDERS ───────────

@app.route('/roster/remind', methods=['POST'])
@choir_required
def schedule_reminder():
    duty_id     = request.form.get('duty_id')
    remind_when = request.form.get('remind_when', 'same_day_morning')
    remind_type = request.form.get('reminder_type', 'email')
    # Check not already scheduled
    existing = query_db("SELECT id FROM duty_reminders WHERE duty_id=? AND remind_when=?", [duty_id, remind_when], one=True)
    if existing:
        flash('A reminder with that timing is already scheduled.', 'warning')
    else:
        execute_db("INSERT INTO duty_reminders (duty_id,reminder_type,remind_when,created_by) VALUES (?,?,?,?)",
            (duty_id, remind_type, remind_when, session.get('user_id')))
        flash(f'Reminder scheduled ({remind_when.replace("_"," ")}) ✅', 'success')
    return redirect(url_for('roster'))

@app.route('/roster/remind/<int:reminder_id>/delete', methods=['POST'])
@choir_required
def delete_reminder(reminder_id):
    execute_db("DELETE FROM duty_reminders WHERE id=?", [reminder_id])
    flash('Reminder removed.', 'info')
    return redirect(url_for('roster'))

@app.route('/roster/remind/send-now', methods=['POST'])
@choir_required
def send_reminder_now():
    """Manually trigger a reminder email/SMS for a specific duty"""
    duty_id = request.form.get('duty_id')
    remind_type = request.form.get('reminder_type', 'email')
    duty = query_db("""SELECT dr.*,m.first_name,m.last_name,m.email,m.phone
        FROM duty_roster dr JOIN members m ON dr.member_id=m.id
        WHERE dr.id=?""", [duty_id], one=True)
    if not duty:
        flash('Duty not found.', 'danger')
        return redirect(url_for('roster'))

    sent_methods = []

    # Send email reminder
    if remind_type in ('email', 'both') and duty['email']:
        settings = query_db("SELECT * FROM email_settings LIMIT 1", one=True)
        if email_is_configured(settings):
            try:
                import smtplib
                from email.mime.multipart import MIMEMultipart
                from email.mime.text import MIMEText
                html = f"""<html><body style="font-family:Georgia,serif;max-width:600px;margin:auto;color:#1a2744;">
                <div style="background:#1a2744;padding:24px;text-align:center;">
                    <h1 style="color:#c9a84c;margin:0;">Champions Connect</h1>
                </div>
                <div style="padding:28px;background:#fff;">
                    <h2>Duty Reminder 📋</h2>
                    <p>Hi <strong>{html_escape(duty['first_name'])}</strong>,</p>
                    <p>This is a reminder that you are scheduled for:</p>
                    <div style="background:#f0ece0;border-left:4px solid #c9a84c;padding:16px;margin:16px 0;border-radius:6px;">
                        <strong style="font-size:1.1rem;">{html_escape(duty['duty_type'])}</strong><br>
                        📅 <strong>{duty['scheduled_date']}</strong><br>
                        ⛪ {html_escape(duty['service_type'] or 'Sunday Service')}
                    </div>
                    <p>Please confirm your availability. God bless you! 🙏</p>
                </div>
                <div style="background:#f0ece0;padding:14px;font-size:11px;color:#64748b;text-align:center;">
                    Champions Connect · Champions Connect Edmonton
                </div></body></html>"""
                deliver_email(settings, duty['email'],
                              f"Duty Reminder: {duty['duty_type']} on {duty['scheduled_date']}", html,
                              text_body=f"Hi {duty['first_name']}, reminder: you are on {duty['duty_type']} on {duty['scheduled_date']}.")
                sent_methods.append('email')
            except Exception as e:
                flash(f'Email error: {e}', 'danger')
        else:
            flash('SMTP not configured — email not sent. Configure in Mass Email settings.', 'warning')

    # Send SMS reminder
    if remind_type in ('sms', 'both') and duty['phone']:
        sms_settings = query_db("SELECT * FROM sms_settings LIMIT 1", one=True)
        if sms_settings and sms_settings['is_enabled'] and sms_settings['twilio_account_sid']:
            try:
                from twilio.rest import Client
                client = Client(sms_settings['twilio_account_sid'], sms_settings['twilio_auth_token'])
                phone = duty['phone'].replace(' ','').replace('-','')
                if not phone.startswith('+'): phone = '+1' + phone
                client.messages.create(
                    body=f"Champions Connect reminder: Hi {duty['first_name']}, you are on {duty['duty_type']} on {duty['scheduled_date']} ({duty['service_type'] or 'Sunday Service'}). God bless!",
                    from_=sms_settings['twilio_phone_number'],
                    to=phone)
                sent_methods.append('SMS')
            except Exception as e:
                flash(f'SMS error: {e}', 'danger')
        else:
            flash('Twilio not configured — SMS not sent. Configure in SMS Settings.', 'warning')

    if sent_methods:
        flash(f"✅ Reminder sent via {' and '.join(sent_methods)} to {duty['first_name']} {duty['last_name']}!", 'success')
    execute_db("UPDATE duty_reminders SET sent=1, sent_at=CURRENT_TIMESTAMP WHERE duty_id=?", [duty_id])
    return redirect(url_for('roster'))


# ─────────── SMS SETTINGS ───────────

@app.route('/settings/sms', methods=['GET','POST'])
@super_admin_required
def sms_settings_page():
    if request.method == 'POST':
        # The token is never sent back to the browser, so blank = keep the saved one.
        current = query_db("SELECT twilio_auth_token FROM sms_settings WHERE id=1", one=True)
        new_token = request.form.get('twilio_auth_token') or (current['twilio_auth_token'] if current else None)
        execute_db("""UPDATE sms_settings SET
            twilio_account_sid=?, twilio_auth_token=?, twilio_phone_number=?,
            is_enabled=?, updated_at=CURRENT_TIMESTAMP WHERE id=1""", (
            request.form.get('twilio_account_sid'),
            new_token,
            request.form.get('twilio_phone_number'),
            1 if request.form.get('is_enabled') else 0))
        flash('SMS settings saved! ✅', 'success')
        return redirect(url_for('sms_settings_page'))
    settings = query_db("SELECT * FROM sms_settings LIMIT 1", one=True)
    return render_template('sms_settings.html', settings=settings)



# ═══════════════════════════════════════════════════════
# QUICKBOOKS INTEGRATION
# ═══════════════════════════════════════════════════════
#
# ARCHITECTURE: Full two-way sync
#   QB → CC : donations (sales receipts), members (customers),
#             expenses (bills), categories (chart of accounts)
#   CC → QB : new donations pushed as Sales Receipts,
#             new/updated members pushed as Customers
#
# STATUS: Ready to activate — requires live hosted domain for
#         OAuth callback. Run on Render.com then flip is_connected=1.
# ═══════════════════════════════════════════════════════

def get_qb_settings():
    return query_db("SELECT * FROM qb_settings LIMIT 1", one=True)

def qb_get_headers():
    """Return auth headers for QB API calls using stored access token"""
    s = get_qb_settings()
    if not s or not s['access_token']:
        return None
    return {
        'Authorization': f"Bearer {s['access_token']}",
        'Accept': 'application/json',
        'Content-Type': 'application/json'
    }

def qb_refresh_token_if_needed():
    """Refresh QB access token if expired"""
    import urllib.request, urllib.parse, json, base64
    from datetime import datetime as dt
    s = get_qb_settings()
    if not s or not s['refresh_token']:
        return False
    if s['token_expires_at']:
        try:
            exp = dt.fromisoformat(str(s['token_expires_at']))
            if dt.now() < exp:
                return True  # still valid
        except Exception:
            pass
    try:
        creds = base64.b64encode(f"{s['client_id']}:{s['client_secret']}".encode()).decode()
        data  = urllib.parse.urlencode({'grant_type':'refresh_token','refresh_token':s['refresh_token']}).encode()
        req   = urllib.request.Request('https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer',
                    data=data, headers={'Authorization':f'Basic {creds}','Content-Type':'application/x-www-form-urlencoded'})
        resp  = urllib.request.urlopen(req, timeout=10)
        tok   = json.loads(resp.read())
        from datetime import timedelta
        exp_at = (dt.now() + timedelta(seconds=tok.get('expires_in',3600))).isoformat()
        execute_db("""UPDATE qb_settings SET access_token=?,refresh_token=?,token_expires_at=?,updated_at=CURRENT_TIMESTAMP WHERE id=1""",
            [tok['access_token'], tok.get('refresh_token', s['refresh_token']), exp_at])
        return True
    except Exception as e:
        print(f"QB token refresh failed: {e}")
        return False


@app.route('/quickbooks')
@finance_required
def quickbooks():
    s        = get_qb_settings()
    sync_log = query_db("SELECT * FROM qb_sync_log ORDER BY synced_at DESC LIMIT 20")
    return render_template('quickbooks.html', settings=s, sync_log=sync_log)

@app.route('/quickbooks/settings', methods=['POST'])
@finance_required
def qb_save_settings():
    redirect_uri = request.form.get('redirect_uri') or request.host_url.rstrip('/') + '/quickbooks/callback'
    execute_db("""UPDATE qb_settings SET client_id=?,client_secret=?,redirect_uri=?,updated_at=CURRENT_TIMESTAMP WHERE id=1""",
        [request.form.get('client_id'), request.form.get('client_secret'), redirect_uri])
    flash('QuickBooks credentials saved! ✅', 'success')
    return redirect(url_for('quickbooks'))

@app.route('/quickbooks/connect')
@finance_required
def qb_connect():
    """Redirect user to QuickBooks OAuth authorization page"""
    import urllib.parse
    s = get_qb_settings()
    if not s or not s['client_id']:
        flash('Enter your QuickBooks Client ID and Secret first.', 'danger')
        return redirect(url_for('quickbooks'))
    params = urllib.parse.urlencode({
        'client_id':     s['client_id'],
        'redirect_uri':  s['redirect_uri'],
        'response_type': 'code',
        'scope':         'com.intuit.quickbooks.accounting',
        'state':         secrets.token_hex(8)
    })
    return redirect(f"https://appcenter.intuit.com/connect/oauth2?{params}")

@app.route('/quickbooks/callback')
@finance_required
def qb_callback():
    """Handle OAuth callback from QuickBooks"""
    import urllib.request, urllib.parse, json, base64
    from datetime import datetime as dt, timedelta
    code     = request.args.get('code')
    realm_id = request.args.get('realmId')
    if not code:
        flash('QuickBooks authorization failed.', 'danger')
        return redirect(url_for('quickbooks'))
    s = get_qb_settings()
    try:
        creds = base64.b64encode(f"{s['client_id']}:{s['client_secret']}".encode()).decode()
        data  = urllib.parse.urlencode({
            'grant_type':'authorization_code', 'code':code,
            'redirect_uri':s['redirect_uri']}).encode()
        req  = urllib.request.Request('https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer',
                   data=data, headers={'Authorization':f'Basic {creds}','Content-Type':'application/x-www-form-urlencoded'})
        tok  = json.loads(urllib.request.urlopen(req, timeout=10).read())
        exp  = (dt.now() + timedelta(seconds=tok.get('expires_in',3600))).isoformat()
        execute_db("""UPDATE qb_settings SET access_token=?,refresh_token=?,token_expires_at=?,
            realm_id=?,is_connected=1,updated_at=CURRENT_TIMESTAMP WHERE id=1""",
            [tok['access_token'], tok['refresh_token'], exp, realm_id])
        # Fetch company name
        headers = {'Authorization':f"Bearer {tok['access_token']}",'Accept':'application/json'}
        req2 = urllib.request.Request(f"https://quickbooks.api.intuit.com/v3/company/{realm_id}/companyinfo/{realm_id}", headers=headers)
        info = json.loads(urllib.request.urlopen(req2, timeout=10).read())
        co_name = info.get('CompanyInfo',{}).get('CompanyName','')
        execute_db("UPDATE qb_settings SET company_name=? WHERE id=1", [co_name])
        flash(f'✅ Connected to QuickBooks: {co_name}!', 'success')
    except Exception as e:
        flash(f'QuickBooks connection failed: {e}', 'danger')
    return redirect(url_for('quickbooks'))

@app.route('/quickbooks/disconnect', methods=['POST'])
@finance_required
def qb_disconnect():
    execute_db("UPDATE qb_settings SET is_connected=0,access_token=NULL,refresh_token=NULL,realm_id=NULL WHERE id=1")
    flash('Disconnected from QuickBooks.', 'info')
    return redirect(url_for('quickbooks'))


# ── QB SYNC: QB → Champions Connect ──

@app.route('/quickbooks/sync/from-qb', methods=['POST'])
@finance_required
def qb_sync_from_qb():
    """Pull data FROM QuickBooks INTO Champions Connect"""
    import urllib.request, json
    sync_types = request.form.getlist('sync_types')
    if not sync_types:
        sync_types = ['customers','chart_of_accounts','payments','expenses']
    s = get_qb_settings()
    if not s or not s['is_connected']:
        flash('QuickBooks not connected.', 'danger')
        return redirect(url_for('quickbooks'))
    qb_refresh_token_if_needed()
    headers  = qb_get_headers()
    realm_id = s['realm_id']
    base_url = f"https://quickbooks.api.intuit.com/v3/company/{realm_id}"
    results  = {}

    def qb_query(sql):
        import urllib.parse
        url = f"{base_url}/query?query={urllib.parse.quote(sql)}&minorversion=65"
        req = urllib.request.Request(url, headers=headers)
        return json.loads(urllib.request.urlopen(req, timeout=15).read())

    # 1. CUSTOMERS → Members
    if 'customers' in sync_types:
        imported = 0
        try:
            data = qb_query("SELECT * FROM Customer WHERE Active=true MAXRESULTS 200")
            customers = data.get('QueryResponse',{}).get('Customer',[])
            for c in customers:
                email = c.get('PrimaryEmailAddr',{}).get('Address','') if c.get('PrimaryEmailAddr') else ''
                phone = c.get('PrimaryPhone',{}).get('FreeFormNumber','') if c.get('PrimaryPhone') else ''
                name_parts = (c.get('DisplayName','') or '').split(' ', 1)
                first = name_parts[0]; last = name_parts[1] if len(name_parts) > 1 else ''
                qb_id = str(c.get('Id',''))
                existing = query_db("SELECT id FROM members WHERE qb_customer_id=?", [qb_id], one=True)
                if not existing and email:
                    existing = query_db("SELECT id FROM members WHERE email=?", [email], one=True)
                if existing:
                    execute_db("UPDATE members SET qb_customer_id=?,phone=COALESCE(NULLIF(phone,''),?) WHERE id=?",
                        [qb_id, phone, existing['id']])
                else:
                    execute_db("""INSERT INTO members (first_name,last_name,email,phone,status,on_mailing_list,qb_customer_id)
                        VALUES (?,?,?,?,'active',1,?)""", [first, last, email, phone, qb_id])
                    imported += 1
            results['customers'] = f"Synced {len(customers)} customers ({imported} new)"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['customers','qb_to_cc', len(customers), 'success'])
        except Exception as e:
            results['customers'] = f"Error: {e}"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status,notes) VALUES (?,?,?,?,?)",
                ['customers','qb_to_cc',0,'error',str(e)])

    # 2. CHART OF ACCOUNTS → Finance Categories
    if 'chart_of_accounts' in sync_types:
        imported = 0
        try:
            data  = qb_query("SELECT * FROM Account WHERE AccountType='Income' MAXRESULTS 100")
            accts = data.get('QueryResponse',{}).get('Account',[])
            colors = ['#6366f1','#22c55e','#f59e0b','#3b82f6','#ec4899','#94a3b8','#14b8a6','#f97316']
            for i, a in enumerate(accts):
                name = a.get('Name','')
                if name and not query_db("SELECT id FROM finance_categories WHERE name=?", [name], one=True):
                    execute_db("INSERT INTO finance_categories (name,description,color) VALUES (?,?,?)",
                        [name, a.get('Description',''), colors[i % len(colors)]])
                    imported += 1
            results['chart_of_accounts'] = f"Synced {len(accts)} accounts ({imported} new categories)"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['chart_of_accounts','qb_to_cc',imported,'success'])
        except Exception as e:
            results['chart_of_accounts'] = f"Error: {e}"

    # 3. SALES RECEIPTS/PAYMENTS → Donations
    if 'payments' in sync_types:
        imported = 0
        try:
            data  = qb_query("SELECT * FROM SalesReceipt ORDERBY TxnDate DESC MAXRESULTS 200")
            receipts = data.get('QueryResponse',{}).get('SalesReceipt',[])
            for r in receipts:
                qb_id = str(r.get('Id',''))
                if query_db("SELECT id FROM donations WHERE qb_transaction_id=?", [qb_id], one=True):
                    continue
                amount   = float(r.get('TotalAmt', 0))
                txn_date = r.get('TxnDate','')
                cust_ref = r.get('CustomerRef',{})
                donor    = cust_ref.get('name','') if cust_ref else ''
                member   = None
                if cust_ref and cust_ref.get('value'):
                    member = query_db("SELECT id FROM members WHERE qb_customer_id=?",
                        [str(cust_ref['value'])], one=True)
                execute_db("""INSERT INTO donations (member_id,donor_name,amount,donation_date,payment_method,notes,qb_transaction_id)
                    VALUES (?,?,?,?,?,?,?)""",
                    [member['id'] if member else None, donor or None, amount,
                     txn_date, 'quickbooks', r.get('PrivateNote',''), qb_id])
                imported += 1
            results['payments'] = f"Imported {imported} new donations from {len(receipts)} QB receipts"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['donations','qb_to_cc',imported,'success'])
        except Exception as e:
            results['payments'] = f"Error: {e}"

    # 4. EXPENSES → Expenses
    if 'expenses' in sync_types:
        imported = 0
        try:
            data  = qb_query("SELECT * FROM Purchase WHERE PaymentType IN ('Cash','Check','CreditCard') MAXRESULTS 100")
            bills = data.get('QueryResponse',{}).get('Purchase',[])
            for b in bills:
                qb_id = str(b.get('Id',''))
                if query_db("SELECT id FROM expenses WHERE qb_expense_id=?", [qb_id], one=True):
                    continue
                amount = float(b.get('TotalAmt', 0))
                execute_db("""INSERT INTO expenses (description,amount,expense_date,payment_method,notes,qb_expense_id)
                    VALUES (?,?,?,?,?,?)""",
                    [b.get('PrivateNote','QB Expense') or 'QB Expense', amount,
                     b.get('TxnDate',''), b.get('PaymentType','quickbooks').lower(),
                     b.get('DocNumber',''), qb_id])
                imported += 1
            results['expenses'] = f"Imported {imported} new expenses"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['expenses','qb_to_cc',imported,'success'])
        except Exception as e:
            results['expenses'] = f"Error: {e}"

    execute_db("UPDATE qb_settings SET last_sync_at=CURRENT_TIMESTAMP WHERE id=1")
    summary = ' | '.join([f"{k}: {v}" for k,v in results.items()])
    flash(f'✅ Sync complete — {summary}', 'success')
    return redirect(url_for('quickbooks'))


# ── QB SYNC: Champions Connect → QB ──

@app.route('/quickbooks/sync/to-qb', methods=['POST'])
@finance_required
def qb_sync_to_qb():
    """Push data FROM Champions Connect TO QuickBooks"""
    import urllib.request, json
    push_types = request.form.getlist('push_types')
    if not push_types:
        push_types = ['members','donations']
    s = get_qb_settings()
    if not s or not s['is_connected']:
        flash('QuickBooks not connected.', 'danger')
        return redirect(url_for('quickbooks'))
    qb_refresh_token_if_needed()
    headers  = qb_get_headers()
    realm_id = s['realm_id']
    base_url = f"https://quickbooks.api.intuit.com/v3/company/{realm_id}"
    results  = {}

    def qb_post(endpoint, payload):
        data = json.dumps(payload).encode()
        req  = urllib.request.Request(f"{base_url}/{endpoint}?minorversion=65",
                   data=data, headers=headers)
        return json.loads(urllib.request.urlopen(req, timeout=15).read())

    # 1. Members → QB Customers
    if 'members' in push_types:
        pushed = 0
        try:
            members = query_db("""SELECT * FROM members WHERE status='active'
                AND (qb_customer_id IS NULL OR qb_customer_id='') AND email IS NOT NULL""")
            for m in members:
                payload = {
                    "DisplayName": f"{m['first_name']} {m['last_name']}",
                    "GivenName":   m['first_name'],
                    "FamilyName":  m['last_name'],
                }
                if m['email']:  payload["PrimaryEmailAddr"] = {"Address": m['email']}
                if m['phone']:  payload["PrimaryPhone"]     = {"FreeFormNumber": m['phone']}
                resp = qb_post("customer", payload)
                qb_id = str(resp.get('Customer',{}).get('Id',''))
                if qb_id:
                    execute_db("UPDATE members SET qb_customer_id=? WHERE id=?", [qb_id, m['id']])
                    pushed += 1
            results['members'] = f"Pushed {pushed} members as QB Customers"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['members','cc_to_qb',pushed,'success'])
        except Exception as e:
            results['members'] = f"Error: {e}"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status,notes) VALUES (?,?,?,?,?)",
                ['members','cc_to_qb',0,'error',str(e)])

    # 2. Donations → QB Sales Receipts
    if 'donations' in push_types:
        pushed = 0
        try:
            donations = query_db("""SELECT d.*,m.qb_customer_id,fc.name as cat_name
                FROM donations d
                LEFT JOIN members m ON d.member_id=m.id
                LEFT JOIN finance_categories fc ON d.category_id=fc.id
                WHERE (d.qb_transaction_id IS NULL OR d.qb_transaction_id='')
                ORDER BY d.donation_date DESC LIMIT 100""")
            for d in donations:
                payload = {
                    "TxnDate":  d['donation_date'],
                    "TotalAmt": d['amount'],
                    "Line": [{
                        "Amount":          d['amount'],
                        "DetailType":      "SalesItemLineDetail",
                        "SalesItemLineDetail": {"UnitPrice": d['amount'], "Qty": 1}
                    }]
                }
                if d['qb_customer_id']:
                    payload["CustomerRef"] = {"value": d['qb_customer_id']}
                elif d['donor_name']:
                    payload["CustomerRef"] = {"name": d['donor_name']}
                if d['notes']:
                    payload["PrivateNote"] = d['notes']
                resp  = qb_post("salesreceipt", payload)
                qb_id = str(resp.get('SalesReceipt',{}).get('Id',''))
                if qb_id:
                    execute_db("UPDATE donations SET qb_transaction_id=? WHERE id=?", [qb_id, d['id']])
                    pushed += 1
            results['donations'] = f"Pushed {pushed} donations as QB Sales Receipts"
            execute_db("INSERT INTO qb_sync_log (sync_type,direction,records_synced,status) VALUES (?,?,?,?)",
                ['donations','cc_to_qb',pushed,'success'])
        except Exception as e:
            results['donations'] = f"Error: {e}"

    execute_db("UPDATE qb_settings SET last_sync_at=CURRENT_TIMESTAMP WHERE id=1")
    summary = ' | '.join([f"{k}: {v}" for k,v in results.items()])
    flash(f'✅ Push complete — {summary}', 'success')
    return redirect(url_for('quickbooks'))



# ═══════════════════════════════════════════════════════
# SUPER ADMIN — USER & ROLE MANAGEMENT
# ═══════════════════════════════════════════════════════

@app.route('/admin/users')
@super_admin_required
def admin_users():
    # Pending signups shown separately at the top
    pending_signups = query_db("""SELECT u.*,
        hf.name as requested_fellowship
        FROM users u
        LEFT JOIN house_fellowships hf ON u.pending_fellowship_id=hf.id
        WHERE u.signup_status='pending'
        ORDER BY u.created_at DESC""")
    users = query_db("""SELECT u.*,
        m.id as member_id, m.first_name as member_first, m.last_name as member_last,
        m.is_choir_member, m.voice_part
        FROM users u
        LEFT JOIN members m ON (m.user_id=u.id OR (m.user_id IS NULL AND m.email=u.email))
        WHERE u.signup_status != 'pending'
        ORDER BY u.created_at DESC""")
    all_members = query_db("""SELECT m.id, m.first_name, m.last_name, m.email
        FROM members m WHERE m.user_id IS NULL
        ORDER BY m.last_name, m.first_name""")
    all_roles = ASSIGNABLE_ROLES
    return render_template('admin_users.html', users=users, all_roles=all_roles,
        all_members=all_members, pending_signups=pending_signups)

@app.route('/admin/users/<int:user_id>/approve', methods=['POST'])
@super_admin_required
def approve_signup(user_id):
    user = query_db("SELECT * FROM users WHERE id=?", [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin_users'))
    # Activate the user
    execute_db("UPDATE users SET signup_status='approved' WHERE id=?", [user_id])
    # Activate their member record
    execute_db("UPDATE members SET status='active' WHERE user_id=?", [user_id])
    # Assign to requested fellowship if one was chosen
    if user['pending_fellowship_id']:
        member = query_db("SELECT id FROM members WHERE user_id=?", [user_id], one=True)
        if member:
            execute_db(
                "INSERT OR REPLACE INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,'member')",
                [user['pending_fellowship_id'], member['id']])
    flash(f"{user['first_name']} {user['last_name']} approved and activated! ✅", 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/decline', methods=['POST'])
@super_admin_required
def decline_signup(user_id):
    execute_db("UPDATE users SET signup_status='declined' WHERE id=?", [user_id])
    execute_db("UPDATE members SET status='inactive' WHERE user_id=?", [user_id])
    flash('Registration declined.', 'info')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/link-member', methods=['POST'])
@super_admin_required
def link_user_member(user_id):
    member_id = request.form.get('member_id')
    if member_id:
        # Clear any existing link for that member first
        execute_db("UPDATE members SET user_id=NULL WHERE user_id=?", [user_id])
        execute_db("UPDATE members SET user_id=? WHERE id=?", [user_id, member_id])
        flash('User linked to member profile! ✅', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:user_id>/auto-link', methods=['POST'])
@super_admin_required
def auto_link_user_member(user_id):
    """Auto-link by matching email address"""
    user = query_db('SELECT * FROM users WHERE id=?', [user_id], one=True)
    if user:
        member = query_db('SELECT * FROM members WHERE email=? AND user_id IS NULL', [user['email']], one=True)
        if member:
            execute_db('UPDATE members SET user_id=? WHERE id=?', [user_id, member['id']])
            flash(f'Auto-linked to {member["first_name"]} {member["last_name"]}! ✅', 'success')
        else:
            flash('No unlinked member found with matching email.', 'warning')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:user_id>/role', methods=['POST'])
@super_admin_required
def set_user_role(user_id):
    new_role = request.form.get('role','member')
    if new_role not in ASSIGNABLE_ROLES:
        flash('Please choose a role from the list.', 'danger')
        return redirect(url_for('admin_users'))
    execute_db("UPDATE users SET role=? WHERE id=?", [new_role, user_id])
    audit('USER_ROLE_CHANGED', 'user', user_id, None, f'Role set to {new_role}')
    flash(f'Role updated to {new_role}.', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@super_admin_required
def delete_user(user_id):
    if user_id == session.get('user_id'):
        flash("You can't delete yourself.", 'danger')
        return redirect(url_for('admin_users'))
    execute_db("DELETE FROM users WHERE id=?", [user_id])
    audit('USER_DELETED', 'user', user_id)
    flash('User deleted.', 'info')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:user_id>/reset-password', methods=['POST'])
@super_admin_required
def super_reset_password(user_id):
    new_pw = request.form.get('new_password','')
    target = query_db("SELECT email FROM users WHERE id=?", [user_id], one=True)
    problem = validate_new_password(new_pw, target['email'] if target else None)
    if problem:
        flash(problem, 'danger')
        return redirect(url_for('admin_users'))
    set_password(user_id, new_pw, keep_session=(user_id == session.get('user_id')))
    audit('PASSWORD_RESET_BY_ADMIN', 'user', user_id, None, 'Set by a super admin')
    flash('Password reset successfully.', 'success')
    return redirect(url_for('admin_users'))


# ═══════════════════════════════════════════════════════
# CHOIR MODULE — restricted to choir members + choir_admin
# ═══════════════════════════════════════════════════════

@app.route('/choir')
@login_required
def choir():
    """Choir hub — choir members see their schedule; choir admin sees everything"""
    user = get_current_user()
    member = query_db("SELECT * FROM members WHERE email=?", [user['email']], one=True) if user else None
    is_admin = is_choir_admin()

    # Is this user a choir member?
    choir_member = None
    if member:
        choir_member = query_db("SELECT * FROM choir_members WHERE member_id=? AND is_active=1", [member['id']], one=True)

    if is_admin:
        choir_roster = query_db("""SELECT cm.*,m.first_name,m.last_name,m.email,m.phone,m.status
            FROM choir_members cm JOIN members m ON cm.member_id=m.id
            WHERE cm.is_active=1 ORDER BY cm.voice_part,m.last_name""")
        upcoming_duties = query_db("""SELECT dr.*,m.first_name,m.last_name,m.voice_part
            FROM duty_roster dr JOIN members m ON dr.member_id=m.id
            WHERE dr.scheduled_date>=date('now') ORDER BY dr.scheduled_date,dr.duty_type LIMIT 20""")
        non_choir = query_db("""SELECT * FROM members WHERE status='active'
            AND id NOT IN (SELECT member_id FROM choir_members WHERE is_active=1)
            ORDER BY last_name""")
        rehearsals = query_db("SELECT * FROM rehearsals ORDER BY rehearsal_date DESC LIMIT 10")
    else:
        choir_roster = upcoming_duties = non_choir = rehearsals = []

    my_duties = []
    if member:
        my_duties = query_db("""SELECT * FROM duty_roster WHERE member_id=?
            AND scheduled_date>=date('now') ORDER BY scheduled_date ASC""", [member['id']])

    return render_template('choir.html',
        is_admin=is_admin, choir_member=choir_member, member=member,
        choir_roster=choir_roster, upcoming_duties=upcoming_duties,
        non_choir=non_choir, rehearsals=rehearsals, my_duties=my_duties)

@app.route('/choir/add-member', methods=['POST'])
@choir_required
def choir_add_member():
    member_id = request.form.get('member_id')
    if not member_id:
        flash('Select a member first.', 'danger')
        return redirect(url_for('choir'))
    existing = query_db("SELECT id FROM choir_members WHERE member_id=?", [member_id], one=True)
    if existing:
        execute_db("UPDATE choir_members SET is_active=1 WHERE member_id=?", [member_id])
    else:
        execute_db("""INSERT INTO choir_members (member_id,voice_part,section,join_date,is_active,added_by)
            VALUES (?,?,?,?,1,?)""", (
            member_id,
            request.form.get('voice_part',''),
            request.form.get('section','General'),
            request.form.get('join_date', date.today().isoformat()),
            session.get('user_id')))
    execute_db("UPDATE members SET is_choir_member=1 WHERE id=?", [member_id])
    flash('Member added to choir! ✅', 'success')
    return redirect(url_for('choir'))

@app.route('/choir/remove-member/<int:member_id>', methods=['POST'])
@choir_required
def choir_remove_member(member_id):
    execute_db("UPDATE choir_members SET is_active=0 WHERE member_id=?", [member_id])
    execute_db("UPDATE members SET is_choir_member=0 WHERE id=?", [member_id])
    flash('Member removed from choir.', 'info')
    return redirect(url_for('choir'))


# ═══════════════════════════════════════════════════════
# ROSTER — now choir-member-only
# ═══════════════════════════════════════════════════════

@app.route('/roster/choir-members')
@choir_required
def choir_members_for_roster():
    """API: return only choir members for roster assignment"""
    members = query_db("""SELECT m.id,m.first_name,m.last_name,cm.voice_part
        FROM choir_members cm JOIN members m ON cm.member_id=m.id
        WHERE cm.is_active=1 AND m.status='active' ORDER BY m.last_name""")
    return jsonify([dict(m) for m in members])


# ═══════════════════════════════════════════════════════
# BLOG / NEWS — likes, comments, share
# ═══════════════════════════════════════════════════════

@app.route('/news/<int:post_id>')
@login_required
def news_post_detail(post_id):
    post = query_db("""SELECT np.*,u.first_name,u.last_name FROM news_posts np
        LEFT JOIN users u ON np.created_by=u.id WHERE np.id=?""", [post_id], one=True)
    if not post:
        flash('Post not found.', 'danger')
        return redirect(url_for('news'))
    comments = query_db("""SELECT pc.*,u.first_name,u.last_name FROM post_comments pc
        JOIN users u ON pc.user_id=u.id WHERE pc.post_id=? AND pc.is_approved=1
        ORDER BY pc.created_at ASC""", [post_id])
    user_liked = query_db("SELECT id FROM post_likes WHERE post_id=? AND user_id=?",
        [post_id, session.get('user_id')], one=True)
    like_count = query_db("SELECT COUNT(*) as c FROM post_likes WHERE post_id=?", [post_id], one=True)['c']
    return render_template('news_post.html', post=post, comments=comments,
        user_liked=bool(user_liked), like_count=like_count)

@app.route('/news/<int:post_id>/like', methods=['POST'])
@csrf.exempt  # called via fetch(), not a <form> -- protected instead by the
              # post_id+user_id unique constraint and @login_required
@login_required
def toggle_like(post_id):
    uid = session.get('user_id')
    existing = query_db("SELECT id FROM post_likes WHERE post_id=? AND user_id=?", [post_id, uid], one=True)
    if existing:
        execute_db("DELETE FROM post_likes WHERE post_id=? AND user_id=?", [post_id, uid])
        execute_db("UPDATE news_posts SET likes_count=MAX(0,likes_count-1) WHERE id=?", [post_id])
        liked = False
    else:
        execute_db("INSERT INTO post_likes (post_id,user_id) VALUES (?,?)", [post_id, uid])
        execute_db("UPDATE news_posts SET likes_count=likes_count+1 WHERE id=?", [post_id])
        liked = True
    count = query_db("SELECT COUNT(*) as c FROM post_likes WHERE post_id=?", [post_id], one=True)['c']
    return jsonify({'liked': liked, 'count': count})

@app.route('/news/<int:post_id>/comment', methods=['POST'])
@login_required
def add_comment(post_id):
    text = request.form.get('comment_text','').strip()
    if not text:
        flash('Comment cannot be empty.', 'danger')
        return redirect(url_for('news_post_detail', post_id=post_id))
    execute_db("INSERT INTO post_comments (post_id,user_id,comment_text) VALUES (?,?,?)",
        [post_id, session.get('user_id'), text])
    execute_db("UPDATE news_posts SET comments_count=comments_count+1 WHERE id=?", [post_id])
    flash('Comment posted! ✅', 'success')
    return redirect(url_for('news_post_detail', post_id=post_id))

@app.route('/news/<int:post_id>/comment/<int:comment_id>/delete', methods=['POST'])
@login_required
def delete_comment(post_id, comment_id):
    comment = query_db("SELECT * FROM post_comments WHERE id=?", [comment_id], one=True)
    if not comment:
        flash('Comment not found.', 'danger')
        return redirect(url_for('news_post_detail', post_id=post_id))
    # Allow deletion by comment owner OR content/super admin
    if comment['user_id'] != session.get('user_id') and not is_content_admin():
        flash('You can only delete your own comments.', 'danger')
        return redirect(url_for('news_post_detail', post_id=post_id))
    execute_db("DELETE FROM post_comments WHERE id=?", [comment_id])
    execute_db("UPDATE news_posts SET comments_count=MAX(0,comments_count-1) WHERE id=?", [post_id])
    flash('Comment removed.', 'info')
    return redirect(url_for('news_post_detail', post_id=post_id))


# ═══════════════════════════════════════════════════════
# SOCIAL MEDIA FEED
# ═══════════════════════════════════════════════════════

@app.route('/social/settings', methods=['GET','POST'])
@super_admin_required
def social_settings():
    if request.method == 'POST':
        platform = request.form.get('platform')
        execute_db("""UPDATE social_settings SET page_id=?,access_token=?,handle=?,
            is_enabled=?,updated_at=CURRENT_TIMESTAMP WHERE platform=?""", (
            request.form.get('page_id'),
            request.form.get('access_token'),
            request.form.get('handle'),
            1 if request.form.get('is_enabled') else 0,
            platform))
        flash(f'{platform.title()} settings saved! ✅', 'success')
        return redirect(url_for('social_settings'))
    fb  = query_db("SELECT * FROM social_settings WHERE platform='facebook'", one=True)
    ig  = query_db("SELECT * FROM social_settings WHERE platform='instagram'", one=True)
    return render_template('social_settings.html', fb=fb, ig=ig)

@app.route('/social/refresh', methods=['POST'])
@super_admin_required
def social_refresh():
    """Fetch latest posts from configured social platforms and cache them"""
    import urllib.request, json
    fetched_total = 0

    # Facebook
    fb = query_db("SELECT * FROM social_settings WHERE platform='facebook'", one=True)
    if fb and fb['is_enabled'] and fb['access_token'] and fb['page_id']:
        try:
            url = (f"https://graph.facebook.com/v18.0/{fb['page_id']}/posts"
                   f"?fields=id,message,full_picture,permalink_url,created_time"
                   f"&limit=10&access_token={fb['access_token']}")
            data = json.loads(urllib.request.urlopen(url, timeout=10).read())
            for p in data.get('data', []):
                try:
                    execute_db("""INSERT INTO social_feed_cache (platform,post_id,message,image_url,post_url,posted_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(post_id) DO UPDATE SET message=excluded.message,
                        image_url=excluded.image_url,fetched_at=CURRENT_TIMESTAMP""", (
                        'facebook', p['id'], p.get('message',''),
                        p.get('full_picture'), p.get('permalink_url'), p.get('created_time')))
                    fetched_total += 1
                except Exception: pass
            execute_db("UPDATE social_settings SET last_fetched_at=CURRENT_TIMESTAMP WHERE platform='facebook'")
        except Exception as e:
            flash(f'Facebook fetch error: {e}', 'warning')

    # Instagram
    ig = query_db("SELECT * FROM social_settings WHERE platform='instagram'", one=True)
    if ig and ig['is_enabled'] and ig['access_token'] and ig['page_id']:
        try:
            url = (f"https://graph.facebook.com/v18.0/{ig['page_id']}/media"
                   f"?fields=id,caption,media_url,permalink,timestamp"
                   f"&limit=10&access_token={ig['access_token']}")
            data = json.loads(urllib.request.urlopen(url, timeout=10).read())
            for p in data.get('data', []):
                try:
                    execute_db("""INSERT INTO social_feed_cache (platform,post_id,message,image_url,post_url,posted_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(post_id) DO UPDATE SET message=excluded.message,
                        image_url=excluded.image_url,fetched_at=CURRENT_TIMESTAMP""", (
                        'instagram', p['id'], p.get('caption',''),
                        p.get('media_url'), p.get('permalink'), p.get('timestamp')))
                    fetched_total += 1
                except Exception: pass
            execute_db("UPDATE social_settings SET last_fetched_at=CURRENT_TIMESTAMP WHERE platform='instagram'")
        except Exception as e:
            flash(f'Instagram fetch error: {e}', 'warning')

    if fetched_total:
        flash(f'✅ Fetched {fetched_total} posts from social media.', 'success')
    else:
        flash('No new posts fetched. Check your social media settings.', 'info')
    return redirect(url_for('news'))

@app.route('/social/feed')
@login_required
def social_feed_json():
    """Return cached social posts as JSON for the news page"""
    posts = query_db("""SELECT * FROM social_feed_cache
        ORDER BY posted_at DESC LIMIT 12""")
    return jsonify([dict(p) for p in posts])


# ═══════════════════════════════════════════════════════
# DONATION RECEIPT — auto-send year end
# ═══════════════════════════════════════════════════════

@app.route('/finance/receipts/send-all', methods=['POST'])
@finance_required
def send_all_receipts():
    """Email a notice to every donor whose issued receipt for the year hasn't been announced yet.
    (The receipt itself is the locked PDF they download after signing in.)"""
    year = clean_year(request.form.get('year'))
    settings = query_db("SELECT * FROM email_settings LIMIT 1", one=True)
    if not email_is_configured(settings):
        flash('Email sending is not set up yet — ask a super admin to finish Email Settings.', 'danger')
        return redirect(url_for('receipts.index', year=year))
    from blueprints.receipts import email_year
    sent, failed = email_year(year)
    audit('RECEIPTS_EMAILED', 'receipt', None, None, f'Year {year}: {sent} notified, {failed} could not be emailed')
    flash(f"✅ Notified {sent} donor(s)." + (f" {failed} could not be emailed (no email address, or sending failed)." if failed else ''),
          'success' if sent else 'warning')
    return redirect(url_for('receipts.index', year=year))


# ═══════════════════════════════════════════════════════
# Q&A MODULE — Slido-style live question board
# ═══════════════════════════════════════════════════════

import random, string

def gen_join_code():
    """Generate a unique 6-char join code"""
    while True:
        code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        if not query_db("SELECT id FROM qa_sessions WHERE join_code=?", [code], one=True):
            return code


# ── HOST: session management (any logged-in member) ──

@app.route('/qa')
@events_required
def qa_dashboard():
    my_sessions = query_db("""SELECT qs.*,
        (SELECT COUNT(*) FROM qa_questions WHERE session_id=qs.id) as q_count
        FROM qa_sessions qs WHERE qs.created_by=? ORDER BY qs.created_at DESC""",
        [session.get('user_id')])
    all_sessions = []
    if session.get('role') in ('super_admin','admin'):
        all_sessions = query_db("""SELECT qs.*,u.first_name,u.last_name,
            (SELECT COUNT(*) FROM qa_questions WHERE session_id=qs.id) as q_count
            FROM qa_sessions qs LEFT JOIN users u ON qs.created_by=u.id
            ORDER BY qs.created_at DESC""")
    return render_template('qa_dashboard.html',
        my_sessions=my_sessions, all_sessions=all_sessions)

@app.route('/qa/create', methods=['POST'])
@events_required
def qa_create():
    title    = request.form.get('title','').strip()
    if not title:
        flash('Session title required.', 'danger')
        return redirect(url_for('qa_dashboard'))
    code = gen_join_code()
    execute_db("""INSERT INTO qa_sessions (title,description,join_code,status,moderation,created_by)
        VALUES (?,?,?,?,?,?)""", (
        title, request.form.get('description',''),
        code, 'active',
        1 if request.form.get('moderation') else 0,
        session.get('user_id')))
    flash(f'Session created! Join code: {code}', 'success')
    return redirect(url_for('qa_dashboard'))

@app.route('/qa/<int:session_id>/close', methods=['POST'])
@events_required
def qa_close(session_id):
    s = query_db("SELECT * FROM qa_sessions WHERE id=?", [session_id], one=True)
    if not s or (s['created_by'] != session.get('user_id') and not is_super_admin()):
        flash('Access denied.', 'danger')
        return redirect(url_for('qa_dashboard'))
    execute_db("UPDATE qa_sessions SET status='closed',closed_at=CURRENT_TIMESTAMP WHERE id=?", [session_id])
    flash('Session closed.', 'info')
    return redirect(url_for('qa_dashboard'))

@app.route('/qa/<int:session_id>/reopen', methods=['POST'])
@events_required
def qa_reopen(session_id):
    s = query_db("SELECT * FROM qa_sessions WHERE id=?", [session_id], one=True)
    if not s or (s['created_by'] != session.get('user_id') and not is_super_admin()):
        flash('Access denied.', 'danger')
        return redirect(url_for('qa_dashboard'))
    execute_db("UPDATE qa_sessions SET status='active',closed_at=NULL WHERE id=?", [session_id])
    flash('Session reopened.', 'success')
    return redirect(url_for('qa_dashboard'))

@app.route('/qa/<int:session_id>/delete', methods=['POST'])
@events_required
def qa_delete(session_id):
    s = query_db("SELECT * FROM qa_sessions WHERE id=?", [session_id], one=True)
    if not s or (s['created_by'] != session.get('user_id') and not is_super_admin()):
        flash('Access denied.', 'danger')
        return redirect(url_for('qa_dashboard'))
    execute_db("DELETE FROM qa_sessions WHERE id=?", [session_id])
    flash('Session deleted.', 'info')
    return redirect(url_for('qa_dashboard'))

@app.route('/qa/<int:session_id>/manage')
@events_required
def qa_manage(session_id):
    """Host moderation view — approve, hide, feature, mark answered"""
    qa_s = query_db("SELECT * FROM qa_sessions WHERE id=?", [session_id], one=True)
    if not qa_s:
        flash('Session not found.', 'danger')
        return redirect(url_for('qa_dashboard'))
    if qa_s['created_by'] != session.get('user_id') and not is_super_admin():
        flash('Access denied.', 'danger')
        return redirect(url_for('qa_dashboard'))
    questions = query_db("""SELECT * FROM qa_questions WHERE session_id=?
        ORDER BY is_featured DESC, vote_count DESC, created_at ASC""", [session_id])
    return render_template('qa_manage.html', qa_s=qa_s, questions=questions)

@app.route('/qa/question/<int:q_id>/action', methods=['POST'])
@events_required
def qa_question_action(q_id):
    action = request.form.get('action')
    q = query_db("SELECT qq.*,qs.created_by FROM qa_questions qq JOIN qa_sessions qs ON qq.session_id=qs.id WHERE qq.id=?", [q_id], one=True)
    if not q:
        return jsonify({'error': 'Not found'}), 404
    if q['created_by'] != session.get('user_id') and not is_super_admin():
        return jsonify({'error': 'Access denied'}), 403
    if action == 'approve':
        execute_db("UPDATE qa_questions SET status='visible' WHERE id=?", [q_id])
    elif action == 'hide':
        execute_db("UPDATE qa_questions SET status='hidden',is_featured=0 WHERE id=?", [q_id])
    elif action == 'feature':
        # Unfeature all others first, then feature this one
        execute_db("UPDATE qa_questions SET is_featured=0 WHERE session_id=?", [q['session_id']])
        execute_db("UPDATE qa_questions SET is_featured=1,status='visible' WHERE id=?", [q_id])
    elif action == 'unfeature':
        execute_db("UPDATE qa_questions SET is_featured=0 WHERE id=?", [q_id])
    elif action == 'answered':
        execute_db("UPDATE qa_questions SET is_answered=1,is_featured=0 WHERE id=?", [q_id])
    elif action == 'delete':
        execute_db("DELETE FROM qa_questions WHERE id=?", [q_id])
    return jsonify({'ok': True})


# ── AUDIENCE: public join page (no login required) ──

@app.route('/qa/join', methods=['GET','POST'])
def qa_join_landing():
    """Public landing — enter join code"""
    if request.method == 'POST':
        code = request.form.get('code','').strip().upper()
        qa_s = query_db("SELECT * FROM qa_sessions WHERE join_code=?", [code], one=True)
        if not qa_s:
            flash('Session not found. Check the code and try again.', 'danger')
            return render_template('qa_join_landing.html')
        return redirect(url_for('qa_audience', code=code))
    return render_template('qa_join_landing.html')

@app.route('/qa/<code>')
def qa_audience(code):
    """Public audience view — submit questions, upvote"""
    qa_s = query_db("SELECT * FROM qa_sessions WHERE join_code=?", [code.upper()], one=True)
    if not qa_s:
        flash('Session not found.', 'danger')
        return render_template('qa_join_landing.html')
    questions = []
    if not qa_s['moderation']:
        questions = query_db("""SELECT id,question_text,vote_count,is_answered,is_featured
            FROM qa_questions WHERE session_id=? AND status='visible'
            ORDER BY is_featured DESC,vote_count DESC,created_at ASC""", [qa_s['id']])
    return render_template('qa_audience.html', qa_s=qa_s, questions=questions)

@app.route('/qa/<code>/submit', methods=['POST'])
@csrf.exempt  # public, anonymous-by-design submission via a join code --
              # there's no login session for a CSRF token to protect
def qa_submit(code):
    """Public question submission"""
    qa_s = query_db("SELECT * FROM qa_sessions WHERE join_code=?", [code.upper()], one=True)
    if not qa_s or qa_s['status'] != 'active':
        return jsonify({'error': 'Session is closed'}), 400
    text = request.form.get('question','').strip()
    if not text:
        return jsonify({'error': 'Question cannot be empty'}), 400
    if len(text) > 300:
        return jsonify({'error': 'Question too long (max 300 chars)'}), 400
    name   = request.form.get('name','').strip() or 'Anonymous'
    status = 'pending' if qa_s['moderation'] else 'visible'
    execute_db("""INSERT INTO qa_questions (session_id,question_text,submitter_name,status)
        VALUES (?,?,?,?)""", [qa_s['id'], text, name, status])
    return jsonify({'ok': True, 'moderated': bool(qa_s['moderation'])})

@app.route('/qa/<code>/questions')
def qa_questions_feed(code):
    """JSON feed — polled by audience and presenter screens"""
    qa_s = query_db("SELECT * FROM qa_sessions WHERE join_code=?", [code.upper()], one=True)
    if not qa_s:
        return jsonify([])
    questions = query_db("""SELECT id,question_text,vote_count,is_answered,is_featured,submitter_name
        FROM qa_questions WHERE session_id=? AND status='visible'
        ORDER BY is_featured DESC,vote_count DESC,created_at ASC""", [qa_s['id']])
    return jsonify([dict(q) for q in questions])

@app.route('/qa/<code>/vote', methods=['POST'])
@csrf.exempt  # anonymous audience voting, protected instead by the
              # UNIQUE(question_id, voter_token) constraint
def qa_vote(code):
    """Anonymous vote — tracked by browser token stored in cookie"""
    q_id  = request.json.get('question_id') if request.is_json else request.form.get('question_id')
    token = request.cookies.get('qa_voter_token')
    if not token:
        token = secrets.token_hex(16)
    q = query_db("SELECT qq.* FROM qa_questions qq JOIN qa_sessions qs ON qq.session_id=qs.id WHERE qq.id=? AND qs.join_code=?",
        [q_id, code.upper()], one=True)
    if not q:
        return jsonify({'error': 'Question not found'}), 404
    already = query_db("SELECT id FROM qa_votes WHERE question_id=? AND voter_token=?", [q_id, token], one=True)
    if already:
        # Toggle off
        execute_db("DELETE FROM qa_votes WHERE question_id=? AND voter_token=?", [q_id, token])
        execute_db("UPDATE qa_questions SET vote_count=MAX(0,vote_count-1) WHERE id=?", [q_id])
        voted = False
    else:
        execute_db("INSERT INTO qa_votes (question_id,voter_token) VALUES (?,?)", [q_id, token])
        execute_db("UPDATE qa_questions SET vote_count=vote_count+1 WHERE id=?", [q_id])
        voted = True
    new_count = query_db("SELECT vote_count FROM qa_questions WHERE id=?", [q_id], one=True)['vote_count']
    resp = jsonify({'voted': voted, 'count': new_count, 'question_id': q_id})
    resp.set_cookie('qa_voter_token', token, max_age=60*60*24*30, samesite='Lax')
    return resp


# ── PRESENTER: full-screen live board ──

@app.route('/qa/<code>/present')
def qa_present(code):
    """Full-screen presenter view — auto-refreshes live"""
    qa_s = query_db("SELECT * FROM qa_sessions WHERE join_code=?", [code.upper()], one=True)
    if not qa_s:
        flash('Session not found.', 'danger')
        return redirect(url_for('qa_join_landing'))
    return render_template('qa_present.html', qa_s=qa_s)

# ─────────────────────────────────────────────
# HOUSE FELLOWSHIP MODULE
# ─────────────────────────────────────────────

@app.route('/fellowship')
@login_required
def fellowship_index():
    if is_super_admin():
        fellowships = query_db("""SELECT hf.*,
            COUNT(DISTINCT fm.id) as member_count,
            COUNT(DISTINCT fe.id) as event_count
            FROM house_fellowships hf
            LEFT JOIN fellowship_members fm ON hf.id=fm.fellowship_id
            LEFT JOIN fellowship_events fe ON hf.id=fe.fellowship_id AND fe.event_date>=date('now')
            GROUP BY hf.id ORDER BY hf.name""")
        return render_template('fellowship_index.html', fellowships=fellowships, view='super_admin')
    else:
        # Member/leader: show only their fellowship
        my_fellowship = get_user_fellowship(session['user_id'])
        if not my_fellowship:
            flash('You are not assigned to a House Fellowship yet.', 'info')
            return render_template('fellowship_index.html', fellowships=[], view='member')
        return redirect(url_for('fellowship_detail', fellowship_id=my_fellowship['id']))


@app.route('/fellowship/new', methods=['GET', 'POST'])
@super_admin_required
def fellowship_new():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('Fellowship name is required.', 'danger')
            return render_template('fellowship_form.html', fellowship=None)
        try:
            execute_db("""INSERT INTO house_fellowships
                (name, description, location, meeting_day, meeting_time, created_by)
                VALUES (?,?,?,?,?,?)""", (
                name,
                request.form.get('description', '').strip(),
                request.form.get('location', '').strip(),
                request.form.get('meeting_day', ''),
                request.form.get('meeting_time', ''),
                session['user_id']))
            flash(f'"{name}" created successfully! ✅', 'success')
            return redirect(url_for('fellowship_index'))
        except Exception:
            flash('A fellowship with that name already exists.', 'danger')
    return render_template('fellowship_form.html', fellowship=None)


@app.route('/fellowship/<int:fellowship_id>')
@login_required
def fellowship_detail(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Fellowship not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    # Access check: super admin sees all; others only their own
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    members      = query_db("""SELECT fm.*, m.first_name, m.last_name, m.email, m.phone, m.voice_part
        FROM fellowship_members fm JOIN members m ON fm.member_id=m.id
        WHERE fm.fellowship_id=? ORDER BY fm.role DESC, m.last_name""", [fellowship_id])
    announcements = query_db("""SELECT fa.*, u.first_name||' '||u.last_name as author
        FROM fellowship_announcements fa LEFT JOIN users u ON fa.created_by=u.id
        WHERE fa.fellowship_id=? ORDER BY fa.created_at DESC LIMIT 5""", [fellowship_id])
    prayer_requests = query_db("""SELECT fpr.*, u.first_name||' '||u.last_name as author
        FROM fellowship_prayer_requests fpr LEFT JOIN users u ON fpr.submitted_by=u.id
        WHERE fpr.fellowship_id=? AND fpr.is_answered=0 ORDER BY fpr.created_at DESC""", [fellowship_id])
    upcoming_events = query_db("""SELECT * FROM fellowship_events
        WHERE fellowship_id=? AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5""", [fellowship_id])
    recent_sessions = query_db("""SELECT fas.*,
        COUNT(far.id) as total, SUM(CASE WHEN far.status='present' THEN 1 ELSE 0 END) as present_count
        FROM fellowship_attendance_sessions fas
        LEFT JOIN fellowship_attendance_records far ON fas.id=far.session_id
        WHERE fas.fellowship_id=? GROUP BY fas.id ORDER BY fas.session_date DESC LIMIT 5""", [fellowship_id])
    # Check if current user is leader of this fellowship
    my_role = None
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if my:
            my_role = my['fm_role']
    return render_template('fellowship_detail.html',
        hf=hf, members=members, announcements=announcements,
        prayer_requests=prayer_requests, upcoming_events=upcoming_events,
        recent_sessions=recent_sessions, my_role=my_role)


@app.route('/fellowship/<int:fellowship_id>/edit', methods=['GET', 'POST'])
@super_admin_required
def fellowship_edit(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if request.method == 'POST':
        execute_db("""UPDATE house_fellowships SET name=?, description=?, location=?,
            meeting_day=?, meeting_time=?, is_active=? WHERE id=?""", (
            request.form.get('name'), request.form.get('description'),
            request.form.get('location'), request.form.get('meeting_day'),
            request.form.get('meeting_time'),
            1 if request.form.get('is_active') else 0, fellowship_id))
        flash('Fellowship updated!', 'success')
        return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))
    return render_template('fellowship_form.html', fellowship=hf)


@app.route('/fellowship/<int:fellowship_id>/members/add', methods=['POST'])
@login_required
def fellowship_add_member(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Fellowship not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))
    member_id = request.form.get('member_id')
    role      = request.form.get('role', 'member')
    try:
        execute_db("INSERT INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,?)",
            (fellowship_id, member_id, role))
        flash('Member added to fellowship! ✅', 'success')
    except Exception:
        flash('This member is already assigned to a fellowship.', 'warning')
    return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))


@app.route('/fellowship/<int:fellowship_id>/members/<int:fm_id>/remove', methods=['POST'])
@login_required
def fellowship_remove_member(fellowship_id, fm_id):
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))
    execute_db("DELETE FROM fellowship_members WHERE id=? AND fellowship_id=?", [fm_id, fellowship_id])
    flash('Member removed from fellowship.', 'info')
    return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))


@app.route('/fellowship/<int:fellowship_id>/members/<int:fm_id>/role', methods=['POST'])
@login_required
def fellowship_change_role(fellowship_id, fm_id):
    if not is_super_admin():
        flash('Access denied.', 'danger')
        return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))
    new_role = request.form.get('role', 'member')
    execute_db("UPDATE fellowship_members SET role=? WHERE id=? AND fellowship_id=?",
        [new_role, fm_id, fellowship_id])
    audit('FELLOWSHIP_ROLE_CHANGED', 'fellowship_member', None, None, f'Role changed')
    flash('Role updated!', 'success')
    return redirect(url_for('fellowship_detail', fellowship_id=fellowship_id))


# ── Announcements ──

@app.route('/fellowship/<int:fellowship_id>/announcements', methods=['GET', 'POST'])
@login_required
def fellowship_announcements(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        body  = request.form.get('body', '').strip()
        if title and body:
            execute_db("""INSERT INTO fellowship_announcements
                (fellowship_id, title, body, created_by) VALUES (?,?,?,?)""",
                (fellowship_id, title, body, session['user_id']))
            flash('Announcement posted! ✅', 'success')
        else:
            flash('Title and body are required.', 'danger')
        return redirect(url_for('fellowship_announcements', fellowship_id=fellowship_id))
    announcements = query_db("""SELECT fa.*, u.first_name||' '||u.last_name as author
        FROM fellowship_announcements fa LEFT JOIN users u ON fa.created_by=u.id
        WHERE fa.fellowship_id=? ORDER BY fa.created_at DESC""", [fellowship_id])
    return render_template('fellowship_announcements.html', hf=hf, announcements=announcements)


@app.route('/fellowship/<int:fellowship_id>/announcements/<int:ann_id>/delete', methods=['POST'])
@login_required
def fellowship_delete_announcement(fellowship_id, ann_id):
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_announcements', fellowship_id=fellowship_id))
    execute_db("DELETE FROM fellowship_announcements WHERE id=? AND fellowship_id=?", [ann_id, fellowship_id])
    flash('Announcement deleted.', 'info')
    return redirect(url_for('fellowship_announcements', fellowship_id=fellowship_id))


# ── Prayer Requests ──

@app.route('/fellowship/<int:fellowship_id>/prayer', methods=['GET', 'POST'])
@login_required
def fellowship_prayer(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    if request.method == 'POST':
        text = request.form.get('request_text', '').strip()
        name = request.form.get('submitter_name', '').strip() or session.get('name', 'Anonymous')
        if text:
            execute_db("""INSERT INTO fellowship_prayer_requests
                (fellowship_id, request_text, submitted_by, submitter_name, is_private)
                VALUES (?,?,?,?,?)""",
                (fellowship_id, text, session['user_id'], name,
                 1 if request.form.get('is_private') else 0))
            flash('Prayer request submitted. 🙏', 'success')
        return redirect(url_for('fellowship_prayer', fellowship_id=fellowship_id))
    active   = query_db("""SELECT fpr.*, u.first_name||' '||u.last_name as author
        FROM fellowship_prayer_requests fpr LEFT JOIN users u ON fpr.submitted_by=u.id
        WHERE fpr.fellowship_id=? AND fpr.is_answered=0 ORDER BY fpr.created_at DESC""", [fellowship_id])
    answered = query_db("""SELECT fpr.*, u.first_name||' '||u.last_name as author
        FROM fellowship_prayer_requests fpr LEFT JOIN users u ON fpr.submitted_by=u.id
        WHERE fpr.fellowship_id=? AND fpr.is_answered=1 ORDER BY fpr.created_at DESC LIMIT 10""", [fellowship_id])
    return render_template('fellowship_prayer.html', hf=hf, active=active, answered=answered)


@app.route('/fellowship/<int:fellowship_id>/prayer/<int:pr_id>/answered', methods=['POST'])
@login_required
def fellowship_prayer_answered(fellowship_id, pr_id):
    if not fellowship_access(fellowship_id, leader_only=True):
        flash('Access denied.', 'danger')
        return redirect(url_for('fellowship_index'))
    execute_db("UPDATE fellowship_prayer_requests SET is_answered=1 WHERE id=? AND fellowship_id=?",
        [pr_id, fellowship_id])
    flash('Marked as answered! 🙌 Praise God!', 'success')
    return redirect(url_for('fellowship_prayer', fellowship_id=fellowship_id))


# ── Attendance ──

@app.route('/fellowship/<int:fellowship_id>/attendance')
@login_required
def fellowship_attendance(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    sessions = query_db("""SELECT fas.*,
        COUNT(far.id) as total,
        SUM(CASE WHEN far.status='present' THEN 1 ELSE 0 END) as present_count
        FROM fellowship_attendance_sessions fas
        LEFT JOIN fellowship_attendance_records far ON fas.id=far.session_id
        WHERE fas.fellowship_id=? GROUP BY fas.id ORDER BY fas.session_date DESC""", [fellowship_id])
    members = query_db("""SELECT fm.*, m.first_name, m.last_name FROM fellowship_members fm
        JOIN members m ON fm.member_id=m.id WHERE fm.fellowship_id=? ORDER BY m.last_name""", [fellowship_id])
    return render_template('fellowship_attendance.html', hf=hf, sessions=sessions, members=members)


@app.route('/fellowship/<int:fellowship_id>/attendance/new', methods=['POST'])
@login_required
def fellowship_attendance_new(fellowship_id):
    if not fellowship_access(fellowship_id):
        flash('Access denied.', 'danger')
        return redirect(url_for('fellowship_index'))
    session_date = request.form.get('session_date', date.today().isoformat())
    session_type = request.form.get('session_type', 'Regular Meeting')
    notes        = request.form.get('notes', '')
    sess_id = execute_db_get_id("""INSERT INTO fellowship_attendance_sessions
        (fellowship_id, session_date, session_type, notes, created_by) VALUES (?,?,?,?,?)""",
        (fellowship_id, session_date, session_type, notes, session['user_id']))
    # Record statuses for each member
    members = query_db("SELECT member_id FROM fellowship_members WHERE fellowship_id=?", [fellowship_id])
    for m in members:
        status = request.form.get(f"status_{m['member_id']}", 'absent')
        execute_db("INSERT OR IGNORE INTO fellowship_attendance_records (session_id, member_id, status) VALUES (?,?,?)",
            (sess_id, m['member_id'], status))
    flash('Attendance recorded! ✅', 'success')
    return redirect(url_for('fellowship_attendance', fellowship_id=fellowship_id))


# ── Events ──

@app.route('/fellowship/<int:fellowship_id>/events', methods=['GET', 'POST'])
@login_required
def fellowship_events(fellowship_id):
    hf = query_db("SELECT * FROM house_fellowships WHERE id=?", [fellowship_id], one=True)
    if not hf:
        flash('Not found.', 'danger')
        return redirect(url_for('fellowship_index'))
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        if not my or my['id'] != fellowship_id:
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    if request.method == 'POST':
        execute_db("""INSERT INTO fellowship_events
            (fellowship_id, title, event_date, start_time, location, description, created_by)
            VALUES (?,?,?,?,?,?,?)""", (
            fellowship_id,
            request.form.get('title'),
            request.form.get('event_date'),
            request.form.get('start_time', ''),
            request.form.get('location', ''),
            request.form.get('description', ''),
            session['user_id']))
        flash('Event added! ✅', 'success')
        return redirect(url_for('fellowship_events', fellowship_id=fellowship_id))
    upcoming = query_db("""SELECT * FROM fellowship_events WHERE fellowship_id=? AND event_date>=date('now')
        ORDER BY event_date ASC""", [fellowship_id])
    past = query_db("""SELECT * FROM fellowship_events WHERE fellowship_id=? AND event_date<date('now')
        ORDER BY event_date DESC LIMIT 10""", [fellowship_id])
    return render_template('fellowship_events.html', hf=hf, upcoming=upcoming, past=past)


@app.route('/fellowship/<int:fellowship_id>/events/<int:event_id>/delete', methods=['POST'])
@login_required
def fellowship_delete_event(fellowship_id, event_id):
    if not fellowship_access(fellowship_id):
        flash('Access denied.', 'danger')
        return redirect(url_for('fellowship_index'))
    execute_db("DELETE FROM fellowship_events WHERE id=? AND fellowship_id=?", [event_id, fellowship_id])
    flash('Event removed.', 'info')
    return redirect(url_for('fellowship_events', fellowship_id=fellowship_id))


# ─────────────────────────────────────────────
# FELLOWSHIP TRANSFER REQUESTS
# ─────────────────────────────────────────────

@app.route('/fellowship/transfer/request', methods=['POST'])
@login_required
def fellowship_transfer_request():
    """Member submits a transfer request"""
    user = get_current_user()
    member = query_db('SELECT * FROM members WHERE user_id=?', [user['id']], one=True)
    if not member:
        flash('No member profile found.', 'danger')
        return redirect(url_for('member_portal'))
    # Only one pending request allowed
    existing = query_db(
        "SELECT id FROM fellowship_transfer_requests WHERE member_id=? AND status='pending'",
        [member['id']], one=True)
    if existing:
        flash('You already have a pending transfer request. Cancel it before submitting a new one.', 'warning')
        return redirect(url_for('member_portal'))
    to_id  = request.form.get('to_fellowship_id')
    reason = request.form.get('reason', '').strip()
    # Get current fellowship
    current = query_db(
        'SELECT fellowship_id FROM fellowship_members WHERE member_id=?',
        [member['id']], one=True)
    from_id = current['fellowship_id'] if current else None
    if str(to_id) == str(from_id):
        flash('You are already in that fellowship.', 'warning')
        return redirect(url_for('member_portal'))
    execute_db(
        'INSERT INTO fellowship_transfer_requests (member_id, from_fellowship_id, to_fellowship_id, reason) VALUES (?,?,?,?)',
        [member['id'], from_id, to_id, reason])
    flash('Request submitted! A leader or admin will review it shortly. 🙏', 'success')
    return redirect(url_for('member_portal'))


@app.route('/fellowship/transfer/<int:req_id>/cancel', methods=['POST'])
@login_required
def fellowship_transfer_cancel(req_id):
    """Member cancels their own pending request"""
    user = get_current_user()
    member = query_db('SELECT * FROM members WHERE user_id=?', [user['id']], one=True)
    req = query_db('SELECT * FROM fellowship_transfer_requests WHERE id=?', [req_id], one=True)
    if not req or not member or req['member_id'] != member['id']:
        flash('Request not found.', 'danger')
        return redirect(url_for('member_portal'))
    if req['status'] != 'pending':
        flash('Only pending requests can be cancelled.', 'warning')
        return redirect(url_for('member_portal'))
    execute_db("UPDATE fellowship_transfer_requests SET status='cancelled' WHERE id=?", [req_id])
    flash('Transfer request cancelled.', 'info')
    return redirect(url_for('member_portal'))


@app.route('/fellowship/transfer/<int:req_id>/approve', methods=['POST'])
@login_required
def fellowship_transfer_approve(req_id):
    """Leader or admin approves a transfer request"""
    if not is_super_admin():
        # Check if user is a fellowship leader of the destination fellowship
        user = get_current_user()
        my = get_user_fellowship(user['id'])
        req_check = query_db('SELECT * FROM fellowship_transfer_requests WHERE id=?', [req_id], one=True)
        if not my or not req_check or my['id'] != req_check['to_fellowship_id'] or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    req = query_db('SELECT * FROM fellowship_transfer_requests WHERE id=?', [req_id], one=True)
    if not req or req['status'] != 'pending':
        flash('Request not found or already processed.', 'warning')
        return redirect(url_for('fellowship_transfer_list'))
    # Move member: remove from old, add to new
    execute_db('DELETE FROM fellowship_members WHERE member_id=?', [req['member_id']])
    execute_db(
        "INSERT OR REPLACE INTO fellowship_members (fellowship_id, member_id, role) VALUES (?,?,'member')",
        [req['to_fellowship_id'], req['member_id']])
    execute_db(
        "UPDATE fellowship_transfer_requests SET status='approved', reviewed_by=?, reviewed_at=datetime('now') WHERE id=?",
        [session['user_id'], req_id])
    audit('FELLOWSHIP_TRANSFER_APPROVED', 'fellowship_transfer', req_id)
    flash('Transfer approved! Member has been moved. ✅', 'success')
    return redirect(url_for('fellowship_transfer_list'))


@app.route('/fellowship/transfer/<int:req_id>/decline', methods=['POST'])
@login_required
def fellowship_transfer_decline(req_id):
    """Leader or admin declines a transfer request"""
    if not is_super_admin():
        my = get_user_fellowship(session['user_id'])
        req_check = query_db('SELECT * FROM fellowship_transfer_requests WHERE id=?', [req_id], one=True)
        if not my or not req_check or my['id'] != req_check['to_fellowship_id'] or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
    execute_db(
        "UPDATE fellowship_transfer_requests SET status='declined', reviewed_by=?, reviewed_at=datetime('now') WHERE id=?",
        [session['user_id'], req_id])
    flash('Transfer request declined.', 'info')
    return redirect(url_for('fellowship_transfer_list'))


@app.route('/fellowship/transfers')
@login_required
def fellowship_transfer_list():
    """Admin/leader view of all transfer requests"""
    if is_super_admin():
        requests = query_db("""SELECT ftr.*,
            m.first_name||' '||m.last_name as member_name,
            hf_from.name as from_name, hf_to.name as to_name,
            u.first_name||' '||u.last_name as reviewer_name
            FROM fellowship_transfer_requests ftr
            JOIN members m ON ftr.member_id=m.id
            LEFT JOIN house_fellowships hf_from ON ftr.from_fellowship_id=hf_from.id
            LEFT JOIN house_fellowships hf_to ON ftr.to_fellowship_id=hf_to.id
            LEFT JOIN users u ON ftr.reviewed_by=u.id
            ORDER BY ftr.created_at DESC""")
    else:
        # Leader sees only requests for their fellowship
        my = get_user_fellowship(session['user_id'])
        if not my or my['fm_role'] != 'leader':
            flash('Access denied.', 'danger')
            return redirect(url_for('fellowship_index'))
        requests = query_db("""SELECT ftr.*,
            m.first_name||' '||m.last_name as member_name,
            hf_from.name as from_name, hf_to.name as to_name,
            u.first_name||' '||u.last_name as reviewer_name
            FROM fellowship_transfer_requests ftr
            JOIN members m ON ftr.member_id=m.id
            LEFT JOIN house_fellowships hf_from ON ftr.from_fellowship_id=hf_from.id
            LEFT JOIN house_fellowships hf_to ON ftr.to_fellowship_id=hf_to.id
            LEFT JOIN users u ON ftr.reviewed_by=u.id
            WHERE ftr.to_fellowship_id=?
            ORDER BY ftr.created_at DESC""", [my['id']])
    return render_template('fellowship_transfers.html', requests=requests)


# ─────────────────────────────────────────────
# CHURCH SETTINGS
# ─────────────────────────────────────────────

@app.route('/admin/settings', methods=['GET', 'POST'])
@super_admin_required
def church_settings_page():
    if request.method == 'POST':
        execute_db("""UPDATE church_settings SET
            org_name=?, org_address=?, org_city=?, cra_number=?,
            admin_email=?, website=?, phone=?, service_times=?,
            facebook_url=?, instagram_url=?, youtube_url=?, updated_at=datetime('now')
            WHERE id=1""", [
            request.form.get('org_name','').strip(),
            request.form.get('org_address','').strip(),
            request.form.get('org_city','').strip(),
            request.form.get('cra_number','').strip(),
            request.form.get('admin_email','').strip(),
            request.form.get('website','').strip(),
            request.form.get('phone','').strip(),
            request.form.get('service_times','').strip(),
            request.form.get('facebook_url','').strip(),
            request.form.get('instagram_url','').strip(),
            request.form.get('youtube_url','').strip(),
        ])
        audit('SETTINGS_UPDATED', 'church_settings')
        flash('Church settings updated! ✅', 'success')
        return redirect(url_for('church_settings_page'))
    settings = get_church_settings()
    return render_template('church_settings.html', settings=settings)


# ─────────────────────────────────────────────
# PUBLIC CONTACT PAGE -- no login required
# ─────────────────────────────────────────────

@app.route('/calendar')
def public_calendar():
    """Public, read-only events list -- no login. The existing /events page
    stays exactly as-is (login_required, with admin create/edit/delete
    controls); this is a separate, stripped-down view for visitors and the
    public app shell, reusing the same query."""
    upcoming = query_db("SELECT * FROM events WHERE event_date>=date('now') ORDER BY event_date ASC")
    settings = get_church_settings()
    return render_template('events_public.html', upcoming=upcoming, settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/updates')
def public_updates():
    """Public, read-only announcements/news feed -- no login. Mirrors
    /news's query (published posts only) but with none of the admin
    posting/commenting controls."""
    posts = query_db("""SELECT np.*,u.first_name,u.last_name FROM news_posts np
        LEFT JOIN users u ON np.created_by=u.id WHERE np.is_published=1
        ORDER BY np.pinned DESC,np.created_at DESC LIMIT 30""")
    settings = get_church_settings()
    return render_template('news_public.html', posts=posts, settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries')
def ministries_page():
    """Public ministries overview -- no login. Links out to the ministries
    that have their own dedicated page (Zoe Young Adults) and gives the
    rest a short description for now."""
    settings = get_church_settings()
    from blueprints.departments import active_departments
    return render_template('ministries.html', settings=settings, departments=active_departments(),
                            is_logged_in=('user_id' in session))


@app.route('/young-adults')
def young_adults_page():
    """Old URL for the Zoe page. Kept so existing links, bookmarks and shared
    posts keep working -- permanently redirects to the page's new home inside
    Ministries."""
    return redirect(url_for('zoe_page'), code=301)


@app.route('/ministries/zoe-young-adults')
def zoe_page():
    """Public: Zoe Young Adults ministry page -- no login required, same
    reasoning as /contact. Admins tag a normal event 'Zoe Young Adults' in
    the Event Type field, or a news post 'zoe' in its category, and it
    shows up here automatically -- no separate admin screen needed."""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type='Zoe Young Adults' AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5")
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='zoe' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('zoe.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries/teenagers')
def teenagers_page():
    """Public: Teenagers' Ministry page -- same pattern as /ministries/zoe-young-adults.
    Admins tag an event 'Teenagers\' Ministry' in Event Type, or a news
    post 'teens' in its category, and it shows up here automatically."""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type=? AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5",
        ["Teenagers' Ministry"])
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='teens' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('ministry_teenagers.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries/men-of-valour')
def men_of_valour_page():
    """Public: Men of Valour ministry page -- same pattern as /ministries/zoe-young-adults."""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type='Men of Valour' AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5")
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='valour' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('ministry_men_of_valour.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries/blessed-women')
def blessed_women_page():
    """Public: Blessed Women ministry page (formerly Women of Zion) -- same pattern as /ministries/zoe-young-adults."""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type='Blessed Women' AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5")
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='blessedwomen' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('ministry_blessed_women.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries/women-of-zion')
def women_of_zion_page():
    """The ministry was renamed Blessed Women; the old address keeps working."""
    return redirect(url_for('blessed_women_page'), code=301)


@app.route('/ministries/prayer-band')
def prayer_band_page():
    """Public: Prayer Band ministry page -- same pattern as /ministries/zoe-young-adults."""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type='Prayer Band' AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5")
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='prayerband' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('ministry_prayer_band.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/ministries/children')
def children_ministry_page():
    """Public: Children's Ministry page -- same pattern as /ministries/zoe-young-adults.
    Admins tag an event "Children's Ministry" in Event Type, or a news post
    'children' in its category, and it shows up here automatically.
    (Check-in / check-out itself is the staff-only tool under /children.)"""
    upcoming = query_db(
        "SELECT * FROM events WHERE event_type=? AND event_date>=date('now') ORDER BY event_date ASC LIMIT 5",
        ["Children's Ministry"])
    posts = query_db(
        "SELECT * FROM news_posts WHERE category='children' AND is_published=1 ORDER BY created_at DESC LIMIT 5")
    settings = get_church_settings()
    return render_template('ministry_children.html', upcoming=upcoming, posts=posts,
                            settings=settings,
                            is_logged_in=('user_id' in session))


@app.errorhandler(413)
def _too_large(e):
    flash('That file is too large. Class manuals can be up to 15 MB.', 'danger')
    return redirect(safe_back(url_for('dashboard')))


@app.route('/privacy')
def privacy_page():
    """Public privacy policy -- required for both app store listings."""
    settings = get_church_settings()
    return render_template('privacy.html', settings=settings,
                            is_logged_in=('user_id' in session))


@app.route('/contact')
def contact_page():
    """Public Contact Us page. Anyone can view it, logged in or not --
    visitors deciding whether to attend a service shouldn't need an
    account first. Pulls everything from church_settings so a super
    admin only ever has to update it in one place (Settings)."""
    from blueprints.schedule import schedule_groups
    settings = get_church_settings()
    return render_template('contact.html', settings=settings, schedule=schedule_groups(),
                            is_logged_in=('user_id' in session))


# ─────────────────────────────────────────────
# CONTACT PAGE FAQ BOT
#
# v1 is a simple keyword-matched FAQ, by design (see QA feedback thread).
# answer_faq_question() is the ONE place that decides what to say back --
# everything else (the /api/faq-bot route, the widget's fetch call, the
# faq_entries table) is just plumbing around it. To upgrade to an
# AI-powered bot later, swap the body of this function for a model call
# that's given the same `message` string and the same church_settings /
# faq_entries context, and keep returning a plain answer string. Nothing
# else needs to change.
# ─────────────────────────────────────────────

def answer_faq_question(message):
    """Return a plain-text answer for a visitor's typed question.

    Checks a small set of "live" intents first (service time, address,
    phone, email) so those never go stale even if the wording in
    faq_entries drifts -- they're always pulled straight from Church
    Settings. Everything else is matched against the admin-editable
    faq_entries table by simple keyword overlap. Falls back to a
    friendly "ask a human" message if nothing matches well.
    """
    msg = (message or '').strip().lower()
    if not msg:
        return "Go ahead and type your question and I'll do my best to help!"

    settings = get_church_settings()

    def has_any(*words):
        return any(w in msg for w in words)

    # ── Live intents, answered straight from Church Settings ──
    if has_any('service time', 'what time', 'when is service', 'when do you meet',
               'sunday service', 'service start', 'what time is church'):
        from blueprints.schedule import schedule_as_text
        sched = schedule_as_text()
        if sched:
            return f"Here's our weekly schedule:\n{sched}\nLooking for a ministry meeting time instead? Check that ministry's page under Ministries."
        if settings.get('service_times') if hasattr(settings, 'get') else settings['service_times']:
            return f"Our main service time is: {settings['service_times']}. Looking for a ministry meeting time instead? Check that ministry's page under Ministries."
        return "We haven't published our main service time here yet -- please reach out using the Phone or Email on this page and we'll let you know."

    if has_any('address', 'located', 'location', 'where are you', 'where is', 'directions'):
        if settings['org_address']:
            return f"You'll find us at {settings['org_address']}. Tap \"Get directions\" on this page for directions."
        return "Our address isn't published here yet -- please reach out using the Phone or Email on this page."

    if has_any('phone', 'call you', 'phone number'):
        if settings['phone']:
            return f"You can call us at {settings['phone']}."
        return "We haven't published a phone number yet -- please reach out by email instead."

    if has_any('email', 'e-mail'):
        if settings['admin_email']:
            return f"You can reach us by email at {settings['admin_email']}."
        return "We haven't published an email address yet -- please use the Phone number on this page."

    # ── Admin-editable FAQ table, matched by keyword overlap ──
    msg_words = set(w.strip('?.,!') for w in msg.split() if len(w.strip('?.,!')) > 2)
    best_entry, best_score = None, 0
    for entry in query_db("SELECT * FROM faq_entries WHERE is_active=1 ORDER BY display_order ASC"):
        entry_words = set((entry['keywords'] or '').lower().split())
        entry_words |= set(w.strip('?.,!') for w in entry['question'].lower().split() if len(w.strip('?.,!')) > 2)
        score = len(msg_words & entry_words)
        if score > best_score:
            best_entry, best_score = entry, score

    if best_entry and best_score > 0:
        return best_entry['answer']

    return ("I'm not sure I have an answer for that yet. Try asking about membership, "
            "House Fellowships, giving, choir, ministries, or your password -- or reach out "
            "using the Phone or Email on this page and a real person will help.")


@app.route('/api/faq-bot', methods=['POST'])
@csrf.exempt  # called via fetch() from the public Contact Us page -- there's
              # no login session for a CSRF token to protect; rate-limited
              # below instead to prevent abuse.
@limiter.limit("20 per minute")
def faq_bot():
    data = request.get_json(silent=True) or {}
    message = (data.get('message') or request.form.get('message') or '')[:300]
    answer = answer_faq_question(message)
    return jsonify({'answer': answer})


@app.route('/admin/faq')
@content_required
def faq_admin():
    """Manage the Contact Page FAQ bot's canned Q&A entries."""
    entries = query_db("SELECT * FROM faq_entries ORDER BY display_order ASC, id ASC")
    return render_template('faq_admin.html', entries=entries)


@app.route('/admin/faq/add', methods=['POST'])
@content_required
def faq_add():
    question = request.form.get('question','').strip()
    answer   = request.form.get('answer','').strip()
    keywords = request.form.get('keywords','').strip()
    order    = request.form.get('display_order','0').strip() or '0'
    if not question or not answer:
        flash('Question and answer are both required.','danger')
        return redirect(url_for('faq_admin'))
    execute_db("INSERT INTO faq_entries (question,answer,keywords,display_order) VALUES (?,?,?,?)",
               [question, answer, keywords, int(order)])
    flash('FAQ added.','success')
    return redirect(url_for('faq_admin'))


@app.route('/admin/faq/<int:faq_id>/edit', methods=['POST'])
@content_required
def faq_edit(faq_id):
    question = request.form.get('question','').strip()
    answer   = request.form.get('answer','').strip()
    keywords = request.form.get('keywords','').strip()
    order    = request.form.get('display_order','0').strip() or '0'
    if not question or not answer:
        flash('Question and answer are both required.','danger')
        return redirect(url_for('faq_admin'))
    execute_db("UPDATE faq_entries SET question=?, answer=?, keywords=?, display_order=? WHERE id=?",
               [question, answer, keywords, int(order), faq_id])
    flash('FAQ updated.','success')
    return redirect(url_for('faq_admin'))


@app.route('/admin/faq/<int:faq_id>/toggle', methods=['POST'])
@content_required
def faq_toggle(faq_id):
    entry = query_db("SELECT * FROM faq_entries WHERE id=?", [faq_id], one=True)
    if entry:
        execute_db("UPDATE faq_entries SET is_active=? WHERE id=?", [0 if entry['is_active'] else 1, faq_id])
    return redirect(url_for('faq_admin'))


@app.route('/admin/faq/<int:faq_id>/delete', methods=['POST'])
@content_required
def faq_delete(faq_id):
    execute_db("DELETE FROM faq_entries WHERE id=?", [faq_id])
    flash('FAQ removed.','success')
    return redirect(url_for('faq_admin'))


@app.route('/admin/change-password', methods=['POST'])
@super_admin_required
def admin_change_own_password():
    """Super admin changes their own password from the settings page"""
    current = request.form.get('current_password', '')
    new_pw  = request.form.get('new_password', '')
    confirm = request.form.get('confirm_password', '')
    user    = get_current_user()
    problem = validate_new_password(new_pw, user['email'])
    if not verify_password(user['password_hash'], current):
        flash('Current password is incorrect.', 'danger')
    elif problem:
        flash(problem, 'danger')
    elif new_pw != confirm:
        flash('New passwords do not match.', 'danger')
    else:
        set_password(session['user_id'], new_pw, keep_session=True)
        audit('PASSWORD_CHANGED', 'user', session.get('user_id'), 'Admin password change')
        session.pop('force_password_change', None)
        flash('Password updated successfully! ✅', 'success')
    return redirect(url_for('church_settings_page'))


# ─────────────────────────────────────────────
# AUDIT LOG
# ─────────────────────────────────────────────

@app.route('/admin/audit')
@super_admin_required
def audit_log_page():
    page     = int(request.args.get('page', 1))
    per_page = 50
    offset   = (page - 1) * per_page
    action_filter = request.args.get('action', '')
    user_filter   = request.args.get('user', '')

    q      = "SELECT * FROM audit_log WHERE 1=1"
    params = []
    if action_filter:
        q += " AND action=?"; params.append(action_filter)
    if user_filter:
        q += " AND (user_name LIKE ? OR CAST(user_id AS TEXT)=?)";
        params += [f'%{user_filter}%', user_filter]

    total  = query_db(f"SELECT COUNT(*) as c FROM audit_log WHERE 1=1" +
        (" AND action=?" if action_filter else "") +
        (" AND (user_name LIKE ? OR CAST(user_id AS TEXT)=?)" if user_filter else ""),
        ([action_filter] if action_filter else []) + ([f'%{user_filter}%', user_filter] if user_filter else []),
        one=True)['c']

    logs   = query_db(q + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
        params + [per_page, offset])
    actions = query_db("SELECT DISTINCT action FROM audit_log ORDER BY action")
    pages  = (total + per_page - 1) // per_page

    return render_template('audit_log.html', logs=logs, page=page, pages=pages,
        total=total, action_filter=action_filter, user_filter=user_filter,
        actions=actions)


# ─────────── CHILDREN'S MINISTRY (Phase 6) ───────────
# Scope: Sunday check-in/check-out across multiple classes. Checkout is
# verified for now by staff visually confirming the pickup person against
# each child's approved guardian list (a dropdown, not free text) -- a
# pickup_code is generated at check-in and stored so a stricter "must match
# the code" mode can be turned on later without a schema change.

def _generate_pickup_code():
    import random
    return f"{random.randint(0, 9999):04d}"

@app.route('/children')
@children_required
def children_index():
    classes = query_db("""SELECT c.*,
        (SELECT COUNT(*) FROM children WHERE class_id=c.id AND status='active') as child_count,
        (SELECT COUNT(*) FROM children_checkins WHERE class_id=c.id AND session_date=date('now') AND checked_out_at IS NULL) as checked_in_now
        FROM children_classes c WHERE c.is_active=1 ORDER BY c.name""")
    total_children = query_db("SELECT COUNT(*) as c FROM children WHERE status='active'", one=True)['c']
    checked_in_today = query_db("SELECT COUNT(*) as c FROM children_checkins WHERE session_date=date('now')", one=True)['c']
    return render_template('children_index.html', classes=classes,
        total_children=total_children, checked_in_today=checked_in_today)

@app.route('/children/classes/new', methods=['POST'])
@children_required
def add_children_class():
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Class name is required.', 'danger')
        return redirect(url_for('children_index'))
    execute_db("INSERT INTO children_classes (name, age_range, leader_name) VALUES (?,?,?)",
        [name, request.form.get('age_range'), request.form.get('leader_name')])
    audit('create_children_class', 'children_class', None, name)
    flash(f'Class "{name}" created.', 'success')
    return redirect(url_for('children_index'))

@app.route('/children/classes/<int:class_id>/delete', methods=['POST'])
@children_required
def delete_children_class(class_id):
    cls = query_db("SELECT * FROM children_classes WHERE id=?", [class_id], one=True)
    if cls:
        execute_db("UPDATE children_classes SET is_active=0 WHERE id=?", [class_id])
        audit('deactivate_children_class', 'children_class', class_id, cls['name'])
        flash(f'Class "{cls["name"]}" deactivated.', 'success')
    return redirect(url_for('children_index'))

@app.route('/children/classes/<int:class_id>')
@children_required
def children_class_detail(class_id):
    cls = query_db("SELECT * FROM children_classes WHERE id=?", [class_id], one=True)
    if not cls:
        flash('Class not found.', 'danger')
        return redirect(url_for('children_index'))

    roster = query_db("""SELECT * FROM children WHERE class_id=? AND status='active'
        ORDER BY last_name, first_name""", [class_id])

    # Today's check-ins for this class, keyed by child_id for easy lookup in
    # the template (who's checked in, who's already been picked up).
    todays_checkins = query_db("""SELECT * FROM children_checkins
        WHERE class_id=? AND session_date=date('now')""", [class_id])
    checkins_by_child = {c['child_id']: dict(c) for c in todays_checkins}

    # Approved guardians per child, for the checkout dropdown.
    guardians_by_child = {}
    for child in roster:
        gs = query_db("""SELECT g.* FROM guardians g
            JOIN child_guardians cg ON cg.guardian_id=g.id
            WHERE cg.child_id=? ORDER BY cg.is_primary DESC, g.last_name""", [child['id']])
        guardians_by_child[child['id']] = gs

    return render_template('children_class_detail.html', cls=cls, roster=roster,
        checkins_by_child=checkins_by_child, guardians_by_child=guardians_by_child)

@app.route('/children/classes/<int:class_id>/checkin', methods=['POST'])
@children_required
def children_checkin(class_id):
    child_id = request.form.get('child_id')
    dropoff_guardian_id = request.form.get('dropoff_guardian_id') or None
    child = query_db("SELECT * FROM children WHERE id=?", [child_id], one=True)
    if not child:
        flash('Child not found.', 'danger')
        return redirect(url_for('children_class_detail', class_id=class_id))

    existing = query_db("""SELECT id FROM children_checkins
        WHERE child_id=? AND session_date=date('now')""", [child_id], one=True)
    if existing:
        flash(f'{child["first_name"]} is already checked in today.', 'warning')
        return redirect(url_for('children_class_detail', class_id=class_id))

    code = _generate_pickup_code()
    execute_db("""INSERT INTO children_checkins
        (child_id, class_id, session_date, pickup_code, checked_in_by, dropoff_guardian_id)
        VALUES (?,?,date('now'),?,?,?)""",
        [child_id, class_id, code, session.get('user_id'), dropoff_guardian_id])
    audit('children_checkin', 'child', child_id, f"{child['first_name']} {child['last_name']}",
        f"Pickup code {code}")
    flash(f'{child["first_name"]} checked in. Pickup code: {code}', 'success')
    return redirect(url_for('children_class_detail', class_id=class_id))

@app.route('/children/checkins/<int:checkin_id>/checkout', methods=['POST'])
@children_required
def children_checkout(checkin_id):
    checkin = query_db("SELECT * FROM children_checkins WHERE id=?", [checkin_id], one=True)
    if not checkin:
        flash('Check-in record not found.', 'danger')
        return redirect(url_for('children_index'))
    if checkin['checked_out_at']:
        flash('Already checked out.', 'warning')
        return redirect(url_for('children_class_detail', class_id=checkin['class_id']))

    pickup_guardian_id = request.form.get('pickup_guardian_id') or None
    other_name = (request.form.get('other_pickup_name') or '').strip()
    child = query_db("SELECT * FROM children WHERE id=?", [checkin['child_id']], one=True)

    if not pickup_guardian_id and not other_name:
        flash('Select who is picking up, or enter a name if not on the approved list.', 'danger')
        return redirect(url_for('children_class_detail', class_id=checkin['class_id']))

    notes = None
    if other_name:
        # Not on the approved pickup list -- flagged in notes for the admin
        # to review, rather than silently recorded as if it were approved.
        notes = f"NOT ON APPROVED LIST -- picked up by: {other_name}"

    execute_db("""UPDATE children_checkins
        SET checked_out_at=CURRENT_TIMESTAMP, checked_out_by=?, pickup_guardian_id=?, notes=?
        WHERE id=?""", [session.get('user_id'), pickup_guardian_id, notes, checkin_id])

    detail = other_name if other_name else None
    audit('children_checkout', 'child', checkin['child_id'],
        f"{child['first_name']} {child['last_name']}" if child else None, detail)
    flash(f'{child["first_name"] if child else "Child"} checked out.' +
        (' (flagged: not on approved list)' if other_name else ''),
        'warning' if other_name else 'success')
    return redirect(url_for('children_class_detail', class_id=checkin['class_id']))

@app.route('/children/add', methods=['GET', 'POST'])
@children_required
def add_child():
    if request.method == 'POST':
        first_name = (request.form.get('first_name') or '').strip()
        last_name = (request.form.get('last_name') or '').strip()
        if not first_name or not last_name:
            flash('First and last name are required.', 'danger')
            return redirect(url_for('add_child'))

        child_id = execute_db_get_id("""INSERT INTO children
            (first_name, last_name, date_of_birth, class_id, allergy_notes, medical_notes,
             emergency_contact_name, emergency_contact_phone)
            VALUES (?,?,?,?,?,?,?,?)""",
            [first_name, last_name,
             request.form.get('date_of_birth') or None,
             request.form.get('class_id') or None,
             request.form.get('allergy_notes') or None,
             request.form.get('medical_notes') or None,
             request.form.get('emergency_contact_name') or None,
             request.form.get('emergency_contact_phone') or None])

        audit('add_child', 'child', child_id, f"{first_name} {last_name}")
        flash(f'{first_name} added. Now add at least one approved guardian below.', 'success')
        return redirect(url_for('child_detail', child_id=child_id))

    classes = query_db("SELECT * FROM children_classes WHERE is_active=1 ORDER BY name")
    return render_template('child_form.html', child=None, classes=classes)

@app.route('/children/<int:child_id>')
@children_required
def child_detail(child_id):
    child = query_db("SELECT * FROM children WHERE id=?", [child_id], one=True)
    if not child:
        flash('Child not found.', 'danger')
        return redirect(url_for('children_index'))
    guardians = query_db("""SELECT g.*, cg.id as link_id, cg.relationship, cg.is_primary
        FROM guardians g JOIN child_guardians cg ON cg.guardian_id=g.id
        WHERE cg.child_id=? ORDER BY cg.is_primary DESC, g.last_name""", [child_id])
    history = query_db("""SELECT ci.*, g1.first_name as dropoff_fname, g1.last_name as dropoff_lname,
        g2.first_name as pickup_fname, g2.last_name as pickup_lname
        FROM children_checkins ci
        LEFT JOIN guardians g1 ON g1.id=ci.dropoff_guardian_id
        LEFT JOIN guardians g2 ON g2.id=ci.pickup_guardian_id
        WHERE ci.child_id=? ORDER BY ci.session_date DESC LIMIT 20""", [child_id])
    return render_template('child_detail.html', child=child, guardians=guardians, history=history)

@app.route('/children/<int:child_id>/edit', methods=['GET', 'POST'])
@children_required
def edit_child(child_id):
    child = query_db("SELECT * FROM children WHERE id=?", [child_id], one=True)
    if not child:
        flash('Child not found.', 'danger')
        return redirect(url_for('children_index'))

    if request.method == 'POST':
        execute_db("""UPDATE children SET first_name=?, last_name=?, date_of_birth=?, class_id=?,
            allergy_notes=?, medical_notes=?, emergency_contact_name=?, emergency_contact_phone=?,
            status=? WHERE id=?""",
            [request.form.get('first_name'), request.form.get('last_name'),
             request.form.get('date_of_birth') or None, request.form.get('class_id') or None,
             request.form.get('allergy_notes') or None, request.form.get('medical_notes') or None,
             request.form.get('emergency_contact_name') or None,
             request.form.get('emergency_contact_phone') or None,
             request.form.get('status', 'active'), child_id])
        audit('edit_child', 'child', child_id, f"{request.form.get('first_name')} {request.form.get('last_name')}")
        flash('Child profile updated.', 'success')
        return redirect(url_for('child_detail', child_id=child_id))

    classes = query_db("SELECT * FROM children_classes WHERE is_active=1 ORDER BY name")
    return render_template('child_form.html', child=child, classes=classes)

@app.route('/children/<int:child_id>/delete', methods=['POST'])
@children_required
def delete_child(child_id):
    if not is_super_admin():
        flash('Access denied — only a super admin can permanently delete a child record.', 'danger')
        return redirect(url_for('child_detail', child_id=child_id))
    child = query_db("SELECT * FROM children WHERE id=?", [child_id], one=True)
    if not child:
        flash('Child not found.', 'danger')
        return redirect(url_for('children_index'))
    class_id = child['class_id']
    name = f"{child['first_name']} {child['last_name']}"
    # ON DELETE CASCADE on child_guardians and children_checkins (both FK to
    # children.id) cleans up guardian links and check-in history together --
    # guardians themselves are untouched since they may be linked to other
    # children (siblings).
    execute_db("DELETE FROM children WHERE id=?", [child_id])
    audit('delete_child', 'child', child_id, name)
    flash(f'{name} has been deleted.', 'success')
    return redirect(url_for('children_class_detail', class_id=class_id) if class_id else url_for('children_index'))

@app.route('/children/<int:child_id>/guardians/add', methods=['POST'])
@children_required
def add_child_guardian(child_id):
    child = query_db("SELECT * FROM children WHERE id=?", [child_id], one=True)
    if not child:
        flash('Child not found.', 'danger')
        return redirect(url_for('children_index'))

    existing_guardian_id = request.form.get('existing_guardian_id')
    if existing_guardian_id:
        guardian_id = existing_guardian_id
    else:
        first_name = (request.form.get('first_name') or '').strip()
        last_name = (request.form.get('last_name') or '').strip()
        if not first_name or not last_name:
            flash('Guardian first and last name are required.', 'danger')
            return redirect(url_for('child_detail', child_id=child_id))
        guardian_id = execute_db_get_id(
            "INSERT INTO guardians (first_name, last_name, phone, email) VALUES (?,?,?,?)",
            [first_name, last_name, request.form.get('phone'), request.form.get('email')])

    try:
        execute_db("""INSERT INTO child_guardians (child_id, guardian_id, relationship, is_primary)
            VALUES (?,?,?,?)""",
            [child_id, guardian_id, request.form.get('relationship'),
             1 if request.form.get('is_primary') else 0])
        audit('add_child_guardian', 'child', child_id, f"{child['first_name']} {child['last_name']}")
        flash('Guardian added to approved pickup list.', 'success')
    except Exception:
        flash('That guardian is already on this child\'s approved list.', 'warning')
    return redirect(url_for('child_detail', child_id=child_id))

@app.route('/children/<int:child_id>/guardians/<int:link_id>/remove', methods=['POST'])
@children_required
def remove_child_guardian(child_id, link_id):
    execute_db("DELETE FROM child_guardians WHERE id=? AND child_id=?", [link_id, child_id])
    audit('remove_child_guardian', 'child', child_id)
    flash('Guardian removed from approved pickup list.', 'success')
    return redirect(url_for('child_detail', child_id=child_id))

@app.route('/children/guardians/search')
@children_required
def search_guardians():
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])
    results = query_db("""SELECT id, first_name, last_name, phone FROM guardians
        WHERE first_name LIKE ? OR last_name LIKE ? LIMIT 10""", [f'%{q}%', f'%{q}%'])
    return jsonify([dict(r) for r in results])


# ─────────── MAIN ───────────

# Always initialise the database — runs whether started by gunicorn (Render)
# or directly with `python3 app.py` (local dev)
try:
    init_db()
except Exception as e:
    print(f"❌ Database init error: {e}"); raise

if __name__ == '__main__':
    import socket

    def is_port_free(port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(('127.0.0.1', port)) != 0

    PORT = 5000 if is_port_free(5000) else 5001

    print("\n" + "="*50)
    print("  ✅ Champions Connect is running!")
    print(f"  🌐 Open: http://localhost:{PORT}")
    print("  Press Ctrl+C to stop")
    print("="*50 + "\n")
    # Debug mode (an interactive debugger anyone on the network could use) and listening on every network
    # address are opt-in: FLASK_DEBUG=1 and HOST=0.0.0.0.
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1', port=PORT, host=os.environ.get('HOST', '127.0.0.1'))
