from __future__ import annotations

import unittest
from decimal import Decimal

from toku_erpnext.bills import (
    ReadyBillDraft,
    SkippedBillDraft,
    bill_dates,
    bill_places,
    build_bill_draft,
    currency_minor_units,
    document_number_for,
    erpnext_currency_places,
    exact_in_json,
    mark_of,
    parse_decimal,
    rounded_lines,
    vendor_name_for,
)


def _sample_invoice(**overrides):
    base = {
        "invoiceId": "11111111-2222-3333-4444-555566667777",
        "invoiceNumber": "INV-2026-001",
        "status": "APPROVED",
        "invoiceDate": "2026-12-01",
        "dueDate": "2026-12-15",
        "currency": "USD",
        "total": "1500.00",
        "roleInOrgId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeffff",
        "vendorName": "Alex Rivera",
        "contractorEmail": "alex@example.com",
        "lines": [
            {
                "description": "Backend engineering",
                "quantity": "10",
                "unitAmount": "150.00",
                "taxAmount": "0",
                "discountAmount": "0",
                "merchant": None,
            }
        ],
    }
    base.update(overrides)
    return base


class TestDocumentNumberAndHelpers(unittest.TestCase):
    def test_mark_of_uses_last_16_hex_chars(self) -> None:
        self.assertEqual(
            mark_of("11111111-2222-3333-4444-555566667777"),
            "TK4444555566667777",
        )

    def test_document_number_normalizes_and_preserves_mark(self) -> None:
        inv_id = "11111111-2222-3333-4444-555566667777"
        self.assertEqual(
            document_number_for(inv_id, "  INV#001 / Café   2026  ", 140),
            "INV001 / Cafe 2026 TK4444555566667777",
        )

    def test_document_number_truncates_to_140_keeping_mark(self) -> None:
        inv_id = "11111111-2222-3333-4444-555566667777"
        long_num = "A" * 200
        doc_no = document_number_for(inv_id, long_num, 140)
        self.assertEqual(len(doc_no), 140)
        self.assertTrue(doc_no.endswith(" TK4444555566667777"))

    def test_document_number_only_mark_when_empty_after_strip(self) -> None:
        inv_id = "11111111-2222-3333-4444-555566667777"
        self.assertEqual(document_number_for(inv_id, "###", 140), "TK4444555566667777")

    def test_bill_dates_handles_missing_and_earlier_due_date(self) -> None:
        self.assertEqual(bill_dates("2026-12-10", "2026-12-20"), ("2026-12-10", "2026-12-20"))
        self.assertEqual(bill_dates("2026-12-10", None), ("2026-12-10", "2026-12-10"))
        self.assertEqual(bill_dates("2026-12-10", "2026-12-05"), ("2026-12-10", "2026-12-10"))
        self.assertEqual(
            bill_dates("2026-12-10T14:30:00Z", "2026-12-25T00:00:00Z"),
            ("2026-12-10", "2026-12-25"),
        )
        self.assertIsNone(bill_dates("not-a-date", "2026-12-20"))

    def test_vendor_name_disambiguation(self) -> None:
        role_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeffff"
        self.assertEqual(vendor_name_for("Alex Rivera", "alex@example.com", role_id, []), "Alex Rivera")
        self.assertEqual(
            vendor_name_for("Alex Rivera", "alex@example.com", role_id, ["alex rivera"]),
            "Alex Rivera (alex@example.com)",
        )
        self.assertEqual(
            vendor_name_for(
                "Alex Rivera",
                "alex@example.com",
                role_id,
                ["Alex Rivera", "Alex Rivera (alex@example.com)"],
            ),
            "Alex Rivera TKDDDDEEEEEEEEFFFF",
        )
        self.assertEqual(
            vendor_name_for("Alex Rivera", None, role_id, ["Alex Rivera"]),
            "Alex Rivera TKDDDDEEEEEEEEFFFF",
        )

    def test_currency_places_and_erpnext_format(self) -> None:
        self.assertEqual(currency_minor_units("JPY"), 0)
        self.assertEqual(currency_minor_units("USD"), 2)
        self.assertEqual(currency_minor_units("KWD"), 3)
        self.assertEqual(erpnext_currency_places("#,###.##"), 2)
        self.assertEqual(erpnext_currency_places("#.###,##"), 2)
        self.assertEqual(erpnext_currency_places("#,###.###"), 3)
        self.assertEqual(erpnext_currency_places("#,###"), 0)
        self.assertEqual(erpnext_currency_places(None), 2)
        self.assertEqual(bill_places("KWD", 2), 2)
        self.assertEqual(bill_places("KWD", 3), 3)
        self.assertEqual(bill_places("JPY", 2), 0)

    def test_parse_decimal_rejects_floats_and_bools(self) -> None:
        self.assertEqual(parse_decimal("123.45"), Decimal("123.45"))
        self.assertEqual(parse_decimal(Decimal("10.00")), Decimal("10.00"))
        self.assertEqual(parse_decimal(42), Decimal("42"))
        self.assertIsNone(parse_decimal(12.34))
        self.assertIsNone(parse_decimal(True))
        self.assertIsNone(parse_decimal("NaN"))
        self.assertIsNone(parse_decimal("Infinity"))
        self.assertIsNone(parse_decimal(""))

    def test_exact_in_json_significant_digits(self) -> None:
        self.assertTrue(exact_in_json(Decimal("9999999999999.99"), 2))
        self.assertFalse(exact_in_json(Decimal("10000000000000.00"), 2))

    def test_rounded_lines_largest_remainder(self) -> None:
        amounts = [Decimal("33.3333"), Decimal("33.3334"), Decimal("33.3333")]
        result = rounded_lines(amounts, Decimal("100.00"), 2)
        self.assertEqual(result, [Decimal("33.33"), Decimal("33.34"), Decimal("33.33")])
        self.assertEqual(sum(result, Decimal(0)), Decimal("100.00"))


