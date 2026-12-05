"""Read-only Product Engine audit of delivery moves after a Kit BOM revision."""
import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace



def rid(value):
    return value[0] if value else False


def qty(value):
    return Decimal(str(value))


def audit(client, number):
    def read(model, domain, fields, order="id asc"):
        return client.search_read_all(model, domain, fields.split(), order=order)

    orders = read("sale.order", [["name", "=", number]], "name company_id")
    if len(orders) != 1:
        return {"order": number, "status": "not_found" if not orders else "ambiguous_order"}
    order = orders[0]
    company = rid(order["company_id"])
    lines = read("sale.order.line", [["order_id", "=", order["id"]], ["display_type", "=", False]],
                 "product_id product_uom product_uom_qty qty_delivered")
    products, kits, components = {}, {}, {}

    def product(product_id):
        if product_id not in products:
            products[product_id], = read("product.product", [["id", "=", product_id]],
                                        "product_tmpl_id product_template_attribute_value_ids type uom_id")
        return products[product_id]

    def matching_kits(product_id, picking_type=False):
        key = (product_id, picking_type)
        if key not in kits:
            template = rid(product(product_id)["product_tmpl_id"])
            domain = [["type", "=", "phantom"], ["product_tmpl_id", "=", template],
                      ["company_id", "in", [False, company]],
                      ["product_id", "in", [False, product_id]]]
            if picking_type:
                domain.append(["picking_type_id", "in", [False, picking_type]])
            kits[key] = read("mrp.bom", domain,
                             "product_tmpl_id product_qty product_uom_id picking_type_id",
                             "sequence, product_id, id")
        return kits[key]

    def explode(bom, product_id, factor, picking_type, trail):
        if bom["id"] in trail:
            raise ValueError("cyclic_kit")
        if bom["id"] not in components:
            components[bom["id"]] = read("mrp.bom.line", [["bom_id", "=", bom["id"]]],
                                         "product_id product_qty product_uom_id bom_product_template_attribute_value_ids")
        attributes = set(product(product_id)["product_template_attribute_value_ids"])
        for row in components[bom["id"]]:
            if not set(row["bom_product_template_attribute_value_ids"]).issubset(attributes):
                continue
            child = rid(row["product_id"])
            amount = factor * qty(row["product_qty"])
            if not amount or product(child)["type"] == "service":
                continue
            children = matching_kits(child, picking_type)
            if children:
                nested = children[0]
                if rid(row["product_uom_id"]) != rid(nested["product_uom_id"]):
                    raise ValueError("nested_uom_conversion_required")
                yield from explode(nested, child, amount / qty(nested["product_qty"]),
                                   picking_type, (*trail, bom["id"]))
            else:
                yield row, rid(bom["product_tmpl_id"]), amount

    results = []
    for line in lines:
        result = {"sale_line_id": line["id"], "product": line["product_id"][1],
                  "delivered": line["qty_delivered"], "proposed": [], "review": [], "missing": []}
        results.append(result)
        product_id = rid(line["product_id"])
        moves = read("stock.move", [["sale_line_id", "=", line["id"]], ["state", "!=", "cancel"],
                                    ["scrapped", "=", False]],
                     "product_id product_uom product_uom_qty quantity state picking_id bom_line_id location_id location_dest_id origin_returned_move_id")
        ids = sorted({rid(move["bom_line_id"]) for move in moves if move["bom_line_id"]})
        old = {row["id"]: row for row in read("mrp.bom.line", [["id", "in", ids]],
               "bom_id product_id product_qty product_uom_id")} if ids else {}
        parents = sorted({rid(row["bom_id"]) for row in old.values()})
        linked = {row["id"]: row for row in read("mrp.bom", [["id", "in", parents]],
                  "product_tmpl_id product_id product_qty product_uom_id picking_type_id type")} if parents else {}
        template = rid(product(product_id)["product_tmpl_id"])
        roots = [row for row in linked.values() if row["type"] == "phantom"
                 and rid(row["product_tmpl_id"]) == template
                 and rid(row["product_id"]) in (False, product_id)]
        candidates = roots or matching_kits(product_id)[:1]
        if len(candidates) != 1:
            result["status"] = "ambiguous_kit" if candidates else "not_kit"
            continue
        bom = candidates[0]
        if rid(line["product_uom"]) != rid(bom["product_uom_id"]):
            result["status"] = "sale_uom_conversion_required"
            continue
        try:
            expected = list(explode(bom, product_id, Decimal(1) / qty(bom["product_qty"]),
                                    rid(bom["picking_type_id"]), ()))
        except (ValueError, ArithmeticError, KeyError) as exc:
            result["status"] = str(exc)
            continue
        destinations = sorted({rid(move["location_dest_id"]) for move in moves})
        customer = {row["id"] for row in read("stock.location", [["id", "in", destinations],
                    ["usage", "=", "customer"]], "usage")} if destinations else set()
        by_signature = defaultdict(list)
        for row, parent, amount in expected:
            by_signature[(rid(row["product_id"]), rid(row["product_uom_id"]), parent)].append((row, amount))
        seen = defaultdict(Decimal)
        ambiguous_ids = {row_id for row_id, count in Counter(
            row["id"] for row, _, _ in expected).items() if count > 1}
        for move in moves:
            if rid(move["location_dest_id"]) not in customer or move["origin_returned_move_id"]:
                continue
            source = old.get(rid(move["bom_line_id"]))
            demand = qty(move["quantity"] if move["state"] == "done" else move["product_uom_qty"])
            if demand <= 0:
                continue
            detail = {"move_id": move["id"], "picking": move["picking_id"],
                      "product": move["product_id"][1], "state": move["state"],
                      "from_bom_line_id": rid(move["bom_line_id"])}
            if not source or rid(source["product_id"]) != rid(move["product_id"]) or rid(source["product_uom_id"]) != rid(move["product_uom"]):
                result["review"].append({**detail, "reason": "missing_link_or_product_uom_mismatch"})
                continue
            parent = linked.get(rid(source["bom_id"]))
            signature = (rid(move["product_id"]), rid(move["product_uom"]),
                         rid(parent["product_tmpl_id"]) if parent else False)
            matches = by_signature[signature]
            exact = [match for match in matches if match[0]["id"] == source["id"]]
            eligible = exact or matches
            if len(eligible) != 1 or eligible[0][0]["id"] in ambiguous_ids:
                result["review"].append({**detail, "reason": "no_unique_bom_line"})
                continue
            target, _ = eligible[0]
            if qty(source["product_qty"]) != qty(target["product_qty"]):
                result["review"].append({**detail, "reason": "component_norm_changed"})
                continue
            seen[target["id"]] += demand
            if target["id"] != source["id"]:
                result["proposed"].append({**detail, "to_bom_line_id": target["id"]})
        requirements = defaultdict(Decimal)
        for row, _, amount in expected:
            requirements[row["id"]] += amount * qty(line["product_uom_qty"])
        for line_id, required in requirements.items():
            if required - seen[line_id] > Decimal("0.000001"):
                result["missing"].append({"bom_line_id": line_id,
                                          "product": next(row["product_id"][1] for row, _, _ in expected if row["id"] == line_id),
                                          "quantity_without_matching_move": str(required - seen[line_id])})
        result["status"] = "audited"
        result["kit_bom_id"] = bom["id"]
    return {"order": number, "status": "audited", "lines": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("orders", nargs="+")
    args = parser.parse_args()
    from dotenv import dotenv_values
    from odoo_client import OdooClient

    config = dotenv_values(args.env_file)
    url = (config.get("ODOO_URL") or "").rstrip("/")
    if url != "https://stageodoo.furnix.lt":
        parser.error("Use a Furnix Stage configuration (https://stageodoo.furnix.lt).")
    keys = ("ODOO_DB", "ODOO_LOGIN", "ODOO_API_KEY")
    if not all(config.get(key) for key in keys):
        parser.error("Stage configuration is missing ODOO_DB, ODOO_LOGIN or ODOO_API_KEY.")
    client = OdooClient(SimpleNamespace(url=url, db=config[keys[0]], login=config[keys[1]],
                                       api_key=config[keys[2]]))
    print(json.dumps([audit(client, number.upper()) for number in args.orders], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()


