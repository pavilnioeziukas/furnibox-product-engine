#!/bin/sh
set -eu

state_dir="${FURNIBOX_WEB_STATE_DIR:-/app/web_state}"
mkdir -p "$state_dir/output" "$state_dir/shared_data" "$state_dir/runs" "$state_dir/uploads"

if [ -e /app/output ] && [ ! -L /app/output ]; then
    cp -a /app/output/. "$state_dir/output/" 2>/dev/null || true
    rm -rf /app/output
fi
ln -sfn "$state_dir/output" /app/output

if [ -n "${F49_STAGE_COMPONENTS:-}" ]; then
timeout 60s python - <<'PY' || true
import json
import os
from collections import defaultdict
from odoo_tools import OdooClient
from odoo_tools.bootstraps.sale_delivered_manual import BootstrapClient
from webapp.app import _bootstrap_config
from webapp.template_stage_import import require_stage

step = "configuration"
try:
    cfg = _bootstrap_config("production")
    require_stage(cfg)
    sources = json.loads(os.environ["F49_STAGE_COMPONENTS"])
    codes = [row["code"] for row in sources]
    assert len(codes) == len(set(codes))
    reader = OdooClient(cfg)
    domain = [("default_code","in",codes)]
    def lookup():
        by_code = defaultdict(list)
        for row in reader.execute("product.product","search_read",[domain],
                {"fields":["default_code","active"],"context":{"active_test":False}}):
            by_code[row["default_code"]].append(row)
        return by_code
    step = "mapping"
    found = lookup()
    blocked = [code for code in codes if found[code] and
               (len(found[code]) != 1 or not found[code][0]["active"])]
    if blocked:
        print("F49_SYNC existing_conflicts", blocked, flush=True)
        raise SystemExit(0)

    def unique(model, key, value):
        rows = reader.execute(model, "search_read", [[(key,"=",value)]],
                              {"fields":[key],"limit":2,"context":{"lang":"en_US"}})
        if len(rows) != 1:
            print("F49_SYNC unresolved_mapping", model, value, len(rows), flush=True)
            raise SystemExit(0)
        return rows[0]["id"]

    values = [{
        "default_code":r["code"], "name":r["name"], "detailed_type":r["type"],
        "categ_id":unique("product.category","complete_name",r["category"]),
        "uom_id":unique("uom.uom","name",r["uom"]),
        "uom_po_id":unique("uom.uom","name",r["purchase_uom"]),
        "sale_ok":r["sale"], "purchase_ok":r["purchase"],
    } for r in sources if not found[r["code"]]]
    step = "create"
    ids = BootstrapClient(cfg).execute("product.template","create",[values]) if values else []
    step = "readback"
    result = lookup()
    good = sum(len(result[code]) == 1 and result[code][0]["active"] for code in codes)
    print("F49_SYNC verified", good, "expected", len(codes), "created", len(ids), "template_ids", ids, flush=True)
except Exception as error:
    print("F49_SYNC failure", step, type(error).__name__, getattr(error,"faultCode",""), flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
