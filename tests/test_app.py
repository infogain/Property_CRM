import datetime as dt
import io
import json
from decimal import Decimal

import pytest

from app import create_app
from app import services as sv
from app.models import BankAccount, BankLine, Charge, Contact, Job, Payment, Site, Tenancy, Unit, User, db, ComplianceItem, Audit
from werkzeug.security import generate_password_hash

PASSWORD = "correct horse battery"


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 't.db'}", "WTF_CSRF_ENABLED": False, "SESSION_COOKIE_SECURE": False, "AUTO_CHARGE": False})
    with app.app_context():
        db.session.add(User(email="owner@example.com", password_hash=generate_password_hash(PASSWORD)))
        site = Site(name="Test House")
        db.session.add(site)
        db.session.flush()
        unit = Unit(site_id=site.id, name="Flat 1, Test House")
        tenant = Contact(display_name="Mr Sam Example", email="sam@example.com")
        db.session.add_all([unit, tenant])
        db.session.flush()
        t = Tenancy(unit_id=unit.id, start_date=dt.date(2026, 1, 31), rent_amount=Decimal("600"), rent_every=1, rent_period="month", rent_anchor=dt.date(2026, 1, 31), next_charge_date=dt.date(2026, 1, 31))
        t.tenants = [tenant]
        db.session.add_all([t, BankAccount(name="Main account")])
        db.session.commit()
        yield app


@pytest.fixture()
def client(app):
    c = app.test_client()
    c.post("/login", data={"email": "owner@example.com", "password": PASSWORD})
    return c


def test_pages_need_a_login(app):
    c = app.test_client()
    for path in ["/", "/tenancies", "/arrears", "/settings", "/charges?format=csv"]:
        r = c.get(path)
        assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert c.get("/healthz").status_code == 200


def test_wrong_password_is_refused_and_locks_after_five(app):
    c = app.test_client()
    for _ in range(5):
        assert c.post("/login", data={"email": "owner@example.com", "password": "nope"}).status_code == 200
    assert c.post("/login", data={"email": "owner@example.com", "password": PASSWORD}).status_code == 200  # locked, so still on the login page
    assert c.get("/").status_code == 302


def test_csrf_is_enforced_when_enabled(tmp_path):
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'c.db'}", "SESSION_COOKIE_SECURE": False})
    assert app.test_client().post("/login", data={"email": "a@b.c", "password": "x"}).status_code == 400


def test_rent_cycle_keeps_month_end_and_is_idempotent(app):
    with app.app_context():
        made = sv.raise_due_charges(dt.date(2026, 4, 30))
        assert [c.date for c in made] == [dt.date(2026, 1, 31), dt.date(2026, 2, 28), dt.date(2026, 3, 31), dt.date(2026, 4, 30)]
        assert made[1].period_end == dt.date(2026, 3, 30)
        db.session.commit()
        assert sv.raise_due_charges(dt.date(2026, 4, 30)) == []
        assert Tenancy.query.one().next_charge_date == dt.date(2026, 5, 31)


def test_payment_goes_to_oldest_charge_first_and_keeps_credit(app):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 3, 31))
        t = Tenancy.query.one()
        _, left = sv.record_payment(t, Decimal("900"), dt.date(2026, 4, 1), "ref")
        db.session.commit()
        p = sv.positions(dt.date(2026, 4, 1))[t.id]
        assert left == 0 and p["out"] == Decimal("900.00") and p["oldest"] == dt.date(2026, 2, 28)
        _, left = sv.record_payment(t, Decimal("1000"), dt.date(2026, 4, 2))
        db.session.commit()
        assert left == Decimal("100.00") and sv.positions(dt.date(2026, 4, 2))[t.id]["out"] == 0
        assert sv.statement(t)[-1]["balance"] == Decimal("-100.00")


def test_arrears_pack_drafts_a_polite_email(app):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 2, 1))
        db.session.commit()
        pack = sv.arrears_pack(dt.date(2026, 2, 5))
        assert len(pack) == 1 and pack[0]["pos"]["days"] == 5 and pack[0]["step"] == "Friendly first reminder"
        assert "Dear Mr Example" in pack[0]["draft"] and "late fee" not in pack[0]["draft"].lower()


def test_bank_page_is_gone_and_owing_tab_lists_balances(app, client):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 1, 31))
        db.session.commit()
        t = Tenancy.query.one()
        tid, unit = t.id, t.unit.name
    assert client.get("/bank").status_code == 404 and b">Bank<" not in client.get("/").data
    assert unit in client.get("/tenancies?show=owing").data.decode() and "0 current at £0.00" in client.get("/").data.decode()
    client.post(f"/tenancies/{tid}/payment", data={"amount": "5000", "date": "2026-02-01"})
    assert "None." in client.get("/tenancies?show=owing").data.decode()
    assert "1 current at £0.00" in client.get("/").data.decode()


