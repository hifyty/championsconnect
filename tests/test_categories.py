"""Giving & expense categories: manage them, hide them, keep them off receipts."""
import json
import re
import unittest
from datetime import date

from test_access_control import Base, m, is_blocked, ALL_ROLES, SUPER

FIN = SUPER | {'finance_admin', 'finance'}
YEAR = date.today().year - 1


class CategoryCase(Base):
    def setUp(self):
        with m.app.app_context():
            for t in ('receipts', 'donations', 'expenses'):
                m.execute_db(f"DELETE FROM {t}")
            m.execute_db("DELETE FROM finance_categories WHERE name LIKE ?", ['T-%'])
            m.execute_db("UPDATE finance_categories SET is_active=1, kind='both', receiptable=1")
            m.execute_db("""UPDATE church_settings SET org_name='Test Church', org_address='1 Main St, Edmonton, AB', org_city='Edmonton',
                cra_number='123456789 RR0001', receipt_charity_name='Test Church', receipt_place='Edmonton', receipt_signer_name='Pat', receipt_signer_title='Treasurer', receipt_first_year=2000""")
            m.execute_db("UPDATE members SET address='5 Elm Rd, Edmonton' WHERE id=?", [self.mid['memberA']])
        self.fin = self.client('finance_admin_u')
        self.floor = self.n("SELECT COALESCE(MAX(id),0) FROM audit_log")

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

    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def audit(self, action):
        with m.app.app_context():
            return [dict(r) for r in m.query_db("SELECT * FROM audit_log WHERE action=? AND id>? ORDER BY id", [action, self.floor])]

    def add(self, name, **kw):
        data = {'name': name, 'kind': 'giving', 'receiptable': 'on', 'color': '#336699'}
        data.update({k: v for k, v in kw.items() if v is not None})
        for k in [k for k, v in kw.items() if v is None]:
            data.pop(k, None)
        self.fin.post('/finance/categories/add', data=data)
        return self.n("SELECT id FROM finance_categories WHERE name=?", name) if self.n("SELECT COUNT(*) FROM finance_categories WHERE name=?", name) else None

    def gift(self, cat_id, amount=50, who='memberA', when=None):
        with m.app.app_context():
            m.execute_db("INSERT INTO donations (member_id, amount, donation_date, payment_method, category_id) VALUES (?,?,?,'cash',?)",
                         [self.mid[who], amount, when or f'{YEAR}-03-01', cat_id])

    def page(self, client, path):
        return client.get(path).get_data(as_text=True)

    def select_options(self, html, select_marker):
        """The option labels of the <select> that contains `select_marker`."""
        i = html.index(select_marker)
        block = html[html.rindex('<select', 0, i):html.index('</select>', i)]
        return re.findall(r'<option value="(\d*)"[^>]*>([^<]*)<', block)


