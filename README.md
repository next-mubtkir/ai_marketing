# AI Marketing (`ai_marketing`)

تطبيق Frappe / ERPNext v15 لإدارة قسم التسويق الذكي والربط مع منصة `n8n` (وكلاء الذكاء الاصطناعي، رصد الترندات، دراسة المنافسين، النشر متعدد القنوات بعد الموافقة اليدوية، وحساب النسبة الشهرية من المبيعات).

## التثبيت على Frappe / Docker (`erpnext-image`)

أضف التطبيق إلى `apps.json` في مستودع الصورة المخصصة أو ثبته عبر `bench`:

```json
[
  {
    "url": "https://github.com/Mubtkir/ai_marketing.git",
    "branch": "main"
  }
]
```

أو للتجربة المباشرة على موقع تجريبي:

```bash
bench get-app https://github.com/Mubtkir/ai_marketing.git
bench --site dev15.mubtkir.com install-app ai_marketing
bench --site dev15.mubtkir.com migrate
```