def test_import_is_repeatable(app, client):
    payload = {"format": "property-crm-import-1", "units": [{"id": 9, "site": "S", "name": "U9"}], "contacts": [{"id": 5, "name": "Ms A Tenant"}],
               "tenancies": [{"id": 7, "unit": 9, "status": "current", "start": "2026-01-01", "rent": 500, "next_charge": "2027-01-01", "tenants": [5]}],
               "charges": [{"id": 1, "tenancy": 7, "number": "INV-0001", "date": "2026-12-01", "amount": 500}], "payments": [{"id": 2, "tenancy": 7, "contact": 5, "date": "2026-12-02", "amount": 200}],
               "allocations": [{"payment": 2, "charge": 1, "amount": 200}], "settings": {"next_charge_number": 2}}
    import json
    for _ in range(2):
        r = client.post("/settings", data={"action": "import", "file": (io.BytesIO(json.dumps(payload).encode()), "i.json")}, content_type="multipart/form-data", follow_redirects=True)
        assert b"Import complete" in r.data
    with app.app_context():
        assert Charge.query.filter_by(lv_id=1).count() == 1 and Payment.query.filter_by(lv_id=2).count() == 1
        t = Tenancy.query.filter_by(lv_id=7).one()
        assert sv.positions(dt.date(2026, 12, 21))[t.id]["out"] == Decimal("300.00")
    r = client.post("/settings", data={"action": "import", "file": (io.BytesIO(b'{"format": "other"}'), "x.json")}, content_type="multipart/form-data", follow_redirects=True)
    assert b"Import failed" in r.data


def test_every_page_renders(app, client):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 3, 31))
        db.session.commit()
        tid, uid, cid, aid = Tenancy.query.one().id, Unit.query.one().id, Contact.query.one().id, BankAccount.query.one().id
    for path in ["/", "/units", f"/units/{uid}", "/tenancies", "/tenancies?show=all", f"/tenancies/{tid}", "/contacts", f"/contacts/{cid}", "/charges", "/charges?show=all&format=csv", "/payments",
                 "/arrears", "/arrears?format=csv", "/short-lets", "/tenancies?show=owing", "/tenancies?show=voids", "/maintenance", "/maintenance?show=all&format=csv", "/compliance", "/reports", "/reports?format=aged", "/reports?format=roll", "/documents", "/settings"]:
        r = client.get(path)
        assert r.status_code == 200, path
    assert "default-src 'self'" in client.get("/").headers["Content-Security-Policy"]


def test_backup_round_trip_and_dropbox_upload(app, client, monkeypatch, tmp_path):
    import json
    from app import backup as bk
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 2, 28))
        sv.record_payment(Tenancy.query.one(), Decimal("600"), dt.date(2026, 2, 1), "first")
        db.session.commit()
        before = sv.positions(dt.date(2026, 3, 1))[Tenancy.query.one().id]["out"]
    data = client.get("/settings/backup.json").data
    payload = json.loads(data)
    assert payload["format"] == "gain-backup-1" and "user" not in payload["tables"] and len(payload["tables"]["charge"]) == 2
    assert b"password" not in data
    # restoring into a system that holds data is refused
    r = client.post("/settings", data={"action": "import", "file": (io.BytesIO(data), "b.json")}, content_type="multipart/form-data", follow_redirects=True)
    assert b"already holds data" in r.data
    # restoring into an empty system brings the ledger back exactly
    app2 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'restore.db'}", "WTF_CSRF_ENABLED": False, "SESSION_COOKIE_SECURE": False, "AUTO_CHARGE": False})
    with app2.app_context():
        bk.restore_backup(payload)
        db.session.commit()
        assert sv.positions(dt.date(2026, 3, 1))[Tenancy.query.one().id]["out"] == before and Tenancy.query.one().tenants[0].display_name == "Mr Sam Example"
    # Dropbox: connect, then upload, with the network replaced
    calls = []
    def fake_post(url, data=None, headers=None, body=None):
        calls.append((url, data, headers, body))
        return {"refresh_token": "r-token", "access_token": "a-token"}
    monkeypatch.setenv("DROPBOX_APP_KEY", "key")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "secret")
    monkeypatch.setattr(bk, "_post", fake_post)
    r = client.get("/dropbox/connect")
    assert r.status_code == 302 and r.headers["Location"].startswith("https://www.dropbox.com/oauth2/authorize?") and "token_access_type=offline" in r.headers["Location"]
    state = r.headers["Location"].split("state=")[1].split("&")[0]
    assert b"not completed" in client.get("/dropbox/callback?code=x&state=wrong", follow_redirects=True).data
    client.get("/dropbox/connect")
    with client.session_transaction() as s:
        state = s["dropbox_state"]
    assert b"Dropbox connected" in client.get(f"/dropbox/callback?code=abc&state={state}", follow_redirects=True).data
    with app.app_context():
        stored = sv.get_setting(bk.TOKEN_KEY)
        assert stored and "r-token" not in stored and bk.dropbox_connected()
    r = client.post("/settings", data={"action": "backup"}, follow_redirects=True)
    assert b"Backup saved to Dropbox as GAIN-backup-" in r.data
    upload = calls[-1]
    assert upload[0] == "https://content.dropboxapi.com/2/files/upload" and upload[2]["Authorization"] == "Bearer a-token" and json.loads(upload[3])["format"] == "gain-backup-1"
    assert "secret:" not in upload[3].decode()