class ManagingCategories(CategoryCase):
    def test_only_finance_roles_manage_categories(self):
        cid = self.add('T-Existing')
        for r in ALL_ROLES:
            c = self.client(r + '_u')
            self.assertEqual(c.get('/finance/categories').status_code == 200, r in FIN, r)
            if r in FIN:
                continue
            for path, data in (('/finance/categories/add', {'name': 'T-Hack', 'kind': 'giving'}), (f'/finance/categories/{cid}/edit', {'name': 'T-Hack', 'kind': 'giving'}),
                               (f'/finance/categories/{cid}/toggle', {}), (f'/finance/categories/{cid}/delete', {})):
                self.assertTrue(is_blocked(c.post(path, data=data)), f'{r} {path}')
        self.assertEqual(self.n("SELECT name FROM finance_categories WHERE id=?", cid), 'T-Existing')

    def test_existing_categories_keep_working_after_the_upgrade(self):
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE kind IS NULL OR is_active IS NULL OR receiptable IS NULL"), 0)
        self.assertGreater(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Tithes' AND is_active=1 AND kind='both' AND receiptable=1"), 0)

    def test_adding_and_the_rules(self):
        before = self.n("SELECT COUNT(*) FROM finance_categories")
        for bad in ({'name': ''}, {'name': 'T-' + 'x' * 60}, {'name': 'tithes'}, {'name': 'TITHES'}, {'name': 'T-Ok', 'kind': 'weird'},
                    {'name': 'T-Ok', 'color': 'red'}, {'name': 'T-Ok', 'color': '#12345'}, {'name': 'T-Ok', 'description': 'd' * 201}):
            with self.subTest(bad=bad):
                self.fin.post('/finance/categories/add', data={**{'kind': 'giving', 'color': '#336699'}, **bad})
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories"), before)
        cid = self.add('T-Building Project', description='New sanctuary', receiptable='on')
        self.assertIsNotNone(cid)
        row = self.n("SELECT receiptable FROM finance_categories WHERE id=?", cid)
        self.assertEqual(row, 1)
        self.assertIn('Building Project', self.audit('CATEGORY_ADDED')[-1]['target_name'])
        self.assertIn('T-Building Project', self.page(self.fin, '/finance/categories'))
        off = self.add('T-Dues', kind='both', receiptable=None)                              # checkbox left unticked
        self.assertEqual(self.n("SELECT receiptable FROM finance_categories WHERE id=?", off), 0)
        self.assertIn('NOT on tax receipts', self.audit('CATEGORY_ADDED')[-1]['detail'])

    def test_names_are_escaped(self):
        self.add('T-<script>alert(1)</script>', description='<img src=x onerror=alert(2)>')
        h = self.page(self.fin, '/finance/categories')
        self.assertNotIn('<script>alert(1)</script>', h)
        self.assertNotIn('<img src=x', h)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', h)

    def test_editing_logs_what_changed_and_rename_keeps_history(self):
        cid = self.add('T-Old Name')
        self.gift(cid)
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'T-New Name', 'kind': 'giving', 'color': '#112233', 'description': 'changed'})
        self.assertEqual(self.n("SELECT name FROM finance_categories WHERE id=?", cid), 'T-New Name')
        d = self.audit('CATEGORY_EDITED')[-1]['detail']
        self.assertIn('name: T-Old Name → T-New Name', d)
        self.assertIn('receiptable', d)
        self.assertEqual(self.n("SELECT COUNT(*) FROM donations WHERE category_id=?", cid), 1)               # the gift is still there
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'tithes', 'kind': 'giving', 'color': '#112233'})
        self.assertEqual(self.n("SELECT name FROM finance_categories WHERE id=?", cid), 'T-New Name')       # can't clash with another name

    def test_kind_cannot_be_changed_away_from_what_is_already_recorded(self):
        cid = self.add('T-Both', kind='both')
        self.gift(cid)
        with m.app.app_context():
            m.execute_db("INSERT INTO expenses (category_id, description, amount, expense_date, payment_method) VALUES (?,?,?,?,?)", [cid, 'x', 5, f'{YEAR}-01-01', 'cash'])
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'T-Both', 'kind': 'expense', 'color': '#336699'})
        self.assertEqual(self.n("SELECT kind FROM finance_categories WHERE id=?", cid), 'both')
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'T-Both', 'kind': 'giving', 'color': '#336699'})
        self.assertEqual(self.n("SELECT kind FROM finance_categories WHERE id=?", cid), 'both')

    def test_only_unused_categories_can_be_deleted(self):
        used, unused = self.add('T-Used'), self.add('T-Unused')
        self.gift(used)
        r = self.fin.post(f'/finance/categories/{used}/delete', follow_redirects=True)
        self.assertIn('can’t be deleted', r.get_data(as_text=True))
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE id=?", used), 1)
        self.fin.post(f'/finance/categories/{unused}/delete')
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE id=?", unused), 0)
        self.assertEqual(len(self.audit('CATEGORY_DELETED')), 1)


