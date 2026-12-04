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
    timeout 60s python - <<'PY' || printf '%s\n' 'FURNIBOX52_ACCEPT runtime_failed'
from io import BytesIO
from unittest.mock import patch

from openpyxl import Workbook
from odoo_tools import OdooClient
from webapp.app import _bootstrap_config, app
from webapp.template_odoo import HOST
from webapp.template_validation import SCHEMA

try:
    config = _bootstrap_config("production")
    assert config.url == "https://" + HOST
    client = OdooClient(config)
    product = client.search_read("product.product", [("default_code", "!=", False)],
                                 ["default_code"], limit=1)[0]["default_code"]
    category = client.search_read("product.category", [], ["complete_name"], limit=1)[0]["complete_name"]
    groups = client.search_read("purchase.grouping", [], ["name"], limit=1)
    centers = client.search_read("mrp.workcenter", [], ["name"], limit=1)
    group = groups[0]["name"] if groups else "F52 missing purchase group"
    center = centers[0]["name"] if centers else "F52 missing workcenter"
    print("FURNIBOX52_CONTROL", "purchase_group=" + str(bool(groups)),
          "workcenter=" + str(bool(centers)), flush=True)
    route_names = {r["name"] for r in client.search_read("stock.route", [], ["name"])}
    book = Workbook()
    book.remove(book.active)
    for name, headers in SCHEMA.items():
        book.create_sheet(name).append(headers)
    def sku(i):
        return f"F52-PRIVATE-ACCEPTANCE-{i:02}"
    for i in range(24):
        code = product if i == 2 else sku(3) if i == 4 else sku(i)
        route = "Manufacture" if i == 0 and "Manufacture" in route_names else None
        book["1. Produktai"].append((code, "Acceptance", category, route, group))
    for i in range(10):
        kind = {2: "KIT", 3: "Subranga"}.get(i, "Gamyba")
        component = "F52-PRIVATE-MISSING" if i == 1 else sku(1)
        book["BOM"].append((sku(0 if i < 2 else i + 4), kind, None, component, 0 if i == 4 else 1))
    for i in range(6):
        book["Operacijos"].append((sku(0), i * 10, "Acceptance", center, -1 if i == 5 else 10))
    file = BytesIO()
    book.save(file)
    file.seek(0)
    captured = {}
    from webapp import app as web
    original = web.render_template
    def capture(template, **context):
        if template == "template_validation.html":
            captured.update(context.get("result") or {})
        return original(template, **context)
    with patch.object(web, "render_template", side_effect=capture), app.test_client() as browser:
        with browser.session_transaction() as session:
            session["authenticated"] = True
        response = browser.post("/template-validation", data={"file": (file, "acceptance.xlsx")})
    issues = captured.get("issues", [])
    products = captured.get("products", [])
    checks = {
        "http": response.status_code == 200,
        "completed": captured.get("completed") is True,
        "new_ready": captured.get("new_count", 0) > 0,
        "existing_link": any(state == "Esamas" and links for _, _, state, links in products),
        "two_duplicates": sum(state == "Dublikatas faile" for _, _, state, _ in products) == 2,
        "good_component": not any(i["sheet"] == "BOM" and i["row"] == 2 for i in issues),
        "missing_component": any("F52-PRIVATE-MISSING" in i["message"] for i in issues),
        "zero_quantity": any(i["sheet"] == "BOM" and i["field"] == "Kiekis" for i in issues),
        "subcontractor_required": any(i["field"] == "Subrangovas" for i in issues),
        "negative_duration": any(i["field"] == "Trukmė (min.)" for i in issues),
    }
    print("FURNIBOX52_ACCEPT", checks,
          "new_count", captured.get("new_count"), "issue_rows", captured.get("issue_count"), flush=True)
except Exception as error:
    print("FURNIBOX52_ACCEPT error_type=" + type(error).__name__, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
