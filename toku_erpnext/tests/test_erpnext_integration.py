"""Integration tests for Toku for ERPNext running inside a real ERPNext v15/v16 site."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from toku_erpnext.api import has_app_permission, sync_now, test_connection
from toku_erpnext.bills import OWN_EXPENSE_ACCOUNT_TYPES, document_number_for
from toku_erpnext.sync import (
    JobTimeoutException,
    _sync_lock_key,
    run_sync,
    scheduled_daily_sync,
    scheduled_hourly_sync,
)

TEST_PLACEHOLDER_KEY = "toku_sk_" + "erpnext_integration_dummy_placeholder"


class _StubTokuClient:
    """In-process stand-in for TokuClient returning deterministic contractor invoice fixtures."""

    def __init__(self, invoices: list[dict[str, Any]]):
        self._invoices = invoices
        self.calls: list[dict[str, Any]] = []

    def iter_contractor_invoices(
        self,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        since: str | None = None,
        limit: int = 50,
    ):
        self.calls.append(
            {"from_date": from_date, "to_date": to_date, "since": since, "limit": limit}
        )
        yield from self._invoices

    def close(self) -> None:
        return None


def _ensure_user_with_only_role(email: str, first_name: str, role: str) -> str:
    if frappe.db.exists("User", email):
        user = frappe.get_doc("User", email)
        user.roles = []
        user.append("roles", {"role": role})
        user.enabled = 1
        user.save(ignore_permissions=True)
        return email
    user = frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "send_welcome_email": 0,
            "enabled": 1,
            "roles": [{"role": role}],
        }
    )
    user.insert(ignore_permissions=True)
    return email


class TestTokuERPNextIntegration(FrappeTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        self.company = frappe.get_all("Company", pluck="name", limit=1)[0]
        self.company_abbr = frappe.db.get_value("Company", self.company, "abbr")
        self.expense_account = frappe.get_all(
            "Account",
            filters={
                "company": self.company,
                "root_type": "Expense",
                "is_group": 0,
                "disabled": 0,
                "account_type": ["not in", sorted(OWN_EXPENSE_ACCOUNT_TYPES)],
            },
            pluck="name",
            limit=1,
        )[0]
        self.reimb_account = (
            frappe.get_all(
                "Account",
                filters={
                    "company": self.company,
                    "root_type": "Expense",
                    "is_group": 0,
                    "disabled": 0,
                    "name": ["!=", self.expense_account],
                    "account_type": ["not in", sorted(OWN_EXPENSE_ACCOUNT_TYPES)],
                },
                pluck="name",
                limit=1,
            )[0]
            if frappe.db.count(
                "Account",
                {
                    "company": self.company,
                    "root_type": "Expense",
                    "is_group": 0,
                    "disabled": 0,
                },
            )
            > 1
            else self.expense_account
        )

        # Clean prior sync logs and vendor mappings for test isolation
        for dt in ("Toku Invoice Sync Log", "Toku Vendor Mapping"):
            for name in frappe.get_all(dt, pluck="name"):
                frappe.delete_doc(dt, name, force=True, ignore_permissions=True)

        settings = frappe.get_single("Toku Settings")
        settings.enabled = 0
        settings.api_key = TEST_PLACEHOLDER_KEY
        settings.company = self.company
        settings.expense_account = self.expense_account
        settings.reimbursements_expense_account = self.reimb_account
        settings.sync_interval = "Hourly"
        settings.sync_from_date = None
        settings.last_synced_updated_at = ""
        settings.save(ignore_permissions=True)

    def tearDown(self) -> None:
        frappe.set_user("Administrator")
        super().tearDown()

    def _enable_settings(self) -> None:
        settings = frappe.get_single("Toku Settings")
        settings.enabled = 1
        settings.save(ignore_permissions=True)

    def _make_invoice(
        self,
        *,
        invoice_id: str,
        invoice_number: str,
        vendor_name: str = "Ada Engineering LLC",
        role_id: str = "role-aaaa-bbbb-cccc-000000000001",
        total: str = "1500.00",
        lines: list[dict[str, Any]] | None = None,
        currency: str = "USD",
        updated_at: str = "2026-03-01T12:00:00Z",
        include_doc_number: bool = True,
    ) -> dict[str, Any]:
        inv: dict[str, Any] = {
            "invoiceId": invoice_id,
            "invoiceNumber": invoice_number,
            "status": "APPROVED",
            "invoiceDate": "2026-03-01",
            "dueDate": "2026-03-15",
            "updatedAt": updated_at,
            "currency": currency,
            "total": total,
            "roleInOrgId": role_id,
            "vendorName": vendor_name,
            "contractorEmail": f"{role_id}@example.com",
            "lines": lines
            if lines is not None
            else [{"description": "Platform services", "quantity": "1", "unitAmount": total}],
        }
        if include_doc_number:
            inv["documentNumber"] = document_number_for(invoice_id, invoice_number)
        return inv

    def test_disabled_by_default_and_blocks_manual_sync(self) -> None:
        settings = frappe.get_single("Toku Settings")
        self.assertEqual(int(settings.enabled or 0), 0)
        with self.assertRaises(frappe.ValidationError):
            run_sync(trigger="manual", client=_StubTokuClient([]))

    def test_end_to_end_draft_creation_dedup_skips_and_amount_change_notice(self) -> None:
        self._enable_settings()

        # Pre-create a Purchase Invoice simulating Toku's direct ERPNext connection.
        existing_id = "11111111-1111-1111-1111-111111111111"
        existing_bill_no = document_number_for(existing_id, "INV-EXISTING-1")
        existing_supplier = frappe.new_doc("Supplier")
        existing_supplier.supplier_name = "Preexisting Contractor"
        existing_supplier.supplier_type = "Company"
        existing_supplier.insert(ignore_permissions=True)

        existing_pi = frappe.new_doc("Purchase Invoice")
        existing_pi.company = self.company
        existing_pi.supplier = existing_supplier.name
        existing_pi.posting_date = "2026-03-01"
        existing_pi.bill_date = "2026-03-01"
        existing_pi.due_date = "2026-03-10"
        existing_pi.bill_no = existing_bill_no
        existing_pi.currency = "USD"
        existing_pi.append(
            "items",
            {
                "item_name": "Services",
                "description": "Services",
                "qty": 1,
                "rate": 500,
                "expense_account": self.expense_account,
            },
        )
        existing_pi.set_missing_values()
        existing_pi.taxes = []
        existing_pi.taxes_and_charges = ""
        existing_pi.calculate_taxes_and_totals()
        existing_pi.insert(ignore_permissions=True)

        inv_valid = self._make_invoice(
            invoice_id="22222222-2222-2222-2222-222222222222",
            invoice_number="INV-2026-100",
            total="100.00",
            lines=[
                {"description": "Split A", "quantity": "1", "unitAmount": "33.334"},
                {"description": "Split B", "quantity": "1", "unitAmount": "33.334"},
                {"description": "Flight", "quantity": "1", "unitAmount": "33.332", "merchant": "Delta"},
            ],
            updated_at="2026-03-02T10:00:00Z",
        )
        inv_dup = self._make_invoice(
            invoice_id=existing_id,
            invoice_number="INV-EXISTING-1",
            vendor_name="Preexisting Contractor",
            role_id="role-existing-001",
            total="500.00",
            updated_at="2026-03-02T11:00:00Z",
        )
        inv_taxed = self._make_invoice(
            invoice_id="33333333-3333-3333-3333-333333333333",
            invoice_number="INV-TAX-1",
            total="110.00",
            lines=[{"description": "Taxed", "quantity": "1", "unitAmount": "100.00", "taxAmount": "10.00"}],
            updated_at="2026-03-02T12:00:00Z",
        )
        inv_crypto = self._make_invoice(
            invoice_id="44444444-4444-4444-4444-444444444444",
            invoice_number="INV-USDC-1",
            currency="USDC",
            total="250.00",
            updated_at="2026-03-02T13:00:00Z",
        )

        client = _StubTokuClient([inv_valid, inv_dup, inv_taxed, inv_crypto])
        res1 = run_sync(trigger="manual", client=client)

        self.assertEqual(res1["status"], "Completed with Skips")
        self.assertEqual(res1["created"], 1)
        self.assertEqual(res1["duplicates"], 1)
        self.assertEqual(res1["skipped"], 2)
        self.assertEqual(res1["failed"], 0)

        pi = frappe.get_doc("Purchase Invoice", res1["created_bills"][0])
        self.assertEqual(pi.docstatus, 0)
        self.assertEqual(pi.bill_no, document_number_for(inv_valid["invoiceId"], inv_valid["invoiceNumber"]))
        self.assertEqual(Decimal(str(pi.grand_total)), Decimal("100.00"))
        self.assertEqual(len(pi.taxes), 0)
        self.assertFalse(pi.taxes_and_charges)
        self.assertEqual(pi.items[2].expense_account, self.reimb_account)

        # Sync watermark recorded and used with 5-minute overlap on second run.
        settings = frappe.get_single("Toku Settings")
        self.assertEqual(settings.last_synced_updated_at, "2026-03-02T13:00:00Z")

        # Second run with changed amount on already-imported invoice must NOT duplicate and must note change.
        inv_valid_changed = dict(inv_valid, total="125.00")
        client2 = _StubTokuClient([inv_valid_changed, inv_dup])
        res2 = run_sync(trigger="manual", client=client2)
        self.assertEqual(client2.calls[0]["since"], "2026-03-02T12:55:00Z")
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["duplicates"], 2)
        self.assertEqual(res2["changed_after_import"], 1)

        log = frappe.get_doc("Toku Invoice Sync Log", inv_valid["invoiceId"])
        self.assertEqual(log.status, "Created")
        self.assertIn("changed after import", log.reason)

        # Third run with the same changed invoice must not report a new change forever.
        res3 = run_sync(trigger="manual", client=_StubTokuClient([inv_valid_changed, inv_dup]))
        self.assertEqual(res3["status"], "Success")
        self.assertEqual(res3["changed_after_import"], 0)

    def test_cancelled_and_deleted_and_renumbered_bills_never_rebilled(self) -> None:
        self._enable_settings()

        # 1. Cancelled Purchase Invoice (docstatus = 2) must block import.
        cancelled_id = "55555555-5555-5555-5555-555555555555"
        cancelled_bill_no = document_number_for(cancelled_id, "INV-CANCEL-1")
        sup = frappe.new_doc("Supplier")
        sup.supplier_name = "Cancel Test Supplier"
        sup.supplier_type = "Company"
        sup.insert(ignore_permissions=True)

        cpi = frappe.new_doc("Purchase Invoice")
        cpi.company = self.company
        cpi.supplier = sup.name
        cpi.posting_date = "2026-03-01"
        cpi.bill_date = "2026-03-01"
        cpi.due_date = "2026-03-10"
        cpi.bill_no = cancelled_bill_no
        cpi.currency = "USD"
        cpi.append(
            "items",
            {
                "item_name": "Services",
                "description": "Services",
                "qty": 1,
                "rate": 200,
                "expense_account": self.expense_account,
            },
        )
        cpi.set_missing_values()
        cpi.taxes = []
        cpi.taxes_and_charges = ""
        cpi.calculate_taxes_and_totals()
        cpi.insert(ignore_permissions=True)
        cpi.submit()
        cpi.cancel()
        self.assertEqual(cpi.docstatus, 2)

        inv_cancelled = self._make_invoice(
            invoice_id=cancelled_id,
            invoice_number="INV-CANCEL-1",
            vendor_name="Cancel Test Supplier",
            role_id="role-cancel-1",
            total="200.00",
        )
        # Same invoice ID with a DIFFERENT invoiceNumber (renumbered) must match by TK mark!
        inv_renumbered = self._make_invoice(
            invoice_id=cancelled_id,
            invoice_number="INV-RENUMBERED-999",
            vendor_name="Cancel Test Supplier",
            role_id="role-cancel-1",
            total="200.00",
        )
        res_cancel = run_sync(trigger="manual", client=_StubTokuClient([inv_cancelled]))
        self.assertEqual(res_cancel["created"], 0)
        self.assertEqual(res_cancel["duplicates"], 1)
        log = frappe.get_doc("Toku Invoice Sync Log", cancelled_id)
        self.assertEqual(log.status, "Duplicate")
        self.assertIn("cancelled", log.reason.lower())

        # Remove the log row to test pure Purchase Invoice TK-mark match on renumbered invoice.
        frappe.delete_doc("Toku Invoice Sync Log", cancelled_id, force=True, ignore_permissions=True)
        res_renum = run_sync(trigger="manual", client=_StubTokuClient([inv_renumbered]))
        self.assertEqual(res_renum["created"], 0)
        self.assertEqual(res_renum["duplicates"], 1)

        # 2. Imported draft CAN be deleted (ignore_links_on_delete) and is NOT re-imported!
        del_id = "66666666-6666-6666-6666-666666666666"
        inv_del = self._make_invoice(
            invoice_id=del_id,
            invoice_number="INV-DELETE-1",
            vendor_name="Delete Test Contractor",
            role_id="role-del-1",
            total="300.00",
        )
        res_create = run_sync(trigger="manual", client=_StubTokuClient([inv_del]))
        self.assertEqual(res_create["created"], 1)
        created_pi_name = res_create["created_bills"][0]

        # Deleting the draft must succeed without LinkExistsError!
        frappe.delete_doc("Purchase Invoice", created_pi_name, ignore_permissions=True)
        self.assertFalse(frappe.db.exists("Purchase Invoice", created_pi_name))
        self.assertTrue(frappe.db.exists("Toku Invoice Sync Log", del_id))

        # Re-running sync must NOT recreate the deleted draft!
        res_after_del = run_sync(trigger="manual", client=_StubTokuClient([inv_del]))
        self.assertEqual(res_after_del["created"], 0)
        self.assertEqual(res_after_del["duplicates"], 1)

    def test_accounts_manager_and_system_manager_can_sync_and_non_manager_blocked(self) -> None:
        self._enable_settings()

        acct_mgr = _ensure_user_with_only_role("toku_acct_mgr@example.com", "Acct", "Accounts Manager")
        sys_mgr = _ensure_user_with_only_role("toku_sys_mgr@example.com", "Sys", "System Manager")
        employee = _ensure_user_with_only_role("toku_employee@example.com", "Emp", "Employee")

        # Accounts Manager runs full import (creating new Supplier + draft Purchase Invoice).
        frappe.set_user(acct_mgr)
        self.assertTrue(has_app_permission())
        inv_am = self._make_invoice(
            invoice_id="77777777-7777-7777-7777-777777777771",
            invoice_number="INV-AM-1",
            vendor_name="Accounts Manager Contractor",
            role_id="role-am-1",
            total="450.00",
        )
        res_am = run_sync(trigger="manual", client=_StubTokuClient([inv_am]))
        self.assertEqual(res_am["created"], 1)

        # System Manager also succeeds cleanly under service context.
        frappe.set_user(sys_mgr)
        self.assertTrue(has_app_permission())
        inv_sm = self._make_invoice(
            invoice_id="77777777-7777-7777-7777-777777777772",
            invoice_number="INV-SM-1",
            vendor_name="System Manager Contractor",
            role_id="role-sm-1",
            total="550.00",
        )
        res_sm = run_sync(trigger="manual", client=_StubTokuClient([inv_sm]))
        self.assertEqual(res_sm["created"], 1)

        # Non-manager (Employee) is denied app tile, test_connection, sync_now, and run_sync.
        frappe.set_user(employee)
        self.assertFalse(has_app_permission())
        with self.assertRaises(frappe.PermissionError):
            run_sync(trigger="manual", client=_StubTokuClient([]))
        with self.assertRaises(frappe.PermissionError):
            test_connection()
        with self.assertRaises(frappe.PermissionError):
            sync_now()

        # Verify whitelisted endpoints are POST-only.
        self.assertIn("POST", frappe.allowed_http_methods_for_whitelisted_func.get(test_connection, []))
        self.assertNotIn("GET", frappe.allowed_http_methods_for_whitelisted_func.get(test_connection, []))
        self.assertIn("POST", frappe.allowed_http_methods_for_whitelisted_func.get(sync_now, []))
        self.assertNotIn("GET", frappe.allowed_http_methods_for_whitelisted_func.get(sync_now, []))

    def test_disabled_and_on_hold_suppliers_skipped_not_bypassed(self) -> None:
        self._enable_settings()

        disabled_sup = frappe.new_doc("Supplier")
        disabled_sup.supplier_name = "Disabled Contractor Co"
        disabled_sup.supplier_type = "Company"
        disabled_sup.disabled = 1
        disabled_sup.insert(ignore_permissions=True)

        on_hold_sup = frappe.new_doc("Supplier")
        on_hold_sup.supplier_name = "On Hold Contractor Co"
        on_hold_sup.supplier_type = "Individual"
        on_hold_sup.email_id = "onhold@example.com"
        on_hold_sup.on_hold = 1
        on_hold_sup.insert(ignore_permissions=True)

        mapping = frappe.new_doc("Toku Vendor Mapping")
        mapping.company = self.company
        mapping.toku_role_in_org_id = "role-disabled-1"
        mapping.supplier = disabled_sup.name
        mapping.vendor_name = "Disabled Contractor Co"
        mapping.insert(ignore_permissions=True)

        inv_dis = self._make_invoice(
            invoice_id="88888888-8888-8888-8888-888888888881",
            invoice_number="INV-DIS-1",
            vendor_name="Disabled Contractor Co",
            role_id="role-disabled-1",
            total="100.00",
        )
        inv_hold = self._make_invoice(
            invoice_id="88888888-8888-8888-8888-888888888882",
            invoice_number="INV-HOLD-1",
            vendor_name="On Hold Contractor Co",
            role_id="role-hold-1",
            total="100.00",
        )
        inv_hold["contractorEmail"] = "onhold@example.com"
        res = run_sync(trigger="manual", client=_StubTokuClient([inv_dis, inv_hold]))
        self.assertEqual(res["created"], 0)
        self.assertEqual(res["skipped"], 2)
        self.assertEqual(res["failed"], 0)

        log_dis = frappe.get_doc("Toku Invoice Sync Log", inv_dis["invoiceId"])
        log_hold = frappe.get_doc("Toku Invoice Sync Log", inv_hold["invoiceId"])
        self.assertEqual(log_dis.status, "Skipped")
        self.assertIn("disabled", log_dis.reason.lower())
        self.assertEqual(log_hold.status, "Skipped")
        self.assertIn("on hold", log_hold.reason.lower())

    def test_tax_rule_and_reverse_charge_are_stripped_from_draft(self) -> None:
        self._enable_settings()

        # Enable ERPNext automatic tax template addition and create BOTH a standard Tax Rule
        # and a net-zero reverse-charge Purchase Taxes and Charges Template + Tax Rule.
        frappe.db.set_single_value("Accounts Settings", "add_taxes_from_taxes_and_charges_template", 1)

        rc_tpl_title = "Toku Test Reverse Charge"
        rc_tpl = frappe.get_doc(
            {
                "doctype": "Purchase Taxes and Charges Template",
                "title": rc_tpl_title,
                "company": self.company,
                "is_default": 1,
                "taxes": [
                    {
                        "charge_type": "On Net Total",
                        "account_head": self.expense_account,
                        "description": "RC +5%",
                        "rate": 5,
                        "add_deduct_tax": "Add",
                    },
                    {
                        "charge_type": "On Net Total",
                        "account_head": self.expense_account,
                        "description": "RC -5%",
                        "rate": 5,
                        "add_deduct_tax": "Deduct",
                    },
                ],
            }
        )
        rc_tpl.insert(ignore_permissions=True)

        tax_rule = frappe.get_doc(
            {
                "doctype": "Tax Rule",
                "tax_type": "Purchase",
                "purchase_tax_template": rc_tpl.name,
                "company": self.company,
                "priority": 1,
            }
        )
        tax_rule.insert(ignore_permissions=True)

        inv_rc = self._make_invoice(
            invoice_id="99999999-9999-9999-9999-999999999991",
            invoice_number="INV-RC-1",
            vendor_name="Reverse Charge Contractor",
            role_id="role-rc-1",
            total="750.00",
        )
        res = run_sync(trigger="manual", client=_StubTokuClient([inv_rc]))
        self.assertEqual(res["created"], 1)
        pi = frappe.get_doc("Purchase Invoice", res["created_bills"][0])
        self.assertEqual(pi.docstatus, 0)
        self.assertEqual(len(pi.taxes), 0)
        self.assertFalse(pi.taxes_and_charges)
        self.assertEqual(int(pi.apply_tds or 0), 0)
        self.assertEqual(Decimal(str(pi.grand_total)), Decimal("750.00"))

    def test_xss_sanitized_on_first_and_second_log_writes_and_huge_total_isolated(self) -> None:
        self._enable_settings()

        xss_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"
        xss_inv = self._make_invoice(
            invoice_id=xss_id,
            invoice_number="INV-<img src=x onerror=alert(1)>",
            vendor_name="Evil <script>alert(1)</script> Corp",
            role_id="role-xss-1",
            currency="USDC",  # skipped on first run, then retried on second run
            total="100.00",
        )
        huge_inv = self._make_invoice(
            invoice_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
            invoice_number="INV-HUGE-1",
            vendor_name="Huge Corp",
            role_id="role-huge-1",
            total="1E+30",
            lines=[{"description": "Huge", "quantity": "1", "unitAmount": "1E+30"}],
        )
        good_inv = self._make_invoice(
            invoice_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa3",
            invoice_number="INV-AFTER-HUGE",
            vendor_name="Good Contractor",
            role_id="role-good-1",
            total="250.00",
        )

        res1 = run_sync(trigger="manual", client=_StubTokuClient([xss_inv, huge_inv, good_inv]))
        self.assertEqual(res1["created"], 1)
        self.assertEqual(res1["skipped"], 2)
        self.assertEqual(res1["failed"], 0)

        # Second write on the same Skipped log row must also stay sanitized!
        res2 = run_sync(trigger="manual", client=_StubTokuClient([xss_inv]))
        self.assertEqual(res2["skipped"], 1)
        log = frappe.get_doc("Toku Invoice Sync Log", xss_id)
        for field in (log.vendor_name, log.invoice_number, log.bill_no, log.reason):
            self.assertNotIn("<", field or "")
            self.assertNotIn(">", field or "")

    def test_lock_site_scoped_contention_fail_closed_and_timeout_reraised(self) -> None:
        self._enable_settings()

        # 1. Lock key includes site name.
        self.assertIn(frappe.local.site, _sync_lock_key())

        # 2. Active lock blocks overlapping run.
        lock = frappe.cache.lock(_sync_lock_key(), timeout=60)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            res_locked = run_sync(trigger="scheduled", client=_StubTokuClient([]))
            self.assertEqual(res_locked["status"], "Locked")
        finally:
            lock.release()

        # 3. Cache lacking `.lock` fails closed and updates Toku Settings.
        real_cache = frappe.cache()

        class _NoLockCache:
            def __getattr__(self, item: str) -> Any:
                if item == "lock":
                    raise AttributeError(item)
                return getattr(real_cache, item)

        with patch("toku_erpnext.sync._get_cache", return_value=_NoLockCache()):
            res_fail = run_sync(trigger="scheduled", client=_StubTokuClient([]))
            self.assertEqual(res_fail["status"], "Failed")
            self.assertEqual(frappe.db.get_single_value("Toku Settings", "last_sync_status"), "Failed")

        # 4. JobTimeoutException must propagate, leaving log Importing with 0 bills,
        #    and the next sync must reclaim Importing and create exactly 1 draft bill.
        timeout_inv = self._make_invoice(
            invoice_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
            invoice_number="INV-TIMEOUT-1",
            total="100.00",
        )
        with patch(
            "toku_erpnext.sync._create_draft_purchase_invoice",
            side_effect=JobTimeoutException("rq worker timeout"),
        ):
            with self.assertRaises(JobTimeoutException):
                run_sync(trigger="scheduled", client=_StubTokuClient([timeout_inv]))

        interrupted_log = frappe.get_doc("Toku Invoice Sync Log", timeout_inv["invoiceId"])
        self.assertEqual(interrupted_log.status, "Importing")
        self.assertFalse(interrupted_log.purchase_invoice)

        res_reclaim = run_sync(trigger="scheduled", client=_StubTokuClient([timeout_inv]))
        self.assertEqual(res_reclaim["created"], 1)
        self.assertEqual(res_reclaim["failed"], 0)
        reclaimed_log = frappe.get_doc("Toku Invoice Sync Log", timeout_inv["invoiceId"])
        self.assertEqual(reclaimed_log.status, "Created")
        self.assertTrue(reclaimed_log.purchase_invoice)

        res_after_reclaim = run_sync(trigger="scheduled", client=_StubTokuClient([timeout_inv]))
        self.assertEqual(res_after_reclaim["created"], 0)
        self.assertEqual(res_after_reclaim["duplicates"], 1)

    def test_claim_committed_before_bill_insert_and_daily_full_reread(self) -> None:
        self._enable_settings()

        events: list[str] = []
        orig_create = frappe.get_attr("toku_erpnext.sync._create_draft_purchase_invoice")

        def _spy_commit():
            events.append("commit")

        def _spy_create(**kwargs):
            log_status = frappe.db.get_value(
                "Toku Invoice Sync Log", kwargs["draft"].invoice_id, "status"
            )
            events.append(f"create_pi:claim={log_status}")
            return orig_create(**kwargs)

        inv = self._make_invoice(
            invoice_id="cccccccc-cccc-cccc-cccc-ccccccccccc1",
            invoice_number="INV-COMMIT-ORDER",
            vendor_name="Commit Order Contractor",
            role_id="role-commit-1",
            total="99.00",
            updated_at="2026-03-03T10:00:00Z",
        )
        with (
            patch("toku_erpnext.sync._commit_sync_transaction", side_effect=_spy_commit),
            patch("toku_erpnext.sync._create_draft_purchase_invoice", side_effect=_spy_create),
        ):
            res = run_sync(trigger="manual", client=_StubTokuClient([inv]))

        self.assertEqual(res["created"], 1)
        # Claim commit must happen BEFORE create_pi, and create_pi sees status="Importing".
        self.assertIn("create_pi:claim=Importing", events)
        create_idx = events.index("create_pi:claim=Importing")
        self.assertIn("commit", events[:create_idx])
        self.assertIn("commit", events[create_idx + 1 :])

        # Scheduled hourly uses incremental (full_resync=False); scheduled daily uses full_resync=True.
        with patch("toku_erpnext.sync.run_sync") as mock_run:
            scheduled_hourly_sync()
            mock_run.assert_called_once_with(trigger="scheduled", full_resync=False)
        with patch(
            "toku_erpnext.sync.run_sync", return_value={"status": "Success"}
        ) as mock_run:
            scheduled_daily_sync()
            mock_run.assert_called_once_with(
                trigger="scheduled", full_resync=True, wait_for_lock_seconds=30
            )

    def test_savepoint_rollback_drops_rolled_back_supplier_from_sync_log(self) -> None:
        self._enable_settings()
        inv = self._make_invoice(
            invoice_id="dddddddd-dddd-dddd-dddd-ddddddddddd1",
            invoice_number="INV-ROLLBACK-SUP",
            vendor_name="Rolled Back Brand New Contractor",
            role_id="role-rollback-1",
            total="120.00",
        )
        # Fail inside _create_draft_purchase_invoice AFTER _resolve_or_create_supplier created a new Supplier.
        with patch(
            "toku_erpnext.sync._create_draft_purchase_invoice",
            side_effect=frappe.get_attr("toku_erpnext.sync.TokuInvoiceSkipError")(
                "Simulated verification failure"
            ),
        ):
            res = run_sync(trigger="manual", client=_StubTokuClient([inv]))

        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["failed"], 0)
        log = frappe.get_doc("Toku Invoice Sync Log", inv["invoiceId"])
        self.assertEqual(log.status, "Skipped")
        self.assertIn("Simulated verification failure", log.reason)
        self.assertFalse(log.supplier)

    def test_company_switch_requires_from_date_and_dedups_across_companies(self) -> None:
        self._enable_settings()

        # Import one invoice in the primary company.
        inv_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee1"
        inv = self._make_invoice(
            invoice_id=inv_id,
            invoice_number="INV-XCO-1",
            vendor_name="Cross Company Contractor",
            role_id="role-xco-1",
            total="320.00",
            updated_at="2026-03-04T10:00:00Z",
        )
        res1 = run_sync(trigger="manual", client=_StubTokuClient([inv]))
        self.assertEqual(res1["created"], 1)

        # Create a second company to test Company change rules.
        second_co_name = "Beta Test Subsidiary"
        if not frappe.db.exists("Company", second_co_name):
            co = frappe.get_doc(
                {
                    "doctype": "Company",
                    "company_name": second_co_name,
                    "abbr": "BTS",
                    "default_currency": "USD",
                    "country": "United States",
                }
            )
            co.insert(ignore_permissions=True)

        second_exp = frappe.get_all(
            "Account",
            filters={
                "company": second_co_name,
                "root_type": "Expense",
                "is_group": 0,
                "disabled": 0,
                "account_type": ["not in", sorted(OWN_EXPENSE_ACCOUNT_TYPES)],
            },
            pluck="name",
            limit=1,
        )[0]

        # Switching Company while enabled without sync_from_date must raise ValidationError.
        settings = frappe.get_single("Toku Settings")
        settings.company = second_co_name
        settings.expense_account = second_exp
        settings.reimbursements_expense_account = ""
        settings.sync_from_date = None
        with self.assertRaises(frappe.ValidationError):
            settings.save(ignore_permissions=True)

        # With sync_from_date set, save succeeds, watermark resets, and prior invoice stays deduped.
        settings.reload()
        settings.company = second_co_name
        settings.expense_account = second_exp
        settings.reimbursements_expense_account = ""
        settings.sync_from_date = "2026-03-01"
        settings.save(ignore_permissions=True)
        self.assertFalse(settings.last_synced_updated_at)

        res2 = run_sync(trigger="manual", client=_StubTokuClient([inv]))
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["duplicates"], 1)

    def test_same_name_contractors_get_distinct_individual_suppliers_with_email(self) -> None:
        self._enable_settings()

        inv_alex1 = self._make_invoice(
            invoice_id="ffffffff-ffff-ffff-ffff-fffffffffff1",
            invoice_number="INV-ALEX-1",
            vendor_name="Alex Kim",
            role_id="role-alex-seat-0001",
            total="400.00",
        )
        inv_alex1["contractorEmail"] = "alex1@example.com"

        inv_alex2 = self._make_invoice(
            invoice_id="ffffffff-ffff-ffff-ffff-fffffffffff2",
            invoice_number="INV-ALEX-2",
            vendor_name="Alex Kim",
            role_id="role-alex-seat-0002",
            total="600.00",
        )
        inv_alex2["contractorEmail"] = "alex2@example.com"

        res = run_sync(trigger="manual", client=_StubTokuClient([inv_alex1, inv_alex2]))
        self.assertEqual(res["created"], 2)
        self.assertEqual(res["failed"], 0)

        pi1 = frappe.get_doc("Purchase Invoice", res["created_bills"][0])
        pi2 = frappe.get_doc("Purchase Invoice", res["created_bills"][1])
        self.assertNotEqual(pi1.supplier, pi2.supplier)

        sup1 = frappe.get_doc("Supplier", pi1.supplier)
        sup2 = frappe.get_doc("Supplier", pi2.supplier)
        self.assertEqual(sup1.supplier_type, "Individual")
        self.assertEqual(sup2.supplier_type, "Individual")
        self.assertEqual(sup1.email_id, "alex1@example.com")
        self.assertEqual(sup2.email_id, "alex2@example.com")

    def test_same_name_contractors_with_long_emails_and_long_vendor_name(self) -> None:
        self._enable_settings()

        shared_name = "Jordan Rivera Advisory Services"
        inv1 = self._make_invoice(
            invoice_id="12345678-1234-4123-8123-123456789001",
            invoice_number="INV-LONG-1",
            vendor_name=shared_name,
            role_id="11111111-aaaa-4bbb-8ccc-000000000001",
            total="150.00",
        )
        inv1["contractorEmail"] = "jordan.first.contractor@long-domain-example-testing.example.com"

        inv2 = self._make_invoice(
            invoice_id="12345678-1234-4123-8123-123456789002",
            invoice_number="INV-LONG-2",
            vendor_name=shared_name,
            role_id="22222222-aaaa-4bbb-8ccc-000000000002",
            total="250.75",
        )
        inv2["contractorEmail"] = "jordan.second.contractor@long-domain-example-testing.example.com"

        inv3 = self._make_invoice(
            invoice_id="12345678-1234-4123-8123-123456789003",
            invoice_number="INV-LONG-3",
            vendor_name="International Distributed Contractor Engineering Consulting Holdings Limited LLC",
            role_id="99999999-aaaa-4bbb-8ccc-dddddddddddd",
            total="300.00",
        )
        inv3["contractorEmail"] = "billing@international-distributed-engineering.example.com"

        res = run_sync(trigger="manual", client=_StubTokuClient([inv1, inv2, inv3]))
        self.assertEqual(res["created"], 3)
        self.assertEqual(res["failed"], 0)

        pis = [frappe.get_doc("Purchase Invoice", name) for name in res["created_bills"]]
        self.assertEqual(len({pi.supplier for pi in pis}), 3)
        for pi in pis:
            self.assertLessEqual(len(pi.supplier), 64)
            sup = frappe.get_doc("Supplier", pi.supplier)
            self.assertEqual(sup.supplier_type, "Individual")

    def test_gbp_invoice_disables_rounded_total_for_exact_payable_amount(self) -> None:
        frappe.db.set_value("Currency", "GBP", "enabled", 1)
        uk_co_name = "UK Rounding Test Ltd"
        if not frappe.db.exists("Company", uk_co_name):
            frappe.get_doc(
                {
                    "doctype": "Company",
                    "company_name": uk_co_name,
                    "abbr": "URT",
                    "default_currency": "GBP",
                    "country": "United Kingdom",
                }
            ).insert(ignore_permissions=True)

        uk_exp = frappe.get_all(
            "Account",
            filters={
                "company": uk_co_name,
                "root_type": "Expense",
                "is_group": 0,
                "disabled": 0,
                "account_type": ["not in", sorted(OWN_EXPENSE_ACCOUNT_TYPES)],
            },
            pluck="name",
            limit=1,
        )[0]

        settings = frappe.get_single("Toku Settings")
        settings.enabled = 1
        settings.company = uk_co_name
        settings.expense_account = uk_exp
        settings.reimbursements_expense_account = ""
        settings.sync_from_date = "2026-01-01"
        settings.save(ignore_permissions=True)

        inv_gbp = self._make_invoice(
            invoice_id="12121212-1212-1212-1212-121212121212",
            invoice_number="INV-GBP-10040",
            vendor_name="London Dev Ltd",
            role_id="role-gbp-1",
            currency="GBP",
            total="100.40",
        )
        inv_gbp["contractorEmail"] = "ukdev@example.com"

        res = run_sync(trigger="manual", client=_StubTokuClient([inv_gbp]))
        self.assertEqual(res["created"], 1)
        pi = frappe.get_doc("Purchase Invoice", res["created_bills"][0])
        self.assertEqual(pi.currency, "GBP")
        self.assertEqual(int(pi.disable_rounded_total or 0), 1)
        self.assertEqual(Decimal(str(pi.grand_total)), Decimal("100.40"))
        self.assertEqual(Decimal(str(pi.rounded_total or 0)), Decimal("0"))
        self.assertEqual(Decimal(str(pi.rounding_adjustment or 0)), Decimal("0"))

    def test_company_payment_terms_template_does_not_overwrite_toku_due_date(self) -> None:
        self._enable_settings()

        term_name = "Toku Test Net 60"
        if not frappe.db.exists("Payment Term", term_name):
            frappe.get_doc(
                {
                    "doctype": "Payment Term",
                    "payment_term_name": term_name,
                    "invoice_portion": 100,
                    "due_date_based_on": "Day(s) after invoice date",
                    "credit_days": 60,
                }
            ).insert(ignore_permissions=True)

        tpl_name = "Toku Test Net 60 Template"
        if not frappe.db.exists("Payment Terms Template", tpl_name):
            frappe.get_doc(
                {
                    "doctype": "Payment Terms Template",
                    "template_name": tpl_name,
                    "terms": [
                        {
                            "payment_term": term_name,
                            "invoice_portion": 100,
                            "due_date_based_on": "Day(s) after invoice date",
                            "credit_days": 60,
                        }
                    ],
                }
            ).insert(ignore_permissions=True)

        frappe.db.set_value("Company", self.company, "payment_terms", tpl_name)

        inv_terms = self._make_invoice(
            invoice_id="13131313-1313-1313-1313-131313131313",
            invoice_number="INV-TERMS-1",
            vendor_name="Terms Test Contractor",
            role_id="role-terms-1",
            total="275.00",
        )
        inv_terms["contractorEmail"] = "terms@example.com"

        res = run_sync(trigger="manual", client=_StubTokuClient([inv_terms]))
        self.assertEqual(res["created"], 1)
        pi = frappe.get_doc("Purchase Invoice", res["created_bills"][0])
        self.assertEqual(str(pi.due_date), "2026-03-15")
        self.assertFalse(pi.payment_terms_template)
