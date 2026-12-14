"""Read-only Odoo reconciliation for confirmed Reform submissions."""
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
from decimal import Decimal
from urllib.parse import urlsplit

EXCLUDED = {"EUB-P-ACC02-MIS012": "Archived in Production; excluded by Furnibox"}
CONTEXT = {"active_test": False}
PROFILE_PATH = Path(__file__).resolve().parents[1] / "manifest" / "reform_approved_stage_profiles.json"


def approved_profiles():
    return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))


def change_signature(lines):
    return sorted((line["material"], line["status"], Decimal(line["new"] or "0"))
                  for line in lines)


def plan_submission(client, reference_rows, report):
    rules = approved_profiles()
    templates_by_code = {code: group["settings"] for group in rules["product_templates"]
                         for code in group["codes"]}
    pack_codes = set(rules["prepack"]["codes"])
    changes = defaultdict(list)
    for line in report["changes"]:
        changes[line["sku"]].append(line)
    cards = {r["sku"]: r for r in (report.get("non_bom") or {}).get("new", [])}
    previous = defaultdict(dict)
    for r in reference_rows:
        if r["sku"] in changes:
            previous[r["sku"]][r["material"]] = r["quantity"]
    desired = {code: previous.get(code, {}).copy() for code in changes}
    for code, lines in changes.items():
        for r in lines:
            if r["new"] is None:
                desired[code].pop(r["material"], None)
            else:
                desired[code][r["material"]] = r["new"]

    derived = {}
    for code in changes:
        parts = code.split("-", 2)
        if len(parts) == 3 and parts[0] == "FPACK" and parts[1] in ("EU", "US"):
            derived[code] = f"APACK-{parts[1]}-C-{parts[2]}-A"
    # Reuse only the APACK deltas that were validated with their HRD-A dependencies.
    # A different FPACK delta needs a fresh review of its downstream allocation.
    inherited = {}
    for parent, child in derived.items():
        approved = rules["apack"].get(child)
        if approved and change_signature(changes[parent]) == sorted(
            (code, action, Decimal(quantity)) for code, action, quantity in approved
        ):
            inherited[child] = parent
    codes = set(cards) | set(changes) | set(derived.values())
    codes.update(item for components in desired.values() for item in components)
    products = defaultdict(list)
    rows = client.search_read_all(
        "product.product", [("default_code", "in", sorted(codes))],
        ["id", "active", "default_code", "name", "product_tmpl_id", "categ_id",
         "route_ids", "uom_id", "uom_po_id", "purchase_ok", "sale_ok"], context=CONTEXT,
    )
    for row in rows:
        products[row["default_code"]].append(row)
    parents = set(changes) | set(derived.values())
    templates = sorted({p["product_tmpl_id"][0] for c in parents for p in products[c]})
    boms = defaultdict(list)
    for row in client.search_read_all(
        "mrp.bom", [("product_tmpl_id", "in", templates)],
        ["id", "active", "product_id", "product_tmpl_id", "company_id", "sequence", "type"],
        context=CONTEXT,
    ):
        boms[row["product_tmpl_id"][0]].append(row)
    components = defaultdict(lambda: defaultdict(list))
    for row in client.search_read_all(
        "mrp.bom.line", [("bom_id", "in", sorted(b["id"] for v in boms.values() for b in v))],
        ["id", "bom_id", "product_id", "product_qty", "operation_id"], context=CONTEXT,
    ):
        label = row["product_id"][1]
        code = label[1:].partition("]")[0] if label.startswith("[") else None
        components[row["bom_id"][0]][code].append(row)

    product_plan = []
    ready_products = set()
    for code in sorted(codes):
        matches = products[code]
        reason = EXCLUDED.get(code)
        if reason:
            status = "excluded"
        elif not matches:
            status, reason = "review", "New card: select approved Production family template and supply settings"
            if code in templates_by_code and ((cards.get(code) or {}).get("name") or rules.get("names", {}).get(code)):
                status, reason = "create", None
        elif len(matches) != 1 or not matches[0]["active"]:
            status, reason = "review", "Archived or ambiguous exact internal reference"
        else:
            status = "existing"
        entry = dict(sku=code, status=status, reason=reason, source=cards.get(code),
                     production=matches)
        if code in templates_by_code and status != "excluded":
            settings = deepcopy(templates_by_code[code])
            for vendor in settings["suppliers"]:
                if vendor.get("supplier_code") == "{sku}":
                    vendor["supplier_code"] = code
            settings["name"] = (cards.get(code) or {}).get("name") or rules.get("names", {}).get(code)
            entry["stage_settings"] = settings
            entry["profile_source"] = rules["source"]
            if code in rules["reordering"]:
                entry["reordering"] = rules["reordering"][code]
        if status in ("create", "existing"):
            ready_products.add(code)
        product_plan.append(entry)

    bom_plan = []
    all_changes = {**changes, **{child: changes[parent] for child, parent in inherited.items()}}
    for code, items in sorted(all_changes.items()):
        row = dict(sku=code, changes=items, target_components=desired.get(code))
        if code in inherited:
            row["source_fpack"] = inherited[code]
            row["profile_source"] = rules["source"]
        options = products[code]
        if code in EXCLUDED:
            row.update(status="excluded", reason=EXCLUDED[code])
        elif not options:
            complete = bool(desired.get(code)) and code not in previous and code not in inherited
            row.update(status="new_bom_review" if complete else "review",
                       reason="Confirm card template, BOM type, operations and supply" if complete
                       else "Production card missing; validate full BOM and product identity")
            target = desired.get(code, {})
            if complete and code in pack_codes:
                row["stage_bom_type"] = rules["prepack"]["type"]
                row["stage_operations"] = [rules["prepack"]["operation"]]
            elif complete and code.startswith("USB-C-") and any(k in pack_codes for k in target):
                row["stage_bom_type"] = "phantom"
                row["stage_operations"] = []
            if row.get("stage_bom_type"):
                missing = sorted(({code} | set(target)) - ready_products)
                row["missing_dependencies"] = missing
                if not missing:
                    row.update(status="create_bom", reason=None)
        elif len(options) != 1 or not options[0]["active"]:
            row.update(status="review", reason="Archived or ambiguous Production product")
        else:
            p = options[0]
            eligible = [b for b in boms[p["product_tmpl_id"][0]]
                        if b["active"] and (not b["company_id"] or b["company_id"][0] == 1)
                        and (not b["product_id"] or b["product_id"][0] == p["id"])]
            preferred = [b for b in eligible if b["sequence"] == min(x["sequence"] for x in eligible)]
            if len(preferred) != 1:
                row.update(status="review", reason="No uniquely preferred active Production BOM")
            else:
                target = preferred[0]
                current = components[target["id"]]
                delta = []
                for item in items:
                    matches = current[item["material"]]
                    qty = sum((Decimal(str(x["product_qty"])) for x in matches), Decimal(0))
                    new = Decimal(item["new"]) if item["new"] is not None else Decimal(0)
                    if qty != new:
                        delta.append(dict(item, production_quantity=str(qty),
                                          production_lines=matches))
                unsafe = None in current or any(
                    len(x["production_lines"]) > 1 or
                    any(l["operation_id"] for l in x["production_lines"]) or
                    (x["new"] is not None and
                     x["material"] not in ready_products)
                    for x in delta
                )
                row.update(production_bom=target, delta=delta,
                           status="review" if unsafe else "eco" if delta else "already_applied")
                if unsafe:
                    row["reason"] = "Resolve component identity, duplicate BOM lines or operation assignments"
        bom_plan.append(row)
        if code in derived and derived[code] not in inherited and row["status"] != "excluded":
            bom_plan.append(dict(sku=derived[code], source_fpack=code, status="review",
                                 reason="Validate APACK transformation, linked Kit and HRD-A before Stage"))
    return dict(products=product_plan, boms=bom_plan, destination="stageodoo.furnibox.lt")


