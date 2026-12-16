"""Run historical SO pricing with an explicit reference tariff workbook."""
import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import load_workbook

import reform_so_line_prices as engine
import unified_calculator_pricing as calculator
from pricing_scenario import factor, scale_addons, validate


def load_reference(path, kits):
    tariffs = {sku: [] for sku in kits}
    packed_components = {}
    catalogue = set()
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        catalogue = {calculator.key(row[0]) for row in workbook["SO LINE PRICES"].iter_rows(min_row=2, max_col=1, values_only=True) if row[0]}
        for record in workbook["BOM CATEGORY BREAKDOWN"].iter_rows(min_row=2, values_only=True):
            if record[0] in tariffs:
                tariffs[record[0]].append(record)
        for record in workbook["BOM COMPONENT COSTS"].iter_rows(min_row=2, values_only=True):
            sku, _, _, component, _, quantity, *_ = record
            if sku in tariffs and isinstance(component, str) and component.upper().endswith("-PP"):
                if sku in packed_components or quantity != 1:
                    raise ValueError(f"{sku}: expected one packed shelf in the reference")
                packed_components[sku] = component
    finally:
        workbook.close()
    if packed_components.keys() != tariffs.keys() or not all(tariffs.values()):
        raise ValueError("Reference workbook is missing packed shelves or tariffs")
    return tariffs, packed_components, catalogue


def standalone_quotes(registry):
    quotes = dict(registry)
    for sku, recipe in registry.items():
        surcharges = recipe.get("parent_parts")
        if "srew-shelf" in sku and sku.endswith("-pp") and surcharges and recipe["total"] is not None:
            parts = recipe["parts"] + surcharges
            quotes[sku] = dict(recipe, parts=parts, total=sum(amount for _, amount in parts),
                               origin="Historical shelf quote: U + R + S")
    return quotes


def restore_kit(row, details, quotes, tariffs, packed_code, rate, scenario=None):
    sku = row["sku"]
    packed = quotes[calculator.key(packed_code)]
    materials = row["component_details"]
    shelf = [item for item in materials if calculator.key(item["component"]) == calculator.key(packed_code[:-3])]
    if row["status"] != "COMPLETE" or len(shelf) != 1 or shelf[0]["total_qty"] != 1:
        raise ValueError(f"{sku}: expected one unpacked shelf in calculated materials")
    surcharge = sum(amount for _, amount in packed.get("parent_parts", []))
    if surcharge <= 0 or abs(packed["total"] - shelf[0]["unit_price"] - surcharge) > 1e-8:
        raise ValueError(f"{sku}: packed quote does not reconcile to the shelf and packaging")
    shelf[0].update(level_ii=packed_code, component=packed_code, unit_price=packed["total"],
                    line_cost=packed["total"], cost_source="Historical shelf quote: U + R + S",
                    explanation="One shelf, including packaging and cardboard.")
    if scenario is None and any(abs(rate - entry[14]) > 1e-8 for entry in tariffs):
        raise ValueError(f"{sku}: reference and configured adjustment rates differ")
    lines = [(entry, scale_addons(entry[7:13], scenario, entry[3])
              if scenario is not None and entry[1] == "LEVEL I BOM" else entry[7:13])
             for entry in tariffs]
    addons = tuple(sum(values[index] for _, values in lines) for index in range(6))
    cost = sum(material["line_cost"] for material in materials)
    adjustment = sum(addons) * rate
    row.update(cost=cost, addons=addons, adjustment=adjustment, adjustment_rate=rate,
               final=cost + sum(addons) + adjustment)
    details[:] = [entry for entry in details if entry["top"] != sku]
    for entry, amounts in lines:
        _, level, rule_sku, category_id, name, category, multiplier, *_ = entry
        rule = SimpleNamespace(sku=rule_sku, category_id=category_id, category_name=name, odoo_category=category)
        details.append(dict(top=sku, level=level, rule=rule, multiplier=multiplier,
                            addons=tuple(amounts[:6]), calculation="Historical reference category tariffs"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--historical-reference", type=Path, required=True)
    parser.add_argument("--shelf-kit", action="append", default=[])
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--scenario-settings", type=Path)
    options, engine_arguments = parser.parse_known_args()
    tariffs, packed, catalogue = load_reference(options.historical_reference, set(options.shelf_kit))
    rate = float(json.loads(options.rules.read_text(encoding="utf-8"))["adjustment_rate"])
    original_finish = calculator.finish
    scenario = validate(json.loads(options.scenario_settings.read_text(encoding="utf-8"))) if options.scenario_settings else None
    base_fpack_labour = engine.fpack_labour_cost

    def fpack_labour(component_cost):
        return base_fpack_labour(component_cost) * factor(scenario["fpack"])

    def finish(rows, details, registry, settings):
        quotes = standalone_quotes(registry)
        found = set()
        for row in rows:
            sku = row["sku"]
            if sku in tariffs:
                restore_kit(row, details, quotes, tariffs[sku], packed[sku], rate, scenario)
                found.add(sku)
        if found != tariffs.keys():
            raise ValueError("Some requested shelf kits are absent from the calculated catalogue")
        return original_finish(rows, details, quotes, settings)

    # Apply lifecycle changes only when they were already reflected in this release.
    archived = engine.TAMARA_ARCHIVED_PRICING_SKUS - catalogue
    created = {sku: base for sku, base in engine.TAMARA_CREATED_A_PRICING_SKUS.items()
               if calculator.key(sku) in catalogue}
    with (
        patch.object(engine, "TAMARA_ARCHIVED_PRICING_SKUS", archived),
        patch.object(engine, "TAMARA_CREATED_A_PRICING_SKUS", created),
        patch.object(calculator, "finish", finish),
        patch.object(engine, "fpack_labour_cost", fpack_labour if scenario is not None else base_fpack_labour),
        patch.object(sys, "argv", [engine.__file__, "--rules", str(options.rules), *engine_arguments]),
    ):
        engine.main()


if __name__ == "__main__":
    main()
