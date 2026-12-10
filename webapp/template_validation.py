"""Read and validate the shape of the Furnibox product template."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


PRODUCTS = "1. Produktai"
BOMS = "BOM"
OPERATIONS = "Operacijos"
NUMBERED_SHEETS = {BOMS: "2. BOM", OPERATIONS: "3. Operacijos"}
CODE = "Internal Reference"
PARENT = "Gaminio Internal Reference"
COMPONENT = "Komponento Internal Reference"
SCHEMA = {
    PRODUCTS: (CODE, "Name", "Kategorija", "Route", "Purchase Group",
               "Tiekėjas", "Pirkimo kaina", "Pirkimo terminas (d.)"),
    BOMS: (PARENT, "BOM tipas", "BOM bazinis kiekis", COMPONENT, "Kiekis", "Subrangovas"),
    OPERATIONS: (PARENT, "Eilė", "Operacija", "Darbo centras", "Trukmė (min.)"),
}
REQUIRED = {
    PRODUCTS: (CODE, "Name", "Kategorija"),
    BOMS: (PARENT, "BOM tipas", COMPONENT),
    OPERATIONS: (PARENT, "Operacija", "Darbo centras"),
}


def clean(value):
    return value.strip() if isinstance(value, str) else value


def blank(value):
    return value is None or value == ""


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def add_issue(issues, sheet, row, field, code, message):
    issues.append(dict(sheet=sheet, row=row, field=field, code=code, message=message))


def read_template(source):
    rows = {name: [] for name in SCHEMA}
    issues = []
    try:
        workbook = load_workbook(source, read_only=True, data_only=True)
    except (InvalidFileException, BadZipFile, ParseError, KeyError, ValueError):
        add_issue(issues, "", None, "Failas", "", "Įkelkite galiojantį Excel .xlsx failą.")
        return rows, issues

    try:
        for name, fields in SCHEMA.items():
            numbered = NUMBERED_SHEETS.get(name, name)
            candidates = [title for title in dict.fromkeys((numbered, name)) if title in workbook]
            if len(candidates) != 1:
                message = ("Palikite tik vieną šio tipo lapą." if candidates
                           else "Pridėkite šį šablono lapą.")
                add_issue(issues, numbered, None, "Lapas", "", message)
                continue
            actual_name = candidates[0]
            sheet_rows = workbook[actual_name].iter_rows(values_only=True)
            headers = tuple(map(clean, next(sheet_rows, ())))
            ambiguous = [field for field in fields if headers.count(field) != 1]
            if ambiguous:
                for field in ambiguous:
                    add_issue(issues, actual_name, 1, field, "", "Įrašykite šią antraštę vieną kartą.")
                continue
            columns = {field: headers.index(field) for field in fields}
            seen_products = set()
            bom_header = {}
            for row, values in enumerate(sheet_rows, 2):
                fields_by_name = {
                    field: clean(values[index]) if index < len(values) else None
                    for field, index in columns.items()
                }
                if all(blank(value) for value in fields_by_name.values()):
                    bom_header.clear()
                    continue
                if name == BOMS:
                    parent = fields_by_name[PARENT]
                    if not blank(parent) and parent != bom_header.get(PARENT):
                        bom_header = {field: fields_by_name[field] for field in
                                      (PARENT, "BOM tipas", "BOM bazinis kiekis", "Subrangovas")}
                        if blank(bom_header["BOM bazinis kiekis"]):
                            bom_header["BOM bazinis kiekis"] = 1
                    for field, value in bom_header.items():
                        if blank(fields_by_name[field]):
                            fields_by_name[field] = value
                if name == PRODUCTS and not blank(fields_by_name[CODE]):
                    signature = tuple(None if blank(value) else value for value in fields_by_name.values())
                    if signature in seen_products:
                        continue
                    seen_products.add(signature)
                rows[name].append((row, fields_by_name))
    finally:
        workbook.close()
    return rows, issues


def validate_rows(rows, issues):
    product_codes = Counter(
        str(values[CODE]) for _, values in rows[PRODUCTS] if not blank(values[CODE])
    )
    bom_parents = {
        str(values[PARENT]) for _, values in rows[BOMS] if not blank(values[PARENT])
    }

    for sheet, entries in rows.items():
        for row, values in entries:
            raw_code = values[CODE if sheet == PRODUCTS else PARENT]
            code = "" if blank(raw_code) else str(raw_code)

            def issue(field, message):
                add_issue(issues, sheet, row, field, code, message)

            for field in REQUIRED[sheet]:
                if blank(values[field]):
                    issue(field, "Užpildykite lauką.")

            if sheet == PRODUCTS:
                if code and product_codes[code] > 1:
                    issue(CODE, "Tas pats kodas turi skirtingus duomenis. Suvienodinkite duomenis arba įrašykite unikalų kodą.")
                routes = str(values["Route"] or "").split("+")
                if "Buy" in {route.strip() for route in routes}:
                    if blank(values["Tiekėjas"]):
                        issue("Tiekėjas", "Nurodykite tiekėją maršrutui Buy.")
                    for field in ("Pirkimo kaina", "Pirkimo terminas (d.)"):
                        if blank(values[field]):
                            continue
                        amount = number(values[field])
                        if amount is None or amount < 0:
                            issue(field, "Įveskite skaičių, ne mažesnį už nulį.")
                        elif field == "Pirkimo terminas (d.)" and amount != int(amount):
                            issue(field, "Įveskite sveiką dienų skaičių.")
            elif sheet == BOMS:
                bom_type = values["BOM tipas"]
                if not blank(bom_type) and bom_type not in ("Gamyba", "KIT", "Subranga"):
                    issue("BOM tipas", "Pasirinkite Gamyba, KIT arba Subranga.")
                if bom_type == "Subranga" and blank(values["Subrangovas"]):
                    issue("Subrangovas", "Nurodykite subrangovą.")
                for field in ("BOM bazinis kiekis", "Kiekis"):
                    if field == "BOM bazinis kiekis" and blank(values[field]):
                        values[field] = 1
                    amount = number(values[field])
                    if amount is None or amount <= 0:
                        issue(field, "Įveskite didesnį už nulį kiekį.")
            else:
                if code and code not in bom_parents:
                    issue(PARENT, "Nurodykite gaminio kodą iš šio failo BOM lapo.")
                duration = number(values["Trukmė (min.)"])
                if duration is None or duration <= 0:
                    issue("Trukmė (min.)", "Įveskite teigiamą trukmę minutėmis.")
    return issues