def test_short_lets_sit_outside_the_let_count_and_take_pooled_income(app, client):
    with app.app_context():
        site = Site.query.one()
        air = Unit(site_id=site.id, name="Flat 2, Test House", category="short_let")
        home = Unit(site_id=site.id, name="Owner's flat", category="not_let")
        db.session.add_all([air, home])
        db.session.commit()
        sid, aid, air_id = site.id, BankAccount.query.one().id, air.id
    page = client.get("/").data.decode()
    assert "1 of 1" in page and "1 short let" in page
    with app.app_context():
        db.session.add(Unit(site_id=sid, name="Shop, Test House", category="commercial"))
        db.session.commit()
    assert "1 of 2" in client.get("/").data.decode()  # a vacant commercial unit counts in the let figure
    client.post("/short-lets", data={"site_id": sid, "amount": "1,250.50", "date": "2026-12-01", "source": "Airbnb"})
    client.post("/short-lets", data={"site_id": sid, "amount": "840", "date": "2026-12-05", "source": "Airbnb", "account_id": aid})
    with app.app_context():
        g = sv.short_let_groups(dt.date(2026, 12, 21))[0]
        assert g["all"] == Decimal("2090.50") and len(g["units"]) == 1 and Payment.query.count() == 0
    assert client.get("/short-lets").status_code == 200
    client.post(f"/units/{air_id}", data={"name": "Flat 2, Test House", "site": "Test House", "category": "long_let"})
    assert "1 of 3" in client.get("/").data.decode()


def test_an_older_database_gains_the_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}", "SESSION_COOKIE_SECURE": False})
    with app.app_context():
        site = Site(name="S")
        db.session.add(site)
        db.session.flush()
        db.session.add_all([Unit(site_id=site.id, name="A", lettable=True), Unit(site_id=site.id, name="Block", lettable=False)])
        db.session.commit()
        db.engine.dispose()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE unit DROP COLUMN category")
    con.commit()
    con.close()
    app2 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}", "SESSION_COOKIE_SECURE": False})
    with app2.app_context():
        assert {u.name: u.category for u in Unit.query} == {"A": "long_let", "Block": "not_let"}
        assert BankLine.query.count() == 0 and sv.short_let_groups() == []


def test_tenancies_can_be_searched(app, client):
    with app.app_context():
        t = Tenancy.query.first()
        name, unit = t.tenants[0].display_name, t.unit.name
    surname = name.split()[-1]
    page = client.get(f"/tenancies?q={surname.upper()}").data.decode()
    assert unit in page and "1 match" in page
    assert "Nothing matches that search." in client.get("/tenancies?q=zzzznobody").data.decode()
    assert unit in client.get(f"/tenancies?show=all&q={unit.split()[0]}+{surname.lower()}").data.decode()
    assert "Nothing matches" in client.get(f"/tenancies?show=ended&q={surname}").data.decode()


