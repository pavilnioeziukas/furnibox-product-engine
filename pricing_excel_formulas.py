"""Add editable Excel formulas while preserving the engine's cached prices."""
from collections import defaultdict
from itertools import groupby
from math import isclose, isfinite
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XML = "{" + MAIN_NS + "}"


def comparable(actual, expected):
    return isinstance(actual, (float, int)) and not isinstance(actual, bool) and isfinite(actual) and isclose(
        actual, expected, rel_tol=1e-10, abs_tol=1e-8
    )


def sum_ranges(sheet, column, numbered_rows):
    ranges = []
    for _, group in groupby(enumerate(numbered_rows), key=lambda pair: pair[1] - pair[0]):
        rows = [number for _, number in group]
        first, last = rows[0], rows[-1]
        ranges.append(f"'{sheet}'!{column}{first}:{column}{last}")
    return "SUM(" + ",".join(ranges) + ")"


def sheet_cells(sheet):
    rows = iter(sheet.values)
    headers = next(rows)
    columns = {name: index for index, name in enumerate(headers)}
    return rows, columns


def add_matching(formulas, columns, name, number, row, expected, expression):
    index = columns[name]
    if comparable(row[index], expected):
        formulas[f"{get_column_letter(index + 1)}{number}"] = expression


def detail_formulas(sheet, kind):
    rows, columns = sheet_cells(sheet)
    by_sku = defaultdict(list)
    formulas = {}
    component_sheet = kind == "components"
    total_names = ("Component Cost",) if component_sheet else (
        "Assembly", "Storage", "Packaging", "Put on pallet", "Other", "Markup"
    )
    for n, row in enumerate(rows, 2):
        get = lambda name: row[columns[name]]
        letter = lambda name: get_column_letter(columns[name] + 1)
        if component_sheet:
            multiplier = get("Level II Qty")
            quantity = get("Component Qty in Level II")
            total = get("Total Qty in Top BOM")
            rate = get("Purchase Unit Price")
            if multiplier is not None and quantity is not None:
                add_matching(formulas, columns, "Total Qty in Top BOM", n, row,
                             multiplier * quantity, f'{letter("Level II Qty")}{n}*{letter("Component Qty in Level II")}{n}')
            if total is not None and rate is not None:
                add_matching(formulas, columns, "Component Cost", n, row, total * rate,
                             f'{letter("Total Qty in Top BOM")}{n}*{letter("Purchase Unit Price")}{n}')
            sku = get("Top BOM SKU")
        else:
            total = sum(get(name) or 0 for name in total_names)
            rate = get("Adjustment Rate") or 0
            add_matching(formulas, columns, "Add-ons Total", n, row, total,
                         f'SUM({letter("Assembly")}{n}:{letter("Markup")}{n})')
            add_matching(formulas, columns, "Adjusted Add-ons", n, row, total * (1 + rate),
                         f'{letter("Add-ons Total")}{n}*(1+{letter("Adjustment Rate")}{n})')
            sku = get("Top SKU")
        if sku:
            by_sku[sku].append((n, tuple(get(name) or 0 for name in total_names)))
    return formulas, by_sku, [get_column_letter(columns[name] + 1) for name in total_names]