class WhereTheyAppear(CategoryCase):
    def test_giving_expense_and_both_go_to_the_right_dropdowns(self):
        g, e, b = self.add('T-GiveOnly', kind='giving'), self.add('T-SpendOnly', kind='expense'), self.add('T-Either', kind='both')
        h = self.page(self.fin, '/finance')
        add_gift = self.select_options(h[h.index('id="addDonationModal"'):], 'name="category_id"')
        names_gift = [n_ for _, n_ in add_gift]
        self.assertIn('T-GiveOnly', names_gift); self.assertIn('T-Either', names_gift); self.assertNotIn('T-SpendOnly', names_gift)
        exp = self.select_options(h[h.index('id="addExpenseModal"'):], 'name="category_id"')
        names_exp = [n_ for _, n_ in exp]
        self.assertIn('T-SpendOnly', names_exp); self.assertIn('T-Either', names_exp); self.assertNotIn('T-GiveOnly', names_exp)

    def test_hidden_categories_leave_the_new_entry_forms_but_not_the_history(self):
        cid = self.add('T-Retired')
        self.gift(cid)
        self.fin.post(f'/finance/categories/{cid}/toggle')
        self.assertEqual(self.n("SELECT is_active FROM finance_categories WHERE id=?", cid), 0)
        h = self.page(self.fin, '/finance')
        add_gift = [n_ for _, n_ in self.select_options(h[h.index('id="addDonationModal"'):], 'name="category_id"')]
        self.assertNotIn('T-Retired', add_gift)
        edit = [n_ for _, n_ in self.select_options(h, 'id="editDonCat"')]
        self.assertIn('T-Retired (hidden)', edit)                                           # an existing gift can still keep it
        self.assertIn('T-Retired', h)                                                       # and the totals still show it
        import os
        os.environ['STRIPE_SECRET_KEY'] = 'sk_test_dummy'                                   # the Give page only lists categories when card giving is on
        try:
            member = self.client('memberA', role='member')
            self.assertIn('Tithes', self.page(member, '/give'))                             # (proves the list really is shown)
            self.assertNotIn('T-Retired', self.page(member, '/give'))
            self.fin.post(f'/finance/categories/{cid}/toggle')
            self.assertIn('T-Retired', self.page(member, '/give'))
        finally:
            os.environ.pop('STRIPE_SECRET_KEY', None)

    def test_new_entries_cannot_use_a_hidden_or_wrong_kind_of_category(self):
        hidden, spend, live = self.add('T-Hidden'), self.add('T-Spend', kind='expense'), self.add('T-Live')
        self.fin.post(f'/finance/categories/{hidden}/toggle')
        base = {'amount': '25', 'donation_date': f'{YEAR}-05-05', 'payment_method': 'cash'}
        for cat in (hidden, spend):
            before = self.n("SELECT COUNT(*) FROM donations")
            r = self.fin.post('/finance/donate', data={**base, 'category_id': str(cat)}, follow_redirects=True)
            self.assertIn('not available for gifts', r.get_data(as_text=True))
            self.assertEqual(self.n("SELECT COUNT(*) FROM donations"), before)
        self.fin.post('/finance/donate', data={**base, 'category_id': str(live)})
        self.assertEqual(self.n("SELECT COUNT(*) FROM donations WHERE category_id=?", live), 1)
        r = self.fin.post('/finance/expense', data={'description': 'x', 'amount': '9', 'expense_date': f'{YEAR}-05-05', 'category_id': str(live), 'payment_method': 'cash'}, follow_redirects=True)
        self.assertIn('not available for expenses', r.get_data(as_text=True))              # a giving-only category can't be used for an expense
        self.assertEqual(self.n("SELECT COUNT(*) FROM expenses WHERE category_id=?", live), 0)

    def test_an_existing_gift_can_keep_its_hidden_category_when_edited(self):
        cid = self.add('T-Kept')
        self.gift(cid)
        did = self.n("SELECT MAX(id) FROM donations")
        self.fin.post(f'/finance/categories/{cid}/toggle')
        edit = {'amount': '75', 'donation_date': f'{YEAR}-03-01', 'payment_method': 'cash', 'member_id': str(self.mid['memberA']),
                'category_id': str(cid), 'reason': 'typo'}
        self.fin.post(f'/finance/donation/{did}/edit', data=edit)
        self.assertEqual(self.n("SELECT amount FROM donations WHERE id=?", did), 75.0)

    def test_online_giving_refuses_a_category_that_is_not_offered(self):
        import os
        spend = self.add('T-Spend2', kind='expense')
        os.environ['STRIPE_SECRET_KEY'] = 'sk_test_dummy'
        try:
            r = self.client('memberA', role='member').post('/give/checkout', data={'amount': '20', 'frequency': 'once', 'category_id': str(spend)}, follow_redirects=True)
            self.assertIn('choose a giving category', r.get_data(as_text=True))
        finally:
            os.environ.pop('STRIPE_SECRET_KEY', None)

    def test_csv_import_only_matches_categories_that_are_available(self):
        import io
        live, hidden = self.add('T-ImportLive'), self.add('T-ImportHidden')
        self.fin.post(f'/finance/categories/{hidden}/toggle')
        csv_text = "date,donor_name,amount,category,notes\n" + f"{YEAR}-02-02,Ann,10,T-ImportLive,a\n{YEAR}-02-03,Bob,20,T-ImportHidden,b\n"
        self.fin.post('/finance/import', data={'csv_file': (io.BytesIO(csv_text.encode()), 'g.csv'), 'import_type': 'generic'}, content_type='multipart/form-data')
        self.assertEqual(self.n("SELECT category_id FROM donations WHERE notes='a'"), live)
        self.assertIsNone(self.n("SELECT category_id FROM donations WHERE notes='b'"))


