# Champions Connect — Church Management System

A full-featured, mobile-responsive church management platform built for Champions Community Church, Edmonton, Alberta. Manages members, finances, choir, house fellowships, events, news, and more — all from one web app.

---

## What the App Does Right Now

### 👥 Member Management
- Full member directory with search and status filtering
- Add, edit, view and deactivate members
- Member profiles: name, email, phone, address, join date, emergency contacts
- Export full member list to CSV
- Automatic mailing list management

### 🔐 User Accounts & Roles
- Self-registration with name, email, phone, and optional house fellowship selection
- Fellowship section reveals on signup once basic details are filled — smooth single-page experience
- Accounts activate immediately — no waiting for approval
- Admin receives email notification of every new signup (requires SMTP setup)
- Six permission levels:

| Role | Access |
|---|---|
| 👑 Super Admin | Everything — full control |
| 💰 Finance Admin | Donations, expenses, receipts, QuickBooks |
| 🎵 Choir Admin | Roster, attendance, songs, duty roster |
| 📰 Content Admin | News, blog posts, prayer verses, scripture |
| 📅 Events Admin | Events creation and management |
| 👤 Member | My portal, my giving, fellowship, news |

- Admin can link user accounts to member profiles (auto-link by email or manual)
- Password reset by admin or by member themselves

### 🏠 House Fellowship Module
- Create and manage multiple house fellowships
- Member roster per fellowship with leader/member roles
- Fellowship announcements (leader posts, members read)
- Prayer request board per fellowship
- Fellowship-level attendance tracking
- Fellowship events calendar
- Members request fellowship transfers — leader or admin approves or declines
- Member dashboard shows their fellowship with meeting day, time, and location

### 💰 Finance & Donations
- Record donations against member profiles (finance admin only)
- Multiple finance categories with colour coding
- Expense tracking
- Monthly giving breakdowns and category summaries
- Bulk donation import via CSV
- Members view only their own giving — fully scoped, no access to other members' data
- **Official CRA tax receipt PDF** — members download their own annual receipt from My Portal
  - Includes: church name & CRA registration number, member details, category breakdown, itemized donations, year-by-year summary, signature lines
- QuickBooks Online sync (import from QB and export to QB)
- Export donation data to CSV

### 🎵 Choir Management
- Choir member roster with active/inactive status
- Voice part tracking (Soprano, Alto, Tenor, Bass)
- Choir module hidden from non-choir members automatically
- Service attendance tracking (present/absent/late/excused)
- Rehearsal attendance logging
- Song library with key, tempo, tags
- Duty roster — assign members to service duties
- Duty reminders via email
- Export roster to CSV

### 📰 News & Blog
- Publish and pin news posts and blog articles
- Members like and comment on posts
- Daily scripture verse (rotates automatically)
- Prayer verse of the day

### 📅 Events
- Church-wide event calendar
- Event detail pages with description, date, time, location, flyer upload
- Visible to all logged-in members

### 📧 Mass Email
- Email blasts to all members or filtered subsets
- Configurable SMTP (Gmail, Brevo, Mailgun, Resend)
- Full email log
- Annual giving receipts bulk-emailed to all members

### 📱 Mobile Responsive
- Hamburger menu with slide-in sidebar on mobile
- Bottom navigation bar on phones (Home, Fellowship, Events, News, Me)
- Forms optimised for mobile (no auto-zoom on iOS)
- Modals slide up from bottom like native app sheets

### 👤 My Portal (Member Self-Service)
- Dashboard scoped entirely to the logged-in member
- View own profile, upcoming duties, giving history
- Download PDF tax receipt for any year — no admin needed
- View own fellowship with announcements and upcoming events
- Request fellowship transfer
- Change password

### 🙋 Live Q&A
- Admin creates a Q&A session with a shareable code
- Audience joins via code — no login required
- Submit and upvote questions
- Admin moderates: approve, pin, dismiss
- Presenter view for live display

### ⚙️ Settings & Integrations
- SMTP email configuration
- SMS/reminder settings
- QuickBooks Online OAuth connection
- Social media feed settings

---

## Features Still To Build

| # | Feature | Priority |
|---|---|---|
| 1 | Event RSVP — members confirm attendance | High |
| 2 | CRA registration number & church address configurable in Settings | High — needed before launch |
| 3 | Birthday & anniversary reminders | Medium |
| 4 | Song bank — choir members mark songs they know | Low |
| 5 | In-app giving / Stripe integration | Future |
| 6 | Fellowship group chat | Future |

