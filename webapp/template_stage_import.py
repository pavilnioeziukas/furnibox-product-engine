"""Build and execute a create-only Furnibox Stage import."""
from collections import defaultdict
from urllib.parse import urlparse

from odoo_tools import OdooClient
from odoo_tools.bootstraps.sale_delivered_manual import BootstrapClient
from webapp.template_odoo import _key, _purchase_groups, _records, _route_records, _routes, compare_rows
from webapp.template_validation import (
    BOMS, CODE, COMPONENT, OPERATIONS, PARENT, PRODUCTS, add_issue, blank, number,
    read_template, validate_rows,
)

STAGE = "stageodoo.furnibox.lt"
BOM_TYPES = {"Gamyba": "normal", "KIT": "phantom", "Subranga": "subcontract"}


def require_stage(config):
    url = urlparse(config.url)
    if (url.scheme, url.netloc, url.path, url.query, url.fragment) not in {
        ("https", STAGE, "", "", ""), ("https", STAGE, "/", "", ""),
    }:
        raise ValueError("Importui reikalinga Furnibox Stage aplinka.")


def prepare(config, source, *, rules_path=None, shared=None):
    if rules_path is None:
        require_stage(config)
        return prepare_rows(OdooClient(config), source)
    from webapp.template_stage_pricing_sources import preview_prices
    require_stage(config)
    client = OdooClient(config)
    plan, issues = prepare_rows(client, source)
    if plan is not None:
        plan["prices"] = preview_prices(client, plan, rules_path, shared)
    return plan, issues


def prepare_rows(client, source):
    rows, issues = read_template(source)
    if issues:
        return None, issues
    validate_rows(rows, issues)
    products, boms, operations = (rows[name] for name in (PRODUCTS, BOMS, OPERATIONS))
    if not any((products, boms, operations)):
        add_issue(issues, "", None, "Failas", "", "Įrašykite bent vieną produktą arba BOM.")
    _, existing, complete = compare_rows(client, rows, issues)
    if not complete:
        add_issue(issues, PRODUCTS, None, "Purchase Group", "", "Stage patikra nebaigta.")
    for row, values in boms:
        code = _key(values[PARENT])
        if code in existing:
            add_issue(issues, BOMS, row, PARENT, code, "Gaminys jau turi BOM. Parinkite kitą gaminį.")
    subcontract_rows = [(row, values) for row, values in boms if values["BOM tipas"] == "Subranga"]
    if subcontract_rows:
        fields = client.execute("mrp.bom", "fields_get", [["type", "subcontractor_ids"]],
                                {"attributes": ["selection"]})
        if "subcontractor_ids" not in fields or not any(
            key == "subcontract" for key, _ in fields.get("type", {}).get("selection", [])
        ):
            for row, values in subcontract_rows:
                add_issue(issues, BOMS, row, "BOM tipas", _key(values[PARENT]),
                          "Stage aplinkoje subrangos BOM nepalaikomas.")
    if issues:
        return None, issues

    groups, complete = _purchase_groups(client, [v["Purchase Group"] for _, v in products])
    if not complete:
        raise ValueError("Nepavyko sutikrinti Stage pirkimo grupių.")
    categories = _records(client, "product.category", "complete_name",
                          [v["Kategorija"] for _, v in products], [])
    routes = _route_records(client, [r for _, v in products for r in _routes(v["Route"])])
    partners = _records(client, "res.partner", "name",
                       [v["Tiekėjas"] for _, v in products] + [v["Subrangovas"] for _, v in boms], [])
    centers = _records(client, "mrp.workcenter", "name", [v["Darbo centras"] for _, v in operations], [])
    variants = _records(client, "product.product", "default_code",
                        [v[field] for _, v in boms for field in (PARENT, COMPONENT)],
                        ["product_tmpl_id"], include_archived=True)

    def record_id(records, label):
        return records[_key(label)][0]["id"]

    product_values = []
    for _, values in products:
        code = _key(values[CODE])
        route_names = _routes(values["Route"])
        data = {
            "default_code": code, "name": values["Name"], "detailed_type": "product",
            "categ_id": record_id(categories, values["Kategorija"]),
        }
        if not blank(values["Purchase Group"]):
            data["purchase_grouping_id"] = record_id(groups, values["Purchase Group"])
        if route_names:
            data["route_ids"] = [[6, 0, [record_id(routes, route) for route in route_names]]]
        if "Buy" in route_names:
            seller = {"partner_id": record_id(partners, values["Tiekėjas"])}
            if not blank(values["Pirkimo kaina"]):
                seller["price"] = float(number(values["Pirkimo kaina"]))
            if not blank(values["Pirkimo terminas (d.)"]):
                seller["delay"] = int(number(values["Pirkimo terminas (d.)"]))
            data["seller_ids"] = [[0, 0, seller]]
        product_values.append(data)

    grouped = {}
    for row, values in boms:
        code = _key(values[PARENT])
        quantity = float(number(values["BOM bazinis kiekis"]))
        kind = BOM_TYPES[values["BOM tipas"]]
        subcontractor = record_id(partners, values["Subrangovas"]) if kind == "subcontract" else None
        entry = grouped.setdefault(code, {
            "type": kind, "product_qty": quantity, "subcontractor": subcontractor,
            "components": [], "operations": [],
        })
        if (entry["type"], entry["product_qty"], entry["subcontractor"]) != (kind, quantity, subcontractor):
            add_issue(issues, BOMS, row, "BOM", code, "Suvienodinkite BOM tipą, bazinį kiekį ir subrangovą.")
        entry["components"].append((_key(values[COMPONENT]), float(number(values["Kiekis"]))))
    for row, values in operations:
        code = _key(values[PARENT])
        sequence = number(values["Eilė"])
        if sequence is None or sequence != int(sequence) or sequence < 0:
            add_issue(issues, OPERATIONS, row, "Eilė", code, "Įveskite neneigiamą sveikąjį skaičių.")
            continue
        grouped[code]["operations"].append({
            "name": values["Operacija"], "workcenter_id": record_id(centers, values["Darbo centras"]),
            "sequence": int(sequence), "time_mode": "manual",
            "time_cycle_manual": float(number(values["Trukmė (min.)"])),
        })
    if issues:
        return None, issues
    return {"products": product_values, "boms": grouped, "variants": dict(variants)}, []


