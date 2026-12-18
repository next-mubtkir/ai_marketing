import json
import frappe
from frappe import _
from frappe.utils import cint, get_url, now_datetime
import requests


def _get_settings(brand_profile: str = ""):
	"""Return per-profile AI Marketing Settings doc (or first available settings doc)."""
	if brand_profile and frappe.db.exists("AI Marketing Settings", brand_profile):
		return frappe.get_doc("AI Marketing Settings", brand_profile)
	first_name = frappe.db.get_value("AI Marketing Settings", {}, "name")
	if first_name:
		return frappe.get_doc("AI Marketing Settings", first_name)
	return None


def _get_n8n_headers(settings) -> dict:
	headers = {"Content-Type": "application/json"}
	if settings:
		secret = settings.get_password("n8n_webhook_secret", raise_exception=False)
		if secret:
			headers["X-AI-Marketing-Secret"] = secret
	return headers


def _require_str(value, field_label: str) -> str:
	if not isinstance(value, str) or not value.strip():
		frappe.throw(_("{0} must be a non-empty string.").format(field_label))
	return value.strip()


def _safe_profile_dict(profile) -> dict:
	data = profile.as_dict()
	data.pop("external_api_secret", None)
	data.pop("wp_app_password", None)
	return data


def _fetch_items_for_profile(profile, limit: int = 100) -> list:
	"""Fetch items according to profile.erp_source_mode and optional target_item_group."""
	mode = profile.erp_source_mode or "Same ERPNext Site"
	item_group = (profile.target_item_group or "").strip()

	if mode == "No ERPNext (Manual)":
		return []

	if mode == "External ERPNext API":
		base_url = (profile.external_erpnext_url or "").strip().rstrip("/")
		api_key = (profile.external_api_key or "").strip()
		api_secret = profile.get_password("external_api_secret", raise_exception=False) or ""
		if not (base_url and api_key and api_secret):
			return []

		filters = [["disabled", "=", 0], ["is_sales_item", "=", 1]]
		if item_group:
			filters.append(["item_group", "=", item_group])

		try:
			resp = requests.get(
				f"{base_url}/api/resource/Item",
				params={
					"fields": json.dumps(
						["name", "item_name", "item_group", "description", "standard_rate", "image"]
					),
					"filters": json.dumps(filters),
					"limit_page_length": min(max(cint(limit), 1), 100),
				},
				headers={"Authorization": f"token {api_key}:{api_secret}"},
				timeout=12,
			)
			resp.raise_for_status()
			return resp.json().get("data", [])
		except Exception:
			frappe.log_error(frappe.get_traceback(), "AI Marketing: External ERPNext API fetch failed")
			return []

	# Default: Same ERPNext Site
	group_clause = "AND i.item_group = %s" if item_group else ""
	params = [item_group] if item_group else []
	params.append(min(max(cint(limit), 1), 100))

	return frappe.db.sql(
		f"""
		SELECT
			i.name,
			i.item_name,
			i.item_group,
			i.description,
			i.standard_rate,
			i.image,
			COALESCE(SUM(b.actual_qty), 0) AS total_stock
		FROM `tabItem` i
		LEFT JOIN `tabBin` b ON b.item_code = i.name
		WHERE i.disabled = 0 AND i.is_sales_item = 1 {group_clause}
		GROUP BY i.name
		ORDER BY i.modified DESC
		LIMIT %s
		""",
		tuple(params),
		as_dict=True,
	)


def _is_agents_enabled(brand_profile: str = "") -> bool:
	if brand_profile:
		if frappe.db.exists("Brand Market Profile", brand_profile):
			client_active = frappe.db.get_value("Brand Market Profile", brand_profile, "is_active")
			if client_active is not None and not cint(client_active):
				return False
		if frappe.db.exists("AI Marketing Settings", brand_profile):
			s_active = frappe.db.get_value("AI Marketing Settings", brand_profile, "enable_ai_agents")
			if s_active is not None and not cint(s_active):
				return False
	return True


