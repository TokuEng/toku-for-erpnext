"""Pure decimal bill preparation for Toku contractor invoices.

This module intentionally has no Frappe runtime dependency so all money,
rounding, tax, date, vendor naming, and bill reference rules can be
unit-tested directly.
"""

from __future__ import annotations

import datetime
import html
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_UP,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

# ISO 4217 minor units for fiat currencies.
ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)

THREE_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
)

FOUR_DECIMAL_CURRENCIES: frozenset[str] = frozenset({"CLF"})

# Expense account types ERPNext posts to automatically; a vendor bill line must not use them.
OWN_EXPENSE_ACCOUNT_TYPES: frozenset[str] = frozenset(
    {
        "Depreciation",
        "Expenses Included In Asset Valuation",
        "Expenses Included In Valuation",
        "Round Off",
        "Round Off for Opening",
        "Stock Adjustment",
        "Tax",
    }
)

ALLOWED_INVOICE_STATUSES: frozenset[str] = frozenset({"APPROVED", "COMPLETED"})

ERPNEXT_BILL_NO_MAX_LEN = 140
# ERPNext's Supplier.on_update creates a primary Contact named '<supplier_name>-<supplier_name>'
# inside tabContact.name (VARCHAR(140)); capping at 64 keeps 2*64+1=129 <= 140 with room for '-N'.
SUPPLIER_NAME_MAX_LEN = 64
MEMO_MAX_LEN = 999
ITEM_NAME_MAX_LEN = 140
REMARKS_MAX_LEN = 200
MAX_SIGNIFICANT_DIGITS = 15
DECIMAL_PRECISION = 40

