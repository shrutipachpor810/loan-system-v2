"""Report builder.

Turns the merged extraction result (pipeline.process -> result, docs) into a
"Home Loan Applicant Document Analysis Report" as a web page (HTML) and a PDF.

* Every table and number is built in Python from the extracted data (nothing is invented).
* The narrative (summary, positives, concerns, recommendations) is written by Gemini from a
  compact FACTS block. If that call fails, a rule-based narrative is used, so a report is
  always produced.
* The layout adapts to the input: sections and rows with no data are left out.
"""
import datetime as dt
import difflib
import html as _html
import io
import json
import os
import re
import time
from collections import Counter, defaultdict

from pydantic import BaseModel

import pipeline as P

RUPEE = "\u20b9"
NA = "NA"

# ------------------------------------------------------------------ field groupings
PL_FIELDS = ["Business Turnover", "Gross Profit", "EBITDA / Operating Profit", "Depreciation",
             "Interest Expense", "Partner / Director Remuneration", "Interest on Partners' Capital",
             "Profit Before Tax", "Profit After Tax", "GST Turnover"]
TAX_FIELDS = ["ITR Form Type", "ITR Filing Date", "ITR Acknowledgement Number", "Tax Regime",
              "Income from Salary", "Business Income (PGBP)", "Income from Other Sources",
              "Capital Gains Income", "Exempt Income / Share of Profit from Firm or LLP",
              "Gross Total Income", "Brought-forward Loss / Depreciation Set-off",
              "Total Taxable Income", "Total Tax Liability", "Tax Audit Opinion",
              "Auditor / CA Name & Firm Reg. No."]
BS_FIELDS = ["Net Worth", "Partners' / Owners' Capital", "Reserves & Surplus", "Secured Borrowings",
             "Unsecured Borrowings", "Total Borrowings", "Business Debt", "Sundry Creditors",
             "Current Liabilities", "Other Liabilities & Provisions", "Fixed Assets",
             "Investments (Assets)", "Inventory / Stock", "Sundry Debtors", "Cash & Bank Balance",
             "Loans & Advances (Assets)", "Current Assets", "Total Assets"]
TEXT_FIELDS = {"ITR Form Type", "ITR Filing Date", "ITR Acknowledgement Number", "Tax Regime",
               "Tax Audit Opinion", "Auditor / CA Name & Firm Reg. No.", "Financial Year"}
BANK_ROWS = ["Bank Name", "Branch Name", "Account Type", "Statement Period From", "Statement Period To",
             "Opening Balance", "Closing Balance", "Total Credit Amount", "Total Debit Amount",
             "Average Monthly Credit Amount", "Minimum Balance", "Average Monthly Balance",
             "Salary Credit Amount (Monthly)", "Cash Deposit Amount", "Cheque / EMI Bounce Count",
             "Overdraft / CC Limit"]
BANK_COUNT_FIELDS = {"Cheque / EMI Bounce Count"}
LOAN_COLS = ["Lender / Bank / Financier", "Loan Type", "Original Loan Amount", "Outstanding Principal",
             "EMI", "Interest Rate", "Remaining Tenure", "Overdue Amount",
             "Restructured / Settled / Written-off Flag"]
OBS_PRIORITY = ["PAN Number", "Business Registration Number", "Business Start Date", "Date of Birth",
                "ITR Form Type", "ITR Filing Date", "ITR Acknowledgement Number", "Total Taxable Income",
                "Business Turnover", "Profit Before Tax", "Net Worth", "Tax Audit Opinion",
                "Net Monthly Salary", "Statement Period From", "Statement Period To",
                "Closing Balance", "Employer / Business Name"]

STALE_FY_MONTHS = 36        # latest financial year ended more than this many months ago
STALE_BANK_MONTHS = 12      # latest bank statement ended more than this many months ago
# First two PIN digits that map to ONE state (ambiguous ranges are left out on purpose)
_PIN_STATE = {"11": "Delhi", "12": "Haryana", "13": "Haryana", "30": "Rajasthan", "31": "Rajasthan",
              "32": "Rajasthan", "33": "Rajasthan", "34": "Rajasthan", "36": "Gujarat", "37": "Gujarat",
              "38": "Gujarat", "39": "Gujarat", "40": "Maharashtra", "41": "Maharashtra",
              "42": "Maharashtra", "43": "Maharashtra", "44": "Maharashtra", "56": "Karnataka",
              "57": "Karnataka", "58": "Karnataka", "59": "Karnataka", "60": "Tamil Nadu",
              "61": "Tamil Nadu", "62": "Tamil Nadu", "63": "Tamil Nadu", "64": "Tamil Nadu",
              "67": "Kerala", "68": "Kerala", "69": "Kerala", "70": "West Bengal", "71": "West Bengal",
              "72": "West Bengal", "73": "West Bengal", "74": "West Bengal"}
ASSET_PARTS = ["Fixed Assets", "Investments (Assets)", "Inventory / Stock", "Sundry Debtors",
               "Cash & Bank Balance", "Loans & Advances (Assets)", "Current Assets"]
LIAB_PARTS = ["Current Liabilities", "Secured Borrowings", "Unsecured Borrowings", "Total Borrowings",
              "Sundry Creditors", "Other Liabilities & Provisions"]
TAX_LIAB = ("Total Tax Liability", "Total Tax Payable")


# ------------------------------------------------------------------ small helpers
class Raw(str):
    """A string that is already safe HTML."""


def esc(x):
    return _html.escape(str(x), quote=True)


def cell(x):
    if isinstance(x, Raw):
        return str(x)
    if x is None or x == "":
        return f'<span class="na">{NA}</span>'
    return esc(x).replace("\n", "<br>")


def _group_indian(n):
    s = str(abs(int(n)))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head)
        s = head + "," + tail
    return ("-" if n < 0 else "") + s


def money(v):
    n = v if isinstance(v, (int, float)) else P._num(v)
    return NA if n is None else f"{RUPEE} {_group_indian(round(n))}"


def money_short(v):
    n = v if isinstance(v, (int, float)) else P._num(v)
    if n is None:
        return NA
    a = abs(n)
    sign = "-" if n < 0 else ""
    if a >= 1e7:
        return f"{sign}{RUPEE} {a / 1e7:,.2f} Cr"
    if a >= 1e5:
        return f"{sign}{RUPEE} {a / 1e5:,.2f} L"
    return f"{sign}{RUPEE} {_group_indian(round(a))}"


def pct(x, nd=1):
    return NA if x is None else f"{x:.{nd}f}%"


NOT_MONEY = {"Number of EMIs Paid", "Cheque / EMI Bounce Count", "Number of Partners", "Interest Rate",
             "Remaining Tenure", "Original Tenure", "Income Assessment Period", "Number of Dependents",
             "Number of Children"}
EXTRA_MONEY = {"Partner / Director Remuneration"}


def _is_money_field(name):
    if name in NOT_MONEY or name in TEXT_FIELDS:
        return False
    return name in EXTRA_MONEY or any(k in name.lower() for k in P._NUM_KEYS)


def fmt(name, value, short=False):
    """Format one extracted value for display."""
    if value is None or value == "":
        return NA
    if name in BANK_COUNT_FIELDS:
        return str(value)
    if _is_money_field(name) and P._num(value) is not None:
        return money_short(value) if short else money(value)
    return str(value)


def fy_to_ay(fy):
    m = re.match(r"(\d{4})-(\d{2})", fy or "")
    if not m:
        return fy
    y = int(m.group(1)) + 1
    return f"AY {y}-{str(y + 1)[-2:]}"


def fy_end(fy):
    m = re.match(r"(\d{4})-\d{2}", fy or "")
    return dt.date(int(m.group(1)) + 1, 3, 31) if m else None


def months_between(a, b):
    return (b.year - a.year) * 12 + (b.month - a.month)


def _div(a, b):
    return None if a is None or b in (None, 0) else a / b


def _pctv(a, b):
    r = _div(a, b)
    return None if r is None else r * 100


def _chip(text):
    cls = {"Verified": "ok", "Present": "info", "Partial": "warn", "Missing": "bad",
           "Unreadable": "bad"}.get(text.split()[0], "info")
    return Raw(f'<span class="chip {cls}">{esc(text)}</span>')


