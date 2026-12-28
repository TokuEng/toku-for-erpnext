# Toku for ERPNext

**Toku for ERPNext** is an open-source Frappe app (MIT) that works alongside ERPNext to import approved contractor invoices from Toku as **draft Purchase Invoices**.

## What it does

- Connects read-only to Toku's fixed HTTPS API (`https://api.toku.com/accounting/contractor-invoices`) using your organization's Toku API key (`invoices:read` scope).
- Creates each approved contractor invoice once in ERPNext as a **Draft Purchase Invoice** (`docstatus = 0`) with:
  - The contractor mapped to an ERPNext Supplier (reusing existing mappings or matching an existing Supplier by email only (never by name alone) or creating an Individual Supplier, and skipping disabled or on-hold matched suppliers).
  - Currency, invoice date, posting date, due date, and line items mapped to your chosen Expense account (with an optional separate Expense account for reimbursements).
  - Toku's unique invoice reference stored in `bill_no` (with Toku's deterministic invoice mark), matching Toku's direct ERPNext connection so organizations migrating between them do not get duplicate bills.
- Runs all money calculations on the Toku side in exact `Decimal` arithmetic (40-digit precision) and reloads every saved Purchase Invoice from ERPNext's database to verify that the persisted total matches Toku's total exactly with zero automatic tax rows, zero tax withholding, and zero automatic discounts.
- Skips incomplete or ambiguous invoices (such as non-fiat currencies, invoices carrying tax lines, negative lines, disabled suppliers, or line-total mismatches) and records a plain-English reason in **Toku Invoice Sync Log**.
- Keeps a permanent per-invoice sync record across all companies so submitted, cancelled, or deleted bills are never drafted a second time.
- Uses incremental background syncs on the Hourly schedule and a daily full re-read on both Hourly and Daily schedules so late completions are always picked up.

## What it never does

- Never submits, posts, or pays any Purchase Invoice in ERPNext.
- Never creates, modifies, or deletes any data in Toku.
- Never logs or displays your Toku API key after saving.
- Never runs until an ERPNext System Manager or Accounts Manager turns it on in **Toku Settings**.

## Important note when migrating from Toku's direct ERPNext connection

Use only **one** invoice import path per ERPNext Company at a time (either this app or Toku's direct ERPNext push). If you switch from Toku's direct push to this app, existing bills matched by `bill_no` or Toku's invoice mark are automatically recognized as duplicates across Draft, Submitted, and Cancelled Purchase Invoices.

## Compatibility

- Frappe `>=15.0.0,<17.0.0`
- ERPNext `>=15.0.0,<17.0.0` (tested in CI on both ERPNext v15 and v16)

## Setup

1. Install the app on your ERPNext site:
   ```bash
   bench get-app https://github.com/TokuEng/toku-for-erpnext
   bench --site <your-site> install-app toku_erpnext
   bench --site <your-site> migrate
   ```
2. In Toku, open **Settings > Developer > API keys** and create an organization API key with only **Invoices: Read** (`invoices:read`).
3. In ERPNext, open **Toku Settings** (accessible only to **System Manager** and **Accounts Manager**).
4. Review the **What Is Exchanged With Toku** notice, paste your Toku API key, choose your **Company** and **Contractor Expense Account** (and optional **Reimbursements Expense Account**), and save.
5. Click **Test Connection** to verify read-only access.
6. Check **Enable Toku Contractor Invoice Sync**, save, and click **Sync Now** (or let the Hourly / Daily schedule run).
7. Review imported draft bills in **Purchase Invoice** (filtered to Draft) and any skipped items in **Toku Invoice Sync Log**.

For invoices in a currency other than your Company's default currency, enable that currency in ERPNext and either turn on **Allow Multi-Currency Invoices against Single Party Account** in **Accounts Settings** or assign a currency-matched Payable account to the Supplier.

## Development and testing

Run pure-Python unit tests and lint:

```bash
ruff check .
pytest -v tests
```

Run ERPNext integration tests inside a bench:

```bash
bench --site <your-site> run-tests --app toku_erpnext
```

## Links & Support

- Website: https://www.toku.com
- Documentation: https://help.toku.com
- Support & Issues: https://github.com/TokuEng/toku-for-erpnext/issues (or email support@toku.com)
- Terms of Use: https://www.toku.com/terms-of-use
- Privacy Policy: https://www.toku.com/privacy-policy

## License

MIT License. See [LICENSE](LICENSE).
