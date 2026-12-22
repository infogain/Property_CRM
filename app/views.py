"""All pages. Every route except login and the health check needs a signed-in user (enforced in create_app)."""
import csv
import datetime as dt
import re
import io
import json
import secrets
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from flask import Blueprint, Response, flash, redirect, render_template, request, session, url_for
from flask_wtf.csrf import generate_csrf
from markupsafe import Markup
from werkzeug.security import check_password_hash

from . import asana
from . import backup as bk
from . import services as sv
from .models import (Audit, BankAccount, Charge, ComplianceItem, Contact, Document, Job, Payment, Site, Tenancy,
                     Unit, User, db)

bp = Blueprint("main", __name__)


def register_filters(app):
    app.jinja_env.filters["gbp"] = lambda v: "" if v is None else ("-" if Decimal(str(v)) < 0 else "") + f"£{abs(Decimal(str(v))):,.2f}"
    app.jinja_env.filters["d"] = lambda v: v.strftime("%d %b %Y") if v else ""
    app.jinja_env.filters["ttype"] = lambda v: sv.TENANCY_TYPES.get(v, v or "")
    app.jinja_env.filters["ucat"] = lambda v: sv.UNIT_CATEGORIES.get(v or "long_let", v)
    app.jinja_env.filters["jprio"] = lambda v: sv.JOB_PRIORITIES.get(v or "routine", v)
    app.jinja_env.globals["unit_categories"] = sv.UNIT_CATEGORIES
    app.jinja_env.globals["job_priorities"] = sv.JOB_PRIORITIES
    app.jinja_env.globals["today"] = sv.today
    app.jinja_env.globals["csrf"] = lambda: Markup('<input type="hidden" name="csrf_token" value="%s">') % generate_csrf()


