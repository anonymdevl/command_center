"""The platform end to end, against a fake ERPNext:

    .venv-platform/bin/python manage.py test insights

A fake ERPNext answers the platform's API reads with plausible rows for whatever fields
it is asked for (and the parents it names), so what is under test is the whole data
path on the platform's own database: registering a business (its secret stored
encrypted), the full load of every fact (bulk writes, purges, watermarks), the figures'
cross-checks, an incremental reload, and the screens' calls through the web layer with
a signed-in manager. What it cannot test is a real ERPNext's answers -- those are
checked on the server against Gigmann's live site.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import random
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, SimpleTestCase, TransactionTestCase

TODAY = dt.date.today()
N = 60
# The department screens: every figure, panel and finding on them is the business's own.
DEPARTMENT_VIEWS = ("sales", "proc", "inv", "eng", "cx", "fin", "hr")


class _R:
    def __init__(self, status, body):
        self.status_code, self._body, self.ok, self.headers = status, body, 200 <= status < 300, {}
        self.text = json.dumps(body)

    def json(self):
        return self._body


def _value(field: str, i: int, doctype: str):
    rnd = random.Random(f"{doctype}:{field}:{i}")
    f = field.lower()
    if f in ("name",):
        return f"{''.join(w[0] for w in doctype.split())}-{i:05d}"
    if f in ("modified", "creation"):
        return (dt.datetime.now() - dt.timedelta(days=rnd.randint(0, 300))).strftime("%Y-%m-%d %H:%M:%S.%f")
    if f == "docstatus":
        return 1
    if f in ("resolution_by", "response_by", "last_active", "last_login"):
        return (dt.datetime.now() - dt.timedelta(days=rnd.randint(-20, 200))).strftime("%Y-%m-%d %H:%M:%S")
    if "date" in f or "deadline" in f or f in ("exp_end_date", "completed_on", "opening_date",
                                                "completion_by"):
        return str(TODAY - dt.timedelta(days=rnd.randint(-30, 300)))
    if f in ("is_stock_item",):
        return 1
    if f.endswith("exchange_rate") or f == "conversion_factor":
        return 1.0
    if f in ("sales_order", "against_sales_order"):
        return f"SO-{rnd.randint(0, N - 1):05d}"
    if f == "purchase_order":
        return f"PO-{rnd.randint(0, N - 1):05d}"
    if f.startswith(("is_", "has_")) or f in ("enabled", "disabled", "is_return"):
        return 0
    if f.startswith("per_"):
        return rnd.choice([0, 50, 100])
    if any(k in f for k in ("amount", "total", "value", "rate", "qty", "outstanding",
                            "paid", "allocated", "cost", "price", "valuation")):
        return round(rnd.uniform(100, 20000), 2)
    if f in ("status",):
        return rnd.choice({"Sales Invoice": ["Unpaid", "Overdue", "Paid"],
                           "Purchase Invoice": ["Unpaid", "Overdue", "Paid"],
                           "Sales Order": ["To Deliver and Bill", "To Bill", "Completed"],
                           "Task": ["Open", "Working", "Completed", "Overdue"],
                           "Issue": ["Open", "Replied", "Closed"],
                           "Employee": ["Active"]}.get(doctype, ["Open"]))
    if f in ("customer", "party") or "customer" in f:
        return rnd.choice(["Ubuntu Ltd", "Ejura Clinic", "Korle Bu", "Ridge Hospital"])
    if "supplier" in f:
        return rnd.choice(["Min-Medical", "CT Consult", "Chunjee"])
    if "item" in f:
        return rnd.choice(["ITM-001", "ITM-002", "ITM-003"])
    if "warehouse" in f:
        return rnd.choice(["Stores - GMS", "Kumasi - GMS"])
    if f in ("company",):
        return "Test Medical Ltd"
    if "currency" in f:
        return "GHS"
    if f in ("party_type",):
        return "Customer"
    if f in ("payment_type",):
        return "Receive"
    if f in ("reference_doctype", "against_doctype"):
        return "Sales Invoice"
    if f in ("reference_name", "against_name"):
        return f"SI-{rnd.randint(0, N - 1):05d}"
    if "user" in f or "owner" in f or "email" in f or f == "assigned_to" or f == "_assign":
        return "clerk@test.com"
    if f in ("priority",):
        return rnd.choice(["Low", "Medium", "High"])
    if f.endswith("_days") or f in ("days",):
        return rnd.randint(0, 120)
    return f"{field}-{rnd.randint(1, 5)}"


# The fake's ledger, so the ledger balances, their explanation and the matched ageing are
# exercised on numbers that mean something: per party and kind of entry, (debit, credit).
# Ridge Hospital paid more than it was billed and is in credit.
LEDGER = {
    ("Customer", "Ubuntu Ltd"): {"Sales Invoice": (90000, 2000), "Payment Entry": (0, 61000),
                                 "Journal Entry": (5000, 1000)},
    ("Customer", "Ejura Clinic"): {"Sales Invoice": (40000, 0), "Payment Entry": (0, 15000)},
    ("Customer", "Korle Bu"): {"Sales Invoice": (25000, 0), "Journal Entry": (7000, 0)},
    ("Customer", "Ridge Hospital"): {"Sales Invoice": (10000, 0), "Payment Entry": (0, 13000)},
    ("Supplier", "Min-Medical"): {"Purchase Invoice": (0, 70000), "Payment Entry": (52000, 0),
                                  "Journal Entry": (0, 3000)},
    ("Supplier", "CT Consult"): {"Purchase Invoice": (0, 12000), "Payment Entry": (12000, 0)},
}
# Payments never matched (party_type, party, payment_type, amount), and journal lines
# (party_type, party, debit, credit, reference_type).
UNMATCHED = [("Customer", "Ubuntu Ltd", "Receive", 20000), ("Customer", "Ridge Hospital", "Receive", 3000),
             ("Supplier", "Min-Medical", "Pay", 30000)]
JOURNALS = [("Customer", "Ubuntu Ltd", 5000, 0, None), ("Customer", "Ubuntu Ltd", 0, 1000, None),
            ("Customer", "Korle Bu", 7000, 0, None), ("Supplier", "Min-Medical", 0, 3000, None)]


# The fake's chart of accounts and its four financial statements, shaped as ERPNext 14
# answers frappe.desk.query_report.run (checked against Gigmann's live site, 15 Nov 2026):
# account rows with parent_account, indent, account_type, is_group and one key per period;
# each side's total row (no indent); a blank row; the profit or provisional line quoted.
# Per month: income 12,000 (sales 10,000, services 2,000), cost of goods 7,000 (purchases
# 6,000; freight 1,000, an expense account inside the cost-of-goods group), other expenses
# 3,000 -- gross profit 5,000, net profit 2,000. A year earlier every flow is 80% of that.
CHART = [  # account, parent, root type, account type, is group, per month or balances
    ("Income - TML", "", "Income", "", 1, None),
    ("Sales - TML", "Income - TML", "Income", "Income Account", 0, 10000),
    ("Service Income - TML", "Income - TML", "Income", "Income Account", 0, 2000),
    ("Expenses - TML", "", "Expense", "", 1, None),
    ("Cost of Goods Sold - TML", "Expenses - TML", "Expense", "Cost of Goods Sold", 1, None),
    ("Purchases - TML", "Cost of Goods Sold - TML", "Expense", "Cost of Goods Sold", 0, 6000),
    ("Freight - TML", "Cost of Goods Sold - TML", "Expense", "Expense Account", 0, 1000),
    ("Indirect Expenses - TML", "Expenses - TML", "Expense", "", 1, None),
    ("Salaries - TML", "Indirect Expenses - TML", "Expense", "Expense Account", 0, 2500),
    ("Rent - TML", "Indirect Expenses - TML", "Expense", "Expense Account", 0, 500),
    # balances: (as at the last period, as at the earlier ones)
    ("Application of Funds (Assets) - TML", "", "Asset", "", 1, None),
    ("Current Assets - TML", "Application of Funds (Assets) - TML", "Asset", "", 1, None),
    ("Debtors - TML", "Current Assets - TML", "Asset", "Receivable", 0, (30000, 30000)),
    ("Bank - TML", "Current Assets - TML", "Asset", "Bank", 0, (20000, 18000)),
    ("Stock In Hand - TML", "Current Assets - TML", "Asset", "Stock", 0, (10000, 10000)),
    ("Fixed Assets - TML", "Application of Funds (Assets) - TML", "Asset", "", 1, None),
    ("Equipment - TML", "Fixed Assets - TML", "Asset", "Fixed Asset", 0, (40000, 40000)),
    ("Source of Funds (Liabilities) - TML", "", "Liability", "", 1, None),
    ("Current Liabilities - TML", "Source of Funds (Liabilities) - TML", "Liability", "", 1, None),
    ("Creditors - TML", "Current Liabilities - TML", "Liability", "Payable", 0, (25000, 23000)),
    ("Long Term Loans - TML", "Source of Funds (Liabilities) - TML", "Liability", "", 0, (15000, 15000)),
    ("Equity - TML", "", "Equity", "", 1, None),
    ("Capital Stock - TML", "Equity - TML", "Equity", "Equity", 0, (50000, 50000)),
]
PROVISIONAL = 10000  # assets 100,000 = liabilities 40,000 + equity 50,000 + 10,000
FS_SCRIPT = ('frappe.require("assets/erpnext/js/financial_statements.js", function() {\n'
             '  frappe.query_reports["X"] = $.extend({}, erpnext.financial_statements);\n'
             '  frappe.query_reports["X"]["filters"].push({"fieldname": "include_default_book_entries",'
             ' "fieldtype": "Check", "default": 1});\n});')
TB_SCRIPT = ("frappe.query_reports['Trial Balance'] = {filters: [" + ", ".join(
    f'{{"fieldname": "{f}"}}' for f in (
        "company", "fiscal_year", "from_date", "to_date", "cost_center", "project", "finance_book",
        "presentation_currency", "with_period_closing_entry", "show_zero_values",
        "show_unclosed_fy_pl_balances", "include_default_book_entries", "show_net_values")) + "]}")


def _month_keys(a: dt.date, b: dt.date, periodicity: str):
    """ERPNext's period columns for a date range: (fieldname, label, months in it)."""
    months = []
    d = a.replace(day=1)
    while d <= b:
        months.append(d)
        d = (d + dt.timedelta(days=32)).replace(day=1)
    if periodicity == "Monthly":
        return [(m.strftime("%b_%Y").lower(), m.strftime("%b %Y"), 1) for m in months]
    return [(b.strftime("%b_%Y").lower(), str(b.year), len(months))]


def fake_statement(report: str, f: dict) -> dict:
    if report == "Trial Balance":
        return _fake_tb(f)
    a = dt.date.fromisoformat(f.get("period_start_date"))
    b = dt.date.fromisoformat(f.get("period_end_date"))
    cols = _month_keys(a, b, f.get("periodicity") or "Yearly")
    scale = 0.8 if b.year < TODAY.year else 1.0
    columns = [{"fieldname": "account", "label": "Account", "fieldtype": "Link"},
               {"fieldname": "currency", "label": "Currency", "fieldtype": "Link", "hidden": 1}] + [
        {"fieldname": k, "label": lab, "fieldtype": "Currency"} for k, lab, _ in cols]
    if report == "Cash Flow":
        return {"columns": columns, "result": _fake_cf(cols, scale), "message": None}
    balance = report == "Balance Sheet"
    sides = ("Asset", "Liability", "Equity") if balance else ("Income", "Expense")
    by = {name: (parent, rt, at, g, v) for name, parent, rt, at, g, v in CHART}

    def amount(name, i):
        parent, rt, at, g, v = by[name]
        if g:
            return sum(amount(c, i) for c, (p, *_r) in by.items() if p == name)
        if balance:
            return v[0] if i == len(cols) - 1 else v[1]
        return v * cols[i][2] * scale

    def depth(name):
        return 0 if not by[name][0] else 1 + depth(by[name][0])
    out = []
    for side in sides:
        names = [n for n, (p, rt, *_r) in by.items() if rt == side]
        for n in names:
            parent, rt, at, g, v = by[n]
            row = {"account": n, "parent_account": parent, "indent": depth(n),
                   "account_name": n.rsplit(" - ", 1)[0], "account_type": at, "is_group": g,
                   "include_in_gross": 0, "currency": "GHS", "opening_balance": 0, "has_value": True}
            for i, (k, _l, _m) in enumerate(cols):
                row[k] = amount(n, i)
            # ERPNext's own "total" adds the periods, which means nothing on a balance sheet
            row["total"] = sum(row[k] for k, _l, _m in cols)
            out.append(row)
        label = f"Total {side} ({'Debit' if side in ('Asset', 'Expense') else 'Credit'})"
        tot = {"account_name": label, "account": label, "currency": "GHS"}
        for i, (k, _l, _m) in enumerate(cols):
            tot[k] = sum(amount(r, i) for r in names if not by[r][0])
        out += [tot, {}]
    last = {"currency": "GHS", "warn_if_negative": True}
    name = "'Provisional Profit / Loss (Credit)'" if balance else "'Profit for the year'"
    last.update(account_name=name, account=name)
    for i, (k, _l, _m) in enumerate(cols):
        last[k] = PROVISIONAL if balance else amount("Income - TML", i) - amount("Expenses - TML", i)
    out.append(last)
    return {"columns": columns, "result": out, "message": None, "report_summary": [],
            "add_total_row": 0}


def _fake_cf(cols, scale):
    """ERPNext 14's own cash flow: a header per section, its lines, a quoted total."""
    out = []
    lines = {"Operations": [("'Profit for the year'", 2000), ("Net Change in Accounts Receivable", -1000)],
             "Investing": [("Net Change in Fixed Asset", -3000)],
             "Financing": [("Net Change in Equity", 500)]}
    for section, items in lines.items():
        head = f"Cash Flow from {section}"
        out.append({"account_name": head, "parent_account": None, "indent": 0.0, "account": head})
        total = {"account_name": f"'Net Cash from {section}'", "account": f"'Net Cash from {section}'",
                 "currency": "GHS"}
        for label, per in items:
            row = {"account_name": label, "account": label, "indent": 1, "parent_account": head,
                   "currency": "GHS", "total": -123}  # a wrong own total: never read
            for k, _l, m in cols:
                row[k] = per * m * scale
                total[k] = total.get(k, 0) + row[k]
            out.append(row)
        out += [total, {}]
    change = {"account_name": "'Net Change in Cash'", "account": "'Net Change in Cash'", "currency": "GHS"}
    for k, _l, m in cols:
        change[k] = -1500 * m * scale
    return out + [change, {}]


def _fake_tb(f):
    """Balanced: opening 98,000 a side; the period's 12,000 a month of income against 10,000
    of expenses, through the bank."""
    m = len(_month_keys(dt.date.fromisoformat(f["from_date"]), dt.date.fromisoformat(f["to_date"]),
                        "Monthly"))
    K = ("opening_debit", "opening_credit", "debit", "credit", "closing_debit", "closing_credit")
    rows = []
    for name, parent, indent, v in (
            ("Application of Funds (Assets) - TML", None, 0, (98000, 0, 12000 * m, 10000 * m, 98000 + 2000 * m, 0)),
            ("Bank - TML", "Application of Funds (Assets) - TML", 1, (98000, 0, 12000 * m, 10000 * m, 98000 + 2000 * m, 0)),
            ("Source of Funds (Liabilities) - TML", None, 0, (0, 38000, 0, 0, 0, 38000)),
            ("Creditors - TML", "Source of Funds (Liabilities) - TML", 1, (0, 38000, 0, 0, 0, 38000)),
            ("Equity - TML", None, 0, (0, 60000, 0, 0, 0, 60000)),
            ("Capital Stock - TML", "Equity - TML", 1, (0, 60000, 0, 0, 0, 60000)),
            ("Income - TML", None, 0, (0, 0, 0, 12000 * m, 0, 12000 * m)),
            ("Sales - TML", "Income - TML", 1, (0, 0, 0, 12000 * m, 0, 12000 * m)),
            ("Expenses - TML", None, 0, (0, 0, 10000 * m, 0, 10000 * m, 0)),
            ("Salaries - TML", "Expenses - TML", 1, (0, 0, 10000 * m, 0, 10000 * m, 0))):
        rows.append({"account": name, "parent_account": parent, "indent": indent,
                     "account_name": name.rsplit(" - ", 1)[0], "currency": "GHS",
                     "has_value": True, **dict(zip(K, v))})
    total = {"account": "'Total'", "account_name": "'Total'", "parent_account": None, "indent": 0,
             "warn_if_negative": True, "currency": "GHS",
             **{k: sum(r[k] for r in rows if r["indent"] == 0) for k in K}}
    return {"columns": [{"fieldname": k, "label": k, "fieldtype": "Currency"} for k in K],
            "result": rows + [{}, total], "message": None}


def _wanted(filters, field, value) -> bool:
    rule = (filters or {}).get(field) if isinstance(filters, dict) else None
    if rule is None:
        return True
    if isinstance(rule, list) and rule and rule[0] in ("in", "not in"):
        return (value in rule[1]) == (rule[0] == "in")
    return value == rule


class FakeERPNext:
    """GET/POST /api/method/frappe.client.* and the few others the platform calls."""

    def __init__(self, hr=None):
        self.calls = []
        # People and leave (api/people.py): with an HR set (hr_dataset), the HR doctypes
        # are answered from it -- filtered, paged and counted as ERPNext would -- and
        # every read of them is kept in hr_reads as (doctype, fields).
        self.hr = hr
        self.hr_reads = []
        self.reports = []
        self.fiscal_years = True
        # The books were last closed five months ago, so the profit and loss since then
        # (2,000 a month) is the balance sheet's provisional 10,000 (statements.py checks
        # the one against the other). [] for books never closed.
        self.closings = None

    def __call__(self, method_name):
        def call(url, headers=None, params=None, data=None, json=None, timeout=None):
            body = json if json is not None else (data if data is not None else params) or {}
            m = url.split("/api/method/", 1)[1]
            self.calls.append(m)
            return self.answer(m, body)
        return call

    # v16's separate apps (Helpdesk, Frappe CRM) are not installed on this business: their
    # doctypes are answered as a site without them answers, "DocType ... not found".
    ABSENT = ("HD Ticket", "CRM Lead", "CRM Deal")

    def answer(self, m, p):
        if p.get("doctype") in self.ABSENT and m.startswith("frappe.client."):
            return _R(404, {"message": f"DocType {p.get('doctype')} not found"})
        if m == "frappe.desk.query_report.get_script":
            name = p.get("report_name")
            return _R(200, {"message": {"script": TB_SCRIPT if name == "Trial Balance" else FS_SCRIPT,
                                        "filters": []}})
        if m == "frappe.desk.query_report.run":
            f = p.get("filters") or {}
            f = json.loads(f) if isinstance(f, str) else f
            self.reports.append((p.get("report_name"), f))
            return _R(200, {"message": fake_statement(p.get("report_name"), f)})
        if m == "frappe.auth.get_logged_user":
            return _R(200, {"message": "reader@test.com"})
        if self.hr is not None and p.get("doctype") in HR_DOCTYPES and m in (
                "frappe.client.get_count", "frappe.client.get_list"):
            return self.hr_answer(m, p)
        if m == "frappe.client.get_count":
            return _R(200, {"message": N})
        if m in ("frappe.client.get_list",):
            return _R(200, {"message": self.rows(p)})
        if m == "frappe.desk.form.load.getdoctype":
            doc = {"name": p.get("doctype"), "fields": []}
            if p.get("doctype") == "Version":
                # ERPNext's own rules for the change log: System Manager reads, nobody deletes
                doc["permissions"] = [{"role": "System Manager", "read": 1, "delete": 0}]
            return _R(200, {"docs": [doc]})
        return _R(200, {"message": {}})

    def ledger(self, doctype, fields, filters, group_by, start, n):
        """The ledger, the unmatched payments and the journal lines, from LEDGER above:
        grouped sums for the General Ledger, plain rows for the rest."""
        if doctype == "GL Entry":
            groups = [g.strip() for g in (group_by or "").split(",") if g.strip()]
            sums = {}
            for (pt, party), kinds in LEDGER.items():
                if not _wanted(filters, "party_type", pt):
                    continue
                for vt, (d, c) in kinds.items():
                    row = {"party_type": pt, "party": party, "voucher_type": vt, "docstatus": 1}
                    key = tuple(row[g] for g in groups)
                    got = sums.setdefault(key, {g: row[g] for g in groups} | {"d": 0, "c": 0})
                    got["d"] += d
                    got["c"] += c
            out = []
            for got in sums.values():
                row = {g: got[g] for g in groups}
                for f in fields:
                    m = re.match(r"\s*sum\((debit|credit)\)\s+as\s+(\w+)", str(f))
                    if m:
                        row[m.group(2)] = got["d" if m.group(1) == "debit" else "c"]
                out.append(row)
            return out
        if doctype == "Payment Entry":
            rows = [{"name": f"PE-U-{i:03d}", "party_type": pt, "party": party, "payment_type": ptype,
                     "posting_date": str(TODAY - dt.timedelta(days=40 + 10 * i)),
                     "unallocated_amount": amt, "source_exchange_rate": 1, "target_exchange_rate": 1,
                     "docstatus": 1}
                    for i, (pt, party, ptype, amt) in enumerate(UNMATCHED)
                    if _wanted(filters, "party_type", pt) and _wanted(filters, "payment_type", ptype)]
            if group_by:
                return [{"docstatus": 1, **{re.split(r"\s+as\s+", f)[-1]: sum(
                    r["unallocated_amount"] for r in rows) for f in fields if " as " in str(f)}}]
            return rows[start:start + n]
        rows = [{"name": f"JEA-{i:03d}", "parent": f"JE-{i:03d}", "party_type": pt, "party": party,
                 "debit": d, "credit": c, "reference_type": ref, "reference_name": None}
                for i, (pt, party, d, c, ref) in enumerate(JOURNALS)
                if _wanted(filters, "party_type", pt)]
        return rows[start:start + n]

    def rows(self, p):
        doctype = p.get("doctype")
        fields = p.get("fields") or ["name"]
        fields = json.loads(fields) if isinstance(fields, str) else fields
        filters = p.get("filters") or {}
        filters = json.loads(filters) if isinstance(filters, str) else filters
        start = int(p.get("limit_start") or 0)
        n = int(p.get("limit_page_length") or 20)
        if isinstance(filters, dict) and (
                (doctype == "GL Entry" and "party_type" in str(p.get("group_by") or ""))
                or (doctype == "Payment Entry" and "unallocated_amount" in filters)
                or doctype == "Journal Entry Account"):
            return self.ledger(doctype, fields, filters, p.get("group_by"), start, n)
        if doctype == "Company":
            return [{"name": "Test Medical Ltd", "default_currency": "GHS"}][:n]
        if doctype == "Period Closing Voucher":
            if self.closings is not None:
                return self.closings[:n]
            m = TODAY.replace(day=1)
            for _ in range(4):
                m = (m - dt.timedelta(days=1)).replace(day=1)
            return [{"posting_date": str(m - dt.timedelta(days=1))}][:n]
        if doctype == "Fiscal Year":
            return [{"name": str(y), "year_start_date": f"{y}-01-01", "year_end_date": f"{y}-12-31"}
                    for y in range(TODAY.year - 3, TODAY.year + 1)] if self.fiscal_years else []
        if doctype == "Account" and "root_type" in fields:
            return [{"name": a, "parent_account": p or None, "root_type": rt, "account_type": at,
                     "is_group": g} for a, p, rt, at, g, _v in CHART][start:start + n]
        parents = names = None
        if isinstance(filters, dict):
            if isinstance(filters.get("parent"), list) and filters["parent"][0] == "in":
                parents = filters["parent"][1]
            if isinstance(filters.get("name"), list) and filters["name"][0] == "in":
                names = filters["name"][1]
            ds = filters.get("docstatus")
            if ds == 2 or (isinstance(ds, list) and ds[0] in ("=", "in") and 2 in (
                    ds[1] if isinstance(ds[1], list) else [ds[1]])):
                return []  # the cancellation sweep: nothing was cancelled
        out = []
        cols = [re.split(r"\s+as\s+", str(f))[-1].strip() for f in fields]
        if names is not None:
            idxs = [int(x.split("-")[-1]) for x in names if x.split("-")[-1].isdigit()]
        elif parents is not None:
            idxs = list(range(len(parents)))
        else:
            idxs = list(range(start, min(start + n, N)))
        for i in idxs:
            row = {c: _value(c, i, doctype) for c in cols}
            if names is not None and "name" in cols:
                row["name"] = names[idxs.index(i)]
            if parents is not None:
                row["parent"] = parents[i]
                row["name"] = f"row-{doctype[:4]}-{i}"
            out.append(row)
        return out[:n]


    def hr_answer(self, m, p):
        doctype = p["doctype"]
        if not self.hr.get("installed", True) and doctype in HRMS_DOCTYPES:
            return _R(404, {"exc_type": "DoesNotExistError",
                            "_server_messages": json.dumps([json.dumps(
                                {"message": f"DocType {doctype} not found"})])})
        filters = p.get("filters") or {}
        filters = json.loads(filters) if isinstance(filters, str) else filters
        rows = [r for r in self.hr.get(doctype, []) if _hr_match(r, filters)]
        if m == "frappe.client.get_count":
            return _R(200, {"message": len(rows)})
        fields = p.get("fields") or ["name"]
        fields = json.loads(fields) if isinstance(fields, str) else fields
        self.hr_reads.append((doctype, list(fields)))
        start = int(p.get("limit_start") or 0)
        n = int(p.get("limit_page_length") or 20)
        cols = [re.split(r"\s+as\s+", str(f))[-1].strip() for f in fields]
        return _R(200, {"message": [{c: r.get(c) for c in cols} for r in rows[start:start + n]]})


# Doctypes the HR set answers; those that only exist with the HR app (HRMS) installed.
HR_DOCTYPES = {"Employee", "Leave Type", "Leave Allocation", "Leave Application",
               "Leave Ledger Entry", "Attendance", "Holiday", "Holiday List", "ToDo",
               "Appraisal", "Training Event", "Training Event Employee", "Asset",
               "Salary Slip", "Salary Structure Assignment"}
HRMS_DOCTYPES = HR_DOCTYPES - {"Employee", "ToDo", "Asset", "Holiday", "Holiday List"}


def _hr_cmp(a, b):
    try:
        return float(a), float(b)
    except (TypeError, ValueError):
        return str(a if a is not None else ""), str(b if b is not None else "")


def _hr_match(row, filters) -> bool:
    for field, rule in (filters.items() if isinstance(filters, dict) else
                        ((f[-3], f[-2:]) for f in filters)):
        op, val = (rule[0], rule[1]) if isinstance(rule, list) and len(rule) == 2 \
            and isinstance(rule[0], str) and rule[0] in (
                "=", "!=", "<", "<=", ">", ">=", "in", "not in", "between", "is", "like") \
            else ("=", rule)
        v = row.get(field)
        if op == "in" and v not in val:
            return False
        if op == "not in" and v in val:
            return False
        if op == "between" and not (_hr_cmp(val[0], v)[0] <= _hr_cmp(val[0], v)[1]
                                     and _hr_cmp(v, val[1])[0] <= _hr_cmp(v, val[1])[1]):
            return False
        if op == "is" and (val == "set") != bool(v):
            return False
        if op in ("=", "!=", "<", "<=", ">", ">="):
            a, b = _hr_cmp(v, val)
            ok = {"=": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b,
                  ">=": a >= b}[op]
            if not ok:
                return False
    return True


def _day(n):
    return str(TODAY + dt.timedelta(days=n))


def hr_dataset(installed=True, allocations=True) -> dict:
    """A small business's people and leave, with dates around today.

    The hand-worked leave (LeaveArithmetic), with P = the leave period in force, from 100
    days ago to 200 days ahead, and HL a holiday list holding two dates:

      Ama Mensah, Annual Leave: 20 new + 3 carried forward = 23 allocated. Taken: 5 days
        on a seven-day application with HL's two holidays inside it; 1.5 days with a half
        day; a five-day application that began two days before P, of which three days
        fall inside it; and 1 day encashed = 10.5. An expired entry from her last
        allocation is ignored. Remaining 23 - 10.5 = 12.5. Pending: an Open application
        for 2 days. Sick Leave: 5 allocated, none taken, 1 day pending.
      Kofi Boateng, Annual Leave: 10 new + 4 carried forward whose carry-forward expired
        thirty days into P, after he had taken 3 days. HRMS then keeps the new leave
        only: remaining 10, taken 3, expired 14 - (10 + 3) = 1.
      Esi Owusu: active, no leave allocated. Yaw Darko: has left.
    """
    p_from, p_to = _day(-100), _day(200)
    hl = "HL"
    emp = [
        {"name": "HR-EMP-001", "employee_name": "Ama Mensah", "status": "Active",
         "department": "Sales", "designation": "Sales Lead", "branch": "North",
         "employment_type": "Full-time", "date_of_joining": _day(-800), "relieving_date": None,
         "reports_to": "HR-EMP-002", "company_email": "ama@test.example", "cell_number": "0200000001",
         "user_id": "ama@test.example", "image": "/files/ama.jpg", "holiday_list": hl,
         "company": "Test Medical Ltd", "ctc": 99999.5, "bank_ac_no": "0123456789",
         "salary_mode": "Bank", "date_of_birth": "1990-01-01"},
        {"name": "HR-EMP-002", "employee_name": "Kofi Boateng", "status": "Active",
         "department": "Stores", "designation": "Store Manager", "branch": "South",
         "employment_type": "Full-time", "date_of_joining": _day(-2000), "relieving_date": None,
         "reports_to": None, "company_email": None, "cell_number": None, "user_id": None,
         "image": "/private/files/kofi.jpg", "holiday_list": hl, "company": "Test Medical Ltd",
         "ctc": 88888.25, "bank_ac_no": "9876543210"},
        {"name": "HR-EMP-003", "employee_name": "Esi Owusu", "status": "Active",
         "department": "Sales", "designation": "Sales Officer", "branch": "North",
         "employment_type": "Intern", "date_of_joining": _day(-40), "relieving_date": None,
         "reports_to": "HR-EMP-001", "company_email": None, "cell_number": None, "user_id": None,
         "image": None, "holiday_list": hl, "company": "Test Medical Ltd"},
        {"name": "HR-EMP-004", "employee_name": "Yaw Darko", "status": "Left",
         "department": "Stores", "designation": "Driver", "branch": "South",
         "employment_type": "Full-time", "date_of_joining": _day(-900),
         "relieving_date": _day(-30), "reports_to": "HR-EMP-002", "company_email": None,
         "cell_number": None, "user_id": None, "image": None, "holiday_list": hl,
         "company": "Test Medical Ltd"},
    ]
    if not installed:
        return {"installed": False, "Employee": emp}

    def led(name, e, lt, kind, tn, leaves, frm, to, cf=0, expired=0):
        return {"name": name, "employee": e, "leave_type": lt, "transaction_type": kind,
                "transaction_name": tn, "leaves": leaves, "from_date": frm, "to_date": to,
                "is_carry_forward": cf, "is_expired": expired, "is_lwp": 0, "holiday_list": hl,
                "docstatus": 1}
    A, L, ENC = "Leave Allocation", "Leave Application", "Leave Encashment"
    allocs = [
        {"name": "LA-1", "employee": "HR-EMP-001", "leave_type": "Annual Leave",
         "from_date": p_from, "to_date": p_to, "docstatus": 1},
        {"name": "LA-2", "employee": "HR-EMP-001", "leave_type": "Sick Leave",
         "from_date": p_from, "to_date": p_to, "docstatus": 1},
        {"name": "LA-3", "employee": "HR-EMP-002", "leave_type": "Annual Leave",
         "from_date": p_from, "to_date": p_to, "docstatus": 1},
        {"name": "LA-0", "employee": "HR-EMP-001", "leave_type": "Annual Leave",
         "from_date": _day(-465), "to_date": _day(-101), "docstatus": 1},
    ] if allocations else []
    ledger = [
        led("LLE-01", "HR-EMP-001", "Annual Leave", A, "LA-1", 20, p_from, p_to),
        led("LLE-02", "HR-EMP-001", "Annual Leave", A, "LA-1", 3, p_from, p_to, cf=1),
        led("LLE-03", "HR-EMP-001", "Annual Leave", L, "LAP-1", -5, _day(-60), _day(-54)),
        led("LLE-04", "HR-EMP-001", "Annual Leave", L, "LAP-2", -1.5, _day(-30), _day(-29)),
        led("LLE-05", "HR-EMP-001", "Annual Leave", L, "LAP-3", -5, _day(-102), _day(-98)),
        led("LLE-06", "HR-EMP-001", "Annual Leave", ENC, "ENC-1", -1, _day(-20), _day(-20)),
        led("LLE-07", "HR-EMP-001", "Annual Leave", A, "LA-0", 20, _day(-465), _day(-101)),
        led("LLE-08", "HR-EMP-001", "Annual Leave", A, "LA-0", -2, _day(-101), _day(-101),
            expired=1),
        led("LLE-09", "HR-EMP-001", "Sick Leave", A, "LA-2", 5, p_from, p_to),
        led("LLE-10", "HR-EMP-002", "Annual Leave", A, "LA-3", 10, p_from, p_to),
        led("LLE-11", "HR-EMP-002", "Annual Leave", A, "LA-3", 4, p_from, _day(-70), cf=1),
        led("LLE-12", "HR-EMP-002", "Annual Leave", L, "LAP-4", -3, _day(-95), _day(-93)),
    ] if allocations else []

    def app(name, e, who, lt, frm, to, days, status, docstatus, posted, half=0, hd=None):
        return {"name": name, "employee": e, "employee_name": who, "leave_type": lt,
                "from_date": frm, "to_date": to, "total_leave_days": days, "half_day": half,
                "half_day_date": hd, "status": status, "docstatus": docstatus,
                "posting_date": posted, "leave_approver": "boss@test.example",
                "leave_approver_name": "The Boss", "department": None,
                "description": "a private reason never shown"}
    apps = [
        app("LAP-1", "HR-EMP-001", "Ama Mensah", "Annual Leave", _day(-60), _day(-54), 5,
            "Approved", 1, _day(-70)),
        app("LAP-2", "HR-EMP-001", "Ama Mensah", "Annual Leave", _day(-30), _day(-29), 1.5,
            "Approved", 1, _day(-35), half=1, hd=_day(-29)),
        app("LAP-3", "HR-EMP-001", "Ama Mensah", "Annual Leave", _day(-102), _day(-98), 5,
            "Approved", 1, _day(-110)),
        app("LAP-4", "HR-EMP-002", "Kofi Boateng", "Annual Leave", _day(-95), _day(-93), 3,
            "Approved", 1, _day(-99)),
        app("LAP-5", "HR-EMP-001", "Ama Mensah", "Annual Leave", _day(10), _day(11), 2,
            "Open", 0, _day(-4)),
        app("LAP-6", "HR-EMP-001", "Ama Mensah", "Sick Leave", _day(3), _day(3), 1,
            "Open", 0, _day(-1)),
        app("LAP-7", "HR-EMP-003", "Esi Owusu", "Leave Without Pay", _day(0), _day(0), 1,
            "Approved", 1, _day(-2)),
        app("LAP-8", "HR-EMP-001", "Ama Mensah", "Annual Leave", _day(-300), _day(-299), 2,
            "Cancelled", 2, _day(-305)),
    ]
    return {
        "installed": True, "Employee": emp,
        "Leave Type": [{"name": "Annual Leave", "include_holiday": 0, "is_lwp": 0},
                       {"name": "Sick Leave", "include_holiday": 0, "is_lwp": 0},
                       {"name": "Leave Without Pay", "include_holiday": 1, "is_lwp": 1}],
        "Leave Allocation": allocs, "Leave Ledger Entry": ledger, "Leave Application": apps,
        "Holiday List": [{"name": hl}],
        "Holiday": [{"name": "H-1", "parent": hl, "holiday_date": _day(-58)},
                    {"name": "H-2", "parent": hl, "holiday_date": _day(-57)},
                    {"name": "H-3", "parent": hl, "holiday_date": _day(-200)}],
        "Attendance": [{"name": f"ATT-{i}", "employee": "HR-EMP-001", "docstatus": 1,
                        "attendance_date": str(TODAY.replace(day=1) + dt.timedelta(days=i)),
                        "status": "Present" if i else "Absent", "late_entry": 1 if i == 1 else 0,
                        "early_exit": 0} for i in range(min(3, TODAY.day))],
        "ToDo": [{"name": "TD-1", "allocated_to": "ama@test.example", "status": "Open",
                  "description": "<p>Call <b>Ridge Hospital</b> about the order</p>",
                  "reference_type": "Sales Order", "reference_name": "SO-00001",
                  "date": _day(2), "priority": "High"}],
        "Appraisal": [{"name": "APR-1", "employee": "HR-EMP-001", "start_date": _day(-365),
                       "end_date": _day(-1), "status": "Completed", "docstatus": 1,
                       "final_score": 4.2, "total_score": None}],
        "Training Event": [{"name": "TE-1", "event_name": "Equipment Safety",
                            "start_time": _day(-50) + " 09:00:00", "docstatus": 1}],
        "Training Event Employee": [{"name": "TEE-1", "parent": "TE-1",
                                     "employee": "HR-EMP-001", "status": "Completed",
                                     "attendance": "Present"}],
        "Asset": [{"name": "AST-1", "asset_name": "Laptop", "custodian": "HR-EMP-001",
                   "status": "In Location", "location": "Head Office", "docstatus": 1,
                   "gross_purchase_amount": 7777.77}],
        "Salary Slip": [{"name": "SS-1", "employee": "HR-EMP-001", "docstatus": 1,
                         "start_date": _day(-45), "end_date": _day(-15), "gross_pay": 4321.0,
                         "net_pay": 3210.0}],
        "Salary Structure Assignment": [{"name": "SSA-1", "employee": "HR-EMP-001",
                                         "docstatus": 1, "base": 55555.0}],
    }


class PlatformEndToEnd(TransactionTestCase):
    databases = {"default", "aux"}

    def setUp(self):
        from django.conf import settings
        from cryptography.fernet import Fernet
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        Group.objects.get_or_create(name="Insights Dashboard Manager")
        self.fake = FakeERPNext()
        self.patches = [mock.patch("requests.get", self.fake("GET")),
                        mock.patch("requests.post", self.fake("POST")),
                        mock.patch("time.sleep", lambda s: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_register_load_figures_screens(self):
        from command_center import install
        from command_center.api import ingest, kpi
        from insights.compat import documents, run_as
        from insights.core.models import Secret

        with run_as("Administrator"):
            out = install.register_business("Test Medical Ltd", "https://erp.test", "key",
                                            "s3cret")
        self.assertEqual(out["code"], "test_medical_ltd")
        self.assertEqual(out["currency"], "GHS")
        # the secret is stored encrypted, and reads back
        row = Secret.objects.get(doctype="Connected Business", fieldname="api_secret")
        self.assertNotIn("s3cret", row.value)
        self.assertEqual(documents.get_password("Connected Business", "Test Medical Ltd",
                                                "api_secret"), "s3cret")

        with run_as("Administrator"):
            result = ingest.run_all(full=True)
        loaded = result[0]["loaded"]
        failed = [f["fact"] for f in loaded if f.get("failed")]
        self.assertEqual(failed, [], f"facts that failed to load: {failed}")
        rows = {f["fact"]: f.get("rows") for f in loaded}
        for fact in ("fact_sales_invoice", "fact_sales_invoice_line", "fact_payment_allocation",
                     "fact_purchase_invoice", "fact_sales_order", "fact_stock_balance"):
            self.assertGreater(rows.get(fact) or 0, 0, f"{fact} loaded no rows: {rows}")

        with run_as("Administrator"):
            check = kpi.verify()
        self.assertTrue(check["all_ok"], json.dumps(check, default=str)[:800])
        self._ledger_positions()

        # an incremental reload is harmless (watermarks, upserts)
        with run_as("Administrator"):
            again = ingest.run_all(full=False)
        self.assertFalse([f for f in again[0]["loaded"] if f.get("failed")])

        # the screens' calls, through the web layer, as a signed-in manager
        U = get_user_model()
        m = U.objects.create_user("manager@test.com", "manager@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        c = Client()
        self.assertTrue(c.login(username="manager@test.com", password="a-long-test-pass-9"))
        # the 15-minute refresh stamps last_sync (a datetime) -- the page must still build
        from insights.core.models import ConnectedBusiness
        ConnectedBusiness.objects.update(last_sync=dt.datetime.now())
        page = c.get("/command-center").content.decode()
        self.assertIn("Test Medical Ltd", page)
        for method, args in [
            ("command_center.api.kpi.get", {"keys": ["ar_total", "revenue_invoiced", "ap_total",
                                                     "order_book"]}),
            ("command_center.api.home.debtors", {}),
            ("command_center.api.home.top_customers", {}),
            ("command_center.api.facts.records", {"fact": "fact_sales_invoice", "limit": 5}),
            ("command_center.api.ingest.status", {}),
            ("command_center.api.alerts.open_alerts", {}),
            ("command_center.api.ingest.history", {}),
        ]:
            r = c.post(f"/api/method/{method}", json.dumps(args), content_type="application/json")
            self.assertEqual(r.status_code, 200, f"{method}: {r.content[:400]!r}")
        figures = c.post("/api/method/command_center.api.kpi.get",
                         json.dumps({"keys": ["ar_total"]}), content_type="application/json").json()
        self.assertGreater(figures["message"]["ar_total"]["value"] or 0, 0)

        # every figure read live from the business's ERPNext, and the order-book boxes,
        # come back read -- never "could not be read" -- with somewhere to open
        from command_center.kpi.live import LIVE
        keys = sorted(LIVE) + ["order_awaiting_despatch", "order_awaiting_invoice"]
        got = c.post("/api/method/command_center.api.kpi.get",
                     json.dumps({"keys": keys, "business_code": "test_medical_ltd"}),
                     content_type="application/json").json()["message"]
        for key in keys:
            self.assertNotEqual(got[key]["data_status"]["state"], "failed",
                                f"{key}: {got[key]}")
            self.assertTrue(got[key]["drill"], f"{key} opens to nothing")

        # every designed screen's charts and tables answer from the loaded records -- once
        # the heavy ones have been worked out behind the screens (background.py, hourly)
        from command_center import background
        with run_as("Administrator"):
            background.run_all()
        from command_center.api import panels as panels_api
        for view, builders in panels_api.SCREENS.items():
            r = c.post("/api/method/command_center.api.panels.get",
                       json.dumps({"view": view, "business_code": "test_medical_ltd"}),
                       content_type="application/json")
            self.assertEqual(r.status_code, 200, f"panels {view}: {r.content[:300]!r}")
            got = r.json()["message"]["panels"]
            self.assertEqual(sorted(got), sorted(builders), f"panels {view} answered {sorted(got)}")
            bad = {t: p for t, p in got.items() if p.get("kind") in ("failed", "unreachable")}
            self.assertFalse(bad, f"panels {view} could not be read: {bad}")
            if view in DEPARTMENT_VIEWS:
                self.assertTrue(r.json()["message"].get("when"), f"{view}: no line under the heading")

        # the administration, with a loaded business in it: every list and the first
        # record of each opens for the platform's administrator
        from django.contrib import admin as dj_admin
        boss = U.objects.create_superuser("boss@test.com", "boss@test.com", "a-long-test-pass-7")
        ca = Client(raise_request_exception=True)
        self.assertEqual(ca.post("/admin/login/?next=/admin/", {
            "username": "boss@test.com", "password": "a-long-test-pass-7"}).status_code, 302)
        self.assertEqual(ca.get("/admin/").status_code, 200)
        for model in dj_admin.site._registry:
            base = f"/admin/{model._meta.app_label}/{model._meta.model_name}/"
            self.assertEqual(ca.get(base).status_code, 200, base)
            first = model.objects.first()
            if first is not None:
                page = f"{base}{first.pk}/change/"
                self.assertEqual(ca.get(page).status_code, 200, page)
        boss.delete()

        # the business's ERPNext stops answering: the panels that read it live say so,
        # the ones drawn from the loaded facts still show them, and a live figure reads
        # "can't reach" -- never a guide, never "could not be read"
        import requests as _rq
        from django.core.cache import cache

        def down(*a, **k):
            raise _rq.ConnectionError("connection refused")
        cache.clear()
        with mock.patch("requests.get", down), mock.patch("requests.post", down):
            for view in DEPARTMENT_VIEWS:
                msg = c.post("/api/method/command_center.api.panels.get",
                             json.dumps({"view": view, "business_code": "test_medical_ltd"}),
                             content_type="application/json").json()["message"]
                kinds = {t: p.get("kind") for t, p in msg["panels"].items()}
                self.assertEqual(sorted(kinds), sorted(panels_api.SCREENS[view]), view)
                self.assertNotIn("failed", kinds.values(), f"{view}: {kinds}")
                if "unreachable" in kinds.values():
                    self.assertTrue(msg.get("unreachable"), view)
                    self.assertEqual(msg.get("business"), "Test Medical Ltd")
            sales = c.post("/api/method/command_center.api.panels.get",
                           json.dumps({"view": "sales", "business_code": "test_medical_ltd"}),
                           content_type="application/json").json()["message"]
            self.assertEqual(sales["panels"]["Largest Customer Ledger Balances"]["kind"], "bars")
            self.assertEqual(sales["panels"]["Sales Funnel"]["kind"], "unreachable")
            self.assertTrue(sales["unreachable"])
            live = c.post("/api/method/command_center.api.kpi.get",
                          json.dumps({"keys": ["po_count", "order_awaiting_stock"],
                                      "business_code": "test_medical_ltd"}),
                          content_type="application/json").json()["message"]
            for key, fig in live.items():
                self.assertEqual(fig["data_status"]["state"], "unreachable", f"{key}: {fig}")
                self.assertIsNone(fig["value"])
        cache.clear()

        # someone without the role is turned away from the interface
        U.objects.create_user("clerk@test.com", "clerk@test.com", "a-long-test-pass-8")
        c2 = Client()
        c2.login(username="clerk@test.com", password="a-long-test-pass-8")
        r = c2.get("/command-center")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/management-only", r["Location"])


    def _ledger_positions(self):
        """Owed is the ledger, the explanation adds up, the ageing is the balance, and the
        reconciliation check agrees with the fake ERPNext on the ledger."""
        from command_center.api import audit
        from command_center.kpi.engine import evaluate_set
        from insights.compat import run_as
        from insights.core.models import CommandCenterFactPartyBalance as PB

        rows = list(PB.objects.filter(business_code="test_medical_ltd").values())
        self.assertTrue(rows, "no ledger balances were loaded")
        for pt in ("Customer", "Supplier"):
            want = sum(LEDGER_SIGN[pt] * (d - c) for (t, _), kinds in LEDGER.items() if t == pt
                       for d, c in kinds.values())
            got = sum(float(r["ledger_balance"]) for r in rows if r["party_type"] == pt)
            self.assertAlmostEqual(got, want, places=2, msg=f"{pt} ledger")
        for r in rows:
            f = {k: float(v or 0) for k, v in r.items() if k in (
                "open_invoices", "unmatched_payments", "unlinked_journals", "unlinked_credit_notes",
                "other_unlinked", "invoices_not_updated", "unexplained", "unlinked_debits",
                "ledger_balance", "owed", "in_credit", "not_due", "d0_30", "d31_60", "d61_90",
                "d90_plus", "undated")}
            explained = (f["open_invoices"] - f["unmatched_payments"] - f["unlinked_journals"]
                         - f["unlinked_credit_notes"] - f["other_unlinked"] - f["invoices_not_updated"]
                         - f["unexplained"] + f["unlinked_debits"])
            self.assertAlmostEqual(explained, f["ledger_balance"], places=2, msg=r["party"])
            aged = sum(f[k] for k in ("not_due", "d0_30", "d31_60", "d61_90", "d90_plus", "undated"))
            self.assertAlmostEqual(aged, f["owed"], places=2, msg=f"{r['party']} ageing")
            self.assertEqual(f["owed"] * f["in_credit"], 0)
        ridge = next(r for r in rows if r["party"] == "Ridge Hospital")
        self.assertEqual(float(ridge["owed"]), 0)
        self.assertEqual(float(ridge["in_credit"]), 3000)
        self.assertEqual(float(ridge["unmatched_payments"]), 3000)
        ubuntu = next(r for r in rows if r["party"] == "Ubuntu Ltd")
        self.assertEqual(float(ubuntu["unlinked_debits"]), 5000)   # the opening balance
        self.assertEqual(float(ubuntu["unlinked_journals"]), 1000)

        # the figures are the ledger's; the invoices' own figure is kept beside them
        figs = evaluate_set(["ar_total", "ap_total", "ar_open_invoices", "ar_in_credit",
                             "ar_unmatched", "ap_unmatched"], "test_medical_ltd")
        self.assertAlmostEqual(float(figs["ar_total"]["value"]),
                               sum(float(r["owed"]) for r in rows if r["party_type"] == "Customer"), 2)
        self.assertEqual(float(figs["ar_in_credit"]["value"]), 3000)
        self.assertEqual(float(figs["ar_unmatched"]["value"]), 23000)
        self.assertEqual(float(figs["ap_unmatched"]["value"]), 30000)
        self.assertEqual(figs["ar_total"]["drill"]["fact"], "fact_party_balance")

        with run_as("Administrator"):
            check = audit.figures("test_medical_ltd")
        lines = {x["key"]: x for x in check["lines"]}
        for key in ("customer_ledger", "supplier_ledger", "customer_unmatched", "supplier_unmatched"):
            self.assertTrue(lines[key]["ok"], f"{key}: {lines[key]}")
        self.assertEqual(len(check["lines"]), len(audit.LINES))
        for x in check["lines"]:
            self.assertTrue(x["ok"] or x["reason"], f"{x['key']} differs and says nothing")
        self.assertIn("Customer Ledger Balance", audit.table(check))


LEDGER_SIGN = {"Customer": 1, "Supplier": -1}


class LedgerArithmetic(TransactionTestCase):
    """The matching and ageing, by hand. As at 30 Jun 2026 a customer has three open
    invoices (1,000 due 10 Jan, 500 due 20 May, 800 due 10 Jul), an opening balance of
    300 put in by journal on 31 Dec 2025, a payment of 1,300 never matched and a journal
    credit of 100 not linked. The ledger: 2,300 + 300 - 1,300 - 100 = 1,200. The 1,400 of
    credits (2,600 open less 1,200 owed) clear the opening balance (300), the January
    invoice (1,000) and 100 of May's: 400 of May's is left, 41 days overdue, and July's
    800 is not yet due."""

    AS_OF = "2026-06-30"

    def test_hand_worked(self):
        from command_center.ingest.ledger import position, row_for
        gl = {"Sales Invoice": (2300, 0), "Payment Entry": (0, 1300), "Journal Entry": (300, 100)}
        invoices = [("2026-01-10", "2025-12-11", 1000), ("2026-05-20", "2026-04-20", 500),
                    ("2026-07-10", "2026-06-10", 800)]
        journals = [("2025-12-31", 300, 0, None), ("2026-03-01", 0, 100, None)]
        pos = position("Customer", gl, invoices, {}, [("Receive", "2026-02-01", 1300)], journals)
        for key, want in (("ledger_balance", 1200), ("open_invoices", 2300), ("open_invoice_count", 3),
                          ("unmatched_payments", 1300), ("unmatched_payment_count", 1),
                          ("unlinked_journals", 100), ("unlinked_debits", 300),
                          ("unlinked_credit_notes", 0), ("other_unlinked", 0),
                          ("invoices_not_updated", 0), ("unexplained", 0)):
            self.assertAlmostEqual(pos[key], want, places=2, msg=key)
        row = row_for("Customer", "A", pos, self.AS_OF)
        self.assertEqual((row["not_due"], row["d0_30"], row["d31_60"], row["d61_90"], row["d90_plus"],
                          row["undated"]), (800, 0, 400, 0, 0, 0))
        self.assertEqual(str(row["oldest_due_after_matching"]), "2026-05-20")
        self.assertEqual(row["days_overdue"], 41)
        self.assertEqual((row["owed"], row["in_credit"], row["inside_90"], row["overdue"]),
                         (1200, 0, 1200, 400))

    def test_in_credit_owes_nothing(self):
        """Billed 500, paid 800 of which 500 matched to the invoice: in credit by 300."""
        from command_center.ingest.ledger import position, row_for
        pos = position("Customer", {"Sales Invoice": (500, 0), "Payment Entry": (0, 800)}, [],
                       {("Receive", "Sales Invoice"): 500}, [("Receive", "2026-03-01", 300)], [])
        row = row_for("Customer", "B", pos, self.AS_OF)
        self.assertEqual((row["ledger_balance"], row["owed"], row["in_credit"]), (-300, 0, 300))
        self.assertEqual(sum(row[k] for k in ("not_due", "d0_30", "d31_60", "d61_90", "d90_plus",
                                              "undated")), 0)
        self.assertEqual((row["unmatched_payments"], row["unexplained"]), (300, 0))
        self.assertIsNone(row["oldest_due_after_matching"])

    def test_ledger_beyond_the_items_is_undated(self):
        """A supplier's bill the ledger holds but whose own outstanding was cleared: owed
        by the ledger, on no open item, so undated -- never guessed into a bucket."""
        from command_center.ingest.ledger import position, row_for
        pos = position("Supplier", {"Purchase Invoice": (0, 1000)}, [], {}, [], [])
        self.assertEqual((pos["ledger_balance"], pos["invoices_not_updated"], pos["unexplained"]),
                         (1000, -1000, 0))
        row = row_for("Supplier", "C", pos, self.AS_OF)
        self.assertEqual((row["owed"], row["undated"], row["d90_plus"]), (1000, 1000, 0))

    def test_what_the_records_do_not_explain(self):
        """The ledger has 1,000 of payments; the payments' own records account for 900."""
        from command_center.ingest.ledger import position
        pos = position("Customer", {"Sales Invoice": (1000, 0), "Payment Entry": (0, 1000)},
                       [("2026-05-01", None, 100)], {("Receive", "Sales Invoice"): 900}, [], [])
        self.assertEqual((pos["ledger_balance"], pos["invoices_not_updated"], pos["unexplained"]),
                         (0, 0, 100))

    def test_a_party_type_with_no_party_does_not_stop_the_load(self):
        """GMS ACC-PAY-2025-01068: an Internal Transfer saved with party type Customer and
        no customer. Its row reached the party balances as ("Customer", None), and sorting
        None against a name failed every load from 17 Nov 2026 ("load failed")."""
        from unittest import mock

        from command_center.ingest import ledger
        keys = ledger.party_keys({("Customer", "B"): 1, ("Customer", None): 2},
                                 {(None, None): 3, ("Supplier", "A"): 4, (None, "C"): 5})
        self.assertEqual(keys, [("Customer", "B"), ("Supplier", "A")])

        gl = {("Customer", "B"): {"Sales Invoice": (100, 0)}}
        allocations = {("Customer", None): {("Internal Transfer", None): 0.0},
                       ("Customer", "B"): {}}
        conn = mock.Mock(code="t")
        with mock.patch.object(ledger, "changed_at", return_value=None), \
                mock.patch.object(ledger, "read_ledger", return_value=(gl, {}, {})), \
                mock.patch.object(ledger, "_invoices", return_value={}), \
                mock.patch.object(ledger, "_allocations", return_value=allocations):
            rows = ledger.PartyBalanceIngestor().extract(conn, as_of=self.AS_OF)
        self.assertEqual([(r["party_type"], r["party"]) for r in rows], [("Customer", "B")])

    def test_panels_say_why(self):
        from command_center.api.panels import _why
        r = {"unmatched_payments": 700003, "invoices_not_updated": 496719, "unlinked_journals": 0,
             "unlinked_credit_notes": 0, "other_unlinked": 0, "unlinked_debits": 462067.85,
             "unexplained": 0}
        text = _why(r, "XYZ", "Customer")
        self.assertTrue(text.startswith("XYZ 700,003 unreconciled customer payments"), text)
        self.assertIn("XYZ 462,068 on Journal Entries", text)
        self.assertNotIn("disagree", text)
        self.assertIn("disagree by XYZ 5", _why({**r, "unexplained": 5}, "XYZ", "Customer"))


class CommandLine(TransactionTestCase):
    """The management commands as the install script runs them: through manage.py's
    argument parsing (call_command skips that, which hid a clash with --args)."""

    databases = {"default", "aux"}

    def test_execute_from_the_command_line(self):
        import io
        from contextlib import redirect_stdout
        from django.core.management import ManagementUtility
        out = io.StringIO()
        with redirect_stdout(out):
            ManagementUtility(["manage.py", "execute", "command_center.api.kpi.verify",
                               "--kwargs", "{}", "--args", "[]"]).execute()
        self.assertIn('"all_ok"', out.getvalue())


class Upkeep(TransactionTestCase):
    """The nightly upkeep: old errors pruned, a backup written and old ones dropped."""

    databases = {"default", "aux"}

    def test_daily(self):
        import os
        import tempfile
        import time
        from pathlib import Path
        from django.conf import settings
        from insights.core import maintenance
        from insights.core.models import ErrorLog
        old = ErrorLog.objects.using("aux").create(title="old", error="x")
        ErrorLog.objects.using("aux").filter(pk=old.pk).update(
            creation=dt.datetime.now() - dt.timedelta(days=90))
        ErrorLog.objects.using("aux").create(title="recent", error="y")
        import shutil
        from django.db import connection
        if connection.vendor == "mysql" and not (shutil.which("mariadb-dump")
                                                 or shutil.which("mysqldump")):
            self.skipTest("no mariadb-dump on this machine to back MariaDB up with")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                settings.CONFIG, {"backup_dir": d}):
            stale = Path(d, "insights-20200101-000000.sqlite3")
            stale.write_text("old")
            os.utime(stale, (time.time() - 30 * 86400,) * 2)
            out = maintenance.daily()
            self.assertEqual(out["error_log_pruned"], 1)
            self.assertTrue(Path(out["backup"]).exists(), out)
            self.assertFalse(stale.exists())
        titles = set(ErrorLog.objects.using("aux").values_list("title", flat=True))
        self.assertIn("recent", titles)
        self.assertNotIn("old", titles)


class SignInLimits(TransactionTestCase):
    """Wrong passwords are limited -- on the platform's sign-in and the administration's
    -- and a made-up X-Forwarded-For does not get round the limit."""

    databases = {"default", "aux"}

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        get_user_model().objects.create_superuser("boss@test.com", "boss@test.com",
                                                  "a-long-test-pass-1")

    def _api(self, c, pwd, fake_ip):
        return c.post("/api/method/login", json.dumps({"usr": "boss@test.com", "pwd": pwd}),
                      content_type="application/json", REMOTE_ADDR="127.0.0.1",
                      HTTP_X_FORWARDED_FOR=f"{fake_ip}, 41.66.1.1")

    def test_sign_out_ends_the_session(self):
        # The Sign Out menu (Topbar.jsx) posts to logout; afterwards the session is gone
        # and the screens' data is refused until the person signs in again.
        c = Client(enforce_csrf_checks=False)
        self.assertEqual(self._api(c, "a-long-test-pass-1", "41.66.1.1").status_code, 200)
        self.assertEqual(c.post("/api/method/command_center.api.businesses.get_visible_businesses",
                                "{}", content_type="application/json").status_code, 200)
        r = c.post("/api/method/logout", "{}", content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("_auth_user_id", c.session)
        r = c.post("/api/method/command_center.api.businesses.get_visible_businesses", "{}",
                   content_type="application/json")
        self.assertIn(r.status_code, (401, 403))

    def test_spoofed_forwarded_for_is_not_a_fresh_address(self):
        c = Client()
        codes = [self._api(c, "wrong-password-x", f"10.0.0.{i}").status_code for i in range(7)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5:], [429, 429])
        # the right password is refused too while locked
        self.assertEqual(self._api(c, "a-long-test-pass-1", "10.9.9.9").status_code, 429)

    def test_admin_sign_in_is_limited(self):
        c = Client()
        codes = [c.post("/admin/login/?next=/admin/", {"username": "boss@test.com",
                                                       "password": "wrong-password-x"}).status_code
                 for _ in range(6)]
        self.assertEqual(codes[:5], [200] * 5)   # the form again, with its error
        self.assertEqual(codes[5], 429)

    def test_admin_sign_in_works(self):
        r = Client().post("/admin/login/?next=/admin/", {"username": "boss@test.com",
                                                         "password": "a-long-test-pass-1"})
        self.assertEqual(r.status_code, 302)


class PanelHeadings(TransactionTestCase):
    """Every panel api/panels.py answers is a heading on that screen, word for word --
    a heading that does not match would leave the designed sample in place."""

    def test_headings_exist(self):
        import html as _html
        from pathlib import Path
        from django.conf import settings
        from command_center.api.panels import SCREENS
        views = json.loads(Path(settings.BASE_DIR, "frontend/src/legacy/views.json").read_text())
        for view, builders in SCREENS.items():
            markup = _html.unescape(views[view])
            for title in builders:
                self.assertIn(f"<b>{title}</b>", markup, f"{view}: no panel headed {title!r}")


class SettingsPage(TransactionTestCase):
    """The Settings screen's calls (insights/core/platform_settings.py): for the platform's
    administrator only, refused to a manager by the server; people, businesses, the
    Claude key and personal ERPNext keys; no call ever returns a secret; refusals and
    password rules come back as plain sentences; every change is in the audit trail."""

    databases = {"default", "aux"}
    MOD = "insights.core.platform_settings"
    SECRET = "biz-secret-value-71x"
    PERSONAL = "personal-secret-value-93q"

    def setUp(self):
        import os
        import tempfile
        from django.conf import settings
        from django.core.cache import cache
        from cryptography.fernet import Fernet
        cache.clear()
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        Group.objects.get_or_create(name="Insights Dashboard Manager")
        self.fake = FakeERPNext()
        self.enqueued = []
        fd, self.cfg = tempfile.mkstemp(suffix=".json")
        os.write(fd, b"{}")
        os.close(fd)
        import frappe
        self.patches = [mock.patch("requests.get", self.fake("GET")),
                        mock.patch("requests.post", self.fake("POST")),
                        mock.patch("time.sleep", lambda s: None),
                        mock.patch.object(settings, "CONFIG_PATH", self.cfg),
                        mock.patch.dict(settings.CONFIG),
                        mock.patch.dict(frappe.conf),
                        mock.patch("insights.compat.enqueue",
                                   lambda fn, **kw: self.enqueued.append((fn, kw))),
                        # Jobs are only recorded here, never run, so a background answer
                        # (speed.stored) must not be started either: its lock would stay
                        # held and the next caller outside a request would wait out
                        # speed.BG_LOCK -- 30 minutes, spinning, as time.sleep is off.
                        mock.patch("command_center.speed._bg_start", lambda *a, **k: None)]
        for p in self.patches:
            p.start()
        U = get_user_model()
        self.boss = U.objects.create_superuser("boss@test.com", "boss@test.com", "a-long-test-pass-5")
        mgr = U.objects.create_user("manager@test.com", "manager@test.com", "a-long-test-pass-6")
        mgr.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        self.admin, self.manager = Client(), Client()
        self.assertTrue(self.admin.login(username="boss@test.com", password="a-long-test-pass-5"))
        self.assertTrue(self.manager.login(username="manager@test.com", password="a-long-test-pass-6"))
        self.bodies = []

    def tearDown(self):
        import os
        for p in reversed(self.patches):
            p.stop()
        os.unlink(self.cfg)

    def _call(self, client, fn, **args):
        r = client.post(f"/api/method/{self.MOD}.{fn}", json.dumps(args),
                        content_type="application/json")
        self.bodies.append(r.content.decode())
        return r

    def _ok(self, fn, **args):
        r = self._call(self.admin, fn, **args)
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:400]!r}")
        return r.json()["message"]

    def _refused(self, fn, **args) -> str:
        r = self._call(self.admin, fn, **args)
        self.assertEqual(r.status_code, 417, f"{fn} was not refused: {r.content[:300]!r}")
        msgs = [json.loads(m)["message"] for m in json.loads(r.json()["_server_messages"])]
        text = " ".join(msgs)
        self.assertNotIn("Traceback", text)
        return text

    def test_a_manager_is_refused_every_call(self):
        from insights.compat import WHITELIST
        names = [k.rsplit(".", 1)[1] for k in WHITELIST if k.startswith(self.MOD + ".")]
        self.assertGreaterEqual(len(names), 20)
        for fn in names:
            r = self._call(self.manager, fn, username="boss@test.com", name="x")
            self.assertEqual(r.status_code, 403, f"{fn} answered a manager: {r.status_code}")
            self.assertEqual(self._call(Client(), fn).status_code, 401, fn)
        # and nothing was changed by trying
        self.assertTrue(get_user_model().objects.get(username="boss@test.com").is_superuser)

    def test_people(self):
        listed = {p["username"]: p for p in self._ok("people")}
        self.assertTrue(listed["boss@test.com"]["is_admin"])
        self.assertTrue(listed["manager@test.com"]["is_manager"])
        self.assertFalse(listed["manager@test.com"]["is_admin"])
        # password rules, in Django's own plain sentences
        self.assertIn("not the same", self._refused(
            "add_person", email="new@test.com", full_name="Ama Mensah",
            password="a-long-test-pass-1", password2="a-long-test-pass-2"))
        self.assertIn("too short", self._refused(
            "add_person", email="new@test.com", full_name="Ama Mensah",
            password="short1", password2="short1"))
        self.assertIn("too common", self._refused(
            "add_person", email="new@test.com", full_name="Ama Mensah",
            password="password123", password2="password123"))
        self.assertIn("not an email", self._refused("add_person", email="nobody", set_later=1))
        p = self._ok("add_person", email="New@Test.com", full_name="Ama Mensah",
                     password="a-long-test-pass-3", password2="a-long-test-pass-3", manager=1)
        self.assertEqual((p["username"], p["full_name"], p["is_manager"], p["has_password"]),
                         ("new@test.com", "Ama Mensah", True, True))
        self.assertIn("already", self._refused("add_person", email="new@test.com", set_later=1))
        self.assertTrue(Client().login(username="new@test.com", password="a-long-test-pass-3"))
        later = self._ok("add_person", email="later@test.com", full_name="Kofi Boateng",
                         set_later=1, manager=0)
        self.assertFalse(later["has_password"])
        self.assertFalse(later["is_manager"])
        # make / unmake manager and administrator, deactivate / reactivate
        self.assertTrue(self._ok("set_manager", username="later@test.com", on=1)["is_manager"])
        self.assertTrue(self._ok("set_admin", username="later@test.com", on=1)["is_admin"])
        self.assertFalse(self._ok("set_admin", username="later@test.com", on=0)["is_admin"])
        off = self._ok("set_active", username="new@test.com", on=0)
        self.assertFalse(off["active"])
        self.assertFalse(get_user_model().objects.get(username="new@test.com").is_active)
        self.assertFalse(Client().login(username="new@test.com", password="a-long-test-pass-3"))
        self.assertTrue(self._ok("set_active", username="new@test.com", on=1)["active"])
        # a new password, validated the same way
        self.assertIn("too short", self._refused("reset_password", username="new@test.com",
                                                 password="tiny", password2="tiny"))
        self._ok("reset_password", username="new@test.com", password="another-long-pass-4",
                 password2="another-long-pass-4")
        self.assertTrue(Client().login(username="new@test.com", password="another-long-pass-4"))
        # never a password, in any form
        for body in self.bodies:
            self.assertNotIn("pbkdf2", body)
            self.assertNotIn("a-long-test-pass-3", body)
            self.assertNotIn("another-long-pass-4", body)
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        for phrase in ("added new@test.com as manager", "deactivated new@test.com",
                       "set a new password for new@test.com", "made later@test.com an administrator"):
            self.assertIn(phrase, whats)
        self.assertNotIn("another-long-pass-4", whats)

    def test_the_last_administrator_stays(self):
        self.assertIn("yourself", self._refused("set_admin", username="boss@test.com", on=0))
        self.assertIn("yourself", self._refused("set_active", username="boss@test.com", on=0))
        self.assertIn("own password", self._refused("reset_password", username="boss@test.com",
                                                    set_later=1))
        boss = get_user_model().objects.get(username="boss@test.com")
        self.assertTrue(boss.is_superuser and boss.is_active)
        # with a second administrator, one may be removed -- but never the last active one
        self._ok("add_person", email="second@test.com", full_name="Second Admin", set_later=1,
                 admin=1)
        self.assertFalse(self._ok("set_active", username="second@test.com", on=0)["active"])
        from insights.compat import run_as
        from insights.compat.state import ValidationError
        from insights.core import platform_settings as ps
        get_user_model().objects.filter(username="second@test.com").update(is_active=True)
        with run_as("second@test.com"):
            ps.set_active("boss@test.com", 0)       # two active: allowed
        get_user_model().objects.filter(username="boss@test.com").update(is_active=True)
        get_user_model().objects.filter(username="second@test.com").update(is_superuser=False)
        U = get_user_model()
        self.assertEqual(U.objects.filter(is_superuser=True, is_active=True).count(), 1)
        # (an administrator demoted mid-call: past the check, and still finding the others)
        with mock.patch.object(ps, "_require_admin", lambda: U.objects.get(username="second@test.com")), \
                mock.patch.object(ps, "may_see_person", lambda me, u: True):
            with run_as("second@test.com"), self.assertRaises(ValidationError) as e:
                ps.set_admin("boss@test.com", 0)
        self.assertIn("last active administrator", str(e.exception))

    def test_businesses_and_keys(self):
        from insights.compat import documents
        out = self._ok("add_business", business_name="Test Medical Ltd",
                       site_url="https://erp.test/", api_key="key-abcd1234", api_secret=self.SECRET)
        self.assertEqual(out["access"]["reads_as"], "reader@test.com")
        self.assertEqual(out["currency"], "GHS")
        self.assertTrue(out["access"]["read_only"])
        self.assertFalse(out["access"]["unreadable"])
        row = out["business"]
        self.assertEqual((row["site_url"], row["api_key"], row["has_secret"]),
                         ("https://erp.test", "…1234", True))
        self.assertIn("connected already", self._refused(
            "add_business", business_name="Test Medical Ltd", site_url="https://erp.test",
            api_key="k", api_secret="s"))
        self.assertIn("https://", self._refused(
            "add_business", business_name="Other Ltd", site_url="erp.other", api_key="k",
            api_secret="s"))
        # a business whose ERPNext refuses the key is not kept
        refuse = lambda *a, **k: _R(401, {"exc_type": "AuthenticationError"})  # noqa: E731
        with mock.patch("requests.get", refuse), mock.patch("requests.post", refuse):
            msg = self._refused("add_business", business_name="Refusing Ltd",
                                site_url="https://erp.refuse", api_key="k", api_secret="s")
        self.assertIn("was not connected", msg)
        from insights.core.models import ConnectedBusiness, Secret
        self.assertFalse(ConnectedBusiness.objects.filter(pk="Refusing Ltd").exists())
        self.assertFalse(Secret.objects.filter(docname="Refusing Ltd").exists())

        # edit: a blank secret keeps the stored one (the same server), a new one replaces
        # it; another server needs both again (insights/test_security.py)
        self.assertIn("type the API key and the API secret", self._refused(
            "update_business", name="Test Medical Ltd", site_url="https://erp2.test"))
        self._ok("update_business", name="Test Medical Ltd", site_url="https://erp.test/desk")
        self.assertEqual(documents.get_password("Connected Business", "Test Medical Ltd",
                                                "api_secret"), self.SECRET)
        self._ok("update_business", name="Test Medical Ltd", site_url="https://erp.test")
        self._ok("update_business", name="Test Medical Ltd", api_secret=self.SECRET + "-new")
        self.assertEqual(documents.get_password("Connected Business", "Test Medical Ltd",
                                                "api_secret"), self.SECRET + "-new")
        self.assertIn("Nothing was changed", self._refused("update_business", name="Test Medical Ltd"))
        tested = self._ok("test_business", name="Test Medical Ltd")
        self.assertTrue(tested["ok"], tested)
        self.assertIn("reader@test.com", tested["says"])
        self.assertEqual(self._ok("set_paused", name="Test Medical Ltd", paused=1)["status"], "Paused")
        self.assertIn("paused", self._refused("reload_business", name="Test Medical Ltd"))
        self.assertEqual(self._ok("set_paused", name="Test Medical Ltd", paused=0)["status"], "Active")
        # Reload Everything starts a background job and returns at once
        started = self._ok("reload_business", name="Test Medical Ltd")
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(self.enqueued[0][1]["code"], "test_medical_ltd")
        self.assertEqual(started["reload"]["state"], "queued")
        listed = self._ok("businesses")[0]
        self.assertEqual(listed["reload"]["state"], "queued")
        self.assertEqual(listed["reload"]["total"], listed["facts_total"])

        # personal ERPNext keys
        self.assertIn("both", self._refused("set_credential", user="manager@test.com",
                                            business_code="test_medical_ltd", api_key="pk"))
        cred = self._ok("set_credential", user="manager@test.com", business_code="test_medical_ltd",
                        api_key="pkey-5678", api_secret=self.PERSONAL)
        self.assertEqual((cred["api_key"], cred["has_secret"]), ("…5678", True))
        self.assertEqual(len(self._ok("credentials")), 1)
        self.assertTrue(self._ok("test_credential", name=cred["name"])["ok"])
        self._ok("set_credential", user="manager@test.com", business_code="test_medical_ltd",
                 api_key="pkey-9999")
        self.assertEqual(documents.get_password("Command Center Site Credential", cred["name"],
                                                "api_secret"), self.PERSONAL)
        self.assertTrue(self._ok("remove_credential", name=cred["name"])["removed"])
        self.assertEqual(self._ok("credentials"), [])

        # the Claude key: replaced, shown only masked
        self.assertFalse(self._ok("claude")["set"])
        self.assertIn("whole key", self._refused("set_claude_key", key="sk-ant-short"))
        claude_key = "sk-ant-test-0000wxyz"
        shown = self._ok("set_claude_key", key=claude_key)
        self.assertEqual((shown["set"], shown["masked"]), (True, "sk-ant-…wxyz"))
        self.assertEqual(json.load(open(self.cfg))["command_center_anthropic_key"], claude_key)
        with mock.patch("command_center.api.ask.check_analyst",
                        lambda: {"ok": True, "provider": "claude", "model": "m-1",
                                 "deep_model": "m-2", "cache": {"working": True}}):
            checked = self._ok("check_claude")
        self.assertTrue(checked["ok"])
        self.assertIn("m-1", checked["says"])

        # no call returned a secret, a key in full, or the Claude key
        self._ok("businesses")
        self._ok("changes")
        for body in self.bodies:
            for secret in (self.SECRET, self.PERSONAL, "key-abcd1234", "pkey-5678", claude_key):
                self.assertNotIn(secret, body)
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        for phrase in ("connected Test Medical Ltd", "API secret", "paused Test Medical Ltd",
                       "started a full reload", "replaced the Claude key",
                       "removed the ERPNext key of manager@test.com"):
            self.assertIn(phrase, whats)


class PagesNotStored(TransactionTestCase):
    """The pages carry the person's details and their session's request token: the
    browser must never keep them, or a stale token refuses every request after sign-in."""

    databases = {"default", "aux"}

    def test_no_store(self):
        U = get_user_model()
        u = U.objects.create_user("m@test.com", "m@test.com", "a-long-test-pass-5")
        u.groups.add(Group.objects.get_or_create(name="Insights Dashboard Manager")[0])
        c = Client()
        self.assertEqual(c.get("/sign-in")["Cache-Control"], "no-store")
        c.login(username="m@test.com", password="a-long-test-pass-5")
        self.assertEqual(c.get("/command-center")["Cache-Control"], "no-store")


class KpiCatalogueThreads(TransactionTestCase):
    """The figure catalogue is complete for every request, however many arrive at once."""

    def test_concurrent_load(self):
        import threading
        from command_center.kpi import registry
        saved = dict(registry.REGISTRY)
        registry.REGISTRY.clear()
        registry._LOADED = False
        import sys
        import command_center.kpi as kpi_pkg
        for m in ("buying", "operations", "sales", "stock"):
            sys.modules.pop(f"command_center.kpi.{m}", None)
            if hasattr(kpi_pkg, m):
                delattr(kpi_pkg, m)
        seen, errors = [], []

        def worker():
            try:
                seen.append(len(registry.load_all()))
            except Exception as e:  # pragma: no cover - would be the failure
                errors.append(e)
        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        try:
            self.assertFalse(errors, errors)
            self.assertEqual(len(set(seen)), 1, f"some requests saw a partial catalogue: {seen}")
            self.assertIn("revenue_12m", registry.REGISTRY)
        finally:
            registry.REGISTRY.clear()
            registry.REGISTRY.update(saved)
            registry._LOADED = True


class SettingsDelegation(TransactionTestCase):
    """Settings sections the administrator gives a manager (Businesses, People, Personal
    ERPNext Keys): a delegate can do exactly their sections, never anything that makes
    or changes an administrator or gives Settings access; the boot payload says which
    sections to show; every grant is audited. And Email: the password is never
    returned, and the test email and scheduled reports use the saved settings."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    MAIL_PW = "mail-pass-xyz-77"
    setUp = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call
    _ok = SettingsPage._ok

    def _as(self, client, fn, status=200, **args):
        r = self._call(client, fn, **args)
        self.assertEqual(r.status_code, status, f"{fn}: {r.content[:400]!r}")
        return r.json().get("message") if status == 200 else r.json()

    def _boot(self, client) -> dict:
        page = client.get("/command-center").content.decode()
        return json.loads(re.search(r"window\.CC_BOOT = (.*?);\s*$", page, re.M).group(1))

    def _grant(self, *sections, who="manager@test.com"):
        return self._ok("set_settings_access", username=who, sections=list(sections))

    def test_boot_and_a_plain_manager(self):
        self.assertEqual(self._boot(self.admin)["settings_sections"],
                         ["people", "businesses", "customers", "claude", "email", "branding",
                          "keys", "recommend", "changes", "security"])
        self.assertEqual(self._boot(self.manager)["settings_sections"], [])
        for fn in ("people", "businesses", "credentials", "email", "notifications",
                   "set_email", "test_email", "set_settings_access", "changes"):
            self._as(self.manager, fn, 403, username="manager@test.com", sections=["people"])
        self._grant("businesses", "keys")
        self.assertEqual(self._boot(self.manager)["settings_sections"], ["businesses", "keys"])
        # no longer a manager: no Settings, and the grants are gone for good
        self._ok("set_manager", username="manager@test.com", on=0)
        self.assertEqual(self._boot(self.admin)["settings_sections"][0], "people")
        self._ok("set_manager", username="manager@test.com", on=1)
        self.assertEqual(self._boot(self.manager)["settings_sections"], [])

    def test_a_businesses_delegate(self):
        self._grant("businesses")
        out = self._as(self.manager, "add_business", business_name="Test Medical Ltd",
                       site_url="https://erp.test", api_key="key-abcd1234",
                       api_secret="biz-secret-value-71x")
        self.assertEqual(out["access"]["reads_as"], "reader@test.com")
        self.assertTrue(self._as(self.manager, "test_business", name="Test Medical Ltd")["ok"])
        self.assertEqual(self._as(self.manager, "set_paused", name="Test Medical Ltd",
                                  paused=1)["status"], "Paused")
        self._as(self.manager, "set_paused", name="Test Medical Ltd", paused=0)
        self._as(self.manager, "reload_business", name="Test Medical Ltd")
        self.assertEqual(len(self._as(self.manager, "businesses")), 1)
        refused = [("people", {}), ("add_person", {"email": "x@test.com", "set_later": 1}),
                   ("claude", {}), ("set_claude_key", {"key": "sk-ant-" + "x" * 30}),
                   ("email", {}), ("set_email", {"host": "smtp.test.com", "sender": "a@test.com"}),
                   ("test_email", {"to": "a@test.com"}), ("notifications", {}),
                   ("set_settings_access", {"username": "manager@test.com",
                                            "sections": ["people"]}),
                   ("credentials", {}), ("changes", {})]
        for fn, args in refused:
            body = self._as(self.manager, fn, 403, **args)
            self.assertNotIn("Traceback", json.dumps(body))
        self.assertNotIn("command_center_anthropic_key", json.load(open(self.cfg)))
        self.assertNotIn("mail", json.load(open(self.cfg)))
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        self.assertIn("connected Test Medical Ltd", whats)

    def test_a_people_delegate(self):
        U = get_user_model()
        self._grant("people")
        # adds managers, but never an administrator
        self._as(self.manager, "add_person", 403, email="boss2@test.com", full_name="B Two",
                 set_later=1, admin=1)
        self.assertFalse(U.objects.filter(username="boss2@test.com").exists())
        p = self._as(self.manager, "add_person", email="ama@test.com", full_name="Ama Mensah",
                     password="a-long-test-pass-3", password2="a-long-test-pass-3", manager=1)
        self.assertTrue(p["is_manager"] and not p["is_admin"])
        # changes managers: deactivate, reactivate, reset the password, rename
        self.assertFalse(self._as(self.manager, "set_active", username="ama@test.com", on=0)["active"])
        self.assertTrue(self._as(self.manager, "set_active", username="ama@test.com", on=1)["active"])
        self._as(self.manager, "reset_password", username="ama@test.com",
                 password="another-long-pass-4", password2="another-long-pass-4")
        self.assertTrue(Client().login(username="ama@test.com", password="another-long-pass-4"))
        # never: make an administrator, give Settings access, touch an administrator
        self._as(self.manager, "set_admin", 403, username="ama@test.com", on=1)
        self._as(self.manager, "set_settings_access", 403, username="ama@test.com",
                 sections=["people"])
        for fn, args in (("set_active", {"on": 0}), ("set_manager", {"on": 0}),
                         ("reset_password", {"password": "hijack-long-pass-9",
                                             "password2": "hijack-long-pass-9"}),
                         ("reset_password", {"set_later": 1}),
                         ("update_person", {"full_name": "Someone Else"})):
            # an administrator is not there for a delegate at all (test_user_management.py)
            self._as(self.manager, fn, 417, username="boss@test.com", **args)
        boss = U.objects.get(username="boss@test.com")
        self.assertTrue(boss.is_superuser and boss.is_active and boss.check_password("a-long-test-pass-5"))
        self.assertEqual(boss.first_name, "")
        self.assertFalse(U.objects.get(username="ama@test.com").is_superuser)
        # nor anyone else with Settings access (that would reach past what was given)
        self._grant("businesses", who="ama@test.com")
        self._as(self.manager, "set_active", 403, username="ama@test.com", on=0)
        self._as(self.manager, "reset_password", 403, username="ama@test.com",
                 password="hijack-long-pass-9", password2="hijack-long-pass-9")
        self.assertTrue(U.objects.get(username="ama@test.com").is_active)
        # nor their own access; their own password, yes
        self._as(self.manager, "set_manager", 403, username="manager@test.com", on=0)
        self._as(self.manager, "reset_password", username="manager@test.com",
                 password="my-own-long-pass-8", password2="my-own-long-pass-8")
        listed = {x["username"]: x for x in self._as(self.manager, "people")}
        self.assertNotIn("boss@test.com", listed)
        self.assertTrue(listed["ama@test.com"]["protected"])
        self.assertEqual(listed["ama@test.com"]["settings_access"], ["businesses"])
        self._as(self.manager, "businesses", 403)
        self._as(self.manager, "claude", 403)
        self._as(self.manager, "email", 403)
        for body in self.bodies:
            self.assertNotIn("pbkdf2", body)

    def test_a_keys_delegate(self):
        self._ok("add_business", business_name="Test Medical Ltd", site_url="https://erp.test",
                 api_key="key-abcd1234", api_secret="biz-secret-value-71x")
        boss_key = self._ok("set_credential", user="boss@test.com", business_code="test_medical_ltd",
                            api_key="bkey-1111", api_secret="boss-secret-1")
        self._grant("keys")
        mine = self._as(self.manager, "set_credential", user="manager@test.com",
                        business_code="test_medical_ltd", api_key="pkey-5678",
                        api_secret="personal-secret-2")
        self.assertEqual([c["user"] for c in self._as(self.manager, "credentials")],
                         ["manager@test.com"])
        self.assertEqual(len(self._ok("credentials")), 2)
        # an administrator is not there for a delegate (test_user_management.py)
        self._as(self.manager, "set_credential", 417, user="boss@test.com",
                 business_code="test_medical_ltd", api_key="evil", api_secret="evil")
        self._as(self.manager, "remove_credential", 417, name=boss_key["name"])
        self._as(self.manager, "test_credential", 417, name=boss_key["name"])
        self.assertTrue(self._as(self.manager, "test_credential", name=mine["name"])["ok"])
        self._as(self.manager, "add_business", 403, business_name="Other Ltd",
                 site_url="https://erp.other", api_key="k", api_secret="s")
        self._as(self.manager, "add_person", 403, email="x@test.com", set_later=1)

    def test_grants_by_the_administrator_are_audited(self):
        p = self._grant("businesses", "keys")
        self.assertEqual(p["settings_access"], ["businesses", "keys"])
        p = self._grant("businesses")
        self.assertEqual(p["settings_access"], ["businesses"])
        self.assertIn("Nothing was changed", self._call(
            self.admin, "set_settings_access", username="manager@test.com",
            sections=["businesses"]).content.decode())
        self.assertIn("Only Businesses", self._call(
            self.admin, "set_settings_access", username="manager@test.com",
            sections=["claude"]).content.decode())
        self.assertIn("administrator", self._call(
            self.admin, "set_settings_access", username="boss@test.com",
            sections=["people"]).content.decode())
        self._ok("add_person", email="plain@test.com", full_name="Not Manager", set_later=1, manager=0)
        self.assertIn("not a manager", self._call(
            self.admin, "set_settings_access", username="plain@test.com",
            sections=["people"]).content.decode())
        self.assertEqual(self._grant(who="manager@test.com")["settings_access"], [])
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        for phrase in ("gave manager@test.com access to Settings: Businesses",
                       "gave manager@test.com access to Settings: ERPNext API Keys",
                       "took away manager@test.com's access to Settings: ERPNext API Keys",
                       "took away manager@test.com's access to Settings: Businesses"):
            self.assertIn(phrase, whats)
        from django.contrib.admin.models import LogEntry
        e = LogEntry.objects.filter(change_message__contains="gave manager@test.com").first()
        self.assertEqual(e.user.username, "boss@test.com")

    def test_email_settings_and_test_email(self):
        import smtplib
        from insights.core.models import ErrorLog
        n = self._ok("notifications")
        self.assertFalse(n["email_configured"])
        self.assertIsNone(n["last_attempt"])
        self.assertFalse(self._ok("test_email", to="boss@test.com")["ok"])
        self.assertIn("Type the password", self._call(
            self.admin, "set_email", host="smtp.test.com", port=587, security="starttls",
            user="reports@test.com").content.decode())
        self.assertIn("mail server", self._call(
            self.admin, "set_email", host="smtp test", sender="a@test.com").content.decode())
        shown = self._ok("set_email", host="smtp.test.com", port="587", security="starttls",
                         user="reports@test.com", password=self.MAIL_PW,
                         sender="reports@test.com", sender_name="Reports")
        self.assertTrue(shown["configured"] and shown["has_password"])
        self.assertNotIn("password", shown)
        stored = json.load(open(self.cfg))["mail"]
        self.assertEqual((stored["host"], stored["port"], stored["user"], stored["password"],
                          stored["tls"]), ("smtp.test.com", 587, "reports@test.com",
                                           self.MAIL_PW, True))
        # a blank password keeps the stored one
        self._ok("set_email", host="smtp.test.com", port=587, security="starttls",
                 user="reports@test.com", sender="reports@test.com", sender_name="Board Reports")
        self.assertEqual(json.load(open(self.cfg))["mail"]["password"], self.MAIL_PW)
        self._ok("email")
        for body in self.bodies:
            self.assertNotIn(self.MAIL_PW, body)
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        self.assertIn("set up email: server smtp.test.com on port 587 (STARTTLS)", whats)
        self.assertNotIn(self.MAIL_PW, whats)

        # the test email goes out with exactly the stored settings
        with mock.patch("smtplib.SMTP") as smtp:
            out = self._ok("test_email", to="boss@test.com")
        self.assertTrue(out["ok"], out)
        smtp.assert_called_once_with("smtp.test.com", 587, timeout=30)
        s = smtp.return_value
        s.starttls.assert_called_once()
        s.login.assert_called_once_with("reports@test.com", self.MAIL_PW)
        sent = s.send_message.call_args[0][0]
        self.assertEqual((sent["To"], sent["From"]), ("boss@test.com",
                                                      "Board Reports <reports@test.com>"))
        self.assertTrue(self._ok("notifications")["last_attempt"]["ok"])
        # SSL on 465
        self._ok("set_email", host="smtp.test.com", port=465, security="ssl",
                 user="reports@test.com", sender="reports@test.com", sender_name="Board Reports")
        with mock.patch("smtplib.SMTP_SSL") as ssl_smtp, mock.patch("smtplib.SMTP") as plain:
            self.assertTrue(self._ok("test_email", to="boss@test.com")["ok"])
        self.assertEqual(ssl_smtp.call_args[0], ("smtp.test.com", 465))
        plain.assert_not_called()
        # failures in plain words, in the error log, and as the last attempt
        with mock.patch("smtplib.SMTP_SSL") as ssl_smtp:
            ssl_smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"no")
            out = self._ok("test_email", to="boss@test.com")
        self.assertFalse(out["ok"])
        self.assertIn("refused the username or password", out["says"])
        with mock.patch("smtplib.SMTP_SSL", side_effect=ConnectionRefusedError(61, "refused")):
            out = self._ok("test_email", to="boss@test.com")
        self.assertIn("Could not connect to the mail server at smtp.test.com on port 465", out["says"])
        self.assertTrue(ErrorLog.objects.filter(title__startswith="Email not sent").exists())
        last = self._ok("notifications")["last_attempt"]
        self.assertFalse(last["ok"])
        self.assertIn("Could not connect", last["error"])

    def test_scheduled_reports_use_the_email_settings(self):
        import frappe
        from insights.compat import run_as
        from insights.compat.runtime import MailNotConfigured
        from insights.core.models import CommandCenterReportSchedule, ErrorLog
        # not set up: never silently dropped -- raised, logged, and the schedule says so
        with run_as("boss@test.com"), self.assertRaises(MailNotConfigured):
            frappe.sendmail(recipients=["a@test.com"], subject="Weekly", message="<p>x</p>")
        self.assertTrue(ErrorLog.objects.filter(title="Email not sent: email is not set up").exists())
        # a@test.com: a manager of the business on the platform (reports.may_receive)
        a = get_user_model().objects.create_user("a@test.com", "a@test.com", "a-long-test-pass-4")
        a.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        from insights.core.models import ConnectedBusiness
        ConnectedBusiness.objects.create(name="Test Medical Ltd", business_name="Test Medical Ltd",
                                         business_code="test_medical_ltd", status="Active",
                                         is_local=0, site_url="https://erp.test")
        sched = CommandCenterReportSchedule.objects.create(
            name="rs-1", report="rp01", business_code="test_medical_ltd", enabled=1,
            recipients="a@test.com", run_as="boss@test.com")
        stub = {"answer": "All is well.\n\nMore.", "checked": [], "model": "m"}
        with mock.patch("command_center.ask.engine.analyst_enabled", lambda: True), \
                mock.patch("command_center.ask.agent.answer", lambda *a, **k: stub), \
                mock.patch("command_center.api.export.pdf_bytes", lambda *a, **k: b"%PDF"), \
                mock.patch("command_center.api.export._business", lambda c: "Test Medical Ltd"), \
                mock.patch("command_center.api.export._as_of", lambda code=None: "15 Nov 2026"):
            from command_center.api import reports
            with run_as("boss@test.com"):
                reports.send_scheduled("rs-1")
            sched.refresh_from_db()
            self.assertTrue(sched.last_status.startswith("Failed"), sched.last_status)
            self.assertIn("Email is not set up", sched.last_status)
            failing = self._ok("notifications")["failing"]
            self.assertEqual(failing[0]["report"], "Executive Summary")
            # set up: the same schedule goes out through the stored server
            self._ok("set_email", host="smtp.test.com", port=587, security="starttls",
                     user="reports@test.com", password=self.MAIL_PW, sender="reports@test.com")
            with mock.patch("smtplib.SMTP") as smtp, run_as("boss@test.com"):
                reports.send_scheduled("rs-1")
        smtp.assert_called_once_with("smtp.test.com", 587, timeout=30)
        smtp.return_value.login.assert_called_once_with("reports@test.com", self.MAIL_PW)
        self.assertEqual(smtp.return_value.send_message.call_args[0][0]["To"], "a@test.com")
        sched.refresh_from_db()
        self.assertTrue(sched.last_status.startswith("Sent to 1"), sched.last_status)
        n = self._ok("notifications")
        self.assertEqual((n["schedules_on"], n["failing"]), (1, []))


class EmailLogged(TransactionTestCase):
    """Every send attempt is in the email log (runtime.sendmail, the one place mail goes
    out): sent or failed with the reason, what it was and which business. Settings ->
    Email lists the last 100 to the administrator only; a failed message whose HTML was
    kept can be sent again (a new entry); the log is pruned by age in maintenance.daily."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    MAIL_PW = "mail-pass-xyz-77"
    setUp = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call
    _ok = SettingsPage._ok

    def _mail_on(self):
        self._ok("set_email", host="smtp.test.com", port=587, security="starttls",
                 user="reports@test.com", password=self.MAIL_PW, sender="reports@test.com")

    def test_a_send_is_logged_with_its_kind_and_business(self):
        import frappe
        from command_center import mail
        from insights.core.models import EmailLog
        self._mail_on()
        with mock.patch("smtplib.SMTP"):
            self.assertTrue(self._ok("test_email", to="boss@test.com")["ok"])
            with mail.about("alert", "gms"):
                frappe.sendmail(recipients=["a@test.com", "b@test.com"], subject="2 new alerts",
                                message="<p>Two</p>", now=True)
        rows = list(EmailLog.objects.order_by("id"))
        self.assertEqual([(r.kind, r.status, r.business_code) for r in rows],
                         [("test", "Sent", ""), ("alert", "Sent", "gms")])
        self.assertEqual(rows[1].recipients, "a@test.com, b@test.com")
        self.assertEqual(rows[1].subject, "2 new alerts")
        self.assertEqual(rows[1].error, "")
        got = self._ok("email_log")
        self.assertEqual([r["subject"] for r in got["rows"]][0], "2 new alerts", "newest first")
        self.assertFalse(any(r["can_resend"] for r in got["rows"]))
        self.assertNotIn(self.MAIL_PW, json.dumps(got))
        # the administrator's only
        r = self._call(self.manager, "email_log")
        self.assertEqual(r.status_code, 403)

    def test_a_failure_is_logged_with_its_error_and_can_be_resent(self):
        import frappe
        import smtplib
        from command_center import mail
        from insights.compat.runtime import MailError
        from insights.core.models import EmailLog
        # not set up at all: failed, and said why
        with self.assertRaises(MailError), mail.about("digest", "gms"):
            frappe.sendmail(recipients=["a@test.com"], subject="Digest", message="<p>d</p>", now=True)
        first = EmailLog.objects.get()
        self.assertEqual((first.status, first.kind), ("Failed", "digest"))
        self.assertIn("Email is not set up", first.error)
        self._mail_on()
        with mock.patch("smtplib.SMTP") as smtp, mail.about("report", "gms"):
            smtp.return_value.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {"x@test.com": (550, b"no such user")})
            with self.assertRaises(MailError):
                frappe.sendmail(recipients=["x@test.com"], subject="Board Report",
                                message="<p>r</p>", now=True,
                                attachments=[{"fname": "r.pdf", "fcontent": b"%PDF"}])
        failed = self._ok("email_log", status="Failed")["rows"]
        self.assertEqual([r["subject"] for r in failed], ["Board Report", "Digest"])
        report, digest = failed
        self.assertIn("refused the address x@test.com", report["error"])
        self.assertFalse(report["can_resend"], "a report's PDF is not kept")
        self.assertIn("run the report again", report["why_not"])
        self.assertTrue(digest["can_resend"])
        self.assertEqual(self._ok("email_log", status="Sent")["rows"], [])
        with mock.patch("smtplib.SMTP") as smtp:
            out = self._ok("resend_email", id=digest["id"])
        self.assertTrue(out["ok"], out)
        sent = smtp.return_value.send_message.call_args[0][0]
        self.assertEqual((sent["To"], sent["Subject"]), ("a@test.com", "Digest"))
        again = EmailLog.objects.order_by("-id").first()
        self.assertEqual((again.status, again.kind, again.resend_of), ("Sent", "digest", digest["id"]))
        self.assertEqual(EmailLog.objects.get(pk=digest["id"]).status, "Failed", "never edited")
        self.assertIn("is not kept", self._call(self.admin, "resend_email",
                                                id=report["id"]).content.decode())
        with self.assertRaises(PermissionError):
            EmailLog.objects.filter(pk=digest["id"]).update(status="Sent")

    def test_prune_keeps_about_180_days(self):
        from insights.core import maintenance
        from insights.core.models import EmailLog
        now = dt.datetime.now()
        for days in (1, 100, 179, 181, 400):
            EmailLog.objects.create(at=now - dt.timedelta(days=days), kind="alert",
                                    status="Sent", subject=f"{days} days ago")
        self.assertEqual(maintenance.prune_email_log(), 2)
        self.assertEqual(sorted(EmailLog.objects.values_list("subject", flat=True)),
                         ["1 days ago", "100 days ago", "179 days ago"])
        with mock.patch.object(maintenance, "backup", lambda: "skipped"):
            self.assertEqual(maintenance.daily()["email_log_pruned"], 0)


class DocumentLinks(TransactionTestCase):
    """A record opens in its own business's ERPNext, at the document -- never at this
    platform's administration (which sent every link to <business>/admin/, a 404)."""

    databases = {"default", "aux"}

    def test_links(self):
        from command_center.api.facts import _document_url
        from insights.compat.utils import get_url_to_form
        sites = {"gms": "https://erp.example.com"}
        self.assertEqual(
            _document_url(sites, {"business_code": "gms", "src_doctype": "Sales Invoice",
                                  "src_name": "ACC-SINV-2026-00012"}),
            "https://erp.example.com/app/sales-invoice/ACC-SINV-2026-00012")
        self.assertEqual(
            _document_url(sites, {"business_code": "gms", "src_doctype": "Purchase Order",
                                  "src_name": "PUR-ORD 2026/7"}),
            "https://erp.example.com/app/purchase-order/PUR-ORD%202026%2F7")
        # the platform's own records still open in its administration
        self.assertIn("/admin/core/connectedbusiness/", get_url_to_form("Connected Business", "X"))
        self.assertNotIn("/admin", _document_url(sites, {"business_code": "gms",
                                                          "src_doctype": "Task", "src_name": "T-1"}))


class BackToErpnext(TransactionTestCase):
    """"Back to ERPNext" on the page for someone without access goes to their business's
    own ERPNext -- the one they signed in from -- never "/app", which is a 404 on the
    standalone platform (17 Nov 2026); with no one address to give, there is no link."""

    databases = {"default", "aux"}

    def test_link(self):
        from insights.core.models import ConnectedBusiness, DefaultValue
        U = get_user_model()
        U.objects.create_user("clerk@test.com", "clerk@test.com", "a-long-test-pass-8")
        c = Client()
        c.login(username="clerk@test.com", password="a-long-test-pass-8")

        def page():
            r = c.get("/management-only")
            self.assertEqual(r.status_code, 200)
            return r.content.decode()

        self.assertNotIn('href="/app"', page())
        self.assertNotIn("Back to ERPNext", page())
        for code in ("biz_a", "biz_b"):
            ConnectedBusiness.objects.create(name=code, business_name=code, business_code=code,
                                             status="Active", is_local=0, currency="GHS",
                                             site_url=f"https://{code}.test/")
        # two businesses and no sign-in mark: which one is not known, so no link
        self.assertNotIn("Back to ERPNext", page())
        DefaultValue.objects.create(parent="clerk@test.com", defkey="cc_sso_business", defvalue="biz_b")
        html = page()
        self.assertIn('href="https://biz_b.test/app"', html)
        self.assertNotIn('href="/app"', html)


class NothingIllustrative(TransactionTestCase):
    """The department screens carry nothing that is not the business's own: every card
    and tile names a figure, every panel has a builder, every finding box is filled by
    the screen's findings, and the markup and explainers name no customer, supplier,
    person, place, year or currency of any one business."""

    NAMES = ("UBUNTU", "HAIRASH", "SICHUAN", "CYNSEL", "EJURA", "SUNYANI", "KUMASI", "ACCRA",
             "SAMUEL", "SIMON", "GIGMANN", "SAMKWARTH", "AGAHF", "QINGDAO", "ROSSY", "LILIAN",
             "VINEYARD", "KING JO", "ILEE", "ST JOHN", "KORLE", "GMSL", "HITECH", "OSEIKOJOKROM")

    def _load(self):
        import html as _html
        from pathlib import Path
        from django.conf import settings
        base = Path(settings.BASE_DIR, "frontend/src/legacy")
        views = json.loads((base / "views.json").read_text())
        extras = json.loads((base / "extras.json").read_text())
        hydrate = (base / "hydrate.js").read_text()
        return views, extras, hydrate, _html

    @staticmethod
    def _js_map(src, name, tiles=False):
        body = src[src.index(f"export const {name} = {{"):]
        body = body[:body.index("\n};")]
        out = {}
        for m in re.finditer(r"^  (\w+): \{$(.*?)^  \},?$", body, re.S | re.M):
            pat = (r'(?:"([^"]+)"|(\w+)):\s*\{\s*key:\s*"(\w+)"' if tiles
                   else r'(?:"([^"]+)"|(\w+)):\s*"(\w+)"')
            out[m.group(1)] = {(a or b): k for a, b, k in re.findall(pat, m.group(2))}
        for m in re.finditer(r"^  (\w+): \{\},?$", body, re.M):
            out[m.group(1)] = {}
        return out

    def test_every_card_tile_and_panel_is_answered(self):
        from command_center.api.panels import FINDINGS, SCREENS
        from command_center.kpi.live import LIVE
        from command_center.kpi.registry import load_all
        views, _, hydrate, _html = self._load()
        cards = self._js_map(hydrate, "CARD_KPIS")
        tiles = self._js_map(hydrate, "TILE_KPIS", tiles=True)
        known = set(load_all()) | set(LIVE)
        for view in DEPARTMENT_VIEWS:
            markup = _html.unescape(views[view])
            for label in re.findall(r'<div class="lab">([^<]+)</div>', markup):
                key = cards.get(view, {}).get(label.strip())
                self.assertTrue(key, f"{view}: card {label!r} has no figure")
                self.assertIn(key, known, f"{view}: card {label!r} names unknown figure {key}")
            for label in re.findall(r'<div class="l">([^<]+)</div>', markup):
                key = tiles.get(view, {}).get(label.strip())
                self.assertTrue(key, f"{view}: tile {label!r} has no figure")
                self.assertIn(key, known, f"{view}: tile {label!r} names unknown figure {key}")
            for block in markup.split('<div class="panel">')[1:]:
                title = re.search(r"<b>([^<]+)</b>", block).group(1).strip()
                if 'class="bk' in block:
                    continue   # a panel of tiles: the tiles are its figures
                self.assertIn(title, SCREENS.get(view, {}), f"{view}: panel {title!r} has no builder")
            if 'class="warn"' in markup:
                self.assertIn(view, FINDINGS, f"{view} has finding boxes and no findings")

    def test_no_business_of_its_own_in_the_markup(self):
        views, extras, _, _html = self._load()
        bad = re.compile(r"demo|illustrative|sample|seeded|extract|this copy|\b(?:19|20)\d\d\b|GHS|"
                         + "|".join(map(re.escape, self.NAMES)), re.I)
        for view in DEPARTMENT_VIEWS:
            markup = _html.unescape(views[view])
            hit = bad.search(markup)
            self.assertIsNone(hit, f"{view} markup says {hit and markup[max(0, hit.start() - 60):hit.end() + 20]!r}")
            self.assertNotIn("openDrawer(", markup, f"{view} opens a static drawer")
            for key in set(re.findall(r"explain\('([a-z0-9_]+)'\)", markup)):
                text = _html.unescape(extras["explainers"].get(key, ""))
                self.assertTrue(text, f"{view}: explainer {key} is missing")
                hit = bad.search(text)
                self.assertIsNone(hit, f"{view}: explainer {key} says "
                                       f"{hit and text[max(0, hit.start() - 60):hit.end() + 20]!r}")


# ---------------------------------------------------------------------------------------
# The management screens: Home, Executive Summary, Today, Business Overview, Business
# Health, Approvals, Outstanding Tasks, Risk and Compliance, Systems and Access, Internal
# Audit, Reports, Ask AI and the access-denied page. Nothing on them may be a sample.
# ---------------------------------------------------------------------------------------
CORE_VIEWS = ("command", "brief", "myday", "ops", "health", "approvals", "delegation", "risk",
              "it", "aud", "reports", "ask", "denied")
# A business's own names, figures and dates never sit in the markup: they are read.
NOT_IN_MARKUP = re.compile(
    r"Gigmann|Biomed|Samuel|Simon|Moses|Nketiah|UBUNTU|Ubuntu|HAIRASH|Sunyani|Kumasi|Accra|"
    r"SICHUAN|CYNSEL|Ejura|EJURA|A1 MEDICAL|PUR-ORD|ACC-PAY|SAL-ORD|PROJ-\d|"
    r"[Dd]emo|[Ii]llustrative|[Ss]eeded|prototype|\bGHS\b|\b(19|20)\d{2}\b")


def _js_map(src: str, name: str) -> dict:
    """view -> its slice of one exported label map in a legacy/*.js file."""
    body = re.search(r"export const %s = \{(.*?)\n\};" % name, src, re.S)
    body = body.group(1) if body else ""
    starts = [(m.group(1), m.end()) for m in re.finditer(r"^  (\w+): \{", body, re.M)]
    out = {}
    for i, (view, frm) in enumerate(starts):
        to = starts[i + 1][1] - len(f"  {starts[i + 1][0]}: {{") if i + 1 < len(starts) else len(body)
        out[view] = {html_unescape(l.strip()) for l in re.findall(
            r'^\s*"?([^":\n/]+?)"?:\s*(?:"[a-z0-9_]+"|\{\s*key:)', body[frm:to], re.M)}
    return out


def html_unescape(s):
    import html
    return html.unescape(s)


class ManagementScreens(TransactionTestCase):
    databases = {"default", "aux"}

    def _legacy(self, name):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent / "frontend" / "src" / "legacy" / name).read_text()

    def test_markup_holds_no_sample(self):
        views = json.loads(self._legacy("views.json"))
        extras = json.loads(self._legacy("extras.json"))
        nav = json.loads(self._legacy("nav.json"))
        hyd, work, home = self._legacy("hydrate.js"), self._legacy("work.js"), self._legacy("home.js")
        cards, tiles, work_tiles = _js_map(hyd, "CARD_KPIS"), _js_map(hyd, "TILE_KPIS"), _js_map(work, "WORK_TILES")
        questions = set(re.findall(r'\["score_\w+", "[^"]+", "([^"]+)"\]', home))
        self.assertEqual(len(questions), 6, "home.js names the six Business Health questions")
        self.assertIn("score_approvals", home, "Were the right people asked? feeds Home's gauge")
        for view in CORE_VIEWS:
            page = views[view]
            # every card and tile has a figure or a guide behind it
            for label in re.findall(r'class="lab">(.*?)</div>', page):
                self.assertIn(html_unescape(label), cards.get(view, set()),
                              f"{view}: card {label!r} has no figure behind it")
            for block in re.split(r'(?=<div class="bk)', page)[1:]:
                label = re.search(r'class="l">(.*?)</div>', block, re.S)
                self.assertTrue(label, f"{view}: a tile with no label")
                label = html_unescape(label.group(1)).strip()
                self.assertTrue(label in tiles.get(view, set()) or label in work_tiles.get(view, set())
                                or (view == "health" and label in questions),
                                f"{view}: tile {label!r} has no figure behind it")
            # no designed alert, request or task, and no sample rows in a table
            self.assertNotIn('class="alert ', page, f"{view} carries a designed alert")
            if view not in ("reports", "it"):
                self.assertNotRegex(page, r"<tbody>\s*<tr", f"{view} carries sample table rows")
            # nothing about one business, no sample wording, no year, no currency
            hit = NOT_IN_MARKUP.search(page)
            self.assertIsNone(hit, f"{view} names {hit and hit.group(0)!r}: "
                                   f"{hit and page[max(0, hit.start() - 80):hit.end() + 40]!r}")
            for key in set(re.findall(r"explain\((?:'|&#39;)(\w+)", page)):
                text = extras["explainers"].get(key, "")
                hit = NOT_IN_MARKUP.search(text)
                self.assertIsNone(hit, f"explainer {key!r} (on {view}) names "
                                       f"{hit and hit.group(0)!r}")
        # the static drills and canned answers are gone, and these screens open no drawer
        self.assertEqual((extras["drill"], extras["brain"]), ({}, []))
        for view in CORE_VIEWS:
            self.assertNotRegex(views[view], r"openDrawer\((?:'|&#39;)\w", f"{view} opens a static drawer")
        # nav badges are never typed in: a number in the sidebar must be counted
        for group in nav["groups"]:
            for item in group["items"]:
                self.assertEqual(item["badge"], "", f"nav {item['key']} carries a typed badge")
        # the check can fail: a typed name, a sample alert, an unmapped card
        self.assertIsNotNone(NOT_IN_MARKUP.search('<b>UBUNTU</b> owes <span class="cx">GHS</span>'))
        self.assertIsNone(NOT_IN_MARKUP.search(views["ops"]))
        self.assertNotIn("Not a real label", cards.get("aud", set()))

    def test_live_figures_guides_and_unreachable(self):
        import requests

        from command_center import install
        from command_center.api import ingest
        from insights.compat import run_as

        Group.objects.get_or_create(name="Insights Dashboard Manager")
        fake = FakeERPNext()
        answer = fake.answer

        def no_findings(m, p):
            # Nothing recorded as a finding or an obligation on this ERPNext yet.
            if m == "frappe.client.get_count" and p.get("doctype") in ("Non Conformance", "Contract"):
                return _R(200, {"message": 0})
            return answer(m, p)
        fake.answer = no_findings
        from django.conf import settings
        from cryptography.fernet import Fernet
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        up = [mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")),
              mock.patch("time.sleep", lambda s: None)]
        for p in up:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in up])
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
            ingest.run_all(full=True)
        U = get_user_model()
        m = U.objects.create_user("boss@test.com", "boss@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        c = Client()
        self.assertTrue(c.login(username="boss@test.com", password="a-long-test-pass-9"))

        def post(method, **args):
            r = c.post(f"/api/method/{method}", json.dumps(args), content_type="application/json")
            self.assertEqual(r.status_code, 200, f"{method}: {r.content[:300]!r}")
            return r.json()["message"]

        from command_center.kpi.live_governance import LIVE as GOV
        # The approval record is read behind the screens (kpi/history.py, hourly).
        from command_center import background
        with run_as("Administrator"):
            background.run_all()
        got = post("command_center.api.kpi.get", keys=sorted(GOV), business_code="test_medical_ltd")
        for key, fig in got.items():
            self.assertIn(fig["data_status"]["state"], ("live", "needs_setup", "stale"), f"{key}: {fig}")
        # nothing recorded: a guide naming the ERPNext page, never a figure
        for key, path in (("findings_open", "/app/non-conformance"), ("deadlines_overdue", "/app/contract")):
            st = got[key]["data_status"]
            self.assertEqual(st["state"], "needs_setup", key)
            self.assertIsNone(got[key]["value"])
            self.assertIn(path, st["guide"]["href"])
            self.assertTrue(st["guide"]["steps"])
        self.assertEqual(got["score_access"]["note"], "no active accounts")  # the fake has none
        self.assertIsNotNone(got["control_score"]["value"])
        self.assertEqual(got["versions_deletable"]["value"], 0)
        # the risk table is a guide too, and the platform's own people are listed
        risk = post("command_center.api.panels.get", view="risk", business_code="test_medical_ltd")
        self.assertEqual(risk["panels"]["Obligations and deadlines"]["kind"], "guide")
        it = post("command_center.api.panels.get", view="it", business_code="test_medical_ltd")
        people = it["panels"]["Who can sign in to this platform"]["rows"]
        self.assertIn("boss@test.com", [r["cells"][0]["sub"] for r in people])
        # no personal key linked: the work screens get a guide, not someone else's queue
        work = post("command_center.api.work.summary", business_code="test_medical_ltd")
        self.assertFalse(work["available"])
        self.assertIn("ERPNext API Keys", " ".join(work["guide"]["steps"]))
        # alerts raised for the first time are emailed once; without mail it is recorded
        alerts = post("command_center.api.alerts.open_alerts", business_code="test_medical_ltd")
        loud = [a for a in alerts["alerts"] if a["severity"] in ("crit", "high")]
        if loud:
            self.assertTrue(all((a["emailed"] or "").startswith("Not emailed") for a in loud), loud)
        self.assertTrue(post("command_center.api.reach.status",
                             business_code="test_medical_ltd")["reachable"])

        # the business's ERPNext stops answering
        def down(*a, **k):
            raise requests.ConnectionError("no route to host")
        with mock.patch("requests.get", down), mock.patch("requests.post", down):
            from django.core.cache import cache
            cache.clear()
            got = post("command_center.api.kpi.get", keys=["users_active", "users_disabled"],
                       business_code="test_medical_ltd")
            self.assertEqual(got["users_active"]["data_status"]["state"], "unreachable")
            self.assertEqual(got["users_disabled"]["data_status"]["state"], "unreachable")
            st = post("command_center.api.reach.status", business_code="test_medical_ltd")
            self.assertFalse(st["reachable"])
            self.assertEqual(st["name"], "Test Medical Ltd")
            self.assertTrue(st["since"])
            from command_center.api import work as work_api
            from command_center.connectors.registry import connector_for
            with mock.patch.object(work_api, "_source", lambda code: (
                    work_api._Remote(connector_for("test_medical_ltd")), None)):
                w = post("command_center.api.work.summary", business_code="test_medical_ltd")
            self.assertTrue(w["unreachable"])
            self.assertIn("taking longer than usual to answer", w["reason"])
            self.assertNotIn("Can't reach", w["reason"])
            self.assertFalse(post("command_center.api.reach.retry",
                                  business_code="test_medical_ltd")["reachable"])
        # it answers again: Retry finds it, and the status recovers by itself
        st = post("command_center.api.reach.retry", business_code="test_medical_ltd")
        self.assertTrue(st["reachable"])
        self.assertIsNone(st["since"])


class RefusedIsNotUnreachable(TransactionTestCase):
    """A business that answers but refuses one request (a field its version lacks,
    HTTP 417) stays Active -- no "can't reach" banner -- while one that does not answer,
    or keeps failing with 5xx, is marked Unreachable."""

    databases = {"default", "aux"}

    def test_refused_vs_down(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        from command_center import install
        from command_center.connectors.base import BusinessUnreachable, RequestRefused
        from command_center.connectors.registry import connector_for
        from insights.compat import run_as
        from insights.core.models import ConnectedBusiness
        fake = FakeERPNext()
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        code = ConnectedBusiness.objects.get().business_code

        def reply(status):
            def call(*a, **k):
                return _R(status, {"exc": "x"})
            return call
        for status, expect, kind in ((417, "Active", RequestRefused),
                                     (503, "Unreachable", BusinessUnreachable)):
            ConnectedBusiness.objects.update(status="Active")
            with mock.patch("requests.get", reply(status)), mock.patch("requests.post", reply(status)), \
                    mock.patch("time.sleep", lambda s: None):
                with run_as("Administrator"):
                    conn = connector_for(code)
                    with self.assertRaises(kind) as caught:
                        conn.get_list("Sales Invoice", fields=["name"], limit=1)
                    if status == 503:
                        self.assertNotIsInstance(caught.exception, RequestRefused)
            self.assertEqual(ConnectedBusiness.objects.get().status, expect, f"after HTTP {status}")


class SlowIsNotDown(TransactionTestCase):
    """16 Nov 2026: one slow read used to mark the whole business Unreachable -- the
    "can't reach" banner for everyone, every screen's live reads giving up at once --
    until the next poll answered. Now a read unanswered after its retries is followed by
    one quick check: answered, the read was only slow (BusinessSlow: that part waits,
    nothing is marked); not answered, the business is marked Unreachable, as before. And
    a business marked down is asked again by the banner's status, at most once a minute,
    so it clears by itself on the next look once it answers."""

    databases = {"default", "aux"}

    def setUp(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        from django.core.cache import cache
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        cache.clear()
        from command_center import install
        from insights.compat import run_as
        from insights.core.models import ConnectedBusiness
        fake = FakeERPNext()
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        self.code = ConnectedBusiness.objects.get().business_code
        self.fake = fake

    def _status(self):
        from insights.core.models import ConnectedBusiness
        return ConnectedBusiness.objects.get().status

    def _site(self, read, check):
        """requests.get/post answering a read with `read` and the quick check with `check`
        (each a status code, or an exception class to raise); every call is counted."""
        calls = []

        def call(url, headers=None, params=None, data=None, json=None, timeout=None):
            method = url.split("/api/method/", 1)[1]
            calls.append(method)
            how = check if method == "frappe.auth.get_logged_user" else read
            if isinstance(how, type) and issubclass(how, Exception):
                raise how("scratch")
            if how == 200:
                return self.fake("GET")(url, headers=headers, params=params, json=json)
            return _R(how, {"exc": "x"})
        return call, calls

    def _read(self, read, check):
        from command_center.connectors.registry import connector_for
        from insights.compat import run_as
        call, calls = self._site(read, check)
        with mock.patch("requests.get", call), mock.patch("requests.post", call), \
                mock.patch("time.sleep", lambda s: None), run_as("Administrator"):
            conn = connector_for(self.code)
            try:
                conn.get_list("Sales Invoice", fields=["name"], limit=1)
                return None, calls
            except Exception as e:  # noqa: BLE001
                return e, calls

    def test_a_slow_read_is_not_down(self):
        import requests
        from command_center.connectors.base import BusinessSlow, BusinessUnreachable, RequestRefused
        from command_center.kpi.live_departments import is_down
        from insights.core.models import ConnectedBusiness
        for read in (requests.ReadTimeout, 504, 500):
            e, calls = self._read(read, 200)
            self.assertIsInstance(e, BusinessSlow, read)
            self.assertNotIsInstance(e, RequestRefused, read)
            self.assertTrue(is_down(e), "the part itself waits, and the screen's others do not")
            self.assertEqual(self._status(), "Active", f"one slow read ({read}) marks nothing")
            self.assertEqual(calls.count("frappe.auth.get_logged_user"), 1, "one quick check")
        # truly down: the check fails too, and the business is marked, as before
        for read, check in ((requests.ConnectionError, requests.ConnectionError),
                            (requests.ReadTimeout, requests.ConnectTimeout), (503, 503)):
            ConnectedBusiness.objects.update(status="Active")
            e, _ = self._read(read, check)
            self.assertIsInstance(e, BusinessUnreachable)
            self.assertNotIsInstance(e, BusinessSlow, (read, check))
            self.assertEqual(self._status(), "Unreachable", (read, check))
        # a check answered by a 401 is the site answering: up, only slow
        ConnectedBusiness.objects.update(status="Active")
        e, _ = self._read(requests.ReadTimeout, 401)
        self.assertIsInstance(e, BusinessSlow)
        self.assertEqual(self._status(), "Active")

    def test_a_slow_read_on_a_screen_leaves_no_banner(self):
        import requests
        from command_center.api import panels, reach
        from insights.compat import run_as
        call, _ = self._site(requests.ReadTimeout, 200)
        with mock.patch("requests.get", call), mock.patch("requests.post", call), \
                mock.patch("time.sleep", lambda s: None), run_as("Administrator"):
            out = panels.get("proc", self.code)
            st = reach.status(self.code)
        self.assertEqual(out["panels"]["Open Purchase Orders"]["kind"], "unreachable",
                         "the part not answered says so, calmly")
        self.assertEqual(self._status(), "Active")
        self.assertTrue(st["reachable"], "no banner for a slow read")

    def test_a_stale_mark_clears_on_the_next_look(self):
        import requests
        from django.core.cache import cache
        from command_center.api import reach
        from insights.compat import run_as
        from insights.core.models import ConnectedBusiness
        ConnectedBusiness.objects.update(status="Unreachable", last_error="timed out")
        cache.clear()
        # still down: asked once, then not again inside the minute
        call, calls = self._site(requests.ConnectionError, requests.ConnectionError)
        with mock.patch("requests.get", call), mock.patch("requests.post", call), \
                run_as("Administrator"):
            self.assertFalse(reach.status(self.code)["reachable"])
            self.assertFalse(reach.status(self.code)["reachable"])
        self.assertEqual(calls, ["frappe.auth.get_logged_user"], calls)
        # it answers again: the next look past the minute finds it, and clears the mark
        cache.clear()
        call, calls = self._site(200, 200)
        with mock.patch("requests.get", call), mock.patch("requests.post", call), \
                run_as("Administrator"):
            st = reach.status(self.code)
        self.assertTrue(st["reachable"])
        self.assertIsNone(st["since"])
        self.assertEqual(self._status(), "Active")
        # Retry is the same one quick check, now
        ConnectedBusiness.objects.update(status="Unreachable")
        call, calls = self._site(200, 200)
        with mock.patch("requests.get", call), mock.patch("requests.post", call), \
                run_as("Administrator"):
            self.assertTrue(reach.retry(self.code)["reachable"])
        self.assertEqual(calls, ["frappe.auth.get_logged_user"])

    def test_the_words_are_calm(self):
        from command_center.api import statements, work
        from command_center.kpi.live_departments import unreachable_status, waiting_words
        said = [unreachable_status(None)["message"], waiting_words("Test Medical Ltd"),
                work._unreachable(self.code, None)["reason"],
                statements._Ctx(self.code).unreachable()["message"]]
        for text in said:
            self.assertIn("taking longer than usual to answer", text)
            for loud in ("can't reach", "cannot reach", "unreachable", "not answering"):
                self.assertNotIn(loud, text.lower())


class RefusingERPNext(FakeERPNext):
    """An ERPNext whose API user may not read some record types (Gigmann's refuses Issue
    and Issue Type): HTTP 403 with Frappe's PermissionError, or 401 for a revoked key."""

    def __init__(self, refuse=(), status=403):
        super().__init__()
        self.refuse, self.status = set(refuse), status

    def answer(self, m, p):
        if p.get("doctype") in self.refuse:
            return _R(self.status, {"exception": f"frappe.exceptions.PermissionError: No permission "
                                                 f"for {p.get('doctype')}"})
        return super().answer(m, p)


class NoAccessIsNotFailed(TransactionTestCase):
    """A figure the business's ERPNext refuses by permission is not "Failed": its state is
    no_access, naming the record type refused, with a guide to giving the platform's API
    user read access to it (Customer Service -> Equipment Down on Gigmann); a panel
    refused so shows the same guide."""

    databases = {"default", "aux"}

    def _business(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        from command_center import install
        from insights.compat import run_as
        fake = FakeERPNext()
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                return install.register_business("Test Medical Ltd", "https://erp.test", "key",
                                                 "s3cret")["code"]

    def _with(self, fake, fn):
        from insights.compat import run_as
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                return fn()

    def test_the_exception_names_the_record_type(self):
        from command_center.connectors.base import RemotePermissionDenied
        from command_center.connectors.registry import connector_for
        code = self._business()

        def read():
            with self.assertRaises(RemotePermissionDenied) as caught:
                connector_for(code).get_list("Issue Type", fields=["name"], limit=5)
            return caught.exception
        e = self._with(RefusingERPNext({"Issue Type"}), read)
        self.assertEqual((e.doctype, e.status), ("Issue Type", 403))
        # later, the key revoked: a refusal kept from before is forgotten first, as Load
        # Now does (connectors/remote.py keeps a 403 for six hours, never a 401)
        self._with(FakeERPNext(), lambda: connector_for(code).forget_refusals())
        e = self._with(RefusingERPNext({"Issue Type"}, status=401), read)
        self.assertEqual(e.status, 401)
        # a request that names no doctype: the site's own words name it
        from command_center.connectors.remote import _refused_doctype
        self.assertEqual(_refused_doctype(" (Insufficient Permission for <strong>Issue</strong>)"), "Issue")
        self.assertIsNone(_refused_doctype(" (frappe.exceptions.PermissionError)"))

    def test_live_figure(self):
        from command_center.kpi import live
        from insights.core.models import ConnectedBusiness
        code = self._business()
        out = self._with(RefusingERPNext({"Issue Type"}),
                         lambda: live.compute(["cases_equipment_down"], code, side_by_side=False))
        fig = out["cases_equipment_down"]
        st = fig["data_status"]
        self.assertEqual(st["state"], "no_access", st)
        self.assertEqual(st["doctype"], "Issue Type")
        self.assertIsNone(fig["value"])
        self.assertEqual(fig["note"], "no access to Issue Type")
        self.assertIn("read Issue Type", st["message"])
        steps = " ".join(st["guide"]["steps"])
        self.assertIn("Support Team", steps, "Issue Type is read with the Support Team role")
        self.assertIn("read access to Issue Type", steps)
        self.assertEqual(st["guide"]["href"], "https://erp.test/app/user")
        self.assertNotIn("could not be read", json.dumps(fig))
        self.assertFalse(live.complete(out), "asked again next time: access may be granted")
        self.assertEqual(ConnectedBusiness.objects.get().status, "Active", "refused is not down")
        # a revoked key: the key, not a record type, is what to fix (the 403 kept from
        # above forgotten first, as Load Now does)
        from command_center.connectors.registry import connector_for
        self._with(FakeERPNext(), lambda: connector_for(code).forget_refusals())
        out = self._with(RefusingERPNext({"Issue Type"}, status=401),
                         lambda: live.compute(["cases_equipment_down"], code, side_by_side=False))
        st = out["cases_equipment_down"]["data_status"]
        self.assertEqual(st["state"], "no_access")
        self.assertIn("refused this platform's API Key", st["message"])
        # a record type with no role on the list is still named, with Role Permission
        from command_center.guides import no_access
        from command_center.connectors.base import RemotePermissionDenied
        st = no_access(code, RemotePermissionDenied("x", doctype="Contract", status=403))
        self.assertIn("read access to Contract", " ".join(st["guide"]["steps"]))
        self.assertIn("Role Permission for Contract", " ".join(st["guide"]["steps"]))

    def test_panel(self):
        from command_center.api import panels
        from command_center.connectors.base import RemotePermissionDenied
        code = self._business()

        def refused(ctx):
            raise RemotePermissionDenied("refused", doctype="Issue", status=403)
        with mock.patch.dict(panels.SCREENS, {"cx_test": {"Open cases": refused}}):
            out = self._with(RefusingERPNext(), lambda: panels.compute("cx_test", code))
        p = out["panels"]["Open cases"]
        self.assertEqual((p["kind"], p["no_access"], p["doctype"]), ("guide", True, "Issue"))
        self.assertIn("Support Team", " ".join(p["guide"]["steps"]))
        self.assertTrue(out["_failed"], "a refused panel is asked again next time")


class KnownDownFailsFast(TransactionTestCase):
    """A business already marked Unreachable costs a screen no network wait: its live
    reads give up at once (the banner says why), while loaded-data panels still answer."""

    databases = {"default", "aux"}

    def test_no_network_call(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        from command_center import install
        from command_center.api import panels
        from insights.compat import run_as
        from insights.core.models import ConnectedBusiness
        fake = FakeERPNext()
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                code = install.register_business("Test Medical Ltd", "https://erp.test", "key",
                                                 "s3cret")["code"]
        ConnectedBusiness.objects.update(status="Unreachable")

        def no_network(*a, **k):
            raise AssertionError("a known-down business was contacted")
        with mock.patch("requests.get", no_network), mock.patch("requests.post", no_network):
            with run_as("Administrator"):
                out = panels.get("proc", code)
        # the purchase-order panels read ERPNext live: they say so, without waiting
        for title in ("Purchase Orders by Supplier", "Supplier Lead Time", "Open Purchase Orders"):
            self.assertEqual(out["panels"][title]["kind"], "unreachable", title)


class EveryErpnextVersion(TransactionTestCase):
    """One platform for ERPNext 14, 15 and 16. Reads are fitted to the site's own
    definition: a renamed field is asked for by the site's name and handed back under
    the asked-for one; an optional column the site lacks comes back empty instead of
    failing the read; a filter on a field the site lacks is never dropped."""

    databases = {"default", "aux"}

    def test_v16_shaped_site(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        from django.core.cache import cache
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        from command_center import install
        from command_center.connectors.base import RequestRefused
        from command_center.connectors.registry import connector_for
        from insights.compat import run_as
        cache.clear()
        fake = FakeERPNext()
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                code = install.register_business("Test Medical Ltd", "https://erp.test", "k",
                                                 "s")["code"]
        site = {"Issue": ["subject", "status", "sla_resolution_by", "sla_resolution_date"],
                "Employee": ["employee_name", "department", "status"],
                "Budget": ["cost_center", "account", "budget_amount", "from_fiscal_year"]}
        asked = []

        def answer(m, p):
            if m == "frappe.desk.form.load.getdoctype":
                dt = p.get("doctype")
                return _R(200, {"docs": [{"name": dt, "fields": [
                    {"fieldname": f} for f in site.get(dt, [])]}]})
            if m == "frappe.client.get_list":
                f = json.loads(p["fields"]) if isinstance(p["fields"], str) else p["fields"]
                flt = p.get("filters") or {}
                flt = json.loads(flt) if isinstance(flt, str) else flt
                asked.append((p["doctype"], list(f), flt))
                known = set(site.get(p["doctype"], [])) | {"name"}
                keys = flt.keys() if isinstance(flt, dict) else [x[0] for x in flt]
                if any(k not in known for k in list(f) + list(keys)):
                    return _R(417, {"exc": "Field not permitted in query"})
                return _R(200, {"message": [{c: f"{c}-1" for c in f}]})
            return fake.answer(m, p)
        fake.answer = answer
        with mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")), \
                mock.patch("time.sleep", lambda s: None):
            with run_as("Administrator"):
                conn = connector_for(code)
                # renamed: asked as sla_resolution_by, handed back as resolution_by
                rows = conn.get_list("Issue", fields=["name", "resolution_by", "resolution_date"],
                                     filters={"resolution_by": ["is", "set"]}, limit=5)
                self.assertEqual(rows[0]["resolution_by"], "sla_resolution_by-1")
                self.assertEqual(rows[0]["resolution_date"], "sla_resolution_date-1")
                self.assertIn("sla_resolution_by", asked[-1][2])
                # optional column the site lacks: empty, the read still succeeds
                rows = conn.get_list("Employee", fields=["name", "employee_name", "employment_type"],
                                     limit=5)
                self.assertIsNone(rows[0]["employment_type"])
                self.assertEqual(rows[0]["employee_name"], "employee_name-1")
                # a filter on a field the site lacks is never dropped: it still fails
                with self.assertRaises(RequestRefused):
                    conn.get_list("Budget", fields=["name"], filters={"fiscal_year": "2026"})


class SettingsReachEveryProcess(TransactionTestCase):
    """A setting changed in one process (Settings -> Claude key) is what every other
    process -- the other web workers, the scheduler -- uses from its next unit of work,
    without a restart."""

    databases = {"default", "aux"}

    def test_key_change_seen_without_restart(self):
        import os
        import tempfile
        import time
        from django.conf import settings
        import insights.compat as compat
        from insights.compat import run_as
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "insights.json")
            with open(path, "w") as fh:
                json.dump({**settings.CONFIG, "command_center_anthropic_key": "sk-ant-old"}, fh)
            saved = dict(settings.CONFIG)
            with mock.patch.object(settings, "CONFIG_PATH", path):
                compat._config_stamp[0] = None
                with run_as("Administrator"):
                    pass  # first look: remembers the file as it is
                # "another process" writes a new key
                time.sleep(0.01)
                with open(path, "w") as fh:
                    json.dump({**saved, "command_center_anthropic_key": "sk-ant-new"}, fh)
                os.utime(path, None)
                with run_as("Administrator"):
                    self.assertEqual(compat.conf.get("command_center_anthropic_key"), "sk-ant-new")
            settings.CONFIG.clear(); settings.CONFIG.update(saved)
            compat.conf.clear(); compat.conf.update(saved)
            compat._config_stamp[0] = None


class LeaveArithmetic(TransactionTestCase):
    """People Lookup and Leave (api/people.py) against a fake ERPNext with HR records:
    the directory's search, filters and paging; the leave balances worked by hand
    (hr_dataset), carry-forward and a pending application included; no pay or bank
    detail ever asked for or returned; guides where the HR app or the allocations are
    missing; "can't reach" when the business does not answer; and the analyst's tools.

    The same arithmetic was checked against HRMS's own Employee Leave Balance report on
    Gigmann's ERPNext (v14, HRMS 14), read-only, on 15 Nov 2026: for HR-EMP-00018,
    -00023 and -00036 every leave type's closing balance and leave taken agreed --
    including a maternity leave running from December into the year, of which the
    report counts the 62 days inside the year and the balance the whole 84."""

    databases = {"default", "aux"}

    def setUp(self):
        from django.conf import settings
        from django.core.cache import cache
        from cryptography.fernet import Fernet
        from command_center import install
        from insights.compat import run_as
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        Group.objects.get_or_create(name="Insights Dashboard Manager")
        cache.clear()
        self.fake = FakeERPNext(hr=hr_dataset())
        up = [mock.patch("requests.get", self.fake("GET")),
              mock.patch("requests.post", self.fake("POST")),
              mock.patch("time.sleep", lambda s: None)]
        for p in up:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in up])
        self.addCleanup(cache.clear)
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        U = get_user_model()
        m = U.objects.create_user("boss@test.com", "boss@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        self.c = Client()
        self.assertTrue(self.c.login(username="boss@test.com", password="a-long-test-pass-9"))

    def post(self, fn, **args):
        r = self.c.post(f"/api/method/command_center.api.people.{fn}",
                        json.dumps({"business_code": "test_medical_ltd", **args}),
                        content_type="application/json")
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:400]!r}")
        return r.json()["message"]

    def _reset(self, hr):
        from django.core.cache import cache
        cache.clear()
        self.fake.hr = hr

    def test_directory_search_filters_paging(self):
        d = self.post("directory")
        self.assertEqual(d["kind"], "directory")
        self.assertEqual((d["total"], d["on_books"]), (4, 4))
        # active people first, by name; the leaver last
        self.assertEqual([r["name"] for r in d["rows"]],
                         ["Ama Mensah", "Esi Owusu", "Kofi Boateng", "Yaw Darko"])
        ama = d["rows"][0]
        self.assertEqual(ama["reports_to_name"], "Kofi Boateng")
        self.assertTrue(ama["has_user"])
        self.assertEqual(ama["photo"], "https://erp.test/files/ama.jpg")
        self.assertEqual(d["rows"][2]["photo"], "")       # a private file is not offered
        self.assertEqual(d["rows"][3]["tenure"], "2 years 4 months")  # ends when they left
        self.assertNotIn("_user", ama)
        self.assertEqual(d["filters"]["departments"], ["Sales", "Stores"])
        self.assertEqual([r["employee"] for r in self.post("directory", q="mensah")["rows"]],
                         ["HR-EMP-001"])
        self.assertEqual(self.post("directory", q="sales north")["total"], 2)
        self.assertEqual(self.post("directory", q="HR-EMP-004")["rows"][0]["status"], "Left")
        self.assertEqual(self.post("directory", department="Stores", status="Active")["total"], 1)
        self.assertEqual(self.post("directory", status="Active")["total"], 3)
        self.assertEqual(self.post("directory", q="nobody at all")["rows"], [])
        p2 = self.post("directory", page=2, page_size=3)
        self.assertEqual((p2["page"], p2["pages"], len(p2["rows"])), (2, 2, 1))
        self.assertEqual(self.post("directory", page=9, page_size=3)["page"], 2)

    def test_leave_by_hand(self):
        from command_center.api import people as P
        prof = self.post("profile", employee="HR-EMP-001")
        self.assertEqual(prof["kind"], "profile")
        self.assertEqual(prof["leave"]["state"], "ok")
        got = {t["leave_type"]: t for t in prof["leave"]["types"]}
        self.assertEqual({k: got["Annual Leave"][k] for k in
                          ("allocated", "carried_forward", "new", "taken", "pending",
                           "remaining", "expired")},
                         {"allocated": 23, "carried_forward": 3, "new": 20, "taken": 10.5,
                          "pending": 2, "remaining": 12.5, "expired": 0})
        self.assertEqual({k: got["Sick Leave"][k] for k in ("allocated", "taken", "pending",
                                                            "remaining")},
                         {"allocated": 5, "taken": 0, "pending": 1, "remaining": 5})
        kofi = self.post("profile", employee="HR-EMP-002")["leave"]["types"][0]
        self.assertEqual({k: kofi[k] for k in ("allocated", "taken", "remaining", "expired")},
                         {"allocated": 14, "taken": 3, "remaining": 10, "expired": 1})
        # the pieces, alone: a half day, holidays out, clipping to the period
        self.assertEqual(P.leave_days(TODAY, TODAY + dt.timedelta(days=1), True,
                                      TODAY + dt.timedelta(days=1)), 1.5)
        self.assertEqual(P.leave_days(TODAY, TODAY + dt.timedelta(days=6), holidays=2), 5)
        self.assertEqual(P.leave_days(TODAY, TODAY + dt.timedelta(days=6), include_holiday=True,
                                      holidays=2), 7)
        self.assertEqual(P.leave_days(TODAY, TODAY, True), 0.5)

        # the rest of the profile
        self.assertEqual(prof["manager"]["name"], "Kofi Boateng")
        self.assertEqual([r["name"] for r in prof["reports"]], ["Esi Owusu"])
        self.assertEqual(len(prof["applications"]["items"]), 6)
        self.assertEqual(prof["attendance"]["marked"], min(3, TODAY.day))
        self.assertEqual(prof["todos"]["open"], 1)
        self.assertEqual(prof["todos"]["items"][0]["text"], "Call Ridge Hospital about the order")
        self.assertEqual(prof["todos"]["items"][0]["href"], "https://erp.test/app/sales-order/SO-00001")
        self.assertEqual(prof["appraisals"]["items"][0]["score"], 4.2)
        self.assertEqual(prof["training"]["items"][0]["event"], "Equipment Safety")
        self.assertEqual(prof["assets"]["items"][0]["asset"], "Laptop")
        self.assertEqual(prof["payroll"], {"state": "ok", "structure": True, "last_slip": _day(-15)})
        self.assertEqual(self.post("profile", employee="HR-EMP-002")["todos"]["state"], "no_user")
        self.assertEqual(self.post("profile", employee="HR-EMP-999")["kind"], "missing")

        # the overview: everyone active, who is away, what is waiting
        lv = self.post("leave_overview")
        self.assertEqual(lv["kind"], "leave")
        self.assertEqual([t["name"] for t in lv["types"]], ["Annual Leave", "Sick Leave"])
        rows = {r["employee"]: r for r in lv["rows"]}
        self.assertEqual(sorted(rows), ["HR-EMP-001", "HR-EMP-002", "HR-EMP-003"])  # no leaver
        self.assertEqual(rows["HR-EMP-001"]["balances"]["Annual Leave"]["remaining"], 12.5)
        self.assertEqual(rows["HR-EMP-002"]["balances"]["Annual Leave"]["remaining"], 10)
        self.assertEqual(lv["without"], 1)
        self.assertEqual([a["name"] for a in lv["away_today"]], ["LAP-7"])
        self.assertEqual([a["name"] for a in lv["pending"]], ["LAP-5", "LAP-6"])  # longest wait first
        self.assertEqual(lv["pending"][0]["waiting_days"], 4)
        self.assertEqual(lv["pending"][0]["approver"], "The Boss")
        self.assertEqual(sum(d["people"] for d in lv["departments"]), 3)
        # leave taken over a window, for the by-department table
        with mock.patch.object(P, "require_manager", lambda: None):
            from insights.compat import run_as
            with run_as("Administrator"):
                ctx = P._Ctx("test_medical_ltd")
                book = P._LeaveBook(ctx, ["HR-EMP-001"])
                self.assertEqual(book.taken("HR-EMP-001", TODAY - dt.timedelta(days=100), TODAY, "HL"),
                                 10.5)

    def test_no_pay_ever(self):
        # written out here, not imported: a field added to the reads must be argued for
        allowed = {"name", "employee_name", "status", "department", "designation", "branch",
                   "employment_type", "date_of_joining", "relieving_date", "reports_to",
                   "company_email", "cell_number", "user_id", "image", "holiday_list",
                   "company"}
        out = json.dumps([self.post("directory"), self.post("profile", employee="HR-EMP-001"),
                          self.post("profile", employee="HR-EMP-002"), self.post("leave_overview")])
        for secret in ("99999", "88888", "0123456789", "9876543210", "4321", "3210", "55555",
                       "7777", "private reason", "1990-01-01", "salary_mode"):
            self.assertNotIn(secret, out)
        asked = defaultdict_list(self.fake.hr_reads)
        self.assertTrue(set().union(*asked["Employee"]) <= allowed, asked["Employee"])
        self.assertEqual(set().union(*asked["Salary Slip"]), {"end_date"})
        self.assertNotIn("Salary Structure Assignment", asked)   # counted, never listed
        self.assertNotIn("gross_purchase_amount", set().union(*asked["Asset"]))
        self.assertNotIn("description", set().union(*asked["Leave Application"]))

    def test_guides_without_hrms_or_allocations(self):
        self._reset(hr_dataset(installed=False))
        self.assertEqual(self.post("directory")["total"], 4)   # Employee is ERPNext's own
        lv = self.post("leave_overview")
        self.assertEqual(lv["kind"], "guide")
        self.assertIn("HR app", lv["guide"]["text"])
        self.assertIn("Leave Type", " ".join(lv["guide"]["steps"]))
        self.assertIn("Holiday List", " ".join(lv["guide"]["steps"]))
        self.assertTrue(lv["guide"]["href"].startswith("https://erp.test/"))
        prof = self.post("profile", employee="HR-EMP-001")
        self.assertEqual(prof["leave"]["state"], "guide")
        for part in ("applications", "attendance", "appraisals", "training", "payroll"):
            self.assertEqual(prof[part]["state"], "not_installed", part)

        self._reset(hr_dataset(allocations=False))
        lv = self.post("leave_overview")
        self.assertEqual(lv["kind"], "guide")
        self.assertIn("No one has leave allocated", lv["guide"]["text"])
        self.assertIn("Leave Allocation", " ".join(lv["guide"]["steps"]))
        self.assertEqual(self.post("profile", employee="HR-EMP-001")["leave"]["state"], "none")

        self._reset({"installed": True, "Employee": []})
        self.assertEqual(self.post("directory")["kind"], "guide")

    def test_analyst_tools(self):
        from command_center.ask import tools
        from insights.compat import run_as
        with run_as("boss@test.com"):
            one = tools.run("leave", {"person": "ama"}, "test_medical_ltd")
            self.assertTrue(one["answered"])
            annual = [t for t in one["leave"]["types"] if t["leave_type"] == "Annual Leave"][0]
            self.assertEqual(annual["remaining"], 12.5)
            everyone = tools.run("leave", {}, "test_medical_ltd")
            self.assertEqual([a["employee_name"] for a in everyone["away_this_week"]], ["Esi Owusu"])
            self.assertEqual(len(everyone["pending_approval"]), 2)
            found = tools.run("people", {"text": "kofi"}, "test_medical_ltd")
            self.assertEqual(found["people"][0]["designation"], "Store Manager")
            self.assertNotIn("0200000001", json.dumps(tools.run("people", {}, "test_medical_ltd")))
            self.assertFalse(tools.run("leave", {"person": "nobody"}, "test_medical_ltd")["answered"])
        self.assertIn("leave", [d["name"] for d in tools.declarations()])

    def test_managers_only_and_unreachable(self):
        import requests
        U = get_user_model()
        U.objects.create_user("clerk@test.com", "clerk@test.com", "a-long-test-pass-8")
        c2 = Client()
        c2.login(username="clerk@test.com", password="a-long-test-pass-8")
        r = c2.post("/api/method/command_center.api.people.directory", "{}",
                    content_type="application/json")
        self.assertNotEqual(r.status_code, 200)

        def down(*a, **k):
            raise requests.ConnectionError("no route to host")
        from django.core.cache import cache
        cache.clear()
        with mock.patch("requests.get", down), mock.patch("requests.post", down):
            for fn, args in (("directory", {}), ("profile", {"employee": "HR-EMP-001"}),
                             ("leave_overview", {})):
                got = self.post(fn, **args)
                self.assertEqual(got["kind"], "unreachable", fn)
                self.assertEqual(got["business"], "Test Medical Ltd", fn)


def defaultdict_list(reads):
    """(doctype, fields) reads -> doctype: [set of fields asked, per read]."""
    out = {}
    for doctype, fields in reads:
        out.setdefault(doctype, []).append(set(fields))
    return out

# ---------------------------------------------------------------------------------------
# Recommendations (command_center/recommend/): every rule on crafted data, the ranking,
# the lifecycle, the bell, Settings, the Daily Brief and the digest.
# ---------------------------------------------------------------------------------------
REC_CODE = "test_medical_ltd"


class _RecReader:
    """The business's ERPNext as the recommendation rules read it, answering from a table
    of rows per doctype (each row cut to the fields asked for)."""

    local = False

    def __init__(self, live, fail=()):
        self.live, self.fail, self.code = live, set(fail), REC_CODE
        self.conn = self

    base_url = "https://erp.test"

    def get_list(self, doctype, filters=None, fields=None, group_by=None, limit=None,
                 parent_doctype=None, order_by=None, **kw):
        if doctype in self.fail:
            raise RuntimeError(f"{doctype} refused")
        rows = self.live.get(doctype) or []
        rows = rows(filters or {}) if callable(rows) else rows
        cols = [re.split(r"\s+as\s+", str(f))[-1].strip() for f in (fields or ["name"])]
        return [{c: r.get(c) for c in cols} for r in rows]

    def all(self, doctype, filters=None, fields=None, limit=100000, parent=None, order_by=None):
        return self.get_list(doctype, filters, fields)

    def count(self, doctype, filters=None):
        return len(self.get_list(doctype, filters))

    def get_count(self, doctype, filters=None):
        return self.count(doctype, filters)

    def has(self, doctype):
        return True


class Recommendations(TransactionTestCase):
    databases = {"default", "aux"}
    MOD = "command_center.api.recommend"
    setUp_settings = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call
    _ok = SettingsPage._ok
    _refused = SettingsPage._refused

    def setUp(self):
        self.setUp_settings()
        from command_center import install
        from insights.compat import run_as
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        self.live = self._live()
        self.reader = _RecReader(self.live)
        from command_center.recommend import engine
        real = engine._context

        def ctx(code):
            c = real(code)
            c._reader = self.reader
            return c
        p = mock.patch.object(engine, "_context", ctx)
        p.start()
        self.patches.append(p)
        # "Promised to customers, not ordered" reads the order coverage (coverage.py),
        # here from crafted rows: one order line nothing covers.
        from command_center import coverage
        self.cover = cover_rows(minimal=True)
        cover_reader = _RecReader(self.cover)
        p = mock.patch.object(coverage, "get",
                              lambda code=None, reader=None: coverage.compute(code, cover_reader))
        p.start()
        self.patches.append(p)
        self._rich()

    # ------------------------------------------------------------------ the crafted data
    def _fact(self, model, **kw):
        import uuid
        key = uuid.uuid4().hex
        kw.setdefault("src_docstatus", 1)
        if hasattr(model, "as_of_date"):
            kw.setdefault("as_of_date", TODAY)
        return model.objects.create(name=key, fact_key=key, business_code=REC_CODE, **kw)

    def _rich(self):
        from insights.core import models as M
        d = lambda n: TODAY - dt.timedelta(days=n)  # noqa: E731
        PB = M.CommandCenterFactPartyBalance
        self._fact(PB, party_type="Customer", party="Alpha Clinic", ledger_balance=150000,
                   owed=150000, open_invoices=160000, unmatched_payments=10000,
                   unmatched_payment_count=2, overdue=130000, d90_plus=120000, not_due=20000,
                   oldest_due_after_matching=d(200))
        self._fact(PB, party_type="Customer", party="Beta Hospital", ledger_balance=-5000,
                   in_credit=5000)
        self._fact(PB, party_type="Supplier", party="Sup One", ledger_balance=200000,
                   owed=200000, open_invoices=208000, unmatched_payments=8000,
                   unmatched_payment_count=1, overdue=150000, d90_plus=50000, not_due=50000)
        self._fact(PB, party_type="Supplier", party="Sup Two", ledger_balance=-1000, in_credit=1000)
        SI, SL = M.CommandCenterFactSalesInvoice, M.CommandCenterFactSalesInvoiceLine
        self._fact(SI, src_name="SI-NEW", customer="Alpha Clinic", posting_date=d(5),
                   base_grand_total=2000, outstanding_amount=2000)
        for i, n in enumerate((450, 400, 330, 250, 120)):
            self._fact(SI, src_name=f"SI-G{i}", customer="Gamma Labs", posting_date=d(n),
                       base_grand_total=8000)
        for i in range(2):
            self._fact(SI, src_name=f"SI-D{i}", customer="Delta", posting_date=d(30),
                       base_grand_total=1500, src_docstatus=0)
        last_month_end = TODAY.replace(day=1) - dt.timedelta(days=1)
        last_month = last_month_end.replace(day=10)
        ly = last_month.replace(year=last_month.year - 1)
        line = lambda **kw: self._fact(SL, src_name=kw.pop("inv", "SI-L"), **kw)  # noqa: E731
        line(posting_date=last_month, item_group="Monitors", item_code="MON-1", customer="C1",
             base_net_amount=5000, base_margin_amount=1000, has_cost=1)
        line(posting_date=ly, item_group="Monitors", item_code="MON-1", customer="C1",
             base_net_amount=50000, base_margin_amount=10000, has_cost=1)
        for i, c in enumerate(("C1", "C2", "C3", "C4", "C5", "C6")):
            line(posting_date=d(40), item_group="Consumables", item_code="CON-1", customer=c,
                 base_net_amount=1000 * (i + 1), base_margin_amount=200, has_cost=1)
        line(posting_date=last_month, item_group="Beds", item_code="BED-1", customer="C2",
             base_net_amount=30000, base_margin_amount=3000, has_cost=1)
        line(posting_date=last_month.replace(year=last_month.year - 1) - dt.timedelta(days=40),
             item_group="Beds", item_code="BED-1", customer="C2", base_net_amount=30000,
             base_margin_amount=9000, has_cost=1)
        line(posting_date=d(20), item_group="Beds", item_code="BED-2", customer="C3",
             base_net_amount=1000, base_margin_amount=-2000, has_cost=1)
        line(posting_date=d(60), item_group="Services", item_code="SRV-1", customer="C4",
             base_net_amount=20000, base_margin_amount=0, has_cost=0)
        PA = M.CommandCenterFactPaymentAllocation
        for i in range(20):
            self._fact(PA, payment_type="Receive", against_doctype="Sales Invoice",
                       posting_date=d(10 + i), days_to_pay=40, allocated_amount=100)
            self._fact(PA, payment_type="Receive", against_doctype="Sales Invoice",
                       posting_date=d(100 + i), days_to_pay=10, allocated_amount=100)
        SO = M.CommandCenterFactSalesOrder
        self._fact(SO, src_name="SO-LATE", customer="Alpha Clinic", is_open=1, days_late=10,
                   lateness_bucket="0-30", undelivered_value=7000, base_grand_total=7000)
        self._fact(SO, src_name="SO-DONE", customer="C2", is_open=1, per_delivered=100,
                   unbilled_value=4000, delivered_unbilled_value=4000, base_grand_total=4000,
                   lateness_bucket="Not due")
        SB = M.CommandCenterFactStockBalance
        self._fact(SB, item_code="ITEM-SLOW", warehouse="Stores", actual_qty=10,
                   stock_value=20000, has_valuation=1)
        self._fact(SB, item_code="ITEM-FAST", warehouse="Stores", actual_qty=5,
                   stock_value=500, has_valuation=1)
        self._fact(SB, item_code="ITEM-RES", warehouse="Stores", actual_qty=2, reserved_qty=10,
                   stock_value=200, has_valuation=1)
        self._fact(SB, item_code="ITEM-NOVAL", warehouse="Stores", actual_qty=3,
                   stock_value=0, has_valuation=0)
        self._fact(M.CommandCenterFactTask, src_name="T-1", is_open=1, days_late=12,
                   assigned_to="eng@test.com", exp_end_date=d(12))
        for i in range(3):
            self._fact(M.CommandCenterFactPerson, src_name=f"E-{i}", status="Left",
                       department="Sales", relieving_date=d(20 + i), is_active=0)
        self._fact(M.CommandCenterFactPerson, src_name="E-9", status="Active",
                   department="Sales Dept", is_active=1)
        self._fact(M.CommandCenterFactPurchaseInvoice, src_name="PINV-1", supplier="Sup One",
                   outstanding_amount=5000, base_grand_total=5000, posting_date=d(30))
        PL = M.CommandCenterFactPurchaseInvoiceLine
        for s, v in (("Sup One", 80000), ("Sup Two", 10000), ("Sup Three", 5000)):
            self._fact(PL, src_name="PINV-L", supplier=s, posting_date=d(50), base_net_amount=v)

    def _live(self):
        d = lambda n: str(TODAY - dt.timedelta(days=n))  # noqa: E731
        now = dt.datetime.now()

        def pos(f):
            if f.get("docstatus") == 0:
                return [{"name": f"PO-W{i}", "workflow_state": "Pending DIR Approval",
                         "creation": (now - dt.timedelta(days=70)).strftime("%Y-%m-%d %H:%M:%S"),
                         "base_grand_total": 30000} for i in range(3)]
            if "name" in f:
                # The change history's read of the documents its steps name (kpi/history.py)
                return [{"name": "PO-1", "owner": "a@test.com", "docstatus": 1}]
            return [{"name": "PO-1", "supplier": "Sup One", "base_grand_total": 9000,
                     "base_net_total": 9000,
                     "transaction_date": d(60), "schedule_date": d(30), "per_received": 0,
                     "per_billed": 0, "status": "To Receive and Bill"}]
        return {
            # sales only: the Stock Entry read (consumption, net per entry) finds none
            "Stock Ledger Entry": lambda f: ([] if f.get("voucher_type") == "Stock Entry" else
                                             [{"item_code": "ITEM-FAST", "out_qty": -90, "moves": 9}]),
            "Account": [{"name": "Bank - T"}],
            "GL Entry": [{"account": "Bank - T", "debit_total": 30000, "credit_total": 10000}],
            "Sales Invoice Item": [{"parent": "SI-X", "item_code": "CON-1", "qty": 200,
                                    "price_list_rate": 100, "rate": 50, "pricing_rules": ""}],
            "Batch": [{"name": "B1", "item": "ITEM-FAST", "expiry_date": str(TODAY + dt.timedelta(days=10)),
                       "batch_qty": 5}],
            "Purchase Order": pos,
            "Purchase Order Item": [{"parent": "PO-1", "item_code": "ITEM-SLOW", "qty": 10,
                                     "received_qty": 0, "base_net_amount": 9000,
                                     "base_net_rate": 900, "amount": 9000, "billed_amt": 0}],
            "Purchase Invoice Item": [{"parent": "PINV-1", "purchase_order": None,
                                       "purchase_receipt": None}],
            "Purchase Invoice": [{"name": "PINV-1", "update_stock": 0}],
            "Workflow": [{"name": "PO WF", "document_type": "Purchase Order",
                          "workflow_state_field": "workflow_state"}],
            "Workflow Document State": [
                {"parent": "PO WF", "idx": 1, "state": "Draft", "doc_status": "0"},
                {"parent": "PO WF", "idx": 2, "state": "Pending DIR Approval", "doc_status": "0"},
                {"parent": "PO WF", "idx": 3, "state": "Approved", "doc_status": "1"},
                {"parent": "PO WF", "idx": 4, "state": "Rejected by DIR", "doc_status": "0"}],
            "Version": [{"ref_doctype": "Purchase Order", "docname": "PO-1", "owner": "a@test.com"}],
            "Department": [{"name": "Sales Dept"}, {"name": "Sales"}],
        }

    def _quiet(self):
        from django.core.cache import cache
        from insights.core import models as M
        for name in dir(M):
            model = getattr(M, name)
            if name.startswith("CommandCenterFact"):
                model.objects.filter(business_code=REC_CODE).delete()
        self.live.clear()
        self.cover.clear()
        cache.clear()

    def _compute(self):
        from command_center.recommend import engine
        from insights.compat import run_as
        with run_as("Administrator"):
            return engine.compute(REC_CODE)

    # ------------------------------------------------------------------ the tests
    def test_every_rule_fires_and_stays_silent(self):
        from command_center.recommend.rules import RULES
        out = self._compute()
        self.assertEqual(out["failed"], {}, out["failed"])
        fired = {r["rule"] for r in out["recs"]}
        missing = [r.rule_id for r in RULES if r.rule_id not in fired]
        self.assertEqual(missing, [], f"rules that did not fire on crafted data: {missing}")
        for r in out["recs"]:
            for k in ("id", "rule", "area", "severity", "title", "why", "what_to_do",
                      "how_in_erpnext", "ask", "drill", "owner_role", "money_at_stake"):
                self.assertIn(k, r, f"{r['rule']} has no {k}")
            self.assertIsInstance(r["money_at_stake"], float)
            self.assertTrue(2 <= len(r["what_to_do"]) <= 4, r["rule"])
            self.assertTrue(r["how_in_erpnext"].get("steps"), r["rule"])
            self.assertTrue(r["title"].endswith("."), r["title"])
            self.assertEqual(r["currency"], "GHS")
            self.assertNotRegex(r["why"] + r["title"], r"\bnan\b|None|\{", r["rule"])
        by = {}
        for r in out["recs"]:
            by.setdefault(r["rule"], r)        # ranked: the largest of each rule first
        self.assertTrue(by["unmatched_receipts"]["how_in_erpnext"]["href"].endswith(
            "/app/payment-reconciliation"))
        self.assertEqual(by["unmatched_receipts"]["money_at_stake"], 10000)
        self.assertEqual(by["customers_in_credit"]["money_at_stake"], 5000)
        self.assertEqual(by["overdue_customers"]["severity"], "crit")
        self.assertEqual(by["supplier_payments_due"]["severity"], "crit")   # due > bank 20,000
        self.assertIn("GHS 20,000", by["supplier_payments_due"]["why"])
        self.assertEqual(by["approvals_bottleneck"]["money_at_stake"], 90000)
        self.assertIn("Pending DIR Approval", by["approvals_bottleneck"]["title"])
        self.assertEqual(by["discounts_outside_price_list"]["money_at_stake"], 10000)
        self.assertEqual(by["sales_falling"]["money_at_stake"], 45000)
        # what is owed is the ledger: the unmatched customer's rec says both figures
        self.assertIn("GHS 160,000", by["unmatched_receipts"]["why"])
        self.assertIn("GHS 150,000", by["unmatched_receipts"]["why"])

        self._quiet()
        out = self._compute()
        self.assertEqual((out["recs"], out["failed"]), ([], {}))

    def test_thresholds_and_switches(self):
        from command_center.recommend import engine
        conf = engine.settings(REC_CODE)
        conf["rules"]["unmatched_receipts"]["params"]["amount"] = 10000   # not more than
        conf["rules"]["customers_in_credit"]["enabled"] = False
        engine.save_settings(REC_CODE, conf)
        fired = {r["rule"] for r in self._compute()["recs"]}
        self.assertNotIn("unmatched_receipts", fired)
        self.assertNotIn("customers_in_credit", fired)
        self.assertIn("overdue_customers", fired)

    def test_ranking(self):
        from command_center.recommend.engine import rank
        recs = rank([{"id": "a", "score": 100, "severity": "med"},
                     {"id": "b", "score": 700, "severity": "high"},
                     {"id": "c", "score": 0, "severity": "crit", "count": 4},
                     {"id": "d", "score": 0, "severity": "info", "count": 9}])
        self.assertEqual([r["id"] for r in recs], ["b", "a", "c", "d"])
        out = self._compute()["recs"]
        scores = [r["score"] for r in out]
        self.assertEqual(scores, sorted(scores, reverse=True))
        top = out[0]
        self.assertEqual(top["rule"], "supplier_payments_due")   # 200k at stake, critical

    def test_lifecycle(self):
        from command_center.api import recommend as api
        from command_center.recommend import engine
        from insights.compat import run_as
        from insights.core.models import CommandCenterRecommendation as R

        with run_as("boss@test.com"):
            engine.refresh(REC_CODE)
            shown = {r["id"]: r for r in engine.visible(REC_CODE)}
            self.assertIn("unmatched_receipts", shown)
            n = R.objects.count()
            engine.refresh(REC_CODE)                          # the same condition: no new rows
            self.assertEqual(R.objects.count(), n)
            api.act(shown["unmatched_receipts"]["name"], "done")
            api.act(shown["customers_in_credit"]["name"], "snooze", days=7)
            api.act(shown["credit_hold"]["name"], "not_relevant", reason="cash customers")
            with self.assertRaises(Exception):
                api.act(shown["late_orders"]["name"], "snooze", days=3)
            ids = {r["id"] for r in engine.visible(REC_CODE)}
            self.assertFalse({"unmatched_receipts", "customers_in_credit", "credit_hold"} & ids)
            # a snooze whose date has come is open again; Done still there after a week is too
            R.objects.filter(rec_key="customers_in_credit").update(snoozed_until=TODAY - dt.timedelta(days=1))
            R.objects.filter(rec_key="unmatched_receipts").update(
                acted_on=dt.datetime.now() - dt.timedelta(days=8))
            engine.refresh(REC_CODE)
            again = {r["id"]: r for r in engine.visible(REC_CODE)}
            self.assertIn("customers_in_credit", again)
            self.assertEqual(again["unmatched_receipts"]["reopened_after_done"],
                             str((dt.datetime.now() - dt.timedelta(days=8)).date()))
            # a rule that cannot be read resolves nothing
            self.reader.fail.add("Workflow")
            engine.refresh(REC_CODE)
            self.assertTrue(R.objects.filter(rule="approvals_bottleneck", resolved_on__isnull=True).exists())
            self.reader.fail.clear()
            # the condition clears: Resolved, kept as history; Not Relevant keeps its word
            from insights.core.models import CommandCenterFactPartyBalance as PB
            PB.objects.filter(party="Alpha Clinic").update(unmatched_payments=0,
                                                           unmatched_payment_count=0, d90_plus=0)
            engine.refresh(REC_CODE)
            gone = R.objects.get(rec_key="unmatched_receipts")
            self.assertEqual(gone.status, "Resolved")
            self.assertIsNotNone(gone.resolved_on)
            self.assertEqual(R.objects.get(rec_key="credit_hold").status, "Not Relevant")
            self.assertIn("unmatched_receipts", {r["id"] for r in engine.history(REC_CODE)})
            # it comes back: a new row, Open
            PB.objects.filter(party="Alpha Clinic").update(unmatched_payments=10000,
                                                           unmatched_payment_count=2)
            engine.refresh(REC_CODE)
            self.assertEqual(R.objects.filter(rec_key="unmatched_receipts").count(), 2)
            # Not Relevant twice for one rule: the administrator is told to raise it
            self.assertEqual(engine.suggestions(REC_CODE), {})
            api.act(R.objects.get(rec_key="unmatched_receipts", resolved_on__isnull=True).name,
                    "not_relevant")
            api.act(R.objects.get(rec_key="unmatched_supplier_payments").name, "not_relevant")
            R.objects.filter(rec_key="unmatched_supplier_payments").update(rule="unmatched_receipts")
            self.assertEqual(engine.suggestions(REC_CODE), {"unmatched_receipts": 2})
        view = self._ok_settings("recommendations")
        rule = next(r for r in view["rules"] if r["rule_id"] == "unmatched_receipts")
        self.assertIn("consider raising", rule["suggestion"])

    def test_screens_and_bell(self):
        from command_center.alerts.engine import DOCTYPE
        import frappe
        from insights.compat import run_as
        r = self._call(self.manager, "current", business_code=REC_CODE)
        self.assertEqual(r.status_code, 200, r.content[:300])
        got = r.json()["message"]
        self.assertTrue(got["recommendations"])
        self.assertIsNone(got["brief"])                     # off by default
        crit = {x["rule"] for x in self._call(self.manager, "critical",
                                              business_code=REC_CODE).json()["message"]["recommendations"]}
        self.assertIn("overdue_customers", crit)
        self.assertIn("supplier_payments_due", crit)
        # an open alert on the same issue: the bell shows the alert, not this too
        with run_as("Administrator"):
            frappe.get_doc({"doctype": DOCTYPE, "rule": "Overdue receivables",
                            "business_code": REC_CODE, "dedupe_key": "all", "status": "Raised",
                            "severity": "crit", "title": "x"}).insert(ignore_permissions=True)
        crit = {x["rule"] for x in self._call(self.manager, "critical",
                                              business_code=REC_CODE).json()["message"]["recommendations"]}
        self.assertNotIn("overdue_customers", crit)
        self.assertIn("supplier_payments_due", crit)
        # the finding boxes: the area's largest first, the screen's own where it has none
        from command_center.api.panels import FINDINGS, _Ctx
        with run_as("manager@test.com"):
            proc = FINDINGS["proc"](_Ctx(REC_CODE))
            self.assertEqual(len(proc), 2)
            self.assertTrue(all(f["title"] and f["text"] and f["ask"] for f in proc))
            names = [f["title"] for f in proc]
            self.assertTrue(all("buying" in t or "bill" in t or "suppliers" in t
                                or "purchase order" in t for t in names), names)
            self.assertFalse(hasattr(FINDINGS["cx"], "fallback"))
        # an area with nothing open: the screen's own findings, as before
        from command_center.recommend import engine
        from command_center.recommend.rules import RULES
        conf = engine.settings(REC_CODE)
        for rule in RULES:
            if rule.area == "buying":
                conf["rules"][rule.rule_id]["enabled"] = False
        engine.save_settings(REC_CODE, conf)
        with run_as("manager@test.com"):
            proc = FINDINGS["proc"](_Ctx(REC_CODE))
            self.assertEqual(proc, [f for f in FINDINGS["proc"].fallback(_Ctx(REC_CODE)) if f][:2])
        # someone without the role is refused
        self.assertEqual(self._call(Client(), "current").status_code, 401)

    def _ok_settings(self, fn, **args):
        r = self.admin.post(f"/api/method/insights.core.platform_settings.{fn}", json.dumps(args),
                            content_type="application/json")
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:400]!r}")
        return r.json()["message"]

    def test_settings(self):
        view = self._ok_settings("recommendations")
        self.assertEqual(view["business_code"], REC_CODE)
        self.assertTrue(view["digest"])
        self.assertFalse(view["brief"])
        self.assertIn("one Claude request per business per day", view["brief_cost"])
        for fn in ("recommendations", "set_recommendations", "write_brief_now"):
            r = self.manager.post(f"/api/method/insights.core.platform_settings.{fn}", "{}",
                                  content_type="application/json")
            self.assertEqual(r.status_code, 403, fn)
        r = self.admin.post("/api/method/insights.core.platform_settings.set_recommendations",
                            json.dumps({"business_code": REC_CODE, "rules": json.dumps(
                                {"unmatched_receipts": {"params": {"amount": "lots"}}})}),
                            content_type="application/json")
        self.assertEqual(r.status_code, 417)
        view = self._ok_settings("set_recommendations", business_code=REC_CODE, brief=1,
                                 rules=json.dumps({"unmatched_receipts": {"params": {"amount": 50000}},
                                                   "leavers_trend": {"enabled": False}}))
        rule = {r["rule_id"]: r for r in view["rules"]}
        self.assertEqual(rule["unmatched_receipts"]["params"][0]["value"], 50000)
        self.assertFalse(rule["leavers_trend"]["enabled"])
        self.assertTrue(view["brief"])
        fired = {r["rule"] for r in self._compute()["recs"]}
        self.assertNotIn("unmatched_receipts", fired)
        self.assertNotIn("leavers_trend", fired)
        whats = " | ".join(c["what"] for c in self._ok_settings("changes"))
        self.assertIn("Daily Brief by Claude on", whats)

    def test_daily_brief_uses_only_engine_numbers(self):
        from command_center.recommend import daily, engine
        from insights.compat import run_as
        conf = engine.settings(REC_CODE)
        conf["brief"] = True
        engine.save_settings(REC_CODE, conf)
        seen = {}

        def fake(static, text, kind="analyst", **kw):
            seen.update(static=static, text=text, kind=kind)
            return seen.get("reply"), None
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            recs = engine.visible(REC_CODE)
            with mock.patch("command_center.ask.claude.configured", lambda: True), \
                    mock.patch("command_center.ask.llm.provider", lambda: "claude"), \
                    mock.patch("command_center.ask.claude.complete", fake):
                seen["reply"] = "Little changed.\n1. Pay GHS 999,999 to the bank."
                bad = daily.write_brief(REC_CODE)
                self.assertIsNone(bad["text"])
                self.assertIn("999999", bad["error"])
                first = recs[0]
                money = f"GHS {first['money_at_stake']:,.0f}"
                seen["reply"] = f"This is the first brief.\n1. {first['title']} {money}."
                good = daily.write_brief(REC_CODE)
        self.assertEqual(good["text"], seen["reply"])
        self.assertEqual(seen["kind"], "analyst")
        self.assertIn("Use only the numbers given", seen["static"])
        # every number in what Claude was given came from the engine or the figures
        from command_center.kpi.engine import evaluate_set
        figs = evaluate_set([k for k, _ in daily.BRIEF_FIGURES], REC_CODE)
        source = " ".join([r["title"] + " " + r["why"] + " " + " ".join(r["what_to_do"])
                           + f" GHS {r['money_at_stake']:,.0f}" for r in recs]
                          + [f"GHS {float(f['value']):,.0f}" for f in figs.values()
                             if f.get("value") is not None]
                          + [TODAY.strftime("%-d %B %Y")])
        from command_center.recommend import numbers
        stray = numbers.problems(seen["text"], numbers.Given().text(source))
        self.assertEqual(stray, [], f"numbers given to Claude that the engine did not make: {stray}")
        shown = self._call(self.manager, "current", business_code=REC_CODE).json()["message"]["brief"]
        self.assertEqual(shown["text"], seen["reply"])

    def test_digest_email(self):
        import smtplib  # noqa: F401
        from command_center.recommend import daily, engine
        from insights.compat import run_as
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            # not set up: recorded, not raised
            state = daily.send_digest(REC_CODE)
            self.assertFalse(state["ok"])
            self.assertIn("Email is not set up", state["says"])
            mail = {"host": "smtp.test.com", "port": 587, "security": "starttls",
                    "user": "reports@test.com", "password": "pw-12345", "sender": "reports@test.com"}
            with mock.patch("insights.compat.runtime.mail_config", lambda: dict(mail)), \
                    mock.patch("smtplib.SMTP") as smtp:
                state = daily.send_digest(REC_CODE)
            self.assertTrue(state["ok"], state)
            sent = smtp.return_value.send_message.call_args[0][0]
            self.assertIn("manager@test.com", sent["To"])
            self.assertIn("new recommendation", sent["Subject"])
            body = sent.get_body(("html",)).get_content()
            self.assertIn("New since the last digest", body)
            self.assertIn(engine.visible(REC_CODE)[0]["title"].replace("'", "&#x27;")[:30], body)
            # switched off: nothing is sent by the daily run
            conf = engine.settings(REC_CODE)
            conf["digest"] = False
            engine.save_settings(REC_CODE, conf)
            with mock.patch("insights.compat.runtime.mail_config", lambda: dict(mail)), \
                    mock.patch("smtplib.SMTP") as smtp:
                daily.send_digests()
            smtp.assert_not_called()

    def test_analyst_reads_them_without_writing(self):
        from command_center.ask import tools
        from insights.compat import run_as
        from insights.core.models import CommandCenterRecommendation as R
        with run_as("manager@test.com"):
            got = tools.run("current_recommendations", {}, REC_CODE)
        self.assertEqual(R.objects.count(), 0)
        self.assertTrue(got["recommendations"])
        self.assertIn("current_recommendations", [d["name"] for d in tools.declarations()])
        money = [r.get("money_at_stake") or 0 for r in got["recommendations"]]
        self.assertEqual(money, sorted(money, reverse=True))

    def test_home_and_summary_have_their_slots(self):
        from pathlib import Path
        views = json.loads((Path(__file__).resolve().parent.parent / "frontend" / "src" / "legacy"
                            / "views.json").read_text())
        self.assertIn('data-rec="top"', views["command"])
        self.assertIn('data-rec="all"', views["brief"])
        self.assertIn('id="rec-brief"', views["brief"])


class FinancialStatements(TransactionTestCase):
    """The Finances screen's statements: ERPNext's own Profit and Loss Statement, Balance
    Sheet, Trial Balance and Cash Flow, read from the business's site and added up the way
    their trees say -- gross and net profit, the balance check, the ratios -- with a guide
    where a report cannot run and the "can't reach" state where the site does not answer."""

    databases = {"default", "aux"}

    def setUp(self):
        from cryptography.fernet import Fernet
        from django.conf import settings
        from django.core.cache import cache
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        cache.clear()
        Group.objects.get_or_create(name="Insights Dashboard Manager")
        self.fake = FakeERPNext()
        self.patches = [mock.patch("requests.get", self.fake("GET")),
                        mock.patch("requests.post", self.fake("POST")),
                        mock.patch("time.sleep", lambda s: None)]
        for p in self.patches:
            p.start()
        from command_center import install
        from insights.compat import run_as
        with run_as("Administrator"):
            self.code = install.register_business("Test Medical Ltd", "https://erp.test", "key",
                                                  "s3cret")["code"]

    def tearDown(self):
        from django.core.cache import cache
        for p in self.patches:
            p.stop()
        cache.clear()

    def _get(self, **kw):
        from command_center.api import statements
        from insights.compat import run_as
        with run_as("Administrator"):
            return statements.get(self.code, **kw)

    def test_profit_and_loss_balance_sheet_and_ratios(self):
        out = self._get(period="ytd")
        self.assertEqual(out["state"], "ok", out)
        self.assertEqual(out["currency"], "GHS")
        m = TODAY.month
        pl = out["pl"]["figures"]
        self.assertAlmostEqual(pl["income"], 12000 * m)
        # the cost-of-goods group counts once, with the expense account inside it
        self.assertAlmostEqual(pl["cogs"], 7000 * m)
        self.assertAlmostEqual(pl["gross_profit"], 5000 * m)
        self.assertAlmostEqual(pl["other_expenses"], 3000 * m)
        self.assertAlmostEqual(pl["net_profit"], 2000 * m)
        self.assertAlmostEqual(pl["gross_margin"], 5 / 12)
        self.assertAlmostEqual(pl["net_margin"], 1 / 6)
        self.assertAlmostEqual(out["pl"]["compare_figures"]["net_profit"], 2000 * m * 0.8)
        self.assertEqual(out["pl"]["notes"], [])
        # the company comes from the platform's Connected Business, never from the markup
        runs = [f for r, f in self.fake.reports if r == "Profit and Loss Statement"]
        self.assertTrue(runs and all(f["company"] == "Test Medical Ltd" for f in runs))
        # both spellings of the period, for every version
        f = runs[0]
        for k in ("filter_based_on", "period_start_date", "period_end_date", "from_fiscal_year",
                  "to_fiscal_year", "periodicity"):
            self.assertIn(k, f)
        self.assertEqual(f["from_fiscal_year"], str(TODAY.year))
        # twelve months' trend and the four periods at a glance
        trend = out["pl"]["trend"]
        self.assertEqual(len(trend), 12)
        self.assertTrue(all(abs(t["revenue"] - 12000) < 0.01 and abs(t["net_profit"] - 2000) < 0.01
                            for t in trend), trend)
        self.assertEqual(trend[-1]["from"], str(TODAY.replace(day=1)))
        glance = out["pl"]["glance"]
        self.assertEqual(glance["columns"], ["This Month", "Last Month", "Year to Date",
                                             "Same Period Last Year"])
        self.assertAlmostEqual(glance["rows"][0]["values"][2], 12000 * m)
        # the balance sheet: as at today against the end of last month
        bs = out["bs"]["figures"]
        for key, want in (("assets", 100000), ("current_assets", 60000), ("fixed_assets", 40000),
                          ("liabilities", 40000), ("current_liabilities", 25000),
                          ("long_term_liabilities", 15000), ("equity", 50000),
                          ("provisional_profit", PROVISIONAL), ("cash", 20000), ("inventory", 10000)):
            self.assertAlmostEqual(bs[key], want, msg=key)
        self.assertTrue(bs["balances"])
        self.assertAlmostEqual(out["bs"]["compare_figures"]["cash"], 18000)
        self.assertEqual(out["balance_dates"]["at"], str(TODAY))
        r = {x["key"]: x["value"] for x in out["ratios"]}
        self.assertAlmostEqual(r["current_ratio"], 2.4)
        self.assertAlmostEqual(r["quick_ratio"], 2.0)
        self.assertAlmostEqual(r["debt_to_equity"], 40000 / 60000)
        self.assertAlmostEqual(r["working_capital"], 35000)
        self.assertTrue(all(x["meaning"] and x["reading"] for x in out["ratios"]))
        c = out["cards"]
        self.assertAlmostEqual(c["revenue"]["value"], 12000 * m)
        self.assertAlmostEqual(c["revenue"]["change_pct"], 0.25)
        self.assertAlmostEqual(c["cash"]["value"], 20000)
        self.assertAlmostEqual(c["current_ratio"]["value"], 2.4)
        # an account row opens the General Ledger on the business's own ERPNext
        drill = next(x["drill"] for x in out["pl"]["rows"] if x.get("account") == "Sales - TML")
        self.assertTrue(drill.startswith("https://erp.test/app/query-report/General%20Ledger?"), drill)
        self.assertIn("account=Sales%20-%20TML", drill)
        self.assertIn(f"from_date={TODAY.year}-01-01", drill)
        # kept five minutes: the same question asks ERPNext nothing new
        before = len(self.fake.reports)
        self._get(period="ytd")
        self.assertEqual(len(self.fake.reports), before)

    def test_trial_balance_and_cash_flow(self):
        out = self._get(period="this_month", section="tb")
        self.assertEqual(out["state"], "ok", out)
        tb = out["tb"]
        self.assertTrue(tb["balanced"], tb)
        self.assertEqual(tb["fiscal_year"], str(TODAY.year))
        self.assertAlmostEqual(tb["total"][0], 98000)
        self.assertEqual({r["account"] for r in tb["rows"]} >= {"Bank - TML", "Sales - TML"}, True)
        sent = [f for r, f in self.fake.reports if r == "Trial Balance"][0]
        self.assertEqual(sent["show_unclosed_fy_pl_balances"], 1)
        self.assertEqual(sent["fiscal_year"], str(TODAY.year))
        cf = self._get(period="ytd", section="cf")
        self.assertEqual(cf["state"], "ok", cf)
        m = TODAY.month
        lines = {s["key"]: s["values"][0] for s in cf["cf"]["summary"]}
        self.assertAlmostEqual(lines["operating"], 1000 * m)
        self.assertAlmostEqual(lines["investing"], -3000 * m)
        self.assertAlmostEqual(lines["financing"], 500 * m)
        self.assertAlmostEqual(lines["net_change"], -1500 * m)
        self.assertEqual(cf["cf"]["notes"], [])
        # ERPNext's own (wrong) total key is never read
        self.assertNotIn(-123, [v for r in cf["cf"]["rows"] for v in r["values"]])

    def test_a_statement_that_does_not_balance_says_so(self):
        # ERPNext's provisional profit is assets less liabilities less equity, so the sheet
        # always "balanced" with it (17 Nov 2026). The check is against the profit and loss
        # statement since the books were last closed: here they never were, so that runs
        # from the first fiscal year (TODAY.year - 3) and disagrees with the 10,000.
        self.fake.closings = []
        out = self._get(period="ytd")
        months = 36 + TODAY.month
        self.assertFalse(out["bs"]["figures"]["balances"])
        self.assertAlmostEqual(out["bs"]["figures"]["profit_since_closing"], 2000 * months)
        self.assertAlmostEqual(out["bs"]["figures"]["difference"], 10000 - 2000 * months)
        self.assertTrue(any("does not balance" in n for n in out["bs"]["notes"]), out["bs"]["notes"])

    def test_guides_when_not_set_up(self):
        # no fiscal year: the trial balance says how to add one
        self.fake.fiscal_years = False
        out = self._get(period="ytd", section="tb")
        self.assertEqual(out["state"], "needs_setup", out)
        self.assertIn("/app/fiscal-year/new", out["guide"]["href"])
        self.assertTrue(out["guide"]["href"].startswith("https://erp.test"))
        self.assertNotIn("tb", out)
        # the platform's account may not run the reports: who to give which role
        from django.core.cache import cache
        cache.clear()
        self.fake.fiscal_years = True
        real = self.fake.answer

        def refuse(m, p):
            return _R(403, {"exc": "PermissionError"}) if m == "frappe.desk.query_report.run" else real(m, p)
        self.fake.answer = refuse
        out = self._get(period="ytd")
        self.assertEqual(out["state"], "needs_setup", out)
        self.assertIn("/app/user", out["guide"]["href"])
        self.assertTrue(out["guide"]["steps"])
        self.assertNotIn("cards", out)

    def test_cannot_reach(self):
        import requests as _rq
        from insights.core.models import ConnectedBusiness

        def down(*a, **k):
            raise _rq.ConnectionError("connection refused")
        with mock.patch("requests.get", down), mock.patch("requests.post", down):
            out = self._get(period="ytd")
        self.assertEqual(out["state"], "unreachable", out)
        self.assertEqual(out["business"], "Test Medical Ltd")
        self.assertNotIn("cards", out)
        # already known to be down: no network wait at all
        ConnectedBusiness.objects.update(status="Unreachable")

        def no_network(*a, **k):
            raise AssertionError("a known-down business was contacted")
        with mock.patch("requests.get", no_network), mock.patch("requests.post", no_network):
            self.assertEqual(self._get(period="last_month", section="cf")["state"], "unreachable")

    def test_through_the_web_and_the_pdf_body(self):
        from command_center.api import statements
        U = get_user_model()
        m = U.objects.create_user("cfo@test.com", "cfo@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        c = Client()
        self.assertTrue(c.login(username="cfo@test.com", password="a-long-test-pass-9"))
        parts = {}
        for section in statements.SECTIONS:
            r = c.post("/api/method/command_center.api.statements.get",
                       json.dumps({"business_code": self.code, "period": "custom",
                                   "from_date": f"{TODAY.year}-01-01", "to_date": str(TODAY),
                                   "section": section}), content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content[:300])
            parts[section] = r.json()["message"]
            self.assertEqual(parts[section]["state"], "ok", parts[section])
        html = statements.pdf_body(parts)
        for heading in ("Profit and Loss", "Balance Sheet", "Key Ratios", "Cash Flow", "Trial Balance"):
            self.assertIn(f"<h2>{heading}", html)
        self.assertIn("Gross Profit", html)
        # a clerk is refused
        U.objects.create_user("clerk@test.com", "clerk@test.com", "a-long-test-pass-8")
        c2 = Client()
        c2.login(username="clerk@test.com", password="a-long-test-pass-8")
        r = c2.post("/api/method/command_center.api.statements.get",
                    json.dumps({"business_code": self.code}), content_type="application/json")
        self.assertNotEqual(r.status_code, 200)

    def test_the_screen_has_the_statements(self):
        import html as _html
        from pathlib import Path
        from django.conf import settings
        views = json.loads(Path(settings.BASE_DIR, "frontend/src/legacy/views.json").read_text())
        fin = _html.unescape(views["fin"])
        self.assertIn('id="fs"', fin)
        # first thing under the heading, before the screen's own cards and tabs
        self.assertLess(fin.index('id="fs"'), fin.index('class="kpis'))
        for heading in ("Financial Statements", "Profit and Loss", "Balance Sheet", "Trial Balance",
                        "Cash Flow", "Key Ratios"):
            self.assertIn(heading, fin, heading)
        for period in ("This Month", "Last Month", "This Quarter", "Year to Date", "Last Year", "Custom"):
            self.assertIn(f">{period}<", fin, period)


def _png(w=4, h=2) -> bytes:
    """A real, tiny PNG."""
    import struct
    import zlib

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _data_url(raw: bytes, mime="image/png") -> str:
    import base64
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


# The sign-in page's built-in mark, as it opens: the tile, then the lens drawn inline.
_MARK_TILE = '<div class="auth-mark"><svg class="cc-lens"'


def _mark_geometry(svg: str) -> list:
    """The lens mark's drawing, whatever its markup (JSX or SVG, any colour): each circle,
    path and bar as its coordinates, in order. The tile of the favicon is left out."""
    shapes = []
    for tag, attrs in re.findall(r"<(circle|path|rect)\b([^>]*)/?>", svg):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', attrs))
        if tag == "rect" and "rx" in a:
            continue  # the favicon's tile
        keys = {"circle": ("cx", "cy", "r"), "path": ("d",), "rect": ("x", "y", "width", "height")}[tag]
        shapes.append((tag,) + tuple(a.get(k) for k in keys))
    return shapes


class Branding(TransactionTestCase):
    """Settings -> Branding (command_center/branding.py, platform_settings): the product's
    name, tagline, logos and the vendor's footer are the administrator's alone; uploads
    are PNG, JPEG or WebP by content, at most 1 MB, never SVG, stored under a name made
    from the content and served with a long cache; the sign-in page, the boot payload,
    answer and report PDFs and the workbooks all carry the configured brand; a
    business's co-brand ("Prepared for") is set from Businesses."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    SECRET = SettingsPage.SECRET
    _call = SettingsPage._call
    _ok = SettingsPage._ok
    _refused = SettingsPage._refused

    def setUp(self):
        import tempfile
        from django.conf import settings
        SettingsPage.setUp(self)
        self.files = tempfile.TemporaryDirectory()
        settings.CONFIG["files_root"] = self.files.name  # undone by SettingsPage's patch.dict

    def tearDown(self):
        SettingsPage.tearDown(self)
        self.files.cleanup()

    def _boot(self, client) -> dict:
        page = client.get("/command-center").content.decode()
        return json.loads(re.search(r"window\.CC_BOOT = (.*?);\s*$", page, re.M).group(1))

    def test_only_the_administrator(self):
        for fn, args in (("brand", {}), ("set_brand", {"product_name": "X"}),
                         ("upload_brand_logo", {"kind": "logo_light", "data": _data_url(_png())}),
                         ("remove_brand_logo", {"kind": "logo_light"})):
            r = self._call(self.manager, fn, **args)
            self.assertEqual(r.status_code, 403, f"{fn} answered a manager")
        # a Businesses delegate may set a business's co-brand, never the product's brand
        self._ok("set_settings_access", username="manager@test.com", sections=["businesses"])
        self.assertEqual(self._call(self.manager, "set_brand", product_name="X").status_code, 403)
        self.assertNotIn("branding", self._boot(self.manager)["settings_sections"])
        self.assertIn("branding", self._boot(self.admin)["settings_sections"])
        shipped = self._ok("brand")
        self.assertEqual((shipped["product_name"], shipped["tagline"], shipped["company"]),
                         ("Ultrasoft Insights", "Advanced AI-Powered Business Intelligence for ERPNext",
                          "Ultrasoft Systems"))

    def test_name_everywhere(self):
        out = self._ok("set_brand", product_name="Acme Insight", tagline="Board Intelligence",
                       company="Acme Systems", person="A. Person, Director",
                       email="hello@acme.test", phone="+233 20 000 0000", website="www.acme.test")
        self.assertEqual(out["preview"]["footer"],
                         "Acme Insight · built by Acme Systems — A. Person, Director · "
                         "hello@acme.test · +233 20 000 0000 · www.acme.test")
        self.assertIn("Nothing was changed", self._refused("set_brand", product_name="Acme Insight",
                      tagline="Board Intelligence", company="Acme Systems",
                      person="A. Person, Director", email="hello@acme.test",
                      phone="+233 20 000 0000", website="www.acme.test"))
        self.assertIn("not an email", self._refused("set_brand", product_name="Acme Insight",
                                                     email="nope"))
        self.assertIn("cannot contain", self._refused("set_brand", product_name="<b>x</b>"))
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        self.assertIn("changed the branding: product name, tagline, company", whats)
        # the sign-in page, the app page and the boot payload
        login = Client().get("/sign-in").content.decode()
        self.assertIn("<title>Sign in · Acme Insight</title>", login)
        self.assertIn("<b>Acme Insight</b>", login)
        # the vendor's footer: the product and "Built by", then each contact item whole
        self.assertIn("<span>Acme Insight</span><span>Built by Acme Systems — A. Person, Director</span>",
                      login)
        self.assertIn("<span>hello@acme.test</span><span>+233 20 000 0000</span>"
                      "<span>www.acme.test</span>", login)
        self.assertNotIn("Acme Insight · built by Acme Systems", login, "no longer one crowded line")
        self.assertNotIn("AI Business Intelligence", login)
        app = self.admin.get("/command-center").content.decode()
        self.assertIn("<title>Acme Insight</title>", app)
        boot = self._boot(self.manager)
        self.assertEqual((boot["brand"]["product"], boot["brand"]["tagline"]),
                         ("Acme Insight", "Board Intelligence"))
        # a blank name goes back to the default
        self._ok("set_brand", product_name="", company="")
        self.assertEqual(self._boot(self.manager)["brand"]["product"], "Ultrasoft Insights")

    def test_uploads(self):
        from command_center import branding
        png = _png()
        out = self._ok("upload_brand_logo", kind="logo_light", data=_data_url(png))
        url = out["logo_light_url"]
        self.assertRegex(url, r"^/branding/logo_light-[0-9a-f]{16}\.png$")
        got = Client().get(url)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got["Content-Type"], "image/png")
        self.assertIn("immutable", got["Cache-Control"])
        self.assertEqual(got["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(got.streaming_content), png)
        self.assertEqual(self._boot(self.manager)["brand"]["logo_dark_url"], url,
                         "one logo serves both backgrounds")
        # refused: SVG (whatever it is called), too large, not an image, a damaged PNG
        svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        self.assertIn("SVG images are not accepted",
                      self._refused("upload_brand_logo", kind="logo_dark", data=_data_url(svg)))
        self.assertIn("SVG images are not accepted",
                      self._refused("upload_brand_logo", kind="logo_dark", data=_data_url(b"  <svg/>")))
        big = png + b"\x00" * (branding.MAX_BYTES + 10)
        self.assertIn("too large", self._refused("upload_brand_logo", kind="logo_dark", data=_data_url(big)))
        self.assertIn("not a PNG, JPEG or WebP",
                      self._refused("upload_brand_logo", kind="logo_dark",
                                    data=_data_url(b"MZ\x90\x00 plainly not a picture")))
        self.assertIn("damaged", self._refused("upload_brand_logo", kind="logo_dark",
                                               data=_data_url(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)))
        self.assertIn("Choose which logo", self._refused("upload_brand_logo", kind="../../x",
                                                          data=_data_url(png)))
        # nothing but the platform's own names is served
        for bad in ("/branding/../insights.json", "/branding/logo_light-zz.png",
                    "/branding/x.svg", "/branding/logo_light-0123456789abcdef.svg"):
            self.assertEqual(Client().get(bad).status_code, 404, bad)
        # replaced: the old file goes; removed: back to the mark
        jpg = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + b"\xff\xc0\x00\x11\x08\x00\x02\x00\x04" + b"\x00" * 20 + b"\xff\xd9"
        out = self._ok("upload_brand_logo", kind="logo_light", data=_data_url(jpg, "image/jpeg"))
        self.assertTrue(out["logo_light_url"].endswith(".jpg"))
        self.assertEqual(Client().get(url).status_code, 404, "the replaced logo is deleted")
        self._ok("remove_brand_logo", kind="logo_light")
        self.assertIsNone(self._boot(self.manager)["brand"]["logo_light_url"])

    def test_sign_in_logo(self):
        """The sign-in page's own logo: unset, the built-in mark -- never the screens' logo,
        and the screens and the PDFs never take the sign-in page's."""
        from command_center import branding

        def login():
            return Client().get("/sign-in").content.decode()
        page = login()
        self.assertIn(_MARK_TILE, page, "nothing set: the built-in mark")
        self.assertNotIn("/branding/", page)
        self.assertIsNone(self._ok("brand")["logo_signin_url"])
        # a screens' logo is not the sign-in page's
        light = self._ok("upload_brand_logo", kind="logo_light", data=_data_url(_png(6, 2)))["logo_light_url"]
        page = login()
        self.assertIn(_MARK_TILE, page, "the light logo is not used")
        self.assertNotIn(light, page)
        # the Sign-In Logo: on the sign-in page only
        sign = self._ok("upload_brand_logo", kind="logo_signin", data=_data_url(_png(8, 2)))["logo_signin_url"]
        self.assertRegex(sign, r"^/branding/logo_signin-[0-9a-f]{16}\.png$")
        self.assertEqual(Client().get(sign).status_code, 200)
        page = login()
        self.assertIn(f'<img class="auth-logo" src="{sign}" alt="">', page)
        self.assertNotIn("auth-mark", page.split("<body", 1)[1].split("<script", 1)[0])
        self.assertNotIn(light, page)
        brand = self._boot(self.manager)["brand"]
        self.assertEqual((brand["logo_light_url"], brand["logo_dark_url"]), (light, light),
                         "the screens keep their own logo")
        self.assertEqual(branding.branding()["report_logo"], light.rsplit("/", 1)[1],
                         "a report carries the screens' logo, never the sign-in page's")
        # only the Sign-In Logo set: the screens and the PDFs take nothing from it
        self._ok("remove_brand_logo", kind="logo_light")
        self.assertEqual(self._ok("brand")["report_uses"], "name")
        brand = self._boot(self.manager)["brand"]
        self.assertIsNone(brand["logo_light_url"], "the sidebar falls back to its built-in mark")
        self.assertIsNone(branding.branding()["report_logo"])
        self.assertEqual(branding.branding()["favicon_url"], branding.DEFAULT_FAVICON_URL)
        self.assertIn(sign, login())
        # removed: the built-in mark again, and its file is deleted
        self._ok("remove_brand_logo", kind="logo_signin")
        self.assertIn(_MARK_TILE, login())
        self.assertEqual(Client().get(sign).status_code, 404)
        # administrator only, like every other logo
        self.assertEqual(self._call(self.manager, "upload_brand_logo", kind="logo_signin",
                                    data=_data_url(_png())).status_code, 403)

    def test_sign_in_lives_at_sign_in_and_the_old_address_redirects(self):
        """/sign-in is the sign-in page (17 Nov 2026); /command-center-login, its old address,
        redirects there permanently, keeping where the person was going."""
        self.assertEqual(Client().get("/sign-in").status_code, 200)
        old = Client().get("/command-center-login?next=/command-center%23fin")
        self.assertEqual(old.status_code, 301)
        self.assertEqual(old["Location"], "/sign-in?next=/command-center%23fin")
        from django.conf import settings
        self.assertEqual(settings.LOGIN_URL, "/sign-in")

    def test_sign_in_has_no_dead_forgotten_password_link(self):
        """The standalone platform has no /login page: a forgotten password is a set-password
        link the administrator sends (User Management), and the sign-in page says so."""
        login = Client().get("/sign-in").content.decode()
        self.assertNotIn('href="/login', login)
        self.assertIn("Ask your administrator<i class=\"auth-sep\" aria-hidden=\"true\">|</i>Management Team Only", login)
        self.assertIn("Management Team Only", login)

    def test_built_in_mark(self):
        """Nothing uploaded: the lens-and-chart mark on the sign-in page, in the sidebar and
        as the favicon -- one drawing in three places -- and never the old ring mark.
        Uploaded logos replace it everywhere it stands in."""
        from django.conf import settings

        from command_center import branding
        login = Client().get("/sign-in").content.decode()
        tile = re.search(r'<div class="auth-mark">(<svg class="cc-lens".*?</svg>)</div>', login, re.S)
        self.assertIsNotNone(tile, "the sign-in page draws the lens mark in its tile")
        self.assertIn('stroke="currentColor"', tile.group(1), "drawn in the theme's colour")
        self.assertNotIn("<i></i>", login, "the old ring mark is gone")
        # Like the old ring, the four bars follow the accent chosen under Appearance; the
        # lens, the trend line and its nodes keep the tile's colour (option A, 16 Nov 2026).
        self.assertIn('<g class="cc-lens-b"', tile.group(1), "the sign-in mark's bars are the accent part")
        shell_css = (settings.BASE_DIR / "interface" / "shell.py").read_text()
        self.assertIn(".cc-lens .cc-lens-b{fill:color-mix(in srgb,var(--accent) 72%,var(--surface))}", shell_css,
                      "the bars take the accent")
        self.assertNotIn(".cc-lens .cc-lens-a{stroke:color-mix", shell_css,
                         "the trend line stays in the tile's colour")
        self.assertIn('[data-accent="ink"] .cc-lens .cc-lens-b{fill:currentColor}', shell_css,
                      "Ink, the no-colour accent, would vanish on the ink tile")
        self.assertIn('className="cc-lens-b"', (settings.BASE_DIR / "frontend" / "src" / "components"
                                                / "LensMark.jsx").read_text())
        components = settings.BASE_DIR / "frontend" / "src" / "components"
        jsx = (components / "LensMark.jsx").read_text()
        icon = (settings.APP_PUBLIC / branding.DEFAULT_FAVICON.split("/assets/command_center/", 1)[1]).read_text()
        self.assertEqual(_mark_geometry(tile.group(1)), _mark_geometry(jsx),
                         "the sign-in page and LensMark.jsx draw the same mark")
        self.assertEqual(_mark_geometry(icon), _mark_geometry(jsx), "the favicon is the same mark")
        self.assertEqual(len(_mark_geometry(jsx)), 12, "ring, neck, grip, line, four nodes, four bars")
        self.assertNotIn("#e0ad44", icon, "the old gold-on-black icon is gone")
        sidebar = (components / "Sidebar.jsx").read_text()
        self.assertRegex(sidebar, r'<div className="logo" aria-hidden="true">\s*<LensMark />',
                         "the sidebar's fallback is the lens mark")
        brand = self._boot(self.manager)["brand"]
        self.assertIsNone(brand["logo_light_url"], "nothing uploaded: the sidebar shows the mark")
        self.assertEqual(brand["favicon_url"], branding.DEFAULT_FAVICON_URL)
        # A year's immutable caching on /assets: the address must change with the drawing.
        self.assertRegex(branding.DEFAULT_FAVICON_URL, r"command-center\.svg\?v=[0-9a-f]{10}$")
        self.assertIn(f'<link rel="icon" href="{branding.DEFAULT_FAVICON_URL}">', login)
        self.assertEqual(Client().get(branding.DEFAULT_FAVICON).status_code, 200)
        # uploaded: each logo replaces the mark where it stands in
        light = self._ok("upload_brand_logo", kind="logo_light", data=_data_url(_png(6, 2)))["logo_light_url"]
        fav = self._ok("upload_brand_logo", kind="favicon", data=_data_url(_png(4, 4)))["favicon_url"]
        sign = self._ok("upload_brand_logo", kind="logo_signin", data=_data_url(_png(8, 2)))["logo_signin_url"]
        brand = self._boot(self.manager)["brand"]
        self.assertEqual((brand["logo_light_url"], brand["logo_dark_url"], brand["favicon_url"]),
                         (light, light, fav))
        login = Client().get("/sign-in").content.decode()
        self.assertNotIn("cc-lens", login, "the Sign-In Logo replaces the mark")
        self.assertIn(f'<img class="auth-logo" src="{sign}" alt="">', login)
        self.assertIn(f'<link rel="icon" href="{fav}">', login, "the uploaded favicon")
        # removed: the mark again
        for kind in ("logo_light", "favicon", "logo_signin"):
            self._ok("remove_brand_logo", kind=kind)
        login = Client().get("/sign-in").content.decode()
        self.assertIn(_MARK_TILE, login)
        self.assertIn(f'<link rel="icon" href="{branding.DEFAULT_FAVICON_URL}">', login)

    def test_sign_in_page_threads(self):
        """The sign-in page is "It notices you" (L3, 16 Nov 2026): a canvas of threads behind
        everything, the brand with the tagline from Settings, the card and the footer; no
        slogan, no feature points; one screen; and the sign-in itself exactly as it was."""
        from django.conf import settings
        self._ok("set_brand", tagline="Board Intelligence")
        page = Client().get("/sign-in").content.decode()
        body = page.split("<body", 1)[1]
        # the threads: decoration, behind everything, never taking a click
        self.assertIn('<canvas class="sg-threads" id="sgthreads" aria-hidden="true"></canvas>', page)
        for gone in ("sg-notes", "sg-line", "sg-paper", "The whole business in one place",
                     "Ask anything, in your own words", "<h2"):
            self.assertFalse(gone in body, f"{gone!r} is no longer on the sign-in page")
        self.assertIn('<span class="auth-tag">Board Intelligence</span>', page, "the tagline from Settings")
        self.assertIn(_MARK_TILE, page, "no Sign-In Logo: the built-in mark")
        self.assertIn('<footer class="auth-by">', page)
        # the motion's manners
        for manner in ("prefers-reduced-motion: reduce", "visibilitychange",
                       "Math.min(window.devicePixelRatio || 1, 2)", "Math.min(96,", "passive: true"):
            self.assertIn(manner, page, manner)
        # the sign-in, untouched
        for kept in ("window.csrf_token = ", 'fetch("/api/method/login"', '"X-Frappe-CSRF-Token"',
                     "b.verification || b.tmp_id", "That email or password is not right.",
                     'id="show" aria-label="Show password"', 'var HOME = "/command-center"',
                     'autocomplete="username"', 'autocomplete="current-password"', "autofocus",
                     "localStorage.getItem('icc-theme')", '<meta name="robots" content="noindex,nofollow">',
                     '<link rel="icon" href="'):
            self.assertIn(kept, page, kept)
        # one screen: the page is the screen's height and does not scroll; the canvas
        # takes no pointer events; all of it under body.cc-signin only
        css = (settings.BASE_DIR / "frontend" / "src" / "styles" / "command-center.css").read_text()
        rule = re.search(r"body\.cc-auth\.cc-signin\{([^}]*)\}", css).group(1)
        self.assertIn("height:100dvh", rule)
        self.assertIn("overflow:hidden", rule)
        self.assertIn("pointer-events:none", re.search(r"\.sg-threads\{([^}]*)\}", css).group(1))
        self.assertNotIn("sg-notes", css)
        access = Client().get("/management-only")
        self.assertNotIn("cc-signin", access.content.decode() if access.status_code == 200 else "")

    def test_outputs_carry_the_brand(self):
        import io
        import sys

        from openpyxl import load_workbook
        self._ok("set_brand", product_name="Acme Insight", company="Acme Systems",
                 email="hello@acme.test")
        self._ok("upload_brand_logo", kind="logo_light", data=_data_url(_png()))
        b = self._ok("add_business", business_name="Test Medical Ltd", site_url="https://erp.test/",
                     api_key="key-abcd1234", api_secret=self.SECRET)["business"]
        # co-brand, from Businesses
        row = self._ok("set_business_brand", name=b["name"], display_name="Test Medical Group")
        self.assertEqual(row["client_name"], "Test Medical Group")
        row = self._ok("upload_business_logo", name=b["name"], data=_data_url(_png(3, 3)))
        self.assertRegex(row["client_logo_url"], r"^/branding/client-[0-9a-f]{16}\.png$")
        self.assertEqual(self._boot(self.manager)["clients"][b["business_code"]]["display_name"],
                         "Test Medical Group")

        seen = []
        pdfmod = sys.modules["frappe.utils.pdf"]
        report = ("# Executive Summary: Test Medical Ltd\n\nSales rose to GHS 1.2M.\n\n"
                  "## cash and receivables\n\n| Customer | Owed |\n|---|---|\n| UBUNTU | 636675 |\n\n"
                  "## Recommendations\n\n- **Recommendation:** Reconcile the receipts by 30 November.\n")
        with mock.patch.object(pdfmod, "get_pdf", lambda html, options=None: (seen.append((html, options)), b"%PDF")[1]), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None):
            for kind in ("answer", "report"):
                r = self.manager.post("/api/method/command_center.api.export.answer_pdf", json.dumps(
                    {"question": "Executive Summary", "answer": report, "business_code": b["business_code"],
                     "model": "m", "kind": kind}), content_type="application/json")
                self.assertEqual(r.status_code, 200, r.content[:300])
        for (html, options), kind in zip(seen, ("answer", "report")):
            self.assertIn("data:image/png;base64,", html, f"{kind}: the product's logo is in the PDF")
            self.assertIn('class="hd-client"', html, f"{kind}: and the client's")
            self.assertIn("Prepared for <b>Test Medical Group</b>", html)
            self.assertNotIn("Acme Insight · built by Acme Systems", html,
                             f"{kind}: the closing note does not repeat the page footer's credit")
            self.assertEqual(options["footer-left"], "Acme Insight · built by Acme Systems · hello@acme.test")
            self.assertEqual(options["footer-right"], "Page [page] of [topage]")
            self.assertNotIn("AI Business Intelligence", html)
        html = seen[1][0]
        self.assertIn("Management Report", html)
        self.assertEqual(html.count("Executive Summary"), 1, "the repeated title is dropped")
        self.assertIn("Cash and Receivables</h2>", html)
        self.assertIn('<ol class="recs">', html)
        # a formal numbered list: no tinted box, accent bar or drawn number
        self.assertIn("ol.recs{list-style:decimal}", html)
        self.assertNotIn("li.rec{", html)
        self.assertNotIn("border-left:3px solid #2443e8", html)
        self.assertNotIn("ol.recs li:before", html)
        self.assertIn("<li>Reconcile the receipts by 30 November.</li>", html)
        self.assertIn('<td class="n">636,675</td>', html)

        r = self.manager.post("/api/method/command_center.api.export.tables_xlsx", json.dumps(
            {"title": "Who owes us", "business_code": b["business_code"],
             "tables": [{"name": "T", "columns": ["A", "B"], "rows": [["x", "1"]]}]}),
            content_type="application/json")
        ws = load_workbook(io.BytesIO(r.content)).active
        self.assertTrue(ws["A2"].value.startswith("Acme Insight · Test Medical Group · figures as at"))
        self.assertEqual(ws.cell(row=ws.max_row, column=1).value,
                         "Prepared with Acme Insight by Acme Systems · hello@acme.test")
        # removing the co-brand puts the business's own name back
        self._ok("set_business_brand", name=b["name"], display_name="")
        self._ok("remove_business_logo", name=b["name"])
        self.assertNotIn(b["business_code"], self._boot(self.manager)["clients"])



def _jpeg(w: int, h: int) -> bytes:
    """The header of a JPEG of that size: enough for the content check and the size."""
    import struct
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\x00" * 16 + b"\xff\xd9"


class ReportBranding(TransactionTestCase):
    """The PDFs' own Report Logo (Settings -> Branding -> Reports), separate from the
    screens' logos, and each business's Report Style (Businesses -> Manage): Platform
    Branding, Client Branding or Client Letterhead (header and footer images on every
    page through the PDF engine's header and footer files, removed after), the vendor's
    credit Show / Small / Hide (Hide by the administrator alone), the Preview, and the
    platform's own documents, which ignore the business's style."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    SECRET = SettingsPage.SECRET
    _call = SettingsPage._call
    _ok = SettingsPage._ok
    _refused = SettingsPage._refused
    setUp = Branding.setUp
    tearDown = Branding.tearDown
    _boot = Branding._boot

    HEAD = (2480, 350)
    FOOT = (2480, 236)

    def _business(self, **brand) -> dict:
        b = self._ok("add_business", business_name="Test Medical Ltd", site_url="https://erp.test/",
                     api_key="key-abcd1234", api_secret=self.SECRET)["business"]
        self._ok("set_business_brand", name=b["name"], display_name="Test Medical Group")
        self._ok("upload_business_logo", name=b["name"], data=_data_url(_png(3, 3)))
        return b

    def _pdf(self, code, kind="answer", client=None):
        """One answer PDF through the endpoint: (html, options, files seen while it ran)."""
        import os
        import sys
        seen = []

        def engine(html, options=None):
            files = {}
            for k in ("header-html", "footer-html"):
                if options and options.get(k):
                    with open(options[k], encoding="utf-8") as fh:
                        files[k] = (options[k], fh.read())
            seen.append((html, dict(options or {}), files))
            return b"%PDF"
        pdfmod = sys.modules["frappe.utils.pdf"]
        with mock.patch.object(pdfmod, "get_pdf", engine), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None):
            r = (client or self.manager).post(
                "/api/method/command_center.api.export.answer_pdf", json.dumps(
                    {"question": "Who owes us?", "answer": "Lead.\n\n## Cash\n\nText.",
                     "business_code": code, "model": "m", "kind": kind}),
                content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        html, options, files = seen[0]
        for path, _ in files.values():
            self.assertFalse(os.path.exists(path), "the letterhead's files are removed after")
            self.assertFalse(os.path.exists(os.path.dirname(path)), "and their folder")
        return html, options, files

    def _sheet(self, code):
        import io

        from openpyxl import load_workbook
        r = self.manager.post("/api/method/command_center.api.export.tables_xlsx", json.dumps(
            {"title": "Who owes us", "business_code": code,
             "tables": [{"name": "T", "columns": ["A", "B"], "rows": [["x", "1"]]}]}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        return load_workbook(io.BytesIO(r.content)).active

    def test_report_logo(self):
        import base64
        b = self._business()
        code = b["business_code"]
        html, _, _ = self._pdf(code)
        self.assertIn('<div class="brand">Ultrasoft Insights</div>', html, "no logo: the product's name")
        self.assertNotIn("cc-lens", html, "a PDF falls back to the name, never the built-in mark")
        self.assertEqual(self._ok("brand")["report_uses"], "name")
        light, report = _png(6, 2), _png(8, 2)
        self._ok("upload_brand_logo", kind="logo_light", data=_data_url(light))
        self.assertEqual(self._ok("brand")["report_uses"], "light")
        html, _, _ = self._pdf(code)
        self.assertIn(base64.b64encode(light).decode(), html, "no Report Logo: the light logo")
        # the Report Logo: PNG or JPEG only, administrator only
        webp = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 24
        self.assertIn("PDFs cannot show WebP", self._refused("upload_brand_logo", kind="logo_report",
                                                              data=_data_url(webp, "image/webp")))
        self.assertEqual(self._call(self.manager, "upload_brand_logo", kind="logo_report",
                                    data=_data_url(report)).status_code, 403)
        out = self._ok("upload_brand_logo", kind="logo_report", data=_data_url(report))
        self.assertRegex(out["logo_report_url"], r"^/branding/logo_report-[0-9a-f]{16}\.png$")
        self.assertEqual(out["report_uses"], "report")
        html, _, _ = self._pdf(code)
        self.assertIn(base64.b64encode(report).decode(), html, "PDFs print the Report Logo")
        self.assertNotIn(base64.b64encode(light).decode(), html, "instead of the light logo")
        # the screens' logos are unaffected
        brand = self._boot(self.manager)["brand"]
        self.assertEqual(brand["logo_light_url"], out["logo_light_url"])
        self.assertNotIn("logo_report", json.dumps(brand))
        self.assertEqual(Client().get(out["logo_report_url"]).status_code, 200)
        # removed: back to the light logo
        self._ok("remove_brand_logo", kind="logo_report")
        self.assertEqual(Client().get(out["logo_report_url"]).status_code, 404, "its file is deleted")
        html, _, _ = self._pdf(code)
        self.assertIn(base64.b64encode(light).decode(), html)

    def test_each_style(self):
        import base64
        b = self._business()
        code = b["business_code"]
        self.assertEqual((b["report_style"], b["credit"]), ("platform", "show"))
        # Platform Branding: today's document
        html, opts, files = self._pdf(code)
        self.assertIn('<div class="brand">Ultrasoft Insights</div>', html)
        self.assertIn('class="hd-client"', html)
        self.assertIn("Prepared for <b>Test Medical Group</b>", html)
        self.assertIn("Prepared by Ultrasoft Insights from", html)
        # "Prepared for" on the left, the product and its tagline on the right
        hd = html[html.index('<table class="hd">'):html.index("</table>", html.index('<table class="hd">'))]
        left, right = hd.split('<td class="hd-r">')
        self.assertIn("Prepared for <b>Test Medical Group</b>", left)
        self.assertIn('class="hd-client"', left)
        self.assertIn('<div class="brand">Ultrasoft Insights</div>', right)
        self.assertNotIn("Prepared for", right)
        # the closing note ends with what the analyst may and may not do; the credit is
        # the page footer's alone
        self.assertIn("recommendations are for management to decide on.</div>", html)
        self.assertNotIn('class="ft-by"', html)
        self.assertNotIn("Ultrasoft Insights · built by", html)
        self.assertEqual(opts["footer-left"][:40], "Ultrasoft Insights · built by Ultrasoft ")
        self.assertEqual(opts["footer-right"], "Page [page] of [topage]")
        self.assertEqual(files, {})
        # Client Branding: the client's logo and name lead; the platform only in the credit
        row = self._ok("set_business_report_style", name=b["name"], style="client")
        self.assertEqual(row["report_style"], "client")
        self.assertIn("Nothing was changed", self._refused("set_business_report_style",
                                                           name=b["name"], style="client"))
        html, opts, files = self._pdf(code)
        self.assertIn('<td class="hd-l"><img class="hd-logo"', html, "the client's logo leads")
        self.assertIn('<div class="hd-issuer">Test Medical Group</div>', html)
        self.assertNotIn("Prepared for", html)
        self.assertNotIn('<div class="brand">Ultrasoft Insights', html)
        self.assertNotIn("Prepared by Ultrasoft Insights", html)
        self.assertIn("Prepared from Test Medical Ltd", html)
        self.assertNotIn('class="ft-by"', html)
        self.assertTrue(opts["footer-left"].startswith("Ultrasoft Insights · built by"),
                        "the credit stays, on every page's foot")
        self.assertEqual(files, {})
        ws = self._sheet(code)
        self.assertTrue(ws["A2"].value.startswith("Test Medical Group · figures as at"), ws["A2"].value)
        self.assertEqual(ws.oddHeader.left.text, "Test Medical Group")
        # Client Letterhead: needs its header image first
        self.assertIn("header image first", self._refused("set_business_report_style",
                                                          name=b["name"], style="letterhead"))
        head, foot = _png(*self.HEAD), _jpeg(*self.FOOT)
        row = self._ok("upload_business_letterhead", name=b["name"], part="header", data=_data_url(head))
        self.assertRegex(row["letterhead_url"], r"^/branding/letterhead-[0-9a-f]{16}\.png$")
        row = self._ok("upload_business_letterhead", name=b["name"], part="footer",
                       data=_data_url(foot, "image/jpeg"))
        self.assertRegex(row["letterfoot_url"], r"^/branding/letterfoot-[0-9a-f]{16}\.jpg$")
        self._ok("set_business_report_style", name=b["name"], style="letterhead")
        for kind in ("answer", "report"):
            html, opts, files = self._pdf(code, kind=kind)
            self.assertIn(f'<body class="{kind} lh">', html, "the text is set in from the edges")
            self.assertNotIn('<table class="hd', html, "the letterhead replaces the header block")
            self.assertIn("<h1>Who owes us?</h1>", html, "the title block stays")
            self.assertEqual(set(files), {"header-html", "footer-html"})
            self.assertIn(base64.b64encode(head).decode(), files["header-html"][1])
            self.assertIn(base64.b64encode(foot).decode(), files["footer-html"][1])
            self.assertIn('Page <b class="page"></b> of <b class="topage"></b>', files["footer-html"][1])
            self.assertIn("Ultrasoft Insights · built by", files["footer-html"][1])
            self.assertNotIn("<script", files["header-html"][1])
            for k in ("footer-left", "footer-right", "footer-font-name"):
                self.assertNotIn(k, opts, "the footer page carries the credit and page numbers")
            self.assertEqual((opts["margin-left"], opts["margin-right"]), ("0mm", "0mm"))
            head_mm = round(210 * 350 / 2480, 1)  # 29.6
            foot_mm = round(210 * 236 / 2480, 1)  # 20.0
            self.assertEqual(opts["margin-top"], f"{head_mm + 5.5:.1f}mm")
            self.assertEqual(opts["margin-bottom"], f"{foot_mm + 6 + 5.5:.1f}mm")
            self.assertEqual((opts["header-spacing"], opts["footer-spacing"]), ("5", "5"))
            self.assertEqual(opts["dpi"], "1200")
        ws = self._sheet(code)
        self.assertTrue(ws["A2"].value.startswith("Test Medical Group · "), "Excel: the client's name")
        # no footer image: the footer page still carries the credit and page numbers
        self._ok("remove_business_letterhead", name=b["name"], part="footer")
        html, opts, files = self._pdf(code)
        self.assertNotIn("<img", files["footer-html"][1])
        self.assertIn('class="topage"', files["footer-html"][1])
        self.assertEqual(opts["margin-bottom"], "11.5mm")
        # no header image: Client Branding
        row = self._ok("remove_business_letterhead", name=b["name"], part="header")
        self.assertEqual(row["report_style"], "client")
        self.assertIsNone(row["letterhead_url"])
        html, opts, files = self._pdf(code)
        self.assertEqual(files, {})
        self.assertIn('class="hd-issuer"', html)
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        self.assertIn("report style to Client Letterhead", whats)
        self.assertIn("removed Test Medical Ltd's letterhead header (its report style is now Client Branding)", whats)

    def test_vendor_credit(self):
        b = self._business()
        code = b["business_code"]
        self._ok("set_business_report_style", name=b["name"], credit="small")
        html, opts, _ = self._pdf(code)
        self.assertEqual(opts["footer-left"], "Prepared with Ultrasoft Insights")
        self.assertNotIn("Prepared with Ultrasoft Insights", html, "the page footer carries it")
        ws = self._sheet(code)
        self.assertEqual(ws.cell(row=ws.max_row, column=1).value, "Prepared with Ultrasoft Insights")
        self._ok("set_business_report_style", name=b["name"], credit="hide")
        html, opts, _ = self._pdf(code)
        self.assertNotIn("footer-left", opts)
        self.assertEqual(opts["footer-right"], "Page [page] of [topage]", "page numbers always stay")
        self.assertNotIn('class="ft-by"', html)
        ws = self._sheet(code)
        self.assertNotIn("Prepared with", " ".join(str(c.value) for row in ws.iter_rows() for c in row))
        self.assertNotIn("Prepared", ws.oddFooter.left.text or "")
        # a Businesses delegate: Show or Small, never Hide
        self._ok("set_business_report_style", name=b["name"], credit="show")
        self._ok("set_settings_access", username="manager@test.com", sections=["businesses"])
        rows = json.loads(self._call(self.manager, "businesses").content)["message"]
        self.assertFalse(rows[0]["may_hide_credit"])
        self.assertTrue(self._ok("businesses")[0]["may_hide_credit"])
        r = self._call(self.manager, "set_business_report_style", name=b["name"], credit="small")
        self.assertEqual(r.status_code, 200, r.content[:300])
        r = self._call(self.manager, "set_business_report_style", name=b["name"], credit="hide")
        self.assertEqual(r.status_code, 403, "a delegate cannot hide the vendor's credit")
        self.assertEqual(self._call(self.manager, "preview_report_style", name=b["name"],
                                    credit="hide").status_code, 403)
        self.assertEqual(self._ok("businesses")[0]["credit"], "small", "nothing was changed by trying")
        # the administrator's Hide stands while a delegate changes the style
        self._ok("set_business_report_style", name=b["name"], credit="hide")
        r = self._call(self.manager, "set_business_report_style", name=b["name"], style="client",
                       credit="hide")
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertEqual(self._ok("businesses")[0]["credit"], "hide")
        # nobody without the Businesses section
        self._ok("set_settings_access", username="manager@test.com", sections=[])
        for fn in ("set_business_report_style", "upload_business_letterhead",
                   "remove_business_letterhead", "preview_report_style"):
            self.assertEqual(self._call(self.manager, fn, name=b["name"], style="client").status_code,
                             403, fn)
        self.assertEqual(self._call(Client(), "preview_report_style", name=b["name"]).status_code, 401)

    def test_own_documents_ignore_the_style(self):
        import sys

        from command_center.api import export
        from insights.compat import run_as
        b = self._business()
        code = b["business_code"]
        self._ok("set_business_report_style", name=b["name"], style="client", credit="hide")
        seen = []
        pdfmod = sys.modules["frappe.utils.pdf"]
        with mock.patch.object(pdfmod, "get_pdf", lambda html, options=None: (seen.append((html, options)), b"%PDF")[1]), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None), \
                run_as("boss@test.com"):
            export.html_pdf("Usage Statement · May 2026", "<p>Counts.</p>", code, own=True,
                            kicker="Usage Statement", business="Alpha Holdings Ltd")
            export.html_pdf("Financial Statements", "<p>Figures.</p>", code)
            own_head = export.brand_rows_head("Usage", code, business="Alpha Holdings Ltd", own=True)
            own_foot = export.brand_rows_foot(code, own=True)
        (own, own_opts), (client, client_opts) = seen
        self.assertIn('<div class="brand">Ultrasoft Insights</div>', own)
        self.assertIn("Prepared for <b>Alpha Holdings Ltd</b>", own)
        self.assertNotIn("Test Medical Group", own, "no co-brand on the platform's own documents")
        self.assertTrue(own_opts["footer-left"].startswith("Ultrasoft Insights · built by"))
        self.assertTrue(own_head[1][0].startswith("Ultrasoft Insights · Alpha Holdings Ltd · "))
        self.assertTrue(own_foot[1][0].startswith("Prepared with Ultrasoft Insights by Ultrasoft Systems"))
        # the business's own document in the same moment follows its style
        self.assertIn('class="hd-issuer">Test Medical Group', client)
        self.assertNotIn("footer-left", client_opts)
        # the callers pass own=True: usage statements and incident reports
        import inspect

        from insights.core import plans, security
        self.assertIn("own=True", inspect.getsource(plans._send_pdf))
        self.assertIn("own=True", inspect.getsource(plans._send_sheet))
        self.assertIn("own=True", inspect.getsource(security.incident_pdf))
        self.assertIn("own=True", inspect.getsource(security.incident_xlsx))

    def test_letterhead_uploads(self):
        from command_center import branding
        b = self._business()
        name = b["name"]
        up = lambda part, raw, mime="image/png": self._call(  # noqa: E731
            self.admin, "upload_business_letterhead", name=name, part=part, data=_data_url(raw, mime))
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="2480" height="350"><script>1</script></svg>'
        self.assertIn("SVG images are not accepted", self._refused(
            "upload_business_letterhead", name=name, part="header", data=_data_url(svg, "image/svg+xml")))
        webp = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 24
        self.assertIn("PDFs cannot show WebP", self._refused(
            "upload_business_letterhead", name=name, part="header", data=_data_url(webp, "image/webp")))
        for w, h in ((1200, 1200), (800, 110), (2480, 900), (2480, 40)):
            self.assertIn("wide strip", self._refused(
                "upload_business_letterhead", name=name, part="header", data=_data_url(_png(w, h))),
                f"{w} x {h}")
        self.assertIn("wide strip", self._refused(
            "upload_business_letterhead", name=name, part="footer", data=_data_url(_png(2480, 600))),
            "a footer is shallower than a header may be")
        big = _png(*self.HEAD) + b"\x00" * (branding.LETTER_MAX_BYTES + 10)
        self.assertIn("too large", self._refused(
            "upload_business_letterhead", name=name, part="header", data=_data_url(big)))
        self.assertIn("header or footer", self._refused(
            "upload_business_letterhead", name=name, part="../x", data=_data_url(_png(*self.HEAD))))
        # 1-2 MB is allowed for a letterhead (a logo stops at 1 MB)
        roomy = _png(*self.HEAD) + b"\x00" * (branding.MAX_BYTES + 10)
        self.assertEqual(up("header", roomy).status_code, 200)
        first = self._ok("businesses")[0]["letterhead_url"]
        self.assertEqual(up("header", _png(*self.HEAD)).status_code, 200)
        second = self._ok("businesses")[0]["letterhead_url"]
        self.assertNotEqual(first, second)
        self.assertEqual(Client().get(first).status_code, 404, "the replaced header's file is removed")
        self.assertEqual(Client().get(second).status_code, 200)
        # in the files folder the nightly backup copies
        import os
        self.assertTrue(os.path.isfile(os.path.join(branding.folder(), second.rsplit("/", 1)[1])))
        self.assertIn(second.rsplit("/", 1)[1], branding.in_use())

    def test_preview(self):
        b = self._business()
        self._ok("upload_business_letterhead", name=b["name"], part="header", data=_data_url(_png(*self.HEAD)))
        before = open(self.cfg).read()
        with mock.patch("command_center.api.export._ensure_fonts", lambda: None), \
                mock.patch("shutil.which", lambda exe: None):  # no PDF engine on this laptop
            out = self._ok("preview_report_style", name=b["name"], style="letterhead", credit="small")
        self.assertIsNone(out["pdf"])
        self.assertEqual((out["style"], out["credit"]), ("letterhead", "small"))
        html = out["html"]
        self.assertIn("Report Style Preview", html)
        self.assertIn("nothing is saved", html)
        self.assertIn('class="pv-edge"><img src="data:image/png;base64,', html, "the letterhead is drawn")
        self.assertIn("Prepared with Ultrasoft Insights", html)
        self.assertIn("Page <b>1</b> of <b>1</b>", html)
        self.assertEqual(open(self.cfg).read(), before, "a preview stores nothing")
        self.assertEqual(self._ok("businesses")[0]["report_style"], "platform")
        # with an engine: the PDF itself
        import sys
        pdfmod = sys.modules["frappe.utils.pdf"]
        with mock.patch.object(pdfmod, "get_pdf", lambda html, options=None: b"%PDF-1.4 sample"), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None):
            out = self._ok("preview_report_style", name=b["name"], style="client", credit="show")
            plat = self._ok("preview_report_style")
        import base64
        self.assertEqual(base64.b64decode(out["pdf"]), b"%PDF-1.4 sample")
        self.assertEqual(plat["style"], "platform")
        self.assertEqual(self._call(self.manager, "preview_report_style").status_code, 403,
                         "the platform's own preview is the administrator's")

# ------------------------------------------------------------------------------------------
# Plans, licences and usage (insights/core/plans.py)
# ------------------------------------------------------------------------------------------
class _Usage:
    def __init__(self, i, o, r, w):
        self.input_tokens, self.output_tokens = i, o
        self.cache_read_input_tokens, self.cache_creation_input_tokens = r, w


class _Text:
    type = "text"

    def __init__(self, text):
        self.text = text

    def to_dict(self, mode="json"):
        return {"type": "text", "text": self.text}


class _Reply:
    def __init__(self, text="Sales rose.", stop="end_turn", model="claude-sonnet-5-5",
                 usage=(1000, 200, 5000, 300)):
        self.model, self.stop_reason, self.stop_details = model, stop, None
        self.usage = _Usage(*usage)
        self.content = [_Text(text)]


class _FakeAnthropic:
    """The SDK client claude.py makes: with_options(...).beta.messages.create(**body)."""

    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def with_options(self, **kw):
        return self

    @property
    def beta(self):
        return self

    @property
    def messages(self):
        return self

    def create(self, **body):
        self.sent.append(body)
        return self.replies.pop(0)


class PlansAndUsage(TransactionTestCase):
    """The product a client bought: the plan badge and Plan & Usage for a customer's
    Account Managers (counts only), Settings -> Customers for the administrator (rates,
    costs, statements), the usage ledger written where Claude replies, the monthly reset,
    the statement's arithmetic, the 80% / 100% behaviour, seats, the licence and its grace,
    and the rule that a business on no plan keeps working exactly as before."""

    databases = {"default", "aux"}
    MOD = "insights.core.plans"

    def setUp(self):
        import frappe
        SettingsPage.setUp(self)
        from insights.core.models import ConnectedBusiness
        for code, name in (("biz_a", "Alpha Medical Ltd"), ("biz_b", "Beta Trading Ltd"),
                           ("biz_c", "Gamma Supplies Ltd")):
            ConnectedBusiness.objects.create(name=name, business_name=name, business_code=code,
                                             status="Active", is_local=0, currency="GHS",
                                             site_url=f"https://{code}.test")
        frappe.conf["command_center_anthropic_key"] = "test-key-not-real"
        U = get_user_model()
        mgr = Group.objects.get(name="Insights Dashboard Manager")
        self.users = {}
        for who in ("ama@a.test", "kofi@a.test", "bea@b.test"):
            u = U.objects.create_user(who, who, "a-long-test-pass-7")
            u.groups.add(mgr)
            c = Client()
            self.assertTrue(c.login(username=who, password="a-long-test-pass-7"))
            self.users[who] = c

    def tearDown(self):
        SettingsPage.tearDown(self)

    # helpers
    def _call(self, client, fn, **args):
        r = client.post(f"/api/method/{self.MOD}.{fn}", json.dumps(args),
                        content_type="application/json")
        return r

    def _ok(self, fn, client=None, **args):
        r = self._call(client or self.admin, fn, **args)
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:500]!r}")
        return r.json()["message"]

    def _refused(self, fn, client=None, **args) -> str:
        r = self._call(client or self.admin, fn, **args)
        self.assertEqual(r.status_code, 417, f"{fn} was not refused: {r.content[:300]!r}")
        return " ".join(json.loads(m)["message"] for m in json.loads(r.json()["_server_messages"]))

    def _customer(self, name="Alpha Group", plan="essentials", businesses=("biz_a",), **kw):
        args = {"name": name, "licensed_to": kw.pop("licensed_to", name + " Ltd"), "plan": plan,
                "businesses": list(businesses), **kw}
        for k in ("limits", "rates"):
            if isinstance(args.get(k), dict):
                args[k] = json.dumps(args[k])
        return self._ok("save_customer", **args)

    def _member(self, cid, who, role="manager", **kw):
        return self._ok("set_member", id=cid, username=who, role=role, **kw)

    def _boot(self, client) -> dict:
        page = client.get("/command-center").content.decode()
        return json.loads(re.search(r"window\.CC_BOOT = (.*?);\s*$", page, re.M).group(1))

    def _ask(self, client, question="How are sales going?", code="biz_a"):
        r = client.post("/api/method/command_center.api.ask.answer",
                        json.dumps({"question": question, "business_code": code}),
                        content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:400])
        return r.json()["message"]

    def _events(self, **f):
        from insights.core.models import UsageEvent
        return list(UsageEvent.objects.filter(**f).order_by("id"))

    def _fake_analyst(self, fake):
        """agent.answer replaced by one round through the real claude.chat, whose SDK
        client is the fake: what is under test is the metering where Claude replies."""
        from command_center.ask import claude

        def answer(question, business_code=None, history=None, **kw):
            content, err = claude.chat([{"role": "user", "content": question}], [], "S", "D")
            if err:
                return {"answered": False, "analyst_error": err}
            return {"answered": True, "answer": "Sales rose.", "model": "claude-sonnet-5-5",
                    "checked": ["x"]}
        return [mock.patch("command_center.ask.claude._client", lambda: fake),
                mock.patch("command_center.ask.agent.answer", answer),
                mock.patch("command_center.ask.quick.answer", lambda *a, **k: None)]

    # --- metering --------------------------------------------------------------------
    def test_metering_at_the_claude_call_site(self):
        from insights.core.models import UsageEvent
        c = self._customer()
        self._member(c["id"], "ama@a.test")
        fake = _FakeAnthropic([_Reply(), _Reply(stop="refusal", usage=(400, 0, 0, 0)),
                               _Reply(usage=(10, 5, 0, 0))])
        with contextlib.ExitStack() as stack:
            for p in self._fake_analyst(fake):
                stack.enter_context(p)
            ok = self._ask(self.users["ama@a.test"])
            self.assertTrue(ok["answered"])
            refused = self._ask(self.users["ama@a.test"])
            self.assertFalse(refused.get("allowance"))
            # Claude called outside any question (a connection check): still on record
            from command_center.ask import claude
            from insights.compat import run_as
            with run_as("boss@test.com"):
                claude.chat([{"role": "user", "content": "OK?"}], [], "S", "")
        self.assertEqual(len(fake.sent), 3, "every request went through the one client")
        q = self._events(meter="ai_questions")
        self.assertEqual([(e.quantity, e.outcome) for e in q], [(1, "ok"), (0, "failed")],
                         "a refused question keeps its tokens and is not counted")
        first = q[0]
        self.assertEqual((first.client_id, first.business_code, first.user, first.model),
                         (c["id"], "biz_a", "ama@a.test", "claude-sonnet-5-5"))
        self.assertEqual((first.input_tokens, first.output_tokens, first.cache_read_tokens,
                          first.cache_write_tokens, first.requests), (1000, 200, 5000, 300, 1))
        # cost by the (editable) default price table: 1000x2 + 200x10 + 5000x0.10 + 300x4 per M
        self.assertEqual(str(first.est_cost), "0.005700")
        self.assertEqual(q[1].input_tokens, 400)
        loose = self._events(meter="ai_tokens")
        self.assertEqual([(e.quantity, e.input_tokens, e.client_id) for e in loose], [(0, 10, None)])
        # the ledger is never edited or deleted from
        with self.assertRaises(PermissionError):
            first.quantity = 5
            first.save()
        with self.assertRaises(PermissionError):
            UsageEvent.objects.filter(pk=first.pk).update(quantity=9)
        with self.assertRaises(PermissionError):
            UsageEvent.objects.all().delete()
        with self.assertRaises(PermissionError):
            first.delete()
        # a price change applies from now on; the past keeps its cost
        self._ok("save_prices", prices=json.dumps({"claude-sonnet-5-5": {
            "input": 100, "output": 100, "cache_read": 100, "cache_write": 100}}))
        self.assertEqual(str(UsageEvent.objects.get(pk=first.pk).est_cost), "0.005700")
        # the boot payload's badge, for this Account Manager
        badge = self._boot(self.users["ama@a.test"])["plan"]
        self.assertEqual((badge["plan"], badge["licensed_to"], badge["no_expiry"], badge["can_view"]),
                         ("Essentials", "Alpha Group Ltd", True, True))

    def test_monthly_reset(self):
        from insights.core import plans
        c = self._customer(limits={"ai_questions": 10})
        cust = plans._client(c["id"])
        from insights.compat import run_as
        with run_as("boss@test.com"):
            with mock.patch.object(plans, "now", lambda: dt.datetime(2026, 10, 31, 23, 59, 30)):
                for _ in range(4):
                    plans.record("ai_questions", 1, "biz_a")
                self.assertEqual(plans.used(cust)["ai_questions"], 4)
                self.assertEqual(plans.resets_on(), "1 November 2026")
            with mock.patch.object(plans, "now", lambda: dt.datetime(2026, 11, 1, 0, 0, 5)):
                plans.record("ai_questions", 1, "biz_a")
                self.assertEqual(plans.used(cust)["ai_questions"], 1, "a new month starts at 0")
                self.assertEqual(plans.used(cust, "2026-10")["ai_questions"], 4)
                self.assertEqual(plans.resets_on(), "1 December 2026")

    def test_statement_maths(self):
        from insights.core import plans
        from insights.compat import run_as
        c = self._customer(limits={"ai_questions": 10, "seats": 1, "ai_reports": None},
                           rates={"currency": "GHS", "base_fee": "100",
                                  "overage": {"ai_questions": "2.5", "seats": "20", "ai_reports": "50"}})
        self._member(c["id"], "ama@a.test")
        self._member(c["id"], "kofi@a.test", role="user", override_seats=1)
        with run_as("ama@a.test"):
            for _ in range(13):
                plans.record("ai_questions", 1, "biz_a")
            for _ in range(7):
                plans.record("ai_reports", 1, "biz_a")
        st = self._ok("billing_statement", id=c["id"], period=plans.period_of())
        lines = {ln["key"]: ln for ln in st["lines"]}
        self.assertEqual((lines["ai_questions"]["used"], lines["ai_questions"]["over"],
                          lines["ai_questions"]["amount"]), (13, 3, 7.5))
        self.assertEqual((lines["seats"]["used"], lines["seats"]["over"], lines["seats"]["amount"]),
                         (2, 1, 20.0))
        self.assertEqual((lines["ai_reports"]["included"], lines["ai_reports"]["over"],
                          lines["ai_reports"]["amount"]), (None, 0, 0.0), "unlimited: nothing over")
        self.assertEqual((st["currency"], st["base_fee"], st["total"]), ("GHS", 100.0, 127.5))
        # a correction is a new row, and the statement follows it
        st = self._ok("record_correction", id=c["id"], period=plans.period_of(),
                      meter="ai_questions", quantity=-2, note="Two test questions on go-live day")
        self.assertEqual(st["total"], 122.5)
        self.assertIn("Say why", self._refused("record_correction", id=c["id"], meter="ai_questions",
                                               quantity=1, note=""))
        # the plan's default rates apply where the customer has none
        self._ok("save_plan", code="essentials", name="Essentials", features="One\nTwo",
                 limits=json.dumps({"ai_questions": 200}), currency="USD", base_fee="10",
                 overage=json.dumps({"ai_reports": "1"}))
        d = self._customer(name="Delta Group", businesses=("biz_c",), limits={"ai_reports": 5})
        with run_as("boss@test.com"):
            for _ in range(6):
                plans.record("ai_reports", 1, "biz_c")
        st = self._ok("billing_statement", id=d["id"])
        self.assertEqual((st["currency"], st["base_fee"], st["total"]), ("USD", 10.0, 11.0))

    def test_allowance_at_80_and_100(self):
        from insights.core import plans
        from insights.core.models import PlanNotice
        from insights.compat import run_as
        c = self._customer(limits={"ai_questions": 5}, allow_overage=0)
        self._member(c["id"], "ama@a.test")
        self._member(c["id"], "kofi@a.test", role="user")
        with run_as("ama@a.test"):
            for _ in range(3):
                plans.record("ai_questions", 1, "biz_a")
            self.assertFalse(PlanNotice.objects.exists(), "nothing at 60%")
            plans.record("ai_questions", 1, "biz_a")
        n = list(PlanNotice.objects.all())
        self.assertEqual([(x.recipient, x.kind) for x in n], [("ama@a.test", "allowance_80")],
                         "80%: the customer's Account Managers, not its Users")
        page = self._ok("my_plan", client=self.users["ama@a.test"])
        q = next(m for m in page["meters"] if m["key"] == "ai_questions")
        self.assertEqual((q["used"], q["included"], q["pct"], q["warn"], q["full"]), (4, 5, 80.0, True, False))
        self.assertEqual(page["resets_on"], plans.resets_on())
        with run_as("ama@a.test"):
            plans.record("ai_questions", 1, "biz_a")
            self.assertEqual(plans.gate("ai_questions", "biz_a"), plans.ALLOWANCE_USED)
        kinds = sorted(PlanNotice.objects.values_list("recipient", "kind"))
        self.assertIn(("ama@a.test", "allowance_full"), kinds)
        self.assertIn(("boss@test.com", "allowance_full"), kinds)
        # the analyst says so politely, and calls no model; the rest keeps working
        fake = _FakeAnthropic([])
        with contextlib.ExitStack() as stack:
            for p in self._fake_analyst(fake):
                stack.enter_context(p)
            out = self._ask(self.users["ama@a.test"])
        self.assertTrue(out["allowance"])
        self.assertEqual(out["answer"], "This month's AI allowance is used up — your administrator can extend it.")
        self.assertEqual(fake.sent, [])
        r = self.users["ama@a.test"].post("/api/method/command_center.api.businesses.get_visible_businesses",
                                          "{}", content_type="application/json")
        self.assertEqual(r.status_code, 200)
        r = self.users["ama@a.test"].post("/api/method/command_center.api.reports.generate",
                                          json.dumps({"code": "rp01", "business_code": "biz_a"}),
                                          content_type="application/json")
        self.assertEqual(r.status_code, 200, "reports have their own allowance")
        # overage allowed (the default): it keeps working, billed as overage
        self._customer(id=c["id"], limits={"ai_questions": 5}, allow_overage=1)
        with run_as("ama@a.test"):
            self.assertIsNone(plans.gate("ai_questions", "biz_a"))
        # the analyst's own read-only tool answers from the meters
        from command_center.ask import tools
        with run_as("ama@a.test"):
            got = tools.run("ai_allowance", {}, "biz_a")
        q = next(m for m in got["meters"] if m["label"] == "AI Analyst Questions")
        self.assertEqual((got["plan"], q["used"], q["included"]), ("Essentials", 5, 5))
        self.assertNotIn("rate", json.dumps(got))

    def test_seats(self):
        c = self._customer(limits={"seats": 1})
        r = self.admin.post("/api/method/insights.core.platform_settings.add_person", json.dumps(
            {"email": "new1@a.test", "full_name": "New One", "set_later": 1, "client_id": c["id"]}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        r = self.admin.post("/api/method/insights.core.platform_settings.add_person", json.dumps(
            {"email": "new2@a.test", "full_name": "New Two", "set_later": 1, "client_id": c["id"]}),
            content_type="application/json")
        self.assertEqual(r.status_code, 417)
        self.assertIn("has used all 1 of its user seats on the Essentials plan", r.content.decode())
        self.assertFalse(get_user_model().objects.filter(username="new2@a.test").exists())
        # the administrator can override
        r = self.admin.post("/api/method/insights.core.platform_settings.add_person", json.dumps(
            {"email": "new2@a.test", "full_name": "New Two", "set_later": 1, "client_id": c["id"],
             "override_seats": 1}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        row = next(x for x in self._ok("customers")["customers"] if x["id"] == c["id"])
        self.assertEqual(row["seats_used"], 2)
        # reactivating someone takes their seat again: refused while full
        U = get_user_model()
        U.objects.filter(username="new1@a.test").update(is_active=False)
        self._ok("save_customer", id=c["id"], name="Alpha Group", plan="essentials",
                 businesses=["biz_a"], limits=json.dumps({"seats": 1}))
        r = self.admin.post("/api/method/insights.core.platform_settings.set_active",
                            json.dumps({"username": "new1@a.test", "on": 1}),
                            content_type="application/json")
        self.assertEqual(r.status_code, 417)
        self.assertIn("user seats", r.content.decode())
        # naming someone from Customers is held to the seats too
        self.assertIn("user seats", self._refused("set_member", id=c["id"], username="ama@a.test"))

    def test_licence_states(self):
        from insights.core import plans
        from insights.compat import run_as
        today = dt.date.today()
        # a business on no customer: no plan, no gate, no badge -- exactly as before
        with run_as("bea@b.test"):
            self.assertIsNone(plans.gate("ai_questions", "biz_b"))
        self.assertIsNone(self._boot(self.users["bea@b.test"])["plan"])
        # a customer with no renewal date: no expiry
        c = self._customer()
        self._member(c["id"], "ama@a.test")
        self.assertEqual(self._boot(self.users["ama@a.test"])["plan"]["state"], "active")
        cases = [(today + dt.timedelta(days=90), "active", None),
                 (today + dt.timedelta(days=10), "due", None),
                 (today - dt.timedelta(days=5), "grace", "grace period"),
                 (today - dt.timedelta(days=31), "lapsed", "paused")]
        for end, state, words in cases:
            self._customer(id=c["id"], renewal_date=end.isoformat(), grace_days=30)
            badge = self._boot(self.users["ama@a.test"])["plan"]
            self.assertEqual(badge["state"], state, end)
            if words:
                self.assertIn(words, badge["banner"])
            else:
                self.assertIsNone(badge["banner"])
        # lapsed: the AI, the reports and the scheduled sends pause; the screens do not
        with run_as("ama@a.test"):
            why = plans.gate("ai_questions", "biz_a")
            self.assertIn("Your screens and data remain available", why)
            self.assertEqual(why, plans.gate("scheduled_reports", "biz_a"))
            self.assertEqual(why, plans.gate("daily_briefs", "biz_a"))
        r = self.users["ama@a.test"].post("/api/method/command_center.api.reports.generate",
                                          json.dumps({"code": "rp01", "business_code": "biz_a"}),
                                          content_type="application/json")
        self.assertEqual(r.status_code, 417)
        self.assertIn("paused", r.content.decode())
        r = self.users["ama@a.test"].post("/api/method/command_center.api.businesses.get_visible_businesses",
                                          "{}", content_type="application/json")
        self.assertEqual(r.status_code, 200, "the screens stay readable")
        self.assertTrue(self._ok("my_plan", client=self.users["ama@a.test"])["licence"]["paused"])
        # extended at once by the administrator
        row = self._ok("extend_licence", id=c["id"], days=365)
        self.assertEqual(row["licence"]["state"], "active")
        with run_as("ama@a.test"):
            self.assertIsNone(plans.gate("ai_questions", "biz_a"))
        # reminders at 60/30/7 days, to the administrator and the Account Managers, once
        self._customer(id=c["id"], renewal_date=(today + dt.timedelta(days=30)).isoformat())
        from insights.core.models import PlanNotice, UsageEvent
        with run_as("Administrator"):
            plans.daily()
            plans.daily()
        got = sorted(PlanNotice.objects.filter(kind="renewal").values_list("recipient", flat=True))
        self.assertEqual(got, ["ama@a.test", "boss@test.com"])
        self.assertEqual(UsageEvent.objects.filter(meter="seats", outcome="snapshot").count(), 1,
                         "one snapshot a day")
        bell = self._ok("notices", client=self.users["ama@a.test"])
        self.assertIn("renews in 30 days", bell[0]["title"])
        self._ok("dismiss_notice", client=self.users["ama@a.test"], id=bell[0]["id"])
        self.assertEqual(self._ok("notices", client=self.users["ama@a.test"]), [])
        # month end: the administrator is told the statements are ready, nothing is sent
        with mock.patch.object(plans, "now", lambda: dt.datetime(2026, 12, 1, 0, 30)), \
                run_as("Administrator"):
            plans.daily()
        ready = PlanNotice.objects.get(kind="statements", dedupe="statements:2026-11")
        self.assertEqual(ready.recipient, "boss@test.com")
        self.assertIn("November 2026", ready.title)

    def test_access_control(self):
        a = self._customer(rates={"currency": "GHS", "base_fee": "999"})
        b = self._customer(name="Beta Group", businesses=("biz_b",))
        self._member(a["id"], "ama@a.test")
        self._member(a["id"], "kofi@a.test", role="user")
        self._member(b["id"], "bea@b.test")
        ama, kofi, bea = (self.users[k] for k in ("ama@a.test", "kofi@a.test", "bea@b.test"))
        mine = self._ok("my_plan", client=ama)
        self.assertEqual(mine["client"], "Alpha Group")
        text = json.dumps(mine)
        for word in ("base_fee", "999", "rate", "est_cost", "overage\": {"):
            self.assertNotIn(word, text, "no money on a customer's own page")
        self.assertEqual(self._call(ama, "my_plan", client_id=b["id"]).status_code, 403,
                         "a manager of A never sees B")
        self.assertEqual(self._call(ama, "usage_statement", client_id=b["id"]).status_code, 403)
        self.assertEqual(self._call(kofi, "my_plan").status_code, 403, "a User sees the badge only")
        badge = self._boot(kofi)["plan"]
        self.assertEqual((badge["plan"], badge["can_view"]), ("Essentials", False))
        self.assertEqual(self._call(self.manager, "my_plan").status_code, 403, "no customer")
        self.assertIsNone(self._boot(self.manager)["plan"])
        self.assertEqual(self._ok("my_plan", client=bea)["client"], "Beta Group")
        # the administrator's calls, refused to every manager, delegates included
        self.admin.post("/api/method/insights.core.platform_settings.set_settings_access",
                        json.dumps({"username": "ama@a.test", "sections": ["people", "businesses"]}),
                        content_type="application/json")
        for fn in ("customers", "save_customer", "extend_licence", "remove_customer", "set_member",
                   "record_correction", "billing_statement", "plan_settings", "save_plan",
                   "save_prices"):
            self.assertEqual(self._call(ama, fn, id=a["id"]).status_code, 403, fn)
            self.assertEqual(self._call(Client(), fn).status_code, 401, fn)
        self.assertNotIn("customers", self._boot(ama)["settings_sections"])
        self.assertIn("customers", self._boot(self.admin)["settings_sections"])
        # View Plans: every tier by features and limits, never a price
        tiers = self._ok("plans", client=kofi)
        self.assertEqual([p["name"] for p in tiers["plans"]],
                         ["Essentials", "Professional", "Enterprise", "Custom"])
        self.assertNotIn("base_fee", json.dumps(tiers))
        # Request a Quotation, with no email set up: the vendor's contact instead
        self._ok_settings("set_brand", product_name="Acme Insight", company="Acme Systems",
                          email="sales@acme.test")
        out = self._ok("request_quote", client=ama, plan="professional", message="We are growing.")
        self.assertFalse(out["sent"])
        self.assertEqual(out["contact"]["email"], "sales@acme.test")
        self.assertEqual(self._call(kofi, "request_quote", plan="professional").status_code, 403)

    def _ok_settings(self, fn, **args):
        r = self.admin.post(f"/api/method/insights.core.platform_settings.{fn}", json.dumps(args),
                            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r.json()["message"]

    def test_statements_carry_the_brand(self):
        import io
        import sys

        from openpyxl import load_workbook
        from insights.core import plans
        from insights.compat import run_as
        self._ok_settings("set_brand", product_name="Acme Insight", company="Acme Systems",
                          email="hello@acme.test")
        c = self._customer(rates={"currency": "GHS", "base_fee": "100"}, limits={"ai_questions": 1},
                           licensed_to="Alpha Holdings Ltd")
        self._member(c["id"], "ama@a.test")
        with run_as("ama@a.test"):
            plans.record("ai_questions", 1, "biz_a")
            plans.record("ai_questions", 1, "biz_a")
        # the business's own Report Style is not the platform's usage statement's
        from insights.core import platform_settings as ps
        with run_as("Administrator"):
            cfg = ps._brand_cfg()
            cfg["businesses"] = {"biz_a": {"display_name": "Zed Client", "style": "client",
                                           "credit": "hide"}}
            ps._save_brand(cfg)
        seen = []
        pdfmod = sys.modules["frappe.utils.pdf"]
        with mock.patch.object(pdfmod, "get_pdf", lambda html, options=None: (seen.append((html, options)), b"%PDF")[1]), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None):
            r = self._call(self.users["ama@a.test"], "usage_statement", format="pdf")
            self.assertEqual(r.status_code, 200, r.content[:300])
            self.assertEqual(r.content, b"%PDF")
            r = self._call(self.admin, "billing_statement", id=c["id"], format="pdf")
            self.assertEqual(r.status_code, 200, r.content[:300])
        label = plans.period_label(plans.period_of())
        for (html, options), money in zip(seen, (False, True)):
            self.assertIn("Usage Statement", html)
            self.assertIn("Prepared for <b>Alpha Holdings Ltd</b>", html)
            self.assertIn(label, html)
            self.assertNotIn("Figures as at", html)
            self.assertNotIn("Acme Insight · built by Acme Systems", html,
                             "the credit is the page footer's, not repeated in the closing note")
            self.assertEqual(options["footer-left"], "Acme Insight · built by Acme Systems · hello@acme.test")
            self.assertEqual("Total for the month" in html, money)
            self.assertEqual("GHS" in html, money, "money only on the administrator's")
            self.assertNotIn("Zed Client", html, "a usage statement ignores the client's style")
        self.assertIn("not an invoice and has not been sent", seen[1][0])
        r = self._call(self.users["ama@a.test"], "usage_statement", format="xlsx")
        wb = load_workbook(io.BytesIO(r.content))
        ws = wb["Usage"]
        self.assertTrue(ws["A2"].value.startswith(f"Acme Insight · Alpha Holdings Ltd · {label}"))
        self.assertEqual(ws.cell(row=ws.max_row, column=1).value,
                         "Prepared with Acme Insight by Acme Systems · hello@acme.test")
        self.assertEqual(wb.sheetnames, ["Usage"], "no ledger, no money for the customer")
        r = self._call(self.admin, "billing_statement", id=c["id"], format="xlsx")
        wb = load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ["Usage", "Ledger"])
        rows = [[c.value for c in row] for row in wb["Usage"].iter_rows()]
        self.assertIn(["Total for the month", None, None, None, None, None, 100], rows)


# --- Settings -> Security --------------------------------------------------------------------
OLD = str(TODAY - dt.timedelta(days=400)) + " 09:00:00"


def _sec_match(row, filters) -> bool:
    items = filters.items() if isinstance(filters, dict) else [
        (f[0], f[1:]) if len(f) == 3 else (f[1], f[2:]) for f in (filters or [])]
    for field, cond in items:
        if isinstance(cond, (list, tuple)) and len(cond) == 2 and isinstance(cond[0], str):
            op, val = cond
        else:
            op, val = "=", cond
        v = row.get(field)
        if op == "=" and v != val:
            return False
        if op == "in" and v not in val:
            return False
        if op == ">=" and str(v or "") < str(val):
            return False
        if op == "is" and val == "set" and not v:
            return False
    return True


class SecurityERPNext(FakeERPNext):
    """The fake ERPNext, with the doctypes the security watch reads; any of them can be
    refused (403), and the whole site can stop answering."""

    def __init__(self):
        super().__init__()
        self.refuse, self.down = set(), False
        now = dt.datetime.now()
        recent = str(now - dt.timedelta(hours=2))[:19]
        self.data = {
            "Server Script": [
                {"name": "poc_v15_doctype_aef3", "script_type": "API", "api_method": "poc_run",
                 "allow_guest": 1, "disabled": 0, "reference_doctype": None, "doctype_event": None,
                 "event_frequency": None, "modified": OLD, "modified_by": "abigail@biz.test",
                 "owner": "abigail@biz.test", "creation": OLD,
                 "script": "import_line = 1\nout = subprocess.run(frappe.form_dict.cmd, shell=True)\n"
                           "frappe.response['message'] = out"},
                {"name": "Set Customer Group", "script_type": "DocType Event", "api_method": None,
                 "allow_guest": 0, "disabled": 0, "reference_doctype": "Customer",
                 "doctype_event": "Before Save", "event_frequency": None, "modified": OLD,
                 "modified_by": "it@biz.test", "owner": "it@biz.test", "creation": OLD,
                 "script": "if not doc.customer_group:\n    doc.customer_group = 'All Customer Groups'"},
            ],
            "Console Log": [],
            "Has Role": [
                {"parent": "Administrator", "role": "System Manager", "creation": OLD, "parenttype": "User"},
                {"parent": "it@biz.test", "role": "System Manager", "creation": OLD, "parenttype": "User"},
                {"parent": "it@biz.test", "role": "Accounts User", "creation": OLD, "parenttype": "User"},
            ],
            "User": [
                {"name": "Administrator", "full_name": "Administrator", "enabled": 1,
                 "user_type": "System User", "creation": OLD, "modified": OLD, "owner": "Administrator"},
                {"name": "it@biz.test", "full_name": "Kofi IT", "enabled": 1, "user_type": "System User",
                 "creation": OLD, "modified": OLD, "owner": "Administrator", "last_login": recent,
                 "last_ip": "41.1.1.1", "api_key": None},
                {"name": "reader@test.com", "full_name": "Platform Reader", "enabled": 1,
                 "user_type": "System User", "creation": OLD, "modified": OLD, "owner": "it@biz.test",
                 "api_key": "readerkey0001abcd"},
                {"name": "ama@biz.test", "full_name": "Ama Sales", "enabled": 1, "user_type": "System User",
                 "creation": OLD, "modified": OLD, "owner": "it@biz.test", "api_key": None},
            ],
            "Activity Log": [
                {"name": "AL-1", "user": "ama@biz.test", "full_name": "Ama Sales", "operation": "Login",
                 "status": "Success", "ip_address": "41.1.1.5", "creation": recent},
            ],
        }
        self.settings = {"name": "System Settings", "modified": OLD, "modified_by": "Administrator",
                         "enable_two_factor_auth": 0, "enable_password_policy": 1,
                         "minimum_password_score": "3", "allow_consecutive_login_attempts": 5,
                         "allow_login_using_mobile_number": 0, "allow_login_using_user_name": 0,
                         "allow_error_traceback": 0, "session_expiry": "12:00"}

    def __call__(self, method_name):
        inner = super().__call__(method_name)

        def call(url, **kw):
            if self.down:
                import requests
                raise requests.ConnectionError("connection refused")
            return inner(url, **kw)
        return call

    def answer(self, m, p):
        doctype = p.get("doctype")
        if m == "frappe.client.get" and doctype == "System Settings":
            if doctype in self.refuse:
                return _R(403, {"exc_type": "PermissionError"})
            return _R(200, {"message": dict(self.settings)})
        if doctype in self.data and m in ("frappe.client.get_list", "frappe.client.get_count"):
            if doctype in self.refuse:
                return _R(403, {"exc_type": "PermissionError", "_server_messages": json.dumps(
                    [json.dumps({"message": f"No permission for {doctype}"})])})
            filters = p.get("filters") or {}
            filters = json.loads(filters) if isinstance(filters, str) else filters
            rows = [r for r in self.data[doctype] if _sec_match(r, filters)]
            if m == "frappe.client.get_count":
                return _R(200, {"message": len(rows)})
            fields = p.get("fields") or ["name"]
            fields = json.loads(fields) if isinstance(fields, str) else fields
            return _R(200, {"message": [{f: r.get(f) for f in fields} for r in rows]})
        return super().answer(m, p)


class Security(TransactionTestCase):
    """Settings -> Security (insights/core/security.py, security_watch.py): for the
    administrator only -- a manager, a delegate given every grantable section and a guest
    are all refused, and it is never in their boot payload; every sign-in attempt is in the
    record (failures, lockouts, never a password); Unlock; new-address flags; Sign Out
    Everywhere ends sessions; the ERPNext watch against the fake ERPNext (a Server Script
    with subprocess, a new System Manager, a refused read with its guide, an unreachable
    site); incidents and the Incident Report; alerts sent once; the analyst cannot reach it."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    SEC = "insights.core.security"
    setUp_page = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call
    _ok = SettingsPage._ok

    def setUp(self):
        self.setUp_page()
        self.sec = SecurityERPNext()
        for p in (mock.patch("requests.get", self.sec("GET")),
                  mock.patch("requests.post", self.sec("POST"))):
            p.start()
            self.patches.append(p)

    def _s(self, fn, client=None, expect=200, **args):
        r = (client or self.admin).post(f"/api/method/{self.SEC}.{fn}", json.dumps(args),
                                        content_type="application/json")
        self.bodies.append(r.content.decode(errors="replace"))
        self.assertEqual(r.status_code, expect, f"{fn}: {r.content[:500]!r}")
        if expect == 200 and r["Content-Type"].startswith("application/json"):
            return r.json()["message"]
        return r

    def _refused_words(self, fn, **args) -> str:
        r = self._s(fn, expect=417, **args)
        return " ".join(json.loads(m)["message"] for m in json.loads(r.json()["_server_messages"]))

    def _boot(self, client) -> dict:
        page = client.get("/command-center").content.decode()
        return json.loads(re.search(r"window\.CC_BOOT = (.*?);\s*$", page, re.M).group(1))

    def _login(self, c, usr, pwd, ip="41.66.1.1", ua="Mozilla/5.0 (Windows NT 10.0) Chrome/120.0 Safari/537.36"):
        return c.post("/api/method/login", json.dumps({"usr": usr, "pwd": pwd}),
                      content_type="application/json", REMOTE_ADDR=ip, HTTP_USER_AGENT=ua)

    def _business(self):
        self._ok("add_business", business_name="Test Medical Ltd", site_url="https://erp.test/",
                 api_key="key-abcd1234", api_secret="biz-secret-value-71x")
        from insights.core.models import ConnectedBusiness
        return ConnectedBusiness.objects.get(pk="Test Medical Ltd")

    def _run(self):
        from insights.compat import run_as
        from insights.core import security_watch
        with run_as("boss@test.com"):
            return security_watch.run()

    def _notices(self, who="boss@test.com"):
        from insights.core.models import PlanNotice
        return list(PlanNotice.objects.filter(recipient=who, kind="security"))

    # --- who may ------------------------------------------------------------------------
    def test_administrator_only(self):
        from insights.compat import WHITELIST
        names = [k.rsplit(".", 1)[1] for k in WHITELIST if k.startswith(self.SEC + ".")]
        self.assertGreaterEqual(len(names), 18)
        # a delegate given every section that can be given is still refused
        self._ok("set_settings_access", username="manager@test.com",
                 sections=["businesses", "people", "keys"])
        for fn in names:
            r = self.manager.post(f"/api/method/{self.SEC}.{fn}", json.dumps({"id": 1, "username": "boss@test.com"}),
                                  content_type="application/json")
            self.assertEqual(r.status_code, 403, f"{fn} answered a delegate: {r.status_code}")
            self.assertEqual(Client().post(f"/api/method/{self.SEC}.{fn}", "{}",
                                           content_type="application/json").status_code, 401, fn)
        self.assertIn("security", self._boot(self.admin)["settings_sections"])
        self.assertNotIn("security", self._boot(self.manager)["settings_sections"])
        r = self._call(self.admin, "set_settings_access", username="manager@test.com",
                       sections=["security"])
        self.assertEqual(r.status_code, 417, "Security can never be given")
        self.assertIsInstance(self._s("overview")["open_findings"], dict)

    # --- the sign-in record -------------------------------------------------------------------
    def test_sign_ins_recorded_locked_and_unlocked(self):
        from insights.core.models import SecurityEvent
        U = get_user_model()
        ama = U.objects.create_user("ama@test.com", "ama@test.com", "a-long-test-pass-8")
        ama.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        c = Client()
        codes = [self._login(c, "ama@test.com", "wrong-password-z").status_code for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])
        # a password typed in the email box is never kept
        self.assertEqual(self._login(Client(), "Hunter2-Secret", "x", ip="41.66.9.9").status_code, 401)
        ev = list(SecurityEvent.objects.filter(kind="sign_in").order_by("at", "id"))
        self.assertEqual([e.outcome for e in ev], ["failed"] * 5 + ["blocked", "failed"])
        self.assertEqual([e.locked for e in ev[:5]], [False] * 4 + [True])
        self.assertTrue(all(e.username == "ama@test.com" and e.known_user for e in ev[:6]))
        self.assertEqual(ev[0].agent, "Chrome on Windows")
        self.assertEqual(ev[6].username, "(not an email address, 14 characters)")
        for e in SecurityEvent.objects.all():
            for v in (e.username, e.note, e.agent):
                self.assertNotIn("hunter2", v.lower())
                self.assertNotIn("wrong-password", v)
        # the record is append-only
        with self.assertRaises(PermissionError):
            SecurityEvent.objects.filter(pk=ev[0].pk).update(outcome="success")
        with self.assertRaises(PermissionError):
            ev[0].delete()
        seen = self._s("sign_ins", days=1)
        self.assertEqual(seen["by_account"][0]["username"], "ama@test.com")
        self.assertEqual(seen["by_account"][0]["failures"], 6)
        locks = seen["lockouts"]
        pair = [x for x in locks if x["kind"] == "pair"]
        self.assertEqual((pair[0]["username"], pair[0]["ip"]), ("ama@test.com", "41.66.1.1"))
        # Unlock: the right password works again at once
        self.assertEqual(self._login(c, "ama@test.com", "a-long-test-pass-8").status_code, 429)
        out = self._s("unlock", kind="pair", username="ama@test.com", ip="41.66.1.1")
        self.assertFalse([x for x in out["lockouts"] if x["kind"] == "pair"])
        self.assertIn("not an address", self._refused_words("unlock", kind="ip", ip="nonsense"))
        self.assertEqual(self._login(c, "ama@test.com", "a-long-test-pass-8").status_code, 200)
        ok = SecurityEvent.objects.filter(kind="sign_in", outcome="success").get()
        self.assertTrue(ok.first_seen and ok.new_ip)
        self.assertEqual(SecurityEvent.objects.filter(kind="unlock").get().actor, "boss@test.com")
        whats = " | ".join(x["what"] for x in self._s("changes"))
        self.assertIn("unlocked sign-in for ama@test.com from 41.66.1.1", whats)

    def test_new_address_flag_and_alert_once(self):
        from insights.core.models import SecurityEvent, SecurityFinding
        c = Client()
        self.assertEqual(self._login(c, "boss@test.com", "a-long-test-pass-5", ip="41.66.1.1").status_code, 200)
        self.assertEqual(self._login(Client(), "boss@test.com", "a-long-test-pass-5", ip="41.66.1.1").status_code, 200)
        self.assertEqual(self._login(Client(), "boss@test.com", "a-long-test-pass-5", ip="185.7.7.7",
                                     ua="Mozilla/5.0 (Macintosh; Intel Mac OS X 14) Firefox/130.0").status_code, 200)
        self.assertEqual(self._login(Client(), "boss@test.com", "a-long-test-pass-5", ip="185.7.7.7").status_code, 200)
        flags = [(e.ip, e.first_seen, e.new_ip, e.new_agent) for e in
                 SecurityEvent.objects.filter(kind="sign_in").order_by("at", "id")]
        self.assertEqual(flags, [("41.66.1.1", True, True, True), ("41.66.1.1", False, False, False),
                                 ("185.7.7.7", False, True, True), ("185.7.7.7", False, False, False)])
        f = SecurityFinding.objects.get(check_id="admin_new_ip")
        self.assertIn("185.7.7.7", f.title + f.detail)
        self.assertTrue(f.alerted)
        self.assertEqual(len(self._notices()), 1, "one alert for one finding, never repeated")
        self.assertEqual(self._notices()[0].link, "security")
        flagged = self._s("sign_ins", days=7)["flagged"]
        self.assertEqual({x["ip"] for x in flagged}, {"41.66.1.1", "185.7.7.7"})
        # a lockout storm: one critical finding, one alert
        for who in ("x1@test.com", "x2@test.com", "x3@test.com"):
            for _ in range(5):
                self._login(Client(), who, "nope-nope-nope", ip="203.0.113.9")
        storm = SecurityFinding.objects.get(check_id="lockout_storm")
        self.assertEqual(storm.severity, "critical")
        for _ in range(5):
            self._login(Client(), "x4@test.com", "nope-nope-nope", ip="203.0.113.9")
        self.assertEqual(SecurityFinding.objects.filter(check_id="lockout_storm").count(), 1)
        self.assertEqual(len(self._notices()), 2)

    def test_sign_out_everywhere(self):
        c1, c2 = Client(), Client()
        self.assertTrue(c1.login(username="manager@test.com", password="a-long-test-pass-6"))
        self.assertTrue(c2.login(username="manager@test.com", password="a-long-test-pass-6"))
        url = "/api/method/command_center.api.businesses.get_visible_businesses"
        self.assertEqual(c1.post(url, "{}", content_type="application/json").status_code, 200)
        rows = {r["username"]: r for r in self._s("sessions")}
        self.assertEqual(rows["manager@test.com"]["count"], 3)  # setUp's client too
        self.assertNotIn("session_key", json.dumps(rows))
        out = self._s("sign_out_everywhere", username="manager@test.com")
        self.assertEqual(out["ended"], 3)
        for c in (c1, c2, self.manager):
            self.assertIn(c.post(url, "{}", content_type="application/json").status_code, (401, 403))
        # the administrator's own: every session but this one
        other = Client()
        self.assertTrue(other.login(username="boss@test.com", password="a-long-test-pass-5"))
        out = self._s("sign_out_everywhere", username="boss@test.com")
        self.assertEqual(out["ended"], 1)
        self.assertEqual(self.admin.post(url, "{}", content_type="application/json").status_code, 200)
        self.assertIn(other.post(url, "{}", content_type="application/json").status_code, (401, 403))
        self.assertIn("signed manager@test.com out everywhere",
                      " | ".join(x["what"] for x in self._s("changes")))

    # --- the ERPNext watch -------------------------------------------------------------------
    def test_watch_flags_scripts_admins_keys_and_settings(self):
        from insights.core.models import SecurityCheck, SecurityFinding
        self._business()
        out = self._s("run_watch")
        self.assertIn("7 of 7 checks ran", out["says"])
        view = self._s("watch")
        found = {f["title"]: f for f in view["findings"]}
        script = found["Server Script can reach the server: poc_v15_doctype_aef3"]
        self.assertEqual(script["severity"], "critical")
        self.assertIn("subprocess", json.dumps(script["evidence"]))
        self.assertEqual(script["doc_url"], "https://erp.test/app/server-script/poc_v15_doctype_aef3")
        self.assertIn("Anyone can call this Server Script without signing in: poc_v15_doctype_aef3", found)
        self.assertNotIn("Server Script can reach the server: Set Customer Group", found)
        self.assertEqual(found["Two-factor sign-in is off"]["severity"], "medium")
        self.assertTrue(found["Two-factor sign-in is off"]["doc_url"].endswith("/app/system-settings"))
        # first run: a baseline, not a flood of "new" findings
        self.assertFalse([t for t in found if t.startswith(("New System Manager", "API key", "New user"))])
        # nothing of the code, nor a whole key, is kept or shown
        for row in SecurityCheck.objects.all():
            self.assertNotIn("subprocess", row.baseline)
            self.assertNotIn("readerkey0001abcd", row.baseline)
        self.assertEqual(len(self._notices()), 1, "the critical script, alerted once")

        # someone is made System Manager, a key appears, a sign-in from a new address,
        # and the System Console is used
        self.sec.data["Has Role"].append({"parent": "ama@biz.test", "role": "System Manager",
                                          "creation": OLD, "parenttype": "User"})
        self.sec.data["User"][3]["api_key"] = "amakey000000wxyz"
        self.sec.data["Activity Log"].append({"name": "AL-2", "user": "ama@biz.test", "full_name": "Ama Sales",
                                              "operation": "Login", "status": "Success",
                                              "ip_address": "185.220.101.4",
                                              "creation": str(dt.datetime.now())[:19]})
        self.sec.data["Console Log"].append({"name": "CL-9", "owner": "ama@biz.test",
                                             "creation": str(dt.datetime.now())[:19],
                                             "script": "import os\nos.system('id')"})
        self._run()
        self._run()   # and once more: nothing is alerted twice
        found = {f["title"]: f for f in self._s("watch")["findings"]}
        admin = found["New System Manager: ama@biz.test"]
        self.assertEqual(admin["severity"], "critical")
        self.assertEqual(admin["doc_url"], "https://erp.test/app/user/ama%40biz.test")
        self.assertEqual(found["API key generated for ama@biz.test"]["severity"], "high")
        self.assertIn("Sign-in from a new address: ama@biz.test", found)
        self.assertEqual(found["Code was run in the System Console by ama@biz.test"]["severity"], "critical")
        titles = [n.title for n in self._notices()]
        self.assertEqual(len(titles), len(set(titles)), "each alert once")
        self.assertIn("Security: New System Manager: ama@biz.test", titles)
        for body in self.bodies:
            self.assertNotIn("amakey000000wxyz", body)
            self.assertNotIn("biz-secret-value-71x", body)

        # the script is removed: its finding clears by itself; the new admin stays open
        self.sec.data["Server Script"].pop(0)
        self._run()
        self.assertEqual(SecurityFinding.objects.get(title__startswith="Server Script can reach").status, "cleared")
        self.assertEqual(SecurityFinding.objects.get(title="New System Manager: ama@biz.test").status, "open")
        ack = self._s("acknowledge", id=admin["id"])
        self.assertEqual((ack["status"], ack["acknowledged_by"]), ("acknowledged", "boss@test.com"))

    def test_watch_refused_and_unreachable(self):
        self._business()
        self.sec.refuse = {"Server Script", "System Settings"}
        self._s("run_watch")
        b = self._s("watch")["businesses"][0]
        st = {c["id"]: c for c in b["checks"]}
        self.assertEqual(st["server_scripts"]["status"], "refused")
        self.assertTrue(st["server_scripts"]["guide"])
        self.assertIn("Role Permissions Manager", st["server_scripts"]["message"])
        self.assertIn("optional", st["server_scripts"]["message"])
        self.assertIn("Server Script", st["server_scripts"]["message"])
        self.assertEqual(st["settings"]["status"], "refused")
        self.assertEqual(st["admins"]["status"], "ok")
        # the site stops answering: said, nothing breaks
        self.sec.down = True
        out = self._run()
        self.assertEqual(set(out[0]["checks"].values()), {"unreachable"})
        st = {c["id"]: c for c in self._s("watch")["businesses"][0]["checks"]}
        self.assertEqual(st["admins"]["status_label"], "Unreachable")
        self.assertIn("did not answer", st["admins"]["message"])

    # --- incidents -------------------------------------------------------------------------
    def test_incident_lifecycle_and_report(self):
        import sys
        self._business()
        self._s("run_watch")
        f = next(x for x in self._s("watch")["findings"] if x["severity"] == "critical")
        inc = self._s("open_incident", finding_id=f["id"])
        self.assertEqual((inc["ref"], inc["status"], inc["severity"]), ("INC-0001", "Open", "critical"))
        self.assertEqual(inc["businesses"], ["test_medical_ltd"])
        self.assertEqual(inc["finding_rows"][0]["id"], f["id"])
        self.assertIn("Type the incident's title", self._refused_words("open_incident", title=" "))
        self.assertIn("too long", self._refused_words("add_incident_note", id=inc["id"], text="x" * 4001))
        self._s("update_incident", id=inc["id"], impact="Commands could be run on the server.",
                actions="Disabled the script.\n\nRotated the account's password.",
                recommendations="Review Server Scripts weekly.", lessons="Watch for new scripts.")
        self._s("add_incident_note", id=inc["id"], text="Script disabled on the business's ERPNext.")
        self._s("set_incident_status", id=inc["id"], status="Investigating")
        self.assertIn("root cause", self._refused_words("set_incident_status", id=inc["id"], status="Resolved"))
        self._s("update_incident", id=inc["id"], root_cause="A compromised user account created the script.")
        done = self._s("set_incident_status", id=inc["id"], status="Resolved", note="Closed after review.")
        self.assertEqual(done["status"], "Resolved")
        self.assertTrue(done["resolved_at"])
        kinds = [n["kind"] for n in done["notes"]]
        self.assertEqual(kinds[0], "opened")
        self.assertIn("note", kinds)
        self.assertEqual(kinds.count("status"), 2)
        self.assertEqual(len(self._s("incidents")), 1)

        seen = []
        pdfmod = sys.modules["frappe.utils.pdf"]
        with mock.patch.object(pdfmod, "get_pdf", lambda html, options=None: (seen.append((html, options)), b"%PDF")[1]), \
                mock.patch("command_center.api.export._ensure_fonts", lambda: None):
            r = self._s("incident_pdf", id=inc["id"])
        self.assertEqual(r.status_code, 200)
        self.assertIn("Incident Report", r["Content-Disposition"])
        html, options = seen[0]
        self.assertIn("Ultrasoft Insights", html)
        self.assertIn("Incident Report", html)
        for section in ("1. Summary", "2. Impact", "3. Timeline", "4. Evidence", "5. Actions Taken",
                        "6. Root Cause", "7. Recommendations", "8. Sign-Off", "Lessons Learned"):
            self.assertIn(section, html)
        self.assertIn("A compromised user account created the script.", html)
        self.assertIn("poc_v15_doctype_aef3", html)
        self.assertIn("Prepared for <b>Test Medical Ltd</b>", html)
        self.assertTrue(options["footer-left"].startswith("Ultrasoft Insights"))
        r = self._s("incident_xlsx", id=inc["id"])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"PK"))

    # --- posture, changes, and the analyst -------------------------------------------------
    def test_posture_runs_no_command(self):
        import subprocess
        boom = mock.Mock(side_effect=AssertionError("the web app ran a system command"))
        with mock.patch.object(subprocess, "run", boom), mock.patch.object(subprocess, "Popen", boom), \
                mock.patch("os.system", boom):
            p = self._s("posture")
        labels = {x["label"] for x in p["items"]}
        for want in ("Debug Mode Off", "Session Cookie HTTPS Only", "Strict Transport Security (HSTS)",
                     "Allowed Host Names", "insights.json Readable By Its Owner Only",
                     "Backup In The Last 36 Hours"):
            self.assertIn(want, labels)
        self.assertIn("sudo ufw status verbose", [m["command"] for m in p["manual"]])
        self._ok("set_claude_key", key="sk-ant-test-0000wxyz")
        self._ok("set_paused", name=self._business().pk, paused=1)
        rows = self._s("changes")
        kinds = {r["what"]: r["kind"] for r in rows}
        self.assertEqual(kinds["replaced the Claude key"], "Claude Key")
        self.assertTrue(any(k == "Business Keys" for k in kinds.values()))
        self.assertNotIn("paused Test Medical Ltd", kinds, "not security-relevant")
        for r in rows:
            self.assertNotIn("sk-ant-test-0000wxyz", r["what"])

    def test_the_analyst_cannot_reach_security_data(self):
        import pathlib

        from django.conf import settings

        from command_center.ask import tools
        for doctype in ("Security Event", "Security Finding", "Security Incident", "Server Script",
                        "Console Log", "Activity Log"):
            with self.assertRaises(tools.ToolError):
                tools._doctype_allowed(doctype, None)
        self.assertFalse([t for t in tools.TOOLS if "secur" in t.lower()])
        ask = pathlib.Path(settings.BASE_DIR, "command_center", "ask")
        for py in ask.rglob("*.py"):
            text = py.read_text()
            self.assertNotIn("insights.core.security", text, py.name)
            self.assertNotIn("insights_security", text, py.name)
            self.assertNotIn("SecurityEvent", text, py.name)


# ---------------------------------------------------------------------------------------
# Promised orders and what covers them (command_center/coverage.py, api/coverage.py): the
# linked chain MR -> PO -> receipt -> invoice, likely purchase orders shared out without
# double counting, every state, the late flags, the guide where nothing links, a business
# that does not answer, managers only, and the analyst's tool.
# ---------------------------------------------------------------------------------------
def cover_rows(minimal=False) -> dict:
    """A business's ERPNext for the coverage, as rows per doctype. Dates against today.

    SO-1  (Ama Clinic, late)   L1  60 of A: 20 free in W1, 10 received on PO-1 (raised from
                                   MR-1, which names the line), 30 still on PO-1  -> On Order, linked
                               L2  5 of B: nothing, an old PO for B far outside the window
                                                                                 -> Not Ordered
    SO-2  (Kofi Stores)        L3  30 of C: PO-2 (50 of C, no order named, raised 2 days
                                   after, past its date)                -> On Order, likely
    SO-3  (Esi Pharmacy)       L4  40 of C: the 20 left on PO-2         -> Partly Covered
    SO-4  (Esi Pharmacy)       L5  3 of E: 3 held in W2                  -> In Stock (elsewhere)
                               L6  1 of SVC, a service                  -> Not a Stock Item
    PO-4 has 100 of C for another order (SO-OLD): never likely for these.
    """
    d = lambda n: str(TODAY + dt.timedelta(days=n))  # noqa: E731
    so = lambda name, cust, made, due: {"name": name, "customer": cust, "customer_name": cust,  # noqa: E731
                                        "transaction_date": d(made), "delivery_date": d(due),
                                        "status": "To Deliver and Bill", "base_grand_total": 0,
                                        "base_net_total": 0, "per_delivered": 0, "docstatus": 1}
    line = lambda parent, name, idx, item, q, rate, wh="W1", due=None: {  # noqa: E731
        "parent": parent, "name": name, "idx": idx, "item_code": item, "item_name": f"Item {item}",
        "warehouse": wh, "qty": q, "delivered_qty": 0, "conversion_factor": 1, "stock_uom": "Pcs",
        "base_net_rate": rate, "delivery_date": due, "delivered_by_supplier": 0, "docstatus": 1}
    if minimal:
        return {"Sales Order": [so("SO-9", "Yaw Clinic", -30, -10)],
                "Sales Order Item": [line("SO-9", "L9", 1, "CVR-NONE", 4, 2500)]}
    po = lambda name, sup, made, due, status="To Receive and Bill": {  # noqa: E731
        "name": name, "supplier": sup, "transaction_date": d(made), "schedule_date": d(due),
        "status": status, "per_received": 10, "docstatus": 1}
    pol = lambda parent, name, item, q, recd, due, so_=None, soi=None, mr=None, mri=None: {  # noqa: E731
        "parent": parent, "name": name, "item_code": item, "warehouse": "W1", "qty": q,
        "received_qty": recd, "conversion_factor": 1, "schedule_date": d(due),
        "expected_delivery_date": None, "sales_order": so_, "sales_order_item": soi,
        "material_request": mr, "material_request_item": mri, "docstatus": 1}
    return {
        "Sales Order": [so("SO-1", "Ama Clinic", -20, -5), so("SO-2", "Kofi Stores", -10, 10),
                        so("SO-3", "Esi Pharmacy", -9, 20), so("SO-4", "Esi Pharmacy", -3, 30)],
        "Sales Order Item": [line("SO-1", "L1", 1, "A", 60, 10), line("SO-1", "L2", 2, "B", 5, 100),
                             line("SO-2", "L3", 1, "C", 30, 20), line("SO-3", "L4", 1, "C", 40, 20),
                             line("SO-4", "L5", 1, "E", 3, 50), line("SO-4", "L6", 2, "SVC", 1, 300)],
        "Item": [{"name": "SVC", "is_stock_item": 0}],
        "Warehouse": [{"name": "W1", "warehouse_type": None, "disabled": 0, "is_group": 0},
                      {"name": "W2", "warehouse_type": None, "disabled": 0, "is_group": 0}],
        "Material Request": [{"name": "MR-1", "transaction_date": d(-19), "schedule_date": d(5),
                              "status": "Ordered", "material_request_type": "Purchase",
                              "docstatus": 1}],
        "Material Request Item": [{"parent": "MR-1", "name": "M1", "item_code": "A", "warehouse": "W1",
                                   "stock_qty": 40, "ordered_qty": 40, "schedule_date": d(5),
                                   "sales_order": "SO-1", "sales_order_item": "L1", "docstatus": 1}],
        "Purchase Order": [po("PO-1", "Acme Medical", -18, 7), po("PO-2", "Beta Supplies", -8, -1),
                           po("PO-3", "Gamma Ltd", -400, -390), po("PO-4", "Delta Ltd", -60, 30)],
        "Purchase Order Item": [pol("PO-1", "P1", "A", 40, 10, 7, mr="MR-1", mri="M1"),
                                pol("PO-2", "P2", "C", 50, 0, -1),
                                pol("PO-3", "P3", "B", 5, 0, -390),
                                pol("PO-4", "P4", "C", 100, 0, 30, so_="SO-OLD", soi="LX")],
        "Purchase Receipt Item": [{"parent": "PR-1", "name": "R1", "purchase_order": "PO-1",
                                   "purchase_order_item": "P1", "stock_qty": 10, "docstatus": 1}],
        "Purchase Receipt": [{"name": "PR-1", "posting_date": d(-4), "docstatus": 1}],
        "Purchase Invoice Item": [{"parent": "PI-1", "name": "I1", "purchase_order": "PO-1",
                                   "po_detail": "P1", "stock_qty": 10, "docstatus": 1}],
        "Purchase Invoice": [{"name": "PI-1", "posting_date": d(-3), "update_stock": 0,
                              "docstatus": 1}],
    }


class CoverERPNext(FakeERPNext):
    """The fake ERPNext, answering the coverage's doctypes from cover_rows() -- filtered
    and paged as ERPNext would -- and everything else as before."""

    def __init__(self, rows):
        super().__init__()
        self.cover = rows
        self.down = False

    def answer(self, m, p):
        import requests
        if self.down:
            raise requests.ConnectionError("no route to host")
        if m == "frappe.client.get_list" and p.get("doctype") in self.cover:
            filters = p.get("filters") or {}
            filters = json.loads(filters) if isinstance(filters, str) else filters
            rows = [r for r in self.cover[p["doctype"]] if _hr_match(r, filters)]
            fields = p.get("fields") or ["name"]
            fields = json.loads(fields) if isinstance(fields, str) else fields
            start = int(p.get("limit_start") or 0)
            n = int(p.get("limit_page_length") or 20)
            cols = [re.split(r"\s+as\s+", str(f))[-1].strip() for f in fields]
            return _R(200, {"message": [{c: r.get(c) for c in cols} for r in rows[start:start + n]]})
        if m == "frappe.client.get_count" and p.get("doctype") in self.cover:
            return _R(200, {"message": len(self.cover[p["doctype"]])})
        return super().answer(m, p)


class OrderCover(TransactionTestCase):
    databases = {"default", "aux"}
    CODE = "test_medical_ltd"

    def setUp(self):
        from django.conf import settings
        from django.core.cache import cache
        from cryptography.fernet import Fernet
        from command_center import install
        from insights.compat import run_as
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        Group.objects.get_or_create(name="Insights Dashboard Manager")
        cache.clear()
        self.fake = CoverERPNext(cover_rows())
        up = [mock.patch("requests.get", self.fake("GET")),
              mock.patch("requests.post", self.fake("POST")),
              mock.patch("time.sleep", lambda s: None)]
        for p in up:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in up])
        self.addCleanup(cache.clear)
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        from insights.core import models as M
        for item, wh, q in (("A", "W1", 30), ("E", "W2", 3), ("E", "Stock In Transit", 9)):
            key = f"{item}-{wh}"
            M.CommandCenterFactStockBalance.objects.create(
                name=key, fact_key=key, business_code=self.CODE, item_code=item, warehouse=wh,
                actual_qty=q, src_name=key)
        U = get_user_model()
        m = U.objects.create_user("boss@test.com", "boss@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        self.c = Client()
        self.assertTrue(self.c.login(username="boss@test.com", password="a-long-test-pass-9"))

    def post(self, fn, client=None, **args):
        return (client or self.c).post(f"/api/method/{fn}",
                                       json.dumps({"business_code": self.CODE, **args}),
                                       content_type="application/json")

    def ok(self, fn, **args):
        r = self.post(fn, **args)
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:400]!r}")
        return r.json()["message"]

    def lines(self):
        from command_center import coverage
        from django.core.cache import cache
        from insights.compat import run_as
        cache.clear()
        with run_as("boss@test.com"):
            got = coverage.compute(self.CODE)
        return got, {l["id"]: l for l in got["lines"]}

    def test_linked_chain_mr_po_receipt_invoice(self):
        got, by = self.lines()
        l1 = by["L1"]
        self.assertEqual((l1["state"], l1["basis"]), ("on_order", "linked"))
        self.assertEqual((l1["received"], l1["from_stock"], l1["on_order"], l1["missing"]),
                         (10, 20, 30, 0))
        c = l1["covers"][0]
        self.assertEqual((c["po"], c["request"], c["kind"], c["received"], c["on_order"]),
                         ("PO-1", "MR-1", "linked", 10, 30))
        self.assertEqual([x["name"] for x in c["receipts"]], ["PR-1"])
        self.assertEqual([x["name"] for x in c["invoices"]], ["PI-1"])
        self.assertEqual(c["po_href"], "https://erp.test/app/purchase-order/PO-1")
        self.assertEqual(c["receipts"][0]["href"], "https://erp.test/app/purchase-receipt/PR-1")
        self.assertEqual(c["invoices"][0]["href"], "https://erp.test/app/purchase-invoice/PI-1")
        self.assertEqual(l1["order_href"], "https://erp.test/app/sales-order/SO-1")
        self.assertFalse(c["late"])
        self.assertIn("10 received against PO-1 from Acme Medical on PR-1", l1["narrative"])
        self.assertIn("20 can go from stock in W1", l1["narrative"])
        self.assertIn("30 on order from Acme Medical on PO-1", l1["narrative"])

    def test_likely_cover_is_counted_once(self):
        _, by = self.lines()
        l3, l4 = by["L3"], by["L4"]
        self.assertEqual((l3["state"], l3["basis"], l3["on_order"], l3["missing"]),
                         ("on_order", "likely", 30, 0))
        self.assertEqual((l4["state"], l4["on_order"], l4["missing"]), ("partly", 20, 20))
        self.assertEqual({c["po"] for c in l3["covers"] + l4["covers"]}, {"PO-2"},
                         "the purchase order for another sales order is never likely")
        self.assertEqual(sum(c["on_order"] for c in l3["covers"] + l4["covers"]), 50)
        self.assertIn("raised 2 days after the order, 50 Pcs on order", l3["covers"][0]["reason"])
        self.assertIn("30 of them counted for earlier orders", l4["covers"][0]["reason"])
        self.assertTrue(l3["supplier_late"], "PO-2 is past its date and not received")
        self.assertIn("Likely, not linked", l3["narrative"])

    def test_states_late_flags_and_totals(self):
        got, by = self.lines()
        self.assertEqual({k: l["state"] for k, l in by.items()},
                         {"L1": "on_order", "L2": "not_ordered", "L3": "on_order",
                          "L4": "partly", "L5": "in_stock", "L6": "non_stock"})
        self.assertTrue(by["L2"]["late_to_customer"] and by["L1"]["late_to_customer"])
        self.assertEqual(by["L2"]["days_late"], 5)
        self.assertFalse(by["L3"]["late_to_customer"])
        self.assertEqual(by["L2"]["covers"], [], "PO-3 for B was raised far outside the window")
        self.assertEqual(by["L5"]["elsewhere"], [{"warehouse": "W2", "qty": 3.0}],
                         "stock in transit is not stock to sell from")
        s = got["summary"]
        self.assertEqual(s["lines"], 6)
        self.assertAlmostEqual(sum(p["value"] for p in s["parts"]), s["value"], places=2)
        states = {x["key"]: x for x in s["states"]}
        self.assertEqual(states["not_ordered"]["value"], 500)
        self.assertEqual(s["needs_action"], {"count": 2, "value": 1300.0})
        self.assertEqual(s["linked_lines"], 1)
        self.assertEqual(s["likely_lines"], 2)

    def test_window_is_the_rule_setting(self):
        from command_center.recommend import engine
        conf = engine.settings(self.CODE)
        conf["rules"]["promised_not_ordered"]["params"]["after"] = 1
        engine.save_settings(self.CODE, conf)
        _, by = self.lines()
        self.assertEqual(by["L3"]["state"], "not_ordered", "PO-2 came 2 days after SO-2")
        self.assertEqual((by["L4"]["state"], by["L4"]["on_order"]), ("on_order", 40))

    def test_screens_figure_and_more_rows(self):
        for view in ("sales", "inv", "proc"):
            got = self.ok("command_center.api.panels.get", view=view)
            p = got["panels"]["Sales Orders To Deliver — Stock and Purchase Orders"]
            self.assertEqual(p["kind"], "cover", view)
            self.assertEqual(p["summary"]["lines"], 6)
            self.assertEqual(len(p["rows"]), 6)
            self.assertEqual(p["rows"][0]["state"], "not_ordered", "most in need first")
            self.assertNotIn("guide", p, "one line is linked: nothing to teach")
            self.assertIn("is not ordered", p["note"])
        self.assertEqual(got["panels"]["Sales Orders To Deliver — Stock and Purchase Orders"]["default"], "needs")
        fig = self.ok("command_center.api.kpi.get", keys=["order_book", "order_book_late"])
        self.assertEqual(fig["order_book"]["explained_by"], "order_cover")
        self.assertEqual(fig["order_book_late"]["explained_by"], "order_cover_late")
        split = self.ok("command_center.api.coverage.summary")
        self.assertEqual(split["kind"], "cover")
        parts = {x["key"]: x["value"] for x in split["summary"]["parts"]}
        self.assertEqual(parts["missing"], 900)        # 5 of B at 100, 20 of C at 20
        self.assertEqual(parts["non_stock"], 300)
        late = self.ok("command_center.api.coverage.summary", late_only=1)
        self.assertEqual(late["summary"]["lines"], 2)   # SO-1's two lines
        more = self.ok("command_center.api.coverage.lines", state="needs", start=0, limit=1)
        self.assertEqual((more["total"], [r["id"] for r in more["rows"]]), (2, ["L2"]))
        more = self.ok("command_center.api.coverage.lines", state="needs", start=1, limit=1)
        self.assertEqual([r["id"] for r in more["rows"]], ["L4"])
        self.assertEqual(self.post("command_center.api.coverage.lines", state="bogus").status_code, 417)

    def test_guide_where_nothing_links(self):
        rows = cover_rows()
        rows["Material Request Item"][0].update(sales_order=None, sales_order_item=None)
        self.fake.cover = rows
        from django.core.cache import cache
        cache.clear()
        p = self.ok("command_center.api.panels.get", view="sales")["panels"]["Sales Orders To Deliver — Stock and Purchase Orders"]
        self.assertIn("guide", p)
        self.assertIn("Create, then Purchase Order", " ".join(p["guide"]["steps"]))
        self.assertTrue(p["guide"]["href"].startswith("https://erp.test/app/sales-order"))
        self.assertEqual(p["summary"]["linked_lines"], 0)
        self.assertIn("inferred from the items and dates", p["note"])

    def test_unreachable(self):
        from django.core.cache import cache
        from command_center.ask import tools
        from insights.compat import run_as
        cache.clear()
        self.fake.down = True
        got = self.ok("command_center.api.panels.get", view="inv")
        self.assertEqual(got["panels"]["Sales Orders To Deliver — Stock and Purchase Orders"], {"kind": "unreachable"})
        self.assertTrue(got.get("unreachable"))
        self.assertEqual(self.ok("command_center.api.coverage.summary"), {"kind": "unreachable"})
        self.assertEqual(self.ok("command_center.api.coverage.lines"), {"kind": "unreachable"})
        with run_as("boss@test.com"), self.assertRaises(tools.ToolError):
            tools.run("order_cover", {}, self.CODE)

    def test_managers_only(self):
        U = get_user_model()
        U.objects.create_user("clerk@test.com", "clerk@test.com", "a-long-test-pass-8")
        c2 = Client()
        self.assertTrue(c2.login(username="clerk@test.com", password="a-long-test-pass-8"))
        for fn in ("summary", "lines"):
            r = self.post(f"command_center.api.coverage.{fn}", client=c2)
            self.assertNotEqual(r.status_code, 200, fn)
            self.assertNotIn("SO-1", r.content.decode(), fn)

    def test_analyst_tool(self):
        from command_center.ask import tools
        from insights.compat import run_as
        with run_as("boss@test.com"):
            one = tools.run("order_cover", {"order": "so-1"}, self.CODE)
            self.assertEqual(sorted(r["item_name"] for r in one["rows"]), ["Item A", "Item B"])
            self.assertEqual(one["lines"], 2)
            chain = [r for r in one["rows"] if r["item_name"] == "Item A"][0]["covers"][0]
            self.assertEqual((chain["purchase_order"], chain["goods_receipts"],
                              chain["supplier_invoices"]), ("PO-1", ["PR-1"], ["PI-1"]))
            needs = tools.run("order_cover", {"state": "needs"}, self.CODE)
            self.assertEqual({r["order"] for r in needs["rows"]}, {"SO-1", "SO-3"})
            with self.assertRaises(tools.ToolError):
                tools.run("order_cover", {"state": "lost"}, self.CODE)
        self.assertIn("order_cover", [d["name"] for d in tools.declarations()])
        from command_center.ask.agent import SYSTEM
        self.assertIn("order_cover", SYSTEM)


class FigureUnderstanding(TransactionTestCase):
    """Every figure's drawer explains, not just lists (command_center/insight): the
    receivables and payables bridge reconciles to the cent on crafted data (and shows its
    unexplained remainder), the largest contributors and oldest unmatched payments are
    named, the expected-position checks flag what is wrong, every registered figure
    renders a section, an empty business gets a guide, Explain This rejects a number it
    was not given and is metered, and only managers may read any of it."""

    databases = {"default", "aux"}
    MOD = "command_center.api.insight"
    setUp_settings = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call

    def setUp(self):
        self.setUp_settings()
        from command_center import install
        from command_center.recommend import engine
        from insights.compat import run_as
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        d = lambda n: str(TODAY - dt.timedelta(days=n))  # noqa: E731

        def payments(f):
            rows = {"Customer": [("PE-1", "Alpha Clinic", 200, 30000), ("PE-2", "Alpha Clinic", 10, 15000),
                                 ("PE-3", "Alpha Clinic", 60, 5000), ("PE-4", "Beta Hospital", 5, 8000),
                                 ("PE-5", "Delta", 400, 2000)],
                    "Supplier": [("PE-9", "Sup One", 100, 8000), ("PE-10", "Sup Two", 3, 1000)]}
            return [{"name": n, "party": p, "posting_date": d(age), "unallocated_amount": amt,
                     "source_exchange_rate": 1, "target_exchange_rate": 1}
                    for n, p, age, amt in rows.get(f.get("party_type"), [])]
        self.live = {"Payment Entry": payments, "Stock Ledger Entry": [],
                     "Account": [{"name": "Bank - T"}]}
        self.reader = _RecReader(self.live)
        real = engine._context

        def ctx(code):
            c = real(code)
            c._reader = self.reader
            return c
        p = mock.patch.object(engine, "_context", ctx)
        p.start()
        self.patches.append(p)
        self._crafted()

    def _fact(self, model, **kw):
        import uuid
        key = uuid.uuid4().hex
        kw.setdefault("src_docstatus", 1)
        if hasattr(model, "as_of_date"):
            kw.setdefault("as_of_date", TODAY)
        return model.objects.create(name=key, fact_key=key, business_code=REC_CODE, **kw)

    def _crafted(self):
        from insights.core import models as M
        PB, SI = M.CommandCenterFactPartyBalance, M.CommandCenterFactSalesInvoice
        d = lambda n: TODAY - dt.timedelta(days=n)  # noqa: E731
        # Each row keeps the ledger identity of ingest/ledger.py:
        # open - unmatched - credit notes - journals - other - not updated + debits
        #      - unexplained = ledger balance.
        self._fact(PB, party_type="Customer", party="Alpha Clinic", open_invoices=160000,
                   open_invoice_count=4, unmatched_payments=50000, unmatched_payment_count=3,
                   unlinked_credit_notes=5000, unlinked_journals=2000, unlinked_debits=1000,
                   ledger_balance=104000, owed=104000, d90_plus=80000, not_due=24000,
                   oldest_due_after_matching=d(200))
        self._fact(PB, party_type="Customer", party="Beta Hospital", unmatched_payments=8000,
                   unmatched_payment_count=1, ledger_balance=-8000, in_credit=8000)
        self._fact(PB, party_type="Customer", party="Gamma Labs", open_invoices=30000,
                   open_invoice_count=2, ledger_balance=30000, owed=30000, d0_30=30000)
        self._fact(PB, party_type="Customer", party="Delta", open_invoices=12000,
                   open_invoice_count=1, unmatched_payments=2000, unmatched_payment_count=1,
                   unexplained=500, ledger_balance=9500, owed=9500, d31_60=9500)
        self._fact(PB, party_type="Supplier", party="Sup One", open_invoices=208000,
                   open_invoice_count=3, unmatched_payments=8000, unmatched_payment_count=1,
                   ledger_balance=200000, owed=200000, d90_plus=50000, not_due=150000)
        self._fact(PB, party_type="Supplier", party="Sup Two", unmatched_payments=1000,
                   unmatched_payment_count=1, ledger_balance=-1000, in_credit=1000)
        for name, cust, amt, bucket, age in (("SI-A1", "Alpha Clinic", 160000, "90+", 200),
                                             ("SI-G1", "Gamma Labs", 30000, "0-30", 20),
                                             ("SI-D1", "Delta", 12000, "31-60", 45)):
            self._fact(SI, src_name=name, customer=cust, posting_date=d(age), due_date=d(age),
                       base_grand_total=amt, outstanding_amount=amt, ageing_bucket=bucket)
        PI = M.CommandCenterFactPurchaseInvoice
        self._fact(PI, src_name="PINV-1", supplier="Sup One", posting_date=d(120),
                   due_date=d(100), base_grand_total=208000, outstanding_amount=208000,
                   ageing_bucket="90+")

    def _understand(self, key, client=None, code=REC_CODE):
        r = self._call(client or self.manager, "understand", key=key, business_code=code)
        self.assertEqual(r.status_code, 200, f"{key}: {r.content[:600]!r}")
        return r.json()["message"]

    @staticmethod
    def _step(s, sid):
        return next(x for x in s["diagnosis"]["bridge"]["steps"] if x["id"] == sid)

    # ------------------------------------------------------------------ the bridge
    def test_receivables_bridge_reconciles_to_the_cent(self):
        s = self._understand("ar_open_invoices")
        self.assertEqual(s["depth"], "deep")
        b = s["diagnosis"]["bridge"]
        self.assertTrue(b["reconciles"], b)
        self.assertEqual(b["residual"], 0.0)
        step = lambda i: self._step(s, i)["value"]  # noqa: E731
        self.assertEqual(step("open"), 202000.0)
        self.assertEqual(step("open"), s["figure"]["value"], "the bridge starts at the figure")
        self.assertEqual(step("unmatched"), -60000.0)
        self.assertEqual(self._step(s, "unmatched")["count"], 5)
        self.assertEqual(step("credit_notes"), -5000.0)
        self.assertEqual(step("journals"), -2000.0)
        self.assertEqual(step("debits"), 1000.0)
        self.assertEqual(step("unexplained"), -500.0, "the remainder is said, never forced")
        self.assertEqual(step("net"), 135500.0)
        self.assertEqual(step("in_credit"), 8000.0)
        self.assertEqual(step("owed"), 143500.0)
        moves = [x["value"] for x in b["steps"] if x["kind"] != "total"]
        self.assertAlmostEqual(step("open") + sum(moves[:7]), step("net"), places=2)
        # the owed figure the bridge ends on is the card's own
        owed = self._understand("ar_total")
        self.assertEqual(self._step(owed, "owed")["value"], owed["figure"]["value"])
        self.assertEqual(b["gap"], 58500.0)

    def test_payables_bridge_reconciles(self):
        s = self._understand("ap_open_invoices")
        b = s["diagnosis"]["bridge"]
        self.assertTrue(b["reconciles"])
        self.assertEqual([self._step(s, i)["value"] for i in ("open", "unmatched", "net", "in_credit", "owed")],
                         [208000.0, -9000.0, 199000.0, 1000.0, 200000.0])
        self.assertEqual(self._step(s, "unexplained")["value"], 0.0)
        self.assertIn("Purchase Invoice", s["prevention"][0]["text"])

    def test_top_contributors_and_oldest_unmatched(self):
        s = self._understand("ar_open_invoices")
        c = s["diagnosis"]["contributors"]
        self.assertEqual([(r["party"], r["value"]) for r in c["rows"]],
                         [("Alpha Clinic", 56000.0), ("Delta", 2500.0)])
        self.assertEqual(c["total"], 58500.0)
        self.assertEqual(c["rows"][0]["share"], 95.7)
        self.assertEqual(c["rows"][0]["open"]["filters"]["customer"], "Alpha Clinic")
        self.assertTrue(c["rows"][0]["links"][0]["href"].startswith("https://erp.test/app/payment-reconciliation"))
        u = s["diagnosis"]["unmatched"]
        self.assertEqual((u["count"], u["total"]), (5, 60000.0))
        self.assertEqual((u["recent"]["count"], u["recent"]["total"]), (2, 23000.0))
        self.assertEqual((u["old"]["count"], u["old"]["total"]), (3, 37000.0))
        self.assertEqual([i["name"] for i in u["oldest"][:2]], ["PE-5", "PE-1"])
        self.assertTrue(u["oldest"][0]["href"].endswith("/app/payment-entry/PE-5"))
        said = " ".join(s["diagnosis"]["sentences"])
        self.assertIn("GHS 58,500.00", said)
        self.assertIn("Alpha Clinic (GHS 56,000.00)", said)
        self.assertIn("GHS 37,000.00 is over 30 days old", said)
        # The ageing focus names the parties over 90 days instead.
        aged = self._understand("ar_over_90")
        self.assertEqual(aged["diagnosis"]["focus"], "ageing")
        self.assertEqual(aged["diagnosis"]["contributors"]["rows"][0]["party"], "Alpha Clinic")
        self.assertEqual(aged["diagnosis"]["ageing"]["invoices_over_90"], 160000.0)

    def test_expected_position_flags(self):
        s = self._understand("ar_total")
        checks = {c["label"]: c for c in s["expected"]["checks"]}
        gap = checks["Open invoices should equal what the ledger says is owed"]
        self.assertEqual(gap["state"], "bad")
        self.assertIn("GHS 58,500.00", gap["text"])
        self.assertEqual(checks["Every payment should be matched to its invoice within the month"]["state"], "bad")
        over = checks["Most of what is owed should be inside its terms, little over 90 days"]
        self.assertEqual(over["state"], "bad")
        self.assertIn("55.7%", over["text"])
        self.assertEqual(checks["Every difference should be explained by the records"]["state"], "warn")
        self.assertEqual(checks["Customers in credit should be few, and settled"]["state"], "info")
        # A clean book flags nothing.
        from insights.core import models as M
        M.CommandCenterFactPartyBalance.objects.filter(business_code=REC_CODE).delete()
        self._fact(M.CommandCenterFactPartyBalance, party_type="Customer", party="Gamma Labs",
                   open_invoices=30000, open_invoice_count=1, ledger_balance=30000, owed=30000,
                   d0_30=30000)
        self.live["Payment Entry"] = []
        from django.core.cache import cache
        cache.clear()
        clean = self._understand("ar_total")
        states = {c["label"]: c["state"] for c in clean["expected"]["checks"]}
        self.assertEqual(states["Open invoices should equal what the ledger says is owed"], "ok")
        self.assertEqual(states["Every difference should be explained by the records"], "ok")
        self.assertNotIn("Every payment should be matched to its invoice within the month", states)

    def test_resolution_prevention_related(self):
        from command_center.guides import RECONCILE_STEPS
        s = self._understand("ar_open_invoices")
        res = s["resolution"]
        self.assertEqual(res["owner"], "Accounts")
        for step in RECONCILE_STEPS:
            self.assertIn(step, res["steps"], "the one reconciliation guide, reused")
        self.assertTrue(res["guide"]["href"].endswith("/app/payment-reconciliation"))
        texts = " ".join(p["text"] for p in s["prevention"])
        self.assertIn("Create, then Payment", texts)
        self.assertTrue(all(p["href"].startswith("https://erp.test/app/") for p in s["prevention"]))
        rel = {r["key"] for r in s["related"]}
        self.assertTrue({"ar_total", "ar_unmatched", "ar_in_credit"} <= rel, rel)
        self.assertTrue(all("drill" in r for r in s["related"]), "a related figure opens its drawer")

    def test_drawer_status_and_headline(self):
        """The drawer's hero: a status chip from the checks (the worst of them) and one
        sentence read off the bridge -- every figure in it the bridge's own."""
        s = self._understand("ar_open_invoices")
        self.assertEqual(s["status"], {"state": "attention", "label": "Needs Attention"})
        self.assertEqual(
            s["headline"],
            "The open invoices say GHS 202,000, but the Customer Ledger says GHS 143,500 is owed; "
            "GHS 60,000 of the gap is money received, not matched to an invoice. "
            "Reconciling the 2 customers concerned clears all of it.")
        aged = self._understand("ar_over_90")
        self.assertTrue(aged["headline"].startswith(
            "GHS 80,000 of the GHS 143,500 Customer Ledger Balance is over 90 days late (55.7%)"),
            aged["headline"])
        self.assertIn("Collecting from Alpha Clinic clears all of it.", aged["headline"])
        # A clean book reads On Target and says the two agree.
        from insights.core import models as M
        M.CommandCenterFactPartyBalance.objects.filter(business_code=REC_CODE).delete()
        self._fact(M.CommandCenterFactPartyBalance, party_type="Customer", party="Gamma Labs",
                   open_invoices=30000, open_invoice_count=1, ledger_balance=30000, owed=30000,
                   d0_30=30000)
        self.live["Payment Entry"] = []
        from django.core.cache import cache
        cache.clear()
        clean = self._understand("ar_total")
        self.assertEqual(clean["status"]["label"], "On Target")
        self.assertEqual(clean["headline"],
                         "The open invoices and the Customer Ledger agree: GHS 30,000 is owed.")
        # Nothing checked is no chip, never On Target by default.
        from command_center.insight.build import status
        self.assertIsNone(status([]))
        self.assertIsNone(status([{"state": "info"}]))
        self.assertEqual(status([{"state": "ok"}, {"state": "warn"}])["label"], "Watch")

    def test_records_say_their_measure_and_when_read(self):
        """Every drawer's records carry the measure they total and when they were read,
        so a drawer opened from a panel row says its as-of like a figure does."""
        from insights.core import models as M
        M.CommandCenterIngestState.objects.create(
            name="st-si", fact="fact_sales_invoice", business_code=REC_CODE,
            as_of_date=TODAY, last_run=dt.datetime(2026, 11, 16, 14, 32), status="OK")
        self.MOD = "command_center.api.facts"
        try:
            r = self._call(self.manager, "records", fact="fact_sales_invoice",
                           business_code=REC_CODE)
        finally:
            self.MOD = FigureUnderstanding.MOD
        self.assertEqual(r.status_code, 200, r.content[:400])
        summary = r.json()["message"]["summary"]
        self.assertEqual(summary["measure"], "outstanding_amount")
        self.assertEqual(summary["total"], 202000)
        self.assertEqual(summary["as_of"]["date"], str(TODAY))
        self.assertTrue(summary["as_of"]["last_read"].startswith("2026-11-16 14:32"),
                        summary["as_of"])

    def test_auto_reconcile_is_read_from_the_site(self):
        from command_center.insight.build import auto_reconcile

        class Conn:
            def __init__(self, fields, on=None):
                self.fields, self.on = fields, on

            def fieldnames(self, doctype):
                return self.fields

            def get_value(self, doctype, filters, field):
                return {field: self.on}

        class Ctx:
            code = REC_CODE

            def __init__(self, conn):
                self.conn = conn

            def reader(self):
                return self
        v14 = auto_reconcile(Ctx(Conn({"unlink_payment_on_cancellation_of_invoice"})))
        self.assertIn("no automatic reconciliation", v14["text"])
        self.assertEqual(auto_reconcile(Ctx(Conn({"auto_reconcile_payments"}, 0)))["state"], "warn")
        self.assertEqual(auto_reconcile(Ctx(Conn({"auto_reconcile_payments"}, 1)))["state"], "ok")

    # ------------------------------------------------------------------ every figure
    def test_every_registered_figure_renders_a_section(self):
        from command_center.insight.build import as_text, sheet, understand
        from command_center.insight.specs import SPECS
        from command_center.kpi.live import LIVE
        from command_center.kpi.registry import REGISTRY, load_all
        from insights.compat import run_as
        load_all()
        with run_as("manager@test.com"):
            for key in sorted(REGISTRY) + sorted(LIVE):
                s = understand(key, REC_CODE)
                self.assertTrue(s["what"]["text"] and s["what"]["how"], key)
                self.assertTrue(s["expected"]["text"], key)
                json.dumps(s, default=str)
                self.assertIn(s["label"], as_text(s))
                self.assertEqual(sheet(s)[0], "Understanding")
                if key in SPECS and not SPECS[key].light and not s["guide"]:
                    self.assertTrue(s["resolution"]["steps"], f"{key}: a deep spec says what to do")
                elif not s["guide"]:
                    self.assertTrue(s["resolution"].get("improve") or SPECS.get(key), key)

    def test_specs_name_real_figures_and_rules(self):
        from command_center.insight.specs import SPECS
        from command_center.kpi.live import LIVE
        from command_center.kpi.registry import REGISTRY, load_all
        from command_center.recommend.rules import RULES
        load_all()
        rules = {r.rule_id for r in RULES}
        for key, spec in SPECS.items():
            self.assertTrue(key in REGISTRY or key in LIVE, f"spec for unknown figure {key}")
            for r in spec.related:
                self.assertTrue(r in REGISTRY or r in LIVE, f"{key}: related {r} unknown")
            for r in spec.recs:
                self.assertIn(r, rules, f"{key}: recommendation rule {r} unknown")
        for key in ("ar_total", "ar_open_invoices", "ar_unmatched", "ar_over_90", "ap_total",
                    "ap_open_invoices", "ap_unmatched", "revenue_invoiced", "revenue_uncosted",
                    "margin_pct", "stock_value", "bank_cleared_pct", "order_book"):
            self.assertIn(key, SPECS, f"{key} needs a deep spec")
        self.assertTrue(SPECS["order_book"].light, "the order book's explanation is the cover view's")

    def test_a_flow_has_its_own_history(self):
        from insights.core import models as M
        SL = M.CommandCenterFactSalesInvoiceLine
        end = TODAY.replace(day=1) - dt.timedelta(days=1)
        for i in range(14):
            m = (end.replace(day=10) - dt.timedelta(days=30 * i))
            self._fact(SL, src_name=f"SI-L{i}", customer="C1" if i % 2 else "C2",
                       posting_date=m, base_net_amount=1000 + 100 * i, has_cost=1,
                       base_margin_amount=200, item_group="G", item_code="I")
        self._fact(SL, src_name="SI-NOW", customer="C1", posting_date=TODAY,
                   base_net_amount=50, has_cost=1, base_margin_amount=10, item_group="G",
                   item_code="I")
        s = self._understand("revenue_invoiced")
        t = s["trend"]
        self.assertEqual(t["mode"], "flow")
        self.assertEqual(len(t["points"]), 12)
        self.assertEqual(t["typical"]["low"], 1000.0)
        self.assertTrue(any(c["label"] == "Inside its own usual range" for c in s["expected"]["checks"]))
        self.assertTrue(s["diagnosis"]["chips"])
        # A balance has none in the facts: the platform keeps one, and says so.
        bal = self._understand("ar_total")
        self.assertEqual(bal["trend"]["mode"], "snapshot")
        self.assertIn("recorded every day", bal["trend"]["text"])
        from command_center.insight.build import history
        self.assertEqual(history(REC_CODE, "ar_total")[-1][1], 143500.0)

    def test_missing_data_gives_the_guide(self):
        from insights.core.models import ConnectedBusiness
        ConnectedBusiness.objects.create(name="Empty Ltd", business_name="Empty Ltd",
                                         business_code="empty_ltd", status="Active", is_local=0,
                                         currency="GHS", site_url="https://empty.test")
        s = self._understand("ar_total", code="empty_ltd")
        self.assertTrue(s["guide"], "nothing behind it is a guide, not a blank")
        self.assertIn("Sales Invoice", " ".join(s["guide"]["steps"]))
        self.assertTrue(s["guide"]["href"].startswith("https://empty.test/app/"))
        self.assertIsNone(s["diagnosis"])
        generic = self._understand("tasks_open", code="empty_ltd")
        self.assertTrue(generic["guide"]["text"])

    # ------------------------------------------------------------------ Explain This
    def test_explain_this_is_grounded_and_metered(self):
        import frappe
        from insights.core.models import UsageEvent
        frappe.conf["command_center_anthropic_key"] = "test-key-not-real"
        fake = _FakeAnthropic([_Reply(text="Customers owe GHS 999,999.00.\n- Chase it.",
                                      usage=(900, 80, 0, 0)),
                               _Reply(text="The invoices overstate the debt by GHS 58,500.00.\n"
                                           "- Alpha Clinic accounts for GHS 56,000.00.\n"
                                           "- Accounts should reconcile it first.",
                                      usage=(900, 90, 0, 0))])
        with mock.patch("command_center.ask.claude._client", lambda: fake), \
                mock.patch("command_center.ask.llm.provider", lambda: "claude"):
            r = self._call(self.manager, "explain", key="ar_open_invoices", business_code=REC_CODE)
            self.assertEqual(r.status_code, 200, r.content[:400])
            bad = r.json()["message"]
            self.assertIn("999999", bad["error"])
            self.assertNotIn("text", bad)
            sent = fake.sent[0]
            given = sent["messages"][0]["content"]
            self.assertIn("GHS 58,500.00", given, "the drawer's own numbers, in words")
            self.assertIn("Use only the numbers given below", str(sent["system"]))
            self.assertNotIn("tools", sent, "no tools: the drawer's numbers only")
            good = self._call(self.manager, "explain", key="ar_open_invoices",
                              business_code=REC_CODE).json()["message"]
            self.assertIn("GHS 56,000.00", good["text"])
            again = self._call(self.manager, "explain", key="ar_open_invoices",
                               business_code=REC_CODE).json()["message"]
            self.assertTrue(again["kept"], "opened again, it costs nothing")
            self.assertEqual(len(fake.sent), 2)
        ev = list(UsageEvent.objects.filter(meter="ai_questions").order_by("id"))
        self.assertEqual([(e.quantity, e.outcome, e.input_tokens) for e in ev],
                         [(0, "failed", 900), (1, "ok", 900)])
        self.assertEqual(ev[0].ref, "ar_open_invoices")
        # The plan's gate: no allowance, no call.
        with mock.patch("insights.core.plans.gate", lambda meter, code=None, user=None:
                        "This month's AI allowance is used up — your administrator can extend it."), \
                mock.patch("command_center.ask.llm.provider", lambda: "claude"):
            from django.core.cache import cache
            cache.clear()
            got = self._call(self.manager, "explain", key="ar_total",
                             business_code=REC_CODE).json()["message"]
        self.assertIn("allowance is used up", got["error"])
        self.assertEqual(len(fake.sent), 2)

    # ------------------------------------------------------------------ access and export
    def test_managers_only(self):
        U = get_user_model()
        U.objects.create_user("staff@test.com", "staff@test.com", "a-long-test-pass-8")
        staff = Client()
        self.assertTrue(staff.login(username="staff@test.com", password="a-long-test-pass-8"))
        for fn in ("understand", "explain", "xlsx"):
            self.assertEqual(self._call(Client(), fn, key="ar_total", business_code=REC_CODE).status_code, 401, fn)
            self.assertEqual(self._call(staff, fn, key="ar_total", business_code=REC_CODE).status_code, 403, fn)
        self.assertEqual(self._call(self.manager, "understand", key="no_such_figure",
                                    business_code=REC_CODE).status_code, 417)

    def test_export_carries_the_section(self):
        import io
        from openpyxl import load_workbook
        r = self.manager.post("/api/method/command_center.api.export.records_xlsx",
                              json.dumps({"fact": "fact_sales_invoice", "kpi": "ar_open_invoices",
                                          "filters": {"outstanding_amount": [">", 0], "src_docstatus": 1},
                                          "business_code": REC_CODE, "title": "On open invoices"}),
                              content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        wb = load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames[0], "Understanding")
        rows = [[c.value for c in row] for row in wb["Understanding"].iter_rows()]
        self.assertIn(["Reconciliation", "Not explained by the records", -500, 1, "unexplained"], rows)
        r = self.manager.post(f"/api/method/{self.MOD}.xlsx",
                              json.dumps({"key": "bank_cleared_pct", "business_code": REC_CODE}),
                              content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertEqual(load_workbook(io.BytesIO(r.content)).sheetnames, ["Understanding"])


def _months(n, start=dt.date(2023, 1, 1)):
    out, d = [], start
    for _ in range(n):
        out.append(d)
        d = dt.date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


class AdaptiveRecommendations(TransactionTestCase):
    """The adaptive layer over the rules (recommend/baselines, metrics, adaptive, learning,
    review): a business's own normal range, seasonal and not; anomaly flags on crafted
    series; adaptive thresholds against the fixed floor and cap; what managers' decisions
    teach (weights and their decay); outcomes of advice marked done; the daily AI review's
    validation, storage, metering and gates; the ranking; and who may see and change it."""

    databases = {"default", "aux"}
    setUp_settings = SettingsPage.setUp
    setUp = Recommendations.setUp
    tearDown = SettingsPage.tearDown
    _fact = Recommendations._fact
    _rich = Recommendations._rich
    _live = Recommendations._live
    _compute = Recommendations._compute
    _ok_settings = Recommendations._ok_settings
    _call = SettingsPage._call
    MOD = "command_center.api.recommend"

    # ------------------------------------------------------------------ helpers
    def _points(self, metric, grain, series):
        from command_center.recommend import metrics
        import uuid
        from insights.core.models import CommandCenterMetricPoint as MP
        for d, v in series:
            MP.objects.create(name=uuid.uuid4().hex, business_code=REC_CODE, metric=metric,
                              grain=grain, period=d, value=v, source="test")
        self.assertIn(metric, metrics.BY_KEY)

    # ------------------------------------------------------------------ baselines
    def test_baselines_rolling_learning_and_anomaly(self):
        from command_center.recommend import baselines, metrics
        days = [TODAY - dt.timedelta(days=40 - i) for i in range(41)]
        flat = [(d, 100 + (i % 5)) for i, d in enumerate(days[:-1])]
        b = baselines.baseline(flat + [(days[-1], 102)], "day", "up_bad")
        self.assertEqual((b["status"], b["method"], b["anomaly"]), ("ready", "rolling", False))
        self.assertLessEqual(b["low"], 102)
        self.assertGreaterEqual(b["high"], 102)
        spike = baselines.baseline(flat + [(days[-1], 300)], "day", "up_bad")
        self.assertTrue(spike["anomaly"])
        self.assertEqual(spike["ratio"], 2.94)
        # the wrong direction is not a problem: a fall in what is owed late is no anomaly
        fell = baselines.baseline(flat + [(days[-1], 10)], "day", "up_bad")
        self.assertFalse(fell["anomaly"])
        mt = metrics.BY_KEY["unmatched_receipts"]
        self.assertIsNone(metrics.why_now(mt, fell, "GHS"))     # nor a reason to act now
        words = metrics.why_now(mt, spike, "GHS")
        self.assertIn("2.94× their usual level", words)
        self.assertIn("GHS 300", words)
        # too little history: no range is invented
        short = baselines.baseline(flat[:10], "day", "up_bad")
        self.assertEqual(short["status"], "learning")
        self.assertEqual(short["says"], "Learning: needs 3 more weeks of data.")
        self.assertIsNone(metrics.why_now(mt, short, "GHS"))
        self.assertEqual(baselines.baseline([(d, 5) for d in _months(3)], "month")["says"],
                         "Learning: needs 4 more months of data.")
        # a level shift: three months running well above the year before them
        shift = baselines.baseline([(d, 100 + (i % 3)) for i, d in enumerate(_months(10))]
                                   + [(d, v) for d, v in zip(_months(3, dt.date(2023, 11, 1)),
                                                             (140, 145, 150))], "month", "up_bad")
        self.assertEqual(shift["shift"]["direction"], "up")
        self.assertTrue(shift["shift"]["bad"])

    def test_baselines_seasonal(self):
        from command_center.recommend import baselines
        months = _months(24)
        series = [(d, (200 if d.month == 12 else 100) * 1.01 ** i + (i % 3))
                  for i, d in enumerate(months)]
        b = baselines.baseline(series, "month", "either")
        self.assertEqual(b["method"], "seasonal")
        self.assertFalse(b["anomaly"], b)             # December is always high here
        # the same December judged without the year before it looks extraordinary
        rolling = baselines.baseline(series[-12:], "month", "either")
        self.assertEqual(rolling["method"], "rolling")
        self.assertTrue(rolling["anomaly"])
        # and a December with no December rise is the anomaly, in the bad direction
        flat_dec = series[:-1] + [(months[-1], 120.0)]
        bad = baselines.baseline(flat_dec, "month", "down_bad")
        self.assertTrue(bad["anomaly"])
        self.assertLess(bad["z"], -3)
        # changes are against the same month a year before once a year exists
        band = baselines.change_band(series, "pct")
        self.assertEqual(band["basis"], "the same month a year earlier")
        self.assertLess(band["typical"], 15)

    # ------------------------------------------------------------------ thresholds
    def test_adaptive_threshold_floor_cap_and_learning(self):
        from command_center.recommend import adaptive
        months = _months(14)
        steady = {"uncosted_share": [(d, 1.0 + 0.1 * (i % 3)) for i, d in enumerate(months)]}
        t = adaptive.threshold("lines_without_cost", 5, steady)
        self.assertEqual((t["status"], t["value"]), ("ready", 5.0))   # the fixed value is the floor
        self.assertIn("the fixed value is the floor", t["says"])
        noisy = {"uncosted_share": [(d, 30.0 + (i % 4)) for i, d in enumerate(months)]}
        t = adaptive.threshold("lines_without_cost", 5, noisy)
        self.assertEqual(t["value"], 10.0)                            # capped at twice the fixed
        self.assertGreater(t["learned"], 30)
        t = adaptive.threshold("lines_without_cost", 20, noisy)
        self.assertGreater(t["value"], 30)
        self.assertLessEqual(t["value"], 40)
        self.assertEqual(t["value"], t["learned"])
        # managers marking it not relevant make it less sensitive, inside the cap
        self.assertGreater(adaptive.threshold("lines_without_cost", 20, noisy, 1.2)["value"],
                           t["value"])
        self.assertEqual(adaptive.threshold("lines_without_cost", 20, noisy, 1.5)["value"], 40)
        learning = adaptive.threshold("lines_without_cost", 5, {"uncosted_share": noisy["uncosted_share"][:3]})
        self.assertEqual((learning["status"], learning["value"]), ("learning", 5.0))
        self.assertIn("needs 3 more months", learning["says"])
        # a change rule: the business's usual swing
        rev = {"revenue": [(d, 1000 * (1.6 if i % 2 else 1.0)) for i, d in enumerate(months)]}
        t = adaptive.threshold("sales_falling", 25, rev)
        self.assertGreater(t["learned"], 25)
        self.assertLessEqual(t["value"], 50)

    def test_adaptive_versus_fixed_on_the_rules(self):
        from command_center.recommend import engine
        # crafted data: 25.97% of the year's sales carry no cost
        conf = engine.settings(REC_CODE)
        self.assertEqual(conf["rules"]["lines_without_cost"]["mode"], "adaptive")
        conf["rules"]["lines_without_cost"]["params"]["pct"] = 15
        engine.save_settings(REC_CODE, conf)
        fixed = {r["rule"]: r for r in self._compute()["recs"]}
        self.assertIn("lines_without_cost", fixed)     # no history: the fixed 15% decides
        self.assertEqual(fixed["lines_without_cost"]["source"], "rule")
        self.assertIn("Learning", fixed["lines_without_cost"]["baseline"]["says"])
        # this business always has about 30% with no cost: 26% is its normal
        self._points("uncosted_share", "month", [(d, 30.0 + (i % 4))
                                                 for i, d in enumerate(_months(14))])
        out = {r["rule"]: r for r in self._compute()["recs"]}
        self.assertNotIn("lines_without_cost", out)
        conf = engine.settings(REC_CODE)
        conf["rules"]["lines_without_cost"]["mode"] = "fixed"
        engine.save_settings(REC_CODE, conf)
        self.assertIn("lines_without_cost", {r["rule"] for r in self._compute()["recs"]})
        # Settings shows both values and lets the administrator choose
        view = self._ok_settings("set_recommendations", business_code=REC_CODE,
                                 rules=json.dumps({"lines_without_cost": {"mode": "adaptive"}}))
        rule = next(r for r in view["rules"] if r["rule_id"] == "lines_without_cost")
        self.assertEqual(rule["mode"], "adaptive")
        self.assertEqual(rule["threshold"]["fixed"], 15)
        self.assertEqual(rule["threshold"]["value"], 30)
        self.assertIn("Adaptive: 30.0%", rule["threshold"]["says"])
        self.assertIsNone(next(r for r in view["rules"] if r["rule_id"] == "overdue_customers")["mode"])
        r = self.admin.post("/api/method/insights.core.platform_settings.set_recommendations",
                            json.dumps({"business_code": REC_CODE, "rules": json.dumps(
                                {"lines_without_cost": {"mode": "clever"}})}),
                            content_type="application/json")
        self.assertEqual(r.status_code, 417)

    def test_unusual_movement_and_why_now(self):
        from command_center.recommend import engine
        days = [TODAY - dt.timedelta(days=40 - i) for i in range(40)]
        # payments not matched: usually about GHS 3,000; today's crafted data says 10,000
        self._points("unmatched_receipts", "day", [(d, 3000 + 10 * (i % 7)) for i, d in enumerate(days)])
        # stock held: never an anomaly (either direction is not a problem in itself)
        self._points("stock_value", "day", [(d, 900000) for d in days])
        # owed to suppliers, by the ledger: usually 50,000; now 200,000, and its rule is off
        self._points("ap_ledger", "day", [(d, 50000 + 100 * (i % 5)) for i, d in enumerate(days)])
        conf = engine.settings(REC_CODE)
        for rid in ("supplier_payments_due", "long_unpaid_bills"):
            conf["rules"][rid]["enabled"] = False
        engine.save_settings(REC_CODE, conf)
        from insights.compat import run_as
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            recs = {r["id"]: r for r in engine.visible(REC_CODE)}
        um = recs["unmatched_receipts"]
        self.assertIn("their usual level", um["why_now"])
        self.assertEqual(um["baseline"]["status"], "ready")
        self.assertTrue(um["baseline"]["chart"]["points"])
        self.assertIn("low", um["baseline"]["chart"])
        odd = recs["adaptive_anomaly:ap_ledger"]
        self.assertEqual((odd["source"], odd["source_label"]), ("adaptive", "Adaptive"))
        self.assertIn("Accounts Payable (Supplier Ledger Balance)", odd["title"])
        self.assertTrue(2 <= len(odd["what_to_do"]) <= 4)
        self.assertNotIn("adaptive_anomaly:stock_value", recs)
        # a figure a firing rule already speaks to is not said twice
        self.assertNotIn("adaptive_anomaly:unmatched_receipts", recs)
        # switched off: gone from the list
        conf = engine.settings(REC_CODE)
        conf["anomalies"] = False
        engine.save_settings(REC_CODE, conf)
        self.assertNotIn("adaptive_anomaly:ap_ledger", {r["id"] for r in engine.visible(REC_CODE)})

    def test_snapshots_and_monthly_backfill(self):
        from command_center.recommend import engine, metrics
        from insights.compat import run_as
        from insights.core.models import CommandCenterMetricPoint as MP
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            engine.refresh(REC_CODE)                   # the same day: updated, not doubled
        hist = metrics.history(REC_CODE)
        self.assertEqual(hist["unmatched_receipts"], [(TODAY, 10000.0)])
        self.assertEqual(hist["ar_ledger"][-1][1], 150000.0)
        self.assertEqual(hist["slow_stock"][-1][0], TODAY)          # what the rule measured
        months = dict(hist["revenue"])
        last_month = (TODAY.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
        from insights.core.models import CommandCenterFactSalesInvoiceLine as SL
        sold = sum(float(x.base_net_amount) for x in SL.objects.filter(
            business_code=REC_CODE, src_docstatus=1, posting_date__gte=last_month,
            posting_date__lt=TODAY.replace(day=1)))
        self.assertGreaterEqual(sold, 35000)                        # Monitors 5,000 + Beds 30,000 at least
        self.assertEqual(months[last_month], sold)
        self.assertNotIn(TODAY.replace(day=1), months)             # the month still running
        self.assertEqual(MP.objects.filter(metric="unmatched_receipts").count(), 1)
        # a month with no sales inside the span is a real zero
        self.assertIn(0.0, months.values())

    # ------------------------------------------------------------------ feedback
    def test_feedback_weights_decay_and_ranking(self):
        from command_center.recommend import learning
        from insights.compat import run_as
        from insights.core.models import CommandCenterRecommendationFeedback as F
        from command_center.recommend import engine
        now = dt.datetime.now()
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            shown = {r["id"]: r for r in engine.visible(REC_CODE)}
        R = engine.DOCTYPE
        import frappe
        doc = frappe.get_doc(R, shown["credit_hold"]["name"])
        with run_as("boss@test.com"):
            for _ in range(3):
                learning.record(doc, "not_relevant", {})
        w = learning.weights(REC_CODE)["credit_hold"]
        self.assertLess(w["weight"], 0.6)
        self.assertGreaterEqual(w["weight"], learning.W_MIN)
        self.assertGreater(w["sensitivity"], 1.25)
        self.assertEqual(w["explain"], "Shown less prominently because managers marked it Not "
                                       "Relevant 3 times in the last 30 days.")
        # a month later they count half; past the horizon, not at all
        F.objects.update(acted_on=now - dt.timedelta(days=30))
        self.assertAlmostEqual(learning.weights(REC_CODE)["credit_hold"]["weight"], 1 - 0.45 / 2, 2)
        F.objects.update(acted_on=now - dt.timedelta(days=130))
        self.assertNotIn("credit_hold", learning.weights(REC_CODE))
        # the weight is in the ranking: same money, lower weight, lower place
        F.objects.update(acted_on=now)
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
        recs = {r["id"]: r for r in engine.visible(REC_CODE)}
        ch = recs["credit_hold"]
        self.assertAlmostEqual(ch["score"], ch["base_score"] * ch["learned"]["weight"], 1)
        self.assertIn("Not Relevant 3 times", ch["learned"]["explain"])
        self.assertEqual(recs["overdue_customers:Alpha Clinic"]["learned"]["weight"], 1.0)
        self.assertEqual(learning.freshness(now - dt.timedelta(days=3)), 1.0)
        self.assertEqual(learning.freshness(now - dt.timedelta(days=200)), 0.85)
        # what Done is worth when the advice works
        self.assertEqual(learning.judge(1000, 500, None, None, None, False), "Improved")
        self.assertEqual(learning.judge(1000, 1200, None, None, None, False), "Worse")
        self.assertEqual(learning.judge(1000, 980, None, None, None, False), "No Change")
        self.assertEqual(learning.judge(1000, 1000, None, None, None, True), "Improved")
        self.assertEqual(learning.judge(0, None, 30.0, 26.0, "down_bad", False), "Worse")
        self.assertEqual(learning.judge(0, None, 30.0, 26.0, "up_bad", False), "Improved")
        self.assertEqual(learning.judge(0, None, None, 26.0, "up_bad", False), "Unknown")

    def test_outcomes_of_advice_marked_done(self):
        from command_center.api import recommend as api
        from command_center.recommend import engine, learning
        from insights.compat import run_as
        from insights.core.models import CommandCenterFactPartyBalance as PB
        from insights.core.models import CommandCenterRecommendationFeedback as F
        with run_as("boss@test.com"):
            engine.refresh(REC_CODE)
            shown = {r["id"]: r for r in engine.visible(REC_CODE)}
            api.act(shown["unmatched_receipts"]["name"], "done")
            api.act(shown["customers_in_credit"]["name"], "done")
            f = F.objects.get(rule="unmatched_receipts")
            self.assertEqual((f.action, float(f.money_at), float(f.value_at)), ("Done", 10000, 10000))
            self.assertEqual(f.review_on, TODAY + dt.timedelta(days=14))
            # nothing is judged before its date
            self.assertEqual(learning.evaluate(REC_CODE), 0)
            PB.objects.filter(party="Alpha Clinic").update(unmatched_payments=4000)
            PB.objects.filter(party="Beta Hospital").update(in_credit=9000)
            F.objects.update(review_on=TODAY - dt.timedelta(days=1))
            engine.refresh(REC_CODE)                     # judges what is due
        f = F.objects.get(rule="unmatched_receipts")
        self.assertEqual(f.outcome, "Improved")
        self.assertIn("GHS 10k when marked done, GHS 4k when checked", f.outcome_note)
        self.assertEqual(F.objects.get(rule="customers_in_credit").outcome, "Worse")
        w = learning.weights(REC_CODE)
        self.assertGreater(w["unmatched_receipts"]["weight"], 1.0)
        self.assertLess(w["customers_in_credit"]["weight"], 1.0)
        self.assertIn("1 of 1 times it was done, the figure improved",
                      w["unmatched_receipts"]["explain"])
        # Recently Closed carries the outcome; What Worked sums the month
        hist = {h["id"]: h for h in engine.history(REC_CODE)}
        self.assertEqual(hist["unmatched_receipts"]["outcome"]["outcome"], "Improved")
        got = self._call(self.manager, "current", business_code=REC_CODE).json()["message"]
        ww = got["what_worked"]
        self.assertEqual((ww["judged"], ww["improved"], ww["worse"]), (2, 1, 1))
        self.assertEqual(ww["money_freed"], 6000)
        self.assertIn("1 improved the figure, 1 got worse", ww["says"])
        # the analyst sees source, why-now and outcomes
        from command_center.ask import tools
        with run_as("manager@test.com"):
            rec = tools.run("current_recommendations", {}, REC_CODE)
        self.assertTrue(all(r.get("source_label") for r in rec["recommendations"]))
        self.assertEqual({o["outcome"] for o in rec["recent_outcomes"]}, {"Improved", "Worse"})

    # ------------------------------------------------------------------ the AI review
    def _claude(self, replies):
        import frappe
        fake = _FakeAnthropic(replies)
        frappe.conf["command_center_anthropic_key"] = "test-key-not-real"
        self.addCleanup(frappe.conf.pop, "command_center_anthropic_key", None)
        for p in (mock.patch("command_center.ask.claude._client", lambda: fake),
                  mock.patch("command_center.ask.llm.provider", lambda: "claude")):
            p.start()
            self.addCleanup(p.stop)
        return fake

    def test_ai_review_validation_storage_and_metering(self):
        import frappe
        from command_center.recommend import engine, review
        from insights.compat import run_as
        from insights.core.models import CommandCenterRecommendation as R, UsageEvent
        fake = self._claude([])
        self.assertTrue(engine.settings(REC_CODE)["ai_review"])       # on: a key exists
        with run_as("Administrator"):
            engine.refresh(REC_CODE)
            p, refs = review.pack(REC_CODE)
        f1, f2 = p["findings"][0], p["findings"][1]
        self.assertTrue(p["figures"])
        good = {"key": "cash_squeeze", "title": "Hold supplier payments to what customers pay.",
                "why": f"{f1['title']} {f2['title']} Together {f1['money_text']} is at risk.",
                "evidence": ["F1", "F2"], "steps": ["Agree this week which bills are paid first.",
                                                    "Call the largest late customer today."],
                "owner": "Finance", "timeframe": "This Week", "money_at_stake": f1["money"],
                "confidence": "high", "area": "cash"}
        reply = {"patterns": [{"title": "Cash in and out", "explanation": "F1 and F2 meet.",
                               "evidence": ["F1", "F2"]}],
                 "recommendations": [
                     good,
                     {**good, "key": "invented", "why": "Pay GHS 999,999 now."},
                     {**good, "key": "unknown", "evidence": ["F1", "Z9"]},
                     {**good, "key": "single", "evidence": ["F1"]},
                     {**good, "key": "made_up_money", "money_at_stake": 123.45}],
                 "priorities": [{"finding": "F2", "rank": 1, "reason": "The largest risk."},
                                {"finding": "F99", "rank": 2, "reason": "Unknown."}]}
        fake.replies.append(_Reply(text=json.dumps(reply), usage=(6000, 3000, 0, 0)))
        with run_as("Administrator"):
            out = review.review(REC_CODE)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["accepted"], 1)
        why = {r["title"]: r["why"] for r in out["rejected"]}
        reasons = " | ".join(r["why"] for r in out["rejected"])
        self.assertIn("999999", reasons)
        self.assertIn("not in the pack: Z9", reasons)
        self.assertIn("one piece of evidence", reasons)
        self.assertIn("money at stake is not one of the amounts", reasons)
        self.assertEqual(len(why), 1)                      # all four share the good title
        self.assertEqual(len(out["rejected"]), 4)
        # what was sent: tool-free, JSON schema, cached instructions, the configured model
        body = fake.sent[0]
        from command_center.ask import claude
        self.assertEqual(body["model"], claude.model_for("analyst"))
        self.assertNotIn("tools", body)
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertIn("cache_control", body["system"][0])
        self.assertIn("Use only numbers that appear in the pack", body["system"][0]["text"])
        self.assertNotIn(str(TODAY), body["system"][0]["text"])  # the fixed part never changes
        # stored as AI-found, with its evidence, in the same lifecycle
        row = R.objects.get(rule="ai_review")
        rec = json.loads(row.payload)
        self.assertEqual((rec["source"], rec["source_label"]), ("ai", "AI-found"))
        self.assertEqual([e["key"] for e in rec["evidence"]], ["F1", "F2"])
        self.assertEqual(rec["evidence"][0]["text"], f1["title"])
        shown = {r["id"]: r for r in engine.visible(REC_CODE)}
        self.assertIn("ai_review:cash_squeeze", shown)
        self.assertEqual(shown[refs["F2"]["rec_key"]]["ai_priority"]["rank"], 1)
        self.assertEqual(self._call(self.manager, "act", name=row.name, action="snooze",
                                    days=7).status_code, 200)
        # metered once, as an AI review, with its tokens
        ev = UsageEvent.objects.get(meter="ai_review")
        self.assertEqual((ev.quantity, ev.input_tokens, ev.output_tokens), (1, 6000, 3000))
        # one a day: a second run sends nothing
        with run_as("Administrator"):
            again = review.review(REC_CODE)
        self.assertIn("Already reviewed today", again["skipped"])
        self.assertEqual(len(fake.sent), 1)
        # the next day's review does not propose it again: closed
        st = review.state(REC_CODE)
        st["date"] = str(TODAY - dt.timedelta(days=1))
        review._put(REC_CODE, st)
        fake.replies.append(_Reply(text=json.dumps({"patterns": [], "recommendations": [],
                                                    "priorities": []})))
        with run_as("Administrator"):
            self.assertTrue(review.review(REC_CODE)["ok"])
        self.assertEqual(R.objects.get(rule="ai_review").status, "Resolved")
        # a reply that is not JSON: nothing stored, the reason kept
        st = review.state(REC_CODE)
        st["date"] = str(TODAY - dt.timedelta(days=1))
        review._put(REC_CODE, st)
        fake.replies.append(_Reply(text="Here are my thoughts."))
        with run_as("Administrator"):
            bad = review.review(REC_CODE)
        self.assertEqual(bad["accepted"], 0)
        self.assertIn("not the JSON", bad["rejected"][0]["why"])
        self.assertEqual(frappe.db.count(engine.DOCTYPE, {"rule": "ai_review"}), 1)

    def test_ai_review_switched_off_lapsed_and_without_key(self):
        import frappe
        from command_center.recommend import engine, review
        from insights.compat import run_as
        fake = self._claude([])
        conf = engine.settings(REC_CODE)
        conf["ai_review"], conf["ai_review_set"] = False, True
        engine.save_settings(REC_CODE, conf)
        with run_as("Administrator"):
            self.assertIn("switched off", review.review(REC_CODE)["error"])
            review.run_reviews()
        self.assertEqual(fake.sent, [])
        self.assertFalse(engine.settings(REC_CODE)["ai_review"])     # the choice is kept
        # back to the default: on while a key exists, off without one
        conf = engine.settings(REC_CODE)
        conf["ai_review_set"] = False
        engine.save_settings(REC_CODE, conf)
        self.assertTrue(engine.settings(REC_CODE)["ai_review"])
        frappe.conf.pop("command_center_anthropic_key")
        self.assertFalse(engine.settings(REC_CODE)["ai_review"])
        frappe.conf["command_center_anthropic_key"] = "test-key-not-real"
        # a lapsed licence: skipped, with the reason
        r = self.admin.post("/api/method/insights.core.plans.save_customer", json.dumps({
            "name": "Test Group", "licensed_to": "Test Group Ltd", "plan": "essentials",
            "businesses": [REC_CODE], "grace_days": 30,
            "renewal_date": (TODAY - dt.timedelta(days=40)).isoformat()}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        with run_as("Administrator"):
            out = review.review(REC_CODE)
        self.assertIn("Skipped", out["error"])
        self.assertEqual(fake.sent, [])
        self.assertIn("Skipped", review.state(REC_CODE)["error"])

    # ------------------------------------------------------------------ access
    def test_access_and_settings(self):
        for fn in ("run_review_now",):
            r = self.manager.post(f"/api/method/insights.core.platform_settings.{fn}", "{}",
                                  content_type="application/json")
            self.assertEqual(r.status_code, 403, fn)
        self.assertEqual(self._call(Client(), "current").status_code, 401)
        view = self._ok_settings("recommendations", business_code=REC_CODE)
        self.assertFalse(view["ai_review"])                  # no Claude key in this test
        self.assertIn("One Claude request per business per day", view["ai_review_cost"])
        self.assertTrue(view["anomalies"])
        figs = {f["key"]: f for f in view["learning"]["figures"]}
        self.assertEqual(figs["unmatched_receipts"]["status"], "learning")
        self.assertIn("Learning: needs", figs["unmatched_receipts"]["says"])
        self.assertIn("No recommendation marked done", view["learning"]["what_worked"]["says"])
        r = self.admin.post("/api/method/insights.core.platform_settings.run_review_now",
                            json.dumps({"business_code": REC_CODE}), content_type="application/json")
        self.assertEqual(r.status_code, 417)                 # switched off: say so
        view = self._ok_settings("set_recommendations", business_code=REC_CODE, ai_review=1,
                                 anomalies=0)
        self.assertTrue(view["ai_review"])
        self.assertFalse(view["anomalies"])
        whats = " | ".join(c["what"] for c in self._ok_settings("changes"))
        self.assertIn("daily AI review on", whats)
        self.assertIn("unusual movements off", whats)


class ReportRuns(TransactionTestCase):
    """The management reports as kept runs (command_center/api/reports.py): a report
    started on the Reports screen goes on being written when the screen is left and is
    readable from any other page, sign-in or device of the person; each report's last
    run is returned on load; a second Run returns the one being written; a run that can
    no longer finish fails with the reason (or is picked up again once after a restart);
    scheduled runs are recorded too; the person who ran it is told in the bell once;
    reopening a report never counts it again; and managers of another customer's
    business never see the run. The analyst is a stub: what is under test is the run."""

    databases = {"default", "aux"}
    R = "command_center.api.reports"
    PW = "a-long-test-pass-8"

    def setUp(self):
        import frappe
        SettingsPage.setUp(self)
        from insights.core.models import (ClientAccount, ClientBusiness, ClientMember,
                                          ConnectedBusiness)
        for code, name in (("biz_a", "Alpha Medical Ltd"), ("biz_b", "Beta Trading Ltd")):
            ConnectedBusiness.objects.create(name=name, business_name=name, business_code=code,
                                             status="Active", is_local=0, currency="GHS",
                                             site_url=f"https://{code}.test")
        a = ClientAccount.objects.create(name="Alpha Group", licensed_to="Alpha Group Ltd")
        b = ClientAccount.objects.create(name="Beta Group", licensed_to="Beta Group Ltd")
        ClientBusiness.objects.create(client=a, business_code="biz_a")
        ClientBusiness.objects.create(client=b, business_code="biz_b")
        frappe.conf["command_center_anthropic_key"] = "test-key-not-real"
        U = get_user_model()
        mgr = Group.objects.get(name="Insights Dashboard Manager")
        self.users = {}
        for who, first, client in (("ama@a.test", "Ama", a), ("kofi@a.test", "Kofi", a),
                                   ("bea@b.test", "Bea", b)):
            u = U.objects.create_user(who, who, self.PW, first_name=first)
            u.groups.add(mgr)
            ClientMember.objects.create(client=client, username=who, role="manager")
            self.users[who] = self._client(who)
        self.calls = []

        def answer(question, business_code=None, **kw):
            self.calls.append(business_code)
            return {"answered": True, "answer": "Sales rose by GHS 1,200.\n\n## Recommendations\n\n"
                    "1. Reconcile the receipts, led by the Finance Manager, by 30 November.",
                    "model": "claude-opus-5-5", "checked": ["sales by month"]}
        self.stubs = [mock.patch("command_center.ask.engine.analyst_enabled", lambda: True),
                      mock.patch("command_center.ask.agent.answer", answer),
                      mock.patch("command_center.api.export._business", lambda c: "Alpha Medical Ltd"),
                      mock.patch("command_center.api.export._as_of", lambda code=None: "15 Nov 2026")]
        for p in self.stubs:
            p.start()

    def tearDown(self):
        for p in reversed(self.stubs):
            p.stop()
        SettingsPage.tearDown(self)

    # helpers
    def _client(self, who):
        c = Client()
        self.assertTrue(c.login(username=who, password=self.PW))
        return c

    def _call(self, client, fn, **args):
        return client.post(f"/api/method/{self.R}.{fn}", json.dumps(args),
                           content_type="application/json")

    def _ok(self, who, fn, **args):
        c = who if isinstance(who, Client) else self.users[who]
        r = self._call(c, fn, **args)
        self.assertEqual(r.status_code, 200, f"{fn}: {r.content[:500]!r}")
        return r.json()["message"]

    def _jobs(self):
        return [kw for fn, kw in self.enqueued if fn == f"{self.R}._run"]

    def _work(self):
        """Run what was queued, as the worker thread would: as the person, in a unit of
        work of its own -- nobody's browser is involved."""
        from command_center.api import reports
        from insights.compat import run_as
        jobs, self.enqueued[:] = self._jobs(), []
        for kw in jobs:
            with run_as(kw["user"]):
                reports._run(**{k: kw[k] for k in ("report_id", "code", "business_code", "user")})
        return jobs

    def _row(self, name):
        from insights.core.models import CommandCenterReportRun
        return CommandCenterReportRun.objects.get(name=name)

    # ------------------------------------------------------------------ tests
    def test_run_is_kept_and_followed_from_anywhere(self):
        started = self._ok("ama@a.test", "generate", code="rp01", business_code="biz_a")
        run = started["job_id"]
        self.assertEqual(started["run"]["state"], "queued")
        self.assertEqual(len(self._jobs()), 1)
        # "Leaving the page": a new client -- another tab, device or sign-in -- of the same
        # person reads where it is, and finds it being written.
        elsewhere = self._client("ama@a.test")
        self.assertEqual(self._ok(elsewhere, "status", job_id=run)["state"], "running")
        self.assertEqual(self._ok(elsewhere, "mine")["running"][0]["name"], run)
        mid = self._ok(elsewhere, "latest", business_code="biz_a")["runs"]["rp01"]
        self.assertEqual(mid["latest"]["state"], "queued")
        self.assertIsNone(mid["last_done"])
        self._work()
        done = self._ok(elsewhere, "status", job_id=run)
        self.assertEqual(done["state"], "done")
        self.assertIn("Sales rose by GHS 1,200.", done["report"]["answer"])
        self.assertEqual(done["report"]["title"], "Executive Summary")
        self.assertEqual(done["report"]["checked"], ["sales by month"])
        self.assertEqual(self.calls, ["biz_a"])
        # what the Reports screen fills its "Last run" cells from, on load
        slot = self._ok(elsewhere, "latest", business_code="biz_a")["runs"]["rp01"]
        self.assertEqual(slot["latest"]["state"], "done")
        self.assertEqual(slot["last_done"]["name"], run)
        self.assertEqual(slot["latest"]["run_by_name"], "Ama")
        self.assertTrue(slot["latest"]["finished_label"].endswith("today"))
        self.assertTrue(slot["latest"]["mine"])
        # another business's screen has no run of it
        # another customer's business is refused outright (insights/test_separation.py)
        self.assertEqual(self._call(self.users["ama@a.test"], "latest",
                                    business_code="biz_b").status_code, 403)
        # the same person's colleague at the same customer sees it, by name
        seen = self._ok("kofi@a.test", "latest", business_code="biz_a")["runs"]["rp01"]["latest"]
        self.assertEqual((seen["run_by_name"], seen["mine"]), ("Ama", False))

    def test_a_second_run_returns_the_one_being_written(self):
        first = self._ok("ama@a.test", "generate", code="rp05", business_code="biz_a")
        again = self._ok("ama@a.test", "generate", code="rp05", business_code="biz_a")
        colleague = self._ok("kofi@a.test", "generate", code="rp05", business_code="biz_a")
        self.assertEqual(again["job_id"], first["job_id"])
        self.assertEqual(colleague["job_id"], first["job_id"])
        self.assertTrue(again["already"] and colleague["already"])
        self.assertEqual(len(self._jobs()), 1, "written once")
        # another report, or another business, is a run of its own
        other = self._ok("ama@a.test", "generate", code="rp06", business_code="biz_a")
        self.assertNotEqual(other["job_id"], first["job_id"])
        self._work()
        self.assertEqual(len(self.calls), 2)
        # once written, Run writes it afresh
        fresh = self._ok("ama@a.test", "generate", code="rp05", business_code="biz_a")
        self.assertNotEqual(fresh["job_id"], first["job_id"])
        self.assertNotIn("already", fresh)
        # a job delivered twice writes it once: the second worker cannot claim it
        self.enqueued.append((f"{self.R}._run", dict(self._jobs()[0])))
        self._work()
        self.assertEqual(len(self.calls), 3)

    def test_a_run_that_cannot_finish_fails_with_the_reason(self):
        from command_center.api import reports
        from insights.core.models import CommandCenterReportRun as Run
        now = dt.datetime.now()
        run = self._ok("ama@a.test", "generate", code="rp02", business_code="biz_a")["job_id"]
        self.enqueued[:] = []
        # past its deadline (a hung analyst): failed, saying why
        Run.objects.filter(name=run).update(state="running", worker="w1", attempts=1,
                                            heartbeat=now, deadline=now - dt.timedelta(minutes=1))
        st = self._ok("ama@a.test", "status", job_id=run)
        self.assertEqual(st["state"], "failed")
        self.assertIn("did not finish within 25 minutes", st["error"])
        self.assertEqual(self._ok("ama@a.test", "latest", business_code="biz_a")["runs"]["rp02"]
                         ["latest"]["state"], "failed")
        # its worker gone silent (the server restarted under it): picked up again once ...
        run = self._ok("ama@a.test", "generate", code="rp03", business_code="biz_a")["job_id"]
        self.enqueued[:] = []
        Run.objects.filter(name=run).update(state="running", worker="w1", attempts=1,
                                            heartbeat=now - dt.timedelta(minutes=10))
        self.assertEqual(self._ok("ama@a.test", "status", job_id=run)["state"], "running")
        self.assertEqual(self._row(run).state, "queued")
        self.assertEqual([j["report_id"] for j in self._jobs()], [run])
        self._work()
        self.assertEqual(self._row(run).state, "done")
        self.assertEqual(self._row(run).attempts, 2)
        # ... and failed if it goes silent again
        run = self._ok("ama@a.test", "generate", code="rp07", business_code="biz_a")["job_id"]
        self.enqueued[:] = []
        Run.objects.filter(name=run).update(state="running", worker="w2", attempts=2,
                                            heartbeat=now - dt.timedelta(minutes=10))
        from insights.compat import run_as
        with run_as("Administrator"):
            self.assertEqual(reports.sweep(), 1)       # the scheduler's five-minute pass
        self.assertEqual(self._row(run).state, "failed")
        self.assertIn("server restarted", self._row(run).error)
        self.assertEqual(self._jobs(), [])
        # an analyst that returns nothing is a failure, not an empty report
        with mock.patch("command_center.ask.agent.answer",
                        lambda *a, **k: {"answered": False, "analyst_error": "tool x failed: Traceback"}):
            run = self._ok("ama@a.test", "generate", code="rp08", business_code="biz_a")["job_id"]
            self._work()
        st = self._ok("ama@a.test", "status", job_id=run)
        self.assertEqual(st["state"], "failed")
        self.assertNotIn("Traceback", st["error"])

    def test_scheduled_runs_are_recorded(self):
        from command_center.api import reports
        from insights.compat import run_as
        from insights.core.models import CommandCenterReportSchedule
        CommandCenterReportSchedule.objects.create(
            name="rs-9", report="rp01", business_code="biz_a", enabled=1,
            recipients="kofi@a.test", run_as="ama@a.test")
        with mock.patch("command_center.api.export.pdf_bytes", lambda *a, **k: b"%PDF"), \
                run_as("ama@a.test"):
            reports.send_scheduled("rs-9")     # email is not set up: written, not sent
        slot = self._ok("kofi@a.test", "latest", business_code="biz_a")["runs"]["rp01"]
        self.assertEqual((slot["latest"]["kind"], slot["latest"]["state"]), ("scheduled", "done"))
        self.assertIn("Written but not sent", slot["latest"]["error"])
        self.assertEqual(slot["last_done"]["name"], slot["latest"]["name"])
        opened = self._ok("kofi@a.test", "open_run", run=slot["last_done"]["name"])
        self.assertIn("Sales rose", opened["report"]["answer"])
        # emailed, so it waits in nobody's bell
        self.assertEqual(self._ok("ama@a.test", "mine")["ready"], [])
        # a scheduled run that cannot start is on record as failed, with why
        with mock.patch("command_center.ask.engine.analyst_enabled", lambda: False), \
                run_as("ama@a.test"):
            reports.send_scheduled("rs-9")
        slot = self._ok("ama@a.test", "latest", business_code="biz_a")["runs"]["rp01"]
        self.assertEqual(slot["latest"]["state"], "failed")
        self.assertIn("AI key", slot["latest"]["error"])
        self.assertEqual(slot["last_done"]["state"], "done", "the last written one is still there")

    def test_the_bell_says_once_and_reopening_counts_nothing(self):
        from insights.core.models import UsageEvent
        run = self._ok("ama@a.test", "generate", code="rp01", business_code="biz_a")["job_id"]
        self.assertEqual(self._ok("ama@a.test", "mine")["ready"], [])
        self._work()
        ready = self._ok("ama@a.test", "mine")
        self.assertEqual([r["name"] for r in ready["ready"]], [run])
        self.assertEqual(ready["running"], [])
        self.assertEqual(ready["ready"][0]["title"], "Executive Summary")
        self.assertEqual(self._ok("kofi@a.test", "mine")["ready"], [], "only the one who ran it")
        counted = UsageEvent.objects.filter(meter="ai_reports").count()
        self.assertEqual(counted, 1, "one AI report, counted when written")
        # opening it from the bell: shown, and the bell has said it
        for _ in range(3):
            got = self._ok("ama@a.test", "open_run", run=run)
            self.assertIn("Sales rose", got["report"]["answer"])
        self._ok("kofi@a.test", "open_run", run=run)
        self.assertEqual(self._ok("ama@a.test", "mine")["ready"], [])
        self.assertEqual(UsageEvent.objects.filter(meter="ai_reports").count(), counted,
                         "reopening never counts it again")
        self.assertEqual(len(self.calls), 1, "and never asks the analyst again")
        # the job delivered again does not announce it again
        self.enqueued.append((f"{self.R}._run", {"report_id": run, "code": "rp01",
                                                 "business_code": "biz_a", "user": "ama@a.test"}))
        self._work()
        self.assertEqual(self._ok("ama@a.test", "mine")["ready"], [])
        # a failure is announced too, and Dismiss clears it
        with mock.patch("command_center.ask.agent.answer", lambda *a, **k: None):
            bad = self._ok("ama@a.test", "generate", code="rp05", business_code="biz_a")["job_id"]
            self._work()
        ready = self._ok("ama@a.test", "mine")["ready"]
        self.assertEqual([(r["name"], r["state"]) for r in ready], [(bad, "failed")])
        self._ok("kofi@a.test", "mark_seen", run=bad)        # not his to dismiss
        self.assertEqual(len(self._ok("ama@a.test", "mine")["ready"]), 1)
        self._ok("ama@a.test", "mark_seen", run=bad)
        self.assertEqual(self._ok("ama@a.test", "mine")["ready"], [])

    def test_another_customers_managers_never_see_it(self):
        run = self._ok("ama@a.test", "generate", code="rp01", business_code="biz_a")["job_id"]
        self._work()
        bea = self.users["bea@b.test"]
        # another customer's business is refused outright (insights/test_separation.py)
        self.assertEqual(self._call(bea, "latest", business_code="biz_a").status_code, 403)
        self.assertEqual(self._ok(bea, "status", job_id=run), {"state": "unknown"})
        r = self._call(bea, "open_run", run=run)
        self.assertIn(r.status_code, (403, 417))
        self.assertNotIn("Sales rose", r.content.decode())
        self.assertEqual(self._ok(bea, "mine"), {"ready": [], "running": []})
        # nor may she run a report of that business
        self.assertEqual(self._call(bea, "generate", code="rp01", business_code="biz_a").status_code, 403)
        # the administrator sees every run; a signed-out visitor nothing
        self.assertEqual(self._ok(self.admin, "status", job_id=run)["state"], "done")
        self.assertIn(self._call(Client(), "latest", business_code="biz_a").status_code, (401, 403))

    def test_old_runs_are_pruned_at_night(self):
        from command_center.api import reports
        from insights.compat import run_as
        from insights.core.models import CommandCenterReportRun as Run
        base = dt.datetime.now() - dt.timedelta(days=30)
        for i in range(13):
            Run.objects.create(name=f"old{i:02d}", business_code="biz_a", report="rp01",
                               state="done", run_by="ama@a.test", started=base + dt.timedelta(hours=i))
        Run.objects.create(name="live", business_code="biz_a", report="rp01", state="running",
                           run_by="ama@a.test", started=base)
        Run.objects.create(name="other", business_code="biz_b", report="rp01", state="done",
                           run_by="bea@b.test", started=base)
        with run_as("Administrator"):
            self.assertEqual(reports.prune_runs(), 3)
        left = set(Run.objects.values_list("name", flat=True))
        self.assertEqual(len(left), 12)
        self.assertIn("live", left, "a run being written is never dropped")
        self.assertIn("other", left)
        self.assertNotIn("old00", left)
        self.assertIn("old12", left)


class _AssignERPNext:
    """A business's ERPNext as far as handing out work goes: To-Dos, Tasks, ERPNext's own
    assignment (frappe.desk.form.assign_to.add, as connectors' assign()) and the form's
    comment endpoint. The manager's login there differs from their login here, as it may
    on a real site, so the test shows the ERPNext identity is the one used."""

    ME = "boss@erp.test"

    def __init__(self, code):
        from command_center.connectors.remote import RemoteConnector
        import types
        biz = types.SimpleNamespace(business_code=code, business_name="Test Medical Ltd",
                                    currency="GHS", site_url="https://erp.test/", name=code)
        self.conn = RemoteConnector(biz, acting_user="manager@test.com")
        self.todos, self.tasks, self.assigned, self.comments, self.inserted = [], [], [], [], []
        self.refuse_comment = False
        # Every write in order, and failures to inject: {method: ("before" | "after", exc)}
        # -- "before" refuses it, "after" makes it and then loses the answer, as a write
        # timeout does (WriteNotConfirmed).
        self.calls, self.fail = [], {}
        self.users = {"ama@test": {"name": "ama@test", "full_name": "Ama Owusu",
                                   "allowed_in_mentions": 1},
                      "kofi@test": {"name": "kofi@test", "full_name": "Kofi Mensah",
                                    "allowed_in_mentions": 0}}
        c = self.conn
        c.whoami = lambda: self.ME
        c.get_list = self.get_list
        c.insert = self.insert
        c.assign = self.assign
        c.comment = self.comment
        c._call = self._base_call

    def _base_call(self, method, params=None, **k):
        if method.endswith("get_logged_user"):
            return self.ME
        if method == "frappe.desk.form.load.getdoc":
            # The form's own load: the record's comments, as the desk reads them.
            return {"docs": [], "docinfo": {"comments": [
                {"comment_type": "Comment", "content": html, "comment_email": self.ME}
                for dt_, name, html in self.comments
                if (dt_, name) == (params["doctype"], params["name"])]}}
        return []

    @staticmethod
    def _match(row, filters):
        for k, rule in (filters or {}).items():
            v = row.get(k)
            if isinstance(rule, list):
                op, val = rule
                ok = {"!=": lambda: v != val, ">=": lambda: str(v or "") >= str(val),
                      "in": lambda: v in val, "like": lambda: True}.get(op, lambda: False)()
            else:
                ok = v == rule
            if not ok:
                return False
        return True

    def _write(self, method, do):
        """One write: logged, made, and failed as self.fail says."""
        when, exc = self.fail.pop(method, (None, None))
        if when == "before":
            raise exc
        self.calls.append(method)
        out = do()
        if when == "after":
            raise exc
        return out

    def get_list(self, doctype, filters=None, fields=None, limit=20, order_by=None, **kw):
        rows = {"ToDo": self.todos, "User": list(self.users.values()),
                "Task": self.tasks}.get(doctype, [])
        rows = [r for r in rows if self._match(r, filters)]
        if doctype == "ToDo" and order_by == "creation desc":
            rows = list(reversed(rows))
        return [{f: r.get(f) for f in fields or ["name"]} for r in rows][:limit]

    def _todo(self, **kw):
        row = {"name": f"TD-{len(self.todos) + 1:03d}", "status": "Open", "priority": "Medium",
               "date": None, "reference_type": None, "reference_name": None,
               "modified": str(TODAY), "creation": str(TODAY), "_user_tags": "", **kw}
        self.todos.append(row)
        return row

    def insert(self, doc):
        return self._write("insert", lambda: self._insert(doc))

    def _insert(self, doc):
        doc = dict(doc)
        self.inserted.append(doc)
        if doc["doctype"] == "ToDo":
            return self._todo(**{k: v for k, v in doc.items() if k != "doctype"})
        if doc["doctype"] == "Task":
            doc["name"] = f"TASK-{len(self.tasks) + 1:03d}"
            doc.setdefault("owner", self.ME)
            doc.setdefault("creation", str(TODAY))
            self.tasks.append(doc)
            return doc
        raise AssertionError(f"unexpected insert of {doc['doctype']}")

    def assign(self, doctype, name, users, description=None, date=None, priority=None):
        return self._write("assign", lambda: self._assign(doctype, name, users, description,
                                                          date, priority))

    def _assign(self, doctype, name, users, description=None, date=None, priority=None):
        self.assigned.append({"doctype": doctype, "name": name, "users": list(users),
                              "description": description, "date": date, "priority": priority})
        for user in users:
            if not any(t["reference_type"] == doctype and t["reference_name"] == name
                       and t["allocated_to"] == user and t["status"] == "Open" for t in self.todos):
                self._todo(allocated_to=user, assigned_by=self.ME, reference_type=doctype,
                           reference_name=name, description=description, date=date,
                           priority=priority or "Medium")
        return [{"owner": t["allocated_to"], "name": t["name"]} for t in self.todos
                if t["reference_type"] == doctype and t["reference_name"] == name
                and t["status"] == "Open"][:5]

    def comment(self, doctype, name, content):
        from command_center.connectors.base import RemotePermissionDenied
        if self.refuse_comment:
            raise RemotePermissionDenied("Test Medical Ltd refused this. Your account there "
                                         "does not have permission for it.")

        def do():
            self.comments.append((doctype, name, content))
            return {"name": f"C-{len(self.comments)}"}
        return self._write("comment", do)


class Delegation(TransactionTestCase):
    """Handing out work (api/actions.create_task) tells the person, in their ERPNext: on a
    document, ERPNext's own assignment; in a project, a Task assigned the same way; about
    no single document, a To-Do from the manager and a mention on it. A refused
    notification is reported, never raised, and Outstanding Tasks lists all of it."""

    databases = {"default", "aux"}
    setUp_settings = SettingsPage.setUp
    tearDown = SettingsPage.tearDown

    def setUp(self):
        self.setUp_settings()
        from command_center import install
        from insights.compat import run_as
        from insights.core.models import ConnectedBusiness
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
        self.code = ConnectedBusiness.objects.get().business_code
        self.erp = _AssignERPNext(self.code)
        p = mock.patch("command_center.api.actions.connector_for",
                       lambda code, acting_user=None: self.erp.conn)
        p.start()
        self.patches.append(p)

    def _task(self, **kw):
        from command_center.api import actions
        from insights.compat import run_as
        args = {"business_code": self.code, "subject": "Chase the payment",
                "description": "Agree a date this week.", "allocated_to": "ama@test",
                "due_date": str(TODAY + dt.timedelta(days=3))} | kw
        with run_as("manager@test.com"):
            return actions.create_task(**args)

    def test_a_document_is_assigned_in_erpnext(self):
        res = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001",
                         priority="High")
        self.assertEqual(self.erp.assigned, [{
            "doctype": "Sales Invoice", "name": "ACC-SINV-0001", "users": ["ama@test"],
            "description": "Chase the payment\n\nAgree a date this week.",
            "date": str(TODAY + dt.timedelta(days=3)), "priority": "High"}])
        self.assertFalse([d for d in self.erp.inserted if d["doctype"] == "ToDo"],
                         "ERPNext makes the To-Do itself; none is inserted beside it")
        todo = self.erp.todos[0]
        self.assertEqual((todo["assigned_by"], todo["allocated_to"]), (_AssignERPNext.ME, "ama@test"))
        self.assertEqual(res["name"], todo["name"])
        self.assertTrue(res["notified"])
        self.assertEqual(res["document"]["url"], "https://erp.test/app/sales-invoice/ACC-SINV-0001")
        self.assertEqual(res["url"], f"https://erp.test/app/todo/{todo['name']}")
        self.assertIn("Sales Invoice ACC-SINV-0001 is assigned to Ama Owusu", res["said"])
        self.assertIn("notified Ama Owusu", res["notice"])
        # the same again: ERPNext would decline the duplicate, so it is not asked, and the
        # answer says nobody was told again
        again = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self.assertEqual(len(self.erp.assigned), 1)
        self.assertTrue(again["already"])
        self.assertIs(again["notified"], False)
        self.assertEqual(again["name"], todo["name"])
        # assign_to(), the record-level call, is the same assignment
        from command_center.api import actions
        from insights.compat import run_as
        with run_as("manager@test.com"):
            actions.assign_to(self.code, "Purchase Order", "PUR-ORD-0007", "ama@test")
        self.assertEqual(self.erp.assigned[-1]["doctype"], "Purchase Order")
        self.assertEqual(self.erp.assigned[-1]["description"], "Purchase Order PUR-ORD-0007")

    def test_no_document_todo_then_mention(self):
        res = self._task(priority="High")
        self.assertFalse(self.erp.assigned)
        todo = self.erp.inserted[0]
        self.assertEqual(todo["doctype"], "ToDo")
        self.assertEqual(todo["assigned_by"], _AssignERPNext.ME,
                         "assigned_by is the manager's login on that ERPNext")
        self.assertNotIn("reference_type", todo)
        self.assertEqual(todo["priority"], "High")
        [(dt_, name, html)] = self.erp.comments
        self.assertEqual((dt_, name), ("ToDo", res["name"]))
        self.assertIn('class="mention" data-id="ama@test"', html)
        self.assertIn("Chase the payment", html)
        self.assertIs(res["notified"], True)
        self.assertIsNone(res["document"])
        self.assertIn("mentioning them", res["notice"])

    def test_a_refused_notification_is_reported_not_raised(self):
        self.erp.refuse_comment = True
        res = self._task()
        self.assertEqual(len(self.erp.todos), 1, "the To-Do stands")
        self.assertIs(res["notified"], False)
        self.assertIn("could not be notified", res["notice"])
        self.assertIn("refused", res["notice"])
        # someone ERPNext will not mention is not mentioned, and the answer says why
        self.erp.refuse_comment = False
        res = self._task(allocated_to="kofi@test")
        self.assertIs(res["notified"], False)
        self.assertIn("Allowed In Mentions", res["notice"])
        self.assertEqual(self.erp.comments, [])

    def test_an_alert_names_itself_not_a_platform_doctype(self):
        from insights.core import models as M
        M.CommandCenterAlert.objects.create(
            name="AL-1", business_code=self.code, title="One invoice is 200 days late",
            drill_fact="fact_sales_invoice_line", drill_filters=json.dumps({"customer": "Alpha"}))
        M.CommandCenterAlert.objects.create(
            name="AL-2", business_code=self.code, title="Payments never matched",
            drill_fact="fact_sales_invoice", drill_filters=json.dumps({"customer": "Beta"}))
        for i, (model, cust, src, row) in enumerate((
                (M.CommandCenterFactSalesInvoiceLine, "Alpha", "ACC-SINV-0009", "r1"),
                (M.CommandCenterFactSalesInvoiceLine, "Alpha", "ACC-SINV-0009", "r2"),
                (M.CommandCenterFactSalesInvoice, "Beta", "ACC-SINV-0010", None),
                (M.CommandCenterFactSalesInvoice, "Beta", "ACC-SINV-0011", None))):
            doctype = "Sales Invoice Item" if model is M.CommandCenterFactSalesInvoiceLine else "Sales Invoice"
            model.objects.create(name=f"f{i}", fact_key=f"f{i}", business_code=self.code,
                                 customer=cust, src_doctype=doctype, src_name=src,
                                 src_row_name=row, src_docstatus=1)
        from command_center.api.facts import single_document
        self.assertEqual(single_document("fact_sales_invoice_line", {"customer": "Alpha"}, self.code),
                         {"doctype": "Sales Invoice", "name": "ACC-SINV-0009"},
                         "two lines of one invoice are that invoice")
        self.assertIsNone(single_document("fact_sales_invoice", {"customer": "Beta"}, self.code))
        self.assertIsNone(single_document("fact_sales_invoice", {"no_such_field": 1}, self.code))
        # one document behind the alert: assigned on it, the alert named in the description
        res = self._task(alert="AL-1")
        self.assertEqual(self.erp.assigned[0]["name"], "ACC-SINV-0009")
        self.assertIn("the alert “One invoice is 200 days late”",
                      self.erp.assigned[0]["description"])
        self.assertEqual(res["document"]["name"], "ACC-SINV-0009")
        # many behind it, passed the old way (the alert as a reference): a To-Do of its
        # own, with no reference at all, naming the alert
        res = self._task(reference_type="Command Center Alert", reference_name="AL-2")
        todo = self.erp.inserted[-1]
        self.assertNotIn("reference_type", todo)
        self.assertIn("Payments never matched", todo["description"])
        self.assertIsNone(res["document"])
        # the alert lists the document and opens its To-Do on the business's ERPNext
        from command_center.api import alerts
        from insights.compat import run_as
        M.CommandCenterAlert.objects.filter(name="AL-2").update(todo=res["name"])
        with run_as("manager@test.com"), mock.patch("command_center.api.alerts.ensure_fresh",
                                                     lambda code: None):
            listed = {a["name"]: a for a in alerts.open_alerts(self.code)["alerts"]}
        self.assertEqual(listed["AL-1"]["document"], {"doctype": "Sales Invoice", "name": "ACC-SINV-0009"})
        self.assertIsNone(listed["AL-2"]["document"])
        self.assertEqual(listed["AL-2"]["todo_url"], f"https://erp.test/app/todo/{res['name']}")

    def test_a_project_task_is_created_and_assigned(self):
        res = self._task(project="PROJ-0001", priority="Urgent")
        [task] = self.erp.tasks
        self.assertEqual((task["project"], task["subject"], task["priority"]),
                         ("PROJ-0001", "Chase the payment", "Urgent"))
        [a] = self.erp.assigned
        self.assertEqual((a["doctype"], a["name"], a["users"]), ("Task", task["name"], ["ama@test"]))
        self.assertIsNone(a["priority"], "Urgent is a Task priority, not a To-Do one")
        self.assertEqual(res["task"], task["name"])
        self.assertTrue(res["notified"])
        self.assertIn("is in project PROJ-0001", res["said"])

    def test_outstanding_tasks_lists_what_was_handed_out(self):
        self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self._task(subject="Count the stock")
        self._task(project="PROJ-0001", subject="Fix the pump")
        from command_center.api import work
        from insights.compat import run_as
        with run_as("manager@test.com"):
            got = work._summary(work._Remote(self.erp.conn), self.code)
        titles = {t["title"]: t for t in got["open"]}
        self.assertEqual(set(titles), {"Chase the payment", "Count the stock", "Fix the pump"})
        self.assertEqual(titles["Chase the payment"]["reference"],
                         {"doctype": "Sales Invoice", "name": "ACC-SINV-0001"})
        self.assertIsNone(titles["Count the stock"]["reference"])
        self.assertEqual(titles["Fix the pump"]["reference"]["doctype"], "Task")
        self.assertTrue(all(t["to"] == "ama@test" for t in got["open"]))
        self.assertEqual(got["figures"]["work_open"]["value"], 3)


class _OrgChartERPNext(_AssignERPNext):
    """The same ERPNext with an org chart: Employees with User ID and Reports To, and
    documents carrying their Assigned To (_assign). Every read is recorded, so a test can
    show which records were asked for, and either refusal Frappe makes can be switched
    on: a 403 on Employee, or Reports To dropped from the row (a field-level refusal,
    which Frappe makes silently)."""

    def __init__(self, code):
        super().__init__(code)
        self.users.update({
            "kwame@test": {"name": "kwame@test", "full_name": "Kwame Boateng",
                           "allowed_in_mentions": 1},
            "yaw@test": {"name": "yaw@test", "full_name": "Yaw Darko", "allowed_in_mentions": 1},
            "efua@test": {"name": "efua@test", "full_name": "Efua Asante",
                          "allowed_in_mentions": 1}})
        self.employees = [
            {"name": "HR-EMP-0001", "employee_name": "Ama Owusu", "user_id": "ama@test",
             "reports_to": "HR-EMP-0002", "status": "Active"},
            {"name": "HR-EMP-0002", "employee_name": "Kwame Boateng", "user_id": "kwame@test",
             "reports_to": None, "status": "Active"},
            {"name": "HR-EMP-0003", "employee_name": "Yaw Darko", "user_id": "yaw@test",
             "reports_to": None, "status": "Active"},
            {"name": "HR-EMP-0004", "employee_name": "Kofi Mensah", "user_id": "kofi@test",
             "reports_to": "HR-EMP-0005", "status": "Active"},
            {"name": "HR-EMP-0005", "employee_name": "Abena Sarpong", "user_id": None,
             "reports_to": None, "status": "Active"}]
        self.docs = {"Sales Invoice": [{"name": "ACC-SINV-0001",
                                        "_assign": json.dumps(["ama@test"])}]}
        self.reads = []
        self.refuse_employee = False
        self.hide_reports_to = False

    def get_list(self, doctype, filters=None, fields=None, limit=20, order_by=None, **kw):
        from command_center.connectors.base import RemotePermissionDenied
        self.reads.append((doctype, dict(filters or {}), list(fields or [])))
        if doctype == "Employee":
            if self.refuse_employee:
                raise RemotePermissionDenied("Test Medical Ltd refused this.",
                                             doctype="Employee", status=403)
            rows = [r for r in self.employees if self._match(r, filters)]
            out = [{f: r.get(f) for f in fields} for r in rows][:limit]
            if self.hide_reports_to:
                for r in out:
                    r.pop("reports_to", None)
            return out
        if doctype in self.docs:
            rows = [r for r in self.docs[doctype] if self._match(r, filters)]
            return [{f: r.get(f) for f in fields} for r in rows][:limit]
        return super().get_list(doctype, filters=filters, fields=fields, limit=limit,
                                order_by=order_by, **kw)


class Escalation(TransactionTestCase):
    """Escalate goes up the line (16 Nov 2026): whose work it is, their manager from
    ERPNext's Reports To (read as the acting manager), the manager given it by the same
    paths as any assignment, and the person whose work it was told -- never unassigned.
    When ERPNext names no manager, each reason is said with its fix."""

    databases = {"default", "aux"}
    setUp_settings = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _task = Delegation._task

    def setUp(self):
        Delegation.setUp(self)
        self.erp = _OrgChartERPNext(self.code)
        self.has_key = True
        for p in (mock.patch("command_center.api.actions.connector_for",
                             lambda code, acting_user=None: self.erp.conn),
                  mock.patch("command_center.api.credentials.credential_for",
                             lambda code, user=None: {"api_key": "k", "api_secret": "s"}
                             if self.has_key and user == "manager@test.com" else None)):
            p.start()
            self.patches.append(p)

    def _as_manager(self, fn, *a, **kw):
        from insights.compat import run_as
        with run_as("manager@test.com"):
            return fn(*a, **kw)

    def _manager_of(self, user):
        from command_center.api import actions
        return self._as_manager(actions.manager_of, self.code, user)

    def _escalate(self, of, to, **kw):
        return self._task(subject="Escalated: Chase the payment", allocated_to=to,
                          escalate_of=of, due_date=str(TODAY + dt.timedelta(days=1)), **kw)

    def test_the_manager_is_found_through_reports_to(self):
        got = self._manager_of("ama@test")
        self.assertTrue(got["found"])
        self.assertEqual((got["manager_user"], got["manager_name"], got["employee"],
                          got["manager_employee"], got["via"]),
                         ("kwame@test", "Kwame Boateng", "HR-EMP-0001", "HR-EMP-0002",
                          "Reports To"))
        self.assertIsNone(got["reason"])
        emp = [r for r in self.erp.reads if r[0] == "Employee"]
        self.assertEqual([r[1] for r in emp], [{"user_id": "ama@test"}, {"name": "HR-EMP-0002"}],
                         "the Employee by User ID, then the one it reports to")
        self.assertIn("reports_to", emp[0][2])
        self.assertIn("user_id", emp[1][2])

    def test_each_reason_there_is_no_manager(self):
        cases = {"efua@test": ("no_employee", "User ID"),
                 "yaw@test": ("no_reports_to", "set Reports To"),
                 "kofi@test": ("no_manager_user", "Abena Sarpong’s Employee record")}
        for user, (code, fix) in cases.items():
            got = self._manager_of(user)
            self.assertFalse(got["found"], user)
            self.assertEqual(got["code"], code, user)
            self.assertIsNone(got["manager_user"], user)
            self.assertTrue(got["reason"], user)
            self.assertIn(fix, got["fix"], user)
        self.assertIn("HR-EMP-0003", self._manager_of("yaw@test")["reason"])
        # Employee refused outright (403), or Reports To dropped from the row
        self.erp.refuse_employee = True
        got = self._manager_of("ama@test")
        self.assertEqual((got["found"], got["code"]), (False, "no_permission"))
        self.assertIn("read access to Employee", got["fix"])
        self.erp.refuse_employee, self.erp.hide_reports_to = False, True
        got = self._manager_of("ama@test")
        self.assertEqual(got["code"], "no_permission")
        self.assertIn("not its Reports To", got["reason"])
        self.erp.hide_reports_to = False
        # no key of their own: never asked under the platform's service account
        self.has_key = False
        self.erp.reads.clear()
        got = self._manager_of("ama@test")
        self.assertEqual(got["code"], "no_key")
        self.assertFalse([r for r in self.erp.reads if r[0] == "Employee"])

    def test_an_escalation_on_a_document_assigns_the_manager_and_tells_the_person(self):
        from command_center.api import actions, work
        # Ama has the invoice, from this manager; Escalate pre-fills her
        self.erp.assign("Sales Invoice", "ACC-SINV-0001", ["ama@test"], description="Chase it")
        hers = self.erp.todos[0]["name"]
        whose = self._as_manager(actions.whose_work, self.code, "Sales Invoice", "ACC-SINV-0001")
        self.assertEqual((whose["user"], whose["name"]), ("ama@test", "Ama Owusu"))
        self.assertIn("Assigned To", whose["via"])
        self.erp.assigned.clear()

        res = self._escalate("ama@test", "kwame@test", reference_type="Sales Invoice",
                             reference_name="ACC-SINV-0001", description="Agree a date.")
        [a] = self.erp.assigned
        self.assertEqual((a["doctype"], a["name"], a["users"], a["priority"]),
                         ("Sales Invoice", "ACC-SINV-0001", ["kwame@test"], "High"))
        self.assertEqual(a["date"], str(TODAY + dt.timedelta(days=1)))
        self.assertTrue(a["description"].startswith(
            "Escalated: Chase the payment\n\nAma Owusu’s work, escalated by "))
        self.assertIn("to Kwame Boateng, their manager in ERPNext (Reports To).", a["description"])
        self.assertTrue(a["description"].endswith("Agree a date."))
        # the comment that tells Ama, on the document
        [(dt_, name, html)] = self.erp.comments
        self.assertEqual((dt_, name), ("Sales Invoice", "ACC-SINV-0001"))
        self.assertIn('class="mention" data-id="ama@test"', html)
        self.assertIn("has escalated this to Kwame Boateng, your manager in ERPNext", html)
        self.assertTrue(res["notified"], "Kwame was notified by the assignment")
        esc = res["escalation"]
        self.assertEqual((esc["of"], esc["to_manager"], esc["told"]), ("ama@test", True, True))
        self.assertIn("told Ama Owusu", esc["told_notice"])
        self.assertIn("Ama Owusu stays on it.", res["said"])
        # Ama is not unassigned: her To-Do is open, and nothing removed an assignment
        self.assertEqual(next(t for t in self.erp.todos if t["name"] == hers)["status"], "Open")
        self.assertFalse(any("remove" in str(c) for c in self.erp.inserted))
        # Outstanding Tasks lists the escalation: the manager is its assigned_by
        got = self._as_manager(work._summary, work._Remote(self.erp.conn), self.code)
        mine = [t for t in got["open"] if t["to"] == "kwame@test"]
        self.assertEqual([t["title"] for t in mine], ["Escalated: Chase the payment"])
        self.assertEqual(mine[0]["priority"], "High")
        # escalating it to the same manager again sends nothing new, and says so
        again = self._escalate("ama@test", "kwame@test", reference_type="Sales Invoice",
                               reference_name="ACC-SINV-0001")
        self.assertTrue(again["already"])
        self.assertIs(again["escalation"]["told"], False)
        self.assertEqual(len(self.erp.comments), 1)

    def test_a_no_document_escalation_todos_the_manager_and_mentions(self):
        from command_center.api import actions
        # work handed out as a To-Do of its own: escalated from Outstanding Tasks
        hers = self.erp._todo(allocated_to="ama@test", assigned_by=_AssignERPNext.ME,
                              description="Count the stock")["name"]
        whose = self._as_manager(actions.whose_work, self.code, todo=hers)
        self.assertEqual((whose["user"], whose["todo"]), ("ama@test", hers))
        res = self._escalate("ama@test", "kwame@test", escalate_todo=hers)
        self.assertFalse(self.erp.assigned)
        todo = self.erp.inserted[-1]
        self.assertEqual((todo["doctype"], todo["allocated_to"], todo["assigned_by"],
                          todo["priority"]), ("ToDo", "kwame@test", _AssignERPNext.ME, "High"))
        self.assertNotIn("reference_type", todo)
        self.assertTrue(todo["description"].startswith("Escalated: Chase the payment\n\n"
                                                       "Ama Owusu’s work, escalated by "))
        # Kwame mentioned on his new To-Do; Ama on her own
        self.assertEqual([(c[0], c[1]) for c in self.erp.comments],
                         [("ToDo", res["name"]), ("ToDo", hers)])
        self.assertIn('data-id="kwame@test"', self.erp.comments[0][2])
        self.assertIn('data-id="ama@test"', self.erp.comments[1][2])
        self.assertIs(res["notified"], True)
        self.assertIs(res["escalation"]["told"], True)
        self.assertIn(f"their To-Do {hers}", res["escalation"]["told_notice"])

        # no To-Do of hers: she is mentioned on the manager's new one
        self.erp.comments.clear()
        res = self._escalate("ama@test", "kwame@test")
        self.assertEqual([(c[0], c[1]) for c in self.erp.comments],
                         [("ToDo", res["name"]), ("ToDo", res["name"])])
        self.assertIs(res["escalation"]["told"], True)

        # ERPNext names no manager: chosen by hand, and the description says so
        res = self._escalate("yaw@test", "kwame@test")
        self.assertFalse(res["escalation"]["to_manager"])
        self.assertEqual(res["escalation"]["manager"]["code"], "no_reports_to")
        self.assertIn("chosen by hand: ERPNext names no manager for them.",
                      self.erp.inserted[-1]["description"])
        # someone ERPNext will not mention: the comment is left, and the answer says so
        res = self._escalate("kofi@test", "kwame@test")
        self.assertIs(res["escalation"]["told"], False)
        self.assertIn("Allowed In Mentions", res["escalation"]["told_notice"])
        # never to the person whose work it is
        with self.assertRaises(Exception):
            self._escalate("ama@test", "ama@test")

    def test_an_escalation_tried_again_after_a_lost_answer_is_sent_once(self):
        from command_center.api import actions
        from command_center.connectors.base import WriteNotConfirmed
        self.erp.fail["insert"] = ("after", WriteNotConfirmed("no answer"))
        with self.assertRaises(actions.NotConfirmed):
            self._escalate("ama@test", "kwame@test")
        for _ in range(2):
            res = self._escalate("ama@test", "kwame@test")
            self.assertIs(res["escalation"]["told"], True)
        self.assertEqual(len([t for t in self.erp.todos if t["allocated_to"] == "kwame@test"]), 1,
                         "one To-Do for Kwame, however often it is pressed")
        self.assertEqual(len([c for c in self.erp.comments if 'data-id="kwame@test"' in c[2]]), 1)
        self.assertEqual(len([c for c in self.erp.comments if 'data-id="ama@test"' in c[2]]), 1,
                         "Ama is told once")
        # escalation gives and never takes: no assignment is ever removed
        self.assertNotIn("unassign", self.erp.calls)

    def test_escalating_to_someone_whose_user_cannot_be_read(self):
        self.erp.users.pop("ama@test")
        res = self._escalate("ama@test", "kwame@test")
        self.assertIsNone(res["escalation"]["told"])
        self.assertIn("may not have been notified", res["escalation"]["told_notice"])

    def test_assign_and_evidence_are_unchanged(self):
        for subject in ("Chase the payment", "Please send the evidence for: Chase the payment"):
            self.erp.inserted.clear()
            self.erp.comments.clear()
            res = self._task(subject=subject)
            self.assertNotIn("escalation", res)
            todo = self.erp.inserted[-1]
            self.assertEqual(todo["description"], f"{subject}\n\nAgree a date this week.")
            self.assertNotIn("priority", todo, "no priority is made up for them")
            self.assertEqual(len(self.erp.comments), 1, "only the mention that tells Ama")
        self.assertFalse([r for r in self.erp.reads if r[0] == "Employee"],
                         "Assign and Request Evidence never look for a manager")
        res = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self.assertNotIn("escalation", res)
        self.assertEqual(self.erp.assigned[-1]["users"], ["ama@test"])
        self.assertIsNone(self.erp.assigned[-1]["priority"])
        # and the dialog still sends them as before
        import os
        from django.conf import settings
        src = open(os.path.join(settings.BASE_DIR, "frontend", "src", "components",
                                "ActionDialog.jsx")).read()
        self.assertIn('assign: { title: "Assign this", verb: "Assign", lead: "", days: 3 },', src)
        self.assertIn('evidence: { title: "Request evidence", verb: "Send the request", '
                      'lead: "Please send the evidence for: ", days: 3 },', src)
        self.assertIn('escalate_of: escalating ? whose : null', src)


# --------------------------------------------------------------------------- Task management
class _TaskERPNext(_AssignERPNext):
    """The handing-out ERPNext, also able to take an assignment off someone (assign_to.
    remove, connectors' unassign), set a field through the front door (set_value), and
    answer -- or refuse -- the comments the task drawer reads."""

    def __init__(self, code):
        super().__init__(code)
        self.users["yaw@test"] = {"name": "yaw@test", "full_name": "Yaw Boateng",
                                  "allowed_in_mentions": 1}
        self.unassigned, self.set_values = [], []
        self.comments_readable = True
        c = self.conn
        c.unassign = self.unassign
        c.set_value = self.set_value
        c._call = self.call

    def call(self, method, params=None, **k):
        if method.endswith("get_logged_user"):
            return self.ME
        if method == "frappe.desk.form.load.getdoc":
            if not self.comments_readable:
                from command_center.connectors.base import RemotePermissionDenied
                raise RemotePermissionDenied("not permitted")
            mine = [{"comment_type": "Comment", "content": html, "comment_email": self.ME,
                     "creation": f"{TODAY} 09:0{i}:00"}
                    for i, (dt_, name, html) in enumerate(self.comments)
                    if (dt_, name) == (params["doctype"], params["name"])]
            return {"docs": [], "docinfo": {"comments": mine}}
        return []

    def get_list(self, doctype, filters=None, fields=None, limit=20, order_by=None, **kw):
        if doctype == "Comment" and not self.comments_readable:
            from command_center.connectors.base import RemotePermissionDenied
            raise RemotePermissionDenied("Comment is not readable")
        return super().get_list(doctype, filters=filters, fields=fields, limit=limit,
                                order_by=order_by, **kw)

    def unassign(self, doctype, name, user):
        def do():
            self.unassigned.append((doctype, name, user))
            for t in self.todos:
                if (t["reference_type"], t["reference_name"], t["allocated_to"], t["status"]) == \
                        (doctype, name, user, "Open"):
                    t["status"] = "Cancelled"
            return []
        return self._write("unassign", do)

    def set_value(self, doctype, name, fieldname, value):
        def do():
            self.set_values.append((doctype, name, fieldname, value))
            row = next(t for t in self.todos if t["name"] == name)
            row[fieldname] = value
            row["modified_by"] = self.ME   # as ERPNext records whoever saved it
            return row
        return self._write("set_value", do)


class TaskManagement(TransactionTestCase):
    """Outstanding Tasks manages the work handed out (16 Nov 2026): New Task (on a
    document or not), Reassign and Cancel Assignment (assign_to.remove + add on a document;
    status Cancelled and a new To-Do otherwise), Edit Date And Priority, the task drawer,
    and Sent Back More Than Once counted from the platform's own record of each Send Back
    -- never a failure because Comments cannot be read. Each tile carries its filter."""

    databases = {"default", "aux"}
    setUp_settings = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _task = Delegation._task

    def setUp(self):
        Delegation.setUp(self)
        self.erp = _TaskERPNext(self.code)
        for p in (mock.patch("command_center.api.actions.connector_for",
                             lambda code, acting_user=None: self.erp.conn),
                  mock.patch("command_center.connectors.registry.connector_for",
                             lambda code, acting_user=None: self.erp.conn),
                  mock.patch("command_center.api.credentials.credential_for",
                             lambda code, user=None: {"api_key": "k", "api_secret": "s"})):
            p.start()
            self.patches.append(p)

    def _do(self, fn, **kw):
        from command_center.api import actions
        from insights.compat import run_as
        with run_as("manager@test.com"):
            return getattr(actions, fn)(business_code=self.code, **kw)

    def _work(self, fn="summary", **kw):
        from command_center.api import work
        from insights.compat import run_as
        with run_as("manager@test.com"):
            return getattr(work, fn)(business_code=self.code, **kw)

    def test_new_task_with_a_document_and_without(self):
        on_doc = self._task(subject="Agree the credit limit", priority="Low",
                            reference_type="Customer", reference_name="Alpha Clinic")
        self.assertEqual(self.erp.assigned[-1]["doctype"], "Customer")
        self.assertEqual(self.erp.assigned[-1]["priority"], "Low")
        self.assertTrue(on_doc["notified"])
        plain = self._task(subject="Count the stock", priority="High")
        self.assertIsNone(plain["document"])
        self.assertEqual(self.erp.inserted[-1]["priority"], "High")
        got = self._work()
        self.assertEqual({t["title"] for t in got["open"]}, {"Agree the credit limit", "Count the stock"})

    def test_reassign_on_a_document(self):
        first = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        res = self._do("reassign_task", todo=first["name"], to_user="yaw@test")
        self.assertEqual(self.erp.unassigned, [("Sales Invoice", "ACC-SINV-0001", "ama@test")])
        self.assertEqual(self.erp.assigned[-1]["users"], ["yaw@test"])
        self.assertEqual(self.erp.assigned[-1]["description"], "Chase the payment\n\nAgree a date this week.")
        old = next(t for t in self.erp.todos if t["name"] == first["name"])
        self.assertEqual(old["status"], "Cancelled")
        new = next(t for t in self.erp.todos if t["status"] == "Open")
        self.assertEqual(new["allocated_to"], "yaw@test")
        dt_, name, html = self.erp.comments[-1]
        self.assertEqual((dt_, name), ("Sales Invoice", "ACC-SINV-0001"))
        self.assertIn('data-id="ama@test"', html)
        self.assertIn("from Ama Owusu to Yaw Boateng", html)
        self.assertTrue(res["notified"])
        self.assertTrue(res["told"])
        self.assertIn("Reassigned by", res["said"])
        with self.assertRaises(Exception):
            self._do("reassign_task", todo=new["name"], to_user="yaw@test")  # already theirs

    def test_reassign_a_todo_of_its_own(self):
        first = self._task()
        res = self._do("reassign_task", todo=first["name"], to_user="yaw@test", note="Ama is away.")
        self.assertIn(("ToDo", first["name"], "status", "Cancelled"), self.erp.set_values)
        self.assertFalse(self.erp.unassigned)
        new = self.erp.inserted[-1]
        self.assertEqual((new["allocated_to"], new["assigned_by"]), ("yaw@test", _AssignERPNext.ME))
        self.assertTrue(new["description"].startswith("Chase the payment\n\nAgree a date this week."))
        self.assertIn("Ama is away.", new["description"])
        on = {(d, n): h for d, n, h in self.erp.comments}
        self.assertIn('data-id="yaw@test"', on[("ToDo", res["name"])], "the new person is mentioned")
        self.assertIn('data-id="ama@test"', on[("ToDo", first["name"])], "the old one is told")
        self.assertTrue(res["notified"])
        self.assertTrue(res["told"])

    def test_cancel_on_a_document_and_a_todo(self):
        doc = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0002")
        res = self._do("cancel_task", todo=doc["name"], reason="Wrong person.")
        self.assertEqual(self.erp.unassigned, [("Sales Invoice", "ACC-SINV-0002", "ama@test")])
        d, n, html = self.erp.comments[-1]
        self.assertEqual((d, n), ("Sales Invoice", "ACC-SINV-0002"))
        self.assertIn("withdrawn", html)
        self.assertIn("Wrong person.", html)
        self.assertTrue(res["notified"])
        plain = self._task(subject="Count the stock")
        res = self._do("cancel_task", todo=plain["name"])
        self.assertIn(("ToDo", plain["name"], "status", "Cancelled"), self.erp.set_values)
        self.assertEqual(self.erp.comments[-1][:2], ("ToDo", plain["name"]))
        self.assertEqual(res["status"], "Cancelled")
        self.assertEqual(self._work()["open"], [])
        # only open work can be changed, and only by whoever handed it out
        with self.assertRaises(Exception):
            self._do("cancel_task", todo=plain["name"])
        self.erp._todo(allocated_to="ama@test", assigned_by="someone@erp.test")
        import frappe
        with self.assertRaises(frappe.PermissionError):
            self._do("cancel_task", todo=self.erp.todos[-1]["name"])

    def test_edit_due_date_and_priority(self):
        t = self._task()
        due = str(TODAY + dt.timedelta(days=10))
        res = self._do("update_task", todo=t["name"], due_date=due, priority="High")
        self.assertIn(("ToDo", t["name"], "date", due), self.erp.set_values)
        self.assertIn(("ToDo", t["name"], "priority", "High"), self.erp.set_values)
        self.assertIn("priority High", res["said"])
        self.assertTrue(res["notified"])
        self.assertIn('data-id="ama@test"', self.erp.comments[-1][2])
        again = self._do("update_task", todo=t["name"], due_date=due, priority="High")
        self.assertEqual(again["changed"], [])
        with self.assertRaises(Exception):
            self._do("update_task", todo=t["name"], priority="Urgent")

    def test_send_back_is_recorded_and_counted_without_reading_comments(self):
        a = self._task(subject="Fix the pump")
        b = self._task(subject="Count the stock")
        self.erp.comments_readable = False
        for _ in range(2):
            next(t for t in self.erp.todos if t["name"] == a["name"])["status"] = "Closed"
            res = self._work("review", todo=a["name"], verdict="return", note="Still leaking.")
        self.assertEqual(res["sent_back"], 2)
        next(t for t in self.erp.todos if t["name"] == b["name"])["status"] = "Closed"
        self._work("review", todo=b["name"], verdict="return", note="Shelf 4 missing.")
        from insights.core import models as M
        self.assertEqual(M.CommandCenterTaskSendBack.objects.filter(todo=a["name"]).count(), 2)
        got = self._work()
        fig = got["figures"]["work_reopened"]
        self.assertEqual(fig["value"], 1, "only the one sent back twice")
        self.assertEqual(fig["label"], "Sent Back More Than Once")
        self.assertEqual(fig["note"], "you rejected the work twice or more")
        self.assertEqual(fig["data_status"]["state"], "live", "unreadable Comments are no failure")
        counts = {t["name"]: t["sent_back"] for t in got["open"]}
        self.assertEqual(counts, {a["name"]: 2, b["name"]: 1})
        # the drawer says the same, and that the comments could not be read
        task = self._work("task", todo=a["name"])
        self.assertEqual(task["sent_back"], 2)
        self.assertIsNone(task["comments"])
        self.erp.comments_readable = True
        task = self._work("task", todo=a["name"])
        self.assertTrue(any("Sent back by" in c["text"] for c in task["comments"]))
        self.assertEqual(task["assigned_by"], _AssignERPNext.ME)

    def test_close_sets_closed_comments_and_mentions_no_one(self):
        doc = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0003")
        res = self._do("close_task", todo=doc["name"], note="Paid in full yesterday.")
        self.assertIn(("ToDo", doc["name"], "status", "Closed"), self.erp.set_values)
        self.assertFalse(self.erp.unassigned, "not taken off the document")
        d, n, html = self.erp.comments[-1]
        self.assertEqual((d, n), ("ToDo", doc["name"]))
        self.assertIn("Closed by", html)
        self.assertIn("Paid in full yesterday.", html)
        self.assertNotIn("mention", html, "nobody is mentioned, so nobody is notified")
        self.assertNotIn("data-id", html)
        self.assertEqual((res["status"], res["to"], res["notified"]), ("Closed", "ama@test", None))
        self.assertTrue(res["commented"])
        self.assertEqual(self._work()["open"], [])
        # only open work, and only work this manager handed out
        with self.assertRaises(Exception):
            self._do("close_task", todo=doc["name"])
        self.erp._todo(allocated_to="ama@test", assigned_by="someone@erp.test")
        import frappe
        with self.assertRaises(frappe.PermissionError):
            self._do("close_task", todo=self.erp.todos[-1]["name"])
        self.assertEqual(self.erp.todos[-1]["status"], "Open")

    def test_a_task_the_manager_closed_is_not_delegated_work_done(self):
        mine = self._task(subject="Fix the pump")
        theirs = self._task(subject="Count the stock")
        self._do("close_task", todo=mine["name"])
        row = next(t for t in self.erp.todos if t["name"] == theirs["name"])
        row.update(status="Closed", modified_by="ama@test")   # Ama marked it done
        got = self._work()
        self.assertEqual([t["name"] for t in got["check"]], [theirs["name"]])
        self.assertEqual(got["figures"]["work_to_check"]["value"], 1)
        task = self._work("task", todo=mine["name"])
        self.assertTrue(task["closed_by_you"])
        self.assertFalse(self._work("task", todo=theirs["name"])["closed_by_you"])

    # ---- Reassign gives first and removes after (17 Nov 2026) -----------------------------
    def test_reassign_gives_first_then_removes(self):
        first = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self.erp.calls.clear()
        self._do("reassign_task", todo=first["name"], to_user="yaw@test")
        self.assertEqual(self.erp.calls, ["assign", "unassign", "comment"],
                         "assign_to.add for Yaw, then assign_to.remove for Ama, then tell Ama")
        plain = self._task(subject="Count the stock")
        self.erp.calls.clear()
        res = self._do("reassign_task", todo=plain["name"], to_user="yaw@test")
        self.assertEqual(self.erp.calls, ["insert", "comment", "set_value", "comment"],
                         "Yaw's To-Do and its mention, then Ama's cancelled, then Ama told")
        self.assertIs(res["removed"], True)

    def test_a_refused_give_changes_nothing_and_can_be_tried_again(self):
        from command_center.connectors.base import RemotePermissionDenied
        first = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self.erp.fail["assign"] = ("before", RemotePermissionDenied("Test Medical Ltd refused this."))
        with self.assertRaises(Exception) as cm:
            self._do("reassign_task", todo=first["name"], to_user="yaw@test")
        self.assertIn("ERPNext did not give it to Yaw Boateng", str(cm.exception))
        self.assertIn("Nothing changed: it is still with Ama Owusu", str(cm.exception))
        self.assertEqual(self.erp.unassigned, [], "Ama was not taken off it")
        self.assertEqual(next(t for t in self.erp.todos if t["name"] == first["name"])["status"], "Open")
        # and because nothing changed, trying again works
        res = self._do("reassign_task", todo=first["name"], to_user="yaw@test")
        self.assertEqual(self.erp.unassigned, [("Sales Invoice", "ACC-SINV-0001", "ama@test")])
        self.assertTrue(res["notified"])
        # a To-Do of its own: a refused insert leaves Ama's To-Do open and uncancelled
        plain = self._task(subject="Count the stock")
        self.erp.set_values.clear()
        self.erp.fail["insert"] = ("before", RemotePermissionDenied("refused"))
        with self.assertRaises(Exception):
            self._do("reassign_task", todo=plain["name"], to_user="yaw@test")
        self.assertEqual(self.erp.set_values, [])
        self.assertEqual(next(t for t in self.erp.todos if t["name"] == plain["name"])["status"], "Open")

    def test_a_give_not_confirmed_says_it_may_have_gone_through_and_retry_is_not_twice(self):
        from command_center.api import actions
        from command_center.connectors.base import WriteNotConfirmed
        plain = self._task(subject="Count the stock")
        self.erp.fail["insert"] = ("after", WriteNotConfirmed("Test Medical Ltd did not answer"))
        with self.assertRaises(actions.NotConfirmed) as cm:
            self._do("reassign_task", todo=plain["name"], to_user="yaw@test")
        self.assertIn("may have gone through", str(cm.exception))
        self.assertIn("Nothing was taken off Ama Owusu", str(cm.exception))
        self.assertEqual(next(t for t in self.erp.todos if t["name"] == plain["name"])["status"], "Open")
        yaws = [t for t in self.erp.todos if t["allocated_to"] == "yaw@test"]
        self.assertEqual(len(yaws), 1, "the lost answer's To-Do was made")
        # trying again finds it, makes no second one, mentions Yaw once, then cancels Ama's
        res = self._do("reassign_task", todo=plain["name"], to_user="yaw@test")
        self.assertEqual(len([t for t in self.erp.todos if t["allocated_to"] == "yaw@test"]), 1)
        self.assertTrue(res["reused"])
        self.assertEqual(res["name"], yaws[0]["name"])
        self.assertEqual(len([c for c in self.erp.comments if 'data-id="yaw@test"' in c[2]]), 1)
        self.assertEqual(next(t for t in self.erp.todos if t["name"] == plain["name"])["status"], "Cancelled")

    def test_a_refused_removal_says_both_have_it(self):
        from command_center.connectors.base import RemotePermissionDenied
        first = self._task(reference_type="Sales Invoice", reference_name="ACC-SINV-0001")
        self.erp.fail["unassign"] = ("before", RemotePermissionDenied("refused"))
        res = self._do("reassign_task", todo=first["name"], to_user="yaw@test")
        self.assertIs(res["removed"], False)
        self.assertIn("both have it", res["removed_notice"])
        self.assertIn("take Ama off Assigned To", res["removed_notice"])
        self.assertEqual(self.erp.assigned[-1]["users"], ["yaw@test"], "Yaw has it")

    def test_new_task_retry_after_a_lost_answer_makes_no_second_todo(self):
        from command_center.api import actions
        from command_center.connectors.base import WriteNotConfirmed
        self.erp.fail["insert"] = ("after", WriteNotConfirmed("no answer"))
        with self.assertRaises(actions.NotConfirmed) as cm:
            self._task(subject="Count the stock")
        self.assertIn("may have gone through", str(cm.exception))
        again = self._task(subject="Count the stock")
        self.assertEqual(len(self.erp.todos), 1, "one To-Do, not two")
        self.assertTrue(again["reused"])
        self.assertIs(again["notified"], True)
        self.assertEqual(len(self.erp.comments), 1, "the mention, once")
        # a third press: the To-Do and its mention are both there, so nothing is sent
        third = self._task(subject="Count the stock")
        self.assertEqual((len(self.erp.todos), len(self.erp.comments)), (1, 1))
        self.assertIn("not notified again", third["notice"])
        # the mention lost too: the retry sends it, once
        self.erp.fail["comment"] = ("after", WriteNotConfirmed("no answer"))
        lost = self._task(subject="Fix the pump")
        self.assertIsNone(lost["notified"], "not known whether they were told")
        self.assertIn("may not have been notified", lost["notice"])
        # a different person, or different words, is new work
        self._task(subject="Count the stock", allocated_to="yaw@test")
        self.assertEqual(len(self.erp.todos), 3)

    def test_a_project_task_is_not_made_twice_on_retry(self):
        from command_center.api import actions
        from command_center.connectors.base import WriteNotConfirmed
        self.erp.fail["insert"] = ("after", WriteNotConfirmed("no answer"))
        with self.assertRaises(actions.NotConfirmed):
            self._task(project="PROJ-0001", subject="Fix the pump")
        res = self._task(project="PROJ-0001", subject="Fix the pump")
        self.assertEqual(len(self.erp.tasks), 1)
        self.assertEqual(res["task"], self.erp.tasks[0]["name"])
        self.assertEqual(len(self.erp.assigned), 1)

    def test_someone_whose_user_cannot_be_read_may_not_have_been_notified(self):
        res = self._task(allocated_to="esi@test")   # no User row readable
        self.assertIsNone(res["notified"])
        self.assertIn("may not have been notified", res["notice"])
        self.assertNotIn("has notified", res["notice"])
        t = self._task(subject="Count the stock")
        self.erp.users.pop("ama@test")
        res = self._do("cancel_task", todo=t["name"])
        self.assertIsNone(res["notified"])
        self.assertIn("may not have been notified", res["notice"])

    # ---- The business is the record's own -------------------------------------------------
    def test_all_businesses_is_refused_for_every_write(self):
        t = self._task(subject="Count the stock")
        for fn, kw in (("reassign_task", {"todo": t["name"], "to_user": "yaw@test"}),
                       ("cancel_task", {"todo": t["name"]}),
                       ("close_task", {"todo": t["name"]}),
                       ("update_task", {"todo": t["name"], "priority": "High"}),
                       ("bulk_tasks", {"action": "close", "todos": [t["name"]]}),
                       ("people", {})):
            from command_center.api import actions
            from insights.compat import run_as
            with run_as("manager@test.com"), self.assertRaises(Exception) as cm:
                getattr(actions, fn)(business_code="__all__", **kw)
            self.assertIn("“All businesses” is not one", str(cm.exception), fn)
        with self.assertRaises(Exception) as cm:
            self._task(business_code="__all__")
        self.assertIn("“All businesses” is not one", str(cm.exception))
        from command_center.api import work
        from insights.compat import run_as
        self.erp.calls.clear()
        with run_as("manager@test.com"), self.assertRaises(Exception) as cm:
            work.review(todo=t["name"], verdict="accept", business_code="__all__")
        self.assertIn("“All businesses” is not one", str(cm.exception))
        self.assertEqual(self.erp.calls, [], "nothing was written anywhere")
        # every row the screens get says which business it is in
        got = self._work()
        self.assertEqual(got["business_code"], self.code)
        self.assertTrue(got["open"] and all(r["business_code"] == self.code for r in got["open"]))
        self.assertEqual(self._work("task", todo=t["name"])["business_code"], self.code)

    def test_another_businesss_alert_is_refused(self):
        from command_center import install
        from insights.compat import run_as
        from insights.core import models as M
        with run_as("Administrator"):
            install.register_business("Second Pharmacy Ltd", "https://two.test", "k2", "s2")
        other = M.ConnectedBusiness.objects.exclude(business_code=self.code).get().business_code
        M.CommandCenterAlert.objects.create(name="AL-B", business_code=other,
                                            title="Second's invoice is late",
                                            drill_fact="fact_sales_invoice", drill_filters="{}")
        with self.assertRaises(Exception) as cm:
            self._task(alert="AL-B")
        self.assertIn("This alert belongs to Second Pharmacy Ltd", str(cm.exception))
        self.assertEqual((self.erp.todos, self.erp.assigned), ([], []), "nothing was made")
        # with two businesses, no business named is no longer one business
        with self.assertRaises(Exception) as cm:
            self._task(business_code=None)
        self.assertIn("“All businesses” is not one", str(cm.exception))

    # ---- Send Back tells the person; every comment is escaped --------------------------------
    def test_send_back_mentions_the_person_and_every_comment_is_escaped(self):
        t = self._task(subject="Fix the pump")
        next(x for x in self.erp.todos if x["name"] == t["name"])["status"] = "Closed"
        res = self._work("review", todo=t["name"], verdict="return",
                         note="<b>Still</b> leaking & <script>x</script>")
        d, n, html = self.erp.comments[-1]
        self.assertEqual((d, n), ("ToDo", t["name"]))
        self.assertIn('class="mention" data-id="ama@test"', html, "ERPNext notifies her")
        self.assertIn("Sent back by", html)
        self.assertIn("&lt;b&gt;Still&lt;/b&gt; leaking &amp; &lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<b>", html)
        self.assertIs(res["notified"], True)
        self.assertIn("told Ama Owusu it was sent back", res["notice"])
        self.assertEqual(res["sent_back"], 1)
        # accept: no mention, escaped
        next(x for x in self.erp.todos if x["name"] == t["name"])["status"] = "Closed"
        self._work("review", todo=t["name"], verdict="accept", note="Good <i>work</i>")
        html = self.erp.comments[-1][2]
        self.assertNotIn("data-id", html)
        self.assertIn("Good &lt;i&gt;work&lt;/i&gt;", html)
        # a note left on a record goes through the same escaping
        from command_center.api import actions
        from insights.compat import run_as
        with run_as("manager@test.com"):
            actions.add_comment(self.code, "ToDo", t["name"], "<img src=x onerror=alert(1)>")
        self.assertEqual(self.erp.comments[-1][2], "<p>&lt;img src=x onerror=alert(1)&gt;</p>")

    def test_accepted_is_an_exact_tag(self):
        a = self._task(subject="One")
        b = self._task(subject="Two")
        for t, tags in ((a, ",Not Accepted"), (b, ",Urgent,Accepted")):
            row = next(x for x in self.erp.todos if x["name"] == t["name"])
            row.update(status="Closed", modified_by="ama@test", _user_tags=tags)
        got = self._work()
        self.assertEqual([t["name"] for t in got["check"]], [a["name"]],
                         "“Not Accepted” is not Accepted; “Accepted” among others is")

    # ---- Caps are said, dates are the business's ---------------------------------------------
    def test_a_capped_list_says_so(self):
        from command_center.api import work
        for i in range(3):
            self._task(subject=f"Task {i}")
        with mock.patch.object(work, "HANDED_OUT_CAP", 2):
            got = self._work()
        self.assertEqual(len(got["open"]), 2)
        self.assertEqual(got["limits"]["handed_out"], 2)
        self.assertIn("showing the first 2", got["figures"]["work_open"]["note"])
        got = self._work()
        self.assertIsNone(got["limits"]["handed_out"])
        self.assertNotIn("showing the first", got["figures"]["work_open"]["note"])
        js = (__import__("pathlib").Path(__file__).resolve().parent.parent
              / "frontend/src/legacy/work.js").read_text()
        self.assertIn("lim.handed_out", js, "the list says it too")

    def test_dates_are_the_businesss_own(self):
        import datetime as _dt
        from zoneinfo import ZoneInfo
        from insights.core.models import ConnectedBusiness
        # a zone whose date is not the platform's today, so the test means something
        zone = next(z for z in ("Pacific/Kiritimati", "Pacific/Pago_Pago")
                    if _dt.datetime.now(ZoneInfo(z)).date() != _dt.date.today())
        there = _dt.datetime.now(ZoneInfo(zone)).date()
        ConnectedBusiness.objects.filter(business_code=self.code).update(timezone=zone)
        due = str(min(there, TODAY))
        self._task(subject="Due on the earlier day", due_date=due)
        got = self._work()
        self.assertEqual(got["today"], str(there))
        self.assertEqual(got["open"][0]["late_days"], max((there - min(there, TODAY)).days, 0))
        self.assertEqual(got["figures"]["work_open"]["as_of"]["date"], str(there))

    # ---- A stale approval card is refused --------------------------------------------------
    def test_an_approval_on_a_stale_card_is_refused(self):
        from command_center.api import actions
        from insights.compat import run_as
        doc = {"name": "PUR-ORD-0001", "doctype": "Purchase Order",
               "workflow_state": "Pending L2", "modified": "2026-11-17 09:00:00.000000"}
        applied = []
        self.erp.conn.get_doc = lambda dt_, name: dict(doc)
        base_call = self.erp.conn._call

        def call(method, params=None, **k):
            if method == "frappe.model.workflow.apply_workflow":
                applied.append(params["action"])
                return {**doc, "workflow_state": "Approved"}
            return base_call(method, params, **k)
        self.erp.conn._call = call

        def decide(**kw):
            with run_as("manager@test.com"):
                return actions.apply_workflow_action(self.code, "Purchase Order", "PUR-ORD-0001",
                                                     "Approve", **kw)
        # the card showed L1; someone else has already approved L1
        with self.assertRaises(actions.MovedOn) as cm:
            decide(expected_state="Pending L1", state_field="workflow_state")
        self.assertIn("already moved to “Pending L2” by someone else", str(cm.exception))
        self.assertEqual(applied, [], "L2 was not approved by a press on L1's card")
        # same state, changed since the card was read
        with self.assertRaises(actions.MovedOn):
            decide(expected_state="Pending L2", expected_modified="2026-11-17 08:00:00",
                   state_field="workflow_state")
        # no state from the card: refused, not applied blind
        with self.assertRaises(Exception):
            decide()
        self.assertEqual(applied, [])
        # the card is current: applied
        got = decide(expected_state="Pending L2", expected_modified="2026-11-17 09:00:00",
                     state_field="workflow_state")
        self.assertEqual((applied, got["workflow_state"]), (["Approve"], "Approved"))
        # the card sends what it showed
        js = (__import__("pathlib").Path(__file__).resolve().parent.parent
              / "frontend/src/legacy/work.js").read_text()
        self.assertIn("state: a.state, state_field: a.state_field, modified: a.modified", js)

    def _bulk(self, **kw):
        """bulk_tasks as the dialog sends it, its job run straight away, then the batch as
        bulk_status reads it."""
        from insights.compat import runtime
        with mock.patch("frappe.enqueue",
                        lambda method, **k: runtime.enqueue(method, now=True, **k)):
            started = self._do("bulk_tasks", **kw)
        self.assertTrue(started["bulk_id"])
        from command_center.api import actions
        from insights.compat import run_as
        with run_as("manager@test.com"):
            return actions.bulk_status(started["bulk_id"])

    def test_bulk_close_and_cancel_report_each_and_cap_the_size(self):
        a = self._task(subject="One")
        b = self._task(subject="Two", allocated_to="yaw@test")
        c = self._task(subject="Three", reference_type="Sales Invoice", reference_name="ACC-SINV-0009")
        other = self.erp._todo(allocated_to="ama@test", assigned_by="someone@erp.test")
        res = self._bulk(action="close", todos=json.dumps([a["name"], other["name"], b["name"]]),
                         note="Done at the stock take.")
        self.assertEqual(res["state"], "done")
        self.assertEqual([d["todo"] for d in res["done"]], [a["name"], b["name"]])
        self.assertEqual([f["todo"] for f in res["failed"]], [other["name"]])
        self.assertIn("Only the person who handed this out", res["failed"][0]["reason"])
        self.assertEqual(res["said"], "2 closed, 1 could not be: Only the person who handed this "
                                      "out can change it. No one was mentioned, so no one was "
                                      "notified.")
        self.assertEqual(other["status"], "Open", "the refused one is untouched")
        closed = [c_ for c_ in self.erp.comments if "Closed by" in c_[2]]
        self.assertEqual(len(closed), 2)
        self.assertFalse(any("data-id" in c_[2] for c_ in closed))
        # cancel goes the cancel_task way: off the document, and the person is told
        res = self._bulk(action="cancel", todos=[c["name"]])
        self.assertEqual(res["said"], "1 cancelled. All 1 were told.")
        self.assertEqual((res["told"], res["not_told"]), (1, []))
        self.assertEqual(self.erp.unassigned, [("Sales Invoice", "ACC-SINV-0009", "ama@test")])
        self.assertIn("withdrawn", self.erp.comments[-1][2])
        self.assertIn('data-id="ama@test"', self.erp.comments[-1][2])
        self.assertTrue(res["done"][0]["notified"])
        from command_center.api import actions
        with self.assertRaises(Exception):
            self._do("bulk_tasks", action="close", todos=[f"TD-{i}" for i in range(actions.BULK_LIMIT + 1)])
        with self.assertRaises(Exception):
            self._do("bulk_tasks", action="delete", todos=[a["name"]])
        with self.assertRaises(Exception):
            self._do("bulk_tasks", action="close", todos=[])

    def test_bulk_cancel_says_who_was_not_told_and_why(self):
        """Bulk Cancel used to report only how many were cancelled, so it read as if every
        person had been told. Now it says how many were told, and who was not and why."""
        self.erp.users["kofi@test"] = {"name": "kofi@test", "full_name": "Kofi Mensah",
                                       "allowed_in_mentions": 0}
        a = self._task(subject="One")
        k = self._task(subject="Two", allocated_to="kofi@test")
        res = self._bulk(action="cancel", todos=[a["name"], k["name"]], note="Wrong list.")
        self.assertEqual(res["told"], 1)
        self.assertEqual([(n["todo"], n["to_name"]) for n in res["not_told"]],
                         [(k["name"], "Kofi Mensah")])
        self.assertIn("Allowed In Mentions", res["not_told"][0]["reason"])
        self.assertEqual(res["said"], "2 cancelled. 1 of 2 were told; the others may not know "
                                      "(listed below).")
        # the dialog shows both lists, and follows the job until it has finished
        import pathlib
        jsx = (pathlib.Path(__file__).resolve().parent.parent
               / "frontend/src/components/ActionDialog.jsx").read_text()
        self.assertIn("api.bulkStatus(cur.bulk_id)", jsx)
        self.assertIn("res?.not_told", jsx)

    def test_a_bulk_batch_that_stops_says_so(self):
        from command_center.api import actions
        from insights.compat import run_as
        with run_as("manager@test.com"):
            actions._bulk_put({"bulk_id": "b1", "state": "running", "action": "close",
                               "total": 5, "done": [{"todo": "TD-1", "notified": None}],
                               "failed": [], "updated": actions._clock() - actions.BULK_STALE - 5})
            got = actions.bulk_status("b1")
            self.assertEqual(got["state"], "stalled")
            self.assertIn("stopped part-way", got["said"])
            self.assertIn("The other 4 were not changed", got["said"])
            self.assertEqual(actions.bulk_status("nope")["state"], "unknown")
        # another manager cannot read it
        with run_as("Administrator"):
            self.assertEqual(actions.bulk_status("b1")["state"], "unknown")

    def test_every_tile_filters_the_list(self):
        self._task()
        figs = self._work()["figures"]
        self.assertEqual({k: figs[k]["filter"] for k in ("work_open", "work_late", "work_high",
                                                          "work_reopened", "work_to_check",
                                                          "work_unkept")},
                         {"work_open": "open", "work_late": "late", "work_high": "high",
                          "work_reopened": "sent_back", "work_to_check": "check",
                          "work_unkept": "late"})
        self.assertEqual([figs[k]["label"] for k in ("work_open", "work_late", "work_high", "work_reopened")],
                         ["Still Open", "Late", "High Priority", "Sent Back More Than Once"])
        import pathlib
        js = (pathlib.Path(__file__).resolve().parent.parent / "frontend/src/legacy/work.js").read_text()
        for f in ("open:", "late:", "high:", "sent_back:", "check:"):
            self.assertIn(f, js, f"work.js knows the {f} filter")
        self.assertIn('pendingFilter = f;', js, "Today's tiles hand their filter over")


# --------------------------------------------------------------------------- Business Health
SIX = ("score_deliver", "score_paid", "score_paperwork", "score_approvals", "score_records",
       "score_access")


def _health_figs(control=80, **scores):
    """The seven figures as kpi.get returns them: value, note and state."""
    out = {"control_score": {"value": control, "note": "out of 100: the average",
                             "data_status": {"state": "live"}}}
    for k in SIX:
        v = scores.get(k, 75.0)
        state = "live" if v is not None else scores.get(f"{k}_state", "needs_setup")
        out[k] = {"value": v, "note": "of 10 things", "data_status": {"state": state}}
    return out


class BusinessHealthHistory(TransactionTestCase):
    """The snapshot store behind the eight-week strips and "on last week"
    (command_center/health.py): one per business per day, the latest complete read wins,
    the last one in each ISO week, and the change in whole points."""

    databases = {"default", "aux"}

    def setUp(self):
        from insights.compat import run_as
        self._as = run_as("Administrator")
        self._as.__enter__()
        self.addCleanup(lambda: self._as.__exit__(None, None, None))

    def _rows(self, code="biz"):
        import frappe

        from command_center import health
        return frappe.get_all(health.DOCTYPE, filters={"business_code": code},
                              fields=["name", "day", "control_score", "questions"], order_by="day asc")

    def test_one_snapshot_a_day_and_the_latest_wins(self):
        from command_center import health
        day = dt.date(2026, 11, 16)
        self.assertTrue(health.snapshot("biz", _health_figs(80), today=day))
        self.assertFalse(health.snapshot("biz", _health_figs(80), today=day), "same read: nothing written")
        self.assertTrue(health.snapshot("biz", _health_figs(62, score_deliver=40.0), today=day))
        [row] = self._rows()
        self.assertEqual(row.name, "biz::2026-11-16")
        self.assertEqual(float(row.control_score), 62)
        q = json.loads(row.questions)
        self.assertEqual(set(q), set(SIX))
        self.assertEqual(q["score_deliver"], {"value": 40.0, "state": "live"})
        # a read that found ERPNext away does not replace the day's complete one
        away = _health_figs(70, score_access=None, score_access_state="unreachable")
        self.assertFalse(health.snapshot("biz", away, today=day))
        self.assertEqual(float(self._rows()[0].control_score), 62)
        # a needs-setup question is a real state, kept as it is
        setup = _health_figs(75, score_approvals=None)
        self.assertTrue(health.snapshot("biz", setup, today=day))
        self.assertEqual(json.loads(self._rows()[0].questions)["score_approvals"],
                         {"value": None, "state": "needs_setup"})
        # the next day is its own row; all businesses together are never stored
        health.snapshot("biz", _health_figs(90), today=day + dt.timedelta(days=1))
        self.assertEqual(len(self._rows()), 2)
        self.assertFalse(health.snapshot("__all__", _health_figs(90), today=day))
        self.assertFalse(health.snapshot(None, _health_figs(90), today=day))
        # a screen that showed Control Health alone does not overwrite the day's questions
        health.observe("biz", {"control_score": {"value": 10, "data_status": {"state": "live"}}})
        self.assertNotIn(10.0, [float(r.control_score) for r in self._rows()])

    def test_the_eight_week_series(self):
        from command_center import health
        today = dt.date(2026, 11, 18)                 # a Wednesday, ISO week 47
        for day, score in ((dt.date(2026, 9, 1), 11),  # before the eight weeks: left out
                           (dt.date(2026, 9, 28), 50),  # Monday of week 40, the first shown
                           (dt.date(2026, 10, 12), 55), (dt.date(2026, 10, 17), 58),  # week 42: Saturday's
                           (dt.date(2026, 11, 9), 70),  # last week (46)
                           (dt.date(2026, 11, 16), 80), (dt.date(2026, 11, 18), 85)):  # this week
            health.snapshot("biz", _health_figs(score, score_deliver=float(score)), today=day)
        weeks = health.weeks("biz", today=today)
        self.assertEqual(len(weeks), 8)
        self.assertEqual([w["week"] for w in weeks],
                         [f"2026-W{n}" for n in range(40, 48)])
        self.assertEqual(weeks[0]["start"], "2026-09-28")
        self.assertEqual([w["control_score"] for w in weeks],
                         [50, None, 58, None, None, None, 70, 85])
        self.assertEqual(weeks[2]["day"], "2026-10-17", "the last snapshot of the week")
        self.assertIsNone(weeks[1]["day"], "a week with no snapshot is empty, not filled in")
        self.assertEqual(weeks[1]["questions"], {})
        self.assertEqual(weeks[-1]["questions"]["score_deliver"]["value"], 85.0)
        # pruning by age keeps the weeks shown
        self.assertEqual(health.prune(days=60, today=today), 1)  # only 1 Sep is older than 60 days

    def test_last_week_delta(self):
        # The latest snapshot against the one nearest seven days before it (5 to 9 days),
        # never this ISO week's against last week's: Sunday 15th is two days before
        # Tuesday 17th, not a week (17 Nov 2026).
        from command_center import health
        every = lambda v: _health_figs(v, **{k: float(v) for k in SIX})  # noqa: E731
        today = dt.date(2026, 11, 18)
        health.snapshot("biz", every(70), today=dt.date(2026, 11, 9))
        health.snapshot("biz", every(82), today=dt.date(2026, 11, 10))  # seven days before the 17th
        health.snapshot("biz", every(60), today=dt.date(2026, 11, 15))  # Sunday: two days before
        health.snapshot("biz", every(85), today=dt.date(2026, 11, 17))
        got = health.history("biz", today=today)
        self.assertEqual(got["last_week"], {"week": "2026-W46", "day": "2026-11-10", "control_score": 82})
        self.assertEqual(got["delta"], 3)
        self.assertEqual(got["delta_questions"], {"questions": 6, "of": 6})
        health.snapshot("biz", every(79), today=today)                  # the 10th is eight before
        self.assertEqual(health.history("biz", today=today)["delta"], -3)
        # no score stored last week: no delta, and no last week to show
        fresh = health.history("other", today=today)
        self.assertIsNone(fresh["last_week"])
        self.assertIsNone(fresh["delta"])
        self.assertEqual(len(fresh["weeks"]), 8)
        self.assertIsNone(health.compare({"score_paid": 80.0}, {"score_deliver": 70.0}))


class BusinessHealthScreen(TransactionTestCase):
    """The screen's figures say what they were counted from, with the counts the figures
    carry, and each read of them keeps today's snapshot; scores show as percentages."""

    databases = {"default", "aux"}

    def _legacy(self, name):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent / "frontend" / "src" / "legacy" / name).read_text()

    def test_counted_from_uses_the_real_counts_and_the_read_is_kept(self):
        from command_center import health, install
        from command_center.api import ingest
        from insights.compat import run_as

        Group.objects.get_or_create(name="Insights Dashboard Manager")
        fake = FakeERPNext()
        from django.conf import settings
        from cryptography.fernet import Fernet
        settings.CONFIG.setdefault("encryption_key", Fernet.generate_key().decode())
        up = [mock.patch("requests.get", fake("GET")), mock.patch("requests.post", fake("POST")),
              mock.patch("time.sleep", lambda s: None)]
        for p in up:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in up])
        with run_as("Administrator"):
            install.register_business("Test Medical Ltd", "https://erp.test", "key", "s3cret")
            ingest.run_all(full=True)
        U = get_user_model()
        m = U.objects.create_user("boss@test.com", "boss@test.com", "a-long-test-pass-9")
        m.groups.add(Group.objects.get(name="Insights Dashboard Manager"))
        c = Client()
        self.assertTrue(c.login(username="boss@test.com", password="a-long-test-pass-9"))

        def post(method, **args):
            r = c.post(f"/api/method/{method}", json.dumps(args), content_type="application/json")
            self.assertEqual(r.status_code, 200, f"{method}: {r.content[:300]!r}")
            return r.json()["message"]

        code = "test_medical_ltd"
        keys = list(SIX) + ["control_score"]
        got = post("command_center.api.kpi.get", keys=keys, business_code=code)
        self.assertEqual(set(got), set(keys), "the parts the counts need are not handed back")
        parts = post("command_center.api.kpi.get", keys=["stock_lines_promised", "invoices_written"],
                     business_code=code)
        expect = {"score_deliver": parts["stock_lines_promised"]["value"],
                  "score_paperwork": parts["invoices_written"]["value"],
                  "score_records": got["score_records"].get("counted")}
        scored = 0
        for key in SIX:
            fig, text = got[key], got[key].get("counted_from")
            self.assertTrue(text and text.endswith("in ERPNext"), f"{key}: {text!r}")
            if fig["value"] is None or key == "score_paid":
                # nothing to count over, or an amount rather than a count: no number at all
                self.assertTrue(text.startswith("read from "), f"{key}: {text!r}")
                self.assertNotRegex(text, r"\d", f"{key} invents a count: {text!r}")
                continue
            scored += 1
            n = expect.get(key, fig.get("counted"))
            self.assertTrue(n, f"{key} carries no count")
            self.assertIn(f"counted from {int(n):,} ", text)
            # the same count the figure's own note states
            self.assertIn(f"{int(n):,}", fig["note"], f"{key}: {text!r} vs {fig['note']!r}")
        self.assertGreaterEqual(scored, 3, "the fake business scores the facts' questions")
        self.assertEqual(got["score_access"]["note"], "no active accounts")
        self.assertEqual(got["score_access"]["counted_from"],
                         "read from the user accounts and their roles in ERPNext")
        # the read just shown is today's snapshot, and the screen's history has it
        with run_as("Administrator"):
            rows = frappe_rows(health.DOCTYPE, code)
        self.assertEqual(len(rows), 1)
        self.assertEqual(float(rows[0]["control_score"]), got["control_score"]["value"])
        post("command_center.api.kpi.get", keys=keys, business_code=code)
        with run_as("Administrator"):
            self.assertEqual(len(frappe_rows(health.DOCTYPE, code)), 1, "one snapshot a day")
        h = post("command_center.api.health.history", business_code=code)
        self.assertEqual(len(h["weeks"]), 8)
        self.assertEqual(h["weeks"][-1]["control_score"], got["control_score"]["value"])
        self.assertIsNone(h["last_week"])
        for key in SIX:
            self.assertIn(key, h["weeks"][-1]["questions"])

    def test_scores_show_as_percentages(self):
        home = self._legacy("home.js")
        page = json.loads(self._legacy("views.json"))["health"]
        self.assertNotIn("/100", home, "a score is shown as a bare number out of 100")
        self.assertNotIn("/100", page)
        # Business Health's ring and each finding's "now", and Home's gauge, carry a % sign
        self.assertRegex(home, r'head\.append\(el\("span", null, String\(score\)\), el\("small", null, "%"\)\)')
        self.assertRegex(home, r'now\.append\(el\("span", null, String\(s\.score\)\), el\("small", null, "%"\)\)')
        self.assertRegex(home, r'mid\.append\(el\("b", null, String\(score\)\), el\("small", null, "%"\)\)')
        self.assertIn(r'replace(/^out of 100:\s*/i, "")', home, "the control note's 'out of 100' is dropped")
        # the check can fail
        self.assertRegex('<small>/100</small>', r"/100")

    def test_parity_nothing_lost(self):
        """Everything Business Health had before the redesign (f59597c) is still there."""
        failures = health_parity(self._legacy)
        self.assertEqual(failures, [], "\n".join(failures))
        # the check can fail: the page without its loads panel is caught
        broken = lambda name: (self._legacy(name).replace('id=\\"loads-refresh\\"', 'id=\\"x\\"')
                               if name == "views.json" else self._legacy(name))
        self.assertTrue(any("loads-refresh" in f for f in health_parity(broken)))


def frappe_rows(doctype, code):
    import frappe
    return frappe.get_all(doctype, filters={"business_code": code}, fields=["name", "control_score"])


# The inventory of Business Health before the redesign, each with where it must still be.
HEALTH_INVENTORY = (
    ("views.json", "<h3>Business Health</h3>", "the heading, as the sidebar says it"),
    ("views.json", '<h3>Business Health</h3>\n<div class="when"></div>',
     "the line under the heading (its caption removed in the 17 Nov 2026 wording review)"),
    ("views.json", 'id="hh-score"', "Control Health's figure"),
    ("views.json", 'id="hh-trend"', "Control Health's note"),
    ("views.json", 'id="hh-say"', "the sentence: what is going badly"),
    ("views.json", "This is not a score about the software.", "the note on what the score is"),
    ("views.json", "It measures whether the records the business runs on can be trusted this week.",
     "the note on what the score is"),
    ("views.json", "Can we deliver what we sold?", "question 1"),
    ("views.json", "Are we getting paid?", "question 2"),
    ("views.json", "Is the paperwork finished?", "question 3"),
    ("views.json", "Were the right people asked?", "question 4"),
    ("views.json", "Are our records clean?", "question 5"),
    ("views.json", "Who can see what?", "question 6"),
    ("views.json", ">Overview</button>", "the Overview tab"),
    ("views.json", ">Detail</button>", "the Detail tab"),
    ("views.json", 'id="loads"', "the loads panel"),
    ("views.json", "Data Loads from ERPNext", "the loads panel's heading"),
    ("views.json", 'id="loads-refresh"', "Refresh Now"),
    ("views.json", 'id="loads-facts"', "when each kind of record was last read"),
    ("views.json", 'id="loads-more"', "Show the load history"),
    ("views.json", 'id="loads-hist"', "the load history"),
    ("views.json", "Open Alerts, Largest First", "the alerts' heading"),
    ("views.json", 'class="alert-live-list"', "the alert list"),
    ("views.json", 'id="hh-ask"', "What you would be asked first"),
    ("views.json", "What You Would Be Asked First", "its heading"),
    ("home.js", 'score_deliver", "Delivering what we sold", "Can we deliver what we sold?"',
     "the six questions' figures, unchanged"),
    ("home.js", "export function renderHealthTiles", "the renderer"),
    ("home.js", "GUIDE_STATES.has(state) ? guideWords(state)", "needs setup and no access"),
    ("home.js", 'state === "unreachable" ? WAITING.line', "waiting for ERPNext (was can't reach)"),
    ("home.js", "Could not be read just now", "not read"),
    ("home.js", "Nothing to score yet", "not scored"),
    ("home.js", "hasGuide(f) && openDrawer", "a row opens only its guide"),
    ("home.js", "guideDrawer(q, f.data_status.guide)", "the guide a question opens"),
    ("home.js", "Not enough is recorded yet to score any of the six questions.", "nothing scored"),
    ("home.js", "going badly", "the sentence"),
    ("home.js", "Number(r.f.value) < 60", "going badly is under 60, as before"),
    ("home.js", 'if (score >= 80) return { key: "ok", word: "Healthy"', "the bands, as the tones"),
    ("home.js", 'if (score >= 60) return { key: "med", word: "Watch"', "the bands, as the tones"),
    ("home.js", "One stated ratio: ", "each question's ratio, stated"),
    ("home.js", "How It Is Scored", "Home's gauge explains itself"),
    ("core.js", "function askFirst(root, alerts)", "What you would be asked first, filled"),
    ("core.js", 'root.querySelector("#hh-ask")', "What you would be asked first, filled"),
    ("loads.js", 'panel.querySelector("#loads-facts")', "the loads panel, filled"),
    ("hydrate.js", 'health: ["score_paid", "score_deliver", "score_paperwork", "score_approvals", '
                   '"score_records",\n           "score_access", "control_score"]',
     "the seven figures Business Health asks for"),
)


def health_parity(read) -> list:
    """What of HEALTH_INVENTORY is missing: '<file>: <text> (<what>)' for each."""
    views = json.loads(read("views.json"))
    texts = {"views.json": json.dumps(views["health"]) + views["health"]}
    out = []
    for name, text, what in HEALTH_INVENTORY:
        src = texts.get(name)
        if src is None:
            src = texts[name] = read(name)
        if text not in src:
            out.append(f"{name}: {text!r} is gone ({what})")
    return out


class ApprovalsSkipFinishedDocuments(SimpleTestCase):
    """A document whose only step left is Cancel is finished, not waiting on anyone.

    Gigmann, 16 Nov 2026: Payment Entry ACC-PAY-2024-00051 was Approved and submitted,
    and its workflow's only way on from Approved is Cancel -> Cancelled. Samuel holds a
    role that may cancel, so it sat in his "Awaiting you" as if a decision were due.
    """

    WF = {"name": "PE WF", "document_type": "Payment Entry", "workflow_state_field": "workflow_state"}
    TRANSITIONS = [
        {"state": "Pending DIR Approval", "allowed": "DIR", "action": "Approve",
         "next_state": "Approved"},
        {"state": "Pending DIR Approval", "allowed": "DIR", "action": "Reject",
         "next_state": "Rejected"},
        {"state": "Approved", "allowed": "DIR", "action": "Cancel", "next_state": "Cancelled"},
    ]
    STATES = {"Pending DIR Approval": "0", "Approved": "1", "Rejected": "0", "Cancelled": "2"}
    DOCS = [
        {"name": "ACC-PAY-2024-00051", "owner": "a@x", "creation": "2024-04-16",
         "modified": "2024-04-16", "docstatus": 1, "workflow_state": "Approved"},
        {"name": "ACC-PAY-2026-00010", "owner": "a@x", "creation": "2026-11-10",
         "modified": "2026-11-10", "docstatus": 0, "workflow_state": "Pending DIR Approval"},
    ]

    def _src(self, states=STATES):
        case = self

        class Src:
            listed = []

            def roles(self, user): return {"DIR"}
            def workflows(self): return [case.WF]
            def transitions(self, wf): return case.TRANSITIONS
            def states(self, wf): return states
            def fields(self, doctype): return {"paid_amount"}, None

            def list(self, doctype, filters=None, **kw):
                Src.listed.append(filters)
                wanted = set(filters["workflow_state"][1])
                return [d for d in case.DOCS if d["workflow_state"] in wanted]

            def actions(self, doctype, row):
                return [(t["action"], t["next_state"]) for t in case.TRANSITIONS
                        if t["state"] == row["workflow_state"]]

            def fullname(self, user): return user
            def url(self, doctype, name): return f"/app/payment-entry/{name}"
        return Src()

    def test_approved_document_with_only_cancel_left_is_not_waiting(self):
        from command_center.api import work
        src = self._src()
        got = work._approvals("samuel@x", src)
        self.assertEqual([a["name"] for a in got], ["ACC-PAY-2026-00010"])
        self.assertEqual(got[0]["actions"], ["Approve", "Reject"])
        # The finished state is not even asked for.
        self.assertNotIn("Approved", src.listed[0]["workflow_state"][1])

    def test_without_the_states_cancel_is_still_recognised_by_name(self):
        from command_center.api import work
        got = work._approvals("samuel@x", self._src(states={}))
        self.assertEqual([a["name"] for a in got], ["ACC-PAY-2026-00010"])

    # The rule is the plain cancellation only (17 Nov 2026): the action named Cancel that
    # leads to a cancelled state. A step to Document Status 2 under another name is a
    # decision, and so is a Cancel that leads anywhere else.
    def _make(self, transitions, states, docs, roles=frozenset({"DIR"})):
        case = self

        class Src:
            listed = []

            def roles(self, user): return set(roles) if roles is not None else None
            def workflows(self): return [case.WF]
            def transitions(self, wf): return transitions
            def states(self, wf): return states
            def fields(self, doctype): return {"paid_amount"}, None

            def list(self, doctype, filters=None, limit=None, **kw):
                Src.listed.append((filters, limit))
                wanted = set(filters["workflow_state"][1])
                return [d for d in docs if d["workflow_state"] in wanted][:limit]

            def actions(self, doctype, row):
                return [(t["action"], t["next_state"]) for t in transitions
                        if t["state"] == row["workflow_state"]
                        and (roles is None or t["allowed"] in roles)]

            def fullname(self, user): return user
            def url(self, doctype, name): return f"/app/x/{name}"
        return Src()

    @staticmethod
    def _doc(name, state, docstatus):
        return {"name": name, "owner": "a@x", "creation": "2026-11-01", "modified": "2026-11-01",
                "docstatus": docstatus, "workflow_state": state}

    def test_reject_to_a_cancelled_state_is_a_decision(self):
        from command_center.api import work
        src = self._make(
            [{"state": "Pending Final", "allowed": "DIR", "action": "Approve", "next_state": "Final"},
             {"state": "Pending Final", "allowed": "DIR", "action": "Reject", "next_state": "Rejected"}],
            {"Pending Final": "1", "Final": "1", "Rejected": "2"},
            [self._doc("PE-1", "Pending Final", 1)])
        got = work._approvals("samuel@x", src)
        self.assertEqual([(a["name"], a["actions"]) for a in got], [("PE-1", ["Approve", "Reject"])])

    def test_a_cancellation_request_is_waiting(self):
        from command_center.api import work
        src = self._make(
            [{"state": "Cancel Requested", "allowed": "DIR", "action": "Approve Cancellation",
              "next_state": "Cancelled"}],
            {"Cancel Requested": "1", "Cancelled": "2"},
            [self._doc("PE-2", "Cancel Requested", 1)])
        got = work._approvals("samuel@x", src)
        self.assertEqual([(a["name"], a["actions"]) for a in got],
                         [("PE-2", ["Approve Cancellation"])])
        self.assertIn("Cancel Requested", src.listed[0][0]["workflow_state"][1])

    def test_cancel_to_a_draft_state_is_a_decision(self):
        from command_center.api import work
        transitions = [{"state": "Draft", "allowed": "DIR", "action": "Cancel", "next_state": "Withdrawn"}]
        docs = [self._doc("PE-3", "Draft", 0)]
        for states in ({"Draft": "0", "Withdrawn": "0"}, {}):
            got = work._approvals("samuel@x", self._make(transitions, states, docs))
            self.assertEqual([(a["name"], a["actions"]) for a in got], [("PE-3", ["Cancel"])],
                             f"states known: {bool(states)}")

    def test_without_the_states_only_a_submitted_documents_cancel_is_finished(self):
        from command_center.api import work
        transitions = [{"state": "Approved", "allowed": "DIR", "action": "Cancel", "next_state": "Cancelled"},
                       {"state": "Draft", "allowed": "DIR", "action": "Cancel", "next_state": "Cancelled"}]
        docs = [self._doc("PE-4", "Approved", 1), self._doc("PE-5", "Draft", 0)]
        got = work._approvals("samuel@x", self._make(transitions, {}, docs))
        self.assertEqual([a["name"] for a in got], ["PE-5"])

    def test_a_step_allowed_to_all_is_this_persons(self):
        """Has Role lists only the roles given by hand; ERPNext also gives every user All
        and Guest (and Desk User on v15/v16), so a step allowed to All is theirs."""
        from command_center.api import work

        class Conn:
            code = "X"

            def get_list(self, doctype, filters=None, fields=None, **kw):
                if doctype == "Has Role":
                    return [{"role": "Accounts User"}]
                if doctype == "User":
                    return [{"user_type": "System User"}]
                return []
        roles = work._Remote(Conn()).roles("samuel@x")
        self.assertTrue({"Accounts User", "All", "Guest", "Desk User"} <= roles)
        src = self._make([{"state": "Pending", "allowed": "All", "action": "Approve",
                           "next_state": "Approved"}], {"Pending": "0", "Approved": "1"},
                         [self._doc("PE-6", "Pending", 0)], roles=roles)
        self.assertEqual([a["name"] for a in work._approvals("samuel@x", src)], ["PE-6"])
        self.assertIsNone(work._Remote(Conn()).roles("Administrator"), "every role")

    def test_a_capped_queue_says_so(self):
        from command_center.api import work
        docs = [self._doc(f"PE-{i}", "Pending", 0) for i in range(3)]
        src = self._make([{"state": "Pending", "allowed": "DIR", "action": "Approve",
                           "next_state": "Approved"}], {"Pending": "0", "Approved": "1"}, docs)
        with mock.patch.object(work, "APPROVALS_CAP", 2):
            got = work._approvals("samuel@x", src)
        self.assertEqual(len(got), 2)
        self.assertTrue(got.capped)
        self.assertEqual(got.capped_in, ("Payment Entry",))
        self.assertEqual(src.listed[0][1], 3, "one more than the cap is asked for, to know")

    def test_a_card_that_has_moved_on_is_refused_before_anything_is_sent(self):
        import types
        from command_center.connectors.base import DocumentChanged, check_unchanged
        from command_center.connectors.remote import RemoteConnector
        biz = types.SimpleNamespace(business_code="X", business_name="X Ltd", currency="GHS",
                                    site_url="https://x.test", name="X")
        conn = RemoteConnector(biz, acting_user="m@x")
        sent = []
        conn.get_doc = lambda dt_, name: {"name": name, "approval_status": "Pending L2",
                                          "modified": "2026-11-17 09:00:00"}
        conn._call = lambda method, params=None, **k: sent.append(method) or {}
        with self.assertRaises(DocumentChanged) as cm:
            conn.apply_workflow("Purchase Order", "PO-1", "Approve",
                                expected={"field": "approval_status", "state": "Pending L1"})
        self.assertEqual(cm.exception.state, "Pending L2")
        self.assertEqual(sent, [])
        conn.apply_workflow("Purchase Order", "PO-1", "Approve",
                            expected={"field": "approval_status", "state": "Pending L2",
                                      "modified": "2026-11-17 09:00:00.000000"})
        self.assertEqual(sent, ["frappe.model.workflow.apply_workflow"],
                         "the same moment, written two ways, is the same")
        check_unchanged({"workflow_state": "A"}, None)   # nothing to compare: allowed


# --------------------------------------------------------------------------- Executive Summary
class _WorkSrc:
    """A business's ERPNext as api/work.py reads it, for Waiting On You: one document
    waiting at a workflow step this person may take, and the To-Dos they handed out --
    one open and past its date, one done and not yet reviewed, one done and accepted."""

    ME = "boss@erp.test"

    def __init__(self):
        late = str(TODAY - dt.timedelta(days=4))
        self.todos = [
            {"name": "TD-1", "status": "Open", "date": late, "allocated_to": "ama@test",
             "assigned_by": self.ME, "description": "Chase the payment", "_user_tags": "",
             "modified": str(TODAY), "creation": str(TODAY)},
            {"name": "TD-2", "status": "Closed", "date": None, "allocated_to": "kofi@test",
             "assigned_by": self.ME, "description": "Count the stock", "_user_tags": "",
             "modified": str(TODAY), "creation": str(TODAY)},
            {"name": "TD-3", "status": "Closed", "date": None, "allocated_to": "kofi@test",
             "assigned_by": self.ME, "description": "Done and accepted", "_user_tags": ",Accepted",
             "modified": str(TODAY), "creation": str(TODAY)},
        ]

    def me(self): return self.ME
    def site(self): return "https://erp.test"
    def roles(self, user): return {"DIR"}
    def currency(self, code): return "GHS"
    def workflows(self): return [{"name": "PO WF", "document_type": "Purchase Order",
                                  "workflow_state_field": "workflow_state"}]
    def transitions(self, wf): return [{"state": "Pending", "allowed": "DIR", "action": "Approve",
                                        "next_state": "Approved"}]
    def states(self, wf): return {"Pending": "0", "Approved": "1"}
    def fields(self, doctype): return {"base_grand_total"}, None
    def actions(self, doctype, row): return [("Approve", "Approved")]
    def fullname(self, user): return user
    def url(self, doctype, name): return f"https://erp.test/app/{doctype}/{name}"

    def list(self, doctype, filters=None, fields=None, **kw):
        if doctype == "Purchase Order":
            return [{"name": "PO-9", "owner": "a@test", "creation": str(TODAY), "modified": str(TODAY),
                     "docstatus": 0, "workflow_state": "Pending", "base_grand_total": 1200}]
        if doctype == "Comment":
            return []
        rows = []
        for t in self.todos:
            ok = True
            for k, rule in (filters or {}).items():
                v = t.get(k)
                if isinstance(rule, list):
                    op, val = rule
                    ok = ok and {"!=": v != val, ">=": str(v or "") >= str(val)}.get(op, True)
                else:
                    ok = ok and v == rule
            if ok:
                rows.append(t)
        return rows


class ExecutiveSummary(TransactionTestCase):
    """The memo at the top of the Executive Summary (command_center/summary.py): changes
    only where the history exists; the short version checked figure by figure against what
    it was given, with the worked-out paragraph in its place when it fails, written once a
    day per business and metered as the daily AI review's tokens (not counted as a review,
    a question or a report); Going Well and Waiting On You from the business's own data;
    and nothing the screen had before is lost."""

    databases = {"default", "aux"}
    setUp_settings = SettingsPage.setUp
    setUp_recs = Recommendations.setUp
    tearDown = SettingsPage.tearDown
    _fact = Recommendations._fact
    _rich = Recommendations._rich
    _live = Recommendations._live
    _claude = AdaptiveRecommendations._claude

    def setUp(self):
        self.setUp_recs()
        # the crafted facts are loaded, as a load would leave them (a figure from facts
        # never loaded is not shown as one)
        import uuid
        from command_center.facts.schema import FACTS
        from insights.core.models import CommandCenterIngestState as S
        for fact in FACTS:
            S.objects.create(name=uuid.uuid4().hex, fact=fact, business_code=REC_CODE, status="OK",
                             as_of_date=TODAY, last_run=dt.datetime.now().replace(microsecond=0))

    def _memo(self, code=REC_CODE):
        from command_center import summary
        from insights.compat import run_as
        with run_as("Administrator"):
            return summary.memo(code)

    def _write(self, code=REC_CODE):
        from command_center import summary
        from insights.compat import run_as
        with run_as("Administrator"):
            return summary.write(code)

    @staticmethod
    def _vital(memo, key):
        return next(v for v in memo["vitals"] if v["key"] == key)

    # ------------------------------------------------------------------ the vital signs
    def test_changes_appear_only_when_the_history_exists(self):
        from command_center import health, summary
        from insights.compat import run_as
        first = self._memo()
        self.assertEqual([v["key"] for v in first["vitals"]],
                         ["cash_in_month", "ar_total", "ap_total", "stock_value", "control_score"])
        self.assertEqual(self._vital(first, "ar_total")["label"], "Accounts Receivable")
        ar = self._vital(first, "ar_total")
        self.assertTrue(ar["shown"])
        self.assertEqual(ar["figure"]["value"], 150000)          # the card's own figure
        self.assertEqual(ar["change"], {"kind": "pending", "text": "Change from next week"})
        self.assertEqual(self._vital(first, "ap_total")["change"]["text"], "Change from next week")
        ctrl = self._vital(first, "control_score")
        if ctrl["shown"]:
            self.assertEqual(ctrl["change"]["text"], "Change from next week")
        # reading the memo kept today's vital signs, and nothing from a week ago is made up
        with run_as("Administrator"):
            self.assertEqual(health.week_ago(REC_CODE)["readings"], {})
            got = frappe_vitals(REC_CODE, TODAY)
        self.assertEqual(got["ar_total"]["value"], 150000)
        # a reading about a week ago: the change is real, worked out from it
        with run_as("Administrator"):
            health.record_vitals(REC_CODE, {"ar_total": {"value": 100000, "data_status": {"state": "live"}},
                                            "stock_value": {"value": None, "data_status": {"state": "live"}},
                                            "ap_total": {"value": 9, "data_status": {"state": "not_loaded"}}},
                                 today=TODAY - dt.timedelta(days=7))
            # only one older than nine days for stock: not last week's
            health.record_vitals(REC_CODE, {"stock_value": {"value": 5, "data_status": {"state": "live"}}},
                                 today=TODAY - dt.timedelta(days=20))
        again = self._memo()
        ch = self._vital(again, "ar_total")["change"]
        self.assertEqual((ch["kind"], ch["dir"], ch["amount"]), ("week", "up", 50000.0))
        self.assertEqual(ch["text"], "▲ GHS 50.00k on last week")
        self.assertEqual(ch["tone"], "bad", "more owed to us is not good news")
        self.assertEqual(ch["base_day"], str(TODAY - dt.timedelta(days=7)))
        self.assertEqual(self._vital(again, "ap_total")["change"]["text"], "No reading kept from last week",
                         "a figure not read that day is not kept")
        if self._vital(again, "stock_value")["shown"]:
            self.assertEqual(self._vital(again, "stock_value")["change"]["text"],
                             "No reading kept from last week")
        # the nearest to seven days wins, between five and nine
        with run_as("Administrator"):
            health.record_vitals(REC_CODE, {"ar_total": {"value": 140000, "data_status": {"state": "live"}}},
                                 today=TODAY - dt.timedelta(days=6))
            self.assertEqual(health.week_ago(REC_CODE)["readings"]["ar_total"]["value"], 100000)
        # Overall Business Health: against last week's stored score, in whole points
        figs = {"control_score": {"value": 85, "data_status": {"state": "live"}}}
        self.assertEqual(summary.health_change(REC_CODE, figs["control_score"], {"kept": True, "delta": 3}),
                         {"kind": "week", "dir": "up", "points": 3, "base_day": None,
                          "text": "▲ 3 on last week"})
        self.assertEqual(summary.health_change(REC_CODE, figs["control_score"], {"kept": True, "delta": None})["text"],
                         "Change from next week")
        self.assertIsNone(summary.health_change(REC_CODE, {"value": None}, {"kept": True, "delta": 3}))
        # all businesses together: nothing is kept for them, so nothing is compared
        self.assertEqual(summary.week_change("__all__", "ar_total", ar["figure"], {"readings": {}})["text"],
                         "Week on week is kept for each business")

    def test_a_day_of_vital_signs_never_empties_a_week_of_business_health(self):
        from command_center import health
        from insights.compat import run_as
        monday = TODAY - dt.timedelta(days=TODAY.weekday())
        with run_as("Administrator"):
            health.snapshot("biz", _health_figs(64), today=monday)
            # later the same week only the vital signs were read
            health.record_vitals("biz", {"ar_total": {"value": 10, "data_status": {"state": "live"}}},
                                 today=monday + dt.timedelta(days=1))
            self.assertEqual(health.weeks("biz", today=monday + dt.timedelta(days=1))[-1]["control_score"], 64)
            # a vitals-only day still takes the day's Business Health when it comes, even a
            # read with a question away (there is no complete read of that day to protect)
            away = _health_figs(70, score_access=None, score_access_state="unreachable")
            self.assertTrue(health.snapshot("biz", away, today=monday + dt.timedelta(days=1)))
            self.assertEqual(health.weeks("biz", today=monday + dt.timedelta(days=1))[-1]["control_score"], 70)
            self.assertEqual(frappe_vitals("biz", monday + dt.timedelta(days=1))["ar_total"]["value"], 10)

    def test_money_in_compares_only_the_same_figure(self):
        from command_center import summary
        from command_center.ask import tools
        fig = {"key": "cash_in_month", "value": 15100.0, "unit": "currency", "currency": "GHS",
               "period": {"label": "October 2026"}, "data_status": {"state": "live"}}
        same = {"current": {"period": "October 2026", "value": 15100.0},
                "earlier": {"period": "September 2026", "value": 39737.0}, "change_pct": -62.0}
        with mock.patch.object(tools, "compare_periods", lambda **kw: same):
            ch = summary.money_change("biz", fig)
        self.assertEqual((ch["kind"], ch["dir"], ch["text"]), ("month", "down", "▼ 62% on Sep"))
        for other in ({**same, "current": {"period": "September 2026", "value": 15100.0}},
                      {**same, "current": {"period": "October 2026", "value": 999.0}},
                      {**same, "change_pct": None}):
            with mock.patch.object(tools, "compare_periods", lambda **kw: other):
                self.assertIsNone(summary.money_change("biz", fig), other)

        def refuse(**kw):
            raise tools.ToolError("no dated records")
        with mock.patch.object(tools, "compare_periods", refuse):
            self.assertIsNone(summary.money_change("biz", fig))

    # ------------------------------------------------------------------ the short version
    def _good_paragraph(self, memo):
        from command_center import summary
        from insights.compat import run_as
        with run_as("Administrator"):
            comp = summary._compose(REC_CODE)
        text, data = comp["_given"]
        ar = next(x for x in data["figures"] if x["key"] == "ar_total")
        para = (f"Customers owe {ar['text']} by the ledger, so collecting it is the week's work. "
                f"The first decision is the one at the top of the list below.")
        self.assertIsNone(summary.check(para, text, data), "a paragraph from the figures passes")
        return para, text, data

    def test_a_paragraph_with_a_number_not_given_is_rejected_and_the_fallback_used(self):
        from command_center import summary
        from insights.core.models import UsageEvent
        fake = self._claude([])
        para, text, data = self._good_paragraph(self._memo())
        # the check itself: a number not among the figures is caught, rounding is not
        self.assertIn("999999", summary.check(para + " Write off GHS 999,999.", text, data))
        ar = next(x for x in data["figures"] if x["key"] == "ar_total")["value"]
        self.assertIsNone(summary.check(f"Customers owe GHS {ar / 1000:.0f}k.", text, data))
        self.assertIsNotNone(summary.check("- a list\n- of points", text, data))
        # the fallback is built from the same figures and passes the same check
        fb = summary.fallback(data)
        self.assertIsNone(summary.check(fb, text, data), fb)
        self.assertIn(next(x for x in data["figures"] if x["key"] == "ar_total")["text"], fb)
        first = self._memo()["short"]
        self.assertEqual((first["source"], first["pending"]), ("fallback", True),
                         "the page shows the fallback at once and asks for the AI's")
        # the AI invents a figure: not used; the fallback stays, the reason is said
        fake.replies.append(_Reply(text=para + " That is GHS 4,444,444 at risk.", usage=(900, 120, 0, 0)))
        got = self._write()
        self.assertEqual(got["source"], "fallback")
        self.assertEqual(got["text"], fb)
        self.assertIn("figure check", got["why"])
        self.assertEqual(len(fake.sent), 1)
        body = fake.sent[0]
        self.assertIn("cache_control", body["system"][0])
        self.assertIn("Use only the numbers given below", body["system"][0]["text"])
        self.assertNotIn(str(TODAY.year), body["system"][0]["text"])  # the fixed part never changes
        # metered as the AI review's tokens, with its cost, counted as nothing
        [ev] = UsageEvent.objects.filter(note="Executive Summary")
        self.assertEqual((ev.meter, ev.quantity, ev.input_tokens, ev.output_tokens, ev.outcome),
                         ("ai_review", 0, 900, 120, "failed"))
        self.assertFalse(UsageEvent.objects.filter(meter__in=["ai_questions", "ai_reports",
                                                              "daily_briefs"]).exists())
        # not asked again at once: the next try waits an hour
        self.assertFalse(self._memo()["short"]["pending"])
        self.assertEqual(self._write()["source"], "fallback")
        self.assertEqual(len(fake.sent), 1)
        # an hour on, a paragraph that keeps to the figures is used
        st = summary._get(REC_CODE)
        st["last_try"] = str(dt.datetime.now() - dt.timedelta(hours=2))[:19]
        summary._put(REC_CODE, st)
        fake.replies.append(_Reply(text=para, usage=(800, 90, 0, 0)))
        got = self._write()
        self.assertEqual((got["source"], got["text"]), ("ai", para))
        ok = UsageEvent.objects.filter(note="Executive Summary").order_by("id").last()
        self.assertEqual((ok.meter, ok.quantity, ok.outcome, ok.input_tokens), ("ai_review", 0, "ok", 800))

    def test_one_paragraph_a_day_per_business(self):
        from command_center import summary
        fake = self._claude([])
        para, _t, _d = self._good_paragraph(self._memo())
        fake.replies.append(_Reply(text=para))
        self.assertEqual(self._write()["source"], "ai")
        self.assertEqual(self._write()["text"], para)
        self.assertEqual(self._memo()["short"], {"text": para, "source": "ai", "model": summary._get(REC_CODE)["model"],
                                                 "at": summary._get(REC_CODE)["at"], "pending": False})
        self.assertEqual(len(fake.sent), 1, "kept for the day: asked once")
        # kept for this business only: another business is its own
        self.assertEqual(summary._get("another"), {})
        # the next day it is written again
        with mock.patch("command_center.summary.today", lambda: str(TODAY + dt.timedelta(days=1))):
            nxt = self._memo()["short"]
            self.assertEqual((nxt["source"], nxt["pending"]), ("fallback", True))
            fake.replies.append(_Reply(text=para))
            self.assertEqual(self._write()["source"], "ai")
        self.assertEqual(len(fake.sent), 2)
        # a kept paragraph the figures no longer bear out is not shown
        st = summary._get(REC_CODE)
        st.update(date=str(TODAY), text="Customers owe GHS 7,777,777.")
        summary._put(REC_CODE, st)
        shown = self._memo()["short"]
        self.assertEqual(shown["source"], "fallback")
        self.assertIn("figures have changed", shown["why"])
        # no AI set up: the fallback, nothing asked, and it says why
        import frappe
        frappe.conf.pop("command_center_anthropic_key", None)
        with mock.patch("command_center.ask.llm.provider", lambda: "gemini"):
            summary._put(REC_CODE, {})
            off = self._memo()["short"]
            self.assertEqual((off["source"], off["pending"]), ("fallback", False))
            self.assertIn("not set up", off["why"])
            self.assertEqual(self._write()["source"], "fallback")
        self.assertEqual(len(fake.sent), 2)
        # all businesses together: the AI writes one business at a time
        self.assertIn("one business at a time", self._memo("__all__")["short"]["why"])

    # ------------------------------------------------------------------ the lists
    def test_going_well_and_waiting_on_you_come_from_real_data(self):
        from command_center import health, summary
        from command_center.api import alerts, kpi, recommend, work
        from command_center.kpi.live_governance import QUESTIONS
        from insights.compat import run_as
        memo = self._memo()
        with run_as("Administrator"):
            figs = kpi.figures(list(summary.FIGURE_KEYS), REC_CODE)
            recs = recommend.current(REC_CODE)["recommendations"]
            open_ = alerts.open_alerts(REC_CODE)["alerts"]
        expect = [{"key": k, "question": q, "score": round(figs[k]["value"]),
                   "text": f"{round(figs[k]['value'])}% {figs[k]['note']}"}
                  for k, q in QUESTIONS if summary._shown(figs.get(k)) and figs[k]["value"] >= 80]
        self.assertTrue(expect, "the crafted business has questions scoring Healthy")
        self.assertEqual(memo["going_well"], expect)
        self.assertEqual(memo["nothing_well"], "Nothing to report as going well yet")
        for w in memo["going_well"]:
            self.assertTrue(w["text"].endswith(figs[w["key"]]["note"]), "worded from its own note")
        # below 80 is not going well, whatever the note says
        low = {k: {"value": 79.9, "note": "of 5 things", "data_status": {"state": "live"}} for k, _q in QUESTIONS}
        self.assertEqual(summary.going_well(low, {"delta": None}), [])
        # Overall Business Health's rise on last week, when it rose
        rose = summary.going_well({**low, "control_score": {"value": 80, "data_status": {"state": "live"}}},
                                  {"delta": 4})
        self.assertEqual(rose, [{"key": "control_score", "question": "Overall Business Health",
                                 "text": "Overall Business Health up 4 on last week"}])
        self.assertEqual(summary.going_well(low, {"delta": -2}), [])
        # decisions and risks are the lists below, in their order
        self.assertEqual([d["name"] for d in memo["decisions"]], [r["name"] for r in recs[:3]])
        self.assertEqual([d["owner"] for d in memo["decisions"]], [r["owner_role"] for r in recs[:3]])
        self.assertEqual([r["name"] for r in memo["risks"]], [a["name"] for a in open_[:3]])
        self.assertTrue(all(r["severity_word"] for r in memo["risks"]))
        self.assertIn("Test Medical Ltd", memo["header"]["for"])
        self.assertTrue(memo["header"]["dateline"].startswith(f"Week to {TODAY.strftime('%A')} {TODAY.day} "))
        self.assertEqual(self._memo("__all__")["header"]["for"].split(" · ")[0],
                         "For Administrator, all businesses (Test Medical Ltd)")
        # Waiting On You, through the endpoint: no key of their own linked, the guide's words
        r = self.manager.post("/api/method/command_center.api.summary.waiting",
                              json.dumps({"business_code": REC_CODE}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        w = r.json()["message"]
        with run_as("Administrator"):
            guide_text = work._key_guide(REC_CODE, "Test Medical Ltd")["text"]
        self.assertEqual((w["available"], w["reason"]), (False, guide_text))
        # their own queue: the counts are what work.summary reads, each opening its screen
        with mock.patch.object(work, "_source", lambda code: (_WorkSrc(), None)):
            r = self.manager.post("/api/method/command_center.api.summary.waiting",
                                  json.dumps({"business_code": REC_CODE}), content_type="application/json")
            with run_as("manager@test.com"):
                queue = work.summary(REC_CODE)
        w = r.json()["message"]
        self.assertTrue(w["available"])
        self.assertEqual([(i["key"], i["count"], i["label"], i["opens"]) for i in w["items"]],
                         [("approvals", 1, "Approvals Awaiting You", "approvals"),
                          ("to_review", 1, "Delegated Tasks Done", "delegation"),
                          ("overdue", 1, "Overdue Delegated Tasks", "delegation")])
        self.assertEqual([i["count"] for i in w["items"]],
                         [len(queue["approvals"]), len(queue["check"]), len(queue["late"])])
        self.assertEqual((queue["figures"]["work_awaiting"]["value"], queue["figures"]["work_to_check"]["value"],
                          queue["figures"]["work_unkept"]["value"]), (1, 1, 1), "the tiles say the same")
        # the memo through its endpoint, for a manager
        r = self.manager.post("/api/method/command_center.api.summary.memo",
                              json.dumps({"business_code": REC_CODE}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content[:300])
        self.assertEqual(len(r.json()["message"]["vitals"]), 5)

    def test_parity_nothing_lost(self):
        """Everything the Executive Summary had before the memo (d44a652) is still there."""
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent / "scripts" / "test_brief_parity.py"
        spec = importlib.util.spec_from_file_location("brief_parity", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        src = mod.sources()
        self.assertEqual(mod.compare(src), [])
        # the check can fail: the Alerts heading dropped, the line on what every alert
        # states (removed by the owner, 17 Nov 2026) back, the lists put inside the memo
        head = '<div class="sect"><span>Alerts</span></div>'
        broken = {**src, "views": src["views"].replace(head, "")}
        self.assertTrue(any("the Alerts heading is gone" in p for p in mod.compare(broken)))
        back = {**src, "views": src["views"].replace(head, head + mod.MARKUP[7][0])}
        self.assertTrue(any("what every alert states is back" in p for p in mod.compare(back)))
        inside = {**src, "views": src["views"].replace('<div class="xm-below">',
                                                       '<div class="rec-live-list"></div><div class="xm-below">')}
        self.assertTrue(any("inside the memo" in p for p in mod.compare(inside)))


def frappe_vitals(code, day) -> dict:
    import frappe
    row = frappe.get_all("Command Center Health Snapshot", filters={"name": f"{code}::{day}"},
                         fields=["vitals"], limit=1)
    return json.loads(row[0].vitals) if row and row[0].vitals else {}


class SetPasswordLink(TransactionTestCase):
    """Email a person a link to set their own password (insights/core/invite.py): on
    Add Person, and from Manage for anyone already there. One email, logged as "invite"
    without its body; the link works once, for 72 hours; a forged or expired one is
    refused calmly and counted against the address; sending follows the reset-password
    rules; a send that fails says so and the person can be given a password instead."""

    databases = {"default", "aux"}
    MOD = SettingsPage.MOD
    MAIL_PW = "mail-pass-xyz-77"
    NEW_PW = "my-chosen-long-pass-2"
    setUp = SettingsPage.setUp
    tearDown = SettingsPage.tearDown
    _call = SettingsPage._call
    _ok = SettingsPage._ok
    _as = SettingsDelegation._as

    def _mail_on(self):
        self._ok("set_email", host="smtp.test.com", port=587, security="starttls",
                 user="reports@test.com", password=self.MAIL_PW, sender="reports@test.com")

    def _sent(self, smtp) -> list:
        return [c.args[0] for c in smtp.return_value.send_message.call_args_list]

    def _link_in(self, msg) -> str:
        html = msg.get_body(("html",)).get_content()
        return re.search(r'href="([^"]+)"', html).group(1).replace("&amp;", "&")

    def _invite(self, email="ama@test.com"):
        with mock.patch("smtplib.SMTP") as smtp:
            out = self._ok("add_person", email=email, full_name="Ama Mensah", invite=1)
        return out, self._sent(smtp)

    def _set(self, path, pw=NEW_PW, pw2=None):
        """Open the link in a fresh browser that enforces the request token, and post over
        HTTPS with the Origin a browser sends under the page's Referrer-Policy: "null"
        under no-referrer, which Django's request-token check refuses (18 Nov 2026, the
        first live invite ended on "Your session token has expired")."""
        c = Client(enforce_csrf_checks=True)
        page = c.get(path, secure=True)
        self.assertEqual(page.status_code, 200, page.content[:300])
        html = page.content.decode()
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', html))
        fields.update(password=pw, password2=pw if pw2 is None else pw2)
        origin = "null" if page["Referrer-Policy"] == "no-referrer" else "https://testserver"
        return c, c.post("/command-center-set-password", fields, secure=True, HTTP_ORIGIN=origin)

    def test_an_invite_sends_one_email_with_a_link_that_works_once(self):
        from insights.core.models import EmailLog, SecurityEvent
        self._mail_on()
        out, sent = self._invite()
        self.assertTrue(out["invite"]["ok"], out["invite"])
        self.assertFalse(out["has_password"], "no usable password until they set one")
        self.assertEqual(len(sent), 1)
        msg = sent[0]
        self.assertEqual(msg["To"], "ama@test.com")
        self.assertEqual(msg["Subject"], "Set your password for Ultrasoft Insights")
        html = msg.get_body(("html",)).get_content()
        for words in ("invited you to Ultrasoft Insights", "boss@test.com", "ama@test.com",
                      "expires in 72 hours", "If you weren't expecting this, ignore it",
                      "Set Your Password"):
            self.assertIn(words, html.replace("&#x27;", "'").replace("&#39;", "'"))
        link = self._link_in(msg)
        self.assertTrue(link.startswith("http://testserver/command-center-set-password?uid="), link)
        # logged as an invite, without the message (the link is never kept)
        row = EmailLog.objects.get()
        self.assertEqual((row.kind, row.status, row.body), ("invite", "Sent", ""))
        self.assertIn("never kept", self._ok("email_log")["rows"][0]["why_not"] or "x never kept")
        self.assertTrue(SecurityEvent.objects.filter(kind="invite", outcome="sent",
                                                     username="ama@test.com").exists())
        # the page: the form, unindexed, the password rules; then set it and be signed in
        path = link.split("testserver", 1)[1]
        page = Client().get(path)
        self.assertIn('name="robots" content="noindex', page.content.decode())
        self.assertIn("At least 10 characters", page.content.decode())
        self.assertEqual(page["Referrer-Policy"], "strict-origin")
        c, done = self._set(path)
        self.assertEqual((done.status_code, done["Location"]), (302, "/command-center"))
        self.assertTrue(get_user_model().objects.get(username="ama@test.com").check_password(self.NEW_PW))
        self.assertEqual(c.get("/command-center").status_code, 200, "signed in, and a manager")
        self.assertTrue(SecurityEvent.objects.filter(kind="password_set", outcome="done",
                                                     username="ama@test.com").exists())
        # the same link again: refused, calmly, with nothing to fill in
        again = Client().get(path)
        self.assertEqual(again.status_code, 400)
        self.assertIn("This link has expired or was already used. Ask your administrator for a "
                      "new one.", again.content.decode())
        self.assertNotIn('name="password"', again.content.decode())
        # the password is never in a URL, the email log or the security record
        self.assertNotIn(self.NEW_PW, json.dumps(list(SecurityEvent.objects.values()), default=str))
        self.assertFalse(EmailLog.objects.filter(body__contains="token=").exists())

    def test_the_page_checks_the_password_and_the_request_token(self):
        self._mail_on()
        _, sent = self._invite()
        path = self._link_in(sent[0]).split("testserver", 1)[1]
        _, short = self._set(path, pw="short")
        self.assertEqual(short.status_code, 400)
        self.assertIn("too short", short.content.decode())
        _, differ = self._set(path, pw="one-long-pass-111", pw2="two-long-pass-222")
        self.assertIn("not the same", differ.content.decode())
        self.assertFalse(get_user_model().objects.get(username="ama@test.com").has_usable_password())
        # a post without the page's token is refused by Django's CSRF check
        uid, token = re.search(r"uid=([^&]+)&token=(.+)$", path).groups()
        r = Client(enforce_csrf_checks=True).post("/command-center-set-password", {
            "uid": uid, "token": token, "password": self.NEW_PW, "password2": self.NEW_PW})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(get_user_model().objects.get(username="ama@test.com").has_usable_password())

    def test_expired_and_forged_links_are_refused(self):
        import datetime as _dt
        from insights.core import invite
        from insights.core.models import SecurityEvent
        self._mail_on()
        _, sent = self._invite()
        path = self._link_in(sent[0]).split("testserver", 1)[1]
        real_now = invite.TOKENS._now
        with mock.patch.object(invite.TOKENS, "_now", lambda: real_now() + _dt.timedelta(hours=71)):
            self.assertEqual(Client().get(path).status_code, 200, "still good at 71 hours")
        with mock.patch.object(invite.TOKENS, "_now", lambda: real_now() + _dt.timedelta(hours=73)):
            self.assertIn("has expired", Client().get(path).content.decode())
        uid = re.search(r"uid=([^&]+)", path).group(1)
        for bad in (f"?uid={uid}&token=abc-123", f"?uid={uid}", "?uid=!!&token=x", ""):
            r = Client().get("/command-center-set-password" + bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("Ask your administrator for a new one", r.content.decode())
        self.assertTrue(SecurityEvent.objects.filter(kind="password_set", outcome="refused",
                                                     username="ama@test.com").exists())
        # a deactivated person's link stops working
        self._ok("set_active", username="ama@test.com", on=0)
        self.assertEqual(Client().get(path).status_code, 400)
        self._ok("set_active", username="ama@test.com", on=1)
        self.assertEqual(Client().get(path).status_code, 200)
        # guessing is limited like sign-in: the address is locked after 20 refusals
        c = Client()
        codes = [c.get(f"/command-center-set-password?uid={uid}&token=x-{i}").status_code
                 for i in range(20)]
        self.assertEqual(codes[-1], 429)
        self.assertIn("Too many attempts", c.get(path).content.decode(), "the real link too, while locked")
        from insights.core.models import SignInCounter
        SignInCounter.objects.all().delete()  # the counters are rows now (views.count_failure)
        self.assertEqual(Client().get(path).status_code, 200)

    def test_who_may_send_follows_the_reset_password_rules(self):
        self._mail_on()
        U = get_user_model()
        U.objects.create_user("ama@test.com", "ama@test.com", "a-long-test-pass-3").groups.add(
            Group.objects.get(name="Insights Dashboard Manager"))
        # a plain manager: no
        self._as(self.manager, "send_set_password_link", 403, username="ama@test.com")
        self._ok("set_settings_access", username="manager@test.com", sections=["people"])
        with mock.patch("smtplib.SMTP") as smtp:
            out = self._as(self.manager, "send_set_password_link", username="ama@test.com")
            self.assertTrue(out["ok"], out)
            # never to an administrator -- who is hidden from delegates altogether, so is
            # "no one with that email" (417), as in User Management -- nor to someone with
            # Settings access (403)
            self._as(self.manager, "send_set_password_link", 417, username="boss@test.com")
            self._ok("set_settings_access", username="ama@test.com", sections=["businesses"])
            self._as(self.manager, "send_set_password_link", 403, username="ama@test.com")
            # the administrator may send to anyone
            self.assertTrue(self._ok("send_set_password_link", username="ama@test.com")["ok"])
            self.assertTrue(self._ok("send_set_password_link", username="manager@test.com")["ok"])
        self.assertEqual([m["To"] for m in self._sent(smtp)],
                         ["ama@test.com", "ama@test.com", "manager@test.com"])
        # an existing password keeps working until the link is used
        self.assertTrue(Client().login(username="ama@test.com", password="a-long-test-pass-3"))
        # not to a deactivated person
        self._ok("set_settings_access", username="ama@test.com", sections=[])
        self._ok("set_active", username="ama@test.com", on=0)
        self.assertIn("Reactivate", self._call(self.admin, "send_set_password_link",
                                               username="ama@test.com").content.decode())
        whats = " | ".join(c["what"] for c in self._ok("changes"))
        self.assertIn("sent a set-password link to ama@test.com", whats)

    def test_someone_who_has_not_joined_is_sent_the_invitation_again(self):
        """Resend Invitation (23 Nov 2026): an invited person who has not set a password
        or signed in is sent the invitation again, with a new link; once they have
        joined, the same button sends a set-password link."""
        self._mail_on()
        self._invite()
        person = next(p for p in self._ok("people") if p["username"] == "ama@test.com")
        self.assertTrue(person["invited"], "invited, not joined: the list says Invited")
        with mock.patch("smtplib.SMTP") as smtp:
            out = self._ok("send_set_password_link", username="ama@test.com")
        self.assertTrue(out["ok"], out)
        msg = self._sent(smtp)[0]
        html = msg.get_body(("html",)).get_content()
        self.assertIn("has invited you to", html, "the invitation, not a reset")
        self.assertEqual(msg["To"], "ama@test.com")
        self.assertIn("sent an invitation to ama@test.com",
                      " | ".join(c["what"] for c in self._ok("changes")))
        # the new link works; after it the person has joined
        path = self._link_in(msg).split("testserver", 1)[1]
        c, done = self._set(path)
        self.assertEqual(done.status_code, 302)
        person = next(p for p in self._ok("people") if p["username"] == "ama@test.com")
        self.assertFalse(person["invited"])
        with mock.patch("smtplib.SMTP") as smtp:
            self._ok("send_set_password_link", username="ama@test.com")
        html = self._sent(smtp)[0].get_body(("html",)).get_content()
        self.assertIn("has sent you a link to set your password", html)
        self.assertNotIn("has invited you", html)

    def test_a_mail_failure_is_reported_not_hidden(self):
        import smtplib
        from insights.core.models import EmailLog, SecurityEvent
        # email not set up: the person is added, the dialog is told no link went
        out = self._ok("add_person", email="kofi@test.com", full_name="Kofi Boateng", invite=1)
        self.assertFalse(out["invite"]["ok"])
        self.assertIn("No link was sent", out["invite"]["says"])
        self.assertIn("Email is not set up", out["invite"]["says"])
        self.assertFalse(out["has_password"])
        # the server refuses it
        self._mail_on()
        with mock.patch("smtplib.SMTP") as smtp:
            smtp.return_value.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {"ama@test.com": (550, b"no such user")})
            out = self._ok("add_person", email="ama@test.com", full_name="Ama Mensah", invite=1)
            again = self._ok("send_set_password_link", username="ama@test.com")
        for o in (out["invite"], again):
            self.assertFalse(o["ok"])
            self.assertIn("No link was sent", o["says"])
            self.assertNotIn("A link was sent", o["says"])
        self.assertEqual(EmailLog.objects.filter(kind="invite", status="Failed").count(), 3)
        self.assertEqual(EmailLog.objects.filter(kind="invite", status="Sent").count(), 0)
        self.assertEqual(SecurityEvent.objects.filter(kind="invite", outcome="failed").count(), 3)
        self.assertIn("could not send an invitation to ama@test.com",
                      " | ".join(c["what"] for c in self._ok("changes")))
        # the fallback: set a password for them instead
        self._ok("reset_password", username="ama@test.com", password="fallback-long-pass-7",
                 password2="fallback-long-pass-7")
        self.assertTrue(Client().login(username="ama@test.com", password="fallback-long-pass-7"))


class TaskEngineers(SimpleTestCase):
    """Who is doing a task (18 Nov 2026, Engineering & Installations): the task's own engineer field
    where the site has one (a table on Task linking Employee), otherwise the people it is
    assigned to, named as their employee record or account names them; nobody otherwise.
    A task left open under a Completed project is not counted as open work."""

    class Site:
        def __init__(self, field=True):
            self.field = field

        def get_meta(self, doctype):
            if doctype == "Task":
                return {"fields": [{"fieldname": "service_engineers", "fieldtype": "Table MultiSelect",
                                    "options": "Task Service Engineer"}] if self.field else []}
            if doctype == "Task Service Engineer":
                return {"fields": [{"fieldname": "employee", "fieldtype": "Link", "options": "Employee"}]}
            raise RuntimeError("not described")

        def get_list(self, doctype, filters=None, fields=None, **kw):
            data = {
                "Task": [
                    {"name": "T1", "status": "Open", "project": "P1", "_assign": '["ama@x.com"]'},
                    {"name": "T2", "status": "Open", "project": "P1", "_assign": '["ama@x.com", "kofi@x.com"]'},
                    {"name": "T3", "status": "Open", "project": "P2", "_assign": None},
                ],
                "Project": [{"name": "P1", "project_name": "Install", "customer": "Ridge",
                             "project_type": "INSTALLATION", "status": "Open"},
                            {"name": "P2", "project_name": "Repair", "customer": "Korle Bu",
                             "project_type": "REPAIR", "status": "Completed"}],
                "Employee": [{"name": "E1", "employee_name": "William  Anane ", "user_id": None},
                             {"name": "E2", "employee_name": "Ama Mensah", "user_id": "ama@x.com"}],
                "Task Service Engineer": [{"parent": "T1", "employee": "E1", "parenttype": "Task",
                                           "parentfield": "service_engineers"}],
                "User": [{"name": "kofi@x.com", "full_name": "Kofi Boateng"}],
            }[doctype]
            out = []
            for r in data:
                ok = all((r.get(k) in v[1]) if isinstance(v, list) and v[0] == "in" else
                         (True if isinstance(v, list) else r.get(k) == v)
                         for k, v in (filters or {}).items())
                if ok:
                    out.append({f: r.get(f) for f in (fields or ["name"])})
            return out

    def _rows(self, field=True):
        from command_center.ingest.operations import TaskIngestor
        return {r["src_name"]: r for r in TaskIngestor().extract(self.Site(field), as_of="2026-11-18")}

    def test_the_engineer_field_comes_first_then_assignees(self):
        rows = self._rows()
        self.assertEqual(rows["T1"]["engineers"], "William Anane", "the field, the name tidied")
        self.assertEqual(rows["T2"]["engineers"], "Ama Mensah, Kofi Boateng",
                         "no field rows: assignees, as employee or account")
        self.assertIsNone(rows["T3"]["engineers"], "nobody named is nobody, not a guess")
        self.assertEqual([rows[t]["is_assigned"] for t in ("T1", "T2", "T3")], [1, 1, 0])
        self.assertEqual((rows["T1"]["customer"], rows["T1"]["project_type"]), ("Ridge", "INSTALLATION"))

    def test_a_site_without_the_field_uses_assignees(self):
        self.assertEqual(self._rows(field=False)["T1"]["engineers"], "Ama Mensah")

    def test_an_open_task_under_a_completed_project_is_not_open_work(self):
        rows = self._rows()
        self.assertEqual((rows["T3"]["status"], rows["T3"]["project_status"], rows["T3"]["is_open"]),
                         ("Open", "Completed", 0))
        self.assertEqual(rows["T1"]["is_open"], 1)


class FrappeSixteen(SimpleTestCase):
    """A business on Frappe v16 (Gigmann from 5 Dec 2026), as v16 answers: aggregate
    strings refused, and no posting_date on a Period Closing Voucher."""

    class Site:
        """Answers grouped reads as v16 (sixteen=True) or v14 does, counting requests."""

        def __init__(self, sixteen=True, url="https://v16.test"):
            self.sixteen, self.base_url, self.asked = sixteen, url, 0

        def get_list(self, doctype, filters=None, fields=None, group_by=None, **kw):
            self.asked += 1
            strings = [f for f in fields if isinstance(f, str) and "(" in f]
            dicts = [f for f in fields if isinstance(f, dict)]
            if self.sixteen and strings:
                raise RuntimeError("SQL functions are not allowed as strings in SELECT")
            if not self.sixteen and dicts:
                raise RuntimeError("unknown column")
            if dicts:
                return [{"status": "Open", "COUNT(`name`)": 46}]
            return [{"status": "Open", "n": 46}]

    def test_grouped_totals_are_asked_once_in_the_newer_form_once_known(self):
        from command_center.kpi import live_departments as ld
        ld.NEW_DIALECT.clear()
        site = self.Site()
        aggs = [("count", "name", "n")]
        self.assertEqual(ld.grouped_read(site, "Project", {}, "status", aggs), [{"status": "Open", "n": 46}])
        self.assertEqual(site.asked, 2, "the first read learns the dialect: refused, then asked anew")
        self.assertEqual(ld.grouped_read(site, "Project", {}, "status", aggs), [{"status": "Open", "n": 46}])
        self.assertEqual(site.asked, 3, "then one request each")
        old = self.Site(sixteen=False, url="https://v14.test")
        self.assertEqual(ld.grouped_read(old, "Project", {}, "status", aggs), [{"status": "Open", "n": 46}])
        self.assertEqual(old.asked, 1, "v14 is asked the older way, once")
        self.assertNotIn("https://v14.test", ld.NEW_DIALECT)
        # a site that stops taking the newer form is asked the older way again
        site.sixteen = False
        self.assertEqual(ld.grouped_read(site, "Project", {}, "status", aggs), [{"status": "Open", "n": 46}])
        self.assertNotIn("https://v16.test", ld.NEW_DIALECT)

    def test_the_books_last_closed_on_a_period_end_date(self):
        import types
        from command_center.api import statements

        asked = []

        class Conn:
            def fieldnames(self, doctype):
                return {"period_start_date", "period_end_date", "transaction_date", "company"}

            def get_list(self, doctype, filters=None, fields=None, order_by=None, limit=None):
                asked.append((filters, fields, order_by))
                if "posting_date" in str(filters) + str(fields) + str(order_by):
                    raise RuntimeError("Field not permitted in query: posting_date")
                return [{"period_end_date": "2025-12-31"}]

        ctx = types.SimpleNamespace(conn=Conn(), company="Gigmann Medical Supplies Ltd")
        with mock.patch.object(statements, "_pl_run", side_effect=statements.Setup({})):
            statements.profit_since_closing(ctx, "2026-11-30")
        filters, fields, order_by = asked[0]
        self.assertEqual(fields, ["period_end_date"])
        self.assertEqual(order_by, "period_end_date desc")
        self.assertEqual(filters["period_end_date"], ["<=", "2026-11-30"])


class KeptFieldsAfterAnUpgrade(TransactionTestCase):
    databases = {"default", "aux"}
    """A site upgraded while its field list was kept (Gigmann to v16, 5 Dec 2026): the
    refused read forgets the kept list and asks again by the site's current names."""

    def _conn(self):
        import types
        from command_center.connectors.remote import RemoteConnector
        biz = types.SimpleNamespace(business_code="gms", business_name="Gigmann", currency="GHS",
                                    site_url="https://gms.test", name="Gigmann")
        conn = RemoteConnector(biz, acting_user="m@x")
        conn.code = "gms"
        self.asked = []

        def call(method, params=None, **k):
            self.asked.append(list((params or {}).get("fields") or []))
            if "resolution_date" in ((params or {}).get("fields") or []):
                from command_center.connectors.base import RequestRefused
                raise RequestRefused("Gigmann returned HTTP 417 (frappe.exceptions.DataError: "
                                     "Field not permitted in query: resolution_date)")
            return [{"name": "ISS-1", "sla_resolution_date": "2026-12-01"}]
        conn._call = call
        conn.get_meta = lambda dt_: {"fields": [{"fieldname": f} for f in
                                                ("subject", "status", "sla_resolution_date")]}
        return conn

    def test_a_stale_field_list_is_forgotten_and_the_read_asked_again(self):
        import frappe
        conn = self._conn()
        frappe.cache().set_value("cc:fields:gms:Issue", ["subject", "status", "resolution_date"])
        rows = conn.get_list("Issue", fields=["name", "resolution_date"])
        self.assertEqual(rows, [{"name": "ISS-1", "resolution_date": "2026-12-01"}],
                         "asked by v16's name, handed back by the one asked for")
        self.assertEqual(self.asked, [["name", "resolution_date"], ["name", "sla_resolution_date"]])

    def test_a_field_the_site_does_not_have_is_still_refused(self):
        import frappe
        from command_center.connectors.base import RequestRefused
        conn = self._conn()
        frappe.cache().delete_value("cc:fields:gms:Issue")
        conn.fieldnames = lambda dt_: None      # cannot tell: the read goes out as written
        with self.assertRaises(RequestRefused):
            conn.get_list("Issue", fields=["name", "resolution_date"])
        self.assertEqual(len(self.asked), 1, "nothing kept to forget: no second try")


class SeparatedApps(TransactionTestCase):
    """v16's separate apps (6 Dec 2026): Frappe Helpdesk's tickets are customer cases
    beside ERPNext's Issues, and Frappe CRM's leads and deals join the sales funnel,
    wherever a business has them; a site without them is read exactly as before."""

    databases = {"default", "aux"}

    class Site:
        """A business's ERPNext: Issues always; Helpdesk tickets (numbered names, as the
        site sends them) when it has Helpdesk."""

        def __init__(self, helpdesk=True):
            self.code, self.name, self.helpdesk = "biz", "Biz", helpdesk
            self.issues = [{"name": "12", "status": "Open", "subject": "Printer down",
                            "opening_date": "2026-12-01", "modified": "2026-12-01 10:00:00"},
                           {"name": "ISS-2026-00002", "status": "Closed", "subject": "Login",
                            "opening_date": "2026-11-20", "modified": "2026-11-21 10:00:00"}]
            self.tickets = [{"name": 12, "status": "Replied", "status_category": "Paused",
                             "subject": "Invoice copy", "opening_date": "2026-12-02",
                             "modified": "2026-12-02 10:00:00", "ticket_type": "Account & Billing",
                             "customer": "Ridge"},
                            {"name": 13, "status": "Closed", "status_category": "Resolved",
                             "subject": "Training", "opening_date": "2026-11-25",
                             "resolution_date": "2026-11-26 09:00:00",
                             "modified": "2026-11-26 09:00:00"}]

        def _rows(self, doctype):
            if doctype == "Issue":
                return self.issues
            if doctype == "HD Ticket" and self.helpdesk:
                return self.tickets
            from command_center.connectors.base import RequestRefused
            raise RequestRefused(f"Biz returned HTTP 404 (DocType {doctype} not found)")

        def get_count(self, doctype, filters=None):
            return len(self._rows(doctype))

        def get_list(self, doctype, filters=None, fields=None, limit=None, **kw):
            rows = self._rows(doctype)
            if isinstance(filters, dict) and isinstance(filters.get("name"), list):
                rows = [r for r in rows if str(r["name"]) in map(str, filters["name"][1])]
            return [{f: r.get(f) for f in (fields or ["name"])} for r in rows]

    def _load(self, site, full=True, since=None):
        from command_center.ingest.operations import CaseIngestor
        from insights.compat import run_as
        with run_as("Administrator"):
            return CaseIngestor().load(site, since=since, as_of="2026-12-05", full=full)

    def _cases(self):
        import frappe
        from command_center.facts.schema import FACTS
        return {(r.src_doctype, r.src_name): r for r in frappe.get_all(
            FACTS["fact_case"], filters={"business_code": "biz"},
            fields=["src_doctype", "src_name", "is_open", "issue_type", "customer", "status"])}

    def test_tickets_are_cases_beside_issues_each_once(self):
        site = self.Site()
        self._load(site)
        cases = self._cases()
        self.assertEqual(sorted(cases), [("HD Ticket", "12"), ("HD Ticket", "13"),
                                         ("Issue", "12"), ("Issue", "ISS-2026-00002")])
        self.assertEqual(cases[("HD Ticket", "12")].is_open, 1, "Replied is a paused ticket: open")
        self.assertEqual(cases[("HD Ticket", "13")].is_open, 0, "its category says Resolved")
        self.assertEqual(cases[("HD Ticket", "12")].issue_type, "Account & Billing")
        # an incremental load: ticket 13 deleted on the site, issue 12 changed. The issue
        # and the ticket that share the number 12 are each kept, once.
        site.tickets = site.tickets[:1]
        site.issues[0]["status"] = "Replied"
        self._load(site, full=False, since="2026-12-01 00:00:00")
        cases = self._cases()
        self.assertEqual(sorted(cases), [("HD Ticket", "12"), ("Issue", "12"),
                                         ("Issue", "ISS-2026-00002")])

    def test_a_site_without_helpdesk_is_read_as_before(self):
        self._load(self.Site(helpdesk=False))
        self.assertEqual(sorted(self._cases()), [("Issue", "12"), ("Issue", "ISS-2026-00002")])

    def test_installed_tells_absent_from_refused(self):
        from command_center.connectors.base import RemotePermissionDenied
        from command_center.ingest.apps import installed
        self.assertTrue(installed(self.Site(), "HD Ticket"))
        self.assertFalse(installed(self.Site(helpdesk=False), "HD Ticket"))
        refusing = self.Site()

        def refuse(doctype, filters=None):
            raise RemotePermissionDenied("Biz refused this.", doctype=doctype, status=403)
        refusing.get_count = refuse
        with self.assertRaises(RemotePermissionDenied, msg="installed but refused: said, not hidden"):
            installed(refusing, "HD Ticket")


class QuietOnTheSite(TransactionTestCase):
    """From v16 a site writes every refused read into its own Error Log, under the read
    key's user (Gigmann, 7 Dec 2026: ~400 a day). The platform asks a refused read once
    per six hours, does not ask for a separated app's doctype where the site's own app
    list says the app is not there, and still loads what it may read. And a date field
    v16 turned into a date and time (Task's expected start and end) loads as its day."""

    databases = {"default", "aux"}

    def setUp(self):
        import frappe
        for k in ("cc:apps:biz", "cc:apps:gms", "cc:refused-era:gms"):
            frappe.cache().delete_value(k)

    # -- refusals remembered -------------------------------------------------------
    def _conn(self):
        import types
        from command_center.connectors.remote import RemoteConnector
        biz = types.SimpleNamespace(business_code="gms", business_name="Gigmann", currency="GHS",
                                    site_url="https://gms.test", name="Gigmann", status="Active")
        conn = RemoteConnector(biz, acting_user="m@x")
        conn.code = "gms"
        conn._headers = lambda for_write=False: {"Authorization": "token k:s"}
        self.sent = []

        def send(url, headers, data, post, write, timeout, method=None):
            self.sent.append((method, data.get("doctype")))
            if data.get("doctype") == "Warranty Claim":
                return _R(403, {"exc_type": "PermissionError", "exception":
                                "frappe.exceptions.PermissionError: Insufficient Permission "
                                "for <strong>Warranty Claim</strong>"})
            return _R(200, {"message": 3})
        conn._send = send
        return conn

    def test_a_refused_read_is_asked_once_and_said_again_from_memory(self):
        from command_center.connectors.base import RemotePermissionDenied
        conn = self._conn()
        for _ in range(3):
            with self.assertRaises(RemotePermissionDenied) as said:
                conn.get_count("Warranty Claim", {"modified": [">", f"2026-12-0{_ + 1}"]})
            self.assertEqual(said.exception.doctype, "Warranty Claim")
        self.assertEqual(self.sent.count(("frappe.client.get_count", "Warranty Claim")), 1,
                         "the same read, whatever its filter values, goes to the site once")
        self.assertEqual(conn.get_count("Issue", {}), 3, "what may be read is read")
        conn.forget_refusals()
        with self.assertRaises(RemotePermissionDenied):
            conn.get_count("Warranty Claim", {})
        self.assertEqual(self.sent.count(("frappe.client.get_count", "Warranty Claim")), 2,
                         "after forget_refusals (a person granted it) it is asked again")

    # -- separated apps by the site's app list -------------------------------------
    class Site(SeparatedApps.Site):
        """v16 as Gigmann answers: the key's role access is checked before the doctype is
        looked for, so a doctype the site does not have is refused, not "not found"."""

        def __init__(self, apps, helpdesk=True, tickets_refused=False):
            super().__init__(helpdesk=helpdesk)
            self.apps, self.tickets_refused, self.asked = apps, tickets_refused, []
            self.conn = self

        def _call(self, method, params=None, **k):
            self.asked.append(method)
            return {a: {"version": "16.0.0"} for a in self.apps}

        def _rows(self, doctype):
            self.asked.append(doctype)
            if doctype == "HD Ticket" and (self.tickets_refused or not self.helpdesk):
                from command_center.connectors.base import RemotePermissionDenied
                raise RemotePermissionDenied("Biz refused this.", doctype=doctype, status=403)
            return super()._rows(doctype)

    def test_an_app_the_site_does_not_list_is_not_asked_for(self):
        from command_center.ingest.apps import installed
        site = self.Site(["frappe", "erpnext", "crm"], helpdesk=False)
        self.assertFalse(installed(site, "HD Ticket"))
        self.assertNotIn("HD Ticket", site.asked, "no refused read written into its log")
        import frappe
        frappe.cache().delete_value("cc:apps:biz")   # the app list is kept per business
        self.assertTrue(installed(self.Site(["frappe", "erpnext", "helpdesk"]), "HD Ticket"))

    def test_refused_tickets_do_not_stop_the_issues(self):
        from command_center.ingest.operations import CaseIngestor
        from insights.compat import run_as
        site = self.Site(["frappe", "erpnext", "helpdesk"], tickets_refused=True)
        with run_as("Administrator"):
            CaseIngestor().load(site, as_of="2026-12-05", full=True)
        import frappe
        from command_center.facts.schema import FACTS
        got = sorted((r.src_doctype, r.src_name) for r in frappe.get_all(
            FACTS["fact_case"], filters={"business_code": "biz"}, fields=["src_doctype", "src_name"]))
        self.assertEqual(got, [("Issue", "12"), ("Issue", "ISS-2026-00002")])

    # -- a date that became a date and time ----------------------------------------
    def test_a_date_sent_with_a_time_loads_as_its_day(self):
        import frappe
        from command_center.facts.schema import FACTS
        from command_center.ingest.operations import TaskIngestor
        from insights.compat import run_as

        class Site(TaskEngineers.Site):
            code, name = "biz", "Biz"

            def get_list(self, doctype, filters=None, fields=None, **kw):
                rows = super().get_list(doctype, filters=filters, fields=fields, **kw)
                if doctype == "Task":
                    for r in rows:
                        if "exp_start_date" in r:
                            r["exp_start_date"] = "2024-04-22 00:00:00"
                            r["exp_end_date"] = "2024-05-03 00:00:00"
                        if "modified" in r:
                            r["modified"] = "2026-11-01 10:00:00"
                return rows

        with run_as("Administrator"):
            TaskIngestor().load(Site(), as_of="2026-11-18", full=True)
        rows = frappe.get_all(FACTS["fact_task"], filters={"business_code": "biz"},
                              fields=["src_name", "exp_start_date", "exp_end_date"])
        self.assertEqual(len(rows), 3)
        self.assertEqual({str(r.exp_start_date) for r in rows}, {"2024-04-22"})
        self.assertEqual({str(r.exp_end_date) for r in rows}, {"2024-05-03"})
