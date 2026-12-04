#!/bin/sh
set -eu

state_dir="${FURNIBOX_WEB_STATE_DIR:-/app/web_state}"
mkdir -p "$state_dir/output" "$state_dir/shared_data" "$state_dir/runs" "$state_dir/uploads"

if [ -e /app/output ] && [ ! -L /app/output ]; then
    cp -a /app/output/. "$state_dir/output/" 2>/dev/null || true
    rm -rf /app/output
fi
ln -sfn "$state_dir/output" /app/output

if [ "${FURNIBOX_VALIDATION_PREVIEW:-}" = "1" ]; then
    timeout 45s python - <<'PY' || printf '%s\n' 'FURNIBOX52_SMOKE runtime_failed'
from io import BytesIO

from openpyxl import Workbook
from odoo_tools import OdooClient
from webapp.app import _bootstrap_config, app
from webapp.template_odoo import HOST
from webapp.template_validation import SCHEMA

try:
    config = _bootstrap_config("production")
    if config.url != "https://" + HOST:
        print("FURNIBOX52_SMOKE incorrect_odoo_host", flush=True)
        raise SystemExit(0)
    client = OdooClient(config)
    for model in ("product.template", "product.product"):
        fields = client.execute(model, "fields_get", [], {"attributes": ["string", "type", "relation"], "context": {"lang": "en_US"}})
        candidates = [(key, meta.get("string"), meta.get("type"), meta.get("relation"))
                      for key, meta in fields.items()
                      if "group" in str(key).lower() or "group" in str(meta.get("string")).lower()]
        print("FURNIBOX52_FIELDS", model, candidates, flush=True)
    product = client.search_read("product.product", [("default_code", "!=", False)],
                                 ["default_code"], limit=1)
    if not product:
        print("FURNIBOX52_SMOKE odoo_catalog_empty", flush=True)
        raise SystemExit(0)
    category = client.search_read("product.category", [], ["complete_name"], limit=1)[0]["complete_name"]
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, headers in SCHEMA.items():
        workbook.create_sheet(name).append(headers)
    new_code = "TEST52-PRIVATE-RUNTIME-SMOKE"
    component = "TEST52-PRIVATE-SMOKE-COMPONENT"
    group = "TEST52 smoke group"
    products = workbook["1. Produktai"]
    for sku in (product[0]["default_code"], new_code, component):
        products.append((sku, "Test", category, None, group))
    workbook["BOM"].append((new_code, "Gamyba", None, component, 1))
    workbook["BOM"].append((new_code, "Gamyba", None, "TEST52-PRIVATE-SMOKE-MISSING", 1))
    payload = BytesIO()
    workbook.save(payload)
    payload.seek(0)
    with app.test_client() as browser:
        with browser.session_transaction() as session:
            session["authenticated"] = True
        response = browser.post("/template-validation", data={"file": (payload, "smoke.xlsx")})
    html = response.get_data(as_text=True)
    print("FURNIBOX52_SMOKE", "http=" + str(response.status_code),
          "production_read=ok",
          "existing=" + str("#id=" in html and "Esamas" in html),
          "new=" + str("Naujas" in html),
          "missing=" + str("TEST52-PRIVATE-SMOKE-MISSING" in html),
          "purchase_group_lookup=" + str("Nepavyko patikrinti Purchase Group" not in html),
          "completed=" + str("Patikra baigta." in html), flush=True)
except Exception as error:
    print("FURNIBOX52_SMOKE error_type=" + type(error).__name__, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
