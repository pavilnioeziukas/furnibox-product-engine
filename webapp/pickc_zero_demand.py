"""Manage Furnibox #41 as an Odoo 17 automation rule."""
from ast import literal_eval
from urllib.parse import urlparse

from odoo_tools.bootstraps.sale_delivered_manual import BootstrapError, WRITE_CONFIRMATION


NAME = "Furnibox #41 · Cancel PICKC move when Demand becomes zero"
HOSTS = {"stage": "stageodoo.furnibox.lt", "production": "odoo.furnibox.lt"}
MODEL = "base.automation"
OPEN_STATES = ["waiting", "confirmed", "partially_available", "assigned"]
SCOPE = [
    ("picking_id.name", "=like", "WH/PICKC/%"),
    ("state", "in", OPEN_STATES),
    ("picked", "=", False),
]
PRE_DOMAIN = SCOPE + [("product_uom_qty", ">", 0)]
POST_DOMAIN = SCOPE + [("product_uom_qty", "=", 0)]

ACTION_CODE = """for move in records or record:
    if not move.picking_id.name or not move.picking_id.name.startswith('WH/PICKC/'):
        continue
    if move.state not in ('waiting', 'confirmed', 'partially_available', 'assigned'):
        continue
    if move.picked or move.product_uom_qty != 0:
        continue
    # Keep downstream PACK moves out of the cancellation cascade.
    if move.propagate_cancel:
        move.write({'propagate_cancel': False})
    move._action_cancel()
"""


def _check_target(client, environment):
    target = urlparse(client.config.url)
    if target.scheme != "https" or target.hostname != HOSTS[environment]:
        raise BootstrapError("Odoo URL does not match the selected Furnibox environment.")


def _rule(client):
    rules = client.execute(
        MODEL, "search_read", [[("name", "=", NAME)]],
        {"context": {"active_test": False}, "limit": 2, "fields": [
            "active", "model_id", "trigger", "trigger_field_ids",
            "filter_pre_domain", "filter_domain", "action_server_ids",
        ]},
    )
    if not rules:
        return None
    if len(rules) != 1:
        raise BootstrapError("Found more than one #41 rule. Review the rules in Odoo.")
    rule = rules[0]
    if len(rule["action_server_ids"]) != 1:
        raise BootstrapError("The #41 rule has unexpected actions. Review it in Odoo.")
    action = client.execute(
        "ir.actions.server", "read", [rule["action_server_ids"]],
        {"fields": ["state", "code", "model_id", "binding_model_id"]},
    )
    if (
        not action or action[0]["state"] != "code"
        or (action[0]["code"] or "").strip() != ACTION_CODE.strip()
        or action[0]["model_id"] != rule["model_id"]
        or action[0]["binding_model_id"]
    ):
        raise BootstrapError("The #41 rule does not match the tested Furnibox action.")
    return rule


def _ids(client):
    model_ids = client.execute("ir.model", "search", [[("model", "=", "stock.move")]])
    if len(model_ids) != 1:
        raise BootstrapError("Could not identify the Odoo Stock Move model.")
    field_ids = client.execute("ir.model.fields", "search", [[
        ("model_id", "=", model_ids[0]), ("name", "=", "product_uom_qty"),
    ]])
    if len(field_ids) != 1:
        raise BootstrapError("Could not identify the Demand field.")
    return model_ids[0], field_ids[0]


def _matches(rule, model_id, field_id):
    try:
        return (
            rule["model_id"][0] == model_id
            and rule["trigger"] == "on_write"
            and rule["trigger_field_ids"] == [field_id]
            and literal_eval(rule["filter_pre_domain"]) == PRE_DOMAIN
            and literal_eval(rule["filter_domain"]) == POST_DOMAIN
        )
    except (ValueError, SyntaxError, TypeError, IndexError):
        return False


def status(client, environment):
    _check_target(client, environment)
    rule = _rule(client)
    if not rule:
        return {"state": "not_installed"}
    if not rule["active"]:
        return {"state": "not_installed", "detail": "Taisyklė archyvuota."}
    if not _matches(rule, *_ids(client)):
        return {"state": "modified", "detail": "Aktyvi ankstesnė taisyklės konfigūracija."}
    return {"state": "installed", "action_id": rule["id"]}


def install(client, confirmation, environment):
    if confirmation != WRITE_CONFIRMATION:
        raise BootstrapError("Odoo writes require explicit confirmation.")
    _check_target(client, environment)
    rule = _rule(client)
    model_id, field_id = _ids(client)
    values = {
        "name": NAME,
        "model_id": model_id,
        "trigger": "on_write",
        "trigger_field_ids": [(6, 0, [field_id])],
        "filter_pre_domain": repr(PRE_DOMAIN),
        "filter_domain": repr(POST_DOMAIN),
        "active": True,
    }
    if rule:
        if rule["model_id"][0] != model_id:
            raise BootstrapError("The existing #41 rule targets another model.")
        if not rule["active"] or not _matches(rule, model_id, field_id):
            client.execute(MODEL, "write", [[rule["id"]], values])
        return rule["id"]
    values["action_server_ids"] = [(0, 0, {
        "name": NAME, "state": "code", "model_id": model_id, "code": ACTION_CODE,
    })]
    return client.execute(MODEL, "create", [values])


def uninstall(client, confirmation, environment):
    if confirmation != WRITE_CONFIRMATION:
        raise BootstrapError("Odoo writes require explicit confirmation.")
    _check_target(client, environment)
    rule = _rule(client)
    if not rule or not rule["active"]:
        return False
    if rule["model_id"][0] != _ids(client)[0]:
        raise BootstrapError("The existing #41 rule targets another model.")
    client.execute(MODEL, "write", [[rule["id"]], {"active": False}])
    return True