@frappe.whitelist()
def trigger_discovery_agent(brand_profile: str) -> dict:
	"""Queue Brand Market Profile and ERPNext catalog context for n8n Agent-01."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	if not _is_agents_enabled(brand_profile):
		frappe.throw(_("AI Agents are currently paused for this client."))
	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	doc.check_permission("write")

	settings = _get_settings(brand_profile)
	if not settings or not settings.n8n_base_url:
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
	settings = _get_settings(brand_profile)
	if not settings or not settings.n8n_base_url:
		doc.db_set("audit_status", "Failed")
		frappe.db.commit()
		return
	path = (settings.discovery_webhook_path or "/webhook/ai-marketing/discovery").strip()
	if not path.startswith("/"):
		path = "/" + path
	webhook_url = settings.n8n_base_url.rstrip("/") + path

	items = _fetch_items_for_profile(doc, limit=50)

	payload = {
		"site_url": site_url,
		"brand_profile": _safe_profile_dict(doc),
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
	brand_profile: str,
	ai_audit_summary: str,
	audit_status: str = "Completed",
	competitors_urls: str = "",
) -> dict:
	"""Webhook callback for n8n Agent-01 to save audit results and suggested competitors."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	if audit_status not in ("Pending", "In Progress", "Completed", "Failed"):
		frappe.throw(_("Invalid audit status: {0}").format(audit_status))

	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	doc.ai_audit_summary = ai_audit_summary
	doc.audit_status = audit_status
	if competitors_urls and not (doc.competitors_urls or "").strip():
		doc.competitors_urls = competitors_urls.strip()
	doc.save()
	return {"status": "saved", "brand_profile": brand_profile}