# ------------------------------------------------------------------ data collection
def collect(result, docs, fields, skipped, today=None, include=None, exclude=None):
    """Run the pipeline's quality fixes and gather everything the report needs."""
    today = today or dt.date.today()
    result, docs = P.post_process(result, docs, fields)
    resolved, raw = result["resolved"], result["raw"]
    apps_base = P._applicants(result, docs)
    third = [n for d in docs for n in (d.get("third_parties") or [])]
    third += [r["holder"] for r in result["resolved"]
              if r["field"].name == "Applicant Type" and "third" in str(r["value"]).lower() and r["holder"]]
    include, exclude = set(include or ()), set(exclude or ())
    fin_types = {"ITR Acknowledgement", "Tax Computation", "Tax Audit", "Balance Sheet", "Bank Statement",
                 "Form 16", "Salary Slip"}
    protected = {d["holder"] for d in docs if d.get("holder") and d.get("doc_type") in fin_types}
    all_people, people, kept = apps_base, [], []
    for i, a in enumerate(all_people):
        nm, why = a["name"], ""
        if i > 0 and nm not in protected and any(_same_person(nm, t) for t in third):
            why = "marked as a third party in the documents (landlord, witness, agent or similar)"
        own = {d.get("doc_type") for d in docs if d.get("holder") == nm}
        if i > 0 and own & {"PAN Card", "Aadhaar"}:
            why = ""          # own KYC submitted: keep for review
        elif i > 0 and own == {"Lease / Rent Agreement"}:
            why = "appears only in a lease or rent agreement (likely the tenant)"
        if nm in exclude:
            why = "excluded by you"
        if nm in include:
            why = ""
        recs = [r for r in result["resolved"] if r["holder"] == nm]
        people.append(dict(
            name=nm, kept=not why, why=why,
            pan=next((r["value"] for r in recs if r["field"].name == "PAN Number"), None),
            dob=next((r["value"] for r in recs if r["field"].name == "Date of Birth"), None),
            files=", ".join(sorted({r["source"] for r in recs if r.get("source")}))[:120] or None))
        if not why:
            kept.append(a)
    apps_base = kept or all_people[:1]
    app_names = {a["name"] for a in apps_base}

    idx = defaultdict(dict)                    # (holder, group, instance) -> {field: rec}
    for r in resolved:
        idx[(r["holder"], r["group"], r["instance"])][r["field"].name] = r
    person = defaultdict(list)
    for r in resolved:
        if r["group"] in P.PERSON_GROUPS:
            person[(r["holder"], r["field"].name)].append(r)
    latest = {k: P._latest(v) for k, v in person.items()}

    def instances(holder, group):
        return sorted({k[2] for k in idx if k[0] == holder and k[1] == group and k[2] != ""},
                      reverse=True)

    raw_by_file = defaultdict(list)
    for r in raw:
        raw_by_file[r["file"]].append(r)

    repair_notes = []

    # Repair 0: PAN and GSTIN misreads (O/0, I/1, S/5, B/8 ...) caught by their own format and checksum
    for r in resolved:
        nm, val = r["field"].name, str(r["value"] or "").strip()
        if nm == "PAN Number" and val:
            f = _fix_pan(val)
            if f != val.upper().replace(" ", ""):
                repair_notes.append(f"{r['holder'] or 'Applicant'}: PAN read as {val} was corrected to {f} (format check).")
                r["value"], r["flag"] = f, f"CORRECTED: PAN format (was {val})"
        elif nm == "Business Registration Number" and len(re.sub(r"\s", "", val)) == 15 and val[:2].isdigit():
            pan = next((x["value"] for x in resolved if x["holder"] == r["holder"]
                        and x["field"].name == "PAN Number"), None)
            f = _fix_gstin(val, _fix_pan(pan) if pan else None)
            if f != val.upper().replace(" ", ""):
                repair_notes.append(f"{r['holder'] or 'Applicant'}: GSTIN read as {val} was corrected to {f} "
                                    "(it failed the GSTIN checksum).")
                r["value"], r["flag"] = f, f"CORRECTED: GSTIN checksum (was {val})"

    # Repair 2: fill obvious gaps by arithmetic (marked DERIVED in the tables)
    fobj = {f.name: f for f in fields}
    for key, rows in idx.items():
        if key[1] != "fy":
            continue

        def _n(name, _rows=rows):
            r = _rows.get(name)
            return P._num(r["value"]) if r else None

        def _add(name, val, note, _rows=rows, _key=key):
            if name in fobj:
                _rows[name] = dict(group="fy", holder=_key[0], instance=_key[2], field=fobj[name],
                                   value=str(round(val)), conf=1.0, page="", source="derived",
                                   flag="DERIVED: " + note, srcs=[])
        cap, res = _n("Partners' / Owners' Capital"), _n("Reserves & Surplus")
        if "Net Worth" not in rows and cap is not None and res is not None:
            _add("Net Worth", cap + res, "capital + reserves")
        s_, u_ = _n("Secured Borrowings"), _n("Unsecured Borrowings")
        if "Total Borrowings" not in rows and (s_ is not None or u_ is not None):
            _add("Total Borrowings", (s_ or 0) + (u_ or 0), "secured + unsecured")

    # Repair 1: when two reads of a balance-sheet figure disagree, keep the one that makes
    # net worth + current liabilities = total assets
    for key, rows in idx.items():
        if key[1] != "fy":
            continue
        recs = {n: rows.get(n) for n in ("Net Worth", "Current Liabilities", "Total Assets")}
        if not all(recs.values()):
            continue
        nums = {n: P._num(r["value"]) for n, r in recs.items()}
        if None in nums.values() or abs(nums["Net Worth"] + nums["Current Liabilities"]
                                        - nums["Total Assets"]) <= 1:
            continue
        fixes = []
        for n, r in recs.items():
            for alt in re.findall(r"(?:also |; )([^;()]+?) \(", r.get("flag") or ""):
                av = P._num(alt)
                if av is None:
                    continue
                t = dict(nums)
                t[n] = av
                if abs(t["Net Worth"] + t["Current Liabilities"] - t["Total Assets"]) <= 1:
                    fixes.append((r, alt.strip()))
        if len(fixes) == 1:
            r, alt = fixes[0]
            r["flag"] = f"CORRECTED: balance sheet ties out with {alt} (was {r['value']})"
            r["value"] = alt

    for key, rows in idx.items():                      # Repair 3: general plausibility rules
        if key[1] == "fy":
            _plausibility(key, rows, repair_notes)

    apps = []
    for a in apps_base:
        name = a["name"]
        typ, tstat, tproof, tnote = P._detect_type(name, docs)

        def g(field, _n=name):
            r = latest.get((_n, field))
            return r["value"] if r else None

        addr = ", ".join(x for x in [g("Current Address Line 1"), g("Current Address Line 2"),
                                     g("Current Address Line 3"), g("Current Locality"),
                                     g("Current City / Town / Village"), g("Current State / UT"),
                                     g("Current PIN Code")] if x)
        fys = {i: idx[(name, "fy", i)] for i in instances(name, "fy")}
        banks = {i: idx[(name, "bank", i)] for i in sorted({k[2] for k in idx
                                                           if k[0] == name and k[1] == "bank"})}
        loans = {i: idx[(name, "loan", i)] for i in sorted({k[2] for k in idx
                                                           if k[0] == name and k[1] == "loan"})}
        cards = {i: idx[(name, "card", i)] for i in sorted({k[2] for k in idx
                                                           if k[0] == name and k[1] == "card"})}
        assets = {i: idx[(name, "asset", i)] for i in sorted({k[2] for k in idx
                                                             if k[0] == name and k[1] == "asset"})}
        parties = {i: idx[(name, "party", i)] for i in sorted({k[2] for k in idx
                                                              if k[0] == name and k[1] == "party"})}
        apps.append(dict(
            id=a["id"], role=a["role"], name=name, type=typ, type_status=tstat, type_proof=tproof,
            type_note=tnote, pin=g("Current PIN Code"), pan=g("PAN Number"), dob=g("Date of Birth"), age=g("Age"),
            start=g("Business Start Date"), nature=g("Nature of Business") or g("Employer Industry"),
            reg=g("Business Registration Number"), city=g("Current City / Town / Village"),
            state=g("Current State / UT"), address=addr, mobile=g("Mobile Number"),
            email=g("Email Address"), employer=g("Employer / Business Name"),
            salary=g("Net Monthly Salary"), partners=g("Number of Partners"),
            profile={n: v for n, v in ((f.name, g(f.name)) for f in fields if f.group == "applicant")
                     if v not in (None, "")},
            fy=fys, bank=banks, loan=loans, card=cards, asset=assets, party=parties))

    # Property / loan request values (no holder)
    lease_files = {d["file"] for d in docs if re.search(r"lease|rent|licen", d.get("doc_type") or "", re.I)}
    other_files = [d["file"] for d in docs if d["file"] not in lease_files]
    common = []
    for r in resolved:
        if r["group"] in ("property", "loan_request", "application", "declarations") and r["value"]:
            src = r.get("source") or ""
            if any(f in src for f in lease_files) and not any(o in src for o in other_files):
                continue                                  # a rented flat is not a property being financed
            common.append(r)

    # Checklist (a bundled file can satisfy several document types)
    files_by_holder = defaultdict(set)      # a bundled file counts for every holder with items in it
    for r in raw:
        files_by_holder[r.get("holder") or ""].add(r["file"])
    checklist = []
    for a in apps:
        mine = [d for d in docs if d["status"] == "OK"
                and (d["holder"] == a["name"] or d["file"] in files_by_holder[a["name"]])]
        ckey = a["type"]
        if ckey == "Unknown" and a["pan"] and len(a["pan"]) > 3 and a["pan"][3].upper() == "P":
            ckey = "Self-employed Professional"          # an individual: ask for personal KYC + income
        for group, label, accept in P.CHECKLISTS.get(ckey, P.CHECKLISTS["Unknown"]):
            ok = {x.lower() for x in accept}
            hit = [d for d in mine if {d["doc_type"].strip().lower(),
                                       *[t.strip().lower() for t in d["other_doc_types"]]} & ok]
            hit = [d for d in hit if any(r.get("holder") == a["name"] for r in raw_by_file[d["file"]])
                   or (d["holder"] == a["name"] and not raw_by_file[d["file"]])]
            files = [d["file"] for d in hit]
            note, status = "", "Missing"
            if hit:
                recs = [r for f in files for r in raw_by_file[f]
                        if r["status"] != "SUPERSEDED" and r.get("holder") == a["name"]]
                avg = sum(r["conf"] for r in recs) / len(recs) if recs else 0
                bad = any(r["status"] == "CONFLICT" for r in recs)
                status = "Verified" if recs and len(recs) >= 3 and avg >= 0.9 and not bad else "Present"
                if group == "Income" and len(a["fy"]) < 2:
                    status = "Partial"
                    note = ("Only " + ", ".join(a["fy"]) + " covered; 2-3 years normally required. "
                            if a["fy"] else "")
                note += _key_observations(files, raw_by_file, a["name"])
            else:
                note = "Not found in the uploaded files."
            if status == "Missing" and label.startswith("PAN Card") and a["pan"]:
                status, note = "Partial", f"PAN number {a['pan']} found in other documents; PAN card copy not provided."
            if status == "Missing" and label.startswith("Address Proof") and a["address"]:
                status, note = "Partial", "Address found in returns / other documents; address proof document not provided."
            checklist.append(dict(app=a, group=group, label=label, status=status, files=files,
                                  note=note))

    # Data-quality flags
    issues = []
    for r in resolved:
        flag = r.get("flag") or ""
        if r["holder"] and r["holder"] not in app_names and any(_same_person(r["holder"], t) for t in third):
            continue
        if r["group"] in ("property", "loan_request", "application", "declarations"):
            src = r.get("source") or ""
            if any(f in src for f in lease_files) and not any(o in src for o in other_files):
                continue
        if _noise(r["field"].name, r["value"], flag):
            r["flag"] = ""
            continue
        if flag.startswith(("CONFLICT", "CHECK", "LOW CONFIDENCE", "CORRECTED")):
            lab = r["field"].name + (f" ({r['instance']})" if r["instance"] else "")
            issues.append(dict(holder=r["holder"] or "Common", field=lab, value=fmt(r["field"].name, r["value"]),
                               flag=flag, source=r["source"], kind=flag.split(":")[0]))

    # Freshness
    fy_all = sorted({i for a in apps for i in a["fy"]}, reverse=True)
    stmt_to = []
    for a in apps:
        for rows in a["bank"].values():
            d = P._d((rows.get("Statement Period To") or {}).get("value"))
            if d:
                stmt_to.append(d)
    stale = []
    latest_fy = fy_all[0] if fy_all else ""
    if latest_fy and fy_end(latest_fy) and months_between(fy_end(latest_fy), today) > STALE_FY_MONTHS:
        m = months_between(fy_end(latest_fy), today)
        stale.append(f"Latest financial year on record is {latest_fy}, about {m // 12} years "
                     f"{m % 12} months old.")
    if stmt_to and months_between(max(stmt_to), today) > STALE_BANK_MONTHS:
        stale.append(f"Latest bank statement ends {max(stmt_to):%d %b %Y}, "
                     f"{months_between(max(stmt_to), today)} months ago.")

    # Consistency checks: missing years and balance-sheet tie-out
    checks = list(repair_notes)
    yrs = sorted({int(i[:4]) for i in fy_all if re.match(r"\d{4}-", i)})
    gaps = [f"{y}-{str(y + 1)[-2:]}" for y in range(yrs[0], yrs[-1]) if y not in yrs] if len(yrs) > 1 else []
    if gaps:
        checks.append("No data for FY " + ", ".join(gaps) + " between the earliest and latest years provided.")
    for a in apps:
        for inst, rows in a["fy"].items():
            nw, cl, ta = (P._find(rows, k) for k in ("net worth", "current liabilit", "total assets"))
            if None not in (nw, cl, ta) and ta and (nw + cl - ta) > 0.01 * abs(ta):
                checks.append(f"{a['name']} FY {inst}: net worth + current liabilities "
                              f"({money_short(nw + cl)}) is more than total assets ({money_short(ta)}), which is impossible; "
                              "a figure may be misread or long-term liabilities exist. Verify.")

    for a in apps:                                      # state must agree with the PIN code
        pin, st = (a.get("pin") or "").strip(), (a.get("state") or "").lower()
        exp = _PIN_STATE.get(pin[:2]) if re.fullmatch(r"\d{6}", pin) and not pin.startswith(("403", "396")) else None
        if exp and st and exp.lower() not in st:
            checks.append(f"{a['name']}: state is given as {a['state']} but PIN {pin} belongs to {exp}. "
                          "Verify the address.")
    for a in apps:
        for inst, rows in a["fy"].items():
            reg = str((rows.get("Tax Regime") or {}).get("value") or "")
            tti_ = P._find(rows, "total taxable income")
            tax_ = P._first(P._find(rows, "total tax liability"), P._find(rows, "total tax payable"))
            if any(k in reg for k in ("115BAA", "115BAB", "115BAD")) and tti_ and tax_ and tax_ / tti_ > 0.27:
                checks.append(f"{a['name']} FY {inst}: tax regime is read as {reg} (concessional rate) but tax is "
                              f"{tax_ / tti_ * 100:.0f}% of taxable income, which fits the regular rate. Verify the regime.")
            t = P._turnover(rows)
            deb = P._find(rows, "sundry debtors")
            if deb and t and deb > 0.5 * t:
                checks.append(f"{a['name']} FY {inst}: receivables ({money_short(deb)}) are "
                              f"{deb / t * 100:.0f}% of turnover ({money_short(t)}). Check ageing and collectability.")
            if t and P._turnover(a["fy"].get(P._prev_fy(inst), {})) == 0:
                checks.append(f"{a['name']} FY {inst}: turnover of {money_short(t)} follows a year with nil "
                              "turnover. Confirm the business model and the source of income.")
            dep = P._num((rows.get("Depreciation") or {}).get("value"))
            if dep and t and dep > 0.25 * t:
                checks.append(f"{a['name']} FY {inst}: depreciation ({money_short(dep)}) is "
                              f"{dep / t * 100:.0f}% of turnover, which is unusually high. It may be another "
                              "expense line. Verify against the P&L.")
            nw_ = P._find(rows, "net worth")
            nwp_ = P._find(a["fy"].get(P._prev_fy(inst), {}), "net worth")
            prof_ = P._first(P._find(rows, "profit after tax"), P._find(rows, "profit before tax"))
            if nw_ is not None and nwp_ and nwp_ > 0 and prof_ is not None:
                inc_ = nw_ - nwp_
                if inc_ > 0.3 * nwp_ and prof_ < 0.5 * inc_:
                    checks.append(f"{a['name']} FY {inst}: net worth rose by {money_short(inc_)} "
                                  f"({inc_ / nwp_ * 100:.0f}%) but profit was only {money_short(prof_)}. Check for fresh "
                                  "capital, revaluation or prior-period adjustments.")
            ca = P._num((rows.get("Current Assets") or {}).get("value"))
            parts = [P._num((rows.get(n) or {}).get("value")) for n in
                     ("Inventory / Stock", "Sundry Debtors", "Cash & Bank Balance", "Loans & Advances (Assets)")]
            got = sum(p for p in parts if p is not None)
            if ca and ca > 0 and sum(p is not None for p in parts) >= 2 and got < 0.97 * ca:
                checks.append(f"{a['name']} FY {inst}: the current-asset lines read add up to {money_short(got)} "
                              f"against current assets of {money_short(ca)}. {money_short(ca - got)} "
                              "(other current assets, TDS receivable, advances) was not captured.")

    # Completeness score: primary applicant counts 50%, the other applicants share the other 50%
    weight = {"Verified": 1.0, "Present": 1.0, "Partial": 0.5, "Missing": 0.0}
    total = len(checklist)
    per_app = defaultdict(list)
    for c in checklist:
        per_app[c["app"]["id"]].append(weight[c["status"]])
    shares = [sum(v) / len(v) * 100 for v in per_app.values() if v]
    if len(shares) > 1:
        pct_done = 0.5 * shares[0] + 0.5 * sum(shares[1:]) / (len(shares) - 1)
    else:
        pct_done = shares[0] if shares else 0
    has_income = any(c["group"] == "Income" and c["status"] != "Missing" for c in checklist)
    has_kyc = any(c["group"] == "KYC" and c["status"] != "Missing" for c in checklist)
    order = ["Very Low", "Low", "Moderate", "Good", "High"]
    level = 4 if pct_done >= 80 else 3 if pct_done >= 65 else 2 if pct_done >= 40 else 1 if pct_done >= 20 else 0
    if total and not has_income:
        level = min(level, 1)
    if total and not has_kyc:
        level = 0
    if stale:
        level = min(level, 1)
    if sum(i["kind"] == "CONFLICT" for i in issues) > 10:
        level = min(level, 3)

    n_ok = sum(d["status"] == "OK" for d in docs)
    return dict(
        today=today, apps=apps, docs=docs, raw=raw, resolved=resolved, checklist=checklist,
        issues=issues, checks=checks, common=common, people=people, skipped=list(skipped), latest_fy=latest_fy, fy_all=fy_all,
        stale=stale, score=order[level], score_pct=round(pct_done),
        doc_types=Counter(d["doc_type"] for d in docs if d["status"] == "OK" and d["doc_type"]),
        n_files=len(docs), n_ok=n_ok, n_failed=len(docs) - n_ok, fields=fields)


