const EXCLUDED_ACCOUNT_TYPES = [
	"Depreciation",
	"Expenses Included In Asset Valuation",
	"Expenses Included In Valuation",
	"Round Off",
	"Round Off for Opening",
	"Stock Adjustment",
	"Tax",
];

function expense_account_query(frm) {
	return {
		filters: {
			company: frm.doc.company || "",
			root_type: "Expense",
			is_group: 0,
			disabled: 0,
			freeze_account: ["!=", "Yes"],
			account_type: ["not in", EXCLUDED_ACCOUNT_TYPES],
		},
	};
}

frappe.ui.form.on("Toku Settings", {
	setup(frm) {
		frm.set_query("expense_account", () => expense_account_query(frm));
		frm.set_query("reimbursements_expense_account", () => expense_account_query(frm));
	},

	company(frm) {
		if (frm.doc.expense_account) {
			frm.set_value("expense_account", "");
		}
		if (frm.doc.reimbursements_expense_account) {
			frm.set_value("reimbursements_expense_account", "");
		}
	},

	refresh(frm) {
		frm.add_custom_button(__("Test Connection"), () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save Toku Settings before testing the connection."));
				return;
			}
			frappe.call({
				method: "toku_erpnext.api.test_connection",
				freeze: true,
				freeze_message: __("Connecting to Toku..."),
				callback(r) {
					if (r.message && r.message.ok) {
						frappe.msgprint({
							title: __("Connection Successful"),
							message: r.message.message,
							indicator: "green",
						});
					}
				},
			});
		});

		frm.add_custom_button(__("Sync Now"), () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save Toku Settings before running a sync."));
				return;
			}
			if (!frm.doc.enabled) {
				frappe.msgprint(__("Enable Toku Contractor Invoice Sync and save before running a sync."));
				return;
			}
			frappe.call({
				method: "toku_erpnext.api.sync_now",
				freeze: true,
				freeze_message: __("Queuing Toku contractor invoice sync..."),
				callback(r) {
					frm.reload_doc();
					if (!r.message) {
						return;
					}
					if (r.message.queued) {
						frappe.msgprint({
							title: __("Toku Sync Queued"),
							message: r.message.message,
							indicator: "blue",
						});
					} else if (r.message.summary) {
						frappe.msgprint({
							title: __("Toku Sync Complete"),
							message: r.message.summary,
							indicator: r.message.failed > 0 ? "orange" : "green",
						});
					}
				},
			});
		});

		frm.add_custom_button(__("View Sync Log"), () => {
			frappe.set_route("List", "Toku Invoice Sync Log");
		});
	},
});
