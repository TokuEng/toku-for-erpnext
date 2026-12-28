"""Synchronize approved Toku contractor invoices into ERPNext draft Purchase Invoices."""

from __future__ import annotations

import contextlib
import math
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime, strip_html_tags

from toku_erpnext.bills import (
    ERPNEXT_BILL_NO_MAX_LEN,
    OWN_EXPENSE_ACCOUNT_TYPES,
    ReadyBillDraft,
    SkippedBillDraft,
    build_bill_draft,
    document_number_for,
    erpnext_currency_places,
    format_decimal,
    mark_of,
    parse_decimal,
    vendor_name_for,
)
from toku_erpnext.client import TokuAPIError, TokuAuthError, TokuClient, redact_secret

try:
    from rq.timeouts import JobTimeoutException
except Exception:  # pragma: no cover - rq is installed in Frappe runtimes

    class JobTimeoutException(BaseException):  # type: ignore[no-redef]
        pass


SYNC_LOCK_KEY = "toku_erpnext:contractor_invoice_sync"
SYNC_LOCK_TIMEOUT_SECONDS = 600
SYNC_OVERLAP_MINUTES = 5
DAILY_LOCK_WAIT_SECONDS = 30
SYNC_PAGE_LIMIT = 100
ALLOWED_ROLES = ("System Manager", "Accounts Manager")
MAX_INVOICE_ID_LEN = 140

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_FINAL_LOG_STATUSES = ("Created", "Duplicate")


class TokuSyncLockUnavailableError(RuntimeError):
    """Raised when the site cache does not provide a distributed lock."""


class TokuSyncLockLostError(RuntimeError):
    """Raised when an active sync loses ownership of its distributed lock."""


class TokuInvoiceSkipError(Exception):
    """Raised when a single invoice cannot be imported safely and should be skipped."""


def _sanitize_text(value: Any, max_len: int | None = None) -> str:
    """Strip HTML tags, raw angle brackets, and control characters from external text."""
    if value is None:
        return ""
    text = strip_html_tags(str(value))
    text = text.replace("<", "").replace(">", "")
    text = _CONTROL_CHARS_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if max_len is not None and len(text) > max_len:
        return text[:max_len].strip()
    return text