@frappe.whitelist()
def get_erpnext_marketing_context(brand_profile: str) -> dict:
	"""Return active items (filtered by group/mode), campaigns, and offers for n8n AI agents."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	if not _is_agents_enabled(brand_profile):
		return {"paused": True, "items": [], "opportunities": [], "campaigns": [], "coupon_codes": [], "pricing_rules": []}
	profile = frappe.get_doc("Brand Market Profile", brand_profile)
	profile.check_permission("read")
	frappe.has_permission("Item", "read", throw=True)

	items = _fetch_items_for_profile(profile, limit=100)
	is_same_site = (profile.erp_source_mode or "Same ERPNext Site") == "Same ERPNext Site"

	return {
		"brand_profile": _safe_profile_dict(profile),
		"items": items,
		"opportunities": frappe.get_list(
			"Marketing Opportunity",
			filters={"brand_profile": profile.name, "status": ["in", ["New", "Accepted"]]},
			fields=["name", "source_agent", "title", "urgency", "reference_url", "recommended_angle"],
			order_by="creation desc",
			limit_page_length=15,
		),
		"campaigns": frappe.get_list("Campaign", fields=["name", "campaign_name", "description"], limit_page_length=20)
		if is_same_site
		else [],
		"coupon_codes": frappe.get_list(
			"Coupon Code",
			fields=["name", "coupon_name", "coupon_code", "pricing_rule", "valid_from", "valid_upto"],
			limit_page_length=20,
		)
		if is_same_site
		else [],
		"pricing_rules": frappe.get_list(
			"Pricing Rule",
			filters={"disable": 0, "selling": 1},
			fields=["name", "title", "discount_percentage", "discount_amount", "valid_from", "valid_upto"],
			limit_page_length=20,
		)
		if is_same_site
		else [],
	}


@frappe.whitelist()
def get_approved_content(limit: int = 20) -> list:
	"""Return ONLY manually approved content ready for Agent-07 Omni-Publisher."""
	if not _is_agents_enabled():
		return []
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


@frappe.whitelist()
def log_agent_activity(
	agent_name: str,
	brand_profile: str = "",
	status: str = "Success",
	items_processed: int = 0,
	summary: str = "",
	n8n_execution_id: str = "",
) -> dict:
	"""Record an AI agent execution in Marketing Agent Log for reporting."""
	agent_name = _require_str(agent_name, _("Agent"))
	if status not in ("Success", "Partial", "Failed"):
		status = "Success"

	valid_brand = None
	if brand_profile and frappe.db.exists("Brand Market Profile", brand_profile):
		valid_brand = brand_profile

	log = frappe.get_doc(
		{
			"doctype": "Marketing Agent Log",
			"agent_name": agent_name,
			"brand_profile": valid_brand,
			"status": status,
			"items_processed": cint(items_processed),
			"summary": summary,
			"n8n_execution_id": n8n_execution_id,
		}
	)
	log.insert()
	return {"log": log.name}


@frappe.whitelist()
def get_manager_daily_summary() -> dict:
	"""Return aggregated activity across all agents for Hadi (Agent-11)."""
	if not _is_agents_enabled():
		return {"paused": True, "content_by_status": [], "opportunities_by_agent": [], "recent_logs": [], "leads_last_24h": 0}
	content_by_status = frappe.db.sql(
		"""
		SELECT status, COUNT(*) AS count
		FROM `tabMarketing Content`
		GROUP BY status
		""",
		as_dict=True,
	)
	opportunities_by_agent = frappe.db.sql(
		"""
		SELECT source_agent, status, COUNT(*) AS count
		FROM `tabMarketing Opportunity`
		GROUP BY source_agent, status
		""",
		as_dict=True,
	)
	recent_logs = frappe.db.sql(
		"""
		SELECT agent_name, brand_profile, status, items_processed, summary, creation
		FROM `tabMarketing Agent Log`
		WHERE creation >= DATE_SUB(NOW(), INTERVAL 24 HOUR)
		ORDER BY creation DESC
		LIMIT 50
		""",
		as_dict=True,
	)
	leads_24h = frappe.db.sql(
		"""
		SELECT COUNT(*) FROM `tabLead`
		WHERE creation >= DATE_SUB(NOW(), INTERVAL 24 HOUR)
		"""
	)[0][0]
	return {
		"content_by_status": content_by_status,
		"opportunities_by_agent": opportunities_by_agent,
		"recent_logs": recent_logs,
		"leads_last_24h": cint(leads_24h),
	}


@frappe.whitelist()
def send_whatsapp_alert(message: str, to_number: str = "", brand_profile: str = "") -> dict:
	"""Send WhatsApp alert strictly via installed mu-wats-api (WhatsApp Message DocType)."""
	message = _require_str(message, _("Message"))

	brand_number = ""
	if brand_profile and frappe.db.exists("Brand Market Profile", brand_profile):
		brand_number = frappe.db.get_value("Brand Market Profile", brand_profile, "manager_whatsapp_number") or ""
	if not brand_number:
		brand_number = frappe.db.get_value("Brand Market Profile", {"is_active": 1}, "manager_whatsapp_number") or ""

	target = (to_number or brand_number).strip()
	if not target:
		return {"status": "skipped", "reason": "No Alert WhatsApp Number configured on Brand Market Profile"}

	if not frappe.db.exists("DocType", "WhatsApp Message"):
		return {"status": "skipped", "reason": "mu-wats-api (WhatsApp Message) is not installed on this site"}

	try:
		wa_doc = frappe.get_doc(
			{
				"doctype": "WhatsApp Message",
				"type": "Outgoing",
				"to": target,
				"message": message,
				"content_type": "text",
			}
		)
		wa_doc.insert(ignore_permissions=True)
		return {"status": "sent_via_mu_wats_api", "name": wa_doc.name, "to": target}
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "AI Marketing: mu-wats-api send failed")
		return {"status": "failed", "error": str(exc)}


@frappe.whitelist()
def save_keywords_from_agent(brand_profile: str, listening_keywords: str) -> dict:
	"""Save generated Saudi keywords from Ziyad (Agent-12) into Brand Market Profile."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	doc = frappe.get_doc("Brand Market Profile", brand_profile)
	doc.listening_keywords = (listening_keywords or "").strip()
	doc.save()
	return {"status": "saved", "brand_profile": brand_profile}


