import frappe
from frappe import _
from frappe.utils import cint, get_url, now_datetime
import requests


def _get_n8n_headers(settings) -> dict:
	headers = {"Content-Type": "application/json"}
	secret = settings.get_password("n8n_webhook_secret", raise_exception=False)
	if secret:
		headers["X-AI-Marketing-Secret"] = secret
	return headers


def _require_str(value, field_label: str) -> str:
	if not isinstance(value, str) or not value.strip():
		frappe.throw(_("{0} must be a non-empty string.").format(field_label))
	return value.strip()


@frappe.whitelist()
def trigger_discovery_agent(brand_profile: str) -> dict:
	"""Queue Brand Market Profile and ERPNext catalog context for n8n Agent-01."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	doc.check_permission("write")

	settings = frappe.get_single("AI Marketing Settings")
	if not settings.n8n_base_url:
		frappe.throw(_("Please configure n8n Base URL in AI Marketing Settings first."))

	doc.db_set("audit_status", "In Progress")
	frappe.enqueue(
		"ai_marketing.api._send_discovery_webhook",
		brand_profile=brand_profile,
		site_url=get_url(),
		queue="short",
		enqueue_after_commit=True,
	)
	return {"status": "queued", "brand_profile": brand_profile}


def _send_discovery_webhook(brand_profile: str, site_url: str) -> None:
	"""Background worker that posts discovery payload to n8n Agent-01."""
	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	settings = frappe.get_single("AI Marketing Settings")
	path = (settings.discovery_webhook_path or "/webhook/ai-marketing/discovery").strip()
	if not path.startswith("/"):
		path = "/" + path
	webhook_url = settings.n8n_base_url.rstrip("/") + path

	items = frappe.get_all(
		"Item",
		filters={"disabled": 0, "is_sales_item": 1},
		fields=["name", "item_name", "item_group", "description", "standard_rate", "image"],
		limit=50,
	)

	payload = {
		"site_url": site_url,
		"brand_profile": doc.as_dict(),
		"items_sample": items,
		"llm_provider": settings.default_llm_provider,
		"image_provider": settings.default_image_provider,
	}

	try:
		resp = requests.post(
			webhook_url,
			data=frappe.as_json(payload),
			headers=_get_n8n_headers(settings),
			timeout=15,
		)
		resp.raise_for_status()
	except Exception:
		doc.db_set("audit_status", "Failed")
		frappe.db.commit()
		frappe.log_error(frappe.get_traceback(), "AI Marketing: _send_discovery_webhook failed")


@frappe.whitelist()
def save_discovery_audit(
	brand_profile: str, ai_audit_summary: str, audit_status: str = "Completed"
) -> dict:
	"""Webhook callback for n8n Agent-01 to save audit results back to ERPNext."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	if audit_status not in ("Pending", "In Progress", "Completed", "Failed"):
		frappe.throw(_("Invalid audit status: {0}").format(audit_status))

	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	doc.ai_audit_summary = ai_audit_summary
	doc.audit_status = audit_status
	doc.save()
	return {"status": "saved", "brand_profile": brand_profile}


@frappe.whitelist()
def get_erpnext_marketing_context(brand_profile: str) -> dict:
	"""Return active items, stock levels, and brand profile for n8n AI agents."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	profile = frappe.get_doc("Brand Market Profile", brand_profile)
	profile.check_permission("read")
	frappe.has_permission("Item", "read", throw=True)

	items = frappe.db.sql(
		"""
		SELECT
			i.name,
			i.item_name,
			i.item_group,
			i.standard_rate,
			i.image,
			COALESCE(SUM(b.actual_qty), 0) AS total_stock
		FROM `tabItem` i
		LEFT JOIN `tabBin` b ON b.item_code = i.name
		WHERE i.disabled = 0 AND i.is_sales_item = 1
		GROUP BY i.name
		ORDER BY i.modified DESC
		LIMIT 100
		""",
		as_dict=True,
	)
	return {
		"brand_profile": profile.as_dict(),
		"items": items,
		"campaigns": frappe.get_list("Campaign", fields=["name", "campaign_name", "description"], limit_page_length=20),
		"coupon_codes": frappe.get_list(
			"Coupon Code",
			fields=["name", "coupon_name", "coupon_code", "pricing_rule", "valid_from", "valid_upto"],
			limit_page_length=20,
		),
		"pricing_rules": frappe.get_list(
			"Pricing Rule",
			filters={"disable": 0, "selling": 1},
			fields=["name", "title", "discount_percentage", "discount_amount", "valid_from", "valid_upto"],
			limit_page_length=20,
		),
	}


@frappe.whitelist()
def get_approved_content(limit: int = 20) -> list:
	"""Return ONLY manually approved content ready for Agent-07 Omni-Publisher."""
	safe_limit = min(max(cint(limit) or 20, 1), 100)
	return frappe.get_list(
		"Marketing Content",
		filters={"status": "Approved"},
		fields=[
			"name",
			"brand_profile",
			"channel",
			"content_type",
			"title",
			"body",
			"media_attachment",
			"scheduled_at",
			"utm_campaign",
		],
		order_by="scheduled_at asc, creation asc",
		limit_page_length=safe_limit,
	)


@frappe.whitelist()
def mark_content_published(content_name: str, published_url: str = "") -> dict:
	"""Mark a Marketing Content record as Published after Agent-07 posts it."""
	content_name = _require_str(content_name, _("Content Name"))
	doc = frappe.get_doc("Marketing Content", content_name)
	if doc.status != "Approved":
		frappe.throw(_("Only Approved content can be marked as Published."))
	doc.status = "Published"
	doc.published_url = published_url
	doc.save()
	return {"status": "published", "name": doc.name, "published_at": str(now_datetime())}


@frappe.whitelist()
def create_lead_from_agent(
	lead_name: str,
	mobile_no: str = "",
	email_id: str = "",
	source_channel: str = "AI Marketing Agent",
	campaign_name: str = "",
	notes: str = "",
	demo_datetime: str = "",
) -> dict:
	"""Create an ERPNext Lead (and optional Demo Event) from Agent-08."""
	lead_name = _require_str(lead_name, _("Lead Name"))

	valid_source = None
	if source_channel and frappe.db.exists("Lead Source", source_channel):
		valid_source = source_channel

	valid_campaign = None
	if campaign_name and frappe.db.exists("Campaign", campaign_name):
		valid_campaign = campaign_name

	note_lines = [f"Source Channel: {source_channel}"] if source_channel else []
	if notes:
		note_lines.append(notes)
	combined_notes = "\n".join(note_lines)

	lead = frappe.get_doc(
		{
			"doctype": "Lead",
			"lead_name": lead_name,
			"mobile_no": mobile_no,
			"email_id": email_id,
			"source": valid_source,
			"campaign_name": valid_campaign,
			"notes": [{"note": combined_notes}] if combined_notes else [],
		}
	)
	lead.insert()

	event_name = None
	if demo_datetime:
		event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": f"Demo Meeting: {lead_name}",
				"starts_on": demo_datetime,
				"event_type": "Public",
				"description": combined_notes or "Booked by AI Agent-08",
				"event_participants": [
					{"reference_doctype": "Lead", "reference_docname": lead.name}
				],
			}
		)
		event.insert()
		event_name = event.name

	return {"lead": lead.name, "event": event_name}