def _decimal_from_db_amount(value: Any) -> Decimal | None:
    """Convert a database-returned numeric amount into an exact unrounded Decimal."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    return parse_decimal(value)


def _parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _since_with_overlap(watermark: str | None) -> str | None:
    parsed = _parse_iso_utc(watermark)
    if parsed is None:
        return None
    return _format_iso_utc(parsed - timedelta(minutes=SYNC_OVERLAP_MINUTES))


def _commit_sync_transaction() -> None:
    """Commit the current per-invoice or claim transaction outside isolated test rollbacks.

    Per-invoice commits are required so the database-unique claim is persisted before
    inserting each draft Purchase Invoice, and so long backfills preserve progress.
    """
    if not frappe.flags.in_test or getattr(frappe.flags, "toku_erpnext_test_commit", False):
        frappe.db.commit()  # nosemgrep: frappe-manual-commit


def _refresh_read_snapshot() -> None:
    """End any implicit read transaction so MariaDB starts a fresh snapshot after locking."""
    if not frappe.flags.in_test:
        frappe.db.rollback()


def assert_manager_access(*, write: bool = True) -> None:
    """Enforce that only System Manager or Accounts Manager may access Toku settings or sync."""
    frappe.only_for(ALLOWED_ROLES)
    perm_type = "write" if write else "read"
    frappe.has_permission("Toku Settings", perm_type, throw=True)


def validate_expense_account(company: str, account: str, label: str) -> None:
    """Validate that an account is an active, non-group, non-frozen Expense account for `company`."""
    row = frappe.db.get_value(
        "Account",
        account,
        ["name", "company", "root_type", "is_group", "disabled", "freeze_account", "account_type"],
        as_dict=True,
    )
    if not row:
        frappe.throw(_("{0} '{1}' does not exist.").format(label, account))
    if row.company != company:
        frappe.throw(_("{0} '{1}' does not belong to Company '{2}'.").format(label, account, company))
    if row.root_type != "Expense":
        frappe.throw(_("{0} '{1}' must be an Expense account.").format(label, account))
    if row.is_group:
        frappe.throw(_("{0} '{1}' cannot be a group account.").format(label, account))
    if row.disabled:
        frappe.throw(_("{0} '{1}' is disabled.").format(label, account))
    if row.freeze_account == "Yes":
        frappe.throw(_("{0} '{1}' is frozen.").format(label, account))
    if (row.account_type or "") in OWN_EXPENSE_ACCOUNT_TYPES:
        frappe.throw(
            _("{0} '{1}' has account type '{2}', which cannot be used on contractor bills.").format(
                label, account, row.account_type
            )
        )


def _get_enabled_uom() -> str:
    """Return 'Nos', 'Unit', or the first enabled UOM in ERPNext."""
    uoms = frappe.get_all(
        "UOM", filters={"enabled": 1}, pluck="name", order_by="name asc", limit=500
    )
    for preferred in ("Nos", "Unit"):
        if preferred in uoms:
            return preferred
    if uoms:
        return str(uoms[0])
    frappe.throw(
        _("ERPNext has no enabled Unit of Measure for bill lines. Enable one such as 'Nos' first.")
    )
    return "Nos"  # pragma: no cover


def _get_default_supplier_group() -> str | None:
    group = frappe.db.get_single_value("Buying Settings", "supplier_group")
    if group and frappe.db.exists("Supplier Group", group):
        return str(group)
    groups = frappe.get_all(
        "Supplier Group",
        filters={"is_group": 0},
        pluck="name",
        order_by="name asc",
        limit=10,
    )
    if groups:
        return str(groups[0])
    any_group = frappe.get_all("Supplier Group", pluck="name", order_by="name asc", limit=1)
    return str(any_group[0]) if any_group else None


def _get_currency_places(currency: str, cache: dict[str, int | None]) -> int | None:
    if currency in cache:
        return cache[currency]
    row = frappe.db.get_value(
        "Currency",
        currency,
        ["name", "enabled", "number_format"],
        as_dict=True,
    )
    if not row or not cint(row.enabled):
        cache[currency] = None
        return None
    places = erpnext_currency_places(row.number_format)
    cache[currency] = places
    return places


def _save_vendor_mapping(
    *,
    company: str,
    role_in_org_id: str,
    supplier: str,
    vendor_name: str,
    contractor_email: str | None,
) -> None:
    clean_vendor_name = _sanitize_text(vendor_name, max_len=140)
    clean_email = _sanitize_text(contractor_email, max_len=140) if contractor_email else ""
    existing = frappe.db.get_value(
        "Toku Vendor Mapping",
        {"company": company, "toku_role_in_org_id": role_in_org_id},
        "name",
    )
    if existing:
        doc = frappe.get_doc("Toku Vendor Mapping", existing)
        doc.supplier = supplier
        doc.vendor_name = clean_vendor_name
        doc.contractor_email = clean_email
        doc.save(ignore_permissions=True)
    else:
        doc = frappe.new_doc("Toku Vendor Mapping")
        doc.company = company
        doc.toku_role_in_org_id = role_in_org_id
        doc.supplier = supplier
        doc.vendor_name = clean_vendor_name
        doc.contractor_email = clean_email
        doc.insert(ignore_permissions=True)


def _assert_supplier_usable(supplier_row: dict[str, Any], *, mapped: bool) -> None:
    name = str(supplier_row["name"])
    if cint(supplier_row.get("disabled")):
        if mapped:
            raise TokuInvoiceSkipError(
                f"Mapped ERPNext Supplier '{name}' is disabled. Enable it or update Toku Vendor Mapping."
            )
        raise TokuInvoiceSkipError(
            f"Matching ERPNext Supplier '{name}' is disabled. "
            "Enable it or map an active Supplier in Toku Vendor Mapping."
        )
    if cint(supplier_row.get("on_hold")):
        if mapped:
            raise TokuInvoiceSkipError(
                f"Mapped ERPNext Supplier '{name}' is on hold. "
                "Release the hold or update Toku Vendor Mapping."
            )
        raise TokuInvoiceSkipError(
            f"Matching ERPNext Supplier '{name}' is on hold. "
            "Release the hold or map an active Supplier in Toku Vendor Mapping."
        )


def _resolve_or_create_supplier(
    *,
    company: str,
    role_in_org_id: str,
    vendor_name: str,
    contractor_email: str | None,
    currency: str,
) -> str:
    """Resolve an active ERPNext Supplier by mapping or unique email, else create a new Individual Supplier.

    Never matches an existing Supplier by name alone, so two contractors who share a name
    never get billed to the same ERPNext Supplier.
    """
    clean_vendor_name = _sanitize_text(vendor_name, max_len=140) or "Contractor"
    clean_email = _sanitize_text(contractor_email, max_len=140) if contractor_email else None

    # 1. Existing per-company Toku Vendor Mapping for this contractor seat.
    mapped_supplier = frappe.db.get_value(
        "Toku Vendor Mapping",
        {"company": company, "toku_role_in_org_id": role_in_org_id},
        "supplier",
    )
    if mapped_supplier:
        row = frappe.db.get_value(
            "Supplier",
            mapped_supplier,
            ["name", "disabled", "on_hold"],
            as_dict=True,
        )
        if row:
            _assert_supplier_usable(row, mapped=True)
            return str(row.name)

    # 2. Unique existing Supplier with the exact same email_id (including disabled/on-hold check).
    if clean_email:
        by_email = frappe.get_all(
            "Supplier",
            filters={"email_id": clean_email},
            fields=["name", "disabled", "on_hold"],
            order_by="creation asc",
            limit=2,
        )
        if len(by_email) == 1:
            _assert_supplier_usable(by_email[0], mapped=False)
            supplier_name = str(by_email[0].name)
            _save_vendor_mapping(
                company=company,
                role_in_org_id=role_in_org_id,
                supplier=supplier_name,
                vendor_name=clean_vendor_name,
                contractor_email=clean_email,
            )
            return supplier_name

    # 3. Create a new Individual Supplier with a disambiguated name within Contact-safe 64 chars.
    base_prefix = clean_vendor_name[:40].strip() or "Contractor"
    existing_rows = frappe.get_all(
        "Supplier",
        or_filters={
            "supplier_name": ["like", f"{base_prefix}%"],
            "name": ["like", f"{base_prefix}%"],
        },
        fields=["name", "supplier_name"],
        limit=200,
    )
    existing_names: list[str] = []
    for row in existing_rows:
        if row.get("name"):
            existing_names.append(str(row["name"]))
        if row.get("supplier_name"):
            existing_names.append(str(row["supplier_name"]))

    chosen_name = vendor_name_for(clean_vendor_name, clean_email, role_in_org_id, existing_names)

    supplier_doc = frappe.new_doc("Supplier")
    supplier_doc.flags.ignore_permissions = True
    supplier_doc.supplier_name = chosen_name
    supplier_doc.supplier_type = "Individual"
    if clean_email and supplier_doc.meta.get_field("email_id"):
        supplier_doc.email_id = clean_email
    supplier_group = _get_default_supplier_group()
    if supplier_group:
        supplier_doc.supplier_group = supplier_group
    if currency and frappe.db.exists("Currency", currency):
        supplier_doc.default_currency = currency
    supplier_doc.insert(ignore_permissions=True)

    _save_vendor_mapping(
        company=company,
        role_in_org_id=role_in_org_id,
        supplier=str(supplier_doc.name),
        vendor_name=clean_vendor_name,
        contractor_email=clean_email,
    )
    return str(supplier_doc.name)


def _find_existing_purchase_invoice_by_mark(
    invoice_id: str,
    *,
    exclude_name: str | None = None,
) -> dict[str, Any] | None:
    """Find any Purchase Invoice whose bill_no equals or ends with the invoice's TK mark."""
    mark = mark_of(invoice_id)
    fields = ["name", "company", "docstatus", "bill_no", "supplier", "grand_total", "currency"]
    for op, value in (("=", mark), ("like", f"% {mark}")):
        filters: dict[str, Any] = {"bill_no": [op, value]}
        if exclude_name:
            filters["name"] = ["!=", exclude_name]
        rows = frappe.get_all(
            "Purchase Invoice",
            filters=filters,
            fields=fields,
            order_by="docstatus asc, creation asc",
            limit=1,
        )
        if rows:
            return dict(rows[0])
    return None


