"""Whitelisted endpoints for Toku Settings UI actions.

Strictly restricted to System Manager and Accounts Manager roles and POST requests.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _

from toku_erpnext.client import TokuAPIError, TokuAuthError, TokuClient, redact_secret
from toku_erpnext.sync import ALLOWED_ROLES, assert_manager_access, enqueue_sync, run_sync


def has_app_permission() -> bool:
    """Only show the Toku app tile to System Manager and Accounts Manager users."""
    user = getattr(frappe.session, "user", None)
    if not user or user == "Guest":
        return False
    user_roles = set(frappe.get_roles(user))
    return bool(user_roles.intersection(ALLOWED_ROLES))


@frappe.whitelist(methods=["POST"])
def test_connection() -> dict[str, Any]:
    """Verify the saved Toku API key can read contractor invoices from https://api.toku.com."""
    assert_manager_access(write=True)
    settings = frappe.get_single("Toku Settings")
    api_key = settings.get_password("api_key", raise_exception=False) or ""
    if not api_key:
        frappe.throw(_("Save a Toku API key before testing the connection."))

    try:
        with TokuClient(api_key) as client:
            sample_count = client.test_connection()
    except (TokuAuthError, TokuAPIError) as exc:
        frappe.throw(redact_secret(str(exc), api_key))

    return {
        "ok": True,
        "message": _(
            "Connected to Toku (read-only). Your API key can read contractor invoices."
        ),
        "sample_count": sample_count,
    }


@frappe.whitelist(methods=["POST"])
def sync_now() -> dict[str, Any]:
    """Queue (or run in test mode) one read-only Toku contractor invoice sync."""
    assert_manager_access(write=True)
    settings = frappe.get_single("Toku Settings")
    if not settings.enabled:
        frappe.throw(_("Enable Toku invoice sync in Toku Settings before running a sync."))
    if frappe.flags.in_test:
        return run_sync(trigger="manual", full_resync=True)
    return enqueue_sync(full_resync=True)
