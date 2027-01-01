"""Official donation receipts (Receipts v2): issued once, serial-numbered, locked, cancel-and-replace.

PDF-content checks need `pypdf` (see requirements-dev.txt) and are skipped if it isn't installed.
"""
import io
import json
import re
import unittest
from datetime import date

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

try:
    import pypdf
except ImportError:                                           # pragma: no cover
    pypdf = None

FIN = SUPER | {'finance_admin', 'finance'}
THIS_YEAR = date.today().year
YEAR = THIS_YEAR - 1                                          # a year that is over


def pdf_text(data):
    reader = pypdf.PdfReader(io.BytesIO(data))
    return re.sub(r'\s+', ' ', ' '.join(p.extract_text() for p in reader.pages))


class ReceiptCase(Base):
    def setUp(self):
        with m.app.app_context():
            for t in ('receipts', 'donations'):
                m.execute_db(f"DELETE FROM {t}")
            m.execute_db("""UPDATE church_settings SET org_name='Test Church', org_address='1 Main St, Edmonton, AB T5S 2X4',
                org_city='Edmonton, Alberta', cra_number='123456789 RR0001', receipt_charity_name='Test Church Inc.',
                receipt_place='Edmonton, Alberta', receipt_signer_name='Pat Treasurer', receipt_signer_title='Treasurer', receipt_first_year=2000""")
            m.execute_db("UPDATE members SET address='5 Elm Road, Edmonton, AB' WHERE id=?", [self.mid['memberA']])
            m.execute_db("UPDATE members SET address=NULL WHERE id=?", [self.mid['leaderA']])
            m.execute_db("UPDATE members SET address='9 Oak Ave, Edmonton, AB' WHERE id=?", [self.mid['outsider']])
        self.fin = self.client('finance_admin_u')

    # short failure messages instead of dumping a whole page
    def assertIn(self, member, container, msg=None):
        if isinstance(container, str):
            if member not in container:
                self.fail(msg or f'{member!r} not found in the page')
        else:
            super().assertIn(member, container, msg)

    def assertNotIn(self, member, container, msg=None):
        if isinstance(container, str):
            if member in container:
                self.fail(msg or f'{member!r} unexpectedly found in the page')
        else:
            super().assertNotIn(member, container, msg)

    # ---- helpers ----
    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def row(self, receipt_id):
        with m.app.app_context():
            return dict(m.query_db("SELECT * FROM receipts WHERE id=?", [receipt_id], one=True))

    def gift(self, who, amount, when=None, category=None):
        with m.app.app_context():
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method) VALUES (?,?,?,'cash')",
                         [self.mid[who] if who else None, amount, when or f'{YEAR}-03-01'])
        return self.n("SELECT MAX(id) FROM donations")

    def issue(self, who, year=YEAR, client=None):
        (client or self.fin).post('/receipts/issue', data={'year': str(year), 'member_id': str(self.mid[who])})
        return self.n("SELECT MAX(id) FROM receipts WHERE member_id=? AND receipt_year=?", self.mid[who], year)

    def page(self, year=YEAR, client=None):
        return (client or self.fin).get(f'/receipts?year={year}').get_data(as_text=True)

    def audit(self, action):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE action=? ORDER BY id", [action])]