def apply(config, plan):
    require_stage(config)
    return apply_plan(BootstrapClient(config), plan)


def apply_plan(client, plan):
    """Report each committed batch so a failure can be reconciled in Stage."""
    output = {"products": [], "boms": [], "failed_step": None}
    variants = dict(plan["variants"])
    try:
        if plan["products"]:
            output["failed_step"] = "produktų kūrimas"
            ids = client.execute("product.template", "create", [plan["products"]])
            output["products"] = ids
            output["failed_step"] = "produktų variantų nuskaitymas"
            variants.update(_records(client, "product.product", "default_code",
                                     [v["default_code"] for v in plan["products"]],
                                     ["product_tmpl_id"]))
        payload = []
        output["failed_step"] = "BOM paruošimas"
        for code, entry in plan["boms"].items():
            product = variants[code][0]
            values = {
                "product_tmpl_id": product["product_tmpl_id"][0], "product_id": product["id"],
                "type": entry["type"], "product_qty": entry["product_qty"],
                "bom_line_ids": [[0, 0, {"product_id": variants[component][0]["id"], "product_qty": quantity}]
                                 for component, quantity in entry["components"]],
                "operation_ids": [[0, 0, op] for op in entry["operations"]],
            }
            if entry["subcontractor"]:
                values["subcontractor_ids"] = [[6, 0, [entry["subcontractor"]]]]
            payload.append(values)
        if payload:
            output["failed_step"] = "BOM ir operacijų kūrimas"
            output["boms"] = client.execute("mrp.bom", "create", [payload])
        output["failed_step"] = None
    except Exception:
        # A transport error may occur after Odoo commits. The caller must reconcile
        # records in Stage before a retry; never retry the create RPC automatically.
        return output
    return output
