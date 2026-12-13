"""Read-only Odoo reconciliation for confirmed Reform submissions."""
from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlsplit

EXCLUDED = {"EUB-P-ACC02-MIS012": "Archived in Production; excluded by Furnibox"}
CONTEXT = {"active_test": False}


def plan_submission(client, reference_rows, report):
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
    for code in sorted(codes):
        matches = products[code]
        reason = EXCLUDED.get(code)
        if reason:
            status = "excluded"
        elif not matches:
            status, reason = "review", "New card: select approved Production family template and supply settings"
        elif len(matches) != 1 or not matches[0]["active"]:
            status, reason = "review", "Archived or ambiguous exact internal reference"
        else:
            status = "existing"
        product_plan.append(dict(sku=code, status=status, reason=reason,
                                 source=cards.get(code), production=matches))

    bom_plan = []
    for code, items in sorted(changes.items()):
        row = dict(sku=code, changes=items, target_components=desired[code])
        options = products[code]
        if code in EXCLUDED:
            row.update(status="excluded", reason=EXCLUDED[code])
        elif not options:
            complete = bool(desired[code]) and code not in previous
            row.update(status="new_bom_review" if complete else "review",
                       reason="Confirm card template, BOM type, operations and supply" if complete
                       else "Production card missing; validate full BOM and product identity")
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
        if code in derived and row["status"] != "excluded":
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