---

## Hosting — Getting Live This Week

### Option A — Railway.app ⭐ Recommended
**Cost:** Free tier available · $5/month for always-on  
**Time to deploy:** ~30 minutes

```bash
# Step 1 — Create two required files in your project root

# Procfile
echo "web: python app.py" > Procfile

# requirements.txt
echo -e "flask\nreportlab" > requirements.txt

# Step 2 — Push to GitHub
git add .
git commit -m "Production ready"
git push

# Step 3 — Deploy
# Go to railway.app → sign up with GitHub
# New Project → Deploy from GitHub repo → select championsconnect
# Add environment variable: SECRET_KEY = (any long random string)
# Railway detects Python/Flask and deploys automatically
# Get a free .railway.app URL instantly
# Optional: Settings → Domains → add your own domain
```

### Option B — Render.com
**Cost:** Free tier · $7/month always-on  
Same process as Railway. Free tier sleeps after 15 min of inactivity.

### Option C — PythonAnywhere
**Cost:** $5/month (Hacker plan)  
Designed for Python/Flask. Upload code, configure WSGI file, done.

---

## Launch Checklist

### Must do before going live

- [ ] **Create `Procfile`** in project root: `web: python app.py`
- [ ] **Create `requirements.txt`**: `flask` and `reportlab` on separate lines
- [x] **Default admin password is now forced to change on first login** (handled automatically by the app — no action needed)
- [ ] **Configure SMTP email** so new member notifications work
  - Gmail App Password is easiest and free
  - Guide: myaccount.google.com → Security → 2-Step Verification → App Passwords
  - Enter in app: Mass Email → Email Settings
- [ ] **Update CRA registration number** on PDF receipts (currently placeholder)
- [ ] **Update church address** on PDF receipts (currently hardcoded)
- [ ] **Update the 3 seeded fellowships** with real names, days, times, locations, leaders
- [ ] **Push all code to GitHub** and deploy

### Should do before launch

- [ ] Add real member records (or import via CSV)
- [ ] Record a test donation and verify PDF receipt downloads correctly
- [ ] Test signup flow on a phone — go to /signup
- [ ] Assign choir members so choir module shows for them
- [ ] Set up a custom domain (e.g. connect.championschoir.ca)
- [ ] Pin a welcome news post on the dashboard

### Nice to have

- [ ] Upload church logo to auth pages
- [ ] Add real prayer verses to the rotation
- [ ] Add real church events

---

## Local Development

```bash
# Install dependencies
pip3 install flask reportlab

# Run the app
cd church_app_full
python3 app.py

# Access at
http://localhost:5001

# First login: email admin@championschoir.ca, with the password set up for
# your deployment. The app now forces a password change on first login if
# it's still on the original seeded default, so there's no live default
# credential published here.
```

---

## File Structure

```
church_app_full/
├── app.py              # All routes, logic, database (3800+ lines)
├── church.db           # SQLite database — all data lives here
├── Procfile            # For Railway/Render deployment
├── requirements.txt    # Python dependencies
├── README.md           # This file
├── static/
│   └── css/style.css   # All styles — mobile responsive
└── templates/          # 38 Jinja2 HTML templates
    ├── base.html        # Master layout — sidebar, nav, topbar
    ├── dashboard.html   # Home (admin command centre + member personal view)
    ├── portal.html      # Member self-service portal
    ├── finance.html     # Finance admin + member giving view
    └── fellowship_*.html  # House fellowship module (7 templates)
```

---

## GitHub

https://github.com/hifyty/championsconnect

## Running the tests

```bash
python3 -m unittest discover -s tests -v
```

`tests/test_access_control.py` checks, for every role, which pages and actions
it can and can't reach, and that the sidebar matches. It always uses a
throwaway database and ignores `DATABASE_URL`, so it never touches real data.
Run it before every deploy that touches roles, routes or the sidebar.

To also check Postgres, create a disposable database with "test" in its name
and run the same command with `TEST_DATABASE_URL` set, for example:

```bash
TEST_DATABASE_URL=postgresql://user@localhost/champions_test python3 -m unittest discover -s tests
```