def _same_person(a, b):
    """Same surname and same first three letters of the first name (tolerates scan spelling slips)."""
    titles = {"mr", "mrs", "ms", "miss", "shri", "smt", "dr", "m", "s", "late", "sri", "kumari"}
    ta = [t for t in re.findall(r"[a-z]+", str(a).lower()) if t not in titles]
    tb = [t for t in re.findall(r"[a-z]+", str(b).lower()) if t not in titles]
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    if len(ta) < 2 or len(tb) < 2 or ta[-1] != tb[-1] or len(ta[-1]) < 3:
        return False
    return difflib.SequenceMatcher(None, ta[0], tb[0]).ratio() >= 0.7    # tolerates scan slips, not Ashish vs Ashok


_GCS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_CONFUSE = {"I": "1", "1": "I", "O": "0", "0": "O", "S": "5", "5": "S", "B": "8", "8": "B", "Z": "2",
            "2": "Z", "G": "6", "6": "G"}


def _gst_cs(g):
    tot = 0
    for i, ch in enumerate(g[:14]):
        v = _GCS.index(ch) * (1 if i % 2 == 0 else 2)
        tot += v // 36 + v % 36
    return _GCS[(36 - tot % 36) % 36]


def _gstin_ok(g):
    return bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", g)) and _gst_cs(g) == g[14]


def _fix_gstin(g, pan=None):
    """Return a valid GSTIN if exactly one single-character fix makes the checksum pass, else unchanged."""
    g = re.sub(r"\s", "", g).upper()
    if len(g) != 15 or _gstin_ok(g):
        return g
    base = {g}
    if pan and re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", pan):
        base.add(g[:2] + pan + g[12:])              # the PAN is embedded in every GSTIN
    ok = set()
    for c in base:
        if _gstin_ok(c):
            ok.add(c)
        for i, ch in enumerate(c):
            if ch in _CONFUSE:
                t = c[:i] + _CONFUSE[ch] + c[i + 1:]
                if _gstin_ok(t):
                    ok.add(t)
    return ok.pop() if len(ok) == 1 else g


def _fix_pan(p):
    p = re.sub(r"\s", "", str(p)).upper()
    if len(p) != 10 or re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", p):
        return p
    q = "".join((_CONFUSE.get(c, c) if (i < 5 or i == 9) and c.isdigit() else
                 _CONFUSE.get(c, c) if 5 <= i < 9 and c.isalpha() else c) for i, c in enumerate(p))
    return q if re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", q) else p


def _fixed_id(name, value):
    """Show the repaired PAN / GSTIN everywhere, also in places that read raw values."""
    if name == "PAN Number":
        return _fix_pan(value)
    if name == "Business Registration Number" and len(re.sub(r"\s", "", str(value))) == 15:
        return _fix_gstin(str(value))
    return value


def _alts(rec):
    """Alternative values listed in a CONFLICT flag."""
    return re.findall(r"(?:also |; )([^;()]+?) \(", rec.get("flag") or "")


def _swap(rec, newv, why, notes, who, inst):
    old, name = rec["value"], rec["field"].name
    rec["flag"] = f"CORRECTED: {why} (was {old})"
    rec["value"] = str(newv).strip()
    notes.append(f"{who} FY {inst}: {name} corrected from {fmt(name, old, True)} to "
                 f"{fmt(name, newv, True)} ({why}).")