@frappe.whitelist()
def save_competitor_comparison(
	brand_profile: str,
	service_or_product_name: str,
	our_price: float = 0.0,
	item_code: str = "",
	overall_recommendation: str = "",
	competitors_json: str = "[]",
) -> dict:
	"""Create or update a Competitor Comparison matrix record from Turki (Agent-03)."""
	brand_profile = _require_str(brand_profile, _("Brand Profile"))
	service_or_product_name = _require_str(service_or_product_name, _("Our Service / Product"))

	rows = json.loads(competitors_json) if isinstance(competitors_json, str) else (competitors_json or [])
	valid_item = item_code if (item_code and frappe.db.exists("Item", item_code)) else None

	existing = frappe.db.get_value(
		"Competitor Comparison",
		{"brand_profile": brand_profile, "service_or_product_name": service_or_product_name},
		"name",
	)
	if existing:
		doc = frappe.get_doc("Competitor Comparison", existing)
		doc.items = []
	else:
		doc = frappe.new_doc("Competitor Comparison")
		doc.brand_profile = brand_profile
		doc.service_or_product_name = service_or_product_name

	doc.item_code = valid_item
	doc.our_price = frappe.utils.flt(our_price)
	doc.last_analyzed_at = now_datetime()
	doc.overall_recommendation = overall_recommendation

	for r in rows:
		if not isinstance(r, dict) or not r.get("competitor_name"):
			continue
		doc.append(
			"items",
			{
				"competitor_name": str(r.get("competitor_name", ""))[:140],
				"competitor_url": str(r.get("competitor_url", "")),
				"similar_product_or_plan": str(r.get("similar_product_or_plan", ""))[:140],
				"competitor_price": str(r.get("competitor_price", ""))[:140],
				"price_difference_note": str(r.get("price_difference_note", ""))[:140],
				"our_advantages": str(r.get("our_advantages", "")),
				"competitor_advantages": str(r.get("competitor_advantages", "")),
			},
		)

	doc.save()
	return {"status": "saved", "name": doc.name}


@frappe.whitelist()
def get_product_growth_context() -> dict:
	"""Return top/slow items, competitor insights, and opportunities for Sultan (Agent-13)."""
	if not _is_agents_enabled():
		return {"paused": True, "top_items_60d": [], "competitor_comparisons": [], "recent_opportunities": []}
	top_items = frappe.db.sql(
		"""
		SELECT sii.item_code, sii.item_name, COUNT(*) AS invoice_count, SUM(sii.base_net_amount) AS revenue
		FROM `tabSales Invoice Item` sii
		INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		WHERE si.docstatus = 1 AND si.posting_date >= DATE_SUB(CURDATE(), INTERVAL 60 DAY)
		GROUP BY sii.item_code, sii.item_name
		ORDER BY revenue DESC
		LIMIT 15
		""",
		as_dict=True,
	)
	comparisons = frappe.get_list(
		"Competitor Comparison",
		fields=["name", "brand_profile", "service_or_product_name", "our_price", "overall_recommendation"],
		order_by="modified desc",
		limit_page_length=10,
	)
	opportunities = frappe.get_list(
		"Marketing Opportunity",
		fields=["source_agent", "title", "urgency", "recommended_angle"],
		order_by="creation desc",
		limit_page_length=15,
	)
	return {
		"top_items_60d": top_items,
		"competitor_comparisons": comparisons,
		"recent_opportunities": opportunities,
	}