class TestBuildBillDraft(unittest.TestCase):
    def test_valid_approved_invoice(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(),
            contractor_expense_account="Contractors - ACME",
            reimbursements_expense_account="Reimbursements - ACME",
            erpnext_currency_precision=2,
        )
        self.assertIsInstance(draft, ReadyBillDraft)
        assert isinstance(draft, ReadyBillDraft)
        self.assertEqual(draft.total, Decimal("1500.00"))
        self.assertEqual(draft.bill_no, "INV-2026-001 TK4444555566667777")
        self.assertEqual(len(draft.lines), 1)
        self.assertEqual(draft.lines[0].amount, Decimal("1500.00"))
        self.assertEqual(draft.lines[0].account_id, "Contractors - ACME")

    def test_completed_invoice_is_accepted(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(status="COMPLETED"),
            contractor_expense_account="Contractors - ACME",
        )
        self.assertIsInstance(draft, ReadyBillDraft)

    def test_pending_invoice_is_skipped(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(status="PENDING"),
            contractor_expense_account="Contractors - ACME",
        )
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("PENDING", draft.reason)

    def test_taxed_invoice_is_skipped(self) -> None:
        inv = _sample_invoice(
            total="1650.00",
            lines=[
                {
                    "description": "Services",
                    "quantity": "10",
                    "unitAmount": "150.00",
                    "taxAmount": "150.00",
                    "discountAmount": "0",
                }
            ],
        )
        draft = build_bill_draft(inv, contractor_expense_account="Contractors - ACME")
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("tax", draft.reason.lower())

    def test_non_fiat_currency_is_skipped(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(currency="USDC"),
            contractor_expense_account="Contractors - ACME",
        )
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("USDC", draft.reason)

    def test_disabled_currency_in_erpnext_is_skipped(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(currency="EUR"),
            contractor_expense_account="Contractors - ACME",
            erpnext_currency_precision=None,
        )
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("not enabled", draft.reason)

    def test_excess_decimal_places_is_skipped(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(total="100.125", lines=[{"description": "Work", "unitAmount": "100.125"}]),
            contractor_expense_account="Contractors - ACME",
            erpnext_currency_precision=2,
        )
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("decimal places", draft.reason)

    def test_zero_and_negative_totals_skipped(self) -> None:
        for bad_total in ("0", "0.00", "-50.00"):
            draft = build_bill_draft(
                _sample_invoice(total=bad_total, lines=[]),
                contractor_expense_account="Contractors - ACME",
            )
            self.assertIsInstance(draft, SkippedBillDraft)

    def test_negative_line_skipped(self) -> None:
        inv = _sample_invoice(
            total="90.00",
            lines=[
                {"description": "Work", "quantity": "1", "unitAmount": "100.00"},
                {"description": "Credit", "quantity": "1", "unitAmount": "10.00", "discountAmount": "20.00"},
            ],
        )
        draft = build_bill_draft(inv, contractor_expense_account="Contractors - ACME")
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("negative line", draft.reason.lower())

    def test_mismatched_line_sum_skipped(self) -> None:
        inv = _sample_invoice(
            total="1500.00",
            lines=[{"description": "Work", "quantity": "1", "unitAmount": "1400.00"}],
        )
        draft = build_bill_draft(inv, contractor_expense_account="Contractors - ACME")
        self.assertIsInstance(draft, SkippedBillDraft)
        assert isinstance(draft, SkippedBillDraft)
        self.assertIn("add up", draft.reason)

    def test_optional_fields_omitted_and_reimbursement_routing(self) -> None:
        inv = {
            "invoiceId": "aaaaaaaa-1111-2222-3333-444444444444",
            "invoiceNumber": "INV-9",
            "status": "APPROVED",
            "invoiceDate": "2026-12-01",
            "dueDate": None,
            "currency": "USD",
            "total": "250.00",
            "roleInOrgId": "bbbbbbbb-1111-2222-3333-444444444444",
            "vendorName": "Taylor <Corp>",
            "lines": [
                {"description": "Consulting & <Advisory>", "unitAmount": "200.00"},
                {"description": "Flight", "amount": "50.00", "merchant": "Delta"},
            ],
        }
        draft = build_bill_draft(
            inv,
            contractor_expense_account="Contractors - ACME",
            reimbursements_expense_account="Reimbursements - ACME",
        )
        self.assertIsInstance(draft, ReadyBillDraft)
        assert isinstance(draft, ReadyBillDraft)
        self.assertEqual(draft.due_date, "2026-12-01")
        self.assertEqual(draft.contractor_email, "")
        self.assertEqual(draft.lines[0].account_id, "Contractors - ACME")
        self.assertEqual(draft.lines[0].description_html, "Consulting &amp; &lt;Advisory&gt;")
        self.assertEqual(draft.lines[1].account_id, "Reimbursements - ACME")
        self.assertEqual(draft.lines[1].memo, "Reimbursement, Delta: Flight")


    def test_parse_decimal_rejects_underscores_and_non_ascii_digits(self) -> None:
        self.assertIsNone(parse_decimal("1_000.00"))
        self.assertIsNone(parse_decimal("١٢٣.45"))
        self.assertIsNone(parse_decimal("NaN"))
        self.assertIsNone(parse_decimal("Infinity"))
        self.assertEqual(parse_decimal("1234.56"), Decimal("1234.56"))

    def test_huge_total_skips_instead_of_crashing(self) -> None:
        draft = build_bill_draft(
            _sample_invoice(
                total="1E+30",
                lines=[{"description": "Huge", "quantity": "1", "unitAmount": "1E+30"}],
            ),
            contractor_expense_account="Contractors - ACME",
            erpnext_currency_precision=2,
        )
        self.assertIsInstance(draft, SkippedBillDraft)

    def test_missing_lines_key_is_skipped(self) -> None:
        inv = _sample_invoice()
        inv.pop("lines", None)
        draft = build_bill_draft(
            inv,
            contractor_expense_account="Contractors - ACME",
            erpnext_currency_precision=2,
        )
        self.assertIsInstance(draft, SkippedBillDraft)
        self.assertIn("lines", draft.reason.lower())

    def test_vendor_name_for_respects_contact_safe_cap_and_collisions(self) -> None:
        long_name = "A" * 160
        long_email = "contractor." + ("x" * 100) + "@example.com"
        chosen = vendor_name_for(long_name, long_email, "role-1234-5678-90ab-cdef12345678", [])
        self.assertLessEqual(len(chosen), 64)
        taken = [chosen]
        chosen2 = vendor_name_for(long_name, long_email, "role-1234-5678-90ab-cdef12345678", taken)
        self.assertLessEqual(len(chosen2), 64)
        self.assertNotEqual(chosen.lower(), chosen2.lower())
        self.assertNotIn("(", chosen2)
        taken.append(chosen2)
        chosen3 = vendor_name_for(long_name, long_email, "role-1234-5678-90ab-cdef12345678", taken)
        self.assertLessEqual(len(chosen3), 64)
        self.assertNotIn(chosen3.lower(), {t.lower() for t in taken})

    def test_vendor_name_for_falls_back_to_mark_when_email_exceeds_cap(self) -> None:
        name = "Jordan Rivera Consulting"
        long_email = "jordan.rivera.consulting.uk@very-long-contractor-domain.example.com"
        chosen = vendor_name_for(name, long_email, "11111111-aaaa-4bbb-8ccc-000000000001", [name])
        self.assertLessEqual(len(chosen), 64)
        self.assertIn("TK8CCC000000000001", chosen)
        self.assertNotIn("(", chosen)


if __name__ == "__main__":
    unittest.main()
