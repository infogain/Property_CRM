"""Business logic: the rent ledger, raising charges, arrears, short lets and data import."""
import datetime as dt
import re
from collections import defaultdict
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from flask import g
from sqlalchemy import func

from .models import (Allocation, Audit, BankAccount, BankLine, Charge, ComplianceItem, Contact, Document, Job, Payment,
                     Setting, ShortLetIncome, Site, Tenancy, Unit, db)

D0 = Decimal("0.00")
UNIT_CATEGORIES = {"long_let": "Long let", "short_let": "Short let", "commercial": "Commercial", "not_let": "Not for letting"}
TENANCY_TYPES = {"ast": "Assured shorthold", "apt": "Assured periodic", "assured": "Assured", "non_assured": "Non-assured",
                 "licence": "Licence", "commercial_lease": "Commercial lease"}
JOB_PRIORITIES = {"emergency": "Emergency", "urgent": "Urgent", "routine": "Remedial repair"}
JOB_SKIP_SECTIONS = {"rules"}  # sections of the Asana project that hold notes, not jobs
UNIT_WORDS = r"(?:flat|apartment|apt|unit|suite)"
DETAIL_MAX = 6000  # the most of a job's detail that is held


def money(v):
    return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def today():
    return dt.date.today()


def now_text():
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M")


def parse_date(s):
    if not s:
        return None
    if isinstance(s, dt.date):
        return s
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y", "%d/%m/%y"):
        try:
            return dt.datetime.strptime(s[:10] if fmt == "%Y-%m-%d" else s, fmt).date()
        except ValueError:
            continue
    return None


def audit(action, detail=""):
    db.session.add(Audit(user_email=getattr(g, "user_email", None) or "system", action=action, detail=str(detail)[:2000]))


def get_setting(key, default=None):
    s = db.session.get(Setting, key)
    return s.value if s else default


def set_setting(key, value):
    s = db.session.get(Setting, key)
    if s:
        s.value = str(value)
    else:
        db.session.add(Setting(key=key, value=str(value)))


# ---------------------------------------------------------------- ledger

def paid_by_charge():
    rows = db.session.query(Allocation.charge_id, func.sum(Allocation.amount)).group_by(Allocation.charge_id).all()
    return {cid: money(a) for cid, a in rows}


def charge_status(due, date, on):
    if due <= 0:
        return "Paid"
    if date < on:
        return "Overdue"
    return "Due today" if date == on else "Not yet due"


def positions(on=None):
    """Outstanding and overdue amounts for every tenancy, in one pass."""
    on = on or today()
    paid = paid_by_charge()
    pos = defaultdict(lambda: {"out": D0, "overdue": D0, "oldest": None, "days": 0, "billed": D0, "last_date": None, "last_amount": None})
    for cid, tid, date, amount in db.session.query(Charge.id, Charge.tenancy_id, Charge.date, Charge.amount):
        p = pos[tid]
        amount = money(amount)
        due = amount - paid.get(cid, D0)
        p["billed"] += amount
        if due > 0:
            p["out"] += due
            if date < on:
                p["overdue"] += due
                if p["oldest"] is None or date < p["oldest"]:
                    p["oldest"] = date
    for p in pos.values():
        p["days"] = (on - p["oldest"]).days if p["oldest"] else 0
        p["credit"] = D0
    used = dict(db.session.query(Allocation.payment_id, func.sum(Allocation.amount)).group_by(Allocation.payment_id).all())
    for pid, tid, amount in db.session.query(Payment.id, Payment.tenancy_id, Payment.amount).filter(Payment.tenancy_id.isnot(None)):
        spare = money(amount) - money(used.get(pid) or 0)
        if spare > 0:  # money received that is not yet set against any charge
            pos[tid].setdefault("credit", D0)
            pos[tid]["credit"] += spare
    last = (db.session.query(Charge.tenancy_id, Payment.date, Allocation.amount)
            .join(Allocation, Allocation.charge_id == Charge.id).join(Payment, Payment.id == Allocation.payment_id))
    for tid, date, amount in last:
        p = pos[tid]
        if p["last_date"] is None or date > p["last_date"]:
            p["last_date"], p["last_amount"] = date, money(amount)
    return pos


