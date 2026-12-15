frappe.ui.form.on("Brand Market Profile", {
	refresh(frm) {
		if (!frm.is_new()) {
			frm.add_custom_button(__("Run Discovery & Audit (Agent-01)"), () => {
				frappe.call({
					method: "ai_marketing.api.trigger_discovery_agent",
					args: { brand_profile: frm.doc.name },
					freeze: true,
					freeze_message: __("Sending profile to Agent-01 in n8n..."),
					callback(r) {
						if (!r.exc) {
							frappe.show_alert({
								message: __("Agent-01 triggered successfully"),
								indicator: "green",
							});
							frm.reload_doc();
						}
					},
				});
			}, __("AI Agents"));
		}
	},
});
