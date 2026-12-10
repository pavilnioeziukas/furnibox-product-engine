from collections import defaultdict
from dataclasses import replace
import re

import calculator_settings
import furnibox_comparison
from component_tariffs import TARIFFS, category_code
from price_calculators import source
from reform_so_line_prices import key, rules_from_config
from so_pricing_rules import PricingRule, load_config

from webapp.template_stage_pricing import SHELF_DETAIL, calculate_import_prices


def preview_prices(client, plan, rules_path, shared):
    rates, details = furnibox_comparison.results(shared / "furnibox_comparison")
    by_family = defaultdict(set)
    for row in details:
        if row["coefficient"] is not None:
            by_family[row["category"]].add(row["coefficient"])
    coefficients = {family: next(iter(values)) for family, values in by_family.items()
                    if len(values) == 1}
    packaging_candidates = defaultdict(set)
    for row in source("shelf")["rows"]:
        if (row["sku"].startswith("EU-") and row["packaging"] is not None
                and row["cardboard"] is not None
                and not any("tip" in issue.casefold() for issue in row.get("issues", []))):
            packaging_candidates[row["kind"].removeprefix("SREW-SHELF-")].add(
                (row["packaging"], row["cardboard"])
            )
    packaging = {family: next(iter(values)) for family, values in packaging_candidates.items()
                 if len(values) == 1}
    config = calculator_settings.load()
    rules = rules_from_config(load_config(rules_path))
    family_rules = defaultdict(dict)
    for rule in rules.values():
        if re.fullmatch(r"(?:EUB|USB)-PACK-CAB\d+-SLF\d+-PP", rule.sku):
            family_rules[rule.category_name][rule.addons] = rule
        elif re.fullmatch(r"(?:EUB|USB)-C-CAB\d+-SLF\d+", rule.sku):
            family_rules["KIT"][rule.addons] = rule
    for product in plan["products"]:
        sku = product["default_code"]
        if key(sku) in rules:
            continue
        if SHELF_DETAIL.fullmatch(sku):
            # For BOM pricing the incoming Furnix amount is already the direct
            # detail contribution. The Prepack rule adds the handling charges.
            rules[key(sku)] = PricingRule(sku, "", "Furnix detail", "", *(0.0,) * 6)
            continue
        if sku in {"US-PROSLEEVE-D15", "US-PROSLEEVE-D24"}:
            name, addons = TARIFFS["C10"]
            rules[key(sku)] = PricingRule(sku, "C10", name, name, *addons)
            continue
        if re.fullmatch(r"USB-PACK-CAB\d+-SLF\d+-PP", sku):
            label = product["name"].casefold()
            led, rod = "integrated light" in label, "clothing rod" in label
            family = "LEDROD" if led and rod else "LED" if led else "ROD" if rod else None
            candidates = family_rules.get(f"SREW-SHELF-{family}", {})
        elif re.fullmatch(r"USB-C-CAB\d+-SLF\d+", sku):
            candidates = family_rules["KIT"]
        else:
            continue
        analog = rules.get(key(sku.replace("USB-", "EUB-", 1)))
        if analog is None and len(candidates) == 1:
            analog = next(iter(candidates.values()))
        if analog is not None:
            rules[key(sku)] = replace(analog, sku=sku)
    prices = {}
    external = sorted({sku for bom in plan["boms"].values() for sku, _ in bom["components"]}
                      - {p["default_code"] for p in plan["products"]} - plan["boms"].keys())
    matches = defaultdict(list)
    for offset in range(0, len(external), 200):
        for row in client.execute("product.product", "search_read",
                                  [[("default_code", "in", external[offset:offset+200])]],
                                  {"fields": ["default_code", "name", "standard_price", "categ_id"]}):
            matches[row["default_code"]].append(row)
    for sku, rows in matches.items():
        if len(rows) != 1:
            continue
        row = rows[0]
        if row["standard_price"] > 0:
            prices[key(sku)] = (row["name"], row["standard_price"], "STAGE ODOO COST")
        if row["categ_id"]:
            category = row["categ_id"][1].removeprefix("All / ")
            code = ("C7" if re.fullmatch(r"USB-LED-LAB01-\d+-(?:MS|MB)", sku)
                    else category_code(category))
            if code and key(sku) not in rules:
                name, addons = TARIFFS[code]
                rules[key(sku)] = PricingRule(sku, code, name, category, *addons)
    return calculate_import_prices(
        plan, component_prices=prices, rules=rules, furnix_rates=rates,
        furnix_coefficients=coefficients, shelf_rates=config["shelf"],
        shelf_packaging=packaging, markup_percent=config["markup_percent"],
    )





