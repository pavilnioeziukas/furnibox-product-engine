"""Trace the scenario export to source inputs and preserve the engine's cached result."""
from collections import Counter, defaultdict
import json
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter as col
from xml.etree import ElementTree as ET

from pricing_excel_formulas import XML, comparable, worksheet_paths

TARIFFS = ("Assembly", "Storage", "Packaging", "Put on pallet", "Other", "Markup")


def rows(sheet):
    data = iter(sheet.values)
    headers = next(data, ())
    return ((n, dict(zip(headers, row))) for n, row in enumerate(data, 2) if row[0] is not None)


def source_sheet(book, title, labels):
    sheet = book.create_sheet(title)
    sheet.append(labels)
    sheet.freeze_panes = "B2"
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="193D4B")
        sheet.column_dimensions[cell.column_letter].width = 23
    return sheet


def put(formulas, sheet, address, expression, expected):
    formulas[sheet][address] = (expression, expected)


def add_source_trace(path, tamara_path, reference_path, settings, fpack_limits):
    path = Path(path)
    book = load_workbook(path)
    original = load_workbook(path, read_only=True, data_only=True)
    reference = load_workbook(reference_path, read_only=True, data_only=True)
    tamara = load_workbook(tamara_path, read_only=True, data_only=True)
    formulas = defaultdict(dict)
    gaps = Counter()

    parameters = source_sheet(book, "Scenarijaus parametrai", ["Parametras", "Reiksme", "Saltinis"])
    for key in ("business", "cabinet_assembly", "storage", "fpack", "adjustment"):
        parameters.append([key, settings[key] / 100, "Sio paleidimo parametrai"])
        parameters.cell(parameters.max_row, 2).number_format = "0.00%"
    for label, amount in zip(("FPACK minimum", "FPACK maximum", "FPACK divisor"), fpack_limits):
        parameters.append([label, amount, "Product Engine FPACK taisykle"])
    parameters.column_dimensions["A"].width = 26
    parameters.column_dimensions["C"].width = 37
    prm = "'Scenarijaus parametrai'!$B$"

    purchase = source_sheet(book, "Tamaros pirkimo kainos",
                            ["SKU", "Furnibox pirkimo kaina", "Reform koeficientas", "Reform pirkimo kaina",
                             "Saltinio lapas", "Saltinio eilute", "Tiekimas", "Kainos saltinis"])
    purchase.column_dimensions["H"].width = 54
    matches = defaultdict(list)
    for sheet in tamara:
        for n, row in rows(sheet):
            sku = row.get("Internal Reference")
            amount = row.get("Furnibox (Tamara) Purchase Price")
            factor = row.get("Reform Markup Factor")
            price = row.get("Reform Purchase Price")
            if sku is None or not isinstance(amount, (int, float)):
                continue
            if factor is None and comparable(price, amount):
                factor = 1
            purchase.append([str(sku), amount, factor, price, sheet.title, n,
                             row.get("Vendor / Supply Source"), row.get("Price Source")])
            idx = purchase.max_row
            if isinstance(factor, (int, float)) and comparable(price, amount * factor):
                put(formulas, purchase.title, f"D{idx}", f"B{idx}*C{idx}", price)
                matches[str(sku).strip().casefold()].append((idx, price, row.get("Price Source")))

    used = source_sheet(book, "Taikytos vieneto kainos", ["SKU", "Vieneto kaina", "Kainos saltinis", "Atsekamumas"])
    used.column_dimensions["C"].width = 65
    used.column_dimensions["D"].width = 40
    used_keys = {}
    cabinet_parts = defaultdict(list)
    for n, row in rows(original["BOM COMPONENT COSTS"]):
        sku = str(row["Purchased Component SKU"])
        price = row["Purchase Unit Price"]
        source = row["Cost Source"]
        if not isinstance(price, (int, float)):
            continue
        key = (sku, price, source)
        if key not in used_keys:
            price_source, _, purchase_sku = str(source or "").partition(" / PURCHASE SKU ")
            candidates = [
                i for i, value, input_source in matches[(purchase_sku or sku).strip().casefold()]
                if input_source == price_source and comparable(price, value)
            ]
            if len(candidates) == 1:
                trace = "Tamaros pirkimo kainos"
            else:
                trace = "Variklio ivestis arba tarpinis rezultatas"
                gaps[(used.title, str(source or ""), trace)] += 1
            used.append([sku, price, source, trace])
            u = used_keys[key] = len(used_keys) + 2
            if trace == "Tamaros pirkimo kainos":
                put(formulas, used.title, f"B{u}", f"'Tamaros pirkimo kainos'!D{candidates[0]}", price)
        put(formulas, "BOM COMPONENT COSTS", f"G{n}", f"'Taikytos vieneto kainos'!B{used_keys[key]}", price)
        if str(source).casefold() == "cabinet part calculation":
            cabinet_parts[row["Top BOM SKU"], row["Level II SKU"]].append((n, row["Component Cost"]))
            cabinet_parts[row["Top BOM SKU"], None].append((n, row["Component Cost"]))

    def tariff_key(r):
        basis = str(r["Calculation Basis"] or "")
        kind = "FPACK" if basis.startswith("FPACK packing labour") else "standartinis" if basis in (
            "Category tariff sum", "Historical reference category tariffs"
        ) else basis
        category = r["Category ID"]
        if category == f'HISTORICAL-{r["Pricing Rule SKU"]}':
            category = None
        if r["Application Level"] == "NESTED COMPONENT":
            kind = "NESTED COMPONENT"
        return (r["Top SKU"], r["Application Level"], r["Pricing Rule SKU"],
                category, r["Category Name"], r["Multiplier"], kind)

    base = defaultdict(list)
    for n, row in rows(reference["BOM CATEGORY BREAKDOWN"]):
        base[tariff_key(row)].append((n, tuple(row[k] or 0 for k in TARIFFS)))
    historical_rates = {str(r["SKU"]): r.get("Adjustment Rate") for _, r in rows(reference["SO LINE PRICES"])}
    tariffs = source_sheet(book, "Baziniai V10 tarifai",
                            ["Gaminys", "BOM lygis", "Tarifo SKU", "V10 eilute", *TARIFFS])
    rate_rows = {}
    for n, row in rows(original["BOM CATEGORY BREAKDOWN"]):
        key = tariff_key(row)
        top, level, sku, category, name, multiplier, kind = key
        assembly = row["Assembly"] or 0
        if kind == "FPACK":
            entries = cabinet_parts[top, None if level == "LEVEL I BOM" else sku]
            qty = multiplier or 1
            labour = min(fpack_limits[1], max(fpack_limits[0],
                         sum(v for _, v in entries) / qty / fpack_limits[2])) * qty * (1 + settings["fpack"] / 100)
            if entries and comparable(assembly, labour):
                amounts = ",".join(f"'BOM COMPONENT COSTS'!H{i}" for i, _ in entries)
                put(formulas, "BOM CATEGORY BREAKDOWN", f"H{n}",
                    f"MIN({prm}8,MAX({prm}7,SUM({amounts})/G{n}/{prm}9))*G{n}*(1+{prm}5)", assembly)
            else:
                gaps[("BOM CATEGORY BREAKDOWN", "FPACK", "Nepavyko susieti pakavimo darbo bazes")] += 1
        for offset, field in enumerate(TARIFFS):
            if kind == "FPACK" and offset == 0:
                continue
            value = row[field] or 0
            parameter = "storage" if field == "Storage" else (
                "cabinet_assembly" if field == "Assembly" and str(category) == "12" else "business"
            )
            p = {"business": 2, "cabinet_assembly": 3, "storage": 4}[parameter]
            factor = 1 if level != "LEVEL I BOM" and row["Calculation Basis"] == "Historical reference category tariffs" else 1 + settings[parameter] / 100
            options = [(i, amounts) for i, amounts in base[key] if comparable(value, amounts[offset] * factor)]
            if options and multiplier:
                i, amounts = options[0]
                if i not in rate_rows:
                    tariffs.append([top, level, sku, i, *(amount / multiplier for amount in amounts)])
                    rate_rows[i] = len(rate_rows) + 2
                r = rate_rows[i]
                growth = f"*(1+{prm}{p})" if factor != 1 or row["Calculation Basis"] != "Historical reference category tariffs" or level == "LEVEL I BOM" else ""
                put(formulas, "BOM CATEGORY BREAKDOWN", f"{col(8+offset)}{n}",
                    f"'Baziniai V10 tarifai'!{col(5+offset)}{r}*G{n}{growth}", value)
            elif value:
                gaps[("BOM CATEGORY BREAKDOWN", field, "2027 tarifas neturi sutikrintos V10 bazes")] += 1
        if historical_rates.get(str(top)) and comparable(row["Adjustment Rate"], settings["adjustment"]/100):
            put(formulas, "BOM CATEGORY BREAKDOWN", f"O{n}", f"{prm}6", row["Adjustment Rate"])

    non_bom = {}
    for n, row in rows(original["NON-BOM RULES"]):
        non_bom[str(row["SKU"])] = (n, row)
        purchase_key = str(row["SKU"]).strip().casefold()
        if purchase_key in matches:
            choices = [i for i, v, _ in matches[purchase_key] if comparable(row["Purchase Price"], v)]
            if len(choices) == 1:
                put(formulas, "NON-BOM RULES", f"E{n}", f"'Tamaros pirkimo kainos'!D{choices[0]}", row["Purchase Price"])
        expected = sum(row[field] or 0 for field in ("Purchase Price","Pack Preparation","Storage","Bag","Sticker"))
        if comparable(row["Final Unit Price"], expected):
            put(formulas, "NON-BOM RULES", f"J{n}", f"SUM(E{n}:I{n})", expected)
    for n, row in rows(original["SO LINE PRICES"]):
        sku = str(row["SKU"])
        if historical_rates.get(sku) and comparable(row["Adjustment Rate"], settings["adjustment"]/100):
            put(formulas, "SO LINE PRICES", f"M{n}", f"{prm}6", row["Adjustment Rate"])
        if row["Position Type"] == "NON-BOM" and sku in non_bom:
            i, source = non_bom[sku]
            for address, expected, expression, field in (
                ("E", source["Purchase Price"], f"E{i}", "Component / Purchase Cost"),
                ("G", source["Storage"], f"G{i}", "Storage"),
                ("H", sum(source[k] or 0 for k in ("Pack Preparation","Bag","Sticker")),
                 f"F{i}+'NON-BOM RULES'!H{i}+'NON-BOM RULES'!I{i}", "Packaging"),
            ):
                if comparable(row[field], expected):
                    put(formulas, "SO LINE PRICES", f"{address}{n}", f"'NON-BOM RULES'!{expression}", expected)
        if row.get("Final Price Exception Source") and isinstance(row["Final Price Exception Amount"], (float,int)):
            price = row["Final Reform SO Unit Price"]
            exceptions = book["Patvirtintos kainu isimtys"] if "Patvirtintos kainu isimtys" in book.sheetnames else source_sheet(
                book, "Patvirtintos kainu isimtys", ["SKU", "Patvirtinta galutine kaina", "Saltinis"])
            exceptions.append([sku, price, row["Final Price Exception Source"]])
            put(formulas, "SO LINE PRICES", f"V{n}",
                f"'Patvirtintos kainu isimtys'!B{exceptions.max_row}-SUM(R{n},T{n})", row["Final Price Exception Amount"])

    calculator_path = path.with_name("Calculator_Settings.json")
    if calculator_path.is_file():
        calculator = source_sheet(book, "Skaiciuokliu nustatymai", ["Nustatymas", "Reiksme", "Saltinis"])
        calculator.column_dimensions["A"].width = 65

        def add_settings(value, prefix=""):
            if isinstance(value, dict):
                for key, child in value.items():
                    add_settings(child, f"{prefix}.{key}" if prefix else key)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    add_settings(child, f"{prefix}[{index}]")
            else:
                calculator.append([prefix, value, calculator_path.name])

        settings_snapshot = json.loads(calculator_path.read_text(encoding="utf-8"))
        add_settings(settings_snapshot)

        from cabinet_parts_price_v1 import CABINET_PARTS_PARAMETERS_PATH, parse_color, parse_dimensions
        from cabinet_parts_price_parameters import load_parameters
        from pricing_excel_calculators import add_calculators
        import price_calculators

        params = load_parameters(CABINET_PARTS_PARAMETERS_PATH)
        cabinet_config = {
            "BACK rate": params.back_rate_per_m2,
            "Processing rate": params.processing_rate_per_m2,
            "WW material rate": params.ww_material_rate_per_m2,
            "BB material rate": params.bb_material_rate_per_m2,
            "NO material rate": params.no_material_rate_per_m2,
            "Small part threshold": params.small_part_threshold_m2,
            "Small part surcharge": params.small_part_surcharge,
            "Furnix markup": params.furnix_markup_percent,
            "Output decimals": params.output_decimals,
        }
        cabinet_rows = {}
        for _, line in rows(original["BOM COMPONENT COSTS"]):
            if line["Cost Source"] == "CABINET PART CALCULATION":
                sku = str(line["Purchased Component SKU"])
                dimensions = parse_dimensions(sku)
                if dimensions is not None:
                    cabinet_rows[sku] = (sku, *([None] * 12),
                                         "BACK" if "BACK" in sku.upper() else "STANDARD",
                                         parse_color(sku), *dimensions)

        matched, unmatched = add_calculators(
            book, original, settings_snapshot, price_calculators.source("panel"),
            price_calculators.source("shelf"), cabinet_rows.values(), cabinet_config,
            price_calculators, comparable, source_sheet, put, formulas,
        )
        checks = source_sheet(book, "Detalių formulių patikra",
                              ["Skaičiuoklė arba šaltinis", "Susietos eilutės", "Dar nesusietos eilutės"])
        checks.column_dimensions["A"].width = 68
        for label, count in matched.items():
            checks.append([label, count, None])
        for label, count in unmatched.items():
            checks.append([label, None, count])
        if not unmatched:
            for gap in list(gaps):
                if gap[0] == used.title and (gap[1].startswith("CALCULATOR:") or gap[1] in (
                    "CABINET PART CALCULATION", "Historical shelf quote: U + R + S"
                )):
                    del gaps[gap]
    audit = source_sheet(book, "Atsekamumo patikra", ["Lapas", "Saltinis / dedamoji", "Ribojimas", "Skaicius"])
    audit.column_dimensions["B"].width = 63
    audit.column_dimensions["C"].width = 56
    for (sheet, label, reason), count in gaps.most_common():
        audit.append([sheet, label, reason, count])
    for sh in (purchase, used, tariffs, audit):
        sh.auto_filter.ref = sh.dimensions
    cached = defaultdict(dict)
    for sh in original:
        original_formulas = book[sh.title]
        for row in sh.iter_rows():
            for cell in row:
                if cell.value is not None and original_formulas.cell(cell.row, cell.column).data_type == "f":
                    cached[sh.title][cell.coordinate] = cell.value
    for title, changes in formulas.items():
        for address, (expression, value) in changes.items():
            book[title][address] = "=" + expression
            cached[title][address] = value
    for w in (original, reference, tamara):
        w.close()
    temp = path.with_suffix(".source-trace.xlsx")
    final = path.with_suffix(".source-trace-cached.xlsx")
    try:
        book.save(temp)
        book.close()
        with ZipFile(temp) as zin, ZipFile(final, "w") as zout:
            mapped = {member: cached[title] for title, member in worksheet_paths(zin) if title in cached}
            for member in zin.infolist():
                data = zin.read(member.filename)
                if member.filename in mapped:
                    xml = ET.fromstring(data)
                    values = mapped[member.filename]
                    for cell in xml.iter(XML + "c"):
                        address = cell.get("r")
                        if address in values and values[address] is not None:
                            node = cell.find(XML + "v")
                            if node is None:
                                node = ET.SubElement(cell, XML + "v")
                            node.text = repr(values[address])
                    data = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
                zout.writestr(member, data)
        final.replace(path)
    finally:
        temp.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
    return sum(len(x) for x in formulas.values()), sum(gaps.values())