class Settings(ReceiptCase):
    def test_incomplete_settings_block_issuing_and_say_what_is_missing(self):
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET receipt_signer_name=NULL, receipt_signer_title=NULL")
        self.gift('memberA', 100)
        r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid['memberA'])}, follow_redirects=True)
        self.assertIn('Receipt settings are incomplete', r.get_data(as_text=True))
        self.assertIn('Authorised signatory: name', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)
        self.assertIn("Receipts can't be issued yet", self.page())

    def test_registration_number_must_look_like_a_cra_number(self):
        for bad in ('12345', 'ABCDEFGHIRR0001', '123456789 RT0001'):
            with m.app.app_context():
                m.execute_db("UPDATE church_settings SET cra_number=?", [bad])
            self.gift('memberA', 10)
            r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid['memberA'])}, follow_redirects=True)
            self.assertIn('registration number looks wrong', r.get_data(as_text=True), bad)
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)

    def test_place_falls_back_to_the_city_and_only_super_admins_edit_settings(self):
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET receipt_place=NULL")
        from blueprints.receipts import receipt_settings
        with m.app.app_context():
            self.assertEqual(receipt_settings()[0]['place_issued'], 'Edmonton, Alberta')      # falls back to the city in Church Settings
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            self.assertEqual(c.get('/receipts/settings').status_code == 200, r in SUPER, r)
            if r not in SUPER:
                self.assertTrue(is_blocked(c.post('/receipts/settings', data={'receipt_signer_name': 'Hacker'})), r)
        self.assertEqual(self.n("SELECT receipt_signer_name FROM church_settings"), 'Pat Treasurer')
        self.client('super_admin_u').post('/receipts/settings', data={'receipt_charity_name': 'New Legal Name', 'receipt_place': 'Edmonton',
                                                                       'receipt_signer_name': 'Sam Signer', 'receipt_signer_title': 'Pastor'})
        self.assertEqual(self.n("SELECT receipt_signer_name FROM church_settings"), 'Sam Signer')
        self.assertIn('Pat Treasurer → Sam Signer', self.audit('RECEIPT_SETTINGS_CHANGED')[-1]['detail'])
        r = self.client('super_admin_u').post('/receipts/settings', data={'receipt_signer_name': 'x' * 121}, follow_redirects=True)
        self.assertIn('limited to 120 characters', r.get_data(as_text=True))


