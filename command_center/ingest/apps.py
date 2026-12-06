"""The apps ERPNext v16 split out of itself, read where a business uses them (6 Dec 2026).

From v16 a business may keep its customer service in Frappe Helpdesk (HD Ticket) rather
than ERPNext's own Issue, and its pipeline in Frappe CRM (CRM Lead, CRM Deal) rather than
ERPNext's Lead and Opportunity. ERPNext still has Issue, Lead and Opportunity, and many
businesses keep using them (Gigmann on v16: 12 Issues, 17 Leads, nothing in either app).
So the platform reads both, wherever each is installed, and counts each record once:
a ticket and an issue are different records, never the same one twice.

installed(src, doctype)  whether the business's site has the doctype and lets the
                         platform read it. Not installed (the site answers "DocType ...
                         not found") is False. Installed but refused is raised, as any
                         refused read is, so the screen says what to grant instead of
                         quietly counting nothing. Asked once per reader or connector.
"""

from __future__ import annotations

HELPDESK_TICKET = "HD Ticket"
CRM_LEAD = "CRM Lead"
CRM_DEAL = "CRM Deal"


def installed(src, doctype: str) -> bool:
    import frappe

    from command_center.connectors.base import RemotePermissionDenied
    from command_center.kpi.live_departments import is_down

    memo = src.__dict__.setdefault("_installed", {})
    if doctype in memo:
        return memo[doctype]
    try:
        if getattr(src, "local", False):
            ok = bool(frappe.db.exists("DocType", doctype))
        else:
            count = getattr(src, "get_count", None) or src.count
            count(doctype, {})
            ok = True
    except RemotePermissionDenied:
        raise
    except Exception as e:
        if is_down(e):
            raise
        said = str(e)
        if "not found" not in said.lower() and "HTTP 404" not in said:
            raise
        ok = False
    memo[doctype] = ok
    return ok