def test_compliance_items_can_carry_a_document_link_and_load_from_a_file(app, client):
    with app.app_context():
        u = Unit.query.first()
        u.lv_id = 901
        db.session.add(ComplianceItem(lv_key="certificate-1-901", category="EPC", unit_id=u.id, site_id=u.site_id, expiry_date=dt.date(2032, 3, 24)))
        db.session.commit()
        site = u.site.name
    items = [{"key": "dbx-901-electrical", "category": "Electrical", "unit": 901, "expiry": "2028-10-20", "reference": "EICR inspected 2023-10-20", "link": "https://www.dropbox.com/home/x?preview=a.pdf"},
             {"key": "certificate-1-901", "expiry": "2031-01-01", "later_only": True, "link": "javascript:alert(1)"},
             {"key": "dbx-site-fra", "category": "Fire risk assessment", "site": site, "link": "https://www.dropbox.com/home/y"},
             {"key": "nothing-there", "only_existing": True, "link": "https://www.dropbox.com/home/z"}]
    payload = json.dumps({"format": "gain-compliance-1", "items": items}).encode()
    for expected in (b"2 added, 1 updated, 1 skipped", b"0 added, 3 updated, 1 skipped"):
        r = client.post("/settings", data={"action": "import", "file": (io.BytesIO(payload), "c.json")}, content_type="multipart/form-data", follow_redirects=True)
        assert expected in r.data
    with app.app_context():
        epc = ComplianceItem.query.filter_by(lv_key="certificate-1-901").one()
        assert epc.expiry_date == dt.date(2032, 3, 24) and epc.link is None  # the earlier date and the unsafe link were both refused
        el = ComplianceItem.query.filter_by(lv_key="dbx-901-electrical").one()
        assert el.link.startswith("https://www.dropbox.com/") and ComplianceItem.query.count() == 3
        eid = el.id
    page = client.get("/compliance").data.decode()
    assert 'href="https://www.dropbox.com/home/x?preview=a.pdf"' in page and "No document linked (1)" in page
    client.post("/compliance", data={"id": eid, "category": "Electrical", "kind": "certificate", "unit_id": "", "site_id": "", "expiry": "2029-01-01", "link": "https://www.dropbox.com/home/new"})
    with app.app_context():
        assert db.session.get(ComplianceItem, eid).link == "https://www.dropbox.com/home/new"
    assert client.get(f"/compliance?edit={eid}&show=attention").status_code == 200
    with app.app_context():
        sid = Site.query.one().id
    assert "No gas</span>" not in client.get("/compliance").data.decode()
    payload = json.dumps({"format": "gain-compliance-1", "items": [], "sites": [{"name": site, "no_gas": True}], "archive": ["dbx-site-fra"]}).encode()
    client.post("/settings", data={"action": "import", "file": (io.BytesIO(payload), "c.json")}, content_type="multipart/form-data")
    page = client.get(f"/compliance?site={sid}").data.decode()
    assert "No gas</span>" in page and "This site does have gas" in page and ">Fire risk assessment</td>" not in page
    client.post("/compliance", data={"action": "gas", "site_id": sid, "no_gas": "0"})
    assert "No gas</span>" not in client.get("/compliance").data.decode()


def test_receipts_on_a_charge_part_payment_and_money_on_account(app, client):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 2, 28))  # two months of rent raised
        db.session.commit()
        t = Tenancy.query.one()
        first, second = sorted(t.charges, key=lambda c: c.date)[:2]
        tid, c1, c2, rent = t.id, first.id, second.id, sv.money(first.amount)
    half = rent / 2
    r = client.post(f"/charges/{c2}/receipt", data={"amount": str(half), "date": "2026-03-01"}, follow_redirects=True)  # part payment on the later charge
    assert b"Part payment" in r.data and b"Part paid" in r.data
    with app.app_context():
        paid = sv.paid_by_charge()
        assert paid.get(c2) == half and paid.get(c1) is None  # it went to the charge chosen, not the oldest
    client.post(f"/charges/{c2}/receipt", data={"amount": str(half + rent + 100), "date": "2026-03-02"})  # the rest, the other month, and 100 over
    with app.app_context():
        p = sv.positions(dt.date(2026, 3, 3))[tid]
        assert p["out"] == 0 and p["credit"] == 100
    assert b"Held on account" in client.get("/charges").data
    r = client.post("/charges/on-account", data={"tenancy_id": tid, "amount": "50", "date": "2026-03-05"}, follow_redirects=True)
    assert b"held on account" in r.data
    with app.app_context():
        made = sv.raise_due_charges(dt.date(2026, 3, 31))  # next month is raised: the 150 on account is used at once
        db.session.commit()
        p = sv.positions(dt.date(2026, 4, 1))[tid]
        assert len(made) == 1 and p["credit"] == 0 and p["out"] == rent - 150
    assert client.post("/charges/999999/receipt", data={"amount": "1", "date": "2026-03-05"}).status_code == 404


