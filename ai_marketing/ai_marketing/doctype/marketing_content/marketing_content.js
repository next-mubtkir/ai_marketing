frappe.ui.form.on("Marketing Content", {
	refresh(frm) {
		if (!frm.is_new() && frm.doc.status !== "Approved" && frm.doc.status !== "Published") {
			frm.add_custom_button(__("Approve for Publishing"), () => {
				frm.set_value("status", "Approved");
				frm.save();
			}).addClass("btn-primary");
		}
	},
});
