import json
import frappe
from frappe import _
from frappe.utils import cint, flt, get_url, now_datetime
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


@frappe.whitelist()
def get_marketing_dashboard_stats(brand_profile: str = "") -> dict:
	"""Return aggregated KPIs and breakdown statistics for the AI Marketing workspace."""
	brand_filter = (brand_profile or "").strip()
	if brand_filter and not frappe.db.exists("Brand Market Profile", brand_filter):
		brand_filter = ""

	bf = {"brand_profile": brand_filter} if brand_filter else {}

	active_brands = frappe.db.count("Brand Market Profile", {"is_active": 1})
	total_brands = frappe.db.count("Brand Market Profile")

	where_brand = "WHERE brand_profile = %s" if brand_filter else ""
	params = (brand_filter,) if brand_filter else ()

	content_status_rows = frappe.db.sql(
		f"""
		SELECT COALESCE(status, 'Draft') AS status, COUNT(*) AS cnt
		FROM `tabMarketing Content`
		{where_brand}
		GROUP BY status
		""",
		params,
		as_dict=True,
	)
	content_by_status = {r["status"]: cint(r["cnt"]) for r in content_status_rows}
	total_content = sum(content_by_status.values())
	pending_approval_content = content_by_status.get("Pending Human Approval", 0)
	approved_content = content_by_status.get("Approved", 0)
	published_content = content_by_status.get("Published", 0)

	published_30d_where = (
		"WHERE status = 'Published' AND modified >= DATE_SUB(NOW(), INTERVAL 30 DAY)"
		+ (" AND brand_profile = %s" if brand_filter else "")
	)
	published_30d = cint(
		frappe.db.sql(
			f"SELECT COUNT(*) FROM `tabMarketing Content` {published_30d_where}",
			params,
		)[0][0]
	)

	content_channel_rows = frappe.db.sql(
		f"""
		SELECT COALESCE(NULLIF(channel, ''), 'Unspecified') AS channel, COUNT(*) AS cnt
		FROM `tabMarketing Content`
		{where_brand}
		GROUP BY channel
		ORDER BY cnt DESC
		""",
		params,
		as_dict=True,
	)
	content_by_channel = {r["channel"]: cint(r["cnt"]) for r in content_channel_rows}

	new_opportunities = frappe.db.count("Marketing Opportunity", {**bf, "status": "New"})
	high_urgency_opportunities = frappe.db.count(
		"Marketing Opportunity", {**bf, "status": "New", "urgency": "High"}
	)

	competitor_comparisons = frappe.db.count("Competitor Comparison", bf)

	log_24h_where = (
		"WHERE creation >= DATE_SUB(NOW(), INTERVAL 24 HOUR)"
		+ (" AND brand_profile = %s" if brand_filter else "")
	)
	log_24h_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS runs, COALESCE(SUM(items_processed), 0) AS items
		FROM `tabMarketing Agent Log`
		{log_24h_where}
		""",
		params,
		as_dict=True,
	)[0]
	agent_runs_24h = cint(log_24h_row.get("runs"))
	agent_items_processed_24h = cint(log_24h_row.get("items"))

	log_7d_where = (
		"WHERE creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)"
		+ (" AND brand_profile = %s" if brand_filter else "")
	)
	log_7d_rows = frappe.db.sql(
		f"""
		SELECT status, COUNT(*) AS cnt
		FROM `tabMarketing Agent Log`
		{log_7d_where}
		GROUP BY status
		""",
		params,
		as_dict=True,
	)
	total_7d = sum(cint(r["cnt"]) for r in log_7d_rows)
	success_7d = sum(cint(r["cnt"]) for r in log_7d_rows if r.get("status") == "Success")
	agent_success_rate_7d = round((success_7d / total_7d) * 100, 1) if total_7d else 0.0

	recent_logs = frappe.db.sql(
		f"""
		SELECT name, agent_name, brand_profile, status, items_processed, creation
		FROM `tabMarketing Agent Log`
		{where_brand}
		ORDER BY creation DESC
		LIMIT 5
		""",
		params,
		as_dict=True,
	)

	rev_where = (
		"WHERE docstatus = 1" + (" AND brand_profile = %s" if brand_filter else "")
	)
	rev_row = frappe.db.sql(
		f"""
		SELECT COALESCE(SUM(attributed_sales), 0) AS attributed_sales,
		       COALESCE(SUM(commission_amount), 0) AS commission_amount
		FROM `tabMarketing Revenue Share`
		{rev_where}
		""",
		params,
		as_dict=True,
	)[0]

	leads_30d = 0
	try:
		if frappe.db.exists("DocType", "Lead"):
			leads_30d = cint(
				frappe.db.sql(
					"SELECT COUNT(*) FROM `tabLead` WHERE creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)"
				)[0][0]
			)
	except Exception:
		leads_30d = 0

	return {
		"agents_enabled": _is_agents_enabled(brand_filter),
		"active_brands": cint(active_brands),
		"total_brands": cint(total_brands),
		"total_content": cint(total_content),
		"pending_approval_content": cint(pending_approval_content),
		"approved_content": cint(approved_content),
		"published_content": cint(published_content),
		"published_30d": cint(published_30d),
		"new_opportunities": cint(new_opportunities),
		"high_urgency_opportunities": cint(high_urgency_opportunities),
		"competitor_comparisons": cint(competitor_comparisons),
		"agent_runs_24h": agent_runs_24h,
		"agent_items_processed_24h": agent_items_processed_24h,
		"agent_success_rate_7d": agent_success_rate_7d,
		"attributed_sales_total": flt(rev_row.get("attributed_sales")),
		"commission_total": flt(rev_row.get("commission_amount")),
		"leads_30d": leads_30d,
		"content_by_status": content_by_status,
		"content_by_channel": content_by_channel,
		"recent_logs": recent_logs,
	}