def _lookup_existing_purchase_invoice(
    bill_no_candidates: list[str],
    invoice_id: str,
    *,
    exclude_name: str | None = None,
) -> dict[str, Any] | None:
    """Check exact bill_no candidates first, then deterministic invoice mark across all companies."""
    clean_candidates = [c for c in dict.fromkeys(bill_no_candidates) if c]
    fields = ["name", "company", "docstatus", "bill_no", "supplier", "grand_total", "currency"]

    if clean_candidates:
        filters: dict[str, Any] = {"bill_no": ["in", clean_candidates]}
        if exclude_name:
            filters["name"] = ["!=", exclude_name]
        rows = frappe.get_all(
            "Purchase Invoice",
            filters=filters,
            fields=fields,
            order_by="docstatus asc, creation asc",
            limit=1,
        )
        if rows:
            return dict(rows[0])

    return _find_existing_purchase_invoice_by_mark(invoice_id, exclude_name=exclude_name)


def _format_existing_pi_reason(existing_pi: dict[str, Any]) -> str:
    pi_name = str(existing_pi["name"])
    pi_company = _sanitize_text(existing_pi.get("company") or "")
    docstatus = cint(existing_pi.get("docstatus"))
    if docstatus == 2:
        return (
            f"A cancelled Purchase Invoice ({pi_name}) already exists for this Toku invoice "
            f"in Company {pi_company}. Toku will not create another draft bill."
        )
    if docstatus == 1:
        return (
            f"Submitted Purchase Invoice {pi_name} already exists for this Toku invoice "
            f"in Company {pi_company}."
        )
    return f"Draft Purchase Invoice {pi_name} already exists for this Toku invoice in Company {pi_company}."


def _save_sync_log(
    *,
    company: str,
    toku_invoice_id: str,
    invoice_number: str,
    bill_no: str,
    status: str,
    purchase_invoice: str | None = None,
    supplier: str | None = None,
    vendor_name: str = "",
    invoice_date: str | None = None,
    due_date: str | None = None,
    currency: str = "",
    amount: str = "",
    reason: str = "",
    claim_token: str | None = None,
) -> None:
    """Persist a sanitized Toku Invoice Sync Log row using Document save (never raw db.set_value)."""
    safe_supplier = supplier if (supplier and frappe.db.exists("Supplier", supplier)) else None
    safe_pi = (
        purchase_invoice
        if (purchase_invoice and frappe.db.exists("Purchase Invoice", purchase_invoice))
        else None
    )

    payload: dict[str, Any] = {
        "company": company,
        "toku_invoice_id": toku_invoice_id,
        "invoice_number": _sanitize_text(invoice_number, max_len=140),
        "bill_no": _sanitize_text(bill_no, max_len=140),
        "status": status,
        "purchase_invoice": safe_pi,
        "supplier": safe_supplier,
        "vendor_name": _sanitize_text(vendor_name, max_len=140),
        "invoice_date": invoice_date or None,
        "due_date": due_date or None,
        "currency": _sanitize_text(currency, max_len=20),
        "amount": _sanitize_text(amount, max_len=40),
        "synced_at": now_datetime(),
        "reason": _sanitize_text(reason, max_len=1000),
    }
    if claim_token is not None:
        payload["claim_token"] = _sanitize_text(claim_token, max_len=64)

    if frappe.db.exists("Toku Invoice Sync Log", toku_invoice_id):
        doc = frappe.get_doc("Toku Invoice Sync Log", toku_invoice_id)
        for field, value in payload.items():
            if field != "toku_invoice_id":
                setattr(doc, field, value)
        doc.save(ignore_permissions=True)
    else:
        doc = frappe.new_doc("Toku Invoice Sync Log")
        for field, value in payload.items():
            setattr(doc, field, value)
        doc.insert(ignore_permissions=True)


def _claim_invoice_for_import(
    *,
    company: str,
    toku_invoice_id: str,
    invoice_number: str,
    bill_no: str,
    vendor_name: str,
    invoice_date: str | None,
    due_date: str | None,
    currency: str,
    amount: str,
    claim_token: str,
    reclaimed: bool = False,
) -> bool:
    """Atomically claim `toku_invoice_id` with a per-run fencing token before creating a draft bill."""
    existing = frappe.db.get_value(
        "Toku Invoice Sync Log",
        toku_invoice_id,
        ["status"],
        as_dict=True,
        for_update=True,
    )
    if existing and existing.status in _FINAL_LOG_STATUSES:
        return False
    if existing and existing.status == "Importing" and not reclaimed:
        return False

    try:
        _save_sync_log(
            company=company,
            toku_invoice_id=toku_invoice_id,
            invoice_number=invoice_number,
            bill_no=bill_no,
            status="Importing",
            vendor_name=vendor_name,
            invoice_date=invoice_date,
            due_date=due_date,
            currency=currency,
            amount=amount,
            reason=(
                "Reclaimed after a previous interrupted sync."
                if reclaimed
                else "Import in progress."
            ),
            claim_token=claim_token,
        )
        _commit_sync_transaction()
        return True
    except frappe.DuplicateEntryError:
        return False


def _assert_claim_still_owned(toku_invoice_id: str, claim_token: str) -> None:
    """Verify inside Tx 2 (with FOR UPDATE) that this run still owns the claim before committing."""
    row = frappe.db.get_value(
        "Toku Invoice Sync Log",
        toku_invoice_id,
        ["status", "claim_token"],
        as_dict=True,
        for_update=True,
    )
    if not row or row.status != "Importing" or (row.claim_token or "") != claim_token:
        raise TokuSyncLockLostError(
            f"Toku invoice {toku_invoice_id} claim was superseded by another sync run."
        )


def _get_payable_account(supplier: str, company: str) -> tuple[str | None, str | None]:
    """Resolve the Supplier's payable account for `company` (falling back to Company default)."""
    account = frappe.db.get_value(
        "Party Account",
        {"parenttype": "Supplier", "parent": supplier, "company": company},
        "account",
    )
    if not account:
        account = frappe.db.get_value("Company", company, "default_payable_account")
    if not account:
        return None, None
    currency = frappe.db.get_value("Account", account, "account_currency")
    return str(account), (str(currency) if currency else None)