class TaxReceiptSwitch(CategoryCase):
    def issue(self):
        self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': str(self.mid['memberA'])})
        return self.n("SELECT MAX(id) FROM receipts")

    def test_gifts_in_a_category_not_on_receipts_are_left_off(self):
        on, off = self.add('T-Charitable'), self.add('T-Dues', receiptable=None)
        self.gift(on, 100); self.gift(off, 40)
        rid = self.issue()
        with m.app.app_context():
            r = dict(m.query_db("SELECT * FROM receipts WHERE id=?", [rid], one=True))
        self.assertEqual((r['gift_total'], r['gifts_count']), (100.0, 1))
        self.assertEqual([g['category'] for g in json.loads(r['gifts_json'])], ['T-Charitable'])
        h = self.page(self.fin, f'/receipts?year={YEAR}')
        self.assertIn('not on tax receipts', h)
        self.assertIn('1 gift ($40.00)', h)

    def test_a_donor_with_only_non_receiptable_gifts_is_not_offered_a_receipt_or_a_false_error(self):
        off = self.add('T-OnlyDues', receiptable=None)
        self.gift(off, 30, 'memberA')
        h = self.page(self.fin, f'/receipts?year={YEAR}')
        self.assertNotIn('memberA T</strong>', h)                                           # not in the "ready to receipt" list
        r = self.fin.post('/receipts/issue', data={'year': str(YEAR), 'member_id': 'all'}, follow_redirects=True)
        self.assertNotIn('could not be issued', r.get_data(as_text=True))                   # and 'issue all' doesn't complain about them
        self.assertEqual(self.n("SELECT COUNT(*) FROM receipts"), 0)

    def test_flipping_the_switch_after_issuing_flags_the_receipt_and_keeps_its_snapshot(self):
        cid = self.add('T-Flip')
        self.gift(cid, 100)
        rid = self.issue()
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'T-Flip', 'kind': 'giving', 'color': '#336699'})          # unticks "on tax receipts"
        with m.app.app_context():
            r = dict(m.query_db("SELECT * FROM receipts WHERE id=?", [rid], one=True))
        self.assertEqual(r['gift_total'], 100.0)                                              # what was issued is unchanged
        self.assertIn('Gifts changed since issued', self.page(self.fin, f'/receipts?year={YEAR}'))

    def test_renaming_a_category_does_not_rewrite_an_issued_receipt(self):
        cid = self.add('T-Before')
        self.gift(cid, 60)
        rid = self.issue()
        self.fin.post(f'/finance/categories/{cid}/edit', data={'name': 'T-After', 'kind': 'giving', 'color': '#336699', 'receiptable': 'on'})
        with m.app.app_context():
            r = dict(m.query_db("SELECT * FROM receipts WHERE id=?", [rid], one=True))
        self.assertEqual(json.loads(r['gifts_json'])[0]['category'], 'T-Before')


if __name__ == '__main__':
    unittest.main()
