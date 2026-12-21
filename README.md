# GAIN

GAIN is the lettings system for the Gain portfolio.

A rent ledger and lettings manager built to replace the parts of Landlord Vision that are actually used:
units, tenancies, contacts, rent charges, payments, arrears chasing, short lets, certificates and reports.

This is a first working version for testing. It is not yet a finished product.

## What it does

| Area | What you get |
|---|---|
| Dashboard | Units let, rent roll, outstanding and overdue rent by site, expiring certificates |
| Units and tenancies | Every unit by site, tenancy history, start a tenancy, change rent, end a tenancy |
| Rent ledger | Rent charged automatically on each due date, payments set against the oldest charge first, a printable statement per tenancy |
| Arrears | A pack of every overdue tenancy with a drafted, polite email to copy. The app never sends email |
| Short lets | Units let by the night are grouped per site and their income is recorded against the group |
| Compliance | Certificates and insurance with expiry dates, and a per-unit view of what is held |
| Maintenance | Repair jobs by priority, site and unit, with contractor, cost and notes. Jobs can be added by hand, loaded from a file, or kept in step with an Asana project in both directions |
| Voids | Empty units with days vacant and rent lost, and tenants who have said they are leaving |
| Reports | Aged receivables and rent roll, on screen and as CSV |
| Documents | A searchable index of documents held elsewhere. Files are not stored in the app |
| Activity log | Who changed what and when |

## What it does not do

- No bank page or bank feed. Rent received is recorded by hand on the tenancy, and the Owing tab on Tenancies shows who has a balance.
- No e-signatures, no tenant portal, no SMS or WhatsApp, no email sending.
- No expenses, mortgages or accounting reports. It is a rent ledger, not a set of company books.
- No Making Tax Digital submissions.

## Keep real data out of this repository

Tenant records, bank statements and exports must never be committed. The `.gitignore` blocks `*.json`, `*.csv`,
`*.xlsx`, `*.zip` and `*.pdf` for that reason. Data is loaded into the running app through **Settings > Import data**.

## Deploy on Render

1. In Render choose **New > Blueprint** and pick this repository. `render.yaml` creates a web service and a Postgres database in Frankfurt.
2. When asked, enter `ADMIN_EMAIL` and `ADMIN_PASSWORD` (12 characters or more). This is the only login; there is no public sign-up.
3. Open the service URL, sign in, go to **Settings** and upload the import file.

Notes on the free plans: the web service sleeps when idle and takes a while to wake, and Render's free database is
time-limited. Check Render's current terms and move to paid plans before relying on it. The app holds personal data,
so use a strong, unique password and do not share the login.

## Run locally

```
pip install -r requirements.txt
set ADMIN_EMAIL=you@example.com
set ADMIN_PASSWORD=a-long-password
set INSECURE_COOKIES=1
flask --app "app:create_app()" run
```

Without `DATABASE_URL` it uses a local SQLite file. Run the tests with `pytest`.

## Importing from Landlord Vision

```
python tools/lv_to_import.py LV-export-data.json crm-import.json --sites sites.json
python tools/lv_to_import.py LV-export-data.json crm-import-one-site.json --sites sites.json --site "High Street"
```

The first command converts everything; the second keeps one site for a smaller trial. `sites.json` is an optional list
of `["text found in the address", "site name"]` pairs that groups units into sites; keep it with the data, not in the
repository. Importing the same file again updates records and does not duplicate them.

## Repair jobs and Asana

Set `ASANA_TOKEN` (an Asana personal access token) and `ASANA_PROJECT` (the project id) on the service. Jobs are then kept in step with that project in both directions:

- **Asana to this app.** The Maintenance page refreshes from the project when it is opened, at most every 30 minutes, and `POST /tasks/sync-jobs` with the `X-Task-Token` header does the same for a scheduled job. Title, description, priority (taken from the task's section), due date, status and assignee follow Asana. Tasks in a section called RULES are skipped. A task that has left the project is marked, never deleted.
- **This app to Asana.** Saving a job sends only the fields changed here: title, description, due date, status (completing or reopening the task) and priority (moving it to the matching section, or to the completed section). A job added here creates a task. Where the job is, the contractor, the cost and notes are held here and added to the task as a comment when they change. If Asana cannot be reached, the shared fields are not changed here either, so the two never disagree. Nothing is ever deleted in Asana.

Set `ASANA_READ_ONLY=1` to stop this app writing to Asana. Jobs are placed against a site and unit from the short names for sites entered under Settings.

## Automatic rent charges

Each tenancy has a next charge date. When that date arrives the charge is raised, on the first sign-in of the day.
For an unattended daily run, schedule a POST to `/tasks/raise-charges` with the header `X-Task-Token` set to the
`TASK_TOKEN` environment variable. Turn automatic charging off in Settings if you only want to compare figures.

## Security

- Every page needs a signed-in user. Five wrong passwords lock the account for 15 minutes.
- Forms are protected against cross-site request forgery; a strict content security policy is set.
- Only the last four digits of a bank account number are ever stored.
- Not yet built: more than one user, two-step sign-in, password change in the app, database migrations.