def _plausibility(key, rows, notes):
    """Rules that hold for any balance sheet / tax computation. Fix from alternatives when possible,
    otherwise flag for manual review."""
    who, inst = key[0] or "Applicant", key[2]

    def num(n):
        r = rows.get(n)
        return P._num(r["value"]) if r else None

    # 1. no asset or liability line can exceed total assets
    ta = num("Total Assets")
    if ta and ta > 0:
        for n in ASSET_PARTS + LIAB_PARTS:
            r, v = rows.get(n), num(n)
            # assets: never above total assets; liabilities: never above total assets - net worth
            lim = (ta if n in ASSET_PARTS else ta - min(num("Net Worth") or 0, 0)) * 1.001
            if r is None or v is None or v <= lim:
                continue
            fits = [a for a in _alts(r) if P._num(a) is not None and 0 <= P._num(a) <= lim]
            if len(fits) == 1:
                _swap(r, fits[0], f"{n} cannot exceed total assets", notes, who, inst)
            else:
                r["flag"] = r.get("flag") or "CHECK: larger than total assets"
                notes.append(f"{who} FY {inst}: {n} ({fmt(n, r['value'], True)}) is larger than total assets "
                             f"({fmt('Total Assets', ta, True)}). Verify.")
    # 2. tax liability cannot be nil when taxable income is positive (the nil figure is the balance due)
    tti = num("Total Taxable Income")
    for tn in TAX_LIAB:
        r, v = rows.get(tn), num(tn)
        if r is None or v is None or not tti or tti <= 0:
            continue
        if v == 0:
            pos = [a for a in _alts(r) if (P._num(a) or 0) > 0]
            if pos:
                _swap(r, max(pos, key=P._num), "tax liability cannot be nil when taxable income is "
                      "positive; the nil figure is probably the balance due", notes, who, inst)
        elif v > 0.5 * tti:
            r["flag"] = r.get("flag") or "CHECK: tax is more than half of taxable income"
            notes.append(f"{who} FY {inst}: tax ({fmt(tn, r['value'], True)}) is more than half of taxable "
                         f"income ({fmt('Total Taxable Income', tti, True)}). Verify.")
    # 2b. GST turnover about 10x away from books turnover with the same leading digits = a digit slip
    gst, bt = rows.get("GST Turnover"), P._turnover(rows)
    gv = P._num(gst["value"]) if gst else None
    if gv and bt and bt > 0 and gv > 0 and (0.08 <= gv / bt <= 0.12 or 8 <= gv / bt <= 12) \
            and str(int(gv))[:3] == str(int(bt))[:3]:
        _swap(gst, round(bt), "GST turnover was about ten times away from the books turnover with the same "
              "leading digits, which points to a dropped or extra digit", notes, who, inst)
    # 3. profit before tax must come from the P&L, not from the tax computation
    pbt, gti = rows.get("Profit Before Tax"), num("Gross Total Income")
    if pbt is not None and gti is not None and P._num(pbt["value"]) is not None \
            and abs(P._num(pbt["value"]) - gti) <= 1 and not (pbt.get("flag") or "").startswith("CORRECTED"):
        pbt["flag"] = pbt.get("flag") or "CHECK: equals gross total income; may be a tax figure, not the P&L profit"
        notes.append(f"{who} FY {inst}: profit before tax equals gross total income. It may have been read "
                     "from the tax computation instead of the P&L. Verify.")
    # 4. profit cannot exceed turnover by a wide margin
    t, gp = P._turnover(rows), num("Gross Profit")
    if t and t > 0 and gp is not None and gp > t:
        rows["Gross Profit"]["flag"] = rows["Gross Profit"].get("flag") or "CHECK: gross profit is larger than turnover"
        notes.append(f"{who} FY {inst}: gross profit is larger than turnover. Verify.")


def _canon(s):
    s = str(s).lower()
    for a, b in (("pvt", "private"), ("ltd", "limited"), ("(115bac)", ""), ("(115baa)", ""),
                 ("gurugram", "gurgaon"), ("bengaluru", "bangalore"), ("kolkata", "calcutta"),
                 ("chennai", "madras"), ("mumbai", "bombay")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]", "", s)


_STOP = {"co", "ca", "and", "pvt", "ltd", "private", "limited", "mr", "mrs", "ms", "m", "s", "the", "of"}
_ORD = {"first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5", "ground": "0"}


def _toks(s):
    t = [_ORD.get(x, x) for x in re.findall(r"[a-z0-9]+", str(s).lower())]
    return {x for x in t if x not in _STOP}


def _tok_subset(a, b):
    ta, tb = _toks(a), _toks(b)
    return bool(ta) and bool(tb) and (ta <= tb or tb <= ta)


def _noise(name, value, flag):
    """True for 'conflicts' that are only spelling variants or the balance-due line of a tax computation."""
    if not flag.startswith("CONFLICT"):
        return False
    alts = re.findall(r"(?:also |; )([^;()]+?) \(", flag)
    if not alts:
        return False
    if any(k in name.lower() for k in ("nature of business", "industry", "sector")):
        return True                                   # free-text descriptions often differ in wording
    if "account number" in name.lower():
        dv = re.sub(r"\D", "", str(value))
        if dv and all(re.sub(r"\D", "", a) and (dv.endswith(re.sub(r"\D", "", a)) or re.sub(r"\D", "", a).endswith(dv))
                      for a in alts):
            return True                                   # same account, written in full or as last digits
    nv = P._num(value)
    if nv is not None and all(P._num(a) is not None and abs(P._num(a) - nv) <= max(10, abs(nv) * 0.0001)
                              for a in alts):
        return True                                   # rounding differences
    if P._num(value) is None:
        v = _canon(value)
        if all(_canon(a) == v or _canon(a) in v or v in _canon(a) or _tok_subset(a, value) for a in alts):
            return True
    if name in TAX_LIAB and (P._num(value) or 0) > 0 \
            and all((P._num(a) or 0) == 0 for a in alts):
        return True
    return False


def _key_observations(files, raw_by_file, holder, limit=3):
    cands = {}
    for f in files:
        for r in raw_by_file.get(f, []):
            n = r["field"].name
            if n == "Business Registration Number" and re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", str(r["value"]).strip()):
                continue                                  # that is a PAN, not a registration number
            if n in OBS_PRIORITY and r["status"] != "SUPERSEDED" and r.get("holder") == holder:
                rank = (OBS_PRIORITY.index(n), r["instance"] or "")
                if n not in cands or rank[1] > cands[n][0][1]:
                    cands[n] = (rank, r)
    out = []
    for n, (rank, r) in sorted(cands.items(), key=lambda kv: (kv[1][0][0],))[:limit]:
        out.append(f"{n}{' (FY ' + r['instance'] + ')' if r['instance'] else ''}: "
                   f"{fmt(n, _fixed_id(n, r['value']), short=True)}")
    return " | ".join(out)


# ------------------------------------------------------------------ derived metrics
def derived(app):
    """Per-FY ratios for one applicant."""
    out = {}
    for inst, rows in app["fy"].items():
        prev = app["fy"].get(P._prev_fy(inst), {})
        t, tp = P._turnover(rows), P._turnover(prev)
        pbt, pat = P._find(rows, "profit before tax"), P._find(rows, "profit after tax")
        nw, nwp = P._find(rows, "net worth"), P._find(prev, "net worth")
        debt = P._first(P._find(rows, "total borrowing"), P._find(rows, "business debt"))
        ca, cl = P._find(rows, "current asset"), P._find(rows, "current liabilit")
        gst = P._find(rows, "gst turnover")
        pos = nw is not None and nw > 0          # ratios on zero / negative net worth are meaningless
        out[inst] = dict(
            turnover=t, turnover_growth=(_pctv(t - tp, tp) if t is not None and tp is not None else None),
            gp_margin=_pctv(P._find(rows, "gross profit"), t), pbt_margin=_pctv(pbt, t),
            pat_margin=_pctv(pat, t), debt_networth=_div(debt, nw) if pos else None, current_ratio=_div(ca, cl),
            ronw=_pctv(P._first(pat, pbt), nw) if pos and (nwp is None or nwp > 0) else None,
            networth_growth=(_pctv(nw - nwp, nwp) if pos and nwp is not None and nwp > 0 else None),
            gst_diff=(_pctv(gst - t, t) if gst is not None and t is not None else None))
    return out


def combined_income(data):
    """Sum of the latest total taxable income of every applicant that has one."""
    parts = []
    for a in data["apps"]:
        for inst, rows in a["fy"].items():          # newest first
            v = P._find(rows, "total taxable income")
            if v is not None:
                parts.append((a["name"], inst, v))
                break
    return parts


# ------------------------------------------------------------------ narrative (Gemini)
class Narrative(BaseModel):
    executive_summary: str
    overall_assessment: str
    income_commentary: str
    banking_commentary: str
    positives: list[str]
    concerns: list[str]
    summary_assessment: str
    recommendations: list[str]
    completeness_rationale: str


NARR_RULES = """You are a senior Indian home-loan credit analyst writing the narrative parts of a
'Home Loan Applicant Document Analysis Report' for an internal underwriting file.

You receive FACTS (JSON) that were extracted from the applicants' documents. Write ONLY from FACTS.

RULES
- Never invent or estimate a number, name, date or document. Copy figures exactly as they appear in
  FACTS (use the *_short text such as "Rs. 63.06 Cr" or the full text). Do not do new arithmetic except
  simple comparisons of two given figures.
- If something is not in FACTS, say it is not available. Never say a document exists unless FACTS lists it.
- Do not approve, reject or sanction. Describe strengths, risks and what is needed next.
- Plain professional English, short sentences. No markdown, no bullet characters inside strings.
- executive_summary: 3-4 sentences. Who the applicant(s) are (type, business/employer, location), the scale
  of income/turnover, and what the document set covers.
- overall_assessment: 2-4 sentences. Overall strength of the profile for a home loan, subject to the usual
  checks (credit score, existing liabilities, property valuation).
- income_commentary: 2-3 sentences on the income picture per applicant (trend, margins, composition).
  Empty string if there is no financial data.
- banking_commentary: 2-3 sentences on bank statements (credits vs debits, minimum balance, bounces, OD use).
  Empty string if no bank data.
- positives: 3-7 specific strengths backed by FACTS. concerns: 3-8 specific risks or gaps backed by FACTS
  (include missing documents, conflicts and low-confidence data, stale data, leverage, concentration,
  low capital, falling turnover, unexplained differences between GST and books, etc. only if supported).
- summary_assessment: 3-5 sentences concluding the file status (what is strong, what blocks underwriting).
- recommendations: 5-9 numbered-style action sentences in priority order, each starting with a verb
  (Obtain / Collect / Confirm / Clarify / Verify). Base them on missing documents, conflicts and risks.
- completeness_rationale: 1-2 sentences explaining the given completeness score. Do not change the score.
- If FACTS shows stale data (old financial years / old statements), or the file has only bank statements and
  no income or KYC documents, say clearly that the file is not sufficient for current underwriting.
- Name documents by the document type names in FACTS (ITR Acknowledgement, Balance Sheet, Tax Audit ...).
- Never write the words 'facts', 'provided data', 'JSON' or 'not provided to me'. Say 'the documents' or 'not available in the file'.
- State the age of the latest financial year exactly as given in freshness_warnings; never say 'more than 3 years' unless FACTS says so.
- Look for and report, only if FACTS supports it: receivables large against revenue, a sudden margin jump after a nil or tiny revenue year, GST turnover differing from books turnover, one client dominating receipts, related-party payments, director loans, missing financial years, and anything in consistency_checks.
- Do not describe a rented flat or lease as a property to be financed.
- consistency_checks are printed in the report separately. Do not repeat them in concerns; use them to shape the assessment.
- If other_documents holds material terms (lease rent, deposit, expiry date), mention the important ones once in the summary.
- Years in FACTS are labelled 'FY x (AY y)'. Copy the labels exactly. The assessment year is always the year after the financial year; never call a financial year an assessment year.
- Never rely on a value that consistency_checks says was corrected or is doubtful without saying it needs verification.
"""

