#!/bin/sh
set -eu

state_dir="${FURNIBOX_WEB_STATE_DIR:-/app/web_state}"
mkdir -p "$state_dir/output" "$state_dir/shared_data" "$state_dir/runs" "$state_dir/uploads"

if [ -e /app/output ] && [ ! -L /app/output ]; then
    cp -a /app/output/. "$state_dir/output/" 2>/dev/null || true
    rm -rf /app/output
fi
ln -sfn "$state_dir/output" /app/output

if [ -n "${F49_COMPONENT_CODES:-}" ]; then
timeout 45s python - <<'PY' || true
import json
import os
from odoo_tools import OdooClient
from webapp.app import _bootstrap_config

try:
    cfg = _bootstrap_config("production")
    assert cfg.url == "https://odoo.furnibox.lt"
    client = OdooClient(cfg)
    codes = json.loads(os.environ["F49_COMPONENT_CODES"])
    rs = client.execute("product.product","search_read",[[("default_code","in",codes)]],
         {"fields":["default_code","name","active","detailed_type","categ_id","uom_id","uom_po_id","sale_ok","purchase_ok"],
          "context":{"active_test":False,"lang":"en_US"}})
    cats = {r["id"]:r["complete_name"] for r in client.read("product.category",
            sorted({r["categ_id"][0] for r in rs}), ["complete_name"])} if rs else {}
    for r in rs:
        r["category_path"] = cats.get(r["categ_id"][0])
        print("F49_COMPONENT_SOURCE " + json.dumps(r, ensure_ascii=True), flush=True)
    print("F49_COMPONENT_SOURCE_DONE " + str(len(rs)), flush=True)
except Exception as error:
    print("F49_COMPONENT_SOURCE_ERROR " + type(error).__name__, flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
