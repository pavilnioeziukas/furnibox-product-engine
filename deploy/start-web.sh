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
    codes = ["F49-STAGE-KIT-01", "F49-STAGE-SUB-01", "F49-STAGE-BUY-01"]
    fixture_exists = bool(client.execute("product.product", "search", [[("default_code", "in", codes)]], {"context": {"active_test": False}}))
    step = "controls"
    group = client.search_read("purchase.grouping", [("code", "=", "F49STAGE")], ["name"], limit=1)[0]
    category = client.search_read("product.category", [], ["complete_name"], limit=1)[0]
    partner = next(row for row in client.search_read("res.partner", [("supplier_rank", ">", 0)], ["name"], limit=25)
                   if len(client.search("res.partner", [("name", "=", row["name"])], limit=2)) == 1)
    book = Workbook()
    book.remove(book.active)
    for name, headers in SCHEMA.items():
        book.create_sheet(name).append(headers)
    for code in codes:
        buy = code == codes[2]
        book["1. Produktai"].append((code, code, category["complete_name"], "Buy" if buy else None,
                                   group["name"], partner["name"] if buy else None, 12.5 if buy else None, 5 if buy else None))
    book["BOM"].append((codes[0], "KIT", 1, codes[2], 2))
    book["BOM"].append((codes[1], "Subranga", 1, codes[2], 3, partner["name"]))
    stream = BytesIO()
    book.save(stream)
    stream.seek(0)
    step = "import"
    if not fixture_exists:
      with app.test_client() as browser:
        with browser.session_transaction() as session:
            session["authenticated"] = True
        preview = browser.post("/stage-template-import", data={"file": (stream, "stage.xlsx")})
        with browser.session_transaction() as session:
            token = session.get("stage_template_token")
        if not token:
            print("F49_MORE preview_failed", preview.status_code, flush=True)
            raise SystemExit(0)
        response = browser.post("/stage-template-import", data={"confirm": token})
        replay = browser.post("/stage-template-import", data={"confirm": token})
    else:
        response = replay = None
    step = "products"
    products = client.search_read("product.product", [("default_code", "in", codes)],
                                  ["default_code", "product_tmpl_id", "route_ids"])
    by_code = {row["default_code"]: row for row in products}
    step = "boms"
    boms = client.search_read("mrp.bom", [("product_id", "in", [row["id"] for row in products])],
                              ["type", "subcontractor_ids", "bom_line_ids"])
    buy = by_code.get(codes[2])
    step = "sellers"
    sellers = client.search_read("product.supplierinfo", [
        ("product_tmpl_id", "=", buy["product_tmpl_id"][0]),
        ("partner_id", "=", partner["id"]), ("price", "=", 12.5), ("delay", "=", 5),
    ], ["id"]) if buy else []
    routes = client.search("stock.route", [("name", "=", "Buy")])
    print("F49_MORE", "http=" + str(getattr(response, "status_code", None)), "replay=" + str(getattr(replay, "status_code", None)),
          "products=" + str(len(products)),
          "kit=" + str(any(b["type"] == "phantom" and len(b["bom_line_ids"]) == 1 for b in boms)),
          "subcontract=" + str(any(b["type"] == "subcontract" and partner["id"] in b["subcontractor_ids"] and len(b["bom_line_ids"]) == 1 for b in boms)),
          "buy_route=" + str(bool(buy and set(routes).intersection(buy["route_ids"]))),
          "supplier=" + str(bool(sellers)), flush=True)
except Exception as error:
    msg = str(error)
    print("F49_MORE", "step=" + locals().get("step", "initial"), "error=" + type(error).__name__,
          {part: part in msg for part in ("supplier_rank", "partner_id", "subcontractor_ids", "AccessError", "Invalid field", "res.partner", "product.supplierinfo", "purchase.grouping")}, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