TYPE_HINTS = {
    "Salaried": "Salaried applicant: focus on salary slips, Form 16 / ITR, salary credits in bank statements, employer and continuity.",
    "Partnership Firm": "Partnership firm: focus on firm turnover and profit, partner remuneration and capital, drawings, partnership deed, firm and partner ITRs.",
    "LLP": "LLP: focus on LLP agreement, partner remuneration and exempt profit share, capital and borrowings.",
    "Private Limited Company": "Company: focus on net worth, borrowings, directors' remuneration/guarantees, MOA/AOA, audited financials.",
    "Public Limited Company": "Company: focus on net worth, borrowings, directors' remuneration/guarantees, MOA/AOA, audited financials.",
    "Proprietorship": "Proprietorship: focus on proprietor's ITR, business income, GST/Udyam, drawings and net worth.",
    "Self-employed Business": "Self-employed business: focus on ITR, business income, GST/Udyam registration and bank turnover.",
    "Self-employed Professional": "Self-employed professional: focus on ITR, professional receipts, registration and bank credits.",
    "Trust / Society": "Trust/Society: focus on registration (12A/80G), receipts, existing loans and any personal guarantees by office-bearers.",
    "HUF": "HUF: focus on karta's identity, HUF PAN and ITR.",
}


def build_facts(data):
    apps_out = []
    derived_all = {a["id"]: derived(a) for a in data["apps"]}
    for a in data["apps"]:
        fy = {}
        for inst, rows in a["fy"].items():
            fy[inst] = {n: fmt(n, r["value"], short=True) for n, r in rows.items()
                        if n != "Financial Year" and r["value"] not in (None, "")}
            d = derived_all[a["id"]].get(inst, {})
            fy[inst]["_derived"] = {k: (round(v, 2) if isinstance(v, float) else v)
                                    for k, v in d.items() if v is not None and k != "turnover"}
        banks = []
        for inst, rows in a["bank"].items():
            banks.append({"account_last4": inst or NA, **{n: fmt(n, r["value"], short=True)
                                                          for n, r in rows.items() if r["value"]}})
        loans = [{"ref": i, **{n: fmt(n, r["value"], short=True) for n, r in rows.items() if r["value"]}}
                 for i, rows in a["loan"].items()]
        mine = [c for c in data["checklist"] if c["app"]["id"] == a["id"]]
        apps_out.append(dict(
            id=a["id"], role=a["role"], name=a["name"], type=a["type"],
            type_evidence=a["type_proof"] or a["type_note"],
            profile={k: v for k, v in {
                "PAN": a["pan"], "Date of Birth": a["dob"], "Date of formation / business start": a["start"],
                "Nature of business": a["nature"], "Registration no.": a["reg"], "City": a["city"],
                "State": a["state"], "Employer": a["employer"],
                "Net monthly salary": fmt("Net Monthly Salary", a["salary"], True) if a["salary"] else None,
                "Number of partners": a["partners"]}.items() if v},
            financial_years={f"FY {k} ({fy_to_ay(k)})": v for k, v in fy.items()}, bank_accounts=banks, existing_loans=loans,
            documents_present=[f"{c['label']} [{c['status']}]" for c in mine if c["status"] != "Missing"],
            documents_missing=[c["label"] for c in mine if c["status"] == "Missing"]))
    comb = combined_income(data)
    return dict(
        analysis_date=f"{data['today']:%d %B %Y}",
        files=dict(total=data["n_files"], read_ok=data["n_ok"], failed=data["n_failed"],
                   skipped=[n for n, _ in data["skipped"]],
                   document_types_received=dict(data["doc_types"])),
        applicants=apps_out,
        combined_latest_taxable_income=[{"applicant": n, "financial_year": i, "amount": money_short(v)}
                                        for n, i, v in comb] if len(comb) > 1 else [],
        data_quality=dict(
            conflicts=[f"{i['holder']} / {i['field']}: {i['flag']}" for i in data["issues"]
                       if i["kind"] == "CONFLICT"][:25],
            checks=[f"{i['holder']} / {i['field']}: {i['flag']}" for i in data["issues"]
                    if i["kind"] == "CHECK"][:15],
            low_confidence_count=sum(i["kind"] == "LOW CONFIDENCE" for i in data["issues"])),
        freshness_warnings=data["stale"], consistency_checks=data["checks"],
        other_documents=[{"file": d["file"], "type": d["doc_type"], "summary": d["summary"]}
                         for d in data["docs"] if (d.get("summary") or "").strip()],
        completeness=dict(score=data["score"], percent_of_required_documents=data["score_pct"]),
        type_guidance=sorted({TYPE_HINTS[a["type"]] for a in data["apps"] if a["type"] in TYPE_HINTS}))


def write_narrative(data, api_key, model, tries=5):
    """Returns (Narrative | None, error text)."""
    try:
        from google import genai
        from google.genai import types
    except Exception as e:                           # pragma: no cover
        return None, f"google-genai not available: {e}"
    facts = build_facts(data)
    cfg = types.GenerateContentConfig(system_instruction=NARR_RULES, temperature=0.2,
                                      response_mime_type="application/json",
                                      response_schema=Narrative)
    client = genai.Client(api_key=api_key)
    err = ""
    use_model = model
    fallback = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
    for attempt in range(tries):
        P._throttle()
        try:
            resp = client.models.generate_content(
                model=use_model, config=cfg,
                contents=["FACTS (JSON):\n" + json.dumps(facts, ensure_ascii=False,
                                                         separators=(",", ":"), default=str)])
            n = resp.parsed or Narrative.model_validate_json(resp.text)
            return n, ""
        except Exception as e:
            err = str(e)[:200]
            if "PerDay" in err or "limit: 0" in err:
                break
            if P._is_transient(err):                      # Google is busy: wait longer, or switch model
                if fallback and fallback != use_model and attempt >= 1:
                    use_model = fallback
                    continue
                time.sleep(min(10 * 2 ** attempt, 60))
            else:
                time.sleep(4 * (attempt + 1))
    return None, err


def fallback_narrative(data):
    """Rule-based narrative used when the AI call is unavailable. Uses extracted facts only."""
    apps = data["apps"]
    names = ", ".join(a["name"] for a in apps[:4]) + (" and others" if len(apps) > 4 else "")
    types = sorted({a["type"] for a in apps if a["type"] != "Unknown"})
    ex = (f"This report analyses {data['n_ok']} document(s) submitted for {names}"
          + (f" ({', '.join(types)})" if types else "") + ". ")
    if data["latest_fy"]:
        ex += f"The latest financial year found is FY {data['latest_fy']}. "
    ex += (f"{sum(c['status'] != 'Missing' for c in data['checklist'])} of {len(data['checklist'])} "
           "required document checks are satisfied.")
    pos, con = [], []
    for a in apps:
        d = derived(a)
        for inst in list(a["fy"])[:1]:
            m = d.get(inst, {})
            if m.get("turnover_growth") is not None:
                (pos if m["turnover_growth"] >= 0 else con).append(
                    f"{a['name']}: turnover {'grew' if m['turnover_growth'] >= 0 else 'fell'} "
                    f"{abs(m['turnover_growth']):.1f}% in FY {inst}.")
            if m.get("debt_networth") is not None and m["debt_networth"] > 3:
                con.append(f"{a['name']}: borrowings are {m['debt_networth']:.1f}x net worth in FY {inst}.")
            if m.get("gst_diff") is not None and abs(m["gst_diff"]) > 10:
                con.append(f"{a['name']}: GST turnover differs from books turnover by {m['gst_diff']:.1f}% "
                           f"in FY {inst}.")
            op = a["fy"][inst].get("Tax Audit Opinion")
            if op and "clean" in op["value"].lower():
                pos.append(f"{a['name']}: tax audit opinion is clean for FY {inst}.")
        if len(a["fy"]) >= 2:
            pos.append(f"{a['name']}: {len(a['fy'])} financial years of data are available.")
    missing = [c for c in data["checklist"] if c["status"] == "Missing"]
    if missing:
        con.append(f"{len(missing)} required document(s) are missing (see the checklist).")
    nconf = sum(i["kind"] == "CONFLICT" for i in data["issues"])
    if nconf:
        con.append(f"{nconf} extracted field(s) have conflicting values across documents.")
    con += data["stale"]
    rec, seen = [], set()
    for c in missing:
        k = (c["app"]["name"], c["label"])
        if k not in seen and len(rec) < 6:
            seen.add(k)
            rec.append(f"Obtain {c['label']} for {c['app']['name']}.")
    if not any(a["bank"] for a in apps):
        rec.append("Collect 6-12 months of bank statements for each applicant and the business.")
    rec += ["Obtain credit reports and a list of existing liabilities for every applicant.",
            "Obtain property title, valuation and legal documents once the property is identified."]
    return Narrative(
        executive_summary=ex,
        overall_assessment="Assessment is based only on the extracted data shown in this report; "
                           "standard credit, liability and property checks still apply.",
        income_commentary="", banking_commentary="", positives=pos or ["No specific strengths could be derived from the extracted data."],
        concerns=con or ["No specific risks were derived from the extracted data."],
        summary_assessment=f"Document completeness is rated {data['score']} "
                           f"({data['score_pct']}% of required document checks satisfied).",
        recommendations=rec, completeness_rationale=f"{data['score_pct']}% of the required document checks are satisfied.")


# ------------------------------------------------------------------ HTML rendering
CSS = """
body{font-family:Arial,Helvetica,sans-serif;color:#1a1a1a;font-size:10.5pt;line-height:1.45;margin:0;background:#eef1f6}
.page{max-width:940px;margin:20px auto;background:#ffffff;padding:34px 42px}
h1{text-align:center;color:#1F3864;font-size:20pt;margin:0 0 4px 0}
.sub{text-align:center;color:#5f6b7a;font-size:9.5pt;margin-bottom:14px}
h2{color:#1F3864;font-size:13.5pt;border-bottom:2px solid #1F3864;padding-bottom:3px;margin:24px 0 8px 0}
h3{color:#1F3864;font-size:11.5pt;margin:16px 0 6px 0}
p{margin:6px 0}
.meta{border:1px solid #d9dee7;background:#f4f6fa;padding:8px 12px;margin:8px 0;font-size:9.5pt}
table{width:100%;border-collapse:collapse;margin:8px 0 10px 0;font-size:9.5pt}
th{background-color:#1F3864;color:#ffffff;text-align:left;padding:5px 7px;border:1px solid #1F3864}
td{border:1px solid #c9d0dc;padding:4px 7px;vertical-align:top}
td.k{font-weight:bold;background-color:#eef1f6}
td.num{text-align:right}
td.flag{background-color:#fde9d9}
td.flagw{background-color:#fff2cc}
.na{color:#8a93a0}
.chip{display:inline;padding:1px 7px;font-size:8.5pt;font-weight:bold;border:1px solid #999}
.ok{background-color:#e2f0d9;color:#1e5e1e;border-color:#8bbf7a}
.info{background-color:#ddebf7;color:#1f4e79;border-color:#8fb4d9}
.warn{background-color:#fff2cc;color:#7f6000;border-color:#e0c060}
.bad{background-color:#f8cbad;color:#843c0c;border-color:#e09070}
.score{border:2px solid #1F3864;padding:8px 12px;margin:10px 0;background-color:#f4f6fa}
.note{font-size:8.5pt;color:#5f6b7a;font-style:italic}
ul,ol{margin:4px 0 8px 20px;padding:0}
li{margin:3px 0}
.foot{border-top:1px solid #c9d0dc;margin-top:24px;padding-top:6px;font-size:8.5pt;color:#5f6b7a}
@media print{body{background:#ffffff}.page{margin:0;padding:0;max-width:none}tr{page-break-inside:avoid}h2,h3{page-break-after:avoid}}
"""