That database is wiped at the start of each run, and the tests refuse to start
if the name doesn't contain "test", so they can't touch real data.

## Order of Service

Events admins (and super admins) build an order of service under **Order of
Service**: add a service, add its parts (time, title, details), assign people,
then **Publish**. Only published plans are visible, and only to the people
assigned to at least one part: they see the whole plan with their own parts
in bold red, and the menu item appears only for them. Duplicate a plan to
reuse last week's order. A person is matched through the member record
linked to their login, so a member shown as "no login" in the editor must
first be linked by a super admin (Accounts & Roles). The code lives in
`blueprints/service.py`; tests are in `tests/test_order_of_service.py`.

## Service Schedule and the Contact page

The weekly schedule (Sunday School, worship, midweek prayer, Zoe, ...) lives
under **Service Schedule** in the menu (events admins and super admins). Each
item has a day, optional start/end time, a name, optional details and "which
weeks" note, how people can take part (in person / Zoom / streamed live), an
optional join link and a show/hide switch. The public Contact page, and the
Ask Champions Connect assistant, read from it, so a time is changed in one
place. The old "Main Service Time" text box in Church Settings is now only a
fallback, shown if the schedule is empty. The first time the table is created
it is filled once with the schedule that was previously published; after that
it is never re-seeded. The code lives in `blueprints/schedule.py`.

## Sending email (Brevo)

All email (password resets, "new member" notices, Mass Email, receipts, duty
reminders) goes through one place, `deliver_email()` in `app.py`:

* If `BREVO_API_KEY` is set, mail is sent over HTTPS through Brevo's API. This
  works on every hosting plan. **Render's free plan blocks SMTP ports 25, 465
  and 587**, so on that plan use the API key (or set the SMTP port to 2525).
* Otherwise it uses the SMTP details saved in Email Settings.
* Either way no connection waits longer than 10 seconds, and the "new member"
  email after signup is sent in the background so a slow mail server can never
  leave a new member on a blank page.

## Finance controls (tithes, offerings, receipts)

* **Input checks** (`finance_validation.py`): amounts must be plain positive numbers
  (no negatives, nan/inf, more than 2 decimals, or absurd sizes); dates must be real,
  not in the future; members/categories must exist. A bad value shows a message and
  saves nothing -- it never crashes or stores junk.
* **Audit trail:** adding, editing and deleting a donation or expense is written to the
  audit log. Edits and deletes REQUIRE a reason; the log keeps the before/after values
  (edit) or the whole record (delete). Exports and CSV imports are logged too.
* **CSV import:** nothing is guessed. A gift is credited to a member only on an exact
  email match or a unique exact full-name match; otherwise it is saved under the donor
  name and flagged. Refunds (negative amounts), bad dates and bad amounts are listed, not
  imported, and re-uploading the same file adds nothing.
* **CSV exports** neutralise spreadsheet formulas (a name like `=HYPERLINK(...)`).
* **Stripe webhook** refuses every event unless `STRIPE_WEBHOOK_SECRET` is set and the
  signature matches. Set BOTH `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`.
* Tests: `tests/test_finance_controls.py`.

## Spiritual Development Training

Classes (e.g. Believers Class, Workers in Training) run in **intakes** such as
"Spring 2027". Managed by the new **Training Admin** role (and super admins) in
the menu under Community > Spiritual Development; set the role in Accounts &
Roles.

* Members see the classes, **request a place** in an open intake, can withdraw,
  and download the manuals of classes they are registered in
  (status registered / active / completed). They never see other students.
* Training admins approve or decline requests, **add students directly**, change
  status (requested, registered, active, completed, dropped, declined), enforce an
  optional capacity, upload manuals, and see reports per intake and per month
  (CSV exports are audit-logged).
* **Manuals are stored in the database** (not on the server disk, which Render's
  free plan wipes on each redeploy). Allowed: pdf, docx, doc, pptx, ppt, xlsx, xls,
  txt; max 15 MB each; the file's first bytes must match its extension; downloads
  are always sent as attachments and are logged.
* Code: `blueprints/training.py`; tests: `tests/test_training.py`.

## Official donation receipts (CRA)

Under **Finance > Official Receipts** (finance admins). Members see theirs under **My Receipts**.

* A receipt is **issued once** and gets the next **unique serial number** (`2026-00001`, `2026-00002`, ...;
  numbering restarts each year and numbers are never reused).
