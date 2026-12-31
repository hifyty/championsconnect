"""
Password storage and password rules.

Storage: a salted, deliberately slow hash (scrypt, or PBKDF2-SHA256 if scrypt isn't available on the
server) via Werkzeug -- so two people with the same password get different hashes and a stolen
database can't be cracked quickly.

Older accounts were saved with a plain, unsalted SHA-256. Those still sign in, and are upgraded to
the new format the next time each person logs in, so nobody has to reset anything.
"""
import hashlib
import hmac

from werkzeug.security import generate_password_hash, check_password_hash

MIN_LENGTH = 8
MAX_LENGTH = 128          # also stops someone submitting a huge string just to burn server time
_MODERN_PREFIXES = ('scrypt:', 'pbkdf2:')


def _best_method():
    try:
        hashlib.scrypt(b'x', salt=b'saltsaltsaltsalt', n=2, r=1, p=1)   # is scrypt available in this Python build?
        return 'scrypt'
    except (AttributeError, ValueError):
        return 'pbkdf2:sha256:600000'


_METHOD = _best_method()


def hash_password(password):
    return generate_password_hash(password, method=_METHOD)


def is_legacy_hash(stored):
    """True for the old unsalted SHA-256 format (64 hex characters)."""
    return not (stored or '').startswith(_MODERN_PREFIXES)


def verify_password(stored, password):
    """Does `password` match the saved hash? Works for both the new format and the old one."""
    stored = stored or ''
    if not isinstance(password, str) or len(password) > 1024:
        return False
    if is_legacy_hash(stored):
        return hmac.compare_digest(stored, hashlib.sha256(password.encode()).hexdigest())
    try:
        return check_password_hash(stored, password)
    except ValueError:
        return False


# A real hash to check against when the email isn't registered, so "no such account" takes the
# same time as "wrong password" and the login screen can't be used to discover who has an account.
DUMMY_HASH = hash_password('this-is-not-anyones-password')

COMMON_PASSWORDS = frozenset("""
password password1 password12 password123 password1234 passw0rd p@ssw0rd p@ssword pass1234 12345678 123456789 1234567890
11111111 00000000 12341234 87654321 1q2w3e4r 1q2w3e4r5t qwerty123 qwertyui qwertyuiop asdfghjk zxcvbnm1 iloveyou iloveyou1
letmein1 welcome1 welcome123 admin123 admin1234 administrator changeme trustno1 abc12345 abcd1234 abcdefgh monkey123
dragon123 football1 baseball1 superman1 sunshine1 princess1 church123 church1234 champions champion1 champion123 champions1
jesus123 jesuschrist jesus1234 godisgood godislove godbless1 blessed123 hallelujah praisethelord rccg1234 rccg2026 rccg2027
edmonton edmonton1 canada123 nigeria123 ghana1234 2026password 2027password
""".split())


def validate_new_password(password, email=None):
    """Returns a friendly message if the password isn't acceptable, or None if it is."""
    password = password or ''
    if len(password) < MIN_LENGTH:
        return f'Password must be at least {MIN_LENGTH} characters.'
    if len(password) > MAX_LENGTH:
        return f'Password must be {MAX_LENGTH} characters or fewer.'
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or len(set(lowered)) == 1:
        return 'That password is too common or too easy to guess. Please choose something harder to guess.'
    if email:
        email = email.strip().lower()
        if lowered == email or (len(email.split('@')[0]) >= 6 and lowered == email.split('@')[0]):
            return "Your password can't be your email address."
    return None