# The PDF engine paints cell backgrounds in the wrong place, so the PDF uses a background-free style.
CSS_PDF = CSS.replace(
    "th{background-color:#1F3864;color:#ffffff;text-align:left;padding:5px 7px;border:1px solid #1F3864}",
    "th{color:#1F3864;text-align:left;padding:5px 7px;border:1px solid #c9d0dc;border-bottom:2px solid #1F3864}")
CSS_PDF = re.sub(r"background-color:#[0-9a-fA-F]{6};?", "", CSS_PDF)


def table(headers, rows, num_cols=(), widths=None, key_col=False, flags=None):
    """rows: list of lists. flags: {(row_idx, col_idx): 'bad'|'warn'} for cell highlight."""
    flags = flags or {}
    if key_col and not widths:
        widths = ["24%"] + [None] * (len(headers) - 1)
    th = "".join(f'<th{f" width={chr(34)}{widths[i]}{chr(34)}" if widths and widths[i] else ""}>{esc(h)}</th>'
                 for i, h in enumerate(headers))
    out = [f"<table><tr>{th}</tr>"]
    for ri, row in enumerate(rows):
        tds = []
        for ci, v in enumerate(row):
            cls = []
            if key_col and ci == 0:
                cls.append("k")
            if ci in num_cols:
                cls.append("num")
            f = flags.get((ri, ci))
            if f:
                cls.append("flag" if f == "bad" else "flagw")
            w = f' width="{widths[ci]}"' if widths and ci < len(widths) and widths[ci] else ""
            tds.append(f'<td class="{" ".join(cls)}"{w}>{cell(v)}</td>')
        out.append(f'<tr>{"".join(tds)}</tr>')
    out.append("</table>")
    return "".join(out)


def ul(items, ordered=False):
    items = [i for i in items if i and str(i).strip()]
    if not items:
        return ""
    tag = "ol" if ordered else "ul"
    return f"<{tag}>" + "".join(f"<li>{esc(i)}</li>" for i in items) + f"</{tag}>"


def para(text):
    return f"<p>{esc(text)}</p>" if text and text.strip() else ""


def section(num, title, body):
    return f"<h2>§. {esc(title.upper())}</h2>{body}" if body.strip() else ""


def _val(rec_map, name, short=False):
    r = rec_map.get(name)
    return fmt(name, r["value"], short) if r and r["value"] not in (None, "") else None


def _latest_fy_value(app, field):
    for inst, rows in app["fy"].items():
        if field in rows and rows[field]["value"] not in (None, ""):
            return inst, rows[field]
    return None, None


def render_header(data):
    apps = data["apps"]
    names = [a["name"] for a in apps]
    entities = [a for a in apps if a["type"] not in ("Unknown", "Salaried", "Self-employed Business",
                                                     "Self-employed Professional")]
    subject = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    bits = []
    pans = [f"{a['name']}: {a['pan']}" for a in apps if a["pan"]]
    if pans:
        bits.append("PAN - " + "; ".join(pans[:4]))
    cities = Counter((a["city"], a["state"]) for a in apps if a["city"])
    if cities:
        c, s = cities.most_common(1)[0][0]
        bits.append("Location: " + ", ".join(x for x in (c, s) if x))
    if data["latest_fy"]:
        bits.append(f"Latest financial year: FY {data['latest_fy']} ({fy_to_ay(data['latest_fy'])})")
    banner = (f'<div class="meta"><b>IMPORTANT:</b> {esc(" ".join(data["stale"]))} For current underwriting, '
              'recent ITRs, audited financials and bank statements are needed.</div>') if data["stale"] else ""
    docs_line = ", ".join(f"{k} ({v})" for k, v in sorted(data["doc_types"].items(), key=lambda kv: -kv[1]))
    html = ['<h1>HOME LOAN APPLICANT DOCUMENT ANALYSIS REPORT</h1>',
            f'<div class="sub">Analysis date: {data["today"]:%d %B %Y} &nbsp;|&nbsp; '
            f'{data["n_ok"]} of {data["n_files"]} files read</div>',
            f'<div class="meta"><b>Subject:</b> {esc(subject) or NA}<br>'
            + (f'{esc(" | ".join(bits))}<br>' if bits else "")
            + (f'<b>Documents reviewed:</b> {esc(docs_line)}' if docs_line else "") + "</div>" + banner]
    return "".join(html)


def _turnover_cell(a):
    ti, t = _latest_fy_value(a, "Business Turnover")
    gi, g = _latest_fy_value(a, "GST Turnover")
    if g and (not t or gi > ti):
        return f"{fmt('GST Turnover', g['value'], True)} (FY {gi}, GST)"
    return f"{fmt('Business Turnover', t['value'], True)} (FY {ti})" if t else None


def render_exec(data, narr):
    apps = data["apps"]
    heads = ["Parameter"] + [a["name"] for a in apps]

    def row(label, getter):
        vals = [getter(a) for a in apps]
        return [label] + vals if any(v not in (None, "", NA) for v in vals) else None

    def fy_val(field, short=True):
        def _g(a):
            inst, r = _latest_fy_value(a, field)
            return f"{fmt(field, r['value'], short)} (FY {inst})" if r else None
        return _g

    rows = [r for r in [
        row("Role", lambda a: a["role"]),
        row("Type", lambda a: None if a["type"] == "Unknown" else a["type"]),
        row("PAN", lambda a: a["pan"]),
        row("Date of birth / age", lambda a: (a["dob"] + (f" ({a['age']} yrs)" if a["age"] else ""))
            if a["dob"] else None),
        row("Date of formation / start", lambda a: a["start"]),
        row("Nature of business", lambda a: a["nature"]),
        row("Registration (GSTIN / CIN)", lambda a: a["reg"]),
        row("Employer / business", lambda a: a["employer"]),
        row("Address", lambda a: a["address"] or None),
        row("Location", lambda a: ", ".join(x for x in (a["city"], a["state"]) if x) or None),
        row("Net monthly salary", lambda a: fmt("Net Monthly Salary", a["salary"], True) if a["salary"] else None),
        row("ITR form / filed on", lambda a: " | ".join(x for x in (
            (_latest_fy_value(a, "ITR Form Type")[1] or {}).get("value"),
            (_latest_fy_value(a, "ITR Filing Date")[1] or {}).get("value")) if x) or None),
        row("Turnover", _turnover_cell),
        row("Profit before tax", fy_val("Profit Before Tax")),
        row("Total taxable income", fy_val("Total Taxable Income")),
        row("Net worth", fy_val("Net Worth")),
        row("Bank accounts found", lambda a: str(len(a["bank"])) if a["bank"] else None),
    ] if r]
    body = para(narr.executive_summary)
    if rows:
        body += table(heads, rows, key_col=True)
    if narr.overall_assessment:
        body += f"<p><b>Overall assessment:</b> {esc(narr.overall_assessment)}</p>"
    return section(1, "Executive summary", body)


def render_checklist(data):
    multi = len(data["apps"]) > 1
    rows = []
    for i, c in enumerate(data["checklist"], 1):
        r = [i]
        if multi:
            r.append(c["app"]["name"])
        r += [f"{c['label']} ({c['group']})", _chip(c["status"]), c["note"] or None]
        rows.append(r)
    heads = ["#"] + (["Applicant"] if multi else []) + ["Document", "Status", "Key observations"]
    body = table(heads, rows) if rows else ""
    unread = [d for d in data["docs"] if d["status"] != "OK" or not d["items"]]
    if unread or data["skipped"]:
        urows = [[d["file"], _chip("Unreadable"), "Could not be read or no data found."] for d in unread]
        urows += [[n, _chip("Unreadable"), f"Skipped: {w}."] for n, w in data["skipped"]]
        body += "<h3>Files that could not be used</h3>" + table(["File", "Status", "Remark"], urows)
    return section(2, "Document checklist & verification status", body)


def _matrix(app, group, fields_order, flag_rows=True):
    """Fields x periods table for fy group (periods newest first, max 4)."""
    periods = list(app[group].keys())[:4]
    rows, flags = [], {}
    for name in fields_order:
        vals = [(app[group][p].get(name)) for p in periods]
        if not any(v and v["value"] not in (None, "") for v in vals):
            continue
        rows.append([name] + [fmt(name, v["value"]) if v and v["value"] not in (None, "") else None
                              for v in vals])
        for ci, v in enumerate(vals, 1):
            if v and v["flag"]:
                flags[(len(rows) - 1, ci)] = "bad" if v["flag"].startswith(("CONFLICT", "CHECK")) else "warn"
    return periods, rows, flags