@frappe.whitelist()
def get_retention_targets(inactive_days: int = 45) -> dict:
	"""Return recent buyers (for Google review requests) and inactive customers (for win-back) for Noura (Agent-14)."""
	if not _is_agents_enabled():
		return {"paused": True, "recent_buyers_for_reviews": [], "inactive_customers": []}
	days = min(max(cint(inactive_days) or 45, 7), 365)
	recent_buyers = frappe.db.sql(
		"""
		SELECT DISTINCT si.customer, si.customer_name, c.mobile_no, MAX(si.posting_date) AS last_purchase
		FROM `tabSales Invoice` si
		LEFT JOIN `tabCustomer` c ON c.name = si.customer
		WHERE si.docstatus = 1
		  AND si.posting_date BETWEEN DATE_SUB(CURDATE(), INTERVAL 7 DAY) AND DATE_SUB(CURDATE(), INTERVAL 2 DAY)
		GROUP BY si.customer, si.customer_name, c.mobile_no
		LIMIT 20
		""",
		as_dict=True,
	)
	inactive_customers = frappe.db.sql(
		"""
		SELECT si.customer, si.customer_name, c.mobile_no, MAX(si.posting_date) AS last_purchase, SUM(si.base_net_total) AS lifetime_spend
		FROM `tabSales Invoice` si
		LEFT JOIN `tabCustomer` c ON c.name = si.customer
		WHERE si.docstatus = 1
		GROUP BY si.customer, si.customer_name, c.mobile_no
		HAVING last_purchase < DATE_SUB(CURDATE(), INTERVAL %s DAY)
		ORDER BY lifetime_spend DESC
		LIMIT 20
		""",
		(days,),
		as_dict=True,
	)
	return {
		"recent_buyers_for_reviews": recent_buyers,
		"inactive_customers": inactive_customers,
	}


@frappe.whitelist()
def get_unconverted_leads(days_min: int = 1, days_max: int = 14) -> list:
	"""Return open Leads created between days_min and days_max ago for Talal (Agent-15)."""
	if not _is_agents_enabled():
		return []
	d_min = min(max(cint(days_min) or 1, 0), 90)
	d_max = min(max(cint(days_max) or 14, d_min + 1), 180)
	return frappe.db.sql(
		"""
		SELECT name, lead_name, mobile_no, email_id, source, campaign_name, status, creation
		FROM `tabLead`
		WHERE status IN ('Lead', 'Open', 'Replied')
		  AND DATE(creation) BETWEEN DATE_SUB(CURDATE(), INTERVAL %s DAY) AND DATE_SUB(CURDATE(), INTERVAL %s DAY)
		ORDER BY creation DESC
		LIMIT 30
		""",
		(d_max, d_min),
		as_dict=True,
	)


def _normalize_saudi_phone(phone: str) -> str:
	digits = "".join(ch for ch in (phone or "") if ch.isdigit())
	return digits[-9:] if len(digits) >= 9 else digits


@frappe.whitelist()
def check_lead_exists(
	lead_name: str = "",
	mobile_no: str = "",
	email_id: str = "",
	website: str = "",
) -> dict:
	"""Check if a prospect already exists in Marketing Prospect or Lead to prevent duplicates."""
	norm_phone = _normalize_saudi_phone(mobile_no)
	if norm_phone:
		for dt in ("Marketing Prospect", "Lead"):
			existing = frappe.db.sql(
				f"""
				SELECT name FROM `tab{dt}`
				WHERE RIGHT(REGEXP_REPLACE(COALESCE(mobile_no, ''), '[^0-9]', ''), 9) = %s
				LIMIT 1
				""",
				(norm_phone,),
			)
			if existing:
				return {"exists": True, "doctype": dt, "name": existing[0][0], "matched_by": "mobile_no"}

	if email_id and email_id.strip():
		for dt in ("Marketing Prospect", "Lead"):
			existing = frappe.db.get_value(dt, {"email_id": email_id.strip()}, "name")
			if existing:
				return {"exists": True, "doctype": dt, "name": existing, "matched_by": "email_id"}

	if website and website.strip():
		clean_web = website.strip().lower().replace("https://", "").replace("http://", "").rstrip("/")
		for dt in ("Marketing Prospect", "Lead"):
			existing = frappe.db.sql(
				f"""
				SELECT name FROM `tab{dt}`
				WHERE LOWER(COALESCE(website, '')) LIKE %s
				LIMIT 1
				""",
				(f"%{clean_web}%",),
			)
			if existing:
				return {"exists": True, "doctype": dt, "name": existing[0][0], "matched_by": "website"}

	if lead_name and lead_name.strip():
		if frappe.db.exists("Marketing Prospect", {"prospect_name": lead_name.strip()}):
			return {
				"exists": True,
				"doctype": "Marketing Prospect",
				"name": frappe.db.get_value("Marketing Prospect", {"prospect_name": lead_name.strip()}, "name"),
				"matched_by": "prospect_name",
			}
		existing = frappe.db.get_value("Lead", {"lead_name": lead_name.strip()}, "name")
		if existing:
			return {"exists": True, "doctype": "Lead", "name": existing, "matched_by": "lead_name"}

	return {"exists": False}


