"""The apps ERPNext v16 split out of itself, read where a business uses them (6 Dec 2026).

From v16 a business may keep its customer service in Frappe Helpdesk (HD Ticket) rather
than ERPNext's own Issue, and its pipeline in Frappe CRM (CRM Lead, CRM Deal) rather than
ERPNext's Lead and Opportunity. ERPNext still has Issue, Lead and Opportunity, and many
businesses keep using them (Gigmann on v16: 12 Issues, 17 Leads, nothing in either app).
So the platform reads both, wherever each is installed, and counts each record once:
a ticket and an issue are different records, never the same one twice.

installed(src, doctype)  whether the business's site has the doctype and lets the
                         platform read it. Whether the app is there is taken from the
                         site's own list of its apps (frappe.utils.change_log.get_versions,
                         which any signed-in key may call; kept six hours): v16 checks a
                         key's role access before it looks for the doctype, so asking for
                         a doctype the site does not have is answered "refused", not "not
                         found" (Gigmann, 7 Dec 2026: HD Ticket, with no Helpdesk), and
                         each refusal is written into that site's Error Log. A site whose
                         app list cannot be read is asked for the doctype itself, as
                         before ("DocType ... not found" is False). Installed but refused
                         is raised, as any refused read is, so the screen says what to
                         grant instead of quietly counting nothing. Asked once per reader
                         or connector.
"""

from __future__ import annotations

HELPDESK_TICKET = "HD Ticket"
CRM_LEAD = "CRM Lead"
CRM_DEAL = "CRM Deal"
# The app each separated doctype comes with, as the site's app list names it.
APP_OF = {HELPDESK_TICKET: "helpdesk", CRM_LEAD: "crm", CRM_DEAL: "crm"}
APPS_SECONDS = 6 * 3600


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
        elif APP_OF.get(doctype) and site_apps(src) is not None \
                and APP_OF[doctype] not in site_apps(src):
            ok = False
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


def _connector(src):
    """The business's connector behind a reader (live.py's _Reader, panels' _Guarded) or a
    company-scoped connector; None for a local reader."""
    if getattr(src, "local", False):
        return None
    conn = src if callable(getattr(src, "_call", None)) else getattr(src, "conn", None)
    return getattr(conn, "_conn", conn)


def site_apps(src) -> set | None:
    """The apps installed on the business's site, by name ("erpnext", "helpdesk", "crm"),
    or None when the site will not say (the caller then asks for the doctype itself)."""
    import frappe

    from command_center.kpi.live_departments import is_down

    conn = _connector(src)
    if conn is None:
        return None
    memo = conn.__dict__
    if "_site_apps" in memo:
        return memo["_site_apps"]
    key = f"cc:apps:{getattr(conn, 'code', '') or getattr(conn, 'name', '')}"
    cache = frappe.cache() if callable(getattr(frappe, "cache", None)) else None
    apps = None
    try:
        kept = cache.get_value(key) if cache else None
    except Exception:  # noqa: BLE001 -- a cache fault only means the site is asked
        kept = None
    if kept is not None:
        apps = set(kept)
    else:
        try:
            got = conn._call("frappe.utils.change_log.get_versions")
            apps = set(got) if isinstance(got, dict) and got else None
        except Exception as e:  # noqa: BLE001 -- not told: ask for the doctype instead
            if is_down(e):
                raise
            apps = None
        if apps is not None and cache:
            try:
                cache.set_value(key, sorted(apps), expires_in_sec=APPS_SECONDS)
            except Exception:  # noqa: BLE001
                pass
    memo["_site_apps"] = apps
    return apps
