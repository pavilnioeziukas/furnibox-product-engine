"""Read-only Odoo evidence for Reform reconciliation; never creates products or ECOs."""
import gzip
import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

READS = {
    "products": ("product.product", [], ["id", "default_code", "name", "active", "product_tmpl_id",
        "categ_id", "uom_id", "uom_po_id", "purchase_ok", "sale_ok", "route_ids", "company_id", "write_date"],
        ["type", "is_storable", "tracking", "purchase_method", "invoice_policy"]),
    "boms": ("mrp.bom", [], ["id", "code", "active", "product_tmpl_id", "product_id", "sequence",
        "product_qty", "product_uom_id", "type", "company_id", "operation_ids", "write_date"],
        ["version", "picking_type_id", "produce_delay", "days_to_prepare_mo"]),
    "bom_lines": ("mrp.bom.line", [], ["id", "bom_id", "product_id", "product_qty",
        "product_uom_id", "sequence", "write_date"],
        ["company_id", "operation_id", "bom_product_template_attribute_value_ids"]),
    "operations": ("mrp.routing.workcenter", [], ["id", "bom_id", "name", "sequence", "workcenter_id", "write_date"],
        ["time_cycle_manual", "time_mode", "active"]),
    "ecos": ("mrp.eco", [], ["id", "name", "bom_id", "new_bom_id", "product_tmpl_id", "stage_id", "type_id", "state", "write_date"],
        ["active", "type", "effectivity", "effectivity_date", "user_id"]),
    "eco_types": ("mrp.eco.type", [], ["id", "name"], []),
    "eco_stages": ("mrp.eco.stage", [], ["id", "name", "sequence"], ["allow_apply_change", "final_stage"]),
    "routes": ("stock.route", [], ["id", "name", "active"], ["company_id"]),
    "uoms": ("uom.uom", [], ["id", "name", "active", "category_id", "factor", "rounding"], []),
}


def capture(client):
    started = datetime.now(timezone.utc).isoformat()
    result = {"schema_version": 1, "host": "odoo.furnibox.lt", "started_at": started,
              "read_only": True, "purpose": "Reform reconciliation evidence; not approval or a transaction-consistent database backup",
              "missing_optional_fields": {}}
    def read(key, model, domain, required, optional=()):
        schema = client.execute(model, "fields_get", [], {"attributes": ["type"]})
        missing = sorted(set(required) - set(schema))
        if missing:
            raise ValueError(f"{model}: required fields missing: {', '.join(missing)}")
        result["missing_optional_fields"][key] = sorted(set(optional) - set(schema))
        fields = required + [f for f in optional if f in schema]
        rows = client.search_read_all(model, domain, fields, context={"active_test": False}, batch_size=5000)
        print(f"{key}: {len(rows)}", flush=True)
        return rows
    partners = read("supplier", "res.partner", [["name", "=", "Reform Supply & Logistics, UAB"]], ["id", "name", "active"])
    if len(partners) != 1:
        raise ValueError("Reform supplier is not unique")
    result["supplier"] = partners[0]
    for key, (model, domain, required, optional) in READS.items():
        result[key] = read(key, model, domain, required, optional)
    result["supplierinfo"] = read("supplierinfo", "product.supplierinfo",
        [["partner_id", "=", partners[0]["id"]]],
        ["id", "partner_id", "product_tmpl_id", "product_id", "product_code", "write_date"],
        ["min_qty", "product_uom_id"])
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    result["counts"] = {key: len(value) for key, value in result.items() if isinstance(value, list)}
    return result


def main():
    from config import load_settings
    from odoo_client import OdooClient
    settings = load_settings()
    if urlsplit(settings.url).hostname != "odoo.furnibox.lt":
        raise ValueError("Furnibox production connection required")
    evidence = capture(OdooClient(settings))
    payload = json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    directory = settings.output_dir
    directory.mkdir(parents=True, exist_ok=True)
    name = "Reform_Production_Evidence_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    target = directory / (name + ".json.gz")
    with gzip.open(target, "wb") as stream:
        stream.write(payload)
    manifest = {"sha256_uncompressed": digest, "file": target.name, "counts": evidence["counts"],
                "started_at": evidence["started_at"], "finished_at": evidence["finished_at"],
                "read_only": True, "host": evidence["host"]}
    (directory / (name + "_manifest.json")).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest), flush=True)


if __name__ == "__main__":
    main()
