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
timeout 90s python - <<'PY' || true
from io import BytesIO
from openpyxl import Workbook
from odoo_tools import OdooClient
from webapp.app import _bootstrap_config, app
from webapp.template_stage_import import require_stage
from webapp.template_validation import SCHEMA

try:
    config = _bootstrap_config("production")
    require_stage(config)
    client = OdooClient(config)
    kit, sub, buy = "F49-STAGE-KIT-01", "F49-STAGE-SUB-01", "F49-STAGE-BUY-01"
    products = {p["default_code"]: p for p in client.search_read("product.product",
        [("default_code", "in", [kit, sub, buy])], ["default_code", "product_tmpl_id", "route_ids"])}
    sellers = client.search_read("product.supplierinfo", [
        ("product_tmpl_id", "=", products[buy]["product_tmpl_id"][0]),
        ("price", "=", 12.5), ("delay", "=", 5)], ["partner_id"])
    seller = client.read("res.partner", [sellers[0]["partner_id"][0]], ["name"])[0]["name"]
    routes = client.search("stock.route", [("name", "=", "Buy")])
    def workbook(row):
        book = Workbook()
        book.remove(book.active)
        for name, headers in SCHEMA.items():
            book.create_sheet(name).append(headers)
        book["BOM"].append(row)
        stream = BytesIO()
        book.save(stream)
        stream.seek(0)
        return stream
    with app.test_client() as browser:
        with browser.session_transaction() as session:
            session["authenticated"] = True
        blocked = browser.post("/stage-template-import", data={
            "file": (workbook((sub, "Subranga", 1, buy, 3, seller)), "sub.xlsx")})
        blocked_ok = "Stage aplinkoje subrangos BOM nepalaikomas." in blocked.get_data(as_text=True)
        existing = client.search("mrp.bom", [("product_id", "=", products[kit]["id"])])
        confirmed = False
        rejected = False
        if not existing:
            browser.post("/stage-template-import", data={
                "file": (workbook((kit, "KIT", 1, buy, 2)), "kit.xlsx")})
            with browser.session_transaction() as session:
                token = session.get("stage_template_token")
            if token:
                result = browser.post("/stage-template-import", data={"confirm": token})
                confirmed = "Importas į Stage baigtas." in result.get_data(as_text=True)
                rejected = browser.post("/stage-template-import", data={"confirm": token}).status_code == 400
    boms = client.search_read("mrp.bom", [("product_id", "in", [products[kit]["id"], products[sub]["id"]])],
                              ["type", "bom_line_ids"])
    kits = [b for b in boms if b["type"] == "phantom"]
    lines = client.read("mrp.bom.line", [line for b in kits for line in b["bom_line_ids"]], ["product_id", "product_qty"]) if kits else []
    print("F49_FINAL", "products=" + str(len(products)), "confirmed=" + str(confirmed),
          "replay_rejected=" + str(rejected), "kits=" + str(len(kits)),
          "kit_component=" + str(any(l["product_id"][0] == products[buy]["id"] and l["product_qty"] == 2 for l in lines)),
          "sub_blocked=" + str(blocked_ok), "sub_bom_exists=" + str(any(b["type"] == "subcontract" for b in boms)),
          "buy_route=" + str(bool(set(routes).intersection(products[buy]["route_ids"]))),
          "supplier_terms=" + str(bool(sellers)), flush=True)
except Exception as error:
    print("F49_FINAL error=" + type(error).__name__, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
