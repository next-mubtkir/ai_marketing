frappe.ui.form.on("Marketing Revenue Share", {
	refresh(frm) {
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Recalculate from Sales Invoices"), () => {
				frm.call("calculate_share").then(() => frm.refresh_fields());
			});
		}
	},
});