def statement(tenancy):
    """Charges and payments for one tenancy in date order with a running balance."""
    paid = paid_by_charge()
    entries = []
    for c in tenancy.charges:
        entries.append({"date": c.date, "kind": "Charge", "ref": c.number or "", "detail": c.description or "", "charge": money(c.amount),
                        "paid": None, "due": money(c.amount) - paid.get(c.id, D0), "sort": 0, "cid": c.id})
    per_payment = defaultdict(lambda: D0)
    info = {}
    q = (db.session.query(Payment, Allocation.amount).join(Allocation, Allocation.payment_id == Payment.id)
         .join(Charge, Charge.id == Allocation.charge_id).filter(Charge.tenancy_id == tenancy.id))
    for pay, amt in q:
        per_payment[pay.id] += money(amt)
        info[pay.id] = pay
    for pay in Payment.query.filter_by(tenancy_id=tenancy.id):
        credit = money(pay.amount) - sum((money(a.amount) for a in pay.allocations), D0)
        if credit > 0:
            per_payment[pay.id] += credit
            info[pay.id] = pay
    for pid, amt in per_payment.items():
        pay = info[pid]
        entries.append({"date": pay.date, "kind": "Payment", "ref": pay.reference or "", "detail": pay.bank_account.name if pay.bank_account else (pay.method or ""),
                        "charge": None, "paid": amt, "due": None, "sort": 1, "pid": pid})
    entries.sort(key=lambda e: (e["date"], e["sort"]))
    bal = D0
    for e in entries:
        bal += (e["charge"] or D0) - (e["paid"] or D0)
        e["balance"] = bal
    return entries


def apply_credit(tenancy):
    """Set any money held on account against the tenancy's unpaid charges, oldest first. Returns the amount applied."""
    db.session.flush()
    paid, applied = paid_by_charge(), D0
    open_charges = [[c, money(c.amount) - paid.get(c.id, D0)] for c in Charge.query.filter_by(tenancy_id=tenancy.id).order_by(Charge.date, Charge.id)]
    open_charges = [x for x in open_charges if x[1] > 0]
    for pay in Payment.query.filter_by(tenancy_id=tenancy.id).order_by(Payment.date, Payment.id):
        spare = money(pay.amount) - sum((money(a.amount) for a in pay.allocations), D0)
        for x in open_charges:
            if spare <= 0:
                break
            if x[1] <= 0:
                continue
            part = min(x[1], spare)
            pay.allocations.append(Allocation(charge=x[0], amount=part))
            x[1] -= part
            spare -= part
            applied += part
    if applied > 0:
        audit("money on account applied", f"{applied} for tenancy {tenancy.id} ({tenancy.unit.name})")
    return applied


def record_payment(tenancy, amount, date, reference="", account=None, method="bank", first=None):
    """Record money received and set it against the oldest unpaid charges first, or against the charge named in `first` before any other."""
    amount = money(amount)
    if amount <= 0:
        raise ValueError("Payment amount must be more than zero")
    pay = Payment(tenancy_id=tenancy.id, contact_id=tenancy.tenants[0].id if tenancy.tenants else None, date=date, amount=amount,
                  reference=(reference or "")[:300], method=method, bank_account_id=account.id if account else None)
    db.session.add(pay)
    paid = paid_by_charge()
    left = amount
    for c in sorted(tenancy.charges, key=lambda c: (0 if first is not None and c.id == first.id else 1, c.date, c.id)):
        due = money(c.amount) - paid.get(c.id, D0)
        if due <= 0 or left <= 0:
            continue
        part = min(due, left)
        pay.allocations.append(Allocation(charge=c, amount=part))
        left -= part
    audit("payment recorded", f"{amount} on {date} for tenancy {tenancy.id} ({tenancy.unit.name}); unallocated {left}")
    return pay, left


def remove_charge(c):
    """Delete a charge made in error. Money that had been set against it goes back to the tenancy as money on account, and is then used on any other unpaid charge."""
    t = c.tenancy
    freed = sum((money(a.amount) for a in c.allocations), D0)
    what = f"{c.number or 'no number'} {c.description or ''} {money(c.amount)} due {c.date}, {t.unit.name if t else 'no tenancy'}"
    db.session.delete(c)
    db.session.flush()
    reused = apply_credit(t) if t else D0
    audit("charge deleted", f"{what}; {freed} of receipts released, {reused} set against other charges")
    return freed, reused