class Issuing(ReceiptCase):
    def test_serial_numbers_are_unique_sequential_and_restart_each_year(self):
        self.gift('memberA', 100); self.gift('outsider', 50)
        self.gift('memberA', 25, f'{YEAR - 1}-06-01')
        a = self.issue('memberA'); b = self.issue('outsider')
        old = self.issue('memberA', YEAR - 1)
        self.assertEqual(self.row(a)['serial'], f'{YEAR}-00001')
        self.assertEqual(self.row(b)['serial'], f'{YEAR}-00002')
        self.assertEqual(self.row(old)['serial'], f'{YEAR - 1}-00001')
        self.assertEqual(len({r for r in (self.row(a)['serial'], self.row(b)['serial'], self.row(old)['serial'])}), 3)

    def test_what_gets_locked_into_the_receipt(self):
        self.gift('memberA', 100.10); self.gift('memberA', 0.20, f'{YEAR}-05-05'); self.gift('memberA', 7.50, f'{YEAR}-12-31')
        self.gift('memberA', 999, f'{YEAR + 1}-01-02' if YEAR + 1 <= THIS_YEAR else f'{YEAR - 5}-01-02')      # another year: not included
        r = self.row(self.issue('memberA'))
        self.assertEqual((r['gift_total'], r['advantage_amount'], r['eligible_amount']), (107.8, 0.0, 107.8))
        self.assertEqual(r['gifts_count'], 3)
        self.assertEqual((r['donor_name'], r['donor_address']), ('memberA T', '5 Elm Road, Edmonton, AB'))
        self.assertEqual((r['charity_name'], r['registration_number'], r['place_issued']), ('Test Church Inc.', '123456789RR0001', 'Edmonton, Alberta'))
        self.assertEqual((r['signer_name'], r['signer_title'], r['status']), ('Pat Treasurer', 'Treasurer', 'issued'))
        self.assertEqual(r['issued_on'], date.today().isoformat())
        self.assertEqual([g['amount'] for g in json.loads(r['gifts_json'])], [100.1, 0.2, 7.5])
        self.assertIn(r['serial'], self.audit('RECEIPT_ISSUED')[-1]['detail'])
        self.assertIn('matches the records', self.page())

    def test_cents_add_up_exactly(self):
        for _ in range(10):
            self.gift('memberA', 0.10)
        self.assertEqual(self.row(self.issue('memberA'))['gift_total'], 1.0)

    def test_the_rules(self):
        self.gift('memberA', 40)
        for who, expect in (('leaderA', 'no address on file'), ('outsider', 'no gifts recorded')):
            if who == 'leaderA':
                self.gift('leaderA', 30)
            r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid[who])}, follow_redirects=True)
            self.assertIn(expect, r.get_data(as_text=True), who)
        r = self.fin.post('/receipts/issue', data={'year': str(THIS_YEAR + 1), 'member_id': str(self.mid['memberA'])}, follow_redirects=True)
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)
        self.issue('memberA')
        r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid['memberA'])}, follow_redirects=True)
        self.assertIn('already has receipt', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 1)
        for bad in ('abc', '', '999999', '-1'):
            self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': bad})
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 1)

    def test_gifts_that_cannot_be_receipted_are_left_off_and_reported(self):
        self.gift('memberA', 50)
        self.gift(None, 200)                                   # not linked to any member
        with m.app.app_context():
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method) VALUES (?,?,?,'cash')", [self.mid['memberA'], 15, 'banana'])
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method) VALUES (?,?,?,'cash')", [self.mid['memberA'], -5, f'{YEAR}-04-01'])
        h = self.page()
        self.assertIn('1 gift ($200.00) aren', h)              # "aren't linked to a member"
        self.assertIn('banana', h)
        self.assertIn('is not a real date', h)
        self.assertIn('is not a positive number', h)
        r = self.row(self.issue('memberA'))
        self.assertEqual((r['gift_total'], r['gifts_count']), (50.0, 1))

    def test_issue_all_only_does_what_is_ready_and_is_safe_to_repeat(self):
        self.gift('memberA', 10); self.gift('outsider', 20); self.gift('leaderA', 30)      # leaderA has no address
        r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': 'all'}, follow_redirects=True)
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 2)
        self.assertIn('Issued 2 receipts', r.get_data(as_text=True))
        self.assertIn('no address on file', r.get_data(as_text=True))
        self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': 'all'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 2)
        self.assertEqual(sorted(self.n("SELECT serial FROM receipts WHERE id=?", i) for i in
                                [r_['id'] for r_ in self._all()]), [f'{YEAR}-00001', f'{YEAR}-00002'])

    def _all(self):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT id FROM receipts")]

    def test_a_clash_on_the_serial_number_is_retried_with_the_next_number(self):
        self.gift('memberA', 10)
        orig, calls = m.execute_db_get_id, []

        def flaky(sql, args=()):
            if sql.lstrip().upper().startswith('INSERT INTO RECEIPTS') and not calls:
                calls.append(1)
                raise RuntimeError('simulated: another receipt took that number a moment ago')
            return orig(sql, args)
        m.execute_db_get_id = flaky
        try:
            rid = self.issue('memberA')
        finally:
            m.execute_db_get_id = orig
        self.assertEqual(self.row(rid)['serial'], f'{YEAR}-00001')
        with m.app.app_context():                                 # and the database itself refuses a duplicate number
            with self.assertRaises(Exception):
                m.execute_db("""INSERT INTO receipts (receipt_year, seq, serial, donor_name, donor_address, charity_name, charity_address,
                    registration_number, place_issued, signer_name, signer_title, gift_total, eligible_amount, gifts_json, gifts_count,
                    issued_on, content_hash) VALUES (?,?,?,'x','x','x','x','x','x','x','x',1,1,'[]',0,'2026-01-01','h')""", [YEAR, 1, f'{YEAR}-00001'])