* Everything printed on it is **copied at the moment of issue** (charity details, donor name and address, the
  list of gifts), so changing a donation later cannot silently change a receipt. There is no edit and no delete.
* A mistake is fixed by **Cancel / replace** (with a reason). The replacement shows both serial numbers; the
  cancelled one is kept and stamped CANCELLED. Members only ever download current receipts.
* The register flags receipts whose year's gifts have changed since issue, and receipts whose stored data was
  altered outside the app (a SHA-256 fingerprint is kept). Adding, editing or deleting a gift that belongs to an
  already-receipted year warns finance straight away.
* Before issuing, super admins fill in **Receipt settings** once: the charity name as on file with CRA, the place
  issued, and the authorised signatory. The charity address and registration number come from Church Settings.
  Donors must have an address on file (CRA requires it). Gifts not linked to a member, or with a bad date or
  amount, are listed so they can be fixed first.
* The old on-screen page is now a **giving statement** (clearly not an official receipt). "Email everyone" sends a
  notice that links to My Receipts; the PDF is downloaded after signing in.
* Please have your treasurer or accountant confirm the wording and the details entered. This is a tool, not tax advice.
* Money columns are double precision on Postgres (plain `REAL` there is single precision and loses cents on large
  amounts); existing columns are converted once, on startup.
* Code: `blueprints/receipts.py`; tests: `tests/test_receipts.py` (PDF-text checks need `pip install -r requirements-dev.txt`).

## Departments (serving teams)