def reverse_payment(p):
    """Undo money recorded in error. Everything it paid off becomes unpaid again."""
    t = p.tenancy
    spent = sum((money(a.amount) for a in p.allocations), D0)
    what = f"{money(p.amount)} received {p.date}, ref {p.reference or '-'}, {t.unit.name if t else 'no tenancy'}"
    for line in BankLine.query.filter_by(payment_id=p.id):
        line.payment_id, line.status = None, "unmatched"
    db.session.delete(p)
    db.session.flush()
    audit("payment reversed", f"{what}; {spent} had been set against charges and is unpaid again")
    return spent


def next_charge_number():
    n = int(get_setting("next_charge_number", "1") or 1)
    set_setting("next_charge_number", n + 1)
    return f"{get_setting('charge_prefix', 'INV-')}{n:04d}"


def period_step(t):
    every = t.rent_every or 1
    return {"week": relativedelta(weeks=every), "year": relativedelta(years=every)}.get(t.rent_period, relativedelta(months=every))


def following_date(t, after):
    """The next date in the tenancy's rent cycle after `after`, counted from the anchor so month ends do not drift."""
    anchor = t.rent_anchor or t.next_charge_date or t.start_date
    step, k, nxt = period_step(t), 0, anchor
    while nxt <= after and k < 5000:
        k += 1
        nxt = anchor + step * k
    return nxt


def raise_due_charges(on=None):
    """Create the rent charge for every current tenancy whose next charge date has arrived. Safe to run repeatedly."""
    on = on or today()
    made, touched = [], {}
    q = Tenancy.query.filter(Tenancy.status == "current", Tenancy.auto_charge.is_(True), Tenancy.next_charge_date.isnot(None), Tenancy.next_charge_date <= on)
    for t in q:
        guard = 0
        while t.next_charge_date and t.next_charge_date <= on and guard < 120:
            guard += 1
            if not t.rent_amount or money(t.rent_amount) <= 0:
                break
            start = t.next_charge_date
            nxt = following_date(t, start)
            c = Charge(tenancy_id=t.id, contact_id=t.tenants[0].id if t.tenants else None, number=next_charge_number(), date=start, period_start=start,
                       period_end=nxt - dt.timedelta(days=1), kind="rent", description="Rent", amount=money(t.rent_amount))
            db.session.add(c)
            made.append(c)
            touched[t.id] = t
            t.next_charge_date = nxt
    if made:
        audit("rent charges raised", f"{len(made)} charge(s) up to {on}")
        for t in touched.values():  # money received early is used as soon as the charge exists
            apply_credit(t)
    set_setting("last_charge_run", on.isoformat())
    return made


# ---------------------------------------------------------------- arrears

def reminder_step(days):
    if days <= 7:
        return "Friendly first reminder"
    if days <= 14:
        return "Second reminder"
    if days <= 30:
        return "Third reminder: ask for a call and offer a payment plan"
    return "Refer to the landlord to decide the next step"


def first_name(name):
    m = re.match(r"^(Mr|Mrs|Ms|Miss|Dr|Mx)\.?\s+(.*)$", name or "", re.I)
    if m:
        return f"{m.group(1).rstrip('.')} {m.group(2).split()[-1]}"
    return (name or "tenant").split()[0]


def draft_email(t, overdue_charges, days, sender="Lettings team"):
    who = " and ".join(first_name(c.display_name) for c in t.tenants) or "tenant"
    lines = "\n".join(f"  £{due:,.2f} due on {c.date.strftime('%d %b %Y')} ({c.number or 'charge'})" for c, due in overdue_charges)
    total = sum((due for _, due in overdue_charges), D0)
    if days <= 7:
        opening = "I hope you are well. This is a gentle reminder that we have not yet received the rent shown below."
    elif days <= 14:
        opening = "I hope you are well. I am following up on my earlier reminder, as the rent shown below still appears to be outstanding."
    else:
        opening = "I hope you are well. I am writing again because the rent shown below remains outstanding and we would like to help get this resolved."
    if days <= 14:
        closing = ("If you have already paid, thank you, and please let us know the date so that we can trace it. "
                   "If something has made payment difficult this month, do get in touch and we will be glad to talk it through.")
    else:
        closing = ("If you have already paid, please let us know the date so that we can trace it. "
                   "If you are finding it hard to pay, please call or reply this week so that we can agree a plan that works for you.")
    return (f"Subject: Rent for {t.unit.name}\n\nDear {who},\n\n{opening}\n\n{lines}\n\nTotal outstanding: £{total:,.2f}\n\n{closing}\n\n"
            f"Kind regards,\n{sender}")


