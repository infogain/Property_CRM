"""Convert a Landlord Vision export into a GAIN import file.

    python tools/lv_to_import.py LV-export-data.json crm-import.json [--site "High Street"] [--sites sites.json] [--drop-tenancy 53]

The output contains tenants' personal data. Keep it out of the repository (the .gitignore blocks *.json) and
load it through Settings > Import data in the running app. --site keeps only units whose address contains the text.
--drop-tenancy leaves out a tenancy (by its Landlord Vision id) that should not be carried across; repeat it for several.
"""
import argparse
import json
import re
from collections import defaultdict

SITES = []  # filled from --sites: a JSON list of [text found in the address, site name] pairs kept outside the repository


def site_of(addr):
    for key, label in SITES:
        if key.lower() in (addr or "").lower():
            return label
    # Fallback: drop a leading "Flat 3," or "Apartment 12," so units in one building share a site.
    return re.sub(r"^(Flat|Apartment|Apt|Room|Unit|Office|Suite|Shop|Block)\s*\w*\s*,?\s*", "", addr or "", flags=re.I).strip() or "Unassigned"


def convert(d, only=None, drop=()):
    D = d["data"]["1"]; L = D["lists"]; S = D["sub"]
    keep = lambda a: only is None or only.lower() in (a or "").lower()
    units = [u for u in L["units"] if keep(u["full_address"] or u["name"])]
    uid = {u["id"] for u in units}
    out = {"format": "property-crm-import-1", "source": d["meta"]["source"], "exported_at": d["meta"]["exported_at"]}
    out["units"] = [{"id": u["id"], "site": site_of(u["full_address"] or u["name"]), "name": u["name"], "address": u["full_address"], "postcode": (u.get("property") or {}).get("postcode"),
                     "lettable": not u["name"].lower().startswith("block"), "archived": bool((u.get("property") or {}).get("archived"))} for u in units]
    sched = defaultdict(list)
    for r in L["repeating-invoices?type=income"]:
        if r["status"] == "active":
            sched[r["tenancy_id"]].append(r)
    tenancies, tids, cids = [], set(), set()
    for t in L["tenancies"]:
        us = [z["id"] for x in t["tenants"] for z in x.get("units") or []]
        unit = next((z for z in us if z in uid), None)
        if unit is None or t["id"] in drop:
            continue
        sc = sched.get(t["id"], []) if not t["archived"] else []
        rents = [x["rent"] for x in t["tenants"] if x.get("rent")]
        rent = sum(r["total_amount"] or 0 for r in sc) or sum(r.get("amount") or 0 for r in rents)
        first = sc[0] if sc else (rents[0] if rents else {})
        ci = (S["tenancy"].get(str(t["id"])) or {}).get("check-in-list") or {}
        tenancies.append({"id": t["id"], "unit": unit, "type": t["type"], "status": "ended" if t["archived"] else "current", "start": t["start_date"], "fixed_end": t["fixed_term_end_date"],
                          "end": t["expiry_date"] if t["archived"] else None, "rent": rent or None, "every": first.get("period_value") or 1, "period": first.get("period_type") or "month",
                          "next_charge": min((r["next_date"] for r in sc if r["next_date"]), default=None), "tenants": [x["contact"]["id"] for x in t["tenants"]],
                          "deposit_protected": ci.get("deposit_protected"), "right_to_rent": ci.get("right_to_rent"), "agreement_signed": ci.get("tenancy_agreement_signed")})
        tids.add(t["id"]); cids.update(x["contact"]["id"] for x in t["tenants"])
    out["tenancies"] = tenancies
    charges, chids = [], set()
    for i in L["invoices?type=income"]:
        ln = (i["lines"] or [{}])[0]
        if i.get("tenancy_id") in tids or (only is None and not i.get("tenancy_id")):
            item = ((ln.get("account_item") or {}).get("name") or "").lower()
            charges.append({"id": i["id"], "tenancy": i.get("tenancy_id"), "contact": (i.get("contact") or {}).get("id"), "number": i["invoice_number"], "date": i["due_date"] or i["date"],
                            "from": i["period_start_date"], "to": i["period_end_date"], "kind": "deposit" if "deposit" in item else "rent", "description": ln.get("description") or "Rent",
                            "amount": i["total_amount"]})
            chids.add(i["id"]); cids.add((i.get("contact") or {}).get("id"))
    out["charges"] = charges
    ch_ten = {c["id"]: c["tenancy"] for c in charges}
    payments, allocations, accs = [], [], set()
    current_by_contact = {c: t["id"] for t in tenancies if t["status"] == "current" for c in t["tenants"]}
    for p in L["payments?type=income"]:
        al = [a for a in (S["allocations"].get(str(p["id"])) or []) if isinstance(a, dict) and a["invoice"]["id"] in chids]
        contact = (p.get("contact") or {}).get("id")
        if not al and not (only is None or contact in current_by_contact):
            continue
        tens = [ch_ten[a["invoice"]["id"]] for a in al if ch_ten.get(a["invoice"]["id"])]
        payments.append({"id": p["id"], "tenancy": tens[0] if tens else current_by_contact.get(contact), "contact": contact, "account": p["account"]["id"], "date": p["date"],
                         "amount": p["amount"] if only is None else (sum(a["amount"] for a in al) or p["amount"]), "reference": p["reference"], "method": p["method"]})
        allocations += [{"payment": p["id"], "charge": a["invoice"]["id"], "amount": a["amount"]} for a in al]
        accs.add(p["account"]["id"]); cids.add(contact)
    out["payments"], out["allocations"] = payments, allocations
    if only is None:
        cids = {c["id"] for c in L["contacts"]}
    out["contacts"] = [{"id": c["id"], "name": c["display_name"], "company": c["company"], "email": c["email"], "phone": c["phone"],
                        "address": ", ".join(x for x in (c["address"], c["city"], c["postcode"]) if x) or None, "tags": ", ".join(t["name"] for t in c["tags"]), "notes": c["notes"],
                        "archived": c["archived"]} for c in L["contacts"] if c["id"] in cids]
    names = {a["id"]: a["name"] for a in L["accounts"]}
    out["bank_accounts"] = []
    for aid in sorted(accs | ({int(k) for k in S["account"]} if only is None else set())):
        a = S["account"].get(str(aid)) or {}
        ba = a.get("bank_account") or {}
        out["bank_accounts"].append({"id": aid, "name": a.get("name") or names.get(aid) or f"Account {aid}", "bank": ba.get("bank"), "last4": str(ba.get("account_number") or "")[-4:],
                                     "statement_balance": a.get("statement_balance"), "statement_date": d["meta"]["exported_at"][:10] if a else None})
    have = {a["id"] for a in out["bank_accounts"]}
    out["bank_lines"] = [{"id": x["bank_statement_transaction"]["id"], "account": int(aid), "date": x["bank_statement_transaction"]["date"],
                          "amount": (x["bank_statement_transaction"]["received_amount"] or 0) - (x["bank_statement_transaction"]["spent_amount"] or 0),
                          "description": " ".join(v for v in (x["bank_statement_transaction"]["payee"], x["bank_statement_transaction"]["reference"]) if v)}
                         for aid, lst in S["pending"].items() if int(aid) in have for x in lst]
    comp = []
    for kind, key in (("certificate", "safety-certificates"), ("insurance", "insurances")):
        for c in L[key]:
            us = [z for z in c.get("units") or [] if z["id"] in uid]
            for z in us:
                block = z["name"].lower().startswith("block")
                comp.append({"key": f"{kind}-{c['id']}-{z['id']}", "kind": kind, "category": c["category"]["name"], "site": site_of(z.get("full_address") or z["name"]),
                             "unit": None if block else z["id"], "expiry": c["expiry_date"], "supplier": (c.get("contact") or {}).get("display_name"), "reference": c.get("reference"),
                             "archived": c["archived"]})
    out["compliance"] = comp
    loc = {m["id"]: m["zip_path"] for m in d.get("document_manifest", [])}
    signed = {e["signed_document_id"] for e in L["envelopes"] if e.get("signed_document_id")}
    site_folder = re.compile(re.escape(only), re.I) if only else None
    out["documents"] = [{"id": x["id"], "name": x["name"], "folder": " / ".join(p["name"] for p in x["path"]), "location": loc.get(x["id"]), "size_kb": round(x["size"] / 1024),
                         "created": x["date_created"][:10], "signed": x["id"] in signed} for x in L["documents"]
                        if only is None or any(u["id"] in uid for u in x.get("units") or []) or any(t["id"] in tids for t in x.get("tenancies") or [])
                        or (site_folder and any(site_folder.search(z.get("full_address") or "") for z in x.get("units") or []))]
    inv = D.get("settings", {}).get("invoice-settings") or {}
    out["settings"] = {"next_charge_number": int(inv.get("invoice_next_number") or 1), "charge_prefix": inv.get("invoice_prefix") or "INV-"}
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("source"); ap.add_argument("dest"); ap.add_argument("--site"); ap.add_argument("--sites"); ap.add_argument("--drop-tenancy", type=int, action="append", default=[])
    a = ap.parse_args()
    if a.sites:
        SITES.extend(tuple(x) for x in json.load(open(a.sites, encoding="utf-8")))
    result = convert(json.load(open(a.source, encoding="utf-8")), a.site, set(a.drop_tenancy))
    json.dump(result, open(a.dest, "w", encoding="utf-8"))
    print({k: len(v) for k, v in result.items() if isinstance(v, list)})