def test_notice_served_is_recorded_and_listed_with_its_expiry(app, client):
    with app.app_context():
        t = Tenancy.query.one()
        tid, unit = t.id, t.unit.name
    assert "No tenancy has a notice recorded" in client.get("/tenancies?show=notice").data.decode()
    r = client.post(f"/tenancies/{tid}/update", data={"action": "notice", "served": "2026-12-18", "expires": "2026-12-10"}, follow_redirects=True)
    assert b"Enter the date the notice was served" in r.data  # expiry before service is refused
    client.post(f"/tenancies/{tid}/update", data={"action": "notice", "served": "2026-12-18", "expires": "2027-04-18", "detail": "Form 3A, rent arrears"})
    page = client.get("/tenancies?show=notice").data.decode()
    assert unit in page and "18 Dec 2026" in page and "18 Apr 2027" in page and "Form 3A, rent arrears" in page and "Notice served (1)" in page
    assert "Notice served</span>" in client.get("/tenancies").data.decode()
    client.post(f"/tenancies/{tid}/update", data={"action": "notice", "clear": "1"})
    assert "No tenancy has a notice recorded" in client.get("/tenancies?show=notice").data.decode()


def test_voids_list_empty_units_and_tenants_who_are_leaving(app, client, monkeypatch):
    monkeypatch.setattr(sv, "today", lambda: dt.date(2026, 12, 21))
    with app.app_context():
        t = Tenancy.query.one()
        tid, uid, unit = t.id, t.unit_id, t.unit.name
        db.session.add_all([Unit(site_id=t.unit.site_id, name="Flat 2, Test House", category="short_let"), Unit(site_id=t.unit.site_id, name="Flat 3, Test House")])  # a short let is never a void
        db.session.commit()
    page = client.get("/tenancies?show=voids").data.decode()
    assert "Voids (1)" in page and "Flat 3, Test House" in page and "Flat 2, Test House</a>" not in page and "No tenancy on record" in page and "No tenant is recorded as leaving" in page
    r = client.post(f"/tenancies/{tid}/update", data={"action": "leaving"}, follow_redirects=True)
    assert b"Enter the date the tenant expects to leave" in r.data
    client.post(f"/tenancies/{tid}/update", data={"action": "leaving", "leaving_on": "2027-01-31", "leaving_note": "Re-let agreed"})
    page = client.get("/tenancies?show=voids").data.decode()
    assert unit in page and "31 Jan 2027" in page and "Re-let agreed" in page and ">41<" in page.replace(" ", "")
    assert "Leaving 31 Jan 2027" in client.get("/tenancies").data.decode()
    client.post(f"/tenancies/{tid}/update", data={"action": "end", "end_date": "2026-12-01"})
    page = client.get("/tenancies?show=voids").data.decode()
    assert "Voids (2)" in page and "01 Dec 2026" in page and "Mr Sam Example" in page and "£394.52" in page  # 20 days at £600 a month
    assert "£600.00" in page and "No tenant is recorded as leaving" in page  # an ended tenancy is no longer "leaving"
    client.post(f"/units/{uid}", data={"action": "void_note", "void_note": "On the market", "back": "voids"})
    assert 'value="On the market"' in client.get("/tenancies?show=voids").data.decode()
    home = client.get("/").data.decode()
    assert "Vacant units" in home and "Open repairs" in home


def test_repair_jobs_are_added_changed_and_listed(app, client, monkeypatch):
    monkeypatch.setattr(sv, "today", lambda: dt.date(2026, 12, 21))
    with app.app_context():
        uid = Unit.query.one().id
    assert b"Enter what the job is" in client.post("/maintenance", data={"title": " "}, follow_redirects=True).data
    client.post("/maintenance", data={"title": "Leaking tap", "priority": "urgent", "unit_id": uid, "reported": "2026-12-01", "due": "2026-12-10", "assignee": "Pat"})
    page = client.get("/maintenance").data.decode()
    assert "Leaking tap" in page and "Open (1)" in page and "Overdue (1)" in page and "Overdue 11 days" in page and "Urgent" in page
    with app.app_context():
        jid = Job.query.one().id
    client.post("/maintenance", data={"id": jid, "title": "Leaking tap", "priority": "urgent", "unit_id": uid, "status": "done", "completed": "2026-12-15", "contractor": "A Plumber", "cost": "85", "notes": "Washer replaced"})
    page = client.get("/maintenance?show=done").data.decode()
    assert "Completed 15 Dec 2026" in page and "A Plumber" in page and "£85.00" in page and "Completed (1)" in page and "Open (0)" in page
    assert "Leaking tap" in client.get(f"/units/{uid}").data.decode()
    assert b"A Plumber" in client.get("/maintenance?show=all&format=csv").data
    client.post("/maintenance", data={"id": jid, "action": "delete"})
    with app.app_context():
        assert Job.query.count() == 0