def render_financials(data):
    parts = []
    all_fy_fields = {f.name for f in data["fields"] if f.group == "fy"}
    for a in data["apps"]:
        if not a["fy"]:
            continue
        d = derived(a)
        sub = []
        known = set(PL_FIELDS + TAX_FIELDS + BS_FIELDS + ["Financial Year"])
        other = [n for n in (f.name for f in data["fields"] if f.group == "fy")
                 if n not in known and n in all_fy_fields]
        for title, flist in (("Profit & loss", PL_FIELDS), ("Income tax return & audit", TAX_FIELDS),
                             ("Balance sheet", BS_FIELDS), ("Other figures", other)):
            periods, rows, flags = _matrix(a, "fy", flist)
            if title == "Profit & loss":
                extra = [("Turnover growth %", "turnover_growth"), ("Gross profit margin %", "gp_margin"),
                         ("PBT margin %", "pbt_margin"), ("PAT margin %", "pat_margin"),
                         ("GST vs books turnover diff %", "gst_diff")]
                for lab, key in extra:
                    vals = [d.get(p, {}).get(key) for p in periods]
                    if any(v is not None for v in vals):
                        rows.append([Raw(f"<i>{esc(lab)}</i>")] + [pct(v) if v is not None else None
                                                                  for v in vals])
            if title == "Balance sheet":
                extra = [("Debt / net worth (x)", "debt_networth"), ("Current ratio (x)", "current_ratio"),
                         ("Return on net worth %", "ronw"), ("Net worth growth %", "networth_growth")]
                for lab, key in extra:
                    vals = [d.get(p, {}).get(key) for p in periods]
                    if any(v is not None for v in vals):
                        rows.append([Raw(f"<i>{esc(lab)}</i>")] + [
                            (f"{v:.2f}" if key in ("debt_networth", "current_ratio") else pct(v))
                            if v is not None else None for v in vals])
            if rows:
                heads = [title] + [f"FY {p} ({fy_to_ay(p)})" for p in periods]
                sub.append(table(heads, rows, num_cols=tuple(range(1, len(heads))), flags=flags))
        if sub:
            parts.append(f"<h3>{esc(a['name'])}</h3>" + "".join(sub))
    if parts:
        parts.append('<p class="note">Figures are read from the uploaded documents. Shaded cells '
                     'conflict across documents or failed a consistency check; see the review list.</p>')
    return section(3, "Key financial highlights", "".join(parts))


def render_income_summary(data, narr):
    rows = []
    for a in data["apps"]:
        def fy_cell(field):
            inst, r = _latest_fy_value(a, field)
            return f"{fmt(field, r['value'], True)} (FY {inst})" if r else None
        sal = fy_cell("Income from Salary") or (
            fmt("Net Monthly Salary", a["salary"], True) + " / month" if a["salary"] else None)
        vals = [_turnover_cell(a), fy_cell("Business Income (PGBP)"), sal,
                fy_cell("Income from Other Sources"), fy_cell("Total Taxable Income")]
        if any(vals):
            rows.append([a["name"]] + vals)
    if not rows:
        return ""
    comb = combined_income(data)
    if len(comb) > 1:
        rows.append([Raw("<b>Combined (applicants with taxable income)</b>"), None, None, None, None,
                     Raw(f"<b>{esc(money_short(sum(v for _, _, v in comb)))}</b>")])
    body = table(["Applicant", "Turnover", "Business income", "Salary income", "Other sources",
                  "Total taxable income"], rows, num_cols=(1, 2, 3, 4, 5))
    if len(comb) > 1:
        body += ('<p class="note">Combined figure adds the latest taxable income of each applicant and '
                 'may mix different years: ' + esc("; ".join(f"{n}: FY {i}" for n, i, _ in comb)) + ".</p>")
    body += para(narr.income_commentary)
    return section(4, "Applicant-wise income summary", body)


def render_banking(data, narr):
    parts = []
    for a in data["apps"]:
        if not a["bank"]:
            continue
        cols = [(i, rec) for i, rec in a["bank"].items()
                if sum(1 for n, r in rec.items()
                       if n not in ("Bank Name", "Branch Name", "Account Type") and r["value"] not in (None, "")) >= 2]
        if not cols:
            continue
        heads = [a["name"]] + [f"A/c ..{i}" if i else "A/c" for i, _ in cols]
        rows, flags = [], {}
        for n in BANK_ROWS:
            vals = [rec.get(n) for _, rec in cols]
            if not any(v and v["value"] not in (None, "") for v in vals):
                continue
            rows.append([n] + [fmt(n, v["value"]) if v and v["value"] not in (None, "") else None
                               for v in vals])
            for ci, v in enumerate(vals, 1):
                if v and v["flag"]:
                    flags[(len(rows) - 1, ci)] = "bad" if v["flag"].startswith(("CONFLICT", "CHECK")) else "warn"
        if rows:
            parts.append(table(heads, rows, key_col=True, flags=flags))
    loans = []
    for a in data["apps"]:
        for ref, rec in {**a["loan"], **{f"card {k}": v for k, v in a["card"].items()}}.items():
            if not rec:
                continue
            loans.append([a["name"]] + [fmt(n, rec[n]["value"], True) if n in rec else None
                                        for n in LOAN_COLS])
    if loans:
        filled = [{k: v for k, v in zip(["Applicant"] + LOAN_COLS, row) if v} for row in loans]
        unique = []
        for row in sorted(filled, key=len, reverse=True):
            if not any(row.items() <= u.items() for u in unique):
                unique.append(row)
        parts.append("<h3>Existing loans / obligations found</h3>")
        for n, row in enumerate(unique, 1):
            parts.append(table([f"Loan {n}", "Detail"], [[k, v] for k, v in row.items()], key_col=True))
            raw = next((x for x in data["apps"] if x["name"] == row["Applicant"]), None)
            for rec in (raw["loan"].values() if raw else []):
                orig = next((P._num(r["value"]) for k, r in rec.items() if "original" in k.lower()), None)
                out = next((P._num(r["value"]) for k, r in rec.items() if "outstanding" in k.lower()), None)
                if orig and out and out > orig:
                    parts.append(para(f"CHECK: outstanding {money_short(out)} is more than the original loan "
                                      f"{money_short(orig)}. Verify with the lender statement."))
        if len(unique) < len(filled):
            parts.append(para("Repeated partial entries were merged. Confirm the number of loans."))
    body = "".join(parts) + para(narr.banking_commentary)
    return section(5, "Banking & obligations", body)


def render_observations(data, narr):
    body = ("<h3>Positive indicators</h3>" + ul(narr.positives)
            + "<h3>Areas requiring attention</h3>" + ul(narr.concerns)
            + ("<h3>Consistency & risk checks</h3>" + ul(data["checks"]) if data["checks"] else ""))
    flagged = [i for i in data["issues"]]
    if flagged:
        rows = [[i["holder"], i["field"], i["value"], f'{i["flag"]} | Source: {(i["source"] or "").replace("_", "_ ")}'] for i in flagged[:60]]
        body += ("<h3>Extracted values to verify manually</h3>"
                 + table(["Applicant", "Field", "Value used", "Issue and source"], rows)
                 + (f'<p class="note">{len(flagged) - 60} more not shown.</p>' if len(flagged) > 60 else ""))
    return section(6, "Key observations & risk factors", body)


def render_summary(data, narr):
    missing = defaultdict(list)
    for c in data["checklist"]:
        if c["status"] == "Missing":
            missing[c["app"]["name"]].append(c["label"])
    miss_html = ""
    if missing:
        miss_html = "<h3>Documents still required</h3>" + table(
            ["Applicant", "Missing documents"], [[n, "; ".join(v)] for n, v in missing.items()])
    score = (f'<div class="score"><b>Document completeness score: {esc(data["score"])}</b> '
             f'({data["score_pct"]}% of required document checks satisfied). '
             f'{esc(narr.completeness_rationale)}</div>')
    body = (para(narr.summary_assessment) + "<h3>Underwriting recommendations</h3>"
            + ul(narr.recommendations, ordered=True) + miss_html + score)
    return section(7, "Summary assessment & underwriting recommendations", body)


STD_TYPES = {"Bank Statement", "Balance Sheet", "ITR Acknowledgement", "ITR", "Tax Computation", "Tax Audit",
             "Salary Slip", "Form 16"}


def render_other_docs(data):
    rows = [[d["file"], d["doc_type"] or None, d["holder"] or None, d["summary"]]
            for d in data["docs"] if d["status"] == "OK" and (d.get("summary") or "").strip()
            and d["doc_type"] not in STD_TYPES]
    return section(8, "Other documents received",
                   table(["File", "Type", "Assigned to", "Key terms"], rows)) if rows else ""


def render_people(data):
    ppl = data.get("people") or []
    if len(ppl) < 2:
        return ""
    rows = [[p["name"], p["pan"], p["dob"], p["files"],
             "Included as applicant" if p["kept"] else "Excluded: " + p["why"]] for p in ppl]
    return section(10, "People identified in the documents",
                   table(["Name", "PAN", "Date of birth", "Source file(s)", "Decision"], rows)
                   + '<p class="note">If a person is wrongly included or excluded, change it in the app '
                     "(Adjust who is treated as an applicant) and rebuild the report.</p>")


def render_property(data):
    if not data["common"]:
        return ""
    rows = [[r["field"].name,
             money_short(P._num(r["value"])) if r["field"].name in ("Loan Requested", "Agreement / Sale Consideration")
             and P._num(r["value"]) is not None else fmt(r["field"].name, r["value"]),
             r["source"]] for r in data["common"]]
    return section(9, "Property & loan request details found",
                   table(["Field", "Value", "Source"], rows, key_col=True))


def render_appendix(data, for_pdf=False):
    rows = [[d["file"], d["doc_type"] or None, d["holder"] or None,
             (_chip("Present") if d["status"] == "OK" and d["items"] else _chip("Unreadable")),
             len(d["items"])] for d in data["docs"]]
    t = table(["File", "Document type", "Assigned to", "Read", "Values"], rows)
    if for_pdf:
        return f"<h2>APPENDIX: FILES PROCESSED</h2>{t}"
    return f"<details><summary><b>Appendix: files processed</b></summary>{t}</details>"


