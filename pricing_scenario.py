"""Prepare and run an isolated web pricing scenario from the verified V10 inputs."""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
from uuid import uuid4
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from openpyxl import load_workbook
from so_pricing_rules import ADDON_FIELDS, load_config
from pricing_excel_formulas import add_price_formulas
from pricing_excel_source_trace import add_source_trace

INITIAL_PROJECT = "2027-01-01"
ACTION = "recalculate_pricing_scenario"
V10_REFERENCE_ID = "7f736ea337c14dcfb0c8b995f925d056"
V10_REFERENCE_PATH = Path("price_lists") / f"{V10_REFERENCE_ID}_Reform_SO_Line_Prices_COMPLETE_ONLY_42_1.xlsx"
TAMARA_INPUT_DIR = Path("v10-restoration/tamara-20261216")
TAMARA_SOURCE_NAME = "Furnibox_Tamara_Purchase_Prices_20261216.xlsx"
V10_RULES_PATH = Path("v10-restoration/branch-inputs/rules.json")
CABINET_ASSEMBLY_CODE = "12"
DEFAULTS = {"adjustment": 0, "business": 3.5, "cabinet_assembly": 3.5, "storage": 0.5, "fpack": 3.5}
TARIFF_LABELS = dict(zip(ADDON_FIELDS, (
    "Surinkimas", "Sandėliavimas", "Pakavimas", "Dėjimas ant paletės", "Kita", "Antkainis",
)))
LABELS = {
    "adjustment": "Bendra BOM priedų korekcija, %",
    "business": "Verslo kategorijų tarifų pokytis, %",
    "cabinet_assembly": "Spintelių surinkimo pokytis, %",
    "storage": "Sandėliavimo tarifų pokytis, %",
    "fpack": "FPACK pakavimo darbo pokytis, %",
}


def enabled():
    return os.getenv("RAILWAY_ENVIRONMENT_NAME") == "pricing-20270101"


def validate(values):
    result = {}
    for field in DEFAULTS:
        try:
            value = values.get(field, values.get("business")) if field == "cabinet_assembly" else values[field]
            number = Decimal(str(value))
        except (InvalidOperation, KeyError) as error:
            raise ValueError(f"{LABELS[field]}: įveskite skaičių.") from error
        ceiling = 0 if field == "adjustment" else 1000
        if not number.is_finite() or not Decimal("-99.99") <= number <= ceiling:
            raise ValueError(f"{LABELS[field]}: leistina nuo -99,99 iki {ceiling}.")
        result[field] = float(number)
    return result


def project_directory(directory, project, *, create=False):
    try:
        if date.fromisoformat(project).isoformat() != project:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Nurodykite kainoraščio datą formatu YYYY-MM-DD.") from None
    path = directory / "pricing-projects" / project
    if create:
        if project == INITIAL_PROJECT:
            raise FileExistsError(project)
        path.mkdir(parents=True, exist_ok=False)
    elif project != INITIAL_PROJECT and not path.is_dir():
        raise FileNotFoundError(project)
    return path


def project_dates(directory):
    root = directory / "pricing-projects"
    return sorted({INITIAL_PROJECT, *(path.name for path in root.glob("????-??-??") if path.is_dir())}, reverse=True)