def reconcile_stage(client, plan):
    """Classify Stage actions independently of Production, without writing either database."""
    by_sku = defaultdict(list)
    for p in client.search_read_all(
        "product.product", [("default_code", "in", [r["sku"] for r in plan["products"]])],
        ["id", "active", "default_code", "product_tmpl_id", "name", "categ_id",
         "route_ids", "uom_id", "uom_po_id", "purchase_ok", "sale_ok", "type"],
        context=CONTEXT,
    ):
        by_sku[p["default_code"]].append(p)
    selected = [p for row in plan["products"] if row.get("stage_settings")
                for p in by_sku[row["sku"]] if p["active"]]
    suppliers = defaultdict(list)
    for vendor in client.search_read_all(
        "product.supplierinfo", [("product_tmpl_id", "in", sorted({p["product_tmpl_id"][0] for p in selected}))],
        ["product_tmpl_id", "product_id", "partner_id", "product_code", "min_qty", "delay", "sequence"],
        context=CONTEXT,
    ):
        suppliers[vendor["product_tmpl_id"][0]].append(vendor)
    routes = {route["id"]: route["name"] for route in client.search_read_all(
        "stock.route", [("id", "in", sorted({r for p in selected for r in p["route_ids"]}))],
        ["id", "name"], context=CONTEXT)}
    orderpoints = defaultdict(list)
    for rule in client.search_read_all(
        "stock.warehouse.orderpoint", [("product_id", "in", [p["id"] for p in selected])],
        ["active", "product_id", "warehouse_id", "location_id", "product_min_qty",
         "product_max_qty", "qty_multiple", "trigger"], context=CONTEXT,
    ):
        if rule["active"]:
            orderpoints[rule["product_id"][0]].append(dict(
                warehouse=rule["warehouse_id"][1], location=rule["location_id"][1],
                minimum=rule["product_min_qty"], maximum=rule["product_max_qty"],
                multiple=rule["qty_multiple"], trigger=rule["trigger"]))
    pending = set()
    for row in plan["products"]:
        matches = by_sku[row["sku"]]
        settings = row.get("stage_settings")
        if row["status"] == "excluded":
            row["stage_status"] = "excluded"
        elif not matches:
            row["stage_status"] = "create" if settings and settings.get("name") else "review"
            if row["stage_status"] == "review":
                row["stage_reason"] = "No Stage card and no approved creation profile"
        elif len(matches) != 1 or not matches[0]["active"]:
            row.update(stage_status="review", stage_reason="Stage card archived or ambiguous")
        else:
            p = matches[0]
            row.update(stage_status="existing", stage_product_id=p["id"])
            if settings:
                actual = {"category": (p["categ_id"] or [0, ""])[1],
                          "uom": p["uom_id"][1], "purchase_uom": p["uom_po_id"][1],
                          "purchase": p["purchase_ok"], "sale": p["sale_ok"], "type": p["type"]}
                drift = {k: {"stage": v, "expected": settings[k]}
                         for k, v in actual.items() if k in settings and v != settings[k]}
                actual_routes = sorted(routes.get(r, str(r)) for r in p["route_ids"])
                if actual_routes != sorted(settings["routes"]):
                    drift["routes"] = {"stage": actual_routes, "expected": sorted(settings["routes"])}
                actual_vendors = [dict(vendor=v["partner_id"][1], supplier_code=v["product_code"] or False,
                                       min_qty=v["min_qty"], delay=v["delay"], sequence=v["sequence"])
                                  for v in suppliers[p["product_tmpl_id"][0]]
                                  if not v["product_id"] or v["product_id"][0] == p["id"]]
                if sorted(actual_vendors, key=repr) != sorted(settings["suppliers"], key=repr):
                    drift["suppliers"] = {"stage": actual_vendors, "expected": settings["suppliers"]}
                expected_rules = [row["reordering"]] if row.get("reordering") else []
                if orderpoints[p["id"]] != expected_rules:
                    drift["reordering"] = {"stage": orderpoints[p["id"]], "expected": expected_rules}
                if drift:
                    row.update(stage_status="review", stage_settings_delta=drift)
        if row["stage_status"] in ("review", "excluded"):
            pending.add(row["sku"])

    templates = {p["product_tmpl_id"][0] for row in plan["boms"] for p in by_sku[row["sku"]]}
    boms = defaultdict(list)
    for b in client.search_read_all(
        "mrp.bom", [("product_tmpl_id", "in", sorted(templates))],
        ["id", "active", "product_id", "product_tmpl_id", "company_id", "sequence", "type"],
        context=CONTEXT,
    ):
        boms[b["product_tmpl_id"][0]].append(b)
    lines = defaultdict(lambda: defaultdict(list))
    for line in client.search_read_all(
        "mrp.bom.line", [("bom_id", "in", sorted(b["id"] for v in boms.values() for b in v))],
        ["id", "bom_id", "product_id", "product_qty", "operation_id"], context=CONTEXT,
    ):
        label = line["product_id"][1]
        code = label[1:].partition("]")[0] if label.startswith("[") else None
        lines[line["bom_id"][0]][code].append(line)
    rules = approved_profiles()
    pack_codes = set(rules["prepack"]["codes"])
    operations = defaultdict(list)
    for op in client.search_read_all(
        "mrp.routing.workcenter", [("bom_id", "in", sorted(b["id"] for v in boms.values() for b in v if b["active"]))],
        ["active", "bom_id", "name", "workcenter_id", "time_mode", "time_cycle_manual", "sequence"],
        context=CONTEXT,
    ):
        if op["active"]:
            operations[op["bom_id"][0]].append(dict(
                name=op["name"], workcenter=op["workcenter_id"][1], time_mode=op["time_mode"],
                minutes=op["time_cycle_manual"], sequence=op["sequence"]))
    for row in plan["boms"]:
        code = row["sku"]
        if row["status"] in ("excluded", "review"):
            row["stage_status"] = row["status"]
            continue
        p = by_sku[code]
        target = row.get("target_components") or {}
        full = code in pack_codes or (code.startswith("USB-C-") and any(k in pack_codes for k in target))
        required = set(target) if full else {x["material"] for x in row.get("changes", []) if x["new"] is not None}
        blocked = sorted(({code} | required) & pending)
        if blocked:
            row.update(stage_status="review", stage_reason="Resolve Stage dependencies",
                       stage_blocked_dependencies=blocked)
            continue
        options = [b for x in p for b in boms[x["product_tmpl_id"][0]]
                   if b["active"] and (not b["company_id"] or b["company_id"][0] == 1)
                   and (not b["product_id"] or b["product_id"][0] == x["id"])]
        preferred = [b for b in options if b["sequence"] == min(v["sequence"] for v in options)]
        if len(preferred) != 1:
            archived = any(boms[x["product_tmpl_id"][0]] for x in p)
            if not options and not archived and full:
                row.update(stage_status="create_bom",
                           stage_bom_type="normal" if code in pack_codes else "phantom",
                           stage_operations=[rules["prepack"]["operation"]] if code in pack_codes else [])
            else:
                row.update(stage_status="review", stage_reason="No uniquely preferred active Stage BOM")
            continue
        bom = preferred[0]
        current = lines[bom["id"]]
        desired = ({k: Decimal(str(v)) for k, v in target.items()} if full else
                   {x["material"]: Decimal(str(x["new"] or 0)) for x in row["changes"]})
        if full:
            desired.update({c: Decimal(0) for c in current if c is not None and c not in desired})
        delta = []
        for c, qty in sorted(desired.items()):
            old = current[c]
            current_qty = sum((Decimal(str(x["product_qty"])) for x in old), Decimal(0))
            if current_qty != qty:
                delta.append(dict(material=c, old=str(current_qty), new=str(qty), stage_lines=old))
        kind = "normal" if code in pack_codes else "phantom"
        unsafe = (None in current or (full and bom["type"] != kind) or
                  any(len(x["stage_lines"]) > 1 or any(l["operation_id"] for l in x["stage_lines"]) for x in delta))
        row.update(stage_bom_id=bom["id"], stage_delta=delta,
                   stage_status="review" if unsafe else "eco" if delta else "already_applied")
        if unsafe:
            row["stage_reason"] = "Resolve BOM type, duplicate lines or operation assignments"
        if full:
            expected_ops = [rules["prepack"]["operation"]] if code in pack_codes else []
            current_ops = operations[bom["id"]]
            if current_ops != expected_ops:
                row["stage_operation_delta"] = {"stage": current_ops, "expected": expected_ops}
                if not unsafe:
                    row["stage_status"] = "eco"
    plan["stage_checked"] = True
    return plan


def read_production_plan(reference_rows, report):
    from dataclasses import replace
    import os
    from config import load_settings
    from odoo_client import OdooClient

    settings = load_settings()
    url = urlsplit(settings.url)
    if url.scheme != "https" or url.netloc != "odoo.furnibox.lt" or url.path not in ("", "/"):
        raise ValueError("A Production catalogue connection is required")
    plan = plan_submission(OdooClient(settings), reference_rows, report)
    stage_values = {k: os.getenv("REFORM_STAGE_ODOO_" + k.upper(), "").strip()
                    for k in ("db", "login", "api_key")}
    if not all(stage_values.values()):
        plan.update(stage_checked=False, stage_reason="Stage read-only connection is not configured")
        return plan
    stage = replace(settings, url="https://stageodoo.furnibox.lt", **stage_values)
    # Keep the Production result visible if Stage is temporarily unavailable.
    try:
        return reconcile_stage(OdooClient(stage), deepcopy(plan))
    except (OSError, ValueError, RuntimeError) as error:
        from logging import getLogger

        getLogger(__name__).warning("Stage reconciliation unavailable (%s)", type(error).__name__)
        plan.update(stage_checked=False, stage_reason="Stage reconciliation could not be completed")
        return plan
