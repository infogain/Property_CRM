"""Business logic: the rent ledger, raising charges, bank matching, arrears and data import."""
import csv
import datetime as dt
import hashlib
import io
import re
from collections import defaultdict
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from flask import g
from sqlalchemy import func

from .models import (Allocation, Audit, BankAccount, BankLine, Charge, ComplianceItem, Contact, Document, Payment,
                     Setting, ShortLetIncome, Site, Tenancy, Unit, db)

D0 = Decimal("0.00")
UNIT_CATEGORIES = {"long_let": "Long let", "short_let": "Short let", "commercial": "Commercial", "not_let": "Not for letting"}
TENANCY_TYPES = {"ast": "Assured shorthold", "apt": "Assured periodic", "assured": "Assured", "non_assured": "Non-assured",
                 "licence": "Licence", "commercial_lease": "Commercial lease"}


def money(v):
    return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def today():
    return dt.date.today()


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
                        "paid": None, "due": money(c.amount) - paid.get(c.id, D0), "sort": 0})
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
                        "charge": None, "paid": amt, "due": None, "sort": 1})
    entries.sort(key=lambda e: (e["date"], e["sort"]))
    bal = D0
    for e in entries:
        bal += (e["charge"] or D0) - (e["paid"] or D0)
        e["balance"] = bal
    return entries


def record_payment(tenancy, amount, date, reference="", account=None, method="bank"):
    """Record money received and set it against the oldest unpaid charges first."""
    amount = money(amount)
    if amount <= 0:
        raise ValueError("Payment amount must be more than zero")
    pay = Payment(tenancy_id=tenancy.id, contact_id=tenancy.tenants[0].id if tenancy.tenants else None, date=date, amount=amount,
                  reference=(reference or "")[:300], method=method, bank_account_id=account.id if account else None)
    db.session.add(pay)
    paid = paid_by_charge()
    left = amount
    for c in sorted(tenancy.charges, key=lambda c: (c.date, c.id)):
        due = money(c.amount) - paid.get(c.id, D0)
        if due <= 0 or left <= 0:
            continue
        part = min(due, left)
        pay.allocations.append(Allocation(charge=c, amount=part))
        left -= part
    audit("payment recorded", f"{amount} on {date} for tenancy {tenancy.id} ({tenancy.unit.name}); unallocated {left}")
    return pay, left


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
    made = []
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
            t.next_charge_date = nxt
    if made:
        audit("rent charges raised", f"{len(made)} charge(s) up to {on}")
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


# ---------------------------------------------------------------- bank

def _pick(header, *names):
    for n in names:
        for h in header:
            if h and h.strip().lower() == n:
                return h
    return None


def import_bank_csv(account, text):
    """Read a bank statement CSV. Works with Lloyds exports and most others that have date, description and amount columns."""
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        raise ValueError("The file has no rows")
    header = list(rows[0].keys())
    c_date = _pick(header, "transaction date", "date", "posting date")
    c_desc = _pick(header, "transaction description", "description", "details", "narrative", "reference", "memo")
    c_in = _pick(header, "credit amount", "credit", "paid in", "money in")
    c_out = _pick(header, "debit amount", "debit", "paid out", "money out")
    c_amt = _pick(header, "amount", "value")
    c_bal = _pick(header, "balance", "running balance")
    if not c_date or not (c_amt or c_in or c_out):
        raise ValueError("Could not find date and amount columns. Expected headings such as Transaction Date, Transaction Description, Credit Amount, Debit Amount.")
    num = lambda s: money(re.sub(r"[£,\s]", "", s or "") or 0)
    added = skipped = 0
    seen = defaultdict(int)
    latest = None
    for r in rows:
        date = parse_date(r.get(c_date))
        if not date:
            continue
        amount = num(r.get(c_amt)) if c_amt else num(r.get(c_in)) - num(r.get(c_out))
        if amount == 0:
            continue
        desc = (r.get(c_desc) or "").strip() if c_desc else ""
        base = f"{account.id}|{date}|{amount}|{desc}|{(r.get(c_bal) or '').strip() if c_bal else ''}"
        seen[base] += 1
        fp = hashlib.sha256(f"{base}|{seen[base]}".encode()).hexdigest()
        if BankLine.query.filter_by(fingerprint=fp).first():
            skipped += 1
            continue
        db.session.add(BankLine(account_id=account.id, date=date, amount=amount, description=desc[:400], fingerprint=fp))
        added += 1
        if c_bal and (r.get(c_bal) or "").strip() and (latest is None or date >= latest[0]):
            latest = (date, num(r.get(c_bal)))
    if latest and (account.statement_date is None or latest[0] >= account.statement_date):
        account.statement_date, account.statement_balance = latest
    audit("bank statement imported", f"{account.name}: {added} new line(s), {skipped} already held")
    return added, skipped


def suggest_matches(line, tenancies, pos):
    """Rank current tenancies as likely sources of a bank receipt. A person always confirms."""
    text = re.sub(r"[^A-Z0-9 ]", " ", (line.description or "").upper())
    words = set(text.split())
    amount = money(line.amount)
    out = []
    for t in tenancies:
        score, why = 0, []
        for c in t.tenants:
            parts = [w for w in re.sub(r"[^A-Z ]", " ", c.display_name.upper()).split() if len(w) >= 3 and w not in {"MRS", "MISS", "AND", "THE"}]
            if parts and parts[-1] in words:
                score += 5
                why.append("surname in the bank description")
                break
        if t.rent_amount and money(t.rent_amount) == amount:
            score += 3
            why.append("amount equals the rent")
        p = pos.get(t.id)
        if p and p["out"] > 0 and p["out"] == amount:
            score += 3
            why.append("amount equals the balance due")
        if score >= 3:
            out.append({"tenancy": t, "score": score, "why": ", ".join(dict.fromkeys(why))})
    out.sort(key=lambda m: -m["score"])
    return out[:3]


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
