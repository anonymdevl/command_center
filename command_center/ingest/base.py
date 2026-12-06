"""Turning source documents into facts, with their provenance attached.

Three properties matter more than speed, and the design is shaped by them.

**Every row says where it came from.** `src_doctype`, `src_name`, `src_row_name`,
`src_modified`, `src_docstatus`. Any figure on any screen can therefore answer
"which records?" by selecting its contributing rows — drill-down is a GROUP BY in
reverse, not a separate feature that has to be built per screen.

**A reload replaces rather than duplicates.** `fact_key` is a hash of business,
source doctype, document and row. Re-ingesting the same document is safe, which is
what makes "rebuildable from source" true rather than aspirational. A fact table
nobody dares rebuild is a fact table that has quietly diverged.

**Facts are the platform's own derived tables.** Writing them in bulk breaks no
rule: the prohibition on going round ERPNext exists to protect records ERPNext
owns. These are ours, they hold no business truth of their own, and a rebuild that
takes an hour is a rebuild nobody runs.

Which businesses are ingested. Originally only the site's own; since the hosted
service (14 Nov 2026) also every business reached over its API, read page by page with
its read-only service account (connectors/remote.py). The facts are a summarised,
rebuildable copy held on the platform's site -- which is what the client's data
disclosure must say. Every row carries business_code, so businesses never mix.
"""

from __future__ import annotations

import hashlib

import frappe
from frappe.utils import now_datetime

CHUNK = 5000


