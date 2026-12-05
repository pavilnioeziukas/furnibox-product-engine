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
from webapp.app import _bootstrap_config
from webapp.template_stage_import import require_stage
from odoo_tools.bootstraps.sale_delivered_manual import BootstrapClient

try:
    config = _bootstrap_config("production")
    require_stage(config)
    client = BootstrapClient(config)
    for model in ("purchase.grouping", "product.template", "mrp.bom"):
        try:
            allowed = client.execute(model, "check_access_rights", ["create"], {"raise_exception": False})
            print("F49_RIGHTS", model, allowed, flush=True)
        except Exception as error:
            print("F49_RIGHTS", model, type(error).__name__, getattr(error, "faultCode", ""), flush=True)
    records = client.execute("purchase.grouping", "search_read", [[]],
                             {"fields": ["name"], "context": {"active_test": False}, "limit": 1})
    fields = client.execute("purchase.grouping", "fields_get", [], {"attributes": ["required", "readonly"]})
    print("F49_FIELDS", "visible_groups=" + str(len(records)),
          "required=" + ",".join(key for key, meta in fields.items() if meta.get("required") and not meta.get("readonly")),
          flush=True)
except Exception as error:
    print("F49_FIELDS", type(error).__name__, getattr(error, "faultCode", ""), flush=True)
PY
fi

exec gunicorn \
    --workers 1 \
    --threads 8 \
    --timeout 1800 \
    --bind "0.0.0.0:${PORT:-8080}" \
    webapp.app:app
