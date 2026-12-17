"""Authenticated, read-only Furnibox analytics."""
import http.client
import os
from urllib.parse import quote

from flask import Blueprint, Response, abort, current_app, jsonify, redirect, request, session, url_for
from odoo_tools import OdooClient


analytics = Blueprint("analytics", __name__)
BUNDLE_HOST = "furnibox-analytics-preview.railway.internal"
MODELS = frozenset({
    "account.move", "hr.employee", "mrp.bom", "mrp.bom.line", "mrp.production",
    "mrp.routing.workcenter", "mrp.workcenter.productivity", "mrp.workorder",
    "product.product", "product.supplierinfo", "res.partner", "res.users", "sale.order",
    "sale.order.line", "stock.move", "stock.move.line", "stock.picking", "stock.quant", "stock.warehouse",
})
METHODS = frozenset({"search_read", "read_group"})
OPTIONS = frozenset({"fields", "groupby", "lazy", "limit", "offset", "order", "orderby"})
PAGE_SIZE = 1000
MAX_ROWS = 100_000


class AnalyticsOdooClient(OdooClient):
    ALLOWED_METHODS = METHODS


def configure_analytics(app, odoo_config, auth_enabled):
    app.extensions["furnibox_analytics"] = (odoo_config, auth_enabled)


@analytics.before_request
def require_analytics_login():
    _, auth_enabled = current_app.extensions["furnibox_analytics"]
    if not auth_enabled():
        abort(503)
    if session.get("authenticated"):
        return None
    if request.endpoint == "analytics.read":
        return jsonify(error="Authentication required."), 401
    return redirect(url_for("login", next=request.path))


@analytics.after_request
def prevent_shared_caching(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@analytics.get("/analytics", defaults={"page": ""})
@analytics.get("/analytics/<path:page>")
def dashboard(page):
    return bundle_file("index.html")


@analytics.get("/analytics-assets/<path:asset>")
def assets(asset):
    return bundle_file(asset)


def bundle_file(asset):
    token = os.getenv("FURNIBOX_ANALYTICS_BUNDLE_TOKEN", "")
    if not token:
        abort(503)
    connection = http.client.HTTPConnection(BUNDLE_HOST, 8080, timeout=8)
    try:
        connection.request("GET", "/analytics-dist-internal/" + quote(asset), headers={
            "X-Analytics-Bundle-Token": token,
        })
        result = connection.getresponse()
        if result.status == 404:
            abort(404)
        if result.status != 200:
            abort(502)
        return Response(result.read(), content_type=result.getheader("Content-Type"))
    except (OSError, http.client.HTTPException):
        current_app.logger.exception("Could not load analytics bundle")
        abort(502)
    finally:
        connection.close()


def read_records(client, model, domain, options):
    offset = options.pop("offset", None)
    limit = options.pop("limit", None)
    if offset is not None:
        return client.execute(model, "search_read", [domain], {
            **options, "limit": limit or PAGE_SIZE, "offset": offset,
            "order": options.get("order") or "id asc",
        })

    options.setdefault("order", "id asc")
    rows = []
    while len(rows) < MAX_ROWS:
        page = client.execute(model, "search_read", [domain], {
            **options, "limit": PAGE_SIZE, "offset": len(rows),
        })
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
    raise ValueError("Analytics pagination limit exceeded")


@analytics.post("/analytics-api/read")
def read():
    request.max_content_length = 512_000
    query = request.get_json(silent=True)
    if not isinstance(query, dict):
        return jsonify(error="Invalid analytics query."), 400
    model, method, args, options = (query.get(key) for key in ("model", "method", "args", "kwargs"))
    if (
        not isinstance(model, str) or model not in MODELS
        or not isinstance(method, str) or method not in METHODS
        or not isinstance(args, list) or len(args) != 1 or not isinstance(args[0], list)
        or not isinstance(options, dict) or options.keys() - OPTIONS
        or not isinstance(options.get("fields"), list) or not options["fields"]
    ):
        return jsonify(error="Invalid analytics query."), 400
    if model == "res.users" and options["fields"] != ["id", "name"]:
        return jsonify(error="Invalid user fields."), 400
    if model == "product.product" and (method != "search_read" or options["fields"] != ["id", "categ_id"]):
        return jsonify(error="Invalid product fields."), 400
    for key, ceiling in (("limit", 10_000), ("offset", MAX_ROWS)):
        if key in options and (type(options[key]) is not int or not 0 <= options[key] <= ceiling):
            return jsonify(error="Invalid pagination."), 400
    odoo_config, _ = current_app.extensions["furnibox_analytics"]
    client_options = {**options, "context": {"tz": "Europe/Vilnius"}}
    try:
        client = AnalyticsOdooClient(odoo_config())
        if method == "search_read":
            result = read_records(client, model, args[0], client_options)
        else:
            result = client.execute(model, method, args, client_options)
        return jsonify(result=result)
    except Exception as exc:
        current_app.logger.warning("Analytics Odoo request failed (%s.%s, %s)", model, method, type(exc).__name__)
        return jsonify(error="Odoo data could not be loaded."), 502