def test_jobs_from_asana_are_placed_and_keep_what_is_entered_here(app, client, monkeypatch):
    from app import asana
    with app.app_context():
        site = Site.query.one()
        site.aliases = "TH, Test Hse"
        other = Site(name="Other Court, Town")
        db.session.add(other)
        db.session.flush()
        db.session.add_all([Unit(site_id=other.id, name="Flat 1 Other Court"), Unit(site_id=other.id, name="Flat 11 Other Court"), Unit(site_id=other.id, name="11B Other Court")])
        db.session.commit()
        uid = Unit.query.filter_by(name="Flat 1, Test House").one().id
        assert sv.match_place("Roof leak Flat 1 TH")[1].id == uid and sv.match_place("flat 1 other court boiler")[1].name == "Flat 1 Other Court"
        assert sv.match_place("Flat 11b Other Court sink")[1].name == "11B Other Court" and sv.match_place("Flat 11 Other Court sink")[1].name == "Flat 11 Other Court"
        assert sv.match_place("Flat 1 black mould") == (None, None)  # no site named, so it is not guessed
        assert sv.match_place("Other Court gutters")[1] is None and sv.match_place("Other Court gutters")[0].name == "Other Court, Town"
        assert sv.match_place("Bath in flat 7 TH")[1] is None  # no such flat
        assert sv.match_place("Room 1 Other Court door")[1] is None and sv.match_place("Test Hse fence")[1].id == uid  # a room number is not taken for a flat; a one-unit site needs no number
    tasks = [{"gid": "101", "name": "Roof leak Flat 1 TH", "notes": "Water through ceiling", "completed": False, "created_at": "2026-12-07T10:00:00.000Z", "due_on": "2026-12-18",
              "assignee": {"name": "Pat"}, "memberships": [{"section": {"name": "Urgent"}}], "permalink_url": "https://app.asana.com/0/1/101"},
             {"gid": "102", "name": "Shower leak", "completed": True, "completed_at": "2026-12-14T09:00:00.000Z", "created_at": "2026-12-11T10:00:00.000Z", "memberships": [{"section": {"name": "Completed"}}]},
             {"gid": "103", "name": "auto-response", "completed": False, "created_at": "2026-12-10T10:00:00.000Z", "memberships": [{"section": {"name": "RULES"}}]}]
    sent = []
    monkeypatch.setattr(asana, "fetch_tasks", lambda: (tasks, True))
    monkeypatch.setattr(asana, "sections", lambda: {"emergency": "s1", "urgent": "s2", "routine": "s3", "done": "s4"})

    def send(method, path, data):
        sent.append((method, path, data))
        return {"gid": "201", "permalink_url": "https://app.asana.com/0/1/201"} if path.startswith("/tasks?") else {}
    monkeypatch.setattr(asana, "_send", send)
    assert b"ASANA_TOKEN" in client.get("/maintenance").data  # not set up yet: the page says how
    client.post("/maintenance", data={"title": "Held here only", "priority": "routine"})
    assert sent == []  # with no link to Asana nothing is sent
    monkeypatch.setenv("ASANA_TOKEN", "x")
    monkeypatch.setenv("ASANA_PROJECT", "1")
    page = client.get("/maintenance?show=all").data.decode()  # opening the page refreshes from Asana
    assert "Roof leak Flat 1 TH" in page and "Shower leak" in page and "auto-response" not in page and "Refresh from Asana" in page and "both ways" in page
    with app.app_context():
        j = Job.query.filter_by(source_key="101").one()
        assert (j.unit_id, j.priority, j.status, j.due, j.assignee) == (uid, "urgent", "open", dt.date(2026, 12, 18), "Pat")
        done = Job.query.filter_by(source_key="102").one()
        assert done.completed == dt.date(2026, 12, 14) and done.priority == "routine" and Job.query.count() == 3
        jid = j.id
    same = {"id": jid, "title": "Roof leak Flat 1 TH", "priority": "urgent", "due": "2026-12-18", "status": "open", "detail": "Water through ceiling", "unit_id": uid}
    # 1. only what was changed here is sent, so a change made in Asana meanwhile is not overwritten; where, contractor, cost and notes go as a comment
    client.post("/maintenance", data={**same, "contractor": "A Roofer", "cost": "250.00", "notes": "Tile replaced"})
    assert sent == [("POST", "/tasks/101/stories", {"text": "Updated in GAIN. Contractor: A Roofer\nCost: £250.00\nNotes: Tile replaced"})]
    sent.clear()
    client.post("/maintenance", data={**same, "contractor": "A Roofer", "cost": "250.00", "notes": "Tile replaced"})
    assert sent == []  # nothing changed, nothing sent
    # 2. a new title, due date and priority go to the task and it moves section
    client.post("/maintenance", data={**same, "title": "Roof leak Flat 1 TH, tiles", "due": "2026-12-23", "priority": "emergency", "contractor": "A Roofer", "cost": "250.00", "notes": "Tile replaced"})
    assert sent == [("PUT", "/tasks/101", {"name": "Roof leak Flat 1 TH, tiles", "due_on": "2026-12-23"}), ("POST", "/sections/s1/addTask", {"task": "101"})]
    sent.clear()
    # 3. completing it here completes the task and moves it to the completed section; the completion date entered here is kept
    client.post("/maintenance", data={**same, "title": "Roof leak Flat 1 TH, tiles", "due": "2026-12-23", "priority": "emergency", "status": "done", "completed": "2026-12-19", "contractor": "A Roofer", "cost": "250.00", "notes": "Tile replaced"})
    assert sent == [("PUT", "/tasks/101", {"completed": True}), ("POST", "/sections/s4/addTask", {"task": "101"})]
    sent.clear()
    tasks[0].update(name="Roof leak Flat 1 TH, tiles", due_on="2026-12-23", completed=True, completed_at="2026-12-21T09:00:00.000Z", memberships=[{"section": {"name": "Completed"}}])
    client.post("/maintenance", data={"action": "sync"})
    with app.app_context():
        j = db.session.get(Job, jid)
        assert (j.title, j.status, j.completed, j.priority, j.contractor, j.notes, j.unit_id) == ("Roof leak Flat 1 TH, tiles", "done", dt.date(2026, 12, 19), "emergency", "A Roofer", "Tile replaced", uid)
        assert sv.money(j.cost) == Decimal("250.00")
    # 4. a change made in Asana arrives here: reopened and renamed there
    tasks[0].update(name="Roof leak Flat 1 TH (revisit)", completed=False, completed_at=None, memberships=[{"section": {"name": "Urgent"}}])
    client.post("/maintenance", data={"action": "sync"})
    with app.app_context():
        j = db.session.get(Job, jid)
        assert (j.title, j.status, j.completed, j.priority, j.contractor) == ("Roof leak Flat 1 TH (revisit)", "open", None, "urgent", "A Roofer")
    # 5. a job added here is created in Asana and linked; the one added before Asana was connected is created on its next save
    client.post("/maintenance", data={"title": "Gutter clear TH", "priority": "routine", "due": "2027-01-10", "detail": "Front and back"})
    assert sent == [("POST", "/tasks?opt_fields=permalink_url", {"name": "Gutter clear TH", "notes": "Front and back", "projects": ["1"], "due_on": "2027-01-10"}), ("POST", "/sections/s3/addTask", {"task": "201"})]
    with app.app_context():
        g = Job.query.filter_by(title="Gutter clear TH").one()
        assert (g.source_key, g.link, g.unit_id) == ("201", "https://app.asana.com/0/1/201", None)
        gid_job = g.id
    # 6. if Asana cannot be reached the shared fields are not changed here either, so the two never disagree
    def down(method, path, data):
        raise OSError("offline")
    monkeypatch.setattr(asana, "_send", down)
    r = client.post("/maintenance", data={"id": gid_job, "title": "Renamed while offline", "priority": "routine", "status": "done", "contractor": "B Gutters"}, follow_redirects=True)
    assert b"Asana could not be reached, so the changes to the title" in r.data
    with app.app_context():
        g = db.session.get(Job, gid_job)
        assert (g.title, g.status, g.contractor) == ("Gutter clear TH", "open", "B Gutters")
    # 7. a task that has left the project is marked, not deleted, and can then be deleted here; a linked one cannot
    client.post("/maintenance", data={"id": jid, "action": "delete"})
    client.post("/maintenance", data={"action": "sync"})
    with app.app_context():
        assert db.session.get(Job, jid) is not None and db.session.get(Job, gid_job).gone is True and db.session.get(Job, jid).gone is False
    assert "Not in Asana" in client.get("/maintenance?show=all").data.decode()
    client.post("/maintenance", data={"id": gid_job, "action": "delete"})
    with app.app_context():
        assert db.session.get(Job, gid_job) is None
    # 8. a failed refresh loses nothing, and writing can be switched off
    monkeypatch.setattr(asana, "fetch_tasks", lambda: (_ for _ in ()).throw(OSError("offline")))
    assert b"Asana could not be reached" in client.post("/maintenance", data={"action": "sync"}, follow_redirects=True).data
    with app.app_context():
        assert Job.query.filter(Job.source_key.isnot(None)).count() == 2
    monkeypatch.setenv("ASANA_READ_ONLY", "1")
    assert b"Writing back to Asana is switched off" in client.get(f"/maintenance?show=all&edit={jid}").data
    assert app.test_client().post("/tasks/sync-jobs").status_code == 403


