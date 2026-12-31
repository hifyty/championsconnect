"""Tithes / offerings / CRA receipts: input validation, audit trail, import safety,
spreadsheet-injection, receipt access and the Stripe webhook.

Run with the rest of the suite:  python3 -m unittest discover -s tests -v
"""
import hashlib
import hmac
import io
import json
import os
import time
import unittest
from datetime import date

import finance_validation as fv
from test_access_control import Base, m, is_blocked, ALL_ROLES


# --------------------------------------------------------------------------- pure functions
class ValidationFunctions(unittest.TestCase):
    def test_amounts(self):
        good = {'50': 50.0, '$1,250.50': 1250.5, '12.5': 12.5, ' 7 ': 7.0, '0.01': 0.01}
        for raw, expected in good.items():
            self.assertEqual(fv.parse_amount(raw), (expected, None), raw)
        for bad in ('', '   ', '-500', '-0.01', 'nan', 'NaN', 'inf', '-inf', 'abc', '1e9', '1e-3', '0', '0.00', '0.001',
                    '10.999', '1,2,3x', '2000000', '12345678901', '１２'):
            value, err = fv.parse_amount(bad)
            self.assertIsNone(value, bad)
            self.assertTrue(err, bad)

    def test_dates(self):
        today = date.today().isoformat()
        self.assertEqual(fv.parse_iso_date('2026-03-01'), ('2026-03-01', None))
        self.assertEqual(fv.parse_iso_date('', allow_blank_today=True), (today, None))
        for bad in ('', 'banana', '2026-02-30', '2026-13-01', '03/01/2026', '2026-3-1', '1999-12-31', '2999-01-01', '2026-03-01 10:00'):
            self.assertIsNone(fv.parse_iso_date(bad)[0], bad)

    def test_text_limits_and_year(self):
        self.assertEqual(fv.clean_text('  hi  ', 'X', 10), ('hi', None))
        self.assertEqual(fv.clean_text('   ', 'X', 10), (None, None))
        self.assertIsNone(fv.clean_text('x' * 11, 'X', 10)[0])
        cur = str(date.today().year)
        for raw, expected in (('2025', '2025'), ('abc', cur), ('1850', cur), ('9999', cur), (None, cur), ('2026\r\nX: 1', cur)):
            self.assertEqual(fv.clean_year(raw), expected, raw)

    def test_csv_formula_injection(self):
        for evil in ('=1+1', '@SUM(A1)', '+cmd|calc', '-2+3+cmd', '\tx', '\rx', '=HYPERLINK("http://evil","x")'):
            self.assertTrue(fv.csv_safe(evil).startswith("'"), evil)
        for fine in ('Ann Obi', '12.50', '-12.50', '+1 (587) 937-5270', '2026-03-01', '', None, 5):
            self.assertEqual(fv.csv_safe(fine), '' if fine is None else fine, fine)

    def test_change_summary(self):
        s = fv.change_summary({'amount': 100.0, 'notes': None, 'x': 'a'}, {'amount': 150.0, 'notes': 'paid', 'x': 'a'}, ('amount', 'notes', 'x'))
        self.assertEqual(s, 'amount: 100.00 → 150.00; notes: (blank) → paid')
        self.assertEqual(fv.change_summary({'a': 1}, {'a': 1}, ('a',)), 'nothing changed')


