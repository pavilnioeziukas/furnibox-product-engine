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
    timeout 90s python - <<'PY' || printf '%s\n' 'FURNIBOX49_STAGE runtime_failed'
from io import BytesIO

from openpyxl import Workbook
from odoo_tools import OdooClient
from odoo_tools.bootstraps.sale_delivered_manual import BootstrapClient
from webapp.app import _bootstrap_config, app
from webapp.template_stage_import import require_stage
from webapp.template_validation import SCHEMA

try:
    config = _bootstrap_config("production")
    require_stage(config)
    client = OdooClient(config)
    parent = "F49-STAGE-ACCEPT-01"
    component = "F49-STAGE-ACCEPT-02"
    domain = [("default_code", "in", [parent, component])]
    matches = client.execute("product.product", "search_read", [domain],
                             {"fields": ["default_code"], "context": {"active_test": False}})
    groups = client.search_read("purchase.grouping", [], ["name"], limit=1)
    centers = client.search_read("mrp.workcenter", [], ["name"], limit=1)
    categories = client.search_read("product.category", [], ["complete_name"], limit=1)
    if not groups and not matches and centers and categories:
        try:
            group_id = BootstrapClient(config).execute("purchase.grouping", "create", [{"name": "F49 Stage acceptance"}])
        except Exception as fault:
            message = getattr(fault, "faultString", "")
            print("FURNIBOX49_STAGE group_create_fault",
                  {kind: kind in message for kind in ("AccessError", "ValidationError", "UserError",
                                                      "not allowed", "required", "NotNullViolation", "Invalid field")},
                  flush=True)
            raise SystemExit(0)
        groups = client.read("purchase.grouping", [group_id], ["name"])
    if matches or not (groups and centers and categories):
        print("FURNIBOX49_STAGE", "existing=" + str(len(matches)),
              "groups=" + str(bool(groups)), "centers=" + str(bool(centers)),
              "categories=" + str(bool(categories)), flush=True)
        raise SystemExit(0)

    book = Workbook()
    book.remove(book.active)
    for name, headers in SCHEMA.items():
        book.create_sheet(name).append(headers)
    for code in (parent, component):
        book["1. Produktai"].append((code, code, categories[0]["complete_name"], None, groups[0]["name"]))
    book["BOM"].append((parent, "Gamyba", 1, component, 2))
    book["Operacijos"].append((parent, 10, "Stage acceptance", centers[0]["name"], 5))
    stream = BytesIO()
    book.save(stream)
    stream.seek(0)
    with app.test_client() as browser:
        with browser.session_transaction() as session:
            session["authenticated"] = True
        preview = browser.post("/stage-template-import", data={"file": (stream, "stage.xlsx")})
        with browser.session_transaction() as session:
            token = session.get("stage_template_token")
        if not token:
            print("FURNIBOX49_STAGE preview_failed", preview.status_code, flush=True)
            raise SystemExit(0)
        assert not client.search("product.product", domain)
        response = browser.post("/stage-template-import", data={"confirm": token})
        retry = browser.post("/stage-template-import", data={"confirm": token})
    names = {p["default_code"]: p["id"] for p in client.search_read("product.product", domain, ["default_code"])}
    found = client.search_read("mrp.bom", [("product_id", "=", names.get(parent, 0))],
                               ["operation_ids", "bom_line_ids"])
    print("FURNIBOX49_STAGE", "status=" + str(response.status_code), "replay=" + str(retry.status_code),
          "products=" + str(len(names)), "boms=" + str(len(found)),
          "operations=" + str(sum(len(b["operation_ids"]) for b in found)),
          "components=" + str(sum(len(b["bom_line_ids"]) for b in found)), flush=True)
except Exception as error:
    print("FURNIBOX49_STAGE error=" + type(error).__name__, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