def test_maintenance_file_loads_jobs_and_site_short_names(app, client):
    payload = {"format": "gain-maintenance-1", "sites": [{"name": "Test House", "aliases": "TH"}],
               "jobs": [{"key": "a1", "title": "Blocked gulley flat 1 TH", "priority": "routine", "status": "open", "reported": "2026-11-16", "link": "https://app.asana.com/0/1/a1"},
                        {"key": "a2", "title": "Whole building alarm", "site": "Test House", "priority": "emergency"}, {"key": "", "title": "ignored"}]}
    for _ in range(2):  # loading twice adds nothing twice
        r = client.post("/settings", data={"action": "import", "file": (io.BytesIO(json.dumps(payload).encode()), "m.json")}, content_type="multipart/form-data", follow_redirects=True)
    assert b"Repair jobs updated: 0 added, 2 updated" in r.data
    with app.app_context():
        assert Job.query.count() == 2 and Job.query.filter_by(source_key="a1").one().unit.name == "Flat 1, Test House" and Site.query.one().aliases == "TH"
        assert Job.query.filter_by(source_key="a2").one().site.name == "Test House"
    client.post("/settings", data={"action": "aliases", f"alias_1": "TH, Testy"})
    assert b'value="TH, Testy"' in client.get("/settings").data