def sales_formulas(sheet, components, categories, component_letters, category_letters):
    rows, columns = sheet_cells(sheet)
    formulas = {}
    for n, row in enumerate(rows, 2):
        get = lambda name: row[columns[name]]
        ref = lambda name: f"{get_column_letter(columns[name] + 1)}{n}"
        sku = get("SKU")
        cost = get("Component / Purchase Cost") or 0
        addon_names = ("Assembly", "Storage", "Packaging", "Put on pallet", "Other", "Markup")
        for sheet_name, details, names, letters in (
            ("BOM COMPONENT COSTS", components, ("Component / Purchase Cost",), component_letters),
            ("BOM CATEGORY BREAKDOWN", categories, addon_names, category_letters),
        ):
            amounts = details.get(sku)
            if not amounts:
                continue
            numbers = [number for number, _ in amounts]
            for i, (name, letter) in enumerate(zip(names, letters)):
                add_matching(formulas, columns, name, n, row, sum(values[i] for _, values in amounts),
                             sum_ranges(sheet_name, letter, numbers))
        total = sum(get(name) or 0 for name in addon_names)
        rate = get("Adjustment Rate") or 0
        adjustment = total * rate
        before = cost + total + adjustment
        markup_percent = get("Final Markup Percent") or 0
        markup = before * markup_percent / 100
        exception = get("Final Price Exception Amount") or 0
        for name, value, formula in (
            ("Pricing Add-ons Total", total, f'SUM({ref("Assembly")}:{ref("Markup")})'),
            ("Adjustment Amount", adjustment, f'{ref("Pricing Add-ons Total")}*{ref("Adjustment Rate")}'),
            ("Before Final Markup", before, f'SUM({ref("Component / Purchase Cost")},{ref("Pricing Add-ons Total")},{ref("Adjustment Amount")})'),
            ("Final Markup Amount", markup, f'{ref("Before Final Markup")}*{ref("Final Markup Percent")}/100'),
            ("Final Reform SO Unit Price", before + markup + exception,
             f'SUM({ref("Before Final Markup")},{ref("Final Markup Amount")},{ref("Final Price Exception Amount")})'),
        ):
            add_matching(formulas, columns, name, n, row, value, formula)
        if get("Status") == "COMPLETE" and ref("Final Reform SO Unit Price") not in formulas:
            raise ValueError(f"{sku}: final price formula does not match the engine output")
    return formulas


def worksheet_paths(archive):
    book = ET.fromstring(archive.read("xl/workbook.xml"))
    relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    paths = {node.attrib["Id"]: node.attrib["Target"] for node in relationships}
    for sheet in book.find(XML + "sheets"):
        path = paths[sheet.attrib["{" + REL_NS + "}id"]]
        yield sheet.attrib["name"], path.lstrip("/") if path.startswith("/") else "xl/" + path


def add_price_formulas(path):
    path = Path(path)
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        comp, comp_rows, comp_cols = detail_formulas(book["BOM COMPONENT COSTS"], "components")
        cats, cat_rows, cat_cols = detail_formulas(book["BOM CATEGORY BREAKDOWN"], "categories")
        sale = sales_formulas(book["SO LINE PRICES"], comp_rows, cat_rows, comp_cols, cat_cols)
    finally:
        book.close()
    by_sheet = {"SO LINE PRICES": sale, "BOM COMPONENT COSTS": comp, "BOM CATEGORY BREAKDOWN": cats}
    ET.register_namespace("", MAIN_NS)
    ET.register_namespace("r", REL_NS)
    temporary = path.with_suffix(".formulas.tmp")
    try:
        with ZipFile(path) as original, ZipFile(temporary, "w") as updated:
            by_path = {member: by_sheet[name] for name, member in worksheet_paths(original) if name in by_sheet}
            for member in original.infolist():
                data = original.read(member.filename)
                formulas = by_path.get(member.filename)
                if formulas:
                    sheet = ET.fromstring(data)
                    count = 0
                    for cell in sheet.iter(XML + "c"):
                        formula = formulas.get(cell.attrib.get("r"))
                        if formula is not None:
                            if cell.find(XML + "v") is None or cell.find(XML + "f") is not None:
                                raise ValueError(f"Expected one cached numeric cell at {cell.attrib.get('r')}")
                            node = ET.Element(XML + "f")
                            node.text = formula
                            cell.insert(0, node)
                            count += 1
                    if count != len(formulas):
                        raise ValueError(f"Some formulas could not be written to {member.filename}")
                    data = ET.tostring(sheet, encoding="utf-8", xml_declaration=True)
                updated.writestr(member, data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return sum(len(formulas) for formulas in by_sheet.values())
