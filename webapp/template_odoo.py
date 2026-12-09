"""Compare template rows with Furnibox using the read-only Odoo client."""
import os
from collections import defaultdict
from urllib.parse import urlparse

from odoo_tools import OdooClient, OdooConnectionError

from webapp.template_validation import (
    BOMS, CODE, COMPONENT, OPERATIONS, PARENT, PRODUCTS, add_issue, blank,
)


HOST = "odoo.furnibox.lt"
ROUTE_OPTIONS = {frozenset(option) for option in (
    ("Buy",), ("Manufacture",), ("MTO",), ("Buy", "MTO"),
    ("Manufacture", "MTO"), ("Resupply Subcontractor",),
    ("Buy", "Resupply Subcontractor"), ("Buy", "MTO", "Resupply Subcontractor"),
)}


def _key(value):
    return "" if blank(value) else str(value)


def _records(client, model, field, values, fields, include_archived=False):
    found = defaultdict(list)
    values = sorted(set(map(_key, values)) - {""})
    for start in range(0, len(values), 200):
        result = client.execute(
            model, "search_read", [[(field, "in", values[start:start + 200])]],
            {"fields": list(dict.fromkeys([field, *fields])),
             "context": {"active_test": not include_archived, "lang": "en_US"}},
        )
        for record in result:
            found[str(record[field])].append(record)
    return found


def _link(model, record_id):
    return f"https://{HOST}/web#id={int(record_id)}&model={model}&view_type=form"


def _routes(value):
    return [part.strip() for part in _key(value).split("+") if part.strip()]


def _route_records(client, labels):
    labels = set(labels)
    mto_name = "Replenish on Order (MTO)"
    names = labels | {mto_name} if "MTO" in labels else labels
    records = _records(client, "stock.route", "name", names, [])
    if "MTO" in labels and not records.get("MTO"):
        records["MTO"] = records.get(mto_name, [])
    return records


def _purchase_groups(client, labels):
    if not any(map(_key, labels)):
        return {}, True
    configured_field = os.getenv("FURNIBOX_PURCHASE_GROUP_FIELD", "purchase_grouping_id").strip()
    fields = client.execute(
        "product.template", "fields_get", [([configured_field] if configured_field else [])],
        {"attributes": ["string", "type", "relation", "selection"],
         "context": {"lang": "en_US"}},
    )
    candidates = [
        value for key, value in fields.items()
        if key == configured_field or (not configured_field and
            " ".join(value.get("string", "").lower().split()) == "purchase group")
    ]
    if len(candidates) != 1:
        return {}, False
    field = candidates[0]
    if field.get("type") == "selection":
        result = defaultdict(list)
        for key, label in field.get("selection", []):
            for name in {key, label}:
                result[name].append(key)
        return result, True
    if field.get("type") in {"many2one", "many2many"} and field.get("relation"):
        return _records(client, field["relation"], "name", labels, []), True
    return {}, False


def compare_template(config, rows, issues):
    url = urlparse(config.url)
    if url.scheme != "https" or url.netloc != HOST or url.path not in ("", "/"):
        raise ValueError("Invalid production Odoo URL")
    return compare_rows(OdooClient(config), rows, issues)