def test_a_payment_or_charge_made_in_error_can_be_reversed_or_deleted(app, client):
    with app.app_context():
        sv.raise_due_charges(dt.date(2026, 2, 28))
        db.session.commit()
        t = Tenancy.query.one()
        first, second = sorted(t.charges, key=lambda c: c.date)[:2]
        tid, c1, c2, rent = t.id, first.id, second.id, sv.money(first.amount)
    # a receipt keyed in by mistake: 100 too much, so 100 sits on account
    client.post(f"/charges/{c1}/receipt", data={"amount": str(rent + 100), "date": "2026-03-01"})
    with app.app_context():
        pid = Payment.query.one().id
        assert sv.positions(dt.date(2026, 3, 2))[tid]["out"] == rent - 100  # the 100 went to the next charge
    # reversing needs the tick box
    r = client.post(f"/payments/{pid}/reverse", data={}, follow_redirects=True)
    assert b"Tick the box" in r.data
    with app.app_context():
        assert Payment.query.count() == 1
    r = client.post(f"/payments/{pid}/reverse", data={"confirm": "1"}, follow_redirects=True)
    assert b"reversed" in r.data
    with app.app_context():
        assert Payment.query.count() == 0 and sv.positions(dt.date(2026, 3, 2))[tid]["out"] == rent * 2
        assert Audit.query.filter_by(action="payment reversed").count() == 1
    # money held on account can be reversed too, with no charge affected
    client.post("/charges/on-account", data={"tenancy_id": tid, "amount": "75", "date": "2026-03-05"})
    with app.app_context():
        held = Payment.query.one()
        assert sv.positions(dt.date(2026, 3, 6))[tid]["out"] == rent * 2 - 75
        hid = held.id
    client.post(f"/payments/{hid}/reverse", data={"confirm": "1"})
    with app.app_context():
        assert Payment.query.count() == 0
    # a charge raised in error: its receipts are released and used on the other charge
    client.post(f"/charges/{c2}/receipt", data={"amount": str(rent), "date": "2026-03-07"})
    r = client.post(f"/charges/{c2}/delete", data={}, follow_redirects=True)
    assert b"Tick the box" in r.data
    r = client.post(f"/charges/{c2}/delete", data={"confirm": "1"}, follow_redirects=True)
    assert b"deleted" in r.data and b"back as money on account" in r.data
    with app.app_context():
        assert db.session.get(Charge, c2) is None
        p = sv.positions(dt.date(2026, 3, 8))[tid]
        assert p["out"] == 0 and p["credit"] == 0  # the released money paid the first charge
        assert Audit.query.filter_by(action="charge deleted").count() == 1
    # the buttons show on the pages, and a next link cannot leave the site
    assert b"Delete charge" in client.get("/charges?show=all").data
    assert b"Reverse payment" in client.get("/payments").data
    assert b"Reverse payment" in client.get(f"/tenancies/{tid}").data and b"Delete charge" in client.get(f"/tenancies/{tid}").data
    r = client.post(f"/charges/{c1}/delete", data={"confirm": "1", "next": "https://evil.example/"})
    assert r.status_code == 302 and "evil" not in r.headers["Location"]
    assert client.post("/payments/999999/reverse", data={"confirm": "1"}).status_code == 404