def _amount(name):
    try:
        return sv.money(request.form.get(name, "").replace("£", "").replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _csv(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _status_chip(p, on):
    if not p or p["out"] <= 0:
        return ("ok", "Up to date")
    if p["overdue"] > 0:
        return ("bad" if p["days"] > 14 else "warn", f"Overdue {p['days']} day{'' if p['days'] == 1 else 's'}")
    return ("info", "Due")


# ---------------------------------------------------------------- sign in

@bp.get("/healthz")
def healthz():
    return "ok"


@bp.route("/login", methods=["GET", "POST"])
def login():
    no_users = User.query.first() is None
    if request.method == "POST" and not no_users:
        email = request.form.get("email", "").strip().lower()
        user = User.query.filter_by(email=email).first()
        now = dt.datetime.utcnow()
        if user and user.locked_until and user.locked_until > now:
            flash("Too many failed attempts. Try again in 15 minutes.", "bad")
        elif user and check_password_hash(user.password_hash, request.form.get("password", "")):
            user.failed_logins, user.locked_until = 0, None
            session.clear()
            session.permanent = True
            session["uid"], session["email"] = user.id, user.email
            db.session.add(Audit(user_email=user.email, action="signed in"))
            db.session.commit()
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("main.dashboard"))
        else:
            if user:
                user.failed_logins = (user.failed_logins or 0) + 1
                if user.failed_logins >= 5:
                    user.locked_until, user.failed_logins = now + dt.timedelta(minutes=15), 0
                db.session.commit()
            flash("Email or password not recognised.", "bad")
    return render_template("login.html", no_users=no_users)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.login"))


# ---------------------------------------------------------------- dashboard

@bp.get("/")
def dashboard():
    on = sv.today()
    pos = sv.positions(on)
    current = Tenancy.query.filter_by(status="current").all()
    units = Unit.query.filter_by(archived=False).all()
    let_ids = {t.unit_id for t in current}
    by_site = defaultdict(lambda: {"units": 0, "let": 0, "short": 0, "comm": 0, "out": sv.D0, "overdue": sv.D0, "roll": sv.D0})
    for u in units:
        s = by_site[u.site.name]
        cat = u.category or "long_let"
        if cat in ("long_let", "commercial"):  # commercial lets count towards the let figure; short lets and units not for letting do not
            s["units"] += 1
            s["let"] += 1 if u.id in let_ids else 0
            s["comm"] += 1 if cat == "commercial" else 0
        elif cat == "short_let":
            s["short"] += 1
    for t in Tenancy.query.all():
        p = pos.get(t.id)
        s = by_site[t.unit.site.name]
        if p:
            s["out"] += p["out"]
            s["overdue"] += p["overdue"]
        if t.status == "current" and t.rent_amount:
            s["roll"] += _monthly(t)
    rows = sorted((n, s) for n, s in by_site.items() if s["units"] or s["short"] or s["comm"] or s["out"] or s["roll"])
    soon = on + dt.timedelta(days=90)
    expiring = ComplianceItem.query.filter(ComplianceItem.archived.is_(False), ComplianceItem.expiry_date.isnot(None), ComplianceItem.expiry_date <= soon).order_by(ComplianceItem.expiry_date).all()
    tot = lambda k: sum((s[k] for _, s in rows), sv.D0 if k in ("out", "overdue", "roll") else 0)
    totals = {"units": tot("units"), "let": tot("let"), "short": tot("short"), "comm": tot("comm"), "out": sum((p["out"] for p in pos.values()), sv.D0),
              "overdue": sum((p["overdue"] for p in pos.values()), sv.D0), "roll": tot("roll"),
              "owing": sum(1 for p in pos.values() if p["out"] > 0), "settled": sum(1 for t in current if not pos.get(t.id) or pos[t.id]["out"] <= 0), "tenancies": len(current)}
    worst = sorted([(t, pos[t.id]) for t in Tenancy.query.all() if pos.get(t.id) and pos[t.id]["overdue"] > 0], key=lambda r: -r[1]["days"])[:8]
    return render_template("dashboard.html", totals=totals, by_site=rows, expiring=expiring, worst=worst, on=on, empty=not units, short_lets=sv.short_let_groups(on),
                           voids=sv.voids(on), jobs=sv.job_counts(Job.query.all(), on))


_monthly = sv.monthly_rent


# ---------------------------------------------------------------- units

@bp.route("/units", methods=["GET", "POST"])
def units():
    if request.method == "POST":
        name, site_name = request.form.get("name", "").strip(), request.form.get("site", "").strip()
        if not name or not site_name:
            flash("A unit needs a name and a site.", "bad")
        else:
            site = Site.query.filter_by(name=site_name).first() or Site(name=site_name)
            db.session.add(site)
            db.session.flush()
            db.session.add(Unit(site_id=site.id, name=name, address=request.form.get("address", "").strip() or None, postcode=request.form.get("postcode", "").strip() or None))
            sv.audit("unit added", name)
            db.session.commit()
            flash("Unit added.", "ok")
        return redirect(url_for("main.units"))
    pos = sv.positions()
    sites = Site.query.order_by(Site.name).all()
    return render_template("units.html", sites=sites, pos=pos)


@bp.route("/units/<int:uid>", methods=["GET", "POST"])
def unit(uid):
    u = db.get_or_404(Unit, uid)
    if request.method == "POST" and request.form.get("action") == "void_note":
        u.void_note = request.form.get("void_note", "").strip()[:200] or None
        sv.audit("void note saved", f"{u.name}: {u.void_note or 'cleared'}")
        db.session.commit()
        flash("Saved.", "ok")
        return redirect(url_for("main.tenancies", show="voids") if request.form.get("back") == "voids" else url_for("main.unit", uid=u.id))
    if request.method == "POST":
        name, site_name, cat = request.form.get("name", "").strip(), request.form.get("site", "").strip(), request.form.get("category")
        if not name or not site_name or cat not in sv.UNIT_CATEGORIES:
            flash("A unit needs a name, a site and a use.", "bad")
        else:
            site = Site.query.filter_by(name=site_name).first() or Site(name=site_name)
            db.session.add(site)
            db.session.flush()
            sv.audit("unit updated", f"{u.name}: site {u.site.name} to {site.name}, use {u.category} to {cat}")
            u.name, u.site_id, u.category, u.lettable = name, site.id, cat, cat != "not_let"
            db.session.commit()
            flash("Saved.", "ok")
        return redirect(url_for("main.unit", uid=u.id))
    items = ComplianceItem.query.filter((ComplianceItem.unit_id == u.id) | ((ComplianceItem.site_id == u.site_id) & ComplianceItem.unit_id.is_(None))).order_by(ComplianceItem.expiry_date).all()
    jobs = Job.query.filter((Job.unit_id == u.id) | ((Job.site_id == u.site_id) & Job.unit_id.is_(None))).order_by(Job.status.desc(), Job.reported.desc()).all()
    return render_template("unit.html", u=u, items=items, pos=sv.positions(), on=sv.today(), sites=Site.query.order_by(Site.name).all(), jobs=jobs)


# ---------------------------------------------------------------- tenancies

@bp.route("/tenancies", methods=["GET", "POST"])
def tenancies():
    if request.method == "POST":
        u = db.session.get(Unit, request.form.get("unit_id", type=int) or 0)
        tenant_ids = request.form.getlist("tenant_ids", type=int)
        rent, start = _amount("rent"), sv.parse_date(request.form.get("start"))
        if not u or not tenant_ids or not rent or not start:
            flash("A tenancy needs a unit, at least one tenant, a rent and a start date.", "bad")
        elif u.current_tenancy:
            flash("That unit already has a current tenancy. End it first.", "bad")
        else:
            first = sv.parse_date(request.form.get("first_charge")) or start
            t = Tenancy(unit_id=u.id, tenancy_type=request.form.get("type") or "ast", start_date=start, rent_amount=rent, rent_every=request.form.get("every", type=int) or 1,
                        rent_period=request.form.get("period") or "month", rent_anchor=first, next_charge_date=first, auto_charge=True)
            t.tenants = Contact.query.filter(Contact.id.in_(tenant_ids)).all()
            db.session.add(t)
            sv.audit("tenancy created", f"{u.name}, rent {rent}, from {start}")
            db.session.commit()
            flash("Tenancy created. The first rent charge will be raised on its due date.", "ok")
            return redirect(url_for("main.tenancy", tid=t.id))
        return redirect(url_for("main.tenancies"))
    show, find = request.args.get("show", "current"), " ".join(request.args.get("q", "").split())[:100]
    words = find.lower().split()

    def hit(t):  # every word typed must appear somewhere in the tenancy's unit, site, tenants or their contact details
        hay = " ".join(filter(None, [t.unit.name, t.unit.site.name, t.unit.address, t.unit.postcode, sv.TENANCY_TYPES.get(t.tenancy_type, ""), t.notes]
                              + [x for c in t.tenants for x in (c.display_name, c.company, c.email, c.phone)])).lower()
        label = f"{t.unit.name} {t.unit.site.name}".lower()  # a short number such as a flat number must match a whole word in the unit, not part of a phone number
        return all(re.search(rf"\b{w}\b", label) if w.isdigit() and len(w) < 5 else (w in hay or w in hay.replace(" ", "")) for w in words)
    found = [t for t in Tenancy.query.all() if hit(t)] if words else Tenancy.query.all()
    pos, on = sv.positions(), sv.today()
    owes = lambda t: bool(pos.get(t.id)) and pos[t.id]["out"] > 0
    v = sv.voids(on)
    if words:  # the same search narrows the voids view, by unit and site only
        near = lambda u: all(w in f"{u.name} {u.site.name}".lower() for w in words)
        v["vacant"], v["leaving"] = [x for x in v["vacant"] if near(x["unit"])], [t for t in v["leaving"] if t in found]
    counts = {"current": sum(t.status == "current" for t in found), "owing": sum(owes(t) for t in found), "notice": sum(bool(t.notice_served) for t in found),
              "ended": sum(t.status == "ended" for t in found), "all": len(found), "voids": len(v["vacant"])}
    pick = {"all": lambda t: True, "owing": owes, "notice": lambda t: bool(t.notice_served)}.get(show, lambda t: t.status == show)
    rows = sorted([t for t in found if pick(t)], key=lambda t: (t.notice_expires, t.unit.name) if show == "notice" else (t.unit.site.name, t.unit.name))
    return render_template("tenancies.html", rows=rows, pos=pos, on=on, show=show, chip=_status_chip, find=find, counts=counts, voids=v, monthly=_monthly,
                           units=Unit.query.filter_by(archived=False).order_by(Unit.name).all(), contacts=Contact.query.filter_by(archived=False).order_by(Contact.display_name).all())


@bp.get("/tenancies/<int:tid>")
def tenancy(tid):
    t = db.get_or_404(Tenancy, tid)
    on = sv.today()
    p = sv.positions(on).get(t.id)
    return render_template("tenancy.html", t=t, entries=list(reversed(sv.statement(t))), payment_by_id={x.id: x for x in Payment.query.filter_by(tenancy_id=t.id)}, p=p, chip=_status_chip(p, on), accounts=BankAccount.query.order_by(BankAccount.name).all(), on=on,
                           printable=request.args.get("print") == "1")


@bp.post("/tenancies/<int:tid>/payment")
def tenancy_payment(tid):
    t = db.get_or_404(Tenancy, tid)
    amount, date = _amount("amount"), sv.parse_date(request.form.get("date"))
    if not amount or amount <= 0 or not date:
        flash("Enter an amount and a date.", "bad")
    else:
        acc = db.session.get(BankAccount, request.form.get("account_id", type=int) or 0)
        _, left = sv.record_payment(t, amount, date, request.form.get("reference", ""), acc, "manual")
        db.session.commit()
        flash(f"Payment of £{amount:,.2f} recorded." + (f" £{left:,.2f} is held as credit." if left > 0 else ""), "ok")
    return redirect(url_for("main.tenancy", tid=t.id))


@bp.post("/tenancies/<int:tid>/charge")
def tenancy_charge(tid):
    t = db.get_or_404(Tenancy, tid)
    amount, date = _amount("amount"), sv.parse_date(request.form.get("date"))
    if not amount or amount <= 0 or not date:
        flash("Enter an amount and a date.", "bad")
    else:
        db.session.add(Charge(tenancy_id=t.id, contact_id=t.tenants[0].id if t.tenants else None, number=sv.next_charge_number(), date=date, kind=request.form.get("kind") or "other",
                              description=request.form.get("description", "").strip()[:300] or "Charge", amount=amount))
        sv.audit("charge added", f"{amount} on {date} for tenancy {t.id} ({t.unit.name})")
        used = sv.apply_credit(t)
        db.session.commit()
        flash("Charge added." + (f" £{used:,.2f} held on account was set against it." if used > 0 else ""), "ok")
    return redirect(url_for("main.tenancy", tid=t.id))


@bp.post("/tenancies/<int:tid>/update")
def tenancy_update(tid):
    t = db.get_or_404(Tenancy, tid)
    action = request.form.get("action")
    if action == "end":
        end = sv.parse_date(request.form.get("end_date"))
        if not end:
            flash("Enter the end date.", "bad")
        else:
            t.status, t.end_date, t.auto_charge = "ended", end, False
            sv.audit("tenancy ended", f"{t.unit.name} on {end}")
            flash("Tenancy ended. No further rent will be charged.", "ok")
    elif action == "rent":
        rent = _amount("rent")
        if not rent or rent <= 0:
            flash("Enter the new rent.", "bad")
        else:
            sv.audit("rent changed", f"{t.unit.name}: {t.rent_amount} to {rent}")
            t.rent_amount = rent
            flash("Rent updated for future charges.", "ok")
    elif action == "notice":
        served, expires = sv.parse_date(request.form.get("served")), sv.parse_date(request.form.get("expires"))
        if request.form.get("clear"):
            sv.audit("notice cleared", f"{t.unit.name}: served {t.notice_served}, expiring {t.notice_expires}")
            t.notice_served = t.notice_expires = t.notice_detail = None
            flash("Notice removed from this tenancy.", "ok")
        elif not served or not expires or expires < served:
            flash("Enter the date the notice was served and the date it expires.", "bad")
        else:
            t.notice_served, t.notice_expires, t.notice_detail = served, expires, request.form.get("detail", "").strip()[:200] or None
            sv.audit("notice recorded", f"{t.unit.name}: served {served}, expires {expires}")
            flash("Notice recorded.", "ok")
    elif action == "leaving":
        if request.form.get("clear"):
            t.leaving_on = t.leaving_note = None
            sv.audit("tenant leaving cleared", t.unit.name)
            flash("Removed.", "ok")
        else:
            when, note = sv.parse_date(request.form.get("leaving_on")), request.form.get("leaving_note", "").strip()[:200] or None
            if not when and not note:
                flash("Enter the date the tenant expects to leave, or a note if the date is not known yet.", "bad")
            else:
                t.leaving_on, t.leaving_note = when, note
                sv.audit("tenant leaving recorded", f"{t.unit.name}: {when or 'date not known'}")
                flash("Recorded. The tenancy now shows under Voids as leaving.", "ok")
    elif action == "checks":
        t.deposit_protected, t.right_to_rent_checked, t.agreement_signed = (bool(request.form.get(k)) for k in ("deposit_protected", "right_to_rent_checked", "agreement_signed"))
        t.deposit_amount = _amount("deposit_amount") or None
        t.auto_charge = bool(request.form.get("auto_charge")) and t.status == "current"
        t.notes = request.form.get("notes", "").strip() or None
        sv.audit("tenancy checks updated", t.unit.name)
        flash("Saved.", "ok")
    db.session.commit()
    return redirect(url_for("main.tenancy", tid=t.id))


# ---------------------------------------------------------------- contacts

@bp.route("/contacts", methods=["GET", "POST"])
def contacts():
    if request.method == "POST":
        name = request.form.get("display_name", "").strip()
        if not name:
            flash("A contact needs a name.", "bad")
        else:
            c = Contact(display_name=name, email=request.form.get("email", "").strip() or None, phone=request.form.get("phone", "").strip() or None, tags=request.form.get("tags", "").strip() or "Tenant")
            db.session.add(c)
            sv.audit("contact added", name)
            db.session.commit()
            flash("Contact added.", "ok")
        return redirect(url_for("main.contacts"))
    q = request.args.get("q", "").strip()
    query = Contact.query
    if q:
        like = f"%{q}%"
        query = query.filter(Contact.display_name.ilike(like) | Contact.email.ilike(like) | Contact.phone.ilike(like))
    return render_template("contacts.html", rows=query.order_by(Contact.display_name).all(), q=q)


@bp.route("/contacts/<int:cid>", methods=["GET", "POST"])
def contact(cid):
    c = db.get_or_404(Contact, cid)
    if request.method == "POST":
        c.display_name = request.form.get("display_name", "").strip() or c.display_name
        for f in ("email", "phone", "address", "tags", "notes", "company"):
            setattr(c, f, request.form.get(f, "").strip() or None)
        c.archived = bool(request.form.get("archived"))
        sv.audit("contact updated", c.display_name)
        db.session.commit()
        flash("Saved.", "ok")
        return redirect(url_for("main.contact", cid=c.id))
    return render_template("contact.html", c=c)


# ---------------------------------------------------------------- income

@bp.get("/charges")
def charges():
    on, paid = sv.today(), sv.paid_by_charge()
    show = request.args.get("show", "unpaid")
    rows = []
    for c in Charge.query.order_by(Charge.date.desc(), Charge.id.desc()).all():
        due = sv.money(c.amount) - paid.get(c.id, sv.D0)
        status = sv.charge_status(due, c.date, on)
        if show == "all" or (show == "unpaid" and due > 0) or (show == "overdue" and status == "Overdue"):
            rows.append((c, due, status))
    if request.args.get("format") == "csv":
        return _csv("charges.csv", ["Number", "Date", "Unit", "Tenant", "Description", "Amount", "Balance due", "Status"],
                    [[c.number, c.date, c.tenancy.unit.name if c.tenancy else "", c.tenancy.tenant_names if c.tenancy else (c.contact.display_name if c.contact else ""), c.description, c.amount, due, st] for c, due, st in rows])
    pos = sv.positions(on)
    on_account = sorted([(t, pos[t.id]["credit"]) for t in Tenancy.query.all() if pos.get(t.id) and pos[t.id].get("credit", sv.D0) > 0], key=lambda r: (r[0].unit.site.name, r[0].unit.name))
    current = sorted(Tenancy.query.filter_by(status="current").all(), key=lambda t: (t.unit.site.name, [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", t.unit.name)]))
    return render_template("charges.html", rows=rows[:1500], show=show, total=sum((r[1] for r in rows), sv.D0), count=len(rows), on=on, on_account=on_account, tenancies=current,
                           accounts=BankAccount.query.order_by(BankAccount.name).all())


@bp.post("/charges/<int:cid>/receipt")
def charge_receipt(cid):
    """Money received for one charge. Less than the balance is a part payment; more is carried to other charges, then held on account."""
    c = db.get_or_404(Charge, cid)
    amount, date = _amount("amount"), sv.parse_date(request.form.get("date"))
    if not c.tenancy:
        flash("This charge is not attached to a tenancy, so a receipt cannot be recorded against it here.", "bad")
    elif not amount or amount <= 0 or not date:
        flash("Enter the amount received and the date.", "bad")
    else:
        due = sv.money(c.amount) - sv.paid_by_charge().get(c.id, sv.D0)
        acc = db.session.get(BankAccount, request.form.get("account_id", type=int) or 0)
        _, left = sv.record_payment(c.tenancy, amount, date, request.form.get("reference", ""), acc, "manual", first=c)
        db.session.commit()
        msg = f"£{amount:,.2f} recorded against {c.number or 'the charge'} for {c.tenancy.unit.name}."
        if amount < due:
            msg += f" Part payment: £{due - amount:,.2f} is still due on it."
        if left > 0:
            msg += f" £{left:,.2f} is held on account."
        flash(msg, "ok")
    return redirect(url_for("main.charges", show=request.form.get("show") or "unpaid"))


@bp.post("/charges/on-account")
def charge_on_account():
    """Money received with no charge to put it against yet. Any unpaid charge is settled first; the rest waits for the next charge."""
    t = db.session.get(Tenancy, request.form.get("tenancy_id", type=int) or 0)
    amount, date = _amount("amount"), sv.parse_date(request.form.get("date"))
    if not t or not amount or amount <= 0 or not date:
        flash("Choose the tenancy and enter the amount and the date.", "bad")
    else:
        acc = db.session.get(BankAccount, request.form.get("account_id", type=int) or 0)
        _, left = sv.record_payment(t, amount, date, request.form.get("reference", ""), acc, "manual")
        db.session.commit()
        used = amount - left
        flash(f"£{amount:,.2f} recorded for {t.unit.name}." + (f" £{used:,.2f} went against unpaid charges." if used > 0 else "") + (f" £{left:,.2f} is held on account and will be used when the next charge is raised." if left > 0 else ""), "ok")
    return redirect(url_for("main.charges", show=request.form.get("show") or "unpaid"))


def _back(default="main.charges"):
    """Return to the page the button was pressed on, only ever inside this site."""
    nxt = request.form.get("next", "")
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for(default))


@bp.post("/charges/<int:cid>/delete")
def charge_delete(cid):
    """Remove a charge raised in error. Needs the tick box; receipts against it are released, not lost."""
    c = db.get_or_404(Charge, cid)
    if not request.form.get("confirm"):
        flash("Tick the box to confirm before deleting a charge.", "bad")
    else:
        number, freed, reused = c.number or "The charge", *sv.remove_charge(c)
        db.session.commit()
        msg = f"{number} deleted."
        if freed > 0:
            msg += f" £{freed:,.2f} that had been received against it is back as money on account"
            msg += f" and £{reused:,.2f} of it was set against other unpaid charges." if reused > 0 else "."
        flash(msg, "ok")
    return _back()


@bp.post("/payments/<int:pid>/reverse")
def payment_reverse(pid):
    """Reverse money recorded in error, including money held on account. The charges it had paid become unpaid again."""
    p = db.get_or_404(Payment, pid)
    if not request.form.get("confirm"):
        flash("Tick the box to confirm before reversing a payment.", "bad")
    else:
        amount, unit = sv.money(p.amount), p.tenancy.unit.name if p.tenancy else "no tenancy"
        spent = sv.reverse_payment(p)
        db.session.commit()
        flash(f"Payment of £{amount:,.2f} for {unit} reversed." + (f" £{spent:,.2f} of charges it had paid are unpaid again." if spent > 0 else " It was held on account, so no charge is affected."), "ok")
    return _back("main.payments")


@bp.get("/payments")
def payments():
    rows = Payment.query.order_by(Payment.date.desc(), Payment.id.desc()).limit(1500).all()
    return render_template("payments.html", rows=rows, total=Payment.query.count())


@bp.get("/arrears")
def arrears():
    on = sv.today()
    pack = sv.arrears_pack(on)
    if request.args.get("format") == "csv":
        return _csv("arrears.csv", ["Site", "Unit", "Tenant", "Email", "Phone", "Overdue", "Days overdue", "Oldest unpaid", "Last payment", "Suggested step"],
                    [[r["tenancy"].unit.site.name, r["tenancy"].unit.name, r["tenancy"].tenant_names, "; ".join(c.email or "" for c in r["tenancy"].tenants),
                      "; ".join(c.phone or "" for c in r["tenancy"].tenants), r["pos"]["overdue"], r["pos"]["days"], r["pos"]["oldest"], r["pos"]["last_date"], r["step"]] for r in pack])
    return render_template("arrears.html", pack=pack, on=on, total=sum((r["pos"]["overdue"] for r in pack), sv.D0))


# ---------------------------------------------------------------- short lets

@bp.route("/short-lets", methods=["GET", "POST"])
def short_lets():
    if request.method == "POST":
        site = db.session.get(Site, request.form.get("site_id", type=int) or 0)
        amount, date = _amount("amount"), sv.parse_date(request.form.get("date"))
        if not site or not amount or amount <= 0 or not date:
            flash("Enter an amount and a date.", "bad")
        else:
            sv.record_short_let_income(site, amount, date, request.form.get("source", ""), request.form.get("reference", ""), db.session.get(BankAccount, request.form.get("account_id", type=int) or 0))
            db.session.commit()
            flash(f"Income of £{amount:,.2f} recorded for {site.name}.", "ok")
        return redirect(url_for("main.short_lets"))
    return render_template("short_lets.html", groups=sv.short_let_groups(), accounts=BankAccount.query.order_by(BankAccount.name).all(), on=sv.today())


# ---------------------------------------------------------------- compliance

@bp.route("/compliance", methods=["GET", "POST"])
def compliance():
    if request.method == "POST":
        item = db.session.get(ComplianceItem, request.form.get("id", type=int) or 0) or ComplianceItem()
        if request.form.get("action") == "gas":
            site = db.session.get(Site, request.form.get("site_id", type=int) or 0)
            if site:
                site.no_gas = request.form.get("no_gas") == "1"
                sv.audit("site gas supply changed", f"{site.name}: {'no gas' if site.no_gas else 'has gas'}")
                db.session.commit()
                flash("Saved.", "ok")
            return redirect(url_for("main.compliance", site=site.id if site else None))
        if request.form.get("action") == "archive" and item.id:
            item.archived = True
            sv.audit("compliance item archived", f"{item.category} {item.expiry_date}")
        else:
            category = request.form.get("category", "").strip()
            if not category:
                flash("Enter what the item is, for example Gas or EPC.", "bad")
                return redirect(url_for("main.compliance"))
            unit = db.session.get(Unit, request.form.get("unit_id", type=int) or 0)
            site = db.session.get(Site, request.form.get("site_id", type=int) or 0)
            if not unit and not site and not item.id:
                flash("Choose the unit or the site it belongs to.", "bad")
                return redirect(url_for("main.compliance"))
            item.kind, item.category = request.form.get("kind") or "certificate", category
            if unit or site:  # when changing an item, leaving both blank keeps where it already belongs
                item.unit_id, item.site_id = unit.id if unit else None, (unit.site_id if unit else site.id)
            item.expiry_date, item.supplier, item.reference = sv.parse_date(request.form.get("expiry")), request.form.get("supplier", "").strip() or None, request.form.get("reference", "").strip()[:200] or None
            typed = request.form.get("link", "").strip()
            item.link = sv.clean_link(typed)
            if typed and not item.link:
                flash("The document link was left out: it must start with https://", "bad")
            db.session.add(item)
            sv.audit("compliance item saved", f"{category} expiring {item.expiry_date}")
        db.session.commit()
        flash("Saved.", "ok")
        return redirect(url_for("main.compliance"))
    on = sv.today()
    every = ComplianceItem.query.filter_by(archived=False).order_by(ComplianceItem.expiry_date).all()
    site_id, show = request.args.get("site", type=int), request.args.get("show", "")
    items = [i for i in every if not site_id or i.site_id == site_id]
    editing = db.session.get(ComplianceItem, request.args.get("edit", type=int) or 0)

    def rag(i):
        if not i.expiry_date:
            return ("none", "No expiry date")
        n = (i.expiry_date - on).days
        return ("bad", "Expired") if n < 0 else (("warn", f"{n} days left") if n <= 90 else ("ok", "In date"))
    cats = ["Electrical", "EPC", "Gas"]
    held = defaultdict(dict)
    for i in every:  # where a unit holds two of a kind, the later expiry is the one shown
        if i.unit_id and i.category in cats:
            old = held[i.unit_id].get(i.category)
            if not old or (i.expiry_date and (not old.expiry_date or i.expiry_date > old.expiry_date)):
                held[i.unit_id][i.category] = i
    nat = lambda u: (u.site.name, [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", u.name)])
    let_units = sorted({t.unit for t in Tenancy.query.filter_by(status="current") if not site_id or t.unit.site_id == site_id}, key=nat)
    counts = {"all": len(items), "attention": sum(1 for i in items if rag(i)[0] in ("bad", "warn")), "nolink": sum(1 for i in items if not i.link)}
    if show == "attention":
        items = [i for i in items if rag(i)[0] in ("bad", "warn")]
    elif show == "nolink":
        items = [i for i in items if not i.link]
    return render_template("compliance.html", items=items, rag=rag, cats=cats, held=held, let_units=let_units, units=sorted(Unit.query.all(), key=nat), sites=Site.query.order_by(Site.name).all(),
                           site_id=site_id, show=show, counts=counts, editing=editing)


# ---------------------------------------------------------------- repairs and maintenance

def _sync_jobs(quiet=False):
    """Refresh from Asana. A failure never loses what is already held."""
    try:
        r = asana.sync()
        db.session.commit()
        if not quiet:
            flash(f"Refreshed from Asana: {r['added']} new, {r['updated']} updated.", "ok")
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        sv.set_setting("last_job_sync", sv.now_text())  # wait before trying again
        db.session.commit()
        flash(f"Asana could not be reached, so the jobs below are as last refreshed. {e}", "bad")


@bp.route("/maintenance", methods=["GET", "POST"])
def maintenance():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "sync":
            if asana.ready():
                _sync_jobs()
            return redirect(url_for("main.maintenance"))
        job = db.session.get(Job, request.form.get("id", type=int) or 0)
        if action == "delete" and job and (not job.source_key or job.gone):  # a job still linked to an Asana task is removed in Asana, not here
            sv.audit("repair job deleted", job.title)
            db.session.delete(job)
            db.session.commit()
            flash("Job deleted.", "ok")
            return redirect(url_for("main.maintenance"))
        job = job or Job(reported=sv.today())
        linked, write = bool(job.source_key), asana.can_write()
        live = linked and write and not job.gone  # a job whose changes go to its Asana task
        unit = db.session.get(Unit, request.form.get("unit_id", type=int) or 0)
        site = unit.site if unit else db.session.get(Site, request.form.get("site_id", type=int) or 0)
        was = {"Where": (job.unit.name if job.unit else (job.site.name if job.site else "")), "Contractor": job.contractor or "", "Cost": f"£{sv.money(job.cost):,.2f}" if job.cost is not None else "", "Notes": job.notes or ""}
        job.unit_id, job.site_id = unit.id if unit else None, site.id if site else None
        job.contractor, job.notes = request.form.get("contractor", "").strip()[:200] or None, request.form.get("notes", "").replace("\r\n", "\n").strip() or None
        job.cost = _amount("cost") or None
        now = {"Where": (unit.name if unit else (site.name if site else "")), "Contractor": job.contractor or "", "Cost": f"£{sv.money(job.cost):,.2f}" if job.cost is not None else "", "Notes": job.notes or ""}
        ok = True
        if not linked or live:  # without a way to write to Asana, a linked job keeps what Asana gave it
            title = request.form.get("title", "").strip()[:300]
            if not title:
                flash("Enter what the job is.", "bad")
                return redirect(url_for("main.maintenance"))
            new = {"title": title, "priority": request.form.get("priority") if request.form.get("priority") in sv.JOB_PRIORITIES else (job.priority or "routine"),
                   "due": sv.parse_date(request.form.get("due")), "status": "done" if request.form.get("status") == "done" else "open"}
            if "detail" in request.form:
                new["detail"] = request.form.get("detail", "").replace("\r\n", "\n").strip()[:sv.DETAIL_MAX] or None
            same = lambda k: (getattr(job, k) or "").replace("\r\n", "\n").strip() == (new[k] or "") if k == "detail" else getattr(job, k) == new[k]
            changes = {k: v for k, v in new.items() if job.id is None or not same(k)}
            done = new["status"] == "done"
            if write and not job.gone:
                try:
                    if linked:
                        asana.push_changes(job.source_key, changes, new["priority"], done)
                    else:
                        job.source_key, job.link = asana.push_new(new["title"], new.get("detail", job.detail), new["priority"], new["due"], done)
                        linked = True
                except Exception as e:  # noqa: BLE001
                    ok = False
                    flash(("Asana could not be reached, so the changes to the title, priority, dates and status were not saved. " if linked else
                           "Asana could not be reached, so the job is held here only. Save it again later to create it in Asana. ") + str(e), "bad")
            if ok or not linked:
                for k, v in new.items():
                    setattr(job, k, v)
                job.completed = (sv.parse_date(request.form.get("completed")) or job.completed or sv.today()) if done else None
            if not linked:
                job.reported = sv.parse_date(request.form.get("reported")) or job.reported or sv.today()
                job.assignee = request.form.get("assignee", "").strip()[:100] or None
        if linked and write and not job.gone:
            moved = [f"{k}: {now[k] or 'cleared'}" for k in now if now[k] != was[k]]
            if moved:
                try:
                    asana.comment(job.source_key, "Updated in GAIN. " + "\n".join(moved))
                except Exception:  # noqa: BLE001
                    flash("Saved here, but the note of it could not be added to the Asana task.", "bad")
        db.session.add(job)
        sv.audit("repair job saved", job.title)
        db.session.commit()
        if ok:
            flash("Saved, and Asana updated." if linked and write and not job.gone else "Saved.", "ok")
        return redirect(url_for("main.maintenance", show=request.form.get("show") or None))
    on = sv.today()
    last = sv.get_setting("last_job_sync")
    if asana.ready() and (not last or (dt.datetime.utcnow() - dt.datetime.strptime(last, "%Y-%m-%d %H:%M")).total_seconds() > 1800):
        _sync_jobs(quiet=True)
        last = sv.get_setting("last_job_sync")
    site_id, show = request.args.get("site", type=int), request.args.get("show", "open")
    every = [j for j in Job.query.all() if not site_id or j.site_id == site_id]
    counts = sv.job_counts(every, on)
    pick = {"open": lambda j: j.status != "done", "overdue": lambda j: j.status != "done" and j.due and j.due < on, "done": lambda j: j.status == "done",
            "unplaced": lambda j: j.status != "done" and not j.site_id}.get(show, lambda j: True)
    rank = {"emergency": 0, "urgent": 1, "routine": 2}
    rows = sorted([j for j in every if pick(j)], key=lambda j: (j.status == "done", rank.get(j.priority, 2), j.due or dt.date.max, j.title.lower()) if show != "done"
                  else (-(j.completed or dt.date.min).toordinal(), j.title.lower()))
    year = sum((sv.money(j.cost) for j in every if j.cost and (j.completed or j.reported or on).year == on.year), sv.D0)
    nat = lambda u: (u.site.name, [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", u.name)])
    if request.args.get("format") == "csv":
        return _csv("repairs.csv", ["Priority", "Status", "Site", "Unit", "Job", "Reported", "Due", "Completed", "With", "Contractor", "Cost", "Link"],
                    [[sv.JOB_PRIORITIES.get(j.priority, ""), "Completed" if j.status == "done" else "Open", j.site.name if j.site else "", j.unit.name if j.unit else "", j.title, j.reported or "", j.due or "",
                      j.completed or "", j.assignee or "", j.contractor or "", j.cost if j.cost is not None else "", j.link or ""] for j in rows])
    return render_template("maintenance.html", rows=rows, counts=counts, show=show, site_id=site_id, on=on, sites=Site.query.order_by(Site.name).all(), units=sorted(Unit.query.filter_by(archived=False).all(), key=nat),
                           editing=db.session.get(Job, request.args.get("edit", type=int) or 0), asana_ready=asana.ready(), asana_write=asana.can_write(), last_sync=last, year=year, detail_max=sv.DETAIL_MAX,
                           from_asana=any(j.source_key for j in every))


# ---------------------------------------------------------------- reports

@bp.get("/reports")
def reports():
    on = sv.today()
    paid = sv.paid_by_charge()
    buckets = ["Not yet due", "1 to 7 days", "8 to 30 days", "31 to 60 days", "61 to 90 days", "Over 90 days"]
    aged = defaultdict(lambda: dict.fromkeys(buckets, sv.D0))
    for c in Charge.query.filter(Charge.tenancy_id.isnot(None)):
        due = sv.money(c.amount) - paid.get(c.id, sv.D0)
        if due <= 0:
            continue
        n = (on - c.date).days
        b = buckets[0] if n <= 0 else buckets[1] if n <= 7 else buckets[2] if n <= 30 else buckets[3] if n <= 60 else buckets[4] if n <= 90 else buckets[5]
        aged[c.tenancy_id][b] += due
    tmap = {t.id: t for t in Tenancy.query.all()}
    aged_rows = sorted(((tmap[tid], b, sum(b.values(), sv.D0)) for tid, b in aged.items()), key=lambda r: -r[2])
    roll = sorted(Tenancy.query.filter_by(status="current").all(), key=lambda t: (t.unit.site.name, t.unit.name))
    roll_rows = [(t, _monthly(t) if t.rent_amount else sv.D0) for t in roll]
    kind = request.args.get("format")
    if kind == "aged":
        return _csv("aged-receivables.csv", ["Site", "Unit", "Tenant"] + buckets + ["Total"], [[t.unit.site.name, t.unit.name, t.tenant_names] + [b[k] for k in buckets] + [tot] for t, b, tot in aged_rows])
    if kind == "roll":
        return _csv("rent-roll.csv", ["Site", "Unit", "Tenant", "Type", "Start", "Rent", "Every", "Period", "Monthly equivalent", "Next charge"],
                    [[t.unit.site.name, t.unit.name, t.tenant_names, t.tenancy_type, t.start_date, t.rent_amount, t.rent_every, t.rent_period, m, t.next_charge_date] for t, m in roll_rows])
    return render_template("reports.html", buckets=buckets, aged_rows=aged_rows, aged_total={k: sum((b[k] for _, b, _ in aged_rows), sv.D0) for k in buckets},
                           grand=sum((r[2] for r in aged_rows), sv.D0), roll_rows=roll_rows, roll_total=sum((m for _, m in roll_rows), sv.D0), on=on)


@bp.get("/documents")
def documents():
    q, kind = request.args.get("q", "").strip(), request.args.get("kind", "all")
    query = Document.query
    if q:
        like = f"%{q}%"
        query = query.filter(Document.name.ilike(like) | Document.folder.ilike(like))
    if kind == "signed":
        query = query.filter(Document.signed.is_(True))
    groups = defaultdict(lambda: defaultdict(list))
    shown = 0
    for d in query.order_by(Document.folder, Document.name).all():
        parts = [x.strip() for x in (d.folder or "").split("/") if x.strip()]
        if parts and parts[0].lower() == "all files":
            parts = parts[1:]
        groups[parts[0] if parts else "Not filed"][" / ".join(parts[1:]) or "General"].append(d)
        shown += 1
    tidy = [(top, sum(len(v) for v in subs.values()), sorted(subs.items())) for top, subs in sorted(groups.items())]
    return render_template("documents.html", groups=tidy, q=q, kind=kind, shown=shown, total=Document.query.count(), signed_total=Document.query.filter(Document.signed.is_(True)).count())


# ---------------------------------------------------------------- admin

@bp.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "import":
            f = request.files.get("file")
            if not f or not f.filename:
                flash("Choose the import file.", "bad")
            else:
                try:
                    payload = json.load(f.stream)
                    if isinstance(payload, dict) and payload.get("format") == bk.FORMAT:
                        counts = bk.restore_backup(payload)
                        db.session.commit()
                        flash("Backup restored: " + ", ".join(f"{v} {k} records" for k, v in sorted(counts.items())), "ok")
                    elif isinstance(payload, dict) and payload.get("format") == "gain-compliance-1":
                        r = sv.import_compliance(payload)
                        db.session.commit()
                        flash(f"Compliance updated: {r['added']} added, {r['updated']} updated, {r['skipped']} skipped.", "ok")
                    elif isinstance(payload, dict) and payload.get("format") == "gain-maintenance-1":
                        r = sv.import_jobs(payload)
                        db.session.commit()
                        flash(f"Repair jobs updated: {r['added']} added, {r['updated']} updated.", "ok")
                    elif isinstance(payload, dict) and payload.get("format") == "property-crm-import-1":
                        counts = sv.import_payload(payload)
                        db.session.commit()
                        flash("Import complete: " + ", ".join(f"{v} {k.lower()} records" for k, v in sorted(counts.items())), "ok")
                    else:
                        raise ValueError("This is neither a GAIN import file nor a GAIN backup file.")
                except (ValueError, KeyError, TypeError) as e:
                    db.session.rollback()
                    flash(f"Import failed and nothing was changed: {e}", "bad")
        elif action == "auto":
            sv.set_setting("auto_charge", "on" if request.form.get("auto_charge") else "off")
            sv.set_setting("email_signoff", request.form.get("email_signoff", "").strip()[:300] or "Lettings team")
            sv.audit("settings changed", f"automatic rent charges {sv.get_setting('auto_charge')}")
            db.session.commit()
            flash("Saved.", "ok")
        elif action == "backup":
            try:
                name, size = bk.run_backup()
                db.session.commit()
                flash(f"Backup saved to Dropbox as {name} ({size // 1024} KB).", "ok")
            except Exception as e:  # noqa: BLE001
                db.session.rollback()
                flash(f"Backup failed: {e}", "bad")
        elif action == "dropbox_disconnect":
            bk.disconnect()
            db.session.commit()
            flash("Dropbox disconnected. Backups will stop until it is connected again.", "ok")
        elif action == "aliases":
            for site in Site.query.all():
                site.aliases = request.form.get(f"alias_{site.id}", "").strip()[:200] or None
            sv.audit("site short names saved")
            db.session.commit()
            flash("Saved.", "ok")
        elif action == "raise":
            made = sv.raise_due_charges()
            db.session.commit()
            flash(f"{len(made)} rent charge(s) raised.", "ok")
        return redirect(url_for("main.settings"))
    counts = {"Units": Unit.query.count(), "Tenancies": Tenancy.query.count(), "Contacts": Contact.query.count(), "Charges": Charge.query.count(), "Payments": Payment.query.count(),
              "Compliance items": ComplianceItem.query.count(), "Repair jobs": Job.query.count(), "Documents indexed": Document.query.count()}
    return render_template("settings.html", counts=counts, auto=sv.get_setting("auto_charge", "on") == "on", last_run=sv.get_setting("last_charge_run"), signoff=sv.get_setting("email_signoff", "Lettings team"),
                           log=Audit.query.order_by(Audit.at.desc()).limit(100).all(), sites=Site.query.order_by(Site.name).all(), dropbox_ready=bk.dropbox_ready(), dropbox_connected=bk.dropbox_connected(),
                           last_backup=sv.get_setting("last_backup"), backup_error=sv.get_setting("backup_error"), callback=url_for("main.dropbox_callback", _external=True, _scheme="https"))


@bp.get("/settings/backup.json")
def backup_download():
    sv.audit("backup downloaded")
    db.session.commit()
    return Response(bk.backup_bytes(), mimetype="application/json", headers={"Content-Disposition": f'attachment; filename="GAIN-backup-{sv.today().isoformat()}.json"'})


@bp.get("/dropbox/connect")
def dropbox_connect():
    if not bk.dropbox_ready():
        flash("Add DROPBOX_APP_KEY and DROPBOX_APP_SECRET to the service first.", "bad")
        return redirect(url_for("main.settings"))
    session["dropbox_state"] = secrets.token_urlsafe(24)
    return redirect(bk.authorize_url(url_for("main.dropbox_callback", _external=True, _scheme="https"), session["dropbox_state"]))


@bp.get("/dropbox/callback")
def dropbox_callback():
    state = session.pop("dropbox_state", None)
    if not state or not secrets.compare_digest(state, request.args.get("state", "")) or not request.args.get("code"):
        flash("Dropbox connection was not completed.", "bad")
        return redirect(url_for("main.settings"))
    try:
        bk.finish_connect(request.args["code"], url_for("main.dropbox_callback", _external=True, _scheme="https"))
        db.session.commit()
        flash("Dropbox connected. A backup will be saved each day the system is used.", "ok")
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        flash(f"Dropbox connection failed: {e}", "bad")
    return redirect(url_for("main.settings"))
