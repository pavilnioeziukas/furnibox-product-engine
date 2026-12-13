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
        if code in templates_by_code and status in ("create", "review") and not matches:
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
                     (len(products[x["material"]]) != 1 or not products[x["material"]][0]["active"]))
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


def read_production_plan(reference_rows, report):
    from config import load_settings
    from odoo_client import OdooClient

    settings = load_settings()
    url = urlsplit(settings.url)
    if url.scheme != "https" or url.netloc != "odoo.furnibox.lt" or url.path not in ("", "/"):
        raise ValueError("A Production catalogue connection is required")
    return plan_submission(OdooClient(settings), reference_rows, report)
