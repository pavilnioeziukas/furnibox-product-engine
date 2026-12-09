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
timeout 45s python - <<'PY' || true
from odoo_tools import OdooClient
from webapp.app import _bootstrap_config
from webapp.template_stage_import import require_stage
try:
    cfg = _bootstrap_config("production")
    require_stage(cfg)
    client = OdooClient(cfg)
    seed = client.read("mrp.bom", [53917], ["create_date", "create_uid"])[0]
    boms = client.search_read("mrp.bom", [("id", ">=", 53917), ("create_uid", "=", seed["create_uid"][0]),
        ("product_tmpl_id", ">=", 25465), ("product_tmpl_id", "<=", 25658)], ["product_id", "type", "bom_line_ids", "operation_ids"])
    sample = next(b for b in boms if b["id"] == 53917)
    lines = client.read("mrp.bom.line", sample["bom_line_ids"], ["product_qty"])
    op_ids = [oid for b in boms for oid in b["operation_ids"]]
    operations = client.read("mrp.routing.workcenter", op_ids, ["time_cycle_manual"]) if op_ids else []
    print("F49_READBACK", "boms", len(boms), "components", sum(len(b["bom_line_ids"]) for b in boms),
          "operations", len(operations), "half_minute", sum(o["time_cycle_manual"] == 0.5 for o in operations),
          "kit", sample["type"] == "phantom", "kit_quantities", [l["product_qty"] for l in lines], flush=True)
except Exception as error:
    print("F49_READBACK failure",type(error).__name__,flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
