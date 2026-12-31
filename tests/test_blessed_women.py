"""The ministry formerly called Women of Zion is now Blessed Women."""
import unittest

from test_access_control import Base, m


class BlessedWomen(Base):
    def n(self, sql, *args):
        with m.app.app_context():
            row = m.query_db(sql, list(args), one=True)
            return next(iter(row.values())) if isinstance(row, dict) else row[0]

    def test_new_page_old_address_and_ministries_card(self):
        c = m.app.test_client()
        r = c.get('/ministries/blessed-women')
        self.assertEqual(r.status_code, 200)
        h = r.get_data(as_text=True)
        self.assertIn('Blessed Women', h)
        self.assertNotIn('Women of Zion', h)
        old = c.get('/ministries/women-of-zion')
        self.assertEqual(old.status_code, 301)
        self.assertTrue(old.headers['Location'].endswith('/ministries/blessed-women'))
        card = c.get('/ministries').get_data(as_text=True)
        self.assertIn('Blessed Women', card)
        self.assertNotIn('Women of Zion', card)
        self.assertIn('href="/ministries/blessed-women"', card)

    def test_events_and_news_use_the_new_name_and_show_on_the_page(self):
        with m.app.app_context():
            m.execute_db("INSERT INTO events (title,event_date,event_type) VALUES ('Tea Morning','2099-04-01','Blessed Women')")
            m.execute_db("INSERT INTO news_posts (title,body,category,is_published) VALUES ('Sisters update','hello','blessedwomen',1)")
        h = m.app.test_client().get('/ministries/blessed-women').get_data(as_text=True)
        self.assertIn('Tea Morning', h)
        self.assertIn('Sisters update', h)
        self.assertIn('Blessed Women', self.client('events_admin_u').get('/events').get_data(as_text=True))
        self.assertIn('blessedwomen', self.client('content_admin_u').get('/news').get_data(as_text=True))

    def test_existing_data_follows_the_new_name(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM finance_categories WHERE name IN ('Women of Zion','Blessed Women')")
            m.execute_db("INSERT INTO finance_categories (name, description) VALUES ('Women of Zion','Giving designated for the Women of Zion ministry')")
            m.execute_db("INSERT INTO events (title,event_date,event_type) VALUES ('Old tag','2099-05-01','Women of Zion')")
            m.execute_db("INSERT INTO news_posts (title,body,category,is_published) VALUES ('Old cat','x','zion',1)")
            m.execute_db("INSERT INTO faq_entries (question, answer, keywords) VALUES (?,?,?)",
                         ['About Women of Zion', 'Women of Zion meets monthly', 'women zion'])
        m.init_db()
        self.assertEqual(self.n("SELECT COUNT(*) FROM events WHERE event_type='Women of Zion'"), 0)
        self.assertEqual(self.n("SELECT event_type FROM events WHERE title='Old tag'"), 'Blessed Women')
        self.assertEqual(self.n("SELECT category FROM news_posts WHERE title='Old cat'"), 'blessedwomen')
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Women of Zion'"), 0)
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Blessed Women'"), 1)
        self.assertEqual(self.n("SELECT answer FROM faq_entries WHERE question LIKE ?", 'About Blessed%'), 'Blessed Women meets monthly')
        self.assertEqual(self.n("SELECT keywords FROM faq_entries WHERE question LIKE ?", 'About Blessed%'), 'women zion')
        m.init_db()                                                                     # running again changes nothing and doesn't fail
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Blessed Women'"), 1)

    def test_a_clash_with_an_existing_category_is_left_alone_not_a_crash(self):
        with m.app.app_context():
            m.execute_db("DELETE FROM finance_categories WHERE name IN ('Women of Zion','Blessed Women')")
            m.execute_db("INSERT INTO finance_categories (name) VALUES ('Women of Zion')")
            m.execute_db("INSERT INTO finance_categories (name) VALUES ('Blessed Women')")
        m.init_db()
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Women of Zion'"), 1)
        self.assertEqual(self.n("SELECT COUNT(*) FROM finance_categories WHERE name='Blessed Women'"), 1)
        with m.app.app_context():
            m.execute_db("DELETE FROM finance_categories WHERE name='Women of Zion'")


if __name__ == '__main__':
    unittest.main()