# ------------------------------------------------------------------ home loan file review (sir's template)
def render_file_review(data):
    apps, today = data["apps"], data["today"]
    if not apps:
        return ""
    start = today.year - (1 if today.month >= 4 else 2)      # last completed financial year
    years = [f"{y}-{str(y + 1)[2:]}" for y in (start, start - 1, start - 2)]

    def extra(a, field):
        for r in data["resolved"]:
            if r["holder"] == a["name"] and r["field"].name == field and r["value"] not in (None, ""):
                return r["value"]
        return None

    def grid(items, group=None, total=False):
        """One column per applicant, four per table as in the template."""
        group = apps if group is None else group
        html = ""
        for i in range(0, len(group), 4):
            part = group[i:i + 4]
            heads = ["Item"] + ["Applicant" if a is apps[0] else f"Co-Applicant {apps.index(a)}" for a in part]
            rows = [["Name"] + [a["name"] for a in part]]
            rows += [[label] + [get(a) for a in part] for label, get in items]
            html += table(heads, rows, key_col=True)
        return html

    def fy(field, year, is_money=True):
        def get(a):
            v = P._find(a["fy"].get(year, {}), field)
            return money(v) if v is not None and is_money else v
        return get

    def per_year(label, field):
        return [(f"{label} FY {y}", fy(field, y)) for y in years]

    def docs_status(a, words):
        found = [f'{c["label"]}: {c["status"]}' for c in data["checklist"]
                 if c["app"]["id"] == a["id"] and words in c["label"]]
        return "; ".join(found) or None

    def aadhaar(a):
        digits = re.sub(r"\s", "", str(extra(a, "Aadhaar Number / Reference") or ""))
        return "XXXX XXXX " + digits[-4:] if len(digits) >= 4 else None

    details = grid([
        ("Identity Proof KYC", lambda a: docs_status(a, "Identity") or docs_status(a, "PAN")),
        ("Address Proof KYC", lambda a: docs_status(a, "Address")),
        ("Type", lambda a: a["type"]), ("PAN No", lambda a: a["pan"]), ("Aadhaar No", aadhaar),
        ("GST No", lambda a: a["reg"] if re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]{3}", str(a["reg"] or "")) else None), ("Registered Address", lambda a: a["address"]),
        ("Other Address", lambda a: extra(a, "Permanent Address Line 1") or extra(a, "Employer Address")),
        ("Date of Birth / Incorporation", lambda a: a["dob"] or a["start"]),
        ("Mobile Number", lambda a: a["mobile"]), ("Email ID", lambda a: a["email"]),
        ("Other Phone", lambda a: extra(a, "Alternate Mobile Number"))])

    itr = grid(per_year("Total Income", "total taxable income") + per_year("Total Tax Payable", "total tax liability"))

    firms = [a for a in apps if a["type"] not in ("Unknown", "Salaried", "Self-employed Business",
                                                  "Self-employed Professional")]
    fin = grid([(f"Total Income FY {y}", lambda a, y=y: money(P._turnover(a["fy"].get(y, {})))
                 if P._turnover(a["fy"].get(y, {})) is not None else None) for y in years]
               + per_year("Total PAT", "profit after tax")
               + [(f"Total Free Cash FY {y}", lambda a: None) for y in years]
               + per_year("Net worth", "net worth")
               + per_year("Total Borrowings", "total borrowing"), firms) if firms else ""

    def bank_value(rec, name):
        return P._num((rec.get(name) or {}).get("value"))

    def months(rec):
        try:
            d1, d2 = (dt.date.fromisoformat(str(rec[k]["value"])[:10])
                      for k in ("Statement Period From", "Statement Period To"))
            return max((d2 - d1).days / 30.44, 1)
        except (KeyError, ValueError):
            return None

    bank_rows = []
    for a in apps:
        for acct, rec in a["bank"].items():
            m = months(rec)
            cr, dr = bank_value(rec, "Total Credit Amount"), bank_value(rec, "Total Debit Amount")
            bal = bank_value(rec, "Average Monthly Balance")
            info = ", ".join(x for x in (str(acct), _val(rec, "Bank Name"), _val(rec, "Branch Name")) if x)
            period = " to ".join(x for x in (_val(rec, "Statement Period From"), _val(rec, "Statement Period To")) if x)
            show = lambda v: money(v) if v is not None else None
            bank_rows.append([a["name"], info, period or None, show(cr), show(dr),
                              show(round(cr / m) if cr is not None and m else None),
                              show(round(dr / m) if dr is not None and m else None), show(bal), None])
    # split into two tables so that nothing is cut off in the PDF
    bank = (table(["Name", "Account, bank, branch", "Period", "Total deposits", "Total withdrawals"],
                  [r[:5] for r in bank_rows])
            + table(["Name", "Account", "Avg monthly deposits", "Avg monthly withdrawals",
                     "Avg monthly balance", "Recurring withdrawals"],
                    [r[:2] + r[5:] for r in bank_rows])) if bank_rows else para("No bank statements found.")

    def monthly_income(a):
        for year in sorted(a["fy"], reverse=True):
            inc = P._find(a["fy"][year], "total taxable income")
            tax = P._find(a["fy"][year], "total tax liability")
            if re.fullmatch(r"\d{4}-\d{2}", str(year)) and inc is not None and tax is not None:
                return f"{money(round((inc - tax) / 12))} (FY {year})"
        return None

    blank = lambda a: None
    eligibility = grid([
        ("Net salary / income after deductions (monthly)", monthly_income),
        ("Other regular income", blank), ("Total monthly income", monthly_income),
        ("Living expenses", blank),
        ("Existing loan repayments", lambda a: extra(a, "Existing EMI Obligations")),
        ("Total monthly outgoings", blank), ("Disposable income", blank),
        ("Proposed EMI", blank), ("Debt service ratio (%)", blank)])
    eligibility += para("Income is an estimate: (taxable income less tax) / 12. No combined total is shown, "
                        "as partners' income may already include pay from the firm.")

    pending = [[a["name"], "; ".join(f'{c["label"]} ({c["status"]})' for c in data["checklist"]
                                     if c["app"]["id"] == a["id"] and c["status"] in ("Missing", "Partial"))
                or "None"] for a in apps]
    n_conflict = sum(i["kind"] == "CONFLICT" for i in data["issues"])
    summary = (f"{len(apps)} applicant(s); {data['n_ok']} of {data['n_files']} files read. "
               f"Document completeness is {data['score']} ({data['score_pct']}%). "
               f"{n_conflict} field(s) have conflicting values.")

    common = {r["field"].name: r["value"] for r in data.get("common", [])}
    asked = P._num(common.get("Loan Requested"))
    lenders = sorted({str(r["value"]) for a in apps for rec in a.get("loan", {}).values()
                      for k, r in rec.items() if k.startswith("Lender") and r["value"]})
    no_income = [a["name"] for a in apps if not monthly_income(a)]
    summary += " Applicants: " + ", ".join(f'{a["name"]} ({a["type"]})' for a in apps) + "."
    if asked:
        summary += f" Loan requested: {money_short(asked)} ({common.get('Loan Product') or 'product not stated'})."
    if common.get("Building / Project Name"):
        summary += f" Property / project: {common['Building / Project Name']}."
    if lenders:
        summary += f" Existing lenders found: {', '.join(lenders)}."
    if no_income:
        summary += f" Repayment capacity cannot be assessed for: {', '.join(no_income)}."

    def short(flag):
        text = re.sub(r" \([^()]*(\([^()]*\))?[^()]*\.(pdf|jpe?g|png)\)", "", str(flag), flags=re.I)
        return text if len(text) <= 160 else text[:157] + "..."

    order = [a["name"] for a in apps]
    diffs = [[i["holder"], i["field"], short(i["flag"])] for i in
             sorted(data["issues"], key=lambda i: order.index(i["holder"]) if i["holder"] in order else len(order))]

    return "".join([
        section(0, "File review",
                table(["Item", "Detail"], [["DSA Name", ""], ["DSA Code Number", ""], ["File Number", ""],
                                           ["Applicant Name", apps[0]["name"]],
                                           ["Date of Review", f"{today:%d %B %Y}"]], key_col=True)
                + para(summary)),
        section(0, "Applicant and co-applicant summary", details),
        section(0, "ITR assessment", itr),
        section(0, "Financial statement assessment (non-individuals)", fin),
        section(0, "Bank statement assessment", bank),
        section(0, "Initial eligibility", eligibility),
        section(0, "Pending / incomplete documents", table(["Applicant", "Documents"], pending, key_col=True)),
        section(0, "Discrepancies in documents or data",
                table(["Applicant", "Field", "Issue"], diffs) if diffs else para("None found."))])


def render_html(data, narr, for_pdf=False, source_note=""):
    body = "".join([
        render_header(data),
        render_exec(data, narr),
        render_checklist(data),
        render_financials(data),
        render_income_summary(data, narr),
        render_banking(data, narr),
        render_observations(data, narr),
        render_summary(data, narr),
        render_file_review(data),
        render_other_docs(data),
        render_property(data),
        render_people(data),
        render_appendix(data, for_pdf),
        f'<div class="foot">Generated: {data["today"]:%d %B %Y} &nbsp;|&nbsp; For internal assessment use only. '
        f'Figures come from the uploaded documents; verify against originals. Report engine v7 (2026-12-12).'
        f'{(" " + esc(source_note)) if source_note else ""}</div>'])
    _n = iter(range(1, 100))
    body = re.sub(r"<h2>§\.", lambda m: f"<h2>{next(_n)}.", body)
    doc = (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>Home Loan Applicant Document '
           f'Analysis Report</title><style>{CSS_PDF if for_pdf else CSS}</style></head><body><div class="page">{body}</div></body></html>')
    return doc


# ------------------------------------------------------------------ PDF
def html_to_pdf(html_str):
    """HTML -> PDF with PyMuPDF (already a dependency). Returns bytes."""
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf
    story = pymupdf.Story(html=html_str)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (34, 34, -34, -52)
    more = 1
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()
    doc = pymupdf.open(stream=buf.getvalue(), filetype="pdf")
    n = len(doc)
    for i, page in enumerate(doc, 1):                       # page numbers
        page.insert_text((mediabox.width / 2 - 30, mediabox.height - 20), f"Page {i} of {n}",
                         fontsize=8, color=(0.4, 0.42, 0.48))
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out


# ------------------------------------------------------------------ entry point
_SCRUB = [(r"\s+(?:in|from|within)\s+the\s+(?:provided\s+)?facts(?:\s+block)?", " in the file"),
          (r"\b(?:the\s+)?(?:provided\s+)?facts\s+block\b", "the file"), (r"\bprovided facts\b", "the file"),
          (r"\bJSON\b", "data")]


def _clean_text(s):
    for p, r in _SCRUB:
        s = re.sub(p, r, s, flags=re.I)
    return s


def _clean_narrative(n):
    d = n.model_dump()
    for k, v in d.items():
        d[k] = [re.sub(r"^\s*\d+[.)]\s*", "", _clean_text(x)) for x in v] if isinstance(v, list) else _clean_text(v)
    return Narrative(**d)


def build_report(result, docs, fields, skipped, api_key=None, model=None, use_ai=True,
                 include=None, exclude=None):
    """Main entry. Returns dict(html, pdf, narrative_source, error, stats)."""
    import copy
    result, docs = copy.deepcopy(result), copy.deepcopy(docs)   # rebuilding must not change the originals
    data = collect(result, docs, fields, skipped, include=include, exclude=exclude)
    narr, err, source = None, "", "rule-based"
    if use_ai and api_key and model and data["apps"]:
        narr, err = write_narrative(data, api_key, model)
        source = "AI-written" if narr else "rule-based"
    if narr is None:
        narr = fallback_narrative(data)
    narr = _clean_narrative(narr)
    note = "Narrative: " + source + "." if source else ""
    html_web = render_html(data, narr, for_pdf=False, source_note=note)
    html_pdf = render_html(data, narr, for_pdf=True, source_note=note)
    try:
        pdf = html_to_pdf(html_pdf)
    except Exception as e:                                   # PDF is a bonus; never lose the web page
        pdf, err = None, (err + f" PDF failed: {e}").strip()
    return dict(html=html_web, pdf=pdf, narrative_source=source, error=err, people=data["people"],
                stats=dict(files=data["n_files"], failed=data["n_failed"],
                           flags=len(data["issues"]), score=data["score"],
                           applicants=len(data["apps"])))