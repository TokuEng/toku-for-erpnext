"""Controller for Toku Settings (Single DocType)."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

from toku_erpnext.client import TokuAuthError, validate_api_key_format
from toku_erpnext.sync import validate_expense_account


def _is_masked_password(value: str | None) -> bool:
    return bool(value) and set(value) == {"*"}


class TokuSettings(Document):
    def validate(self) -> None:
        previous_company = (frappe.db.get_single_value("Toku Settings", "company") or "").strip()
        previous_from_date = str(frappe.db.get_single_value("Toku Settings", "sync_from_date") or "").strip()
        current_company = (self.company or "").strip()
        current_from_date = str(self.sync_from_date or "").strip()

        raw_key = self.api_key
        if raw_key and not _is_masked_password(raw_key):
            try:
                self.api_key = validate_api_key_format(raw_key)
            except TokuAuthError as exc:
                frappe.throw(str(exc))

        if current_company and not frappe.db.exists("Company", current_company):
            frappe.throw(_("Selected Company does not exist."))

        company_changed = bool(previous_company and current_company and previous_company != current_company)
        if company_changed or previous_from_date != current_from_date:
            self.last_synced_updated_at = ""

        if company_changed and self.enabled and not current_from_date:
            frappe.throw(
                _(
                    "When changing Company, set Import Invoices From Date to the cutover date "
                    "for the new Company before enabling sync. Previously imported Toku invoices "
                    "remain deduplicated across all companies."
                )
            )

        if self.expense_account:
            if not current_company:
                frappe.throw(_("Select a Company before choosing a Contractor Expense Account."))
            validate_expense_account(current_company, self.expense_account, "Contractor Expense Account")

        if self.reimbursements_expense_account:
            if not current_company:
                frappe.throw(_("Select a Company before choosing a Reimbursements Expense Account."))
            validate_expense_account(
                current_company,
                self.reimbursements_expense_account,
                "Reimbursements Expense Account",
            )

        if self.enabled:
            if not raw_key:
                frappe.throw(_("Enter a Toku API key before enabling sync."))
            has_new_key = not _is_masked_password(raw_key)
            has_saved_key = bool(self.get_password("api_key", raise_exception=False))
            if not has_new_key and not has_saved_key:
                frappe.throw(_("Enter a Toku API key before enabling sync."))
            if not current_company:
                frappe.throw(_("Select a Company before enabling sync."))
            if not self.expense_account:
                frappe.throw(_("Select a Contractor Expense Account before enabling sync."))
