"""User-facing catalogue of business reports."""
from flask import Blueprint, current_app, render_template

reports = Blueprint('reports', __name__)

# Based on the Furnibox Operations Intelligence navigation and live report routes.
HELLOLEO_REPORTS = [
    ("Užsakymai ir pristatymas", [
        ("Order Fulfillment", "/order-fulfillment"),
        ("Fulfillment Analytics", "/order-fulfillment-analytics"),
        ("On-Time Delivery", "/on-time-delivery"),
        ("Received Orders", "/received-orders"),
        ("Order Buffer Board", "/order-buffer-board"),
    ]),
    ("Sandėlis", [
        ("Sorting Report", "/sorting"),
        ("Inventory by Supplier", "/inventory-supplier"),
        ("Inventory Aging", "/inventory-aging"),
    ]),
    ("Gamyba ir našumas", [
        ("Employee Productivity", "/employee-productivity"),
        ("Productivity by Operation", "/employee-productivity-operations"),
        ("Workload Analysis", "/employee-revenue"),
        ("Work Center Analytics", "/workcenter-analytics"),
    ]),
]

# Link to existing screens and action forms; opening the catalogue never starts a job.
CATALOGUE = [
    ('Pardavimai', [
        ('Cabinet ir shelf kiekiai', 'Patvirtintų SO ir sąskaitų kiekiai, atėmus kreditines. Spintelės pagal tipus.', 'sales_quantities.index', None, 'Peržiūra'),
        ('SO tiekimo būklė', 'Konkretaus SO gamybos poreikis ir detalių vieta tiekimo grandinėje.', 'index', 'so_supply_status', 'Generuojama ataskaita'),
        ('SO komponentų rezervacijos', 'Gamybos komponentų poreikis, rezervuoti kiekiai ir trūkumai pagal SO.', 'index', 'so_reservation_audit', 'Generuojama ataskaita'),
    ]),
    ('Pirkimai ir kainos', [
        ('Paskutinės pirkimo kainos', 'Paskutinių faktinių pirkimo kainų failas Last_Purchase_Prices.xlsx.', 'index', 'purchase_prices', 'Generuojama ataskaita'),
    ]),
    ('Sandėlis ir tiekimas', [
        ('SKU likučiai pagal lokaciją', 'Likučiai WH/Stock ir C/Stock bei paskutiniai faktiniai pirkimų gavimai.', 'index', 'stock_by_location', 'Generuojama ataskaita'),
        ('Tiekimo grandinių auditas', 'Vidinių perkėlimų būklė, aktyvūs MO su išrašytais SO ir WH/Input-Custom likučiai.', 'index', 'odoo_supply_chain_audit', 'Generuojama ataskaita'),
    ]),
    ('Gamyba ir produktai', [
        ('Reform versijų pakeitimai', 'Nauji ir pašalinti SKU, komponentai, kiekiai ir laukų reikšmės. Dviejų įkeltų failų palyginimas ir Excel ataskaita.', 'reform_versions.index', None, 'Versijų palyginimas'),
        ('Gamybos komponentų sunaudojimas', 'Užbaigtų MO planuoti, faktiškai sunaudoti ir trūkstami komponentų kiekiai.', 'index', 'mo_component_consumption_audit', 'Generuojama ataskaita'),
        ('Produktų ir BOM aktualumas', 'Likučiai, aktyvūs dokumentai, BOM priklausomybės ir archyvavimo kandidatai.', 'index', 'product_lifecycle_audit', 'Generuojama ataskaita'),
        ('BOM archyvavimo blokatoriai', 'Susijusios SO eilutės ir archyvavimo kliūtys pagal BOM arba produktą.', 'index', 'bom_archive_blockers', 'Generuojama ataskaita'),
    ]),
]


@reports.get('/reports')
def index():
    actions = current_app.config.get('REPORT_ACTIONS', {})
    groups = []
    for title, entries in CATALOGUE:
        cards = [dict(title=name, description=description, endpoint=endpoint,
                      action=action, kind=kind)
                 for name, description, endpoint, action, kind in entries
                 if not action or action in actions]
        if cards:
            groups.append(dict(title=title, cards=cards))
    return render_template('reports.html', groups=groups, helloleo_reports=HELLOLEO_REPORTS)