def read_settings(directory):
    path = directory / "pricing_scenario.json"
    return validate(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else DEFAULTS.copy()


def save_settings(directory, settings):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "pricing_scenario.json"
    temporary = directory / f".pricing-scenario-{uuid4().hex}.tmp"
    temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temporary.replace(path)


def factor(percent):
    return 1 + percent / 100


def tariff_parameter(field, code):
    if field == "storage":
        return "storage"
    if field == "assembly" and str(code) == CABINET_ASSEMBLY_CODE:
        return "cabinet_assembly"
    return "business"


def scale_addons(addons, settings, code=None):
    return tuple(value * factor(settings[tariff_parameter(field, code)])
                 for field, value in zip(ADDON_FIELDS, addons))


def scenario_rules(document, settings):
    document["adjustment_rate"] = settings["adjustment"] / 100
    rates = {str(row["code"]): row for row in document["bom_category_rates"]}
    cabinet_assembly = rates.get(CABINET_ASSEMBLY_CODE, {}).get("assembly", 0)
    for code, row in rates.items():
        row.update(zip(ADDON_FIELDS, scale_addons([row[field] for field in ADDON_FIELDS], settings, code)))
    for row in document["bom_categories"]:
        if row.get("business_expression"):
            # The engine rebuilds these from the already scaled category rates.
            continue
        expression = str(row.get("source_category_id") or "")
        codes = re.split(r"\s*\+\s*", expression)
        # Direct BOM and normalized C1–C12 component rates both need scaling.
        row.update(zip(ADDON_FIELDS, scale_addons([row[field] for field in ADDON_FIELDS], settings, expression)))
        if len(codes) > 1 and set(codes) <= rates.keys():
            row["assembly"] += codes.count(CABINET_ASSEMBLY_CODE) * cabinet_assembly * (
                settings["cabinet_assembly"] - settings["business"]
            ) / 100
    return document


def read_prices(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book["SO LINE PRICES"].values
        header = next(rows)
        columns = [header.index(name) for name in ("SKU", "Final Reform SO Unit Price", "Status")]
        result = {}
        for row in rows:
            sku, price, status = (row[index] for index in columns)
            if not sku:
                continue
            if sku in result:
                raise ValueError(f"Dubliuotas SKU: {sku}")
            cents = Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if price is not None else None
            result[sku] = (cents, status)
        return result
    finally:
        book.close()


def write_comparison(reference, result, destination):
    before, after = read_prices(reference), read_prices(result)
    with destination.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["SKU", "V10 kaina", "Nauja kaina", "Pokytis EUR", "Pokytis %", "V10 būsena", "Nauja būsena"])
        for sku in sorted(before.keys() | after.keys()):
            old, old_status = before.get(sku, (None, None))
            new, new_status = after.get(sku, (None, None))
            if (old, old_status) == (new, new_status):
                continue
            delta = new - old if old is not None and new is not None else None
            percent = round(delta / old * 100, 2) if delta is not None and old else None
            writer.writerow([str(v).replace(".", ",") if isinstance(v, Decimal) else v
                             for v in (sku, old, new, delta, percent, old_status, new_status)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if not enabled():
        parser.error("Scenarijus leidžiamas tik pricing-20270101 aplinkoje.")
    settings = validate(json.loads(args.settings.read_text(encoding="utf-8")))
    state = args.state_dir
    root = state / "v10-restoration"
    profile = root / "branch-inputs"
    reference = state / V10_REFERENCE_PATH
    price_input = state / TAMARA_INPUT_DIR / "Tamara_component_prices.xlsx"
    paths = {
        "--historical-reference": reference,
        "--bom-input": state / "baseline-v10-verified/input-v10.xlsx",
        "--dataset": profile / "V10_pricing_dataset.json",
        "--price-input": price_input,
        "--production-bom-map": state / "output/production/Odoo_MAP.xlsx",
        "--production-bom-scope": profile / "scope.json",
    }
    directory = args.output_dir
    directory.mkdir(parents=True, exist_ok=True)
    parameters = directory / "Pricing_scenario_parameters.json"
    parameters.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    original_rules = load_config(state / V10_RULES_PATH)
    rules = directory / "Reform_scenario_rules.json"
    rules.write_text(json.dumps(scenario_rules(original_rules, settings), ensure_ascii=False), encoding="utf-8")
    command = [sys.executable, "-u", str(Path(__file__).with_name("replay_so_pricing.py")),
               "--scenario-settings", str(parameters), "--rules", str(rules), "--output-dir", str(directory)]
    for flag, value in paths.items():
        command.extend((flag, str(value)))
    for cabinet in (1, 2, 3):
        for shelf in (20, 22):
            command.extend(("--shelf-kit", f"EUB-C-CAB0{cabinet}-SLF0{shelf}"))
    subprocess.run(command, check=True)
    result = directory / "Reform_SO_Line_Prices.xlsx"
    write_comparison(reference, result, directory / "Reform_palyginimas_su_V10.csv")
    from reform_so_line_prices import FPACK_LABOUR_MIN, FPACK_LABOUR_MAX, FPACK_LABOUR_COST_DIVISOR

    calculation_formulas = add_price_formulas(result)
    traced, unresolved = add_source_trace(
        result, state / TAMARA_INPUT_DIR / TAMARA_SOURCE_NAME, reference, settings,
        (FPACK_LABOUR_MIN, FPACK_LABOUR_MAX, FPACK_LABOUR_COST_DIVISOR),
    )
    print(f"Excel formulas written: {calculation_formulas}; source references written: {traced}; audit gaps: {unresolved}")


if __name__ == "__main__":
    main()