class LockedAndTamperEvident(ReceiptCase):
    def test_editing_gifts_afterwards_never_changes_an_issued_receipt(self):
        did = self.gift('memberA', 100)
        rid = self.issue('memberA')
        before = {k: self.row(rid)[k] for k in ('gift_total', 'eligible_amount', 'gifts_json', 'content_hash', 'serial')}
        r = self.fin.post(f'/finance/donation/{did}/edit', data={'amount': '999', 'member_id': str(self.mid['memberA']), 'donation_date': f'{YEAR}-03-01',
                                                                  'payment_method': 'cash', 'reason': 'test'}, follow_redirects=True)
        self.assertIn(f'{YEAR}-00001', r.get_data(as_text=True))                          # finance is warned, naming the receipt
        self.assertIn('no longer matches your records', r.get_data(as_text=True))
        self.assertEqual({k: self.row(rid)[k] for k in before}, before)
        h = self.page()
        self.assertIn('Gifts changed since issued', h)
        self.assertNotIn('Stored data changed', h)
        r = self.fin.post(f'/finance/donation/{did}/delete', data={'reason': 'test'}, follow_redirects=True)
        self.assertIn('no longer matches your records', r.get_data(as_text=True))
        self.assertEqual(self.row(rid)['gift_total'], 100.0)
        r = self.fin.post('/finance/donate', data={'amount': '5', 'member_id': str(self.mid['memberA']), 'donation_date': f'{YEAR}-07-01'}, follow_redirects=True)
        self.assertIn('no longer matches your records', r.get_data(as_text=True))

    @unittest.skipUnless(pypdf, 'pypdf not installed')
    def test_the_pdf_comes_from_the_snapshot_not_from_live_records(self):
        did = self.gift('memberA', 123.45)
        rid = self.issue('memberA')
        with m.app.app_context():
            m.execute_db("UPDATE donations SET amount=9999 WHERE id=?", [did])
            m.execute_db("UPDATE members SET address='SOMEWHERE ELSE' WHERE id=?", [self.mid['memberA']])
            m.execute_db("UPDATE church_settings SET receipt_signer_name='Someone New'")
        text = pdf_text(self.fin.get(f'/receipts/{rid}/pdf').get_data())
        self.assertIn('$123.45', text)
        self.assertNotIn('9,999', text)
        self.assertIn('5 Elm Road', text)
        self.assertIn('Pat Treasurer', text)

    def test_tampering_with_the_stored_receipt_is_flagged(self):
        self.gift('memberA', 100)
        rid = self.issue('memberA')
        self.assertIn('matches the records', self.page())
        with m.app.app_context():
            m.execute_db("UPDATE receipts SET eligible_amount=1000, gift_total=1000 WHERE id=?", [rid])
        self.assertIn('Stored data changed after it was issued', self.page())

    def test_receipts_cannot_be_edited_or_deleted(self):
        self.gift('memberA', 100)
        rid = self.issue('memberA')
        for method, path in (('post', f'/receipts/{rid}/edit'), ('post', f'/receipts/{rid}/delete'), ('delete', f'/receipts/{rid}'),
                             ('put', f'/receipts/{rid}'), ('post', f'/receipts/{rid}')):
            self.assertIn(getattr(self.fin, method)(path, data={'gift_total': '1'}).status_code, (404, 405), path)
        self.assertEqual(self.row(rid)['gift_total'], 100.0)


