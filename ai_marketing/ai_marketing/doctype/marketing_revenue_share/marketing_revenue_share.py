import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate


class MarketingRevenueShare(Document):
	def validate(self):
		if self.from_date and self.to_date and getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("From Date cannot be after To Date."))
		self.calculate_share()

	@frappe.whitelist()
	def calculate_share(self):
		if not (self.company and self.from_date and self.to_date):
			return

		total_sales = frappe.db.sql(
			"""
			SELECT COALESCE(SUM(base_net_total), 0)
			FROM `tabSales Invoice`
			WHERE docstatus = 1
			  AND company = %s
			  AND posting_date BETWEEN %s AND %s
			""",
			(self.company, self.from_date, self.to_date),
		)[0][0]

		has_coupon_col = frappe.db.has_column("Sales Invoice", "coupon_code")
		coupon_condition = "COALESCE(si.coupon_code, '') != '' OR " if has_coupon_col else ""

		attributed_sales = frappe.db.sql(
			f"""
			SELECT COALESCE(SUM(si.base_net_total), 0)
			FROM `tabSales Invoice` si
			LEFT JOIN `tabCustomer` c ON c.name = si.customer
			LEFT JOIN `tabLead` l ON l.name = c.lead_name
			WHERE si.docstatus = 1
			  AND si.company = %s
			  AND si.posting_date BETWEEN %s AND %s
			  AND (
			      {coupon_condition}
			      COALESCE(l.campaign_name, '') != ''
			      OR COALESCE(l.source, '') LIKE '%%AI Marketing%%'
			  )
			""",
			(self.company, self.from_date, self.to_date),
		)[0][0]

		self.total_sales_invoices = flt(total_sales)
		self.attributed_sales = flt(attributed_sales)
		self.incremental_sales = max(0.0, flt(self.total_sales_invoices) - flt(self.baseline_monthly_sales))

		if self.calculation_method == "Direct Attribution (UTM/Lead/Coupon)":
			self.billable_sales_base = self.attributed_sales
		elif self.calculation_method == "Incremental Above Baseline":
			self.billable_sales_base = self.incremental_sales
		else:
			self.billable_sales_base = max(self.attributed_sales, self.incremental_sales)

		self.commission_amount = flt(self.billable_sales_base) * (flt(self.share_percentage) / 100.0)