def _create_draft_purchase_invoice(
    *,
    company: str,
    supplier: str,
    draft: ReadyBillDraft,
    uom: str,
) -> str:
    """Create a DRAFT (docstatus=0) Purchase Invoice and verify persisted totals, dates, and zero taxes."""
    pi = frappe.new_doc("Purchase Invoice")
    pi.flags.ignore_permissions = True
    pi.flags.dont_auto_add_taxes = True
    pi.company = company
    pi.supplier = supplier
    credit_to, party_account_currency = _get_payable_account(supplier, company)
    if credit_to:
        pi.credit_to = credit_to
        if party_account_currency:
            pi.party_account_currency = party_account_currency
    pi.posting_date = draft.invoice_date
    pi.set_posting_time = 1
    pi.bill_date = draft.invoice_date
    pi.due_date = draft.due_date
    pi.bill_no = draft.bill_no
    pi.currency = draft.currency
    pi.is_return = 0
    pi.disable_rounded_total = 1
    pi.ignore_pricing_rule = 1
    pi.ignore_default_payment_terms_template = 1
    pi.payment_terms_template = ""
    pi.payment_schedule = []
    pi.taxes_and_charges = ""
    pi.taxes = []
    pi.apply_tds = 0
    pi.tax_withholding_category = ""
    if pi.meta.get_field("tax_withholding_group"):
        pi.tax_withholding_group = ""
    pi.discount_amount = 0
    pi.additional_discount_percentage = 0
    pi.remarks = _sanitize_text(
        f"Imported from Toku contractor invoice {draft.invoice_number} ({draft.invoice_id}).",
        max_len=500,
    )

    for line in draft.lines:
        pi.append(
            "items",
            {
                "item_name": _sanitize_text(line.item_name, max_len=140) or "Contractor service",
                "description": _sanitize_text(line.memo, max_len=500) or "Contractor service",
                "qty": 1,
                "uom": uom,
                "stock_uom": uom,
                "conversion_factor": 1,
                "rate": float(line.amount),
                "expense_account": line.account_id,
                "item_tax_template": "",
            },
        )

    pi.set_missing_values()

    # Clear any defaults populated by Supplier, Company payment terms, or Tax Rules before insert.
    pi.disable_rounded_total = 1
    pi.ignore_pricing_rule = 1
    pi.ignore_default_payment_terms_template = 1
    pi.payment_terms_template = ""
    pi.payment_schedule = []
    pi.taxes_and_charges = ""
    pi.taxes = []
    pi.apply_tds = 0
    pi.tax_withholding_category = ""
    if pi.meta.get_field("tax_withholding_group"):
        pi.tax_withholding_group = ""
    pi.discount_amount = 0
    pi.additional_discount_percentage = 0
    pi.posting_date = draft.invoice_date
    pi.bill_date = draft.invoice_date
    pi.due_date = draft.due_date
    pi.bill_no = draft.bill_no
    pi.currency = draft.currency
    pi.flags.dont_auto_add_taxes = True
    pi.calculate_taxes_and_totals()

    pi.insert(ignore_permissions=True)

    # ERPNext Tax Rules can populate taxes_and_charges via update_if_missing during validate()
    # even when dont_auto_add_taxes prevents tax rows from being appended. Clear it when empty.
    if not pi.get("taxes") and pi.get("taxes_and_charges"):
        pi.db_set("taxes_and_charges", "", update_modified=False)

    # Reload from database and verify exact persisted state.
    saved = frappe.get_doc("Purchase Invoice", pi.name)

    if cint(saved.docstatus) != 0:
        raise TokuInvoiceSkipError(
            f"ERPNext did not keep Purchase Invoice {saved.name} as a draft (docstatus={saved.docstatus})."
        )
    if str(saved.currency or "").upper() != draft.currency:
        raise TokuInvoiceSkipError(
            f"ERPNext currency ({saved.currency}) does not match Toku invoice currency ({draft.currency})."
        )
    if str(saved.due_date) != draft.due_date:
        raise TokuInvoiceSkipError(
            f"ERPNext changed due date to {saved.due_date} instead of Toku due date {draft.due_date}."
        )
    if str(saved.bill_date) != draft.invoice_date:
        raise TokuInvoiceSkipError(
            f"ERPNext changed bill date to {saved.bill_date} instead of Toku date {draft.invoice_date}."
        )
    if not cint(saved.get("disable_rounded_total")):
        raise TokuInvoiceSkipError(
            "ERPNext enabled rounded total on the draft bill; skipping to protect payable amount."
        )
    rounded_total = _decimal_from_db_amount(saved.get("rounded_total") or 0)
    rounding_adj = _decimal_from_db_amount(saved.get("rounding_adjustment") or 0)
    if (
        rounded_total is None
        or rounded_total != Decimal("0")
        or rounding_adj is None
        or rounding_adj != Decimal("0")
    ):
        raise TokuInvoiceSkipError(
            "ERPNext applied total rounding to the draft bill; skipping to protect payable amount."
        )
    if saved.get("taxes"):
        raise TokuInvoiceSkipError(
            "ERPNext added automatic tax rows to the draft bill; skipping to protect bill totals."
        )
    if saved.get("taxes_and_charges"):
        raise TokuInvoiceSkipError(
            "ERPNext attached a tax template to the draft bill; skipping to protect bill totals."
        )
    if cint(saved.get("apply_tds")) or saved.get("tax_withholding_category"):
        raise TokuInvoiceSkipError(
            "ERPNext enabled tax withholding on the draft bill; skipping to protect bill totals."
        )
    discount_amount = _decimal_from_db_amount(saved.get("discount_amount") or 0)
    discount_pct = _decimal_from_db_amount(saved.get("additional_discount_percentage") or 0)
    if (
        discount_amount is None
        or discount_amount != Decimal("0")
        or discount_pct is None
        or discount_pct != Decimal("0")
    ):
        raise TokuInvoiceSkipError(
            "ERPNext applied an automatic discount to the draft bill; skipping to protect bill totals."
        )

    saved_grand_total = _decimal_from_db_amount(saved.grand_total)
    saved_net_total = _decimal_from_db_amount(saved.net_total)
    if saved_grand_total is None or saved_grand_total != draft.total:
        raise TokuInvoiceSkipError(
            f"ERPNext calculated grand total {saved.grand_total} instead of expected Toku total "
            f"{format_decimal(draft.total, draft.places)}."
        )
    if saved_net_total is None or saved_net_total != draft.total:
        raise TokuInvoiceSkipError(
            f"ERPNext calculated net total {saved.net_total} instead of expected Toku total "
            f"{format_decimal(draft.total, draft.places)}."
        )

    return str(saved.name)