# --------------------------------------------------------------------------- the app
class FinanceBase(Base):
    def setUp(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM donations WHERE payment_method='import'")
            m.execute_db("UPDATE church_settings SET cra_number='123456789 RR0001'")
        self.fin = self.client('finance_admin_u')

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def donations(self):
        return self.n("SELECT COUNT(*) FROM donations")

    def audit_rows(self, action):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE action=? ORDER BY id", [action])]

    def new_donation(self, **kw):
        data = {'amount': '100', 'member_id': str(self.mid['memberA']), 'donation_date': '2026-03-01', 'payment_method': 'cash'}
        data.update(kw)
        before = self.n("SELECT COALESCE(MAX(id),0) FROM donations")
        self.fin.post('/finance/donate', data=data)
        return self.n("SELECT MAX(id) FROM donations") if self.n("SELECT MAX(id) FROM donations") != before else None

    def say(self, resp):
        return resp.get_data(as_text=True)


class DonationEntry(FinanceBase):
    def test_bad_values_are_refused_politely_never_a_crash(self):
        base = {'amount': '10', 'donation_date': '2026-03-01', 'payment_method': 'cash'}
        cases = [({'amount': a}, 'amount') for a in ('-500', 'nan', 'inf', 'abc', '', '0', '1e12', '1234567', '10.999')]
        cases += [({'donation_date': d}, 'date') for d in ('banana', '2999-01-01', '1999-01-01', '2026-02-30')]
        cases += [({'member_id': '999999'}, 'member'), ({'member_id': 'abc'}, 'member'), ({'category_id': '999999'}, 'category'),
                  ({'payment_method': 'bitcoin'}, 'method'), ({'notes': 'x' * 501}, 'notes'), ({'donor_name': 'x' * 121}, 'name'),
                  ({'reference_number': 'x' * 101}, 'ref')]
        for change, label in cases:
            with self.subTest(label=label, change=str(change)[:40]):
                before = self.donations()
                data = dict(base); data.update(change)
                r = self.fin.post('/finance/donate', data=data, follow_redirects=True)
                self.assertEqual(r.status_code, 200, 'must not crash')
                self.assertEqual(self.donations(), before, 'nothing may be saved')
                self.assertIn('flash-danger', self.say(r))

    def test_a_good_donation_is_saved_and_logged(self):
        did = self.new_donation(amount='$1,250.50', notes='Building fund', reference_number='CHQ-77')
        self.assertIsNotNone(did)
        row = self.n("SELECT amount FROM donations WHERE id=?", did)
        self.assertEqual(row, 1250.5)
        entry = self.audit_rows('DONATION_ADDED')[-1]
        self.assertEqual(entry['target_id'], did)
        self.assertIn('$1250.50', entry['detail'])
        self.assertIn('2026-03-01', entry['detail'])
        self.assertIn('CHQ-77', entry['detail'])

    def test_blank_date_means_today_on_new_entries_only(self):
        did = self.new_donation(donation_date='')
        self.assertEqual(self.n("SELECT donation_date FROM donations WHERE id=?", did), date.today().isoformat())

    def test_only_finance_roles_can_record(self):
        for r in ALL_ROLES:
            if r in ('super_admin', 'admin', 'finance_admin', 'finance'):
                continue
            before = self.donations()
            self.assertTrue(is_blocked(self.client(r + '_u').post('/finance/donate', data={'amount': '5'})), r)
            self.assertEqual(self.donations(), before)


class CorrectionsLeaveATrail(FinanceBase):
    def test_edit_needs_a_reason_and_records_before_and_after(self):
        did = self.new_donation(amount='100')
        edit = {'amount': '150', 'member_id': str(self.mid['memberA']), 'donation_date': '2026-03-01', 'payment_method': 'cash'}
        r = self.fin.post(f'/finance/donation/{did}/edit', data=edit, follow_redirects=True)           # no reason
        self.assertIn('Please give a short reason', self.say(r))
        self.assertEqual(self.n("SELECT amount FROM donations WHERE id=?", did), 100.0)
        edit['reason'] = 'Cheque was for $150, typed wrong'
        self.fin.post(f'/finance/donation/{did}/edit', data=edit)
        self.assertEqual(self.n("SELECT amount FROM donations WHERE id=?", did), 150.0)
        e = self.audit_rows('DONATION_EDITED')[-1]
        self.assertEqual(e['target_id'], did)
        self.assertIn('Cheque was for $150, typed wrong', e['detail'])
        self.assertIn('amount: 100.00 → 150.00', e['detail'])
        self.assertTrue(e['user_name'])

    def test_edit_still_validates(self):
        did = self.new_donation(amount='100')
        for bad in ({'amount': '-5'}, {'amount': 'abc'}, {'donation_date': ''}, {'donation_date': 'banana'}, {'member_id': '999999'}):
            data = {'amount': '120', 'donation_date': '2026-03-02', 'payment_method': 'cash', 'reason': 'test'}
            data.update(bad)
            r = self.fin.post(f'/finance/donation/{did}/edit', data=data, follow_redirects=True)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.n("SELECT amount FROM donations WHERE id=?", did), 100.0, bad)

    def test_delete_needs_a_reason_and_keeps_the_whole_record_in_the_log(self):
        did = self.new_donation(amount='75.25', notes='Sunday offering', reference_number='E-123')
        r = self.fin.post(f'/finance/donation/{did}/delete', data={}, follow_redirects=True)
        self.assertIn('Please give a short reason', self.say(r))
        self.assertEqual(self.n("SELECT COUNT(*) FROM donations WHERE id=?", did), 1)
        self.fin.post(f'/finance/donation/{did}/delete', data={'reason': 'Entered twice by mistake'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM donations WHERE id=?", did), 0)
        e = self.audit_rows('DONATION_DELETED')[-1]
        for needle in ('Entered twice by mistake', '$75.25', '2026-03-01', 'Sunday offering', 'E-123', 'memberA'):
            self.assertIn(needle, e['detail'])

    def test_deleting_something_that_is_gone_is_harmless(self):
        r = self.fin.post('/finance/donation/99999999/delete', data={'reason': 'x'}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('could not be found', self.say(r))

    def test_expenses_validated_and_logged(self):
        for bad in ({'amount': '-3'}, {'amount': 'nan'}, {'description': ''}, {'expense_date': 'banana'}, {'payment_method': 'gold'}):
            data = {'description': 'Sound rental', 'amount': '40', 'expense_date': '2026-03-01', 'payment_method': 'cash'}
            data.update(bad)
            before = self.n("SELECT COUNT(*) FROM expenses")
            r = self.fin.post('/finance/expense', data=data, follow_redirects=True)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.n("SELECT COUNT(*) FROM expenses"), before, bad)
        self.fin.post('/finance/expense', data={'description': 'Sound rental', 'amount': '40', 'expense_date': '2026-03-01', 'payment_method': 'cash'})
        eid = self.n("SELECT MAX(id) FROM expenses")
        self.assertIn('$40.00', self.audit_rows('EXPENSE_ADDED')[-1]['detail'])
        self.fin.post(f'/finance/expense/{eid}/delete', data={})
        self.assertEqual(self.n("SELECT COUNT(*) FROM expenses WHERE id=?", eid), 1)           # no reason, not deleted
        self.fin.post(f'/finance/expense/{eid}/delete', data={'reason': 'Duplicate invoice'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM expenses WHERE id=?", eid), 0)
        self.assertIn('Duplicate invoice', self.audit_rows('EXPENSE_DELETED')[-1]['detail'])


class SpreadsheetExports(FinanceBase):
    def test_donation_export_neutralises_formulas_and_logs_the_download(self):
        self.new_donation(donor_name='=HYPERLINK("http://evil.example","click")', notes='=1+1', reference_number='@SUM(A1)', member_id='')
        r = self.fin.get('/export/donations?year=2026')
        self.assertEqual(r.status_code, 200)
        text = r.get_data(as_text=True)
        self.assertIn("'=HYPERLINK", text)
        self.assertIn("'=1+1", text)
        self.assertIn("'@SUM(A1)", text)
        for line in text.splitlines()[1:]:
            self.assertFalse(any(cell.startswith(('=', '@')) for cell in line.split(',')), line)
        self.assertIn('Year 2026', self.audit_rows('DONATIONS_EXPORTED')[-1]['detail'])

    def test_year_parameter_cannot_inject_headers_or_crash(self):
        for y in ('abc', '1850', '9999', '2026%0d%0aX-Evil:%201', "2026'; DROP TABLE donations;--", ''):
            r = self.fin.get('/export/donations?year=' + y)
            self.assertEqual(r.status_code, 200, y)
            self.assertNotIn('X-Evil', str(r.headers))
            self.assertRegex(r.headers['Content-Disposition'], r'donations_\d{4}\.csv$')
        self.assertGreaterEqual(self.donations(), 0)

    def test_member_and_roster_exports_are_safe_too(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('=cmd|calc','Evil','evil@t.ca','active')")
        self.assertIn("'=cmd|calc", self.fin.get('/export/members').get_data(as_text=True))


class ImportIsSafe(FinanceBase):
    def upload(self, text, kind='generic', name='gifts.csv', raw=None):
        data = raw if raw is not None else text.encode('utf-8')
        return self.fin.post('/finance/import', data={'csv_file': (io.BytesIO(data), name), 'import_type': kind},
                             content_type='multipart/form-data', follow_redirects=True)

    def imported(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM donations WHERE payment_method='import' ORDER BY id")]

    def test_nothing_is_guessed_about_who_gave(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('Twin','Name','twin1@t.ca','active')")
            m.execute_db("INSERT INTO members (first_name,last_name,email,status) VALUES ('Twin','Name','twin2@t.ca','active')")
        r = self.upload("date,donor_name,email,amount,notes\n"
                        "2026-05-01,,,50,blank donor\n"
                        "2026-05-02,Anyone At All,,60,unknown person\n"
                        "2026-05-03,Whoever,memberA@t.ca,70,by exact email\n"
                        "2026-05-04,memberB T,,80,by unique full name\n"
                        "2026-05-05,Twin Name,,90,two members share this name\n"
                        "2026-05-06,mem,,15,part of a name\n")
        rows = {x['notes']: x for x in self.imported()}
        self.assertIsNone(rows['blank donor']['member_id'])               # used to be credited to the FIRST member
        self.assertIsNone(rows['unknown person']['member_id'])
        self.assertEqual(rows['by exact email']['member_id'], self.mid['memberA'])
        self.assertEqual(rows['by unique full name']['member_id'], self.mid['memberB'] if 'memberB' in self.mid else rows['by unique full name']['member_id'])
        self.assertIsNone(rows['two members share this name']['member_id'])
        self.assertIsNone(rows['part of a name']['member_id'])
        self.assertIn('Saved without a member', self.say(r))

    def test_refunds_bad_amounts_and_bad_dates_are_not_imported(self):
        r = self.upload("date,donor_name,amount,notes\n"
                        "2026-05-01,Zed,-75,REFUND\n"
                        "2026-05-02,Zed,nan,nan amount\n"
                        "2026-05-03,Zed,abc,text amount\n"
                        "05/xx/2026,Zed,20,bad date\n"
                        "2026-05-04,Zed,2000000,too big\n"
                        "2026-05-05,Zed,25,fine\n")
        rows = self.imported()
        self.assertEqual([x['notes'] for x in rows], ['fine'])
        self.assertEqual(rows[0]['amount'], 25.0)
        page = self.say(r)
        self.assertIn('looks like a refund', page)
        self.assertIn("could not read the date", page)

    def test_uploading_the_same_file_twice_does_not_double_the_gifts(self):
        csv_text = "date,donor_name,amount,notes\n2026-06-01,Ann Giver,50,envelope\n2026-06-01,Ann Giver,50,envelope\n2026-06-02,Bob Giver,30,cash\n"
        self.upload(csv_text)
        self.assertEqual(len(self.imported()), 3)                          # two identical envelopes in ONE file are both real
        r = self.upload(csv_text)
        self.assertEqual(len(self.imported()), 3)                          # the second upload adds nothing
        self.assertIn('already imported', self.say(r).lower())
        self.upload(csv_text.replace('Bob Giver,30', 'Bob Giver,35'))      # a changed row is new
        self.assertEqual(len(self.imported()), 4)

    def test_quickbooks_format_and_logging(self):
        self.upload("Date,Name,Amount,Memo,Account\n05/10/2026,Qb Person,\"$1,200.00\",Tithe for May,Tithes\n", kind='quickbooks')
        row = self.imported()[0]
        self.assertEqual((row['amount'], row['donation_date'], row['donor_name']), (1200.0, '2026-05-10', 'Qb Person'))
        self.assertIn('1 imported', self.audit_rows('DONATIONS_IMPORTED')[-1]['detail'])

    def test_file_checks(self):
        before = len(self.imported())
        self.assertIn('upload a CSV', self.say(self.upload("x", name='gifts.xlsx')))
        self.assertIn('too large', self.say(self.upload('', raw=b'a,b\n' + b'x' * (2 * 1024 * 1024 + 10))))
        self.assertIn('Could not read', self.say(self.upload('', raw=b'date,amount\n\xff\xfe\x00bad,1\n')))
        self.assertEqual(len(self.imported()), before)

    def test_only_finance_roles_can_import(self):
        for r in ALL_ROLES:
            if r in ('super_admin', 'admin', 'finance_admin', 'finance'):
                continue
            resp = self.client(r + '_u').post('/finance/import', data={'csv_file': (io.BytesIO(b'date,amount\n2026-01-01,5\n'), 'a.csv')},
                                              content_type='multipart/form-data')
            self.assertTrue(is_blocked(resp), r)


class ReceiptsStayPrivateAndSafe(FinanceBase):
    def setUp(self):
        super().setUp()
        self.did = self.new_donation(amount='60', donation_date='2026-02-01')

    def test_who_can_open_whose_receipt(self):
        a, b = self.mid['memberA'], self.mid['leaderA']
        allowed = {'memberA': True, 'leaderA': False, 'outsider': False}
        for who, ok in allowed.items():
            for suffix in ('', '/pdf'):
                resp = self.client(who, role='member').get(f'/finance/receipt/{a}{suffix}?year=2026')
                self.assertEqual(resp.status_code == 200, ok, f'{who} {suffix}')
        for r in ALL_ROLES:
            expected = r in ('super_admin', 'admin', 'finance_admin', 'finance')
            for suffix in ('', '/pdf'):
                resp = self.client(r + '_u').get(f'/finance/receipt/{a}{suffix}?year=2026')
                self.assertEqual(resp.status_code == 200, expected, f'{r} {suffix}')

    def test_odd_year_values_do_not_break_receipts(self):
        a = self.mid['memberA']
        for y in ('abc', '99999', "2026' OR '1'='1", '-1', ''):
            for suffix in ('', '/pdf'):
                resp = self.fin.get(f'/finance/receipt/{a}{suffix}?year={y}')
                self.assertEqual(resp.status_code, 200, (y, suffix))

    def test_names_with_markup_cannot_break_or_inject(self):
        with m.app.app_context():
            m.execute_db("UPDATE members SET first_name=?, last_name=? WHERE id=?", ['<script>alert(1)</script>', 'Tom & <Jerry>', self.mid['memberA']])
        try:
            html = self.fin.get(f"/finance/receipt/{self.mid['memberA']}?year=2026").get_data(as_text=True)
            self.assertNotIn('<script>alert(1)</script>', html)
            pdf = self.fin.get(f"/finance/receipt/{self.mid['memberA']}/pdf?year=2026")
            self.assertEqual((pdf.status_code, pdf.headers['Content-Type']), (200, 'application/pdf'))
        finally:
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='memberA', last_name='T' WHERE id=?", [self.mid['memberA']])


class EmailTextIsEscaped(FinanceBase):
    def test_signup_notice_receipt_and_reset_emails_escape_names(self):
        sent = []
        orig_send, orig_deliver = m.send_notification_email, m.deliver_email
        m.send_notification_email = lambda to, subj, html: (sent.append(html), True)[1]
        m.deliver_email = lambda settings, to, subj, html, text_body=None: sent.append(html)
        os.environ['BREVO_API_KEY'] = 'k'
        try:
            m.app.test_client().post('/signup', data={'first_name': '<b>Bold</b>', 'last_name': '<i>It</i>', 'email': 'esc@t.ca',
                                                      'phone': '<u>1</u>', 'password': 'secret123'})
            time.sleep(0.5)
            self.assertTrue(sent)
            self.assertNotIn('<b>Bold</b>', sent[-1])
            self.assertIn('&lt;b&gt;Bold&lt;/b&gt;', sent[-1])
            self.assertIn('&lt;u&gt;1&lt;/u&gt;', sent[-1])
            sent.clear()
            m._send_reset_email('esc@t.ca', '<b>Bold</b>', 'https://x.example/reset/abc')
            self.assertIn('&lt;b&gt;Bold&lt;/b&gt;', sent[-1])
            sent.clear()
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='<u>Z</u>' WHERE id=?", [self.mid['memberA']])
                m.execute_db("INSERT INTO finance_categories (name) VALUES ('<i>Cat</i>')")
                cat = m.query_db("SELECT id FROM finance_categories WHERE name='<i>Cat</i>'", one=True)['id']
            self.new_donation(amount='10', donation_date='2026-01-05', category_id=str(cat))
            self.fin.post('/finance/receipts/send-all', data={'year': '2026'})
            joined = ' '.join(sent)
            self.assertIn('&lt;u&gt;Z&lt;/u&gt;', joined)
            self.assertIn('&lt;i&gt;Cat&lt;/i&gt;', joined)
            self.assertNotIn('<u>Z</u>', joined)
        finally:
            m.send_notification_email, m.deliver_email = orig_send, orig_deliver
            os.environ.pop('BREVO_API_KEY', None)
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='memberA' WHERE id=?", [self.mid['memberA']])


class StripeWebhookNeverTrustsUnsignedEvents(FinanceBase):
    SECRET = 'whsec_unit_test_secret'

    def setUp(self):
        super().setUp()
        self._env = {k: os.environ.get(k) for k in ('STRIPE_SECRET_KEY', 'STRIPE_WEBHOOK_SECRET')}
        os.environ['STRIPE_SECRET_KEY'] = 'sk_test_dummy'
        os.environ.pop('STRIPE_WEBHOOK_SECRET', None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def event(self, session_id, amount_cents=5000, member=None):
        return json.dumps({'type': 'checkout.session.completed', 'data': {'object': {
            'id': session_id, 'mode': 'payment', 'amount_total': amount_cents, 'customer': 'cus_test',
            'metadata': {'member_id': str(member or self.mid['memberA']), 'category_id': ''}}}})

    def sign(self, payload):
        t = str(int(time.time()))
        sig = hmac.new(self.SECRET.encode(), f'{t}.{payload}'.encode(), hashlib.sha256).hexdigest()
        return {'Stripe-Signature': f't={t},v1={sig}'}

    def post(self, payload, headers=None):
        return m.app.test_client().post('/give/webhook', data=payload, content_type='application/json', headers=headers or {})

    def stripe_rows(self):
        return self.n("SELECT COUNT(*) FROM donations WHERE payment_method='stripe'")

    def test_no_signing_secret_means_every_event_is_refused(self):
        before = self.stripe_rows()
        r = self.post(self.event('cs_FAKE_UNSIGNED', 5000000))
        self.assertEqual(r.status_code, 503)
        self.assertEqual(self.stripe_rows(), before)

    def test_wrong_or_missing_signature_is_refused(self):
        os.environ['STRIPE_WEBHOOK_SECRET'] = self.SECRET
        before = self.stripe_rows()
        self.assertEqual(self.post(self.event('cs_BAD_1')).status_code, 400)
        self.assertEqual(self.post(self.event('cs_BAD_2'), {'Stripe-Signature': 't=1,v1=deadbeef'}).status_code, 400)
        self.assertEqual(self.stripe_rows(), before)

    def test_a_properly_signed_payment_is_recorded_exactly_once(self):
        os.environ['STRIPE_WEBHOOK_SECRET'] = self.SECRET
        before = self.stripe_rows()
        payload = self.event('cs_REAL_1', 7500)
        self.assertEqual(self.post(payload, self.sign(payload)).status_code, 200)
        self.assertEqual(self.stripe_rows(), before + 1)
        self.assertEqual(self.n("SELECT amount FROM donations WHERE reference_number='cs_REAL_1'"), 75.0)
        self.assertEqual(self.post(payload, self.sign(payload)).status_code, 200)           # Stripe retries: no double count
        self.assertEqual(self.stripe_rows(), before + 1)

    def test_signature_is_bound_to_the_body(self):
        os.environ['STRIPE_WEBHOOK_SECRET'] = self.SECRET
        before = self.stripe_rows()
        honest = self.event('cs_TAMPER', 100)
        headers = self.sign(honest)
        tampered = self.event('cs_TAMPER', 9900000)                                        # same signature, bigger amount
        self.assertEqual(self.post(tampered, headers).status_code, 400)
        self.assertEqual(self.stripe_rows(), before)

    def test_online_giving_amount_is_checked(self):
        c = self.client('memberA', role='member')
        for bad in ('nan', 'inf', '-5', '0', '0.5', '1e9', 'abc', '', '999999999'):
            r = c.post('/give/checkout', data={'amount': bad, 'frequency': 'once'}, follow_redirects=True)
            self.assertEqual(r.status_code, 200, bad)
            self.assertIn('flash-danger', r.get_data(as_text=True), bad)


if __name__ == '__main__':
    unittest.main()