**Ministries** (Zoe, Teenagers, Men of Valour, Blessed Women, Prayer Band, Children's) are the groups people
*belong to*. **Departments** (Choir, Media, Technical, Ushering, Protocol, Welfare ...) are the teams that *serve*:
they make services and church life happen. Both appear on one **Ministries & Departments** page, in two labelled
sections.

* Events admins and super admins manage them under **Departments** in the menu: details shown on the public page
  (about, when they meet, how to serve, contact email) and the team (head / assistant / member).
* Each department has a public page. Names of team members are never shown publicly; signed-in members see the
  department heads. Members see the teams they serve in on their Home page.
* In the **Order of Service** editor, pick a department to add its whole team to a part of the service.
* The six starter departments are created once with generic one-line descriptions; edit, hide or delete them freely.
* Code: `blueprints/departments.py`; tests: `tests/test_departments.py`.

## Security

* **Passwords** are stored with a salted, slow hash (scrypt) in `passwords.py`. Accounts created before this change
  still sign in, and are upgraded to the new format the next time each person signs in. New passwords must be at
  least 8 characters and not a common one.
* **Sign-in protection:** a fresh session on every sign-in (no session fixation); a wrong email and a wrong password
  look and take the same; 8 wrong passwords for one email pause sign-in for that email for 15 minutes ("Forgot password"
  still works) and are logged; sign-in lasts 14 days.
* **Changes take effect at once:** every request re-checks the person against the database, so removing a role
  (for example Finance Admin) or deleting an account works immediately, and changing or resetting a password
  signs that person out on every other device.
* **Cookies and headers:** HttpOnly, SameSite=Lax and (on Render) Secure cookies; `X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, a frame/base/object Content-Security-Policy, HSTS over
  https, and `no-store` on every page shown to a signed-in person. A full script-source CSP is not set, because pages use
  inline scripts and styles.
* **Behind Render:** the visitor's real IP and https are read from the proxy (set automatically when `RENDER` is
  present, or with `TRUST_PROXY=1`), so rate limits and the audit log see the visitor.
* The Q&A moderator action now needs a CSRF token; "back" redirects only ever go to this site.
* Local development: debug mode and listening on all addresses are off unless `FLASK_DEBUG=1` / `HOST=0.0.0.0`.
* Set `SECRET_KEY` in the environment; the app warns at start-up if it is missing.
* Tests: `tests/test_security.py`. The test suite never contacts a real mail server or web service.

## Giving & expense categories

Finance admins manage the categories under **Finance > Categories**: add (for example *Building Project*),
rename, hide, or delete a category that has never been used.

* Each category is for **Giving**, **Expenses** or **Both**, and only appears in the dropdowns it is meant for (and on the
  online Give page, for giving categories).
* **Hide, don't delete:** a hidden category stops being offered for new entries, while every earlier gift, expense,
  report and receipt keeps showing it. An existing gift may keep its hidden category when edited.
* **On tax receipts:** untick for money that isn't a charitable gift (for example dues that pay for a benefit). Gifts in such
  a category are left off official receipts, and the Receipts page says how many. Please have your treasurer or accountant
  decide which categories qualify. Changing it after receipts are issued flags those receipts as out of date.
* Renaming applies from now on; receipts already issued keep the name they were issued with. Every change is audit-logged.
* Code: `blueprints/categories.py`; tests: `tests/test_categories.py`.

## Official receipts start with 2027

Gifts from earlier years are receipted outside the app, so this app will not issue a receipt for any year before the
**first receipt year** (2027 by default; super admins can change it under Receipt settings). Earlier years don't
appear in the Official Receipts register, and a request for one explains why. This keeps the two systems' receipt
numbers from ever overlapping.

## Event flyers

Flyers (JPG, PNG, GIF, WEBP or PDF, up to 5 MB) are stored **in the database**, not on the server's disk, so a redeploy
can no longer delete them. They are served from `/events/<id>/flyer` (public, cacheable, so members can share the
link). Only the real file types are accepted (the first bytes must match the extension). On start-up any flyer still
on the old disk folder is copied into the database, and event references to flyers that no longer exist are cleared.

## Order of Service emails

When an order of service is **published**, everyone assigned to a part gets one email listing **only their own parts**,
with a link to the full plan (they sign in to see it). Nobody is emailed twice for the same plan:
people added later get an email, people already told are not re-emailed when a part is edited, and unpublishing then
republishing sends nothing new. **Email team again** on a published plan re-sends to everyone (for example after a
change). Drafts never email anyone; plans dated in the past are ignored; people with no email address are counted and
left for later; if email isn't set up, publishing still works and nobody is marked as told. Plans already published when this
feature was added are treated as already told, so the upgrade never mass-emails old plans.

## "Next up" countdown

A live card showing the **next service** (ticking days / hours / minutes / seconds, or "Live now" during the service) and
one **featured event** with its flyer, on **Home**, the public **Contact** page and the **Events** page.

* **Service Schedule** (events admins): tick *Include in the "Next up" countdown* on the rows that count (for example Sunday
  Worship Service; it is already ticked for a worship service on Sundays) and, for monthly ones, which weeks of the month they
  fall on (1st, 2nd, 3rd, 4th, Last). The starter "Last Friday Vigil" and "Zoe ... 2nd, 3rd & 4th Sunday" rows were set up for you.
* **Events** (events admins): tick *Show a live countdown* when adding an event, or use the ⏳ Countdown button on an existing
  one. The nearest upcoming featured event is shown.
* Times come from the **time-zone database** (America/Edmonton), so the card follows the law: **Alberta moved to permanent
  daylight time ("Alberta Time", UTC-6 all year) in 2026.** No daylight-saving rules are hard-coded; keep `tzdata` in
  `requirements.txt` up to date. If no time-zone data is found at all, the app falls back to UTC-6.

## Prayer Wall

Members share prayer requests and pray for one another. A small **Prayer Team** (the new *Prayer Team* role, plus super
admins) approves and cares for them; assign the role under Accounts & Roles. The wall is for **signed-in members only**.

The person chooses two separate things:

* **Where it goes:** the *prayer wall* (the Prayer Team approves it first) or *private* (only the Prayer Team sees it; it never
  appears on the wall).
* **How their name is treated:** *first name* (the wall shows a first name only, never a last name), *anonymous to others* (the wall
  says "Anonymous"; the team can still see who it is, so they can follow up), or *completely anonymous* (no member is stored,
  nothing is written to the audit log and it is not listed under "My requests", so nobody can follow up).

Other rules: members tap **I'm praying** (only counts are shown, never who); the owner can mark a request **answered** with a
praise note, or withdraw it; the team can take anything down. **Request text is never put in the audit log or in emails**: the
team is emailed only that a request is waiting. Up to five requests a day per person. Code: `blueprints/prayer.py`; tests:
`tests/test_prayer.py`.

## A brand-new database

A completely empty database is fully set up by **one** start (every table, column and starter row), so a new server or database
(for example after moving to a paid plan) works at once. `tests/test_fresh_install.py` checks this in a separate process.