def _update_settings_status(
    status: str,
    summary: str,
    *,
    last_synced_updated_at: str | None = None,
) -> None:
    values: dict[str, Any] = {
        "last_sync_at": now_datetime(),
        "last_sync_status": _sanitize_text(status, max_len=60),
        "last_sync_summary": _sanitize_text(summary, max_len=1000),
    }
    if last_synced_updated_at is not None:
        values["last_synced_updated_at"] = _sanitize_text(last_synced_updated_at, max_len=40)
    frappe.db.set_single_value(
        "Toku Settings",
        values,
        update_modified=False,
    )


def _get_cache() -> Any:
    return frappe.cache


def _sync_lock_key() -> str:
    site = getattr(frappe.local, "site", None) or "default"
    cache = _get_cache()
    if hasattr(cache, "make_key"):
        made = str(cache.make_key(SYNC_LOCK_KEY))
        if site in made:
            return made
        return f"{site}:{made}"
    return f"{site}:{SYNC_LOCK_KEY}"


def _acquire_sync_lock(*, wait_seconds: int = 0):
    cache = _get_cache()
    if not hasattr(cache, "lock"):
        raise TokuSyncLockUnavailableError(
            "Cannot start Toku sync because the site cache does not support distributed locks."
        )
    lock = cache.lock(_sync_lock_key(), timeout=SYNC_LOCK_TIMEOUT_SECONDS)
    if wait_seconds > 0:
        try:
            acquired = lock.acquire(blocking=True, blocking_timeout=wait_seconds)
        except TypeError:
            acquired = lock.acquire(blocking=False)
    else:
        acquired = lock.acquire(blocking=False)
    if not acquired:
        return False
    return lock


def _renew_sync_lock(lock: Any) -> None:
    if not lock:
        raise TokuSyncLockLostError("Toku sync lost its distributed lock.")
    if hasattr(lock, "owned") and not lock.owned():
        raise TokuSyncLockLostError("Toku sync lock expired or is no longer owned by this worker.")
    if hasattr(lock, "extend"):
        try:
            lock.extend(SYNC_LOCK_TIMEOUT_SECONDS, replace_ttl=True)
        except TypeError:
            try:
                lock.extend(SYNC_LOCK_TIMEOUT_SECONDS)
            except Exception as exc:
                raise TokuSyncLockLostError("Toku sync lock could not be renewed.") from exc
        except Exception as exc:
            raise TokuSyncLockLostError("Toku sync lock could not be renewed.") from exc


def _release_sync_lock(lock: Any) -> None:
    if not lock:
        return
    with contextlib.suppress(Exception):
        lock.release()


def _check_post_import_change(existing_log: dict[str, Any], raw_invoice: dict[str, Any]) -> bool:
    """Detect and record a post-import amount or currency change once on the log row."""
    old_amount = parse_decimal(existing_log.get("amount"))
    new_amount = parse_decimal(raw_invoice.get("total"))
    old_currency = str(existing_log.get("currency") or "").strip().upper()
    new_currency = str(raw_invoice.get("currency") or "").strip().upper()

    amount_changed = old_amount is not None and new_amount is not None and old_amount != new_amount
    currency_changed = bool(old_currency and new_currency and old_currency != new_currency)
    if not amount_changed and not currency_changed:
        return False

    note = (
        f"Notice: Toku invoice changed after import from {old_currency} {existing_log.get('amount')} "
        f"to {new_currency} {raw_invoice.get('total')}. No new bill was created."
    )
    existing_reason = str(existing_log.get("reason") or "")
    if note in existing_reason:
        return False

    combined = f"{existing_reason} {note}".strip()
    _save_sync_log(
        company=str(existing_log["company"]),
        toku_invoice_id=str(existing_log["toku_invoice_id"]),
        invoice_number=str(existing_log.get("invoice_number") or ""),
        bill_no=str(existing_log.get("bill_no") or ""),
        status=str(existing_log["status"]),
        purchase_invoice=existing_log.get("purchase_invoice"),
        supplier=existing_log.get("supplier"),
        vendor_name=str(existing_log.get("vendor_name") or ""),
        invoice_date=str(existing_log.get("invoice_date") or "") or None,
        due_date=str(existing_log.get("due_date") or "") or None,
        currency=old_currency,
        amount=str(existing_log.get("amount") or ""),
        reason=combined,
    )
    _commit_sync_transaction()
    return True


def _validate_sync_config(
    settings: Any, *, client: TokuClient | None
) -> tuple[str, str, str | None, str | None, str, str]:
    company = (settings.company or "").strip()
    expense_account = (settings.expense_account or "").strip()
    reimbursements_account = (settings.reimbursements_expense_account or "").strip() or None
    sync_from_date = str(settings.sync_from_date) if settings.sync_from_date else None

    if not company or not frappe.db.exists("Company", company):
        frappe.throw(_("Select a valid Company in Toku Settings before syncing."))
    if not expense_account:
        frappe.throw(_("Select a Contractor Expense Account in Toku Settings before syncing."))

    validate_expense_account(company, expense_account, "Contractor Expense Account")
    if reimbursements_account:
        validate_expense_account(company, reimbursements_account, "Reimbursements Expense Account")

    api_key = settings.get_password("api_key", raise_exception=False) or ""
    if client is None and not api_key:
        frappe.throw(_("Enter a Toku API key in Toku Settings before syncing."))

    uom = _get_enabled_uom()
    return company, expense_account, reimbursements_account, sync_from_date, api_key, uom


def enqueue_sync(*, full_resync: bool = False) -> dict[str, Any]:
    """Queue one background Toku sync job on the long queue, deduplicated per site."""
    site = getattr(frappe.local, "site", None) or "default"
    suffix = "full" if full_resync else "inc"
    frappe.enqueue(
        "toku_erpnext.sync.run_sync_job",
        queue="long",
        job_id=f"toku_erpnext_sync:{site}:{suffix}",
        deduplicate=True,
        enqueue_after_commit=True,
        full_resync=full_resync,
    )
    return {
        "queued": True,
        "status": "Queued",
        "message": _(
            "Toku invoice sync queued in background. "
            "Refresh Toku Settings or open View Sync Log to monitor progress."
        ),
    }