class Ingestor:
    """One fact table, one source grain.

    An ingestor names the fact it fills; the doctype it writes to comes from the
    shared schema. Declaring both invites them to drift, and a fact written to one
    table and read from another is a silent zero.
    """

    fact: str = ""
    source_doctype: str = ""
    # The submittable document a row belongs to (src_name), when there is one. An
    # incremental load reads drafts and submitted documents only, so a document
    # cancelled since the last load would otherwise keep its rows here as if it still
    # stood. Its cancellation is found by the same watermark and its rows removed.
    cancellable: str | None = None
    # A fact rebuilt whole whenever its extract finds something changed (one row per
    # party, say, rather than per document): every load that returns rows replaces all
    # of the business's rows, and an extract that returns None means nothing changed.
    whole: bool = False
    # The stored columns a row's age is worked out from (a due date, a promised date and
    # whether it is still open). Ageing measured once, at extract, goes stale: an
    # incremental load reads only documents changed since the watermark, so an invoice
    # nobody touched stayed "61-90" after it passed ninety days (17 Nov 2026). Every load
    # works the age of each row not yet measured against its as-of date out again
    # (reage), with the same age() the extract uses.
    aged_by: tuple = ()
    # What ERPNext deletes rather than cancels -- a draft invoice, a task, a case -- leaves
    # nothing for the watermark to find, and its rows were counted until the weekly full
    # rebuild (17 Nov 2026: deleted drafts stayed in "Invoices left as drafts"). Named
    # here as (doctype, the fact rows that can be deleted, the source rows to compare
    # with): every incremental load compares the names, which is cheap, and drops the
    # rows of a document ERPNext no longer has (deleted()).
    deletable: tuple | None = None

    def age(self, row: dict, as_of) -> dict:
        """The age columns of a row with the aged_by columns of `row`, as at `as_of`."""
        return {}

    @property
    def target(self) -> str:
        from command_center.facts.schema import FACTS

        name = FACTS.get(self.fact)
        if not name:
            raise ValueError(
                f"{type(self).__name__} fills {self.fact!r}, which facts.schema "
                f"does not know. Add it there and nowhere else.")
        return name

    # -- subclasses implement -------------------------------------------------
    def extract(self, conn, since=None, limit=None, as_of=None) -> list[dict]:
        """Return fully-formed fact rows, lineage included."""
        raise NotImplementedError

    # -- lineage --------------------------------------------------------------
    @staticmethod
    def key(business_code, src_doctype, src_name, src_row_name=None) -> str:
        raw = "|".join([business_code, src_doctype, src_name, src_row_name or ""])
        return hashlib.sha1(raw.encode()).hexdigest()

    def stamp(self, row: dict, business_code: str) -> dict:
        row["business_code"] = business_code
        row["src_doctype"] = row.get("src_doctype") or self.source_doctype
        row["fact_key"] = self.key(business_code, row["src_doctype"],
                                   row["src_name"], row.get("src_row_name"))
        now = now_datetime()
        row["ingested_at"] = now
        # bulk_insert writes raw rows, so Frappe's own columns must be supplied.
        row.setdefault("creation", now)
        row.setdefault("modified", now)
        row.setdefault("owner", frappe.session.user)
        row.setdefault("modified_by", frappe.session.user)
        row.setdefault("docstatus", 0)
        row.setdefault("idx", 0)
        return row

    # -- load -----------------------------------------------------------------
    def load(self, conn, since=None, limit=None, as_of=None,
             full: bool = False) -> dict:
        """Incremental by default, from the stored watermark.

        `full=True` ignores the watermark and reloads everything. It is safe
        because fact_key makes a reload replace rather than duplicate — the
        property that lets anyone rebuild without asking permission.
        """
        state = self._state(conn.code)
        since = None if full else (since or state.last_src_modified)
        started = now_datetime()
        before = (state.get("status"), str(state.get("as_of_date") or ""))

        try:
            rows = self.extract(conn, since=since, limit=limit, as_of=as_of)
            changed = rows is not None
            rows = [self.stamp(r, conn.code) for r in rows or []]

            withdrawn = (set() if full or not since else
                         self.withdrawn(conn, since) | self.deleted(conn, conn.code))
            if full or (self.whole and changed):
                # A full load means the table is rebuilt from what the source holds
                # now. Purging only the batch leaves rows behind for documents that
                # have since been deleted, and those orphans keep being counted: 49
                # deleted complaints would have stayed in the figures with nothing to
                # show they were gone. "Full" has to mean full.
                self._purge_all(conn.code)
            elif rows or withdrawn:
                self._purge(conn.code, {r["src_name"] for r in rows} | withdrawn)
            if rows:
                self._insert(rows)
            if as_of:
                self.reage(conn.code, as_of)

            watermark = max((r.get("src_modified") for r in rows
                             if r.get("src_modified")), default=since)
            state.update({
                "last_src_modified": watermark,
                "as_of_date": as_of,
                "last_run": started,
                "rows_loaded": len(rows),
                "status": "OK",
                "last_error": "",
            })
            state.save(ignore_permissions=True)
            self._log(conn.code, started, "OK", len(rows), full)
            frappe.db.commit()
            if (full or rows or withdrawn or (self.whole and changed)
                    or before != ("OK", str(as_of or ""))):
                # The figures kept for this business are worked out again (speed.py).
                _data_changed(conn.code)
            return {"fact": self.fact, "business": conn.code,
                    "rows": len(rows), "watermark": str(watermark) if watermark else None}

        except Exception:
            # Capture before the rollback: get_traceback() reads the live
            # exception, and anything that raises in between would replace it.
            failure = frappe.get_traceback()
            frappe.db.rollback()
            try:
                state = self._state(conn.code)
                state.update({"status": "Failed", "last_run": started,
                              "last_error": failure[-900:]})
                state.save(ignore_permissions=True)
                self._log(conn.code, started, "Failed", 0, full, failure[-600:])
                frappe.db.commit()
                _data_changed(conn.code)  # its figures now say the load failed
            except Exception:
                # Recording the failure must never replace the failure.
                frappe.log_error(title=f"Command Center ingest {self.fact}",
                                 message=failure)
            raise

    def reage(self, business_code: str, as_of) -> int:
        """Every row of the business not measured as at `as_of`, measured again: one update
        per distinct set of aged_by values (a due date, say), not one per row. Returns how
        many groups were updated."""
        if not self.aged_by:
            return 0
        from frappe.utils import getdate
        as_of = getdate(as_of)
        stale = {"business_code": business_code, "as_of_date": ["!=", as_of]}
        groups = frappe.get_all(self.target, filters=stale, fields=list(self.aged_by),
                                distinct=True, limit=1000000)
        for g in groups:
            match = {k: (["is", "not set"] if g.get(k) is None else g.get(k))
                     for k in self.aged_by}
            frappe.db.set_value(self.target, {**stale, **match},
                                {**self.age(dict(g), as_of), "as_of_date": as_of},
                                update_modified=False)
        return len(groups)

    def deleted(self, conn, business_code) -> set:
        """Documents with rows here that ERPNext no longer has at all (deleted)."""
        if not self.deletable:
            return set()
        doctype, fact_filters, src_filters = self.deletable
        have = set(frappe.get_all(self.target,
                                  filters={"business_code": business_code, **fact_filters},
                                  pluck="src_name", distinct=True, limit=10_000_000))
        if not have:
            return set()
        # Names compared as text: a site answers a numbered name (a Helpdesk ticket, 42)
        # as a number, and the rows here keep it as text.
        there = {str(r["name"]) for r in conn.get_list(doctype, filters=dict(src_filters),
                                                       fields=["name"], limit=10_000_000)}
        gone = sorted(have - there)
        # Not among the drafts now, but perhaps submitted since: only what ERPNext does not
        # have under any status is gone.
        for i in range(0, len(gone), 200):
            part = gone[i:i + 200]
            still = {str(r["name"]) for r in conn.get_list(doctype, filters={"name": ["in", part]},
                                                           fields=["name"], limit=len(part))}
            gone = [n for n in gone if n not in still]
        return set(gone)

    def withdrawn(self, conn, since) -> set:
        """Documents cancelled after `since`, whose rows must leave the fact."""
        if not self.cancellable:
            return set()
        rows = conn.get_list(self.cancellable,
                             filters={"docstatus": 2, "modified": [">", since]},
                             fields=["name"], order_by="modified asc", limit=100000)
        return {r["name"] for r in rows}

    # -- plumbing -------------------------------------------------------------
    def _log(self, business_code, started, status, rows, full, error=""):
        """One row in Command Center Load Log: the load history Business Health shows."""
        user = frappe.session.user
        try:
            self._write_log(business_code, started, status, rows, full, error, user)
        except Exception:
            # The history is a record of the load, never a reason for it to fail -- a
            # site not yet migrated has no log table, and its figures must still load.
            frappe.log_error(title="Command Center: load log not written",
                             message=frappe.get_traceback())

    def _write_log(self, business_code, started, status, rows, full, error, user):
        frappe.get_doc({
            "doctype": "Command Center Load Log", "fact": self.fact,
            "business_code": business_code, "started": started,
            "seconds": round((now_datetime() - started).total_seconds(), 1),
            "status": status, "rows_loaded": rows, "mode": "Full" if full else "Incremental",
            "trigger": "Schedule" if user in ("Administrator", "Guest") else "Person",
            "run_by": None if user in ("Administrator", "Guest") else user,
            "error": error,
        }).insert(ignore_permissions=True)

    def _state(self, business_code: str):
        name = f"{self.fact}-{business_code}"
        if frappe.db.exists("Command Center Ingest State", name):
            return frappe.get_doc("Command Center Ingest State", name)
        doc = frappe.get_doc({
            "doctype": "Command Center Ingest State",
            "fact": self.fact, "business_code": business_code,
            "status": "Never Run",
        }).insert(ignore_permissions=True)
        # Committed immediately so it survives the rollback in load()'s failure
        # path. Without this, a first run that fails rolls back the state row it
        # is about to write the failure into, and reload() then raises
        # DoesNotExistError -- which replaces the real error with a misleading
        # "not found". That cost a debugging cycle.
        frappe.db.commit()
        return doc

    def _purge(self, business_code: str, src_names: set[str]):
        """Remove this batch's rows before reinserting them.

        Scoped to the documents in the batch, so a partial reload never deletes
        facts it is not about to replace.
        """
        names = list(src_names)
        for i in range(0, len(names), CHUNK):
            frappe.db.delete(self.target, {
                "business_code": business_code,
                "src_name": ["in", names[i:i + CHUNK]],
            })

    def _purge_all(self, business_code: str):
        """Every row this business has in this fact. Only ever called for a full load."""
        frappe.db.delete(self.target, {"business_code": business_code})

    def _insert(self, rows: list[dict]):
        fields = sorted({k for r in rows for k in r})
        columns = ["name"] + fields
        values = []
        for r in rows:
            values.append([r["fact_key"][:32]] + [r.get(f) for f in fields])
        for i in range(0, len(values), CHUNK):
            frappe.db.bulk_insert(self.target, columns, values[i:i + CHUNK],
                                  ignore_duplicates=True)


