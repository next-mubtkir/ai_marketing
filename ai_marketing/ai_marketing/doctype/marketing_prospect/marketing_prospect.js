frappe.ui.form.on("Marketing Prospect", {
	refresh(frm) {
		if (!frm.is_new() && !frm.doc.converted_lead) {
			frm.add_custom_button(__("Convert to ERPNext Lead"), () => {
				frappe.call({
					method: "ai_marketing.api.convert_prospect_to_lead",
					args: { prospect_name: frm.doc.name },
					freeze: true,
					callback(r) {
						if (!r.exc) {
							frappe.show_alert({
								message: __("Converted to Lead: {0}", [r.message.lead]),
								indicator: "green",
							});
							frm.reload_doc();
						}
					},
				});
			}).addClass("btn-primary");
		}
	},
});