def run_sync_job(*, full_resync: bool = False) -> dict[str, Any]:
    """Background worker entry point invoked by frappe.enqueue."""
    result = run_sync(
        trigger="scheduled",
        full_resync=full_resync,
        wait_for_lock_seconds=DAILY_LOCK_WAIT_SECONDS,
    )
    if result.get("status") == "Locked":
        msg = str(result.get("summary") or "A Toku invoice sync is already running.")
        _update_settings_status("Locked", msg)
        _commit_sync_transaction()
    return result


def run_sync(
    *,
    trigger: str = "manual",
    client: TokuClient | None = None,
    full_resync: bool = False,
    wait_for_lock_seconds: int = 0,
) -> dict[str, Any]:
    """Run one read-only Toku contractor invoice sync into ERPNext draft Purchase Invoices."""
    if trigger == "manual":
        assert_manager_access(write=True)

    # Authorized above for System Manager / Accounts Manager (or scheduled background job).
    # ERPNext's party.check_account_permission checks frappe.session.user directly even when
    # ignore_permissions=True, so run the import under Administrator service context and
    # always restore the caller's session user in finally.
    previous_user = getattr(frappe.session, "user", "Administrator") or "Administrator"
    switched_user = previous_user != "Administrator"
    if switched_user:
        frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
    try:
        return _run_sync_as_service(
            trigger=trigger,
            client=client,
            full_resync=full_resync,
            wait_for_lock_seconds=wait_for_lock_seconds,
        )
    finally:
        if switched_user:
            frappe.set_user(previous_user)  # nosemgrep: frappe-setuser