def require_fields(rows: list[dict], fields, context: str) -> list[dict]:
    """Fail loudly when the source returned fewer columns than were asked for.

    Frappe drops fields silently in at least one case — a child table queried
    without `parent_doctype` comes back with only `name`, no error. The first
    symptom was a KeyError several frames deep inside a loop, which says nothing
    about the cause.

    Checking the first row costs nothing and turns that into a sentence.
    """
    if not rows:
        return rows
    missing = [f for f in fields if f not in rows[0]]
    if missing:
        frappe.throw(
            f"{context}: the source returned no {', '.join(missing)}. "
            f"For a child table this usually means parent_doctype was not "
            f"passed, in which case Frappe returns only 'name' and reports "
            f"nothing. Got: {', '.join(sorted(rows[0]))}."
        )
    return rows


def ageing_bucket(days: int | None) -> str:
    """The four bands, named the way the interface says them."""
    if days is None:
        return "Unknown"
    if days <= 0:
        return "Not yet due"
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def lateness_bucket(days: int | None) -> str:
    """How late something is, in the bands the interface says.

    Deliberately the same shape as ageing_bucket, so a manager reading "over 90" on a
    receivable and "over 90" on an undelivered order is reading the same thing. Two
    sets of bands with different edges is how two screens come to disagree about what
    "late" means.
    """
    if days is None:
        return "No date set"
    if days <= 0:
        return "Not yet due"
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def resolve_as_of(conn) -> str:
    """The date ageing is measured against, and it is not today by default.

    On a restored or archived dataset, measuring against the current date puts
    every balance in the oldest bucket. That is a statement about the age of the
    snapshot, not about how the business collects — and reading it as the latter
    produced a materially wrong finding on this very dataset, which is why this
    function exists rather than a call to `today()`.

    The horizon is the latest posting date the data actually contains. On live
    data that is today or close to it, so nothing is lost.
    """
    latest = conn.get_list("Sales Invoice", filters={"docstatus": 1},
                           fields=["posting_date"],
                           order_by="posting_date desc", limit=1)
    if latest:
        return latest[0]["posting_date"]
    return frappe.utils.today()


def _data_changed(code):
    try:
        from command_center import speed
        speed.data_changed(code)
    except Exception:
        frappe.log_error(title="Command Center cache", message=frappe.get_traceback())
