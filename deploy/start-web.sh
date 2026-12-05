#!/bin/sh
set -eu

state_dir="${FURNIBOX_WEB_STATE_DIR:-/app/web_state}"
mkdir -p "$state_dir/output" "$state_dir/shared_data" "$state_dir/runs" "$state_dir/uploads"

if [ -e /app/output ] && [ ! -L /app/output ]; then
    cp -a /app/output/. "$state_dir/output/" 2>/dev/null || true
    rm -rf /app/output
fi
ln -sfn "$state_dir/output" /app/output

if [ "${FURNIBOX_STAGE_IMPORT:-}" = "1" ]; then
timeout 120s python - <<'PY' || true
from io import BytesIO
from openpyxl import Workbook
from odoo_tools import OdooClient
from odoo_tools.bootstraps.sale_delivered_manual import BootstrapClient
from webapp.app import _bootstrap_config, app
from webapp.template_stage_import import require_stage
from webapp.template_validation import SCHEMA

step = "configuration"
try:
    config = _bootstrap_config("production")
    require_stage(config)
    client = OdooClient(config)
    step = "module lookup"
    modules = client.search_read("ir.module.module", [("name", "=", "mrp_subcontracting")], ["state"])
    print("F49_SUB modules", [m["state"] for m in modules], flush=True)
    if len(modules) != 1:
        raise SystemExit(0)
    if modules[0]["state"] == "uninstalled":
        step = "module install"
        BootstrapClient(config).execute("ir.module.module", "button_immediate_install", [[modules[0]["id"]]])
    step = "verify module"
    client = OdooClient(config)
    state = client.read("ir.module.module", [modules[0]["id"]], ["state"])[0]["state"]
    fields = client.execute("mrp.bom", "fields_get", [["type", "subcontractor_ids"]], {"attributes": ["selection"]})
    print("F49_SUB module", state, "subcontractor_field", "subcontractor_ids" in fields, flush=True)
    if state != "installed" or "subcontractor_ids" not in fields:
        raise SystemExit(0)
    step = "fixtures"
    sub, buy = "F49-STAGE-SUB-01", "F49-STAGE-BUY-01"
    products = {p["default_code"]: p for p in client.search_read("product.product",
        [("default_code", "in", [sub, buy])], ["default_code", "product_tmpl_id"])}
    sellers = client.search_read("product.supplierinfo",
        [("product_tmpl_id", "=", products[buy]["product_tmpl_id"][0])], ["partner_id"], limit=1)
    partner_id = sellers[0]["partner_id"][0]
    partner = client.read("res.partner", [partner_id], ["name"])[0]["name"]
    domain = [("product_id", "=", products[sub]["id"])]
    if not client.search("mrp.bom", domain):
        step = "preview"
        workbook = Workbook()
        workbook.remove(workbook.active)
        for name, headers in SCHEMA.items():
            workbook.create_sheet(name).append(headers)
        workbook["BOM"].append((sub, "Subranga", 1, buy, 3, partner))
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)
        with app.test_client() as browser:
            with browser.session_transaction() as session:
                session["authenticated"] = True
            response = browser.post("/stage-template-import", data={"file": (stream, "sub.xlsx")})
            with browser.session_transaction() as session:
                token = session.get("stage_template_token")
            if not token:
                print("F49_SUB preview_failed", response.status_code, flush=True)
                raise SystemExit(0)
            step = "confirm"
            response = browser.post("/stage-template-import", data={"confirm": token})
            print("F49_SUB confirm", response.status_code,
                  "Importas į Stage baigtas." in response.get_data(as_text=True), flush=True)
    step = "readback"
    boms = client.search_read("mrp.bom", domain, ["type", "subcontractor_ids", "bom_line_ids"])
    for bom in boms:
        lines = client.read("mrp.bom.line", bom["bom_line_ids"], ["product_id", "product_qty"])
        if bom["type"] == "subcontract" and partner_id in bom["subcontractor_ids"] and any(
                l["product_id"][0] == products[buy]["id"] and l["product_qty"] == 3 for l in lines):
            print("F49_SUB verified_bom", bom["id"], "records", len(boms), flush=True)
            break
    else:
        print("F49_SUB verification_failed", "records", len(boms), flush=True)
except Exception as error:
    message = str(error)
    print("F49_SUB failure", step, type(error).__name__,
          {part: part in message for part in ("AccessError", "Access Denied", "not allowed", "Invalid field", "UserError")},
          flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