class CancelAndReplace(ReceiptCase):
    def cancel(self, rid, reason='Wrong donor details', replace=False, client=None):
        data = {'reason': reason}
        if replace:
            data['replace'] = 'on'
        return (client or self.fin).post(f'/receipts/{rid}/cancel', data=data, follow_redirects=True)

    def test_reason_is_required(self):
        self.gift('memberA', 100)
        rid = self.issue('memberA')
        r = self.cancel(rid, reason='')
        self.assertIn('Please give the reason', r.get_data(as_text=True))
        self.assertEqual(self.row(rid)['status'], 'issued')

    def test_cancel_and_replace_links_both_receipts_and_never_reuses_a_number(self):
        self.gift('memberA', 100)
        old = self.issue('memberA')
        self.gift('memberA', 40, f'{YEAR}-09-01')                     # a late gift is why we correct it
        r = self.cancel(old, 'A gift was recorded late', replace=True)
        self.assertIn(f'cancelled and replaced by {YEAR}-00002', r.get_data(as_text=True))
        o, n_ = self.row(old), self.row(self.n("SELECT id FROM receipts WHERE seq=2"))
        self.assertEqual((o['status'], o['cancel_reason'], o['cancelled_on']), ('cancelled', 'A gift was recorded late', date.today().isoformat()))
        self.assertEqual((n_['status'], n_['replaces_id'], o['replaced_by_id'], n_['eligible_amount']), ('issued', old, n_['id'], 140.0))
        self.assertEqual((o['serial'], n_['serial']), (f'{YEAR}-00001', f'{YEAR}-00002'))
        self.assertIn('RECEIPT_CANCELLED', [a['action'] for a in self.audit('RECEIPT_CANCELLED')][-1])
        self.assertIn('matches the records', self.page())
        r = self.cancel(old, 'again')
        self.assertIn('already cancelled', r.get_data(as_text=True))

    def test_a_failed_replacement_changes_nothing(self):
        did = self.gift('memberA', 100)
        rid = self.issue('memberA')
        with m.app.app_context():
            m.execute_db("DELETE FROM donations WHERE id=?", [did])      # nothing left to receipt
        r = self.cancel(rid, 'Fixing', replace=True)
        self.assertIn('Nothing was changed', r.get_data(as_text=True))
        self.assertEqual(self.row(rid)['status'], 'issued')

    def test_cancelling_without_replacing_lets_a_new_one_be_issued_later(self):
        self.gift('memberA', 100)
        old = self.issue('memberA')
        self.cancel(old, 'Issued in error')
        self.assertEqual(self.row(old)['status'], 'cancelled')
        new = self.issue('memberA')
        self.assertEqual(self.row(new)['serial'], f'{YEAR}-00002')

    @unittest.skipUnless(pypdf, 'pypdf not installed')
    def test_pdfs_show_the_cancellation_and_the_replacement_chain(self):
        self.gift('memberA', 100)
        old = self.issue('memberA')
        self.cancel(old, 'Wrong address', replace=True)
        new = self.n("SELECT id FROM receipts WHERE seq=2")
        t_old = pdf_text(self.fin.get(f'/receipts/{old}/pdf').get_data())
        t_new = pdf_text(self.fin.get(f'/receipts/{new}/pdf').get_data())
        self.assertIn('CANCELLED on', t_old)
        self.assertIn('Wrong address', t_old)
        self.assertIn(f'replaced by receipt no. {YEAR}-00002', t_old)
        self.assertIn(f'replaces receipt no. {YEAR}-00001', t_new)
        self.assertNotIn('CANCELLED on', t_new)


class WhoCanDoWhat(ReceiptCase):
    def test_access_to_the_register_and_actions(self):
        self.gift('memberA', 100)
        rid = self.issue('memberA')
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            for path in ('/receipts', f'/receipts/{rid}/pdf'):
                self.assertEqual(c.get(path).status_code == 200, r in FIN, f'{r} {path}')
            if r in FIN:
                continue
            for path, data in (('/receipts/issue', {'year': str(YEAR), 'member_id': 'all'}), (f'/receipts/{rid}/cancel', {'reason': 'x', 'replace': 'on'}),
                               (f'/receipts/{rid}/email', {})):
                self.assertTrue(is_blocked(c.post(path, data=data)), f'{r} {path}')
        self.assertEqual(self.row(rid)['status'], 'issued')
        self.assertEqual(m.app.test_client().get(f'/receipts/{rid}/pdf').status_code, 302)

    def test_members_get_only_their_own_active_receipts(self):
        self.gift('memberA', 100); self.gift('outsider', 60)
        mine, theirs = self.issue('memberA'), self.issue('outsider')
        a = self.client('memberA', role='member')
        self.assertEqual(a.get(f'/receipts/{mine}/pdf').status_code, 200)
        self.assertEqual(a.get(f'/receipts/{mine}/pdf').headers['Content-Type'], 'application/pdf')
        self.assertIn('attachment', a.get(f'/receipts/{mine}/pdf').headers['Content-Disposition'])
        for who in ('leaderB', 'outsider'):
            self.assertEqual(self.client(who, role='member').get(f'/receipts/{mine}/pdf').status_code, 302, who)
        self.assertEqual(a.get(f'/receipts/{theirs}/pdf').status_code, 302)
        page = a.get('/my-receipts').get_data(as_text=True)
        self.assertIn(self.row(mine)['serial'], page)
        self.assertNotIn(self.row(theirs)['serial'], page)
        self.fin.post(f'/receipts/{mine}/cancel', data={'reason': 'Issued in error'})
        self.assertEqual(a.get(f'/receipts/{mine}/pdf').status_code, 302)                  # a member never downloads a cancelled one
        self.assertNotIn(self.row(mine)['serial'], a.get('/my-receipts').get_data(as_text=True))
        self.assertEqual(self.fin.get(f'/receipts/{mine}/pdf').status_code, 200)           # finance keeps it on file

    def test_the_old_pdf_address_goes_to_the_issued_receipt(self):
        self.gift('memberA', 100)
        rid = self.issue('memberA')
        r = self.client('memberA', role='member').get(f"/finance/receipt/{self.mid['memberA']}/pdf?year={YEAR}")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers['Location'].endswith(f'/receipts/{rid}/pdf'))

    def test_every_page_opens_for_everyone_signed_in(self):
        for r in ALL_ROLES:
            self.assertEqual(self.client(r + '_u').get('/my-receipts').status_code, 200, r)
        self.assertIn('My Receipts', self.client('member_u').get('/').get_data(as_text=True))
        self.assertIn('Official Receipts', self.fin.get('/').get_data(as_text=True))
        self.assertNotIn('Official Receipts', self.client('member_u').get('/').get_data(as_text=True))


