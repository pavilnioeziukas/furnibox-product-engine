"""Toggle the existing invoice delivery check without removing Odoo records."""

from urllib.parse import urlsplit

WIZARD = "sale.advance.payment.inv"
VIEW_NAMES = {
    WIZARD: "Furnibox #44 – Delivery quantity warning",
    "sale.order": "Furnibox #44 – Delivered quantity above ordered",
}
FIELD = "x_furnibox_delivery_warning"


def _read(client, model, domain, fields):
    return client.execute(
        model, "search_read", [domain],
        {"fields": fields, "limit": 3, "context": {"active_test": False, "lang": "en_US"}},
    )


def _configuration(client):
    url = urlsplit(client.config.url)
    if url.scheme != "https" or url.netloc != "odoo.furnibox.lt":
        raise ValueError("Reikalinga Furnibox produkcijos HTTPS jungtis.")
    views = []
    for model, name in VIEW_NAMES.items():
        records = _read(client, "ir.ui.view",
            [("name", "=", name), ("model", "=", model), ("mode", "=", "extension")],
            ["active", "arch_db", "inherit_id"])
        if len(records) != 1 or not records[0]["inherit_id"]:
            raise ValueError("Nerastas vienareikšmis #44 paveldėtas rodinys.")
        views.append(records[0])
    return views


def invoice_check_status(client):
    views = _configuration(client)
    active = {view["active"] for view in views}
    if len(active) > 1:
        return "Dalinai įjungta"
    return "Įdiegta" if True in active else "Išjungta"


def set_invoice_check(client, enabled):
    wizard, order = _configuration(client)
    if enabled:
        fields = _read(client, "ir.model.fields",
            [("model", "=", WIZARD), ("name", "=", FIELD)], ["compute"])
        actions = _read(client, "ir.actions.server",
            [("model_id.model", "=", WIZARD),
             ("name", "=", "Furnibox #44 – Tęsti sąskaitos kūrimą"),
             ("state", "=", "code")], ["id"])
        if (len(fields) != 1 or not fields[0]["compute"] or len(actions) != 1
                or FIELD not in wizard["arch_db"]
                or f'name="{actions[0]["id"]}"' not in wizard["arch_db"]
                or "decoration-danger" not in order["arch_db"]):
            raise ValueError("Trūksta #44 lauko, veiksmo arba rodinio konfigūracijos.")
    ids = [wizard["id"], order["id"]]
    if wizard["active"] != enabled or order["active"] != enabled:
        if not client.execute("ir.ui.view", "write", [ids, {"active": enabled}]):
            raise RuntimeError("Odoo nepatvirtino rodinių pakeitimo.")
    expected = "Įdiegta" if enabled else "Išjungta"
    if invoice_check_status(client) != expected:
        raise RuntimeError("Odoo rodinių būsena neatitinka pasirinkto veiksmo.")
    return expected