def arrears_pack(on=None):
    on = on or today()
    paid = paid_by_charge()
    pos = positions(on)
    pack = []
    for t in Tenancy.query.all():
        p = pos.get(t.id)
        if not p or p["overdue"] <= 0:
            continue
        od = [(c, money(c.amount) - paid.get(c.id, D0)) for c in sorted(t.charges, key=lambda c: c.date) if c.date < on and money(c.amount) - paid.get(c.id, D0) > 0]
        pack.append({"tenancy": t, "pos": p, "charges": od, "step": reminder_step(p["days"]), "draft": draft_email(t, od, p["days"], get_setting("email_signoff", "Lettings team"))})
    pack.sort(key=lambda r: -r["pos"]["days"])
    return pack


# ---------------------------------------------------------------- short lets

def short_let_groups(on=None):
    """Each site that has short-let units, with the income recorded against the group."""
    on = on or today()
    out = []
    for s in Site.query.order_by(Site.name):
        units = sorted((u for u in s.units if u.category == "short_let" and not u.archived), key=lambda u: [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", u.name)])
        income = ShortLetIncome.query.filter_by(site_id=s.id).order_by(ShortLetIncome.date.desc(), ShortLetIncome.id.desc()).all()
        if not units and not income:
            continue
        total = lambda since: sum((money(i.amount) for i in income if i.date >= since), D0)
        months = defaultdict(lambda: D0)
        for i in income:
            months[i.date.strftime("%Y-%m")] += money(i.amount)
        out.append({"site": s, "units": units, "income": income, "last30": total(on - dt.timedelta(days=30)), "year": total(dt.date(on.year, 1, 1)),
                    "all": sum((money(i.amount) for i in income), D0), "months": sorted(months.items(), reverse=True)[:12]})
    return out


def record_short_let_income(site, amount, date, source="", reference="", account=None):
    amount = money(amount)
    if amount <= 0:
        raise ValueError("Income amount must be more than zero")
    inc = ShortLetIncome(site_id=site.id, date=date, amount=amount, source=(source or "")[:100] or None, reference=(reference or "")[:300] or None,
                         bank_account_id=account.id if account else None)
    db.session.add(inc)
    audit("short-let income recorded", f"{amount} on {date} for {site.name}")
    return inc


# ---------------------------------------------------------------- import

def clean_link(v):
    """A document link is kept only if it is an ordinary https address."""
    v = (v or "").strip()
    return v[:900] if v.lower().startswith("https://") else None


def import_compliance(p):
    """Add or update certificates and policies from a 'gain-compliance-1' file. Items are matched on their key, so a file can be loaded again safely."""
    if p.get("format") != "gain-compliance-1":
        raise ValueError("This is not a compliance update file.")
    added = updated = skipped = 0
    for c in p.get("items", []):
        item = ComplianceItem.query.filter_by(lv_key=c["key"]).first()
        unit = Unit.query.filter_by(lv_id=c["unit"]).first() if c.get("unit") else None
        site = unit.site if unit else (Site.query.filter_by(name=c["site"]).first() if c.get("site") else None)
        if not item:
            if c.get("only_existing") or not c.get("category") or not (unit or site):
                skipped += 1
                continue
            item = ComplianceItem(lv_key=c["key"], kind=c.get("kind", "certificate"), category=c["category"], unit_id=unit.id if unit else None, site_id=site.id)
            db.session.add(item)
            added += 1
        else:
            updated += 1
        for field in ("category", "supplier", "reference"):
            if c.get(field):
                setattr(item, field, c[field][:200] if field != "category" else c[field][:100])
        if c.get("expiry"):
            new = parse_date(c["expiry"])
            if not item.expiry_date or not c.get("later_only") or new > item.expiry_date:  # never swap a later date for an earlier one
                item.expiry_date = new
        if c.get("link"):
            item.link = clean_link(c["link"])
        if c.get("archived") is False:
            item.archived = False
    for s in p.get("sites", []):
        site = Site.query.filter_by(name=s.get("name")).first()
        if site and "no_gas" in s:
            site.no_gas = bool(s["no_gas"])
    for key in p.get("archive", []):  # items replaced by a better record
        old = ComplianceItem.query.filter_by(lv_key=key).first()
        if old:
            old.archived = True
    audit("compliance updated from file", f"{added} added, {updated} updated, {skipped} skipped")
    return {"added": added, "updated": updated, "skipped": skipped}


# ---------------------------------------------------------------- voids

def monthly_rent(t):
    amt, every = money(t.rent_amount), Decimal(t.rent_every or 1)
    factor = {"week": Decimal(52) / Decimal(12), "year": Decimal(1) / Decimal(12)}.get(t.rent_period, Decimal(1))
    return (amt * factor / every).quantize(Decimal("0.01"))


def voids(on=None):
    """Empty units and tenants who have said they are leaving. Short lets and units not for letting are never voids."""
    on = on or today()
    vacant = []
    for u in Unit.query.filter_by(archived=False).all():
        if (u.category or "long_let") not in ("long_let", "commercial") or u.current_tenancy:
            continue
        ended = [t for t in u.tenancies if t.status == "ended" and t.end_date]
        last = max(ended, key=lambda t: t.end_date) if ended else None
        days = max((on - last.end_date).days, 0) if last else None
        rent = monthly_rent(last) if last and last.rent_amount else None
        lost = (rent * Decimal(12) / Decimal(365) * days).quantize(Decimal("0.01")) if rent is not None and days is not None else None
        vacant.append({"unit": u, "last": last, "since": last.end_date if last else None, "days": days, "rent": rent, "lost": lost})
    vacant.sort(key=lambda v: (-(v["days"] if v["days"] is not None else 10 ** 6), v["unit"].site.name, v["unit"].name))
    leaving = sorted([t for t in Tenancy.query.filter_by(status="current").all() if t.leaving_on or t.leaving_note], key=lambda t: (t.leaving_on or dt.date.max, t.unit.name))
    return {"vacant": vacant, "leaving": leaving, "rent": sum((v["rent"] or D0 for v in vacant), D0), "lost": sum((v["lost"] or D0 for v in vacant), D0),
            "longest": max((v["days"] or 0 for v in vacant), default=0), "at_risk": sum((monthly_rent(t) for t in leaving if t.rent_amount), D0)}


# ---------------------------------------------------------------- repairs and maintenance

def match_place(text):
    """Work out which site and unit a job title is about, from the sites' short names and a flat or room number. Returns (site, unit); either may be None."""
    low = " " + re.sub(r"\s+", " ", (text or "").lower()) + " "
    best, tie = None, False
    for site in Site.query.all():
        names = [site.name.split(",")[0]] + (site.aliases or "").split(",")
        hit = max((len(n.strip()) for n in names if n.strip() and re.search(rf"(?<![a-z0-9]){re.escape(n.strip().lower())}(?![a-z0-9])", low)), default=0)
        if hit and (not best or hit > best[0]):
            best, tie = (hit, site), False
        elif hit and best and hit == best[0]:
            tie = True
    site = best[1] if best and not tie else None
    number = re.search(rf"\b{UNIT_WORDS}\s*(\d+[a-z]?)\b", low)
    if site and not number:  # a site with a single unit needs no flat number
        units = [u for u in site.units if not u.archived]
        return site, (units[0] if len(units) == 1 else None)
    if not site:
        return None, None
    units = [u for u in site.units if not u.archived and re.match(rf"\s*(?:{UNIT_WORDS}\s*)?{number.group(1)}\b", u.name.lower())]  # a unit may be named "Flat 10B ..." or just "10B ..."
    return site, (units[0] if len(units) == 1 else None)


def import_jobs(p, source="file"):
    """Add or update repair jobs from a 'gain-maintenance-1' file or from Asana. Jobs are matched on their key, so loading again is safe.

    The file or Asana supplies title, detail, priority, dates, status and who it is with. Where, contractor, cost and notes belong to this app and are never overwritten."""
    if p.get("format") != "gain-maintenance-1":
        raise ValueError("This is not a maintenance file.")
    for s in p.get("sites", []):
        site = Site.query.filter_by(name=s.get("name")).first()
        if site and "aliases" in s:
            site.aliases = (s["aliases"] or "")[:200] or None
    db.session.flush()
    added = updated = 0
    for j in p.get("jobs", []):
        key, title = str(j.get("key") or "").strip()[:60], (j.get("title") or "").strip()[:300]
        if not key or not title:
            continue
        job = Job.query.filter_by(source_key=key).first()
        if not job:
            job = Job(source_key=key)
            db.session.add(job)
            added += 1
        else:
            updated += 1
        job.title, job.detail = title, (j.get("detail") or "")[:DETAIL_MAX] or None
        job.priority = j["priority"] if j.get("priority") in JOB_PRIORITIES else (job.priority or "routine")  # no priority given: keep the one held
        job.status = "done" if j.get("status") == "done" else "open"
        job.reported, job.due = parse_date(j.get("reported")), parse_date(j.get("due"))
        job.completed = (job.completed or parse_date(j.get("completed"))) if job.status == "done" else None  # a completion date entered here is kept
        job.assignee, job.link = (j.get("assignee") or "")[:100] or job.assignee, clean_link(j.get("link")) or job.link
        if not job.site_id and not job.unit_id:  # only place a job that nobody has placed by hand
            unit = Unit.query.filter_by(lv_id=j["unit"]).first() if j.get("unit") else None
            site = unit.site if unit else (Site.query.filter_by(name=j["site"]).first() if j.get("site") else None)
            if not site:
                site, unit = match_place(title)
            job.site_id, job.unit_id = site.id if site else None, unit.id if unit else None
    audit("repair jobs updated from " + source, f"{added} added, {updated} updated")
    return {"added": added, "updated": updated}


def job_counts(jobs, on=None):
    on = on or today()
    live = [j for j in jobs if j.status != "done"]
    return {"open": len(live), "overdue": sum(1 for j in live if j.due and j.due < on), "urgent": sum(1 for j in live if j.priority in ("emergency", "urgent")),
            "done": len(jobs) - len(live), "all": len(jobs), "unplaced": sum(1 for j in live if not j.site_id)}


def import_payload(p):
    """Load an import file (see tools/lv_to_import.py). Records are matched on their source id, so re-importing updates rather than duplicates."""
    counts = defaultdict(int)
    sites = {s.name: s for s in Site.query}

    def site(name):
        name = name or "Unassigned"
        if name not in sites:
            sites[name] = Site(name=name)
            db.session.add(sites[name])
            db.session.flush()
        return sites[name]

    def upsert(model, key, value, **fields):
        obj = model.query.filter(getattr(model, key) == value).first() if value is not None else None
        if obj is None:
            obj = model(**{key: value})
            db.session.add(obj)
        for k, v in fields.items():
            setattr(obj, k, v)
        counts[model.__name__] += 1
        return obj

    units, contacts, tenancies, charges, payments, accounts = {}, {}, {}, {}, {}, {}
    for u in p.get("units", []):
        units[u["id"]] = upsert(Unit, "lv_id", u["id"], site_id=site(u.get("site")).id, name=u["name"], address=u.get("address"), postcode=u.get("postcode"),
                                lettable=u.get("lettable", True), category=u.get("category") or ("long_let" if u.get("lettable", True) else "not_let"),
                                archived=u.get("archived", False))
    for c in p.get("contacts", []):
        contacts[c["id"]] = upsert(Contact, "lv_id", c["id"], display_name=c["name"] or "(no name)", company=c.get("company"), email=c.get("email"), phone=c.get("phone"),
                                   address=c.get("address"), tags=c.get("tags"), notes=c.get("notes"), archived=c.get("archived", False))
    db.session.flush()
    for t in p.get("tenancies", []):
        if t["unit"] not in units:
            continue
        obj = upsert(Tenancy, "lv_id", t["id"], unit_id=units[t["unit"]].id, tenancy_type=t.get("type"), status=t.get("status", "current"), start_date=parse_date(t.get("start")),
                     fixed_term_end=parse_date(t.get("fixed_end")), end_date=parse_date(t.get("end")), rent_amount=money(t["rent"]) if t.get("rent") else None,
                     rent_every=t.get("every") or 1, rent_period=t.get("period") or "month", rent_anchor=parse_date(t.get("next_charge")), next_charge_date=parse_date(t.get("next_charge")),
                     auto_charge=bool(t.get("next_charge")), deposit_protected=bool(t.get("deposit_protected")), right_to_rent_checked=bool(t.get("right_to_rent")),
                     agreement_signed=bool(t.get("agreement_signed")))
        obj.tenants = [contacts[c] for c in t.get("tenants", []) if c in contacts]
        tenancies[t["id"]] = obj
    for a in p.get("bank_accounts", []):
        accounts[a["id"]] = upsert(BankAccount, "lv_id", a["id"], name=a["name"], bank=a.get("bank"), last4=(a.get("last4") or "")[-4:] or None,
                                   statement_balance=money(a["statement_balance"]) if a.get("statement_balance") is not None else None, statement_date=parse_date(a.get("statement_date")))
    db.session.flush()
    for c in p.get("charges", []):
        t = tenancies.get(c.get("tenancy"))
        charges[c["id"]] = upsert(Charge, "lv_id", c["id"], tenancy_id=t.id if t else None, contact_id=contacts[c["contact"]].id if c.get("contact") in contacts else None,
                                  number=c.get("number"), date=parse_date(c["date"]), period_start=parse_date(c.get("from")), period_end=parse_date(c.get("to")),
                                  kind=c.get("kind", "rent"), description=c.get("description"), amount=money(c["amount"]))
    for x in p.get("payments", []):
        t = tenancies.get(x.get("tenancy"))
        acc = accounts.get(x.get("account"))
        payments[x["id"]] = upsert(Payment, "lv_id", x["id"], tenancy_id=t.id if t else None, contact_id=contacts[x["contact"]].id if x.get("contact") in contacts else None,
                                   bank_account_id=acc.id if acc else None, date=parse_date(x["date"]), amount=money(x["amount"]), reference=x.get("reference"), method=x.get("method") or "bank")
    db.session.flush()
    for pay in payments.values():
        pay.allocations.clear()
    db.session.flush()
    for a in p.get("allocations", []):
        if a["payment"] in payments and a["charge"] in charges:
            db.session.add(Allocation(payment_id=payments[a["payment"]].id, charge_id=charges[a["charge"]].id, amount=money(a["amount"])))
            counts["Allocation"] += 1
    for b in p.get("bank_lines", []):
        if b["account"] in accounts and not BankLine.query.filter_by(fingerprint=f"lv-{b['id']}").first():
            db.session.add(BankLine(account_id=accounts[b["account"]].id, date=parse_date(b["date"]), amount=money(b["amount"]), description=(b.get("description") or "")[:400],
                                    fingerprint=f"lv-{b['id']}"))
            counts["BankLine"] += 1
    for c in p.get("compliance", []):
        upsert(ComplianceItem, "lv_key", c["key"], kind=c.get("kind", "certificate"), category=c["category"], site_id=site(c.get("site")).id if c.get("site") else None,
               unit_id=units[c["unit"]].id if c.get("unit") in units else None, expiry_date=parse_date(c.get("expiry")), supplier=c.get("supplier"), reference=c.get("reference"),
               archived=c.get("archived", False))
    for d in p.get("documents", []):
        upsert(Document, "lv_id", d["id"], name=d["name"], folder=d.get("folder"), location=d.get("location"), size_kb=d.get("size_kb"), created=parse_date(d.get("created")),
               signed=bool(d.get("signed")))
    s = p.get("settings", {})
    if s.get("next_charge_number"):
        current = int(get_setting("next_charge_number", "0") or 0)
        set_setting("next_charge_number", max(current, int(s["next_charge_number"])))
    if s.get("charge_prefix"):
        set_setting("charge_prefix", s["charge_prefix"])
    db.session.flush()
    for s in Site.query.all():  # a site left with nothing in it after units moved is removed
        if not s.units and not ComplianceItem.query.filter_by(site_id=s.id).first() and not ShortLetIncome.query.filter_by(site_id=s.id).first():
            db.session.delete(s)
    audit("data imported", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    return dict(counts)