_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ASCII_DECIMAL_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$", re.ASCII)
_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:$|T)")
_ERPNEXT_TWO_DECIMALS_RE = re.compile(r"[.,]##$")
_BILL_NO_STRIP_RE = re.compile(r"[^A-Za-z0-9 ._/-]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DraftBillLine:
    account_id: str
    amount: Decimal
    memo: str
    item_name: str
    description_html: str


@dataclass(frozen=True)
class ReadyBillDraft:
    kind: str  # "READY"
    invoice_id: str
    invoice_number: str
    bill_no: str
    invoice_date: str
    due_date: str
    currency: str
    total: Decimal
    places: int
    role_in_org_id: str
    vendor_name: str
    contractor_email: str
    remarks: str
    lines: tuple[DraftBillLine, ...]


@dataclass(frozen=True)
class SkippedBillDraft:
    kind: str  # "SKIPPED"
    invoice_id: str
    invoice_number: str
    bill_no: str
    invoice_date: str | None
    due_date: str | None
    currency: str
    total_text: str
    vendor_name: str
    reason: str


BillDraftResult = ReadyBillDraft | SkippedBillDraft


def currency_minor_units(currency: str) -> int:
    """Return ISO 4217 minor units for an uppercase 3-letter currency code."""
    if currency in ZERO_DECIMAL_CURRENCIES:
        return 0
    if currency in THREE_DECIMAL_CURRENCIES:
        return 3
    if currency in FOUR_DECIMAL_CURRENCIES:
        return 4
    return 2


def erpnext_currency_places(number_format: str | None) -> int:
    """Return the decimal places ERPNext keeps for a Currency's number_format."""
    fmt = (number_format or "").strip()
    if not fmt or _ERPNEXT_TWO_DECIMALS_RE.search(fmt):
        return 2
    if fmt == "#,###.###":
        return 3
    return 0


def bill_places(currency: str, erpnext_precision: int = 2) -> int:
    """Decimal places kept for a bill in this currency."""
    return min(currency_minor_units(currency), max(0, erpnext_precision))


def mark_of(identifier: str) -> str:
    """Toku's 64-bit mark for an invoice or contractor seat ID."""
    cleaned = identifier.replace("-", "")
    return f"TK{cleaned[-16:].upper()}"


def document_number_for(
    invoice_id: str,
    invoice_number: str,
    max_len: int = ERPNEXT_BILL_NO_MAX_LEN,
) -> str:
    """Build ERPNext bill_no with Toku's unique invoice mark preserved."""
    mark = mark_of(invoice_id)
    normalized = unicodedata.normalize("NFKD", invoice_number or "")
    cleaned = _BILL_NO_STRIP_RE.sub("", normalized)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    limit = max(0, max_len - len(mark) - 1)
    cleaned = cleaned[:limit].strip()
    return f"{cleaned} {mark}" if cleaned else mark


def parse_iso_date(value: Any) -> str | None:
    """Parse a YYYY-MM-DD date (or ISO-8601 datetime prefix) into YYYY-MM-DD."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    match = _DATE_PREFIX_RE.match(trimmed)
    if not match:
        return None
    date_part = match.group(1)
    try:
        datetime.date.fromisoformat(date_part)
    except ValueError:
        return None
    return date_part


def bill_dates(invoice_date_raw: Any, due_date_raw: Any) -> tuple[str, str] | None:
    """Return (invoice_date, due_date); missing or earlier due_date falls back to invoice_date."""
    inv_date = parse_iso_date(invoice_date_raw)
    if not inv_date:
        return None
    due_date = parse_iso_date(due_date_raw)
    if not due_date or due_date < inv_date:
        due_date = inv_date
    return inv_date, due_date


def vendor_name_for(
    vendor_name: str,
    contractor_email: str | None,
    role_in_org_id: str,
    existing_names: Sequence[str],
    max_len: int = SUPPLIER_NAME_MAX_LEN,
) -> str:
    """Choose a unique Supplier name that also stays within ERPNext's Contact autoname limit."""
    base = _WHITESPACE_RE.sub(" ", (vendor_name or "")).strip()[:max_len] or "Contractor"
    email = (contractor_email or "").strip()
    taken = {n.strip().lower() for n in existing_names if isinstance(n, str) and n.strip()}

    candidates = [base[:max_len].strip()]
    if email:
        with_email = f"{base} ({email})"
        if len(with_email) <= max_len:
            candidates.append(with_email)

    mark = mark_of(role_in_org_id)
    mark_limit = max(0, max_len - len(mark) - 1)
    fallback = f"{base[:mark_limit].strip()} {mark}".strip()
    candidates.append(fallback)

    for candidate in candidates:
        if candidate and candidate.lower() not in taken:
            return candidate

    for suffix in range(2, 1000):
        tag = f" {mark}-{suffix}"
        prefix_limit = max(0, max_len - len(tag))
        numbered = f"{base[:prefix_limit].strip()}{tag}".strip()
        if numbered.lower() not in taken:
            return numbered

    return fallback[:max_len]


def parse_decimal(value: Any) -> Decimal | None:
    """Strictly parse a finite ASCII decimal; rejects booleans, floats, underscores, and non-ASCII digits."""
    if value is None or isinstance(value, (bool, float)):
        return None
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        if isinstance(value, Decimal):
            return value if value.is_finite() else None
        if isinstance(value, int):
            return Decimal(value)
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed or not _ASCII_DECIMAL_RE.match(trimmed):
                return None
            try:
                parsed = Decimal(trimmed)
            except (InvalidOperation, Overflow):
                return None
            return parsed if parsed.is_finite() else None
    return None


def exact_in_json(value: Decimal, places: int) -> bool:
    """Return True if value at `places` has at most 15 significant digits."""
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        try:
            fixed = format(abs(value), f".{places}f")
        except (InvalidOperation, Overflow, ValueError):
            return False
    significant = fixed.replace(".", "").lstrip("0")
    return len(significant) <= MAX_SIGNIFICANT_DIGITS


def format_decimal(value: Decimal, places: int) -> str:
    """Format a Decimal with fixed decimal places (never scientific notation)."""
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        return format(value, f".{places}f")


def rounded_lines(
    amounts: Sequence[Decimal],
    total: Decimal,
    places: int = 2,
) -> list[Decimal] | None:
    """Allocate line amounts at `places` summing to `total` via largest-remainder rounding."""
    if not amounts:
        return None
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        if any(amount < 0 for amount in amounts):
            return None

        unit = Decimal(10) ** (-places)
        try:
            exact_sum = sum(amounts, Decimal(0))
            if exact_sum.quantize(unit, rounding=ROUND_HALF_UP) != total:
                return None

            floors = [amount.quantize(unit, rounding=ROUND_DOWN) for amount in amounts]
            missing_units = (total - sum(floors, Decimal(0))) / unit
        except (InvalidOperation, Overflow, DivisionByZero):
            return None

        if (
            missing_units != missing_units.to_integral_value()
            or missing_units < 0
            or missing_units > len(amounts)
        ):
            return None

        missing_count = int(missing_units)
        order = sorted(
            range(len(amounts)),
            key=lambda idx: (-(amounts[idx] - floors[idx]), idx),
        )
        result = list(floors)
        for idx in order[:missing_count]:
            result[idx] = result[idx] + unit
        return result


def line_memo(description: str, merchant: str | None) -> str:
    """Build normalized line memo, prefixing reimbursements with the merchant."""
    clean_merchant = (merchant or "").strip()
    clean_desc = (description or "").strip()
    raw = f"Reimbursement, {clean_merchant}: {clean_desc}" if clean_merchant else clean_desc
    return _WHITESPACE_RE.sub(" ", raw).strip()[:MEMO_MAX_LEN]


def escape_description_html(text: str) -> str:
    """Escape plain text for ERPNext's rich-text description field."""
    return html.escape(text, quote=True)


def _trim_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def build_bill_draft(
    raw_invoice: Mapping[str, Any],
    *,
    contractor_expense_account: str,
    reimbursements_expense_account: str | None = None,
    erpnext_currency_precision: int | None = 2,
) -> BillDraftResult:
    """Validate and convert one Toku contractor invoice into a draft ERPNext bill or a skip reason."""
    invoice_id = _trim_str(raw_invoice.get("invoiceId"))
    invoice_number = _trim_str(raw_invoice.get("invoiceNumber"))
    vendor_name = _trim_str(raw_invoice.get("vendorName"))
    contractor_email = _trim_str(raw_invoice.get("contractorEmail"))
    role_in_org_id = _trim_str(raw_invoice.get("roleInOrgId"))
    currency = _trim_str(raw_invoice.get("currency")).upper()
    status = _trim_str(raw_invoice.get("status")).upper()
    raw_total = raw_invoice.get("total")
    total_text = str(raw_total).strip() if raw_total is not None else ""

    bill_no = (
        document_number_for(invoice_id, invoice_number, ERPNEXT_BILL_NO_MAX_LEN)
        if invoice_id
        else ""
    )
    parsed_inv_date = parse_iso_date(raw_invoice.get("invoiceDate"))
    parsed_due_date = parse_iso_date(raw_invoice.get("dueDate"))

    def skipped(reason: str) -> SkippedBillDraft:
        return SkippedBillDraft(
            kind="SKIPPED",
            invoice_id=invoice_id,
            invoice_number=invoice_number,
            bill_no=bill_no,
            invoice_date=parsed_inv_date,
            due_date=parsed_due_date,
            currency=currency,
            total_text=total_text[:64],
            vendor_name=vendor_name,
            reason=reason,
        )

    if not invoice_id:
        return skipped("Invoice is missing invoiceId.")
    if not invoice_number:
        return skipped("Invoice is missing invoiceNumber.")
    if not vendor_name:
        return skipped("Invoice is missing contractor vendorName.")
    if status not in ALLOWED_INVOICE_STATUSES:
        return skipped(
            f"Invoice status is {status or 'missing'}; only approved contractor invoices are imported."
        )

    dates = bill_dates(raw_invoice.get("invoiceDate"), raw_invoice.get("dueDate"))
    if dates is None:
        return skipped("Invoice is missing a valid invoiceDate (expected YYYY-MM-DD).")
    invoice_date, due_date = dates

    if not _ISO_CURRENCY_RE.match(currency):
        return skipped(
            f"{currency or 'Unknown currency'} is not a currency ERPNext holds, "
            "so this invoice must be posted by hand."
        )

    if erpnext_currency_precision is None:
        return skipped(
            f"Currency {currency} is not enabled in ERPNext, so this draft bill cannot be created."
        )

    total = parse_decimal(raw_total)
    if total is None:
        return skipped("Invoice total is missing or not a valid decimal amount.")

    places = bill_places(currency, erpnext_currency_precision)

    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        unit = Decimal(10) ** (-places)
        try:
            rounded_total = total.quantize(unit, rounding=ROUND_HALF_UP)
        except (InvalidOperation, Overflow):
            return skipped(
                "The invoice total is out of range to record in ERPNext accurately. Post it by hand."
            )

        if total != rounded_total:
            return skipped(
                f"The invoice total has more decimal places than ERPNext keeps for "
                f"{currency} ({places}). Post it by hand."
            )

        if rounded_total <= 0:
            return skipped("The invoice total is zero or negative, so there is nothing to bill.")

        if not exact_in_json(rounded_total, places):
            return skipped(
                "The invoice total is too large to record in ERPNext accurately. Post it by hand."
            )

        if "lines" not in raw_invoice or raw_invoice.get("lines") is None:
            return skipped("Invoice is missing the lines field.")
        raw_lines = raw_invoice.get("lines")
        if not isinstance(raw_lines, list):
            return skipped("Invoice lines field is malformed.")

        parsed_lines: list[tuple[str, str | None, Decimal]] = []
        for idx, line in enumerate(raw_lines):
            if not isinstance(line, Mapping):
                return skipped(f"Invoice line {idx + 1} is malformed.")

            raw_tax = line.get("taxAmount")
            tax_amount = Decimal(0) if raw_tax is None else parse_decimal(raw_tax)
            if tax_amount is None:
                return skipped(f"Invoice line {idx + 1} has an invalid taxAmount.")
            if tax_amount != 0:
                return skipped(
                    "The invoice carries tax, which ERPNext could count again with its own "
                    "tax templates. Post it by hand."
                )

            raw_discount = line.get("discountAmount")
            discount_amount = Decimal(0) if raw_discount is None else parse_decimal(raw_discount)
            if discount_amount is None:
                return skipped(f"Invoice line {idx + 1} has an invalid discountAmount.")
            if discount_amount < 0:
                return skipped(f"Invoice line {idx + 1} has a negative discountAmount.")

            raw_qty = line.get("quantity")
            raw_unit = line.get("unitAmount")
            raw_amount = line.get("amount")

            try:
                if raw_qty is not None:
                    qty = parse_decimal(raw_qty)
                    unit_amount = parse_decimal(raw_unit)
                    if qty is None or unit_amount is None:
                        return skipped(f"Invoice line {idx + 1} has an invalid quantity or unitAmount.")
                    if qty < 0 or unit_amount < 0:
                        return skipped(
                            "The invoice has a negative line, which a draft bill in ERPNext cannot carry. "
                            "Post it by hand with a debit note."
                        )
                    base_amount = qty * unit_amount
                elif raw_unit is not None:
                    unit_amount = parse_decimal(raw_unit)
                    if unit_amount is None:
                        return skipped(f"Invoice line {idx + 1} has an invalid unitAmount.")
                    base_amount = unit_amount
                elif raw_amount is not None:
                    amount_val = parse_decimal(raw_amount)
                    if amount_val is None:
                        return skipped(f"Invoice line {idx + 1} has an invalid amount.")
                    base_amount = amount_val
                else:
                    return skipped(f"Invoice line {idx + 1} is missing an amount.")

                line_amount = base_amount + tax_amount - discount_amount
            except (InvalidOperation, Overflow, ArithmeticError):
                return skipped(
                    f"Invoice line {idx + 1} amount is out of range to record in ERPNext accurately."
                )

            if line_amount < 0:
                return skipped(
                    "The invoice has a negative line, which a draft bill in ERPNext cannot carry. "
                    "Post it by hand with a debit note."
                )

            desc = _trim_str(line.get("description"))
            merchant = _trim_str(line.get("merchant")) or None
            parsed_lines.append((desc, merchant, line_amount))

        if not parsed_lines:
            parsed_lines = [(f"Invoice {invoice_number}", None, rounded_total)]

        allocated = rounded_lines([amt for _, _, amt in parsed_lines], rounded_total, places)
        if allocated is None:
            return skipped("The invoice lines do not add up to the invoice total.")

    remarks = f"Toku contractor invoice {invoice_number}"[:REMARKS_MAX_LEN]
    bill_lines: list[DraftBillLine] = []
    for (desc, merchant, _), amount in zip(parsed_lines, allocated, strict=True):
        if amount == 0:
            continue
        memo = line_memo(desc, merchant) or remarks
        account_id = (
            reimbursements_expense_account
            if (merchant and reimbursements_expense_account)
            else contractor_expense_account
        )
        bill_lines.append(
            DraftBillLine(
                account_id=account_id,
                amount=amount,
                memo=memo,
                item_name=memo[:ITEM_NAME_MAX_LEN],
                description_html=escape_description_html(memo),
            )
        )

    if not bill_lines:
        return skipped("All invoice lines rounded to zero, so there is nothing to bill.")

    return ReadyBillDraft(
        kind="READY",
        invoice_id=invoice_id,
        invoice_number=invoice_number,
        bill_no=bill_no,
        invoice_date=invoice_date,
        due_date=due_date,
        currency=currency,
        total=rounded_total,
        places=places,
        role_in_org_id=role_in_org_id or invoice_id,
        vendor_name=vendor_name,
        contractor_email=contractor_email,
        remarks=remarks,
        lines=tuple(bill_lines),
    )