def compare_rows(client, rows, issues):
    products, boms, operations = (rows[name] for name in (PRODUCTS, BOMS, OPERATIONS))
    codes = defaultdict(list)
    for row, values in products:
        if not blank(values[CODE]):
            codes[_key(values[CODE])].append(row)
    variants = _records(
        client, "product.product", "default_code",
        [*codes, *(v[field] for _, v in boms for field in (PARENT, COMPONENT))],
        ["active", "display_name", "product_tmpl_id"], include_archived=True,
    )
    categories = _records(client, "product.category", "complete_name",
                          [v["Kategorija"] for _, v in products], [])
    routes = _route_records(client, [r for _, v in products for r in _routes(v["Route"])])
    partners = _records(client, "res.partner", "name", [
        *(v["Tiekėjas"] for _, v in products if "Buy" in _routes(v["Route"])),
        *(v["Subrangovas"] for _, v in boms if v["BOM tipas"] == "Subranga"),
    ], [])
    centers = _records(client, "mrp.workcenter", "name",
                       [v["Darbo centras"] for _, v in operations], [])
    try:
        groups, groups_ready = _purchase_groups(client, [v["Purchase Group"] for _, v in products])
    except OdooConnectionError:
        groups, groups_ready = {}, False

    def unique(sheet, row, field, code, value, records):
        if not blank(value) and len(records.get(_key(value), ())) != 1:
            add_issue(issues, sheet, row, field, code,
                      "Nurodykite reikšmę, kuri Odoo randama vienareikšmiškai.")

    statuses = []
    for row, values in products:
        code = _key(values[CODE])
        if code:
            matches = variants.get(code, [])
            state = ("Keli Odoo įrašai" if len(matches) > 1 else
                     ("Esamas" if matches[0]["active"] else "Archyvuotas") if matches else
                     "Dublikatas faile" if len(codes[code]) > 1 else "Naujas")
            links = [(v["display_name"], _link("product.product", v["id"])) for v in matches]
            statuses.append((row, code, state, links))
            if state not in {"Naujas", "Dublikatas faile"}:
                add_issue(issues, PRODUCTS, row, CODE, code, {
                    "Keli Odoo įrašai": "Išspręskite kodo konfliktą Odoo.",
                    "Archyvuotas": "Patikrinkite archyvuotą kortelę ir pasirinkite, ar ją atkurti.",
                    "Esamas": "Peržiūrėkite esamą kortelę ir pašalinkite ją iš naujų produktų sąrašo.",
                }[state])
        unique(PRODUCTS, row, "Kategorija", code, values["Kategorija"], categories)
        if groups_ready:
            unique(PRODUCTS, row, "Purchase Group", code, values["Purchase Group"], groups)
        else:
            add_issue(issues, PRODUCTS, row, "Purchase Group", code,
                      "Sutikrinkite pirkimo grupės lauko nustatymą. Odoo patikra nebaigta.")
        selected_routes = _routes(values["Route"])
        if not blank(values["Route"]) and (
            frozenset(selected_routes) not in ROUTE_OPTIONS
            or len(selected_routes) != len(set(selected_routes))
            or any(not part.strip() for part in _key(values["Route"]).split("+"))
        ):
            add_issue(issues, PRODUCTS, row, "Route", code,
                      "Pasirinkite vieną iš šablone leidžiamų maršrutų derinių.")
        for route in selected_routes:
            if len(routes.get(route, ())) != 1:
                add_issue(issues, PRODUCTS, row, "Route", code,
                          f"Pataisykite maršrutą „{route}“ – Odoo jis nerastas vienareikšmiškai.")
        if "Buy" in _routes(values["Route"]):
            unique(PRODUCTS, row, "Tiekėjas", code, values["Tiekėjas"], partners)

    existing = {}
    for row, values in boms:
        parent = _key(values[PARENT])
        for field in (PARENT, COMPONENT):
            code = _key(values[field])
            matches = variants.get(code, ())
            if code and not (len(matches) == 1 and matches[0]["active"]
                             or not matches and len(codes.get(code, ())) == 1):
                add_issue(issues, BOMS, row, field, parent,
                          f"Patikslinkite kodą „{code}“: reikia vieno aktyvaus Odoo produkto "
                          "arba vieno naujo produkto faile.")
        if values["BOM tipas"] == "Subranga":
            unique(BOMS, row, "Subrangovas", parent, values["Subrangovas"], partners)
        if parent in existing:
            continue
        existing[parent] = []
        matches = variants.get(parent, ())
        if len(matches) == 1:
            variant = matches[0]
            template_id = variant["product_tmpl_id"][0]
            records = client.execute("mrp.bom", "search_read", [[
                ("product_tmpl_id", "=", template_id), "|",
                ("product_id", "=", False), ("product_id", "=", variant["id"]),
            ]], {"fields": ["display_name"], "context": {"active_test": False}})
            existing[parent] = [
                (record["display_name"], _link("mrp.bom", record["id"])) for record in records
            ]

    for row, values in operations:
        unique(OPERATIONS, row, "Darbo centras", _key(values[PARENT]),
               values["Darbo centras"], centers)

    return statuses, {code: links for code, links in existing.items() if links}, groups_ready