@unittest.skipUnless(pypdf, 'pypdf not installed')
class PdfHasEverythingCraAsksFor(ReceiptCase):
    def test_required_items_are_on_the_receipt(self):
        self.gift('memberA', 60.5, f'{YEAR}-02-02'); self.gift('memberA', 40, f'{YEAR}-08-08')
        rid = self.issue('memberA')
        t = pdf_text(self.fin.get(f'/receipts/{rid}/pdf').get_data())
        for needle in ('OFFICIAL RECEIPT FOR INCOME TAX PURPOSES', 'Test Church Inc.', '1 Main St, Edmonton, AB T5S 2X4',
                       'Registered charity no. 123456789RR0001', f'{YEAR}-00001', 'Place issued', 'Edmonton, Alberta', 'Date issued',
                       _pretty(date.today().isoformat()), 'Gift(s) received', f'Year {YEAR}', 'Received from', 'memberA T', '5 Elm Road, Edmonton, AB',
                       'Amount of gift', '$100.50', 'Value of any advantage', '$0.00', 'ELIGIBLE AMOUNT OF GIFT',
                       'Description of advantage', 'Pat Treasurer', 'Treasurer', 'Signature of authorised individual', 'canada.ca/charities-giving'):
            self.assertIn(needle, t)

    def test_a_single_gift_shows_its_own_date(self):
        self.gift('memberA', 25, f'{YEAR}-11-11')
        t = pdf_text(self.fin.get(f"/receipts/{self.issue('memberA')}/pdf").get_data())
        self.assertIn(_pretty(f'{YEAR}-11-11'), t)

    def test_markup_in_names_cannot_break_or_inject(self):
        with m.app.app_context():
            m.execute_db("UPDATE members SET first_name=?, last_name=?, address=? WHERE id=?",
                         ['<b>Tom</b> & Jerry', '<script>x</script>', '1 <i>Odd</i> St & Co', self.mid['memberA']])
        try:
            self.gift('memberA', 10)
            r = self.fin.get(f"/receipts/{self.issue('memberA')}/pdf")
            self.assertEqual((r.status_code, r.headers['Content-Type']), (200, 'application/pdf'))
            t = pdf_text(r.get_data())
            self.assertIn('<b>Tom</b> & Jerry', t)
            self.assertIn('1 <i>Odd</i> St & Co', t)
        finally:
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='memberA', last_name='T', address='5 Elm Road, Edmonton, AB' WHERE id=?", [self.mid['memberA']])

    def test_many_gifts_flow_onto_more_pages(self):
        for i in range(120):
            self.gift('memberA', 1 + i % 5, f'{YEAR}-{1 + i % 12:02d}-{1 + i % 27:02d}')
        r = self.fin.get(f"/receipts/{self.issue('memberA')}/pdf")
        reader = pypdf.PdfReader(io.BytesIO(r.get_data()))
        self.assertGreater(len(reader.pages), 1)
        self.assertIn('Receipt no.', pdf_text(r.get_data()))