def _run_sync_as_service(
    *,
    trigger: str = "manual",
    client: TokuClient | None = None,
    full_resync: bool = False,
    wait_for_lock_seconds: int = 0,
) -> dict[str, Any]:
    counts = {
        "created": 0,
        "duplicates": 0,
        "skipped": 0,
        "failed": 0,
        "changed_after_import": 0,
    }
    created_bills: list[str] = []
    api_key = ""
    run_token = frappe.generate_hash(length=24)

    # 1. Acquire site-scoped distributed lock BEFORE reading settings or MariaDB snapshots.
    try:
        lock = _acquire_sync_lock(wait_seconds=wait_for_lock_seconds)
    except TokuSyncLockUnavailableError as exc:
        safe_msg = str(exc)
        _update_settings_status("Failed", safe_msg)
        _commit_sync_transaction()
        if trigger == "manual":
            frappe.throw(safe_msg)
        frappe.log_error(title="Toku Contractor Invoice Sync Failed", message=safe_msg)
        return {"status": "Failed", "summary": safe_msg, **counts}

    if lock is False:
        msg = "A Toku invoice sync is already running. Wait for it to finish and try again."
        if trigger == "manual":
            frappe.throw(_("A Toku invoice sync is already running. Wait for it to finish and try again."))
        return {"status": "Locked", "summary": msg, **counts}

    try:
        # 2. Refresh MariaDB snapshot AFTER taking the lock so prior commits are visible.
        _refresh_read_snapshot()

        settings = frappe.get_single("Toku Settings")
        if not settings.enabled:
            if trigger == "manual":
                frappe.throw(_("Enable Toku invoice sync in Toku Settings before running a sync."))
            return {"status": "Disabled", "summary": "Sync is disabled.", **counts}

        try:
            company, expense_account, reimbursements_account, sync_from_date, api_key, uom = (
                _validate_sync_config(settings, client=client)
            )
        except Exception as exc:
            if isinstance(exc, (JobTimeoutException, KeyboardInterrupt, SystemExit)):
                raise
            safe_msg = redact_secret(str(exc), api_key) or "Toku Settings configuration is invalid."
            _update_settings_status("Failed", safe_msg)
            _commit_sync_transaction()
            if trigger == "manual":
                raise
            frappe.log_error(title="Toku Contractor Invoice Sync Configuration Error", message=safe_msg)
            return {"status": "Failed", "summary": safe_msg, **counts}

        existing_watermark = (settings.last_synced_updated_at or "").strip() or None
        since_param = None if full_resync else _since_with_overlap(existing_watermark)
        watermark_dt = _parse_iso_utc(existing_watermark)
        can_advance_watermark = True

        currency_cache: dict[str, int | None] = {}
        owns_client = client is None

        def _sleep_and_renew(seconds: float) -> None:
            _renew_sync_lock(lock)
            time.sleep(seconds)
            _renew_sync_lock(lock)

        toku = (
            client
            if client is not None
            else TokuClient(api_key, sleep_fn=_sleep_and_renew)
        )

        try:
            for idx, raw_invoice in enumerate(
                toku.iter_contractor_invoices(
                    from_date=sync_from_date,
                    since=since_param,
                    limit=SYNC_PAGE_LIMIT,
                )
            ):
                _renew_sync_lock(lock)

                invoice_id = ""
                invoice_number = ""
                bill_no = ""
                vendor_name = ""
                currency = ""
                draft: ReadyBillDraft | SkippedBillDraft | None = None
                supplier: str | None = None
                claimed = False
                reclaimed = False
                savepoint_name = f"toku_inv_{idx}"

                try:
                    raw_id = str(raw_invoice.get("invoiceId") or "").strip()
                    if (
                        not raw_id
                        or len(raw_id) > MAX_INVOICE_ID_LEN
                        or any(ch in raw_id for ch in ("<", ">", "\r", "\n", "\x00"))
                    ):
                        can_advance_watermark = False
                        counts["failed"] += 1
                        frappe.log_error(
                            title="Toku Sync Malformed Invoice ID",
                            message=(
                                f"Skipped Toku API invoice item {idx + 1} "
                                "with missing or invalid invoiceId."
                            ),
                        )
                        continue

                    invoice_id = raw_id
                    invoice_updated_at = _parse_iso_utc(raw_invoice.get("updatedAt"))
                    invoice_number = str(raw_invoice.get("invoiceNumber") or "").strip()
                    vendor_name = str(raw_invoice.get("vendorName") or "").strip()
                    currency = str(raw_invoice.get("currency") or "").strip().upper()
                    bill_no = document_number_for(invoice_id, invoice_number, ERPNEXT_BILL_NO_MAX_LEN)

                    api_doc_number = raw_invoice.get("documentNumber")
                    api_doc_number_str = (
                        api_doc_number.strip()
                        if isinstance(api_doc_number, str) and api_doc_number.strip()
                        else None
                    )
                    bill_no_candidates = [bill_no]
                    if api_doc_number_str and len(api_doc_number_str) <= ERPNEXT_BILL_NO_MAX_LEN:
                        bill_no_candidates.append(api_doc_number_str)

                    # Check cross-company sync log by unique primary key first.
                    existing_log = frappe.db.get_value(
                        "Toku Invoice Sync Log",
                        invoice_id,
                        [
                            "company",
                            "toku_invoice_id",
                            "invoice_number",
                            "bill_no",
                            "status",
                            "purchase_invoice",
                            "supplier",
                            "vendor_name",
                            "invoice_date",
                            "due_date",
                            "currency",
                            "amount",
                            "reason",
                        ],
                        as_dict=True,
                    )
                    if existing_log and existing_log.status in _FINAL_LOG_STATUSES:
                        if _check_post_import_change(dict(existing_log), raw_invoice):
                            counts["changed_after_import"] += 1
                        counts["duplicates"] += 1
                        if can_advance_watermark and invoice_updated_at and (
                            watermark_dt is None or invoice_updated_at > watermark_dt
                        ):
                            watermark_dt = invoice_updated_at
                        continue

                    if existing_log and existing_log.status == "Importing":
                        # Under a held site lock and fresh snapshot, check whether a bill was
                        # already committed. If not, Tx 2 rolled back, so safely reclaim below.
                        reclaimed = True

                    # Check Purchase Invoices across all companies and docstatus (0, 1, 2).
                    existing_pi = _lookup_existing_purchase_invoice(bill_no_candidates, invoice_id)
                    if existing_pi:
                        _save_sync_log(
                            company=str(existing_pi["company"]),
                            toku_invoice_id=invoice_id,
                            invoice_number=invoice_number,
                            bill_no=str(existing_pi.get("bill_no") or bill_no),
                            status="Duplicate",
                            purchase_invoice=str(existing_pi["name"]),
                            supplier=existing_pi.get("supplier"),
                            vendor_name=vendor_name,
                            currency=currency,
                            amount=str(raw_invoice.get("total") or ""),
                            reason=_format_existing_pi_reason(existing_pi),
                            claim_token="",
                        )
                        _commit_sync_transaction()
                        counts["duplicates"] += 1
                        if can_advance_watermark and invoice_updated_at and (
                            watermark_dt is None or invoice_updated_at > watermark_dt
                        ):
                            watermark_dt = invoice_updated_at
                        continue

                    # Cross-check API documentNumber against local document_number_for when provided.
                    if api_doc_number_str and api_doc_number_str != bill_no:
                        _save_sync_log(
                            company=company,
                            toku_invoice_id=invoice_id,
                            invoice_number=invoice_number,
                            bill_no=bill_no,
                            status="Skipped",
                            vendor_name=vendor_name,
                            currency=currency,
                            amount=str(raw_invoice.get("total") or ""),
                            reason=(
                                "Toku API documentNumber does not match the expected ERPNext bill reference; "
                                "skipped to prevent duplicate bills."
                            ),
                            claim_token="",
                        )
                        _commit_sync_transaction()
                        counts["skipped"] += 1
                        if can_advance_watermark and invoice_updated_at and (
                            watermark_dt is None or invoice_updated_at > watermark_dt
                        ):
                            watermark_dt = invoice_updated_at
                        continue

                    places = _get_currency_places(currency, currency_cache) if currency else None
                    draft = build_bill_draft(
                        raw_invoice,
                        contractor_expense_account=expense_account,
                        reimbursements_expense_account=reimbursements_account,
                        erpnext_currency_precision=places,
                    )

                    if isinstance(draft, SkippedBillDraft):
                        _save_sync_log(
                            company=company,
                            toku_invoice_id=invoice_id,
                            invoice_number=draft.invoice_number,
                            bill_no=draft.bill_no or bill_no,
                            status="Skipped",
                            vendor_name=draft.vendor_name or vendor_name,
                            invoice_date=draft.invoice_date,
                            due_date=draft.due_date,
                            currency=draft.currency,
                            amount=draft.total_text,
                            reason=draft.reason,
                            claim_token="",
                        )
                        _commit_sync_transaction()
                        counts["skipped"] += 1
                        if can_advance_watermark and invoice_updated_at and (
                            watermark_dt is None or invoice_updated_at > watermark_dt
                        ):
                            watermark_dt = invoice_updated_at
                        continue

                    # Tx 1: Claim (or reclaim interrupted Importing) with per-run fencing token.
                    claimed = _claim_invoice_for_import(
                        company=company,
                        toku_invoice_id=draft.invoice_id,
                        invoice_number=draft.invoice_number,
                        bill_no=draft.bill_no,
                        vendor_name=draft.vendor_name,
                        invoice_date=draft.invoice_date,
                        due_date=draft.due_date,
                        currency=draft.currency,
                        amount=format_decimal(draft.total, draft.places),
                        claim_token=run_token,
                        reclaimed=reclaimed,
                    )
                    if not claimed:
                        counts["duplicates"] += 1
                        continue

                    # Tx 2: Fresh snapshot after Tx 1 commit — recheck existing Purchase Invoice first,
                    # then resolve Supplier, create draft Purchase Invoice, verify, fence, and commit.
                    frappe.db.savepoint(savepoint_name)
                    try:
                        raced_pi = _lookup_existing_purchase_invoice(bill_no_candidates, invoice_id)
                        if raced_pi:
                            frappe.db.rollback(save_point=savepoint_name)
                            _save_sync_log(
                                company=str(raced_pi["company"]),
                                toku_invoice_id=draft.invoice_id,
                                invoice_number=draft.invoice_number,
                                bill_no=str(raced_pi.get("bill_no") or draft.bill_no),
                                status="Duplicate",
                                purchase_invoice=str(raced_pi["name"]),
                                supplier=raced_pi.get("supplier"),
                                vendor_name=draft.vendor_name,
                                invoice_date=draft.invoice_date,
                                due_date=draft.due_date,
                                currency=draft.currency,
                                amount=format_decimal(draft.total, draft.places),
                                reason=_format_existing_pi_reason(raced_pi),
                                claim_token="",
                            )
                            _commit_sync_transaction()
                            counts["duplicates"] += 1
                            continue

                        supplier = _resolve_or_create_supplier(
                            company=company,
                            role_in_org_id=draft.role_in_org_id,
                            vendor_name=draft.vendor_name,
                            contractor_email=draft.contractor_email,
                            currency=draft.currency,
                        )

                        pi_name = _create_draft_purchase_invoice(
                            company=company,
                            supplier=supplier,
                            draft=draft,
                            uom=uom,
                        )

                        _renew_sync_lock(lock)
                        _assert_claim_still_owned(draft.invoice_id, run_token)

                        _save_sync_log(
                            company=company,
                            toku_invoice_id=draft.invoice_id,
                            invoice_number=draft.invoice_number,
                            bill_no=draft.bill_no,
                            status="Created",
                            purchase_invoice=pi_name,
                            supplier=supplier,
                            vendor_name=draft.vendor_name,
                            invoice_date=draft.invoice_date,
                            due_date=draft.due_date,
                            currency=draft.currency,
                            amount=format_decimal(draft.total, draft.places),
                            reason="Draft Purchase Invoice created.",
                            claim_token="",
                        )
                        if can_advance_watermark and invoice_updated_at and (
                            watermark_dt is None or invoice_updated_at > watermark_dt
                        ):
                            watermark_dt = invoice_updated_at
                            frappe.db.set_single_value(
                                "Toku Settings",
                                "last_synced_updated_at",
                                _format_iso_utc(watermark_dt),
                                update_modified=False,
                            )
                        _commit_sync_transaction()
                        created_bills.append(pi_name)
                        counts["created"] += 1
                    except TokuInvoiceSkipError as skip_exc:
                        frappe.db.rollback(save_point=savepoint_name)
                        _save_sync_log(
                            company=company,
                            toku_invoice_id=draft.invoice_id,
                            invoice_number=draft.invoice_number,
                            bill_no=draft.bill_no,
                            status="Skipped",
                            supplier=supplier,
                            vendor_name=draft.vendor_name,
                            invoice_date=draft.invoice_date,
                            due_date=draft.due_date,
                            currency=draft.currency,
                            amount=format_decimal(draft.total, draft.places),
                            reason=redact_secret(str(skip_exc), api_key),
                            claim_token="",
                        )
                        _commit_sync_transaction()
                        counts["skipped"] += 1
                except (JobTimeoutException, TokuSyncLockLostError, KeyboardInterrupt, SystemExit):
                    if claimed:
                        with contextlib.suppress(Exception):
                            frappe.db.rollback(save_point=savepoint_name)
                    raise
                except Exception as exc:
                    can_advance_watermark = False
                    if claimed:
                        with contextlib.suppress(Exception):
                            frappe.db.rollback(save_point=savepoint_name)
                    safe_err = redact_secret(str(exc), api_key) or exc.__class__.__name__
                    frappe.log_error(
                        title=(
                            "Toku Invoice Sync Error: "
                            f"{_sanitize_text(invoice_number or invoice_id, max_len=80)}"
                        ),
                        message=safe_err,
                    )
                    if invoice_id:
                        with contextlib.suppress(Exception):
                            _save_sync_log(
                                company=company,
                                toku_invoice_id=invoice_id,
                                invoice_number=(
                                    draft.invoice_number
                                    if isinstance(draft, ReadyBillDraft)
                                    else invoice_number
                                ),
                                bill_no=(
                                    draft.bill_no if isinstance(draft, ReadyBillDraft) else bill_no
                                ),
                                status="Failed",
                                supplier=supplier,
                                vendor_name=(
                                    draft.vendor_name
                                    if isinstance(draft, ReadyBillDraft)
                                    else vendor_name
                                ),
                                invoice_date=(
                                    draft.invoice_date
                                    if isinstance(draft, ReadyBillDraft)
                                    else None
                                ),
                                due_date=(
                                    draft.due_date if isinstance(draft, ReadyBillDraft) else None
                                ),
                                currency=(
                                    draft.currency if isinstance(draft, ReadyBillDraft) else currency
                                ),
                                amount=(
                                    format_decimal(draft.total, draft.places)
                                    if isinstance(draft, ReadyBillDraft)
                                    else str(raw_invoice.get("total") or "")
                                ),
                                reason=safe_err,
                                claim_token="",
                            )
                            _commit_sync_transaction()
                    counts["failed"] += 1
        finally:
            if owns_client:
                toku.close()

        if counts["failed"] > 0:
            run_status = "Partial" if counts["created"] > 0 else "Failed"
        elif counts["skipped"] > 0 or counts["changed_after_import"] > 0:
            run_status = "Completed with Skips"
        else:
            run_status = "Success"

        summary_parts = [
            f"Created {counts['created']} draft bill(s)",
            f"skipped {counts['skipped']}",
            f"already present {counts['duplicates']}",
            f"failed {counts['failed']}",
        ]
        if counts["changed_after_import"] > 0:
            summary_parts.append(f"changed after import {counts['changed_after_import']}")
        summary = ", ".join(summary_parts) + "."

        final_watermark = _format_iso_utc(watermark_dt) if (can_advance_watermark and watermark_dt) else None
        _update_settings_status(run_status, summary, last_synced_updated_at=final_watermark)
        _commit_sync_transaction()

        return {
            "status": run_status,
            "summary": summary,
            "created_bills": created_bills,
            **counts,
        }
    except (TokuAuthError, TokuAPIError, TokuSyncLockLostError) as exc:
        safe_msg = redact_secret(str(exc), api_key)
        _update_settings_status("Failed", safe_msg)
        _commit_sync_transaction()
        if trigger == "manual":
            frappe.throw(safe_msg)
        frappe.log_error(title="Toku Contractor Invoice Sync Failed", message=safe_msg)
        return {"status": "Failed", "summary": safe_msg, **counts}
    finally:
        _release_sync_lock(lock)


def scheduled_hourly_sync() -> None:
    """Hourly incremental sync; runs only when enabled and set to Hourly."""
    settings = frappe.get_single("Toku Settings")
    if not settings.enabled or settings.sync_interval != "Hourly":
        return
    run_sync(trigger="scheduled", full_resync=False)


def scheduled_daily_sync() -> None:
    """Daily full re-read; runs for both Daily and Hourly schedules and retries if locked at midnight."""
    settings = frappe.get_single("Toku Settings")
    if not settings.enabled or settings.sync_interval not in ("Hourly", "Daily"):
        return
    result = run_sync(
        trigger="scheduled",
        full_resync=True,
        wait_for_lock_seconds=DAILY_LOCK_WAIT_SECONDS,
    )
    if result.get("status") == "Locked":
        enqueue_sync(full_resync=True)
