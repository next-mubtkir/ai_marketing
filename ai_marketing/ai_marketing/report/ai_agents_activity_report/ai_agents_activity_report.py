import frappe
from frappe import _


def execute(filters=None):
	filters = filters or {}
	columns = [
		{"label": _("Agent"), "fieldname": "agent_name", "fieldtype": "Data", "width": 220},
		{"label": _("Brand Profile"), "fieldname": "brand_profile", "fieldtype": "Link", "options": "Brand Market Profile", "width": 160},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 100},
		{"label": _("Items Processed"), "fieldname": "items_processed", "fieldtype": "Int", "width": 120},
		{"label": _("Task Summary"), "fieldname": "summary", "fieldtype": "Data", "width": 320},
		{"label": _("Execution Time"), "fieldname": "creation", "fieldtype": "Datetime", "width": 160},
	]

	conditions = []
	values = {}
	if filters.get("brand_profile"):
		conditions.append("brand_profile = %(brand_profile)s")
		values["brand_profile"] = filters["brand_profile"]
	if filters.get("agent_name"):
		conditions.append("agent_name = %(agent_name)s")
		values["agent_name"] = filters["agent_name"]

	where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""
	data = frappe.db.sql(
		f"""
		SELECT agent_name, brand_profile, status, items_processed, summary, creation
		FROM `tabMarketing Agent Log`
		{where_sql}
		ORDER BY creation DESC
		LIMIT 200
		""",
		values,
		as_dict=True,
	)
	return columns, data
