"""Translate Stage import data to the existing Product Engine pricing functions."""
import re

from furnibox_comparison import calculate as calculate_furnix
from price_calculators import calculate as calculate_shelf
from reform_so_line_prices import Item, calculate_boms, key, resolve_component_cost

SHELF_DETAIL = re.compile(
    r"US-SREW-SHELF-(ROD|LED|LEDROD)-(\d+)x(\d+)-(WW|BB|NO)"
)


def calculate_import_prices(plan, *, component_prices, rules, furnix_rates,
                            furnix_coefficients, shelf_rates, shelf_packaging,
                            markup_percent):
    """Return read-only price previews indexed by the exact import product code."""
    prices = dict(component_prices)
    sales = {}
    issues = {}
    graph = {
        key(code): [(sku, quantity / bom["product_qty"])
                    for sku, quantity in bom["components"]]
        for code, bom in plan["boms"].items()
    }
    for product in plan["products"]:
        code = product["default_code"]
        if key(code) in graph:
            prices.pop(key(code), None)
            continue
        prices.pop(key(code), None)
        match = SHELF_DETAIL.fullmatch(code)
        if match:
            family, length, width, color = match.groups()
            length, width = int(length), int(width)
            coefficient = furnix_coefficients.get(family)
            purchase = calculate_furnix({
                "sku": code, "length": length, "width": width, "color": color,
                "coefficient": coefficient, "purchase": None, "reform": None,
            }, furnix_rates)["calculated_purchase"]
            if purchase is not None:
                prices[key(code)] = (product["name"], purchase, "FURNIX CALCULATION")
            packaging = shelf_packaging.get(family)
            if packaging is not None:
                pack, cardboard = packaging
                result = calculate_shelf("shelf", {
                    "length": length, "width": width, "kind": f"SREW-SHELF-{family}",
                    "packaging": pack, "cardboard": cardboard,
                }, shelf_rates)
                if result["total"] is not None:
                    sales[key(code)] = result["parts"][3][1]
            continue
        vendors = [command[2]["price"] for command in product.get("seller_ids", [])
                   if command[0] == 0 and "price" in command[2]]
        if len(vendors) == 1:
            prices[key(code)] = (product["name"], vendors[0], "TEMPLATE PURCHASE PRICE")
            if key(code) in rules:
                sales[key(code)] = vendors[0] + sum(rules[key(code)].addons)

    tops = {
        code: (bom["type"], [Item(sku, quantity) for sku, quantity in graph[key(code)]])
        for code, bom in plan["boms"].items()
    }
    bom_rows, _ = calculate_boms(tops, prices, rules, graph=graph)
    for row in bom_rows:
        code = key(row["sku"])
        sales[code] = row["final"]
        issues[code] = row["issues"]
    results = []
    for product in plan["products"]:
        code = product["default_code"]
        purchase = resolve_component_cost(code, prices, graph)["cost"]
        sale = sales.get(key(code))
        if sale is not None:
            sale *= 1 + markup_percent / 100
        results.append({
            "sku": code, "purchase": purchase, "reform": sale,
            "issues": issues.get(key(code)) or (
                "Truksta pirkimo arba Reform kainodaros duomenu."
                if purchase is None or sale is None else ""
            ),
        })
    return results

