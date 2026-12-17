import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, now_datetime


class MarketingContent(Document):
	def validate(self):
		if self.status == "Published":
			prev_status = self.get_doc_before_save().status if self.get_doc_before_save() else None
			req = frappe.db.get_value(
				"AI Marketing Settings",
				{"brand_profile": self.brand_profile},
				"require_manual_approval",
			)
			require_approval = True if req is None else bool(cint(req))
			if require_approval and prev_status not in ("Approved", "Published"):
				frappe.throw(
					_("Content must be manually Approved before it can be marked as Published.")
				)

		if self.status == "Approved" and not self.approved_by:
			self.approved_by = frappe.session.user
			self.approved_at = now_datetime()
		elif self.status in ("Draft", "Waiting Visuals", "Pending Human Approval", "Rejected"):
			self.approved_by = None
			self.approved_at = None