def _pretty(iso):
    from datetime import datetime
    return datetime.strptime(iso, '%Y-%m-%d').strftime('%B %d, %Y')


class EmailNotice(ReceiptCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        self._orig = m.send_notification_email
        m.send_notification_email = lambda to, subj, html: (self.sent.append((to, subj, html)), True)[1]
        with m.app.app_context():
            m.execute_db("UPDATE email_settings SET smtp_user='u@x.ca', smtp_password='pw'")

    def tearDown(self):
        m.send_notification_email = self._orig

    def test_notice_is_escaped_links_to_the_portal_and_is_sent_once(self):
        with m.app.app_context():
            m.execute_db("UPDATE members SET first_name='<u>Z</u>' WHERE id=?", [self.mid['memberA']])
            m.execute_db("UPDATE church_settings SET receipt_charity_name='Acme <b>Church</b>'")
        try:
            self.gift('memberA', 100)
            rid = self.issue('memberA')
            self.fin.post(f'/receipts/{rid}/email')
            to, subj, html = self.sent[-1]
            self.assertEqual(to, ['memberA@t.ca'])
            self.assertIn(f'{YEAR}-00001', subj)
            self.assertIn('&lt;u&gt;Z&lt;/u&gt;', html)
            self.assertIn('Acme &lt;b&gt;Church&lt;/b&gt;', html)
            self.assertNotIn('<u>Z</u>', html)
            self.assertIn('/my-receipts', html)
            self.assertIn('$100.00', html)
            self.assertEqual(self.row(rid)['emailed_on'], date.today().isoformat())
        finally:
            with m.app.app_context():
                m.execute_db("UPDATE members SET first_name='memberA' WHERE id=?", [self.mid['memberA']])

    def test_email_everyone_skips_those_already_told_and_counts_failures(self):
        self.gift('memberA', 10); self.gift('outsider', 20)
        a, b = self.issue('memberA'), self.issue('outsider')
        with m.app.app_context():
            m.execute_db("UPDATE members SET email=NULL WHERE id=?", [self.mid['outsider']])
        r = self.fin.post('/finance/receipts/send-all', data={'year': str(YEAR)}, follow_redirects=True)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Notified 1 donor', r.get_data(as_text=True))
        self.assertIn('1 could not be emailed', r.get_data(as_text=True))
        self.fin.post('/finance/receipts/send-all', data={'year': str(YEAR)})
        self.assertEqual(len(self.sent), 1)                                                 # memberA is not emailed twice
        self.assertIsNotNone(self.row(a)['emailed_on'])
        self.assertIsNone(self.row(b)['emailed_on'])

    def test_a_cancelled_receipt_is_never_announced(self):
        self.gift('memberA', 10)
        rid = self.issue('memberA')
        self.fin.post(f'/receipts/{rid}/cancel', data={'reason': 'oops'})
        r = self.fin.post(f'/receipts/{rid}/email', follow_redirects=True)
        self.assertEqual(self.sent, [])
        self.assertIn('Only an issued receipt can be emailed', r.get_data(as_text=True))


class MoneyPrecision(ReceiptCase):
    @unittest.skipUnless(m.USE_POSTGRES, 'Postgres only')
    def test_amount_columns_are_double_precision_and_exact_to_the_cent(self):
        with m.app.app_context():
            kinds = {r['table_name']: r['data_type'] for r in m.query_db(
                """SELECT table_name, data_type FROM information_schema.columns
                   WHERE table_schema='public' AND column_name IN ('amount','gift_total','eligible_amount')
                   AND table_name IN ('donations','expenses','receipts')""")}
        self.assertEqual(set(kinds.values()), {'double precision'}, kinds)
        did = self.gift('memberA', 123456.78)
        self.assertEqual(self.n("SELECT amount FROM donations WHERE id=?", did), 123456.78)

    @unittest.skipUnless(m.USE_POSTGRES, 'Postgres only')
    def test_existing_single_precision_columns_are_converted_on_startup(self):
        with m.app.app_context():
            m.execute_db("ALTER TABLE donations ALTER COLUMN amount TYPE REAL")
        self.assertEqual(self.n("SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name='donations' AND column_name='amount'"), 'real')
        amounts = [1234.56, 99999.99, 0.1, 100000.01, 5.0]
        for amt in amounts:
            self.gift('memberA', amt)
        m.init_db()
        self.assertEqual(self.n("SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name='donations' AND column_name='amount'"), 'double precision')
        with m.app.app_context():
            kept = [r['amount'] for r in m.query_db("SELECT amount FROM donations WHERE member_id=? ORDER BY id", [self.mid['memberA']])]
        self.assertEqual(kept, amounts)                          # the cents survive the conversion (99,999.99 must NOT become 100,000.00)


class FirstReceiptYear(ReceiptCase):
    """Official receipts in this app start with 2027 (earlier years are receipted outside the app)."""
    def setUp(self):
        super().setUp()
        with m.app.app_context():
            m.execute_db("UPDATE church_settings SET receipt_first_year=NULL")          # back to the built-in default, 2027

    OLD = 2024                                           # a year that is before 2027 no matter when the tests are run

    def test_the_default_first_year_is_2027(self):
        from blueprints.receipts import first_receipt_year
        with m.app.app_context():
            self.assertEqual(first_receipt_year(), 2027)

    def test_earlier_years_are_refused_with_a_clear_reason(self):
        self.gift('memberA', 100, f'{self.OLD}-03-01')
        r = self.fin.post('/receipts/issue', data={'year': str(self.OLD), 'member_id': str(self.mid['memberA'])}, follow_redirects=True)
        self.assertIn('from 2027 onward', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)
        self.fin.post('/receipts/issue', data={'year': str(self.OLD), 'member_id': 'all'})
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)

    def test_the_register_starts_at_2027_and_never_lists_earlier_years(self):
        self.gift('memberA', 100, f'{self.OLD}-03-01')
        r = self.fin.get(f'/receipts?year={self.OLD}', follow_redirects=False)
        h = r.get_data(as_text=True)
        self.assertIn('start with <strong>2027</strong>', h)
        self.assertIn('Ready to receipt for 2027', h)                                  # asked for an earlier year: shown 2027 instead
        self.assertNotIn(f'year={self.OLD}"', h)
        self.assertNotIn('memberA T</strong>', h)                                      # last year's gift isn't offered a receipt
        self.assertIn('year=2027', h)

    def test_old_bad_gifts_are_not_reported_but_new_ones_are(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method) VALUES (?,?,?,'cash')", [self.mid['memberA'], -5, '2019-04-01'])
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method) VALUES (?,?,?,'cash')", [self.mid['memberA'], -7, '2028-04-01'])
        h = self.fin.get('/receipts?year=2027').get_data(as_text=True)
        self.assertIn('is not a positive number', h)
        self.assertEqual(h.count('is not a positive number'), 1)                      # only the 2028 one

    def test_super_admin_can_move_the_first_year_and_it_is_validated(self):
        sa = self.client('super_admin_u')
        for bad in ('1999', 'abc', '2101', '20.5'):
            sa.post('/receipts/settings', data={'receipt_signer_name': 'Pat', 'receipt_first_year': bad})
            self.assertIsNone(self.n("SELECT receipt_first_year FROM church_settings"), bad)
        sa.post('/receipts/settings', data={'receipt_charity_name': 'Test Church', 'receipt_place': 'Edmonton', 'receipt_signer_name': 'Pat',
                                             'receipt_signer_title': 'Treasurer', 'receipt_first_year': str(YEAR)})
        self.assertEqual(self.n("SELECT receipt_first_year FROM church_settings"), YEAR)
        self.gift('memberA', 100, f'{YEAR}-03-01')
        self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid['memberA'])})
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 1)
        self.assertIn('receipt_first_year', self.audit('RECEIPT_SETTINGS_CHANGED')[-1]['detail'])


if __name__ == '__main__':
    unittest.main()
