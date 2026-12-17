frappe.query_reports["AI Agents Activity Report"] = {
	"filters": [
		{
			"fieldname": "brand_profile",
			"label": __("Brand Profile"),
			"fieldtype": "Link",
			"options": "Brand Market Profile",
		},
		{
			"fieldname": "agent_name",
			"label": __("Agent"),
			"fieldtype": "Select",
			"options": "\nAgent-01: Salman (Discovery)\nAgent-02: Nawaf (Trends)\nAgent-03: Turki (Competitors)\nAgent-04: Faisal (Strategy)\nAgent-05: Sarah (Content & SEO)\nAgent-06: Reem (Visuals)\nAgent-07: Khalid (Publisher)\nAgent-08: Fahad (Sales & Demo)\nAgent-09: Omar (ROI Auditor)\nAgent-10: Abdullah (Social Listener)\nAgent-11: Hadi (Executive Manager)\nAgent-12: Ziyad (Keywords)\nAgent-13: Sultan (Product Growth)\nAgent-14: Noura (Retention)\nAgent-15: Talal (Lead Nurturing)\nAgent-16: Layla (Paid Ads ROAS)",
		},
	],
};