@frappe.whitelist()
def save_enriched_prospect(
	lead_name: str,
	company_name: str = "",
	mobile_no: str = "",
	email_id: str = "",
	website: str = "",
	city: str = "",
	industry: str = "",
	source_platform: str = "Google Places API",
	recommended_service: str = "Both",
	google_maps_url: str = "",
	google_rating: float = 0.0,
	google_reviews_count: int = 0,
	instagram_url: str = "",
	tiktok_url: str = "",
	snapchat_url: str = "",
	x_url: str = "",
	linkedin_url: str = "",
	facebook_url: str = "",
	enrichment_summary: str = "",
	outreach_draft: str = "",
) -> dict:
	"""Save a deduplicated, enriched B2B prospect into Marketing Prospect with separate structured fields."""
	lead_name = _require_str(lead_name, _("Prospect Name"))
	dup = check_lead_exists(lead_name=lead_name, mobile_no=mobile_no, email_id=email_id, website=website)
	if dup.get("exists"):
		return {"status": "skipped_duplicate", **dup}

	if recommended_service not in ("ERPNext", "Website Design", "Both", "Other"):
		recommended_service = "Both"

	prospect = frappe.get_doc(
		{
			"doctype": "Marketing Prospect",
			"prospect_name": lead_name,
			"company_name": company_name or lead_name,
			"city": city,
			"industry": industry,
			"source_platform": source_platform,
			"status": "Enriched" if enrichment_summary else "New",
			"recommended_service": recommended_service,
			"mobile_no": mobile_no,
			"email_id": email_id,
			"has_website": 1 if (website or "").strip() else 0,
			"website": website,
			"google_maps_url": google_maps_url,
			"google_rating": frappe.utils.flt(google_rating),
			"google_reviews_count": cint(google_reviews_count),
			"instagram_url": instagram_url,
			"tiktok_url": tiktok_url,
			"snapchat_url": snapchat_url,
			"x_url": x_url,
			"linkedin_url": linkedin_url,
			"facebook_url": facebook_url,
			"enrichment_summary": enrichment_summary,
			"outreach_draft": outreach_draft,
		}
	)
	prospect.insert()
	return {"status": "created", "prospect": prospect.name}


@frappe.whitelist()
def convert_prospect_to_lead(prospect_name: str) -> dict:
	"""Promote a reviewed Marketing Prospect into a standard ERPNext Lead."""
	prospect_name = _require_str(prospect_name, _("Prospect Name"))
	p = frappe.get_doc("Marketing Prospect", prospect_name)
	if p.converted_lead:
		return {"lead": p.converted_lead}

	valid_source = p.source_platform if (p.source_platform and frappe.db.exists("Lead Source", p.source_platform)) else None
	lead = frappe.get_doc(
		{
			"doctype": "Lead",
			"lead_name": p.prospect_name,
			"company_name": p.company_name,
			"mobile_no": p.mobile_no,
			"email_id": p.email_id,
			"website": p.website,
			"city": p.city,
			"source": valid_source,
			"notes": [{"note": p.enrichment_summary or ""}] if p.enrichment_summary else [],
		}
	)
	lead.insert()
	p.converted_lead = lead.name
	p.status = "Converted to Lead"
	p.save()
	return {"lead": lead.name}
