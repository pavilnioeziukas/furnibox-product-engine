"""Independent, immutable Pivot-to-Pivot comparisons. No Odoo or proposal writes."""
import hashlib
import json
import io
import math
import secrets
from decimal import Decimal, InvalidOperation

from flask import abort, flash, redirect, render_template, request, send_file, url_for, has_request_context
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from webapp.reform_workspace import reform, db, owner, now, pack, unpack, baseline, admin
from webapp.reform_excel import LIMIT, read_book
from webapp.reform_pivot import ALIASES, NAME, HEADERS


# Approved component allocation from Furnibox_Tamara_52(1).xlsx.
# Rows are keyed by exact parent SKU, and amounts are per one finished item.
SHELF_PAIR_PROFILES = {
    'USB-C-CAB01-SLF303': ['USB-PACK-CAB01-SLF303-PP', {'USB-PACK-CAB01-SLF303-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-573x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF304': ['USB-PACK-CAB01-SLF304-PP', {'USB-PACK-CAB01-SLF304-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-725x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF305': ['USB-PACK-CAB01-SLF305-PP', {'USB-PACK-CAB01-SLF305-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-877x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF801': ['USB-PACK-CAB01-SLF801-PP', {'USB-PACK-CAB01-SLF801-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MS': '1'}, {'US-SREW-SHELF-LED-344x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF802': ['USB-PACK-CAB01-SLF802-PP', {'USB-PACK-CAB01-SLF802-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MS': '1'}, {'US-SREW-SHELF-LED-420x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF803': ['USB-PACK-CAB01-SLF803-PP', {'USB-PACK-CAB01-SLF803-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LED-573x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF804': ['USB-PACK-CAB01-SLF804-PP', {'USB-PACK-CAB01-SLF804-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LED-725x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF805': ['USB-PACK-CAB01-SLF805-PP', {'USB-PACK-CAB01-SLF805-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LED-877x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF810': ['USB-PACK-CAB01-SLF810-PP', {'USB-PACK-CAB01-SLF810-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MS': '1'}, {'US-SREW-SHELF-LED-344x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF811': ['USB-PACK-CAB01-SLF811-PP', {'USB-PACK-CAB01-SLF811-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MS': '1'}, {'US-SREW-SHELF-LED-420x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF812': ['USB-PACK-CAB01-SLF812-PP', {'USB-PACK-CAB01-SLF812-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LED-573x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF813': ['USB-PACK-CAB01-SLF813-PP', {'USB-PACK-CAB01-SLF813-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LED-725x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF814': ['USB-PACK-CAB01-SLF814-PP', {'USB-PACK-CAB01-SLF814-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LED-877x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF822': ['USB-PACK-CAB01-SLF822-PP', {'USB-PACK-CAB01-SLF822-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LEDROD-573x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF823': ['USB-PACK-CAB01-SLF823-PP', {'USB-PACK-CAB01-SLF823-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LEDROD-725x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF824': ['USB-PACK-CAB01-SLF824-PP', {'USB-PACK-CAB01-SLF824-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LEDROD-877x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF825': ['USB-PACK-CAB01-SLF825-PP', {'USB-PACK-CAB01-SLF825-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-495-MS': '1'}, {'US-SREW-SHELF-LED-496x339-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB01-SLF826': ['USB-PACK-CAB01-SLF826-PP', {'USB-PACK-CAB01-SLF826-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-495-MS': '1'}, {'US-SREW-SHELF-LED-496x574-WW': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF303': ['USB-PACK-CAB02-SLF303-PP', {'USB-PACK-CAB02-SLF303-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-573x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF304': ['USB-PACK-CAB02-SLF304-PP', {'USB-PACK-CAB02-SLF304-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-725x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF305': ['USB-PACK-CAB02-SLF305-PP', {'USB-PACK-CAB02-SLF305-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-877x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF801': ['USB-PACK-CAB02-SLF801-PP', {'USB-PACK-CAB02-SLF801-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MB': '1'}, {'US-SREW-SHELF-LED-344x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF802': ['USB-PACK-CAB02-SLF802-PP', {'USB-PACK-CAB02-SLF802-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MB': '1'}, {'US-SREW-SHELF-LED-420x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF803': ['USB-PACK-CAB02-SLF803-PP', {'USB-PACK-CAB02-SLF803-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LED-573x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF804': ['USB-PACK-CAB02-SLF804-PP', {'USB-PACK-CAB02-SLF804-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LED-725x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF805': ['USB-PACK-CAB02-SLF805-PP', {'USB-PACK-CAB02-SLF805-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LED-877x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF810': ['USB-PACK-CAB02-SLF810-PP', {'USB-PACK-CAB02-SLF810-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MB': '1'}, {'US-SREW-SHELF-LED-344x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF811': ['USB-PACK-CAB02-SLF811-PP', {'USB-PACK-CAB02-SLF811-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MB': '1'}, {'US-SREW-SHELF-LED-420x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF812': ['USB-PACK-CAB02-SLF812-PP', {'USB-PACK-CAB02-SLF812-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LED-573x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF813': ['USB-PACK-CAB02-SLF813-PP', {'USB-PACK-CAB02-SLF813-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LED-725x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF814': ['USB-PACK-CAB02-SLF814-PP', {'USB-PACK-CAB02-SLF814-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LED-877x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF822': ['USB-PACK-CAB02-SLF822-PP', {'USB-PACK-CAB02-SLF822-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LEDROD-573x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF823': ['USB-PACK-CAB02-SLF823-PP', {'USB-PACK-CAB02-SLF823-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LEDROD-725x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF824': ['USB-PACK-CAB02-SLF824-PP', {'USB-PACK-CAB02-SLF824-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LEDROD-877x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF825': ['USB-PACK-CAB02-SLF825-PP', {'USB-PACK-CAB02-SLF825-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-495-MB': '1'}, {'US-SREW-SHELF-LED-496x339-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB02-SLF826': ['USB-PACK-CAB02-SLF826-PP', {'USB-PACK-CAB02-SLF826-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-495-MB': '1'}, {'US-SREW-SHELF-LED-496x574-BB': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF303': ['USB-PACK-CAB03-SLF303-PP', {'USB-PACK-CAB03-SLF303-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-573x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF304': ['USB-PACK-CAB03-SLF304-PP', {'USB-PACK-CAB03-SLF304-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-725x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF305': ['USB-PACK-CAB03-SLF305-PP', {'USB-PACK-CAB03-SLF305-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC153': '1', 'US-PROSLEEVE-D15': '2'}, {'US-SREW-SHELF-ROD-877x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF801': ['USB-PACK-CAB03-SLF801-PP', {'USB-PACK-CAB03-SLF801-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MB': '1'}, {'US-SREW-SHELF-LED-344x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF802': ['USB-PACK-CAB03-SLF802-PP', {'USB-PACK-CAB03-SLF802-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MB': '1'}, {'US-SREW-SHELF-LED-420x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF803': ['USB-PACK-CAB03-SLF803-PP', {'USB-PACK-CAB03-SLF803-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LED-573x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF804': ['USB-PACK-CAB03-SLF804-PP', {'USB-PACK-CAB03-SLF804-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LED-725x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF805': ['USB-PACK-CAB03-SLF805-PP', {'USB-PACK-CAB03-SLF805-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LED-877x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF810': ['USB-PACK-CAB03-SLF810-PP', {'USB-PACK-CAB03-SLF810-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MB': '1'}, {'US-SREW-SHELF-LED-344x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF811': ['USB-PACK-CAB03-SLF811-PP', {'USB-PACK-CAB03-SLF811-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MB': '1'}, {'US-SREW-SHELF-LED-420x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF812': ['USB-PACK-CAB03-SLF812-PP', {'USB-PACK-CAB03-SLF812-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LED-573x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF813': ['USB-PACK-CAB03-SLF813-PP', {'USB-PACK-CAB03-SLF813-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LED-725x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF814': ['USB-PACK-CAB03-SLF814-PP', {'USB-PACK-CAB03-SLF814-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LED-877x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF822': ['USB-PACK-CAB03-SLF822-PP', {'USB-PACK-CAB03-SLF822-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MB': '1'}, {'US-SREW-SHELF-LEDROD-573x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF823': ['USB-PACK-CAB03-SLF823-PP', {'USB-PACK-CAB03-SLF823-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MB': '1'}, {'US-SREW-SHELF-LEDROD-725x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF824': ['USB-PACK-CAB03-SLF824-PP', {'USB-PACK-CAB03-SLF824-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-876-MB': '1'}, {'US-SREW-SHELF-LEDROD-877x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF825': ['USB-PACK-CAB03-SLF825-PP', {'USB-PACK-CAB03-SLF825-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-495-MB': '1'}, {'US-SREW-SHELF-LED-496x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF826': ['USB-PACK-CAB03-SLF826-PP', {'USB-PACK-CAB03-SLF826-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-495-MB': '1'}, {'US-SREW-SHELF-LED-496x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF901': ['USB-PACK-CAB03-SLF901-PP', {'USB-PACK-CAB03-SLF901-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MS': '1'}, {'US-SREW-SHELF-LED-344x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF902': ['USB-PACK-CAB03-SLF902-PP', {'USB-PACK-CAB03-SLF902-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-343-MS': '1'}, {'US-SREW-SHELF-LED-420x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF903': ['USB-PACK-CAB03-SLF903-PP', {'USB-PACK-CAB03-SLF903-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LED-573x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF904': ['USB-PACK-CAB03-SLF904-PP', {'USB-PACK-CAB03-SLF904-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LED-725x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF905': ['USB-PACK-CAB03-SLF905-PP', {'USB-PACK-CAB03-SLF905-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LED-877x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF910': ['USB-PACK-CAB03-SLF910-PP', {'USB-PACK-CAB03-SLF910-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MS': '1'}, {'US-SREW-SHELF-LED-344x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF911': ['USB-PACK-CAB03-SLF911-PP', {'USB-PACK-CAB03-SLF911-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-419-MS': '1'}, {'US-SREW-SHELF-LED-420x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF912': ['USB-PACK-CAB03-SLF912-PP', {'USB-PACK-CAB03-SLF912-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LED-573x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF913': ['USB-PACK-CAB03-SLF913-PP', {'USB-PACK-CAB03-SLF913-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LED-725x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF914': ['USB-PACK-CAB03-SLF914-PP', {'USB-PACK-CAB03-SLF914-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LED-877x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF922': ['USB-PACK-CAB03-SLF922-PP', {'USB-PACK-CAB03-SLF922-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-572-MS': '1'}, {'US-SREW-SHELF-LEDROD-573x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF923': ['USB-PACK-CAB03-SLF923-PP', {'USB-PACK-CAB03-SLF923-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-724-MS': '1'}, {'US-SREW-SHELF-LEDROD-725x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF924': ['USB-PACK-CAB03-SLF924-PP', {'USB-PACK-CAB03-SLF924-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC151': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-876-MS': '1'}, {'US-SREW-SHELF-LEDROD-877x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF925': ['USB-PACK-CAB03-SLF925-PP', {'USB-PACK-CAB03-SLF925-PP': '1', 'SLF-LED-HRD-4': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D15': '2', 'USB-LED-LAB01-495-MS': '1'}, {'US-SREW-SHELF-LED-496x339-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
    'USB-C-CAB03-SLF926': ['USB-PACK-CAB03-SLF926-PP', {'USB-PACK-CAB03-SLF926-PP': '1', 'SLF-LED-HRD-6': '1', 'UNI-D-ACC99-DOC152': '1', '1164901200S': '1', 'US-PROSLEEVE-D24': '2', 'USB-LED-LAB01-495-MS': '1'}, {'US-SREW-SHELF-LED-496x574-NO': '1'}, (1, 'Pakavimas', 'Pakuotojai (Ar\u016bnas, Rolandas, Urhan)', 0.5)],
}
SHELF_PAIR_BY_SKU = {sku: kit for kit, (prepack, *_) in SHELF_PAIR_PROFILES.items()
                     for sku in (kit, prepack)}


def shelf_stage_plan(before, report):
    """Build a Stage target only when Poul's pair agrees with the approved physical contents."""
    affected = set()
    proposed = {}
    for row in before:
        if row['sku'] in SHELF_PAIR_BY_SKU:
            proposed.setdefault(row['sku'], {})[row['material']] = Decimal(row['quantity'])
    for row in report['changes']:
        sku = row['sku']
        if (sku.startswith(('USB-C-', 'USB-PACK-')) and '-SLF' in sku):
            affected.add(SHELF_PAIR_BY_SKU.get(sku, sku))
            target = proposed.setdefault(sku, {})
            if row['new'] is None:
                target.pop(row['material'], None)
            else:
                target[row['material']] = Decimal(row['new'])

    def physical_total(prepack, kit_lines, prepack_lines):
        totals = {code: Decimal(amount) for code, amount in kit_lines.items() if code != prepack}
        for code, amount in prepack_lines.items():
            totals[code] = totals.get(code, Decimal(0)) + Decimal(amount)
        return totals

    plan = []
    for kit in sorted(affected):
        profile = SHELF_PAIR_PROFILES.get(kit)
        if profile is None:
            plan.append({'kit': kit, 'status': 'review', 'reason': 'No approved shelf pair for this SKU'})
            continue
        prepack, kit_lines, prepack_lines, operation = profile
        actual_kit, actual_prepack = proposed.get(kit, {}), proposed.get(prepack, {})
        pair = {'kit': kit, 'prepack': prepack}
        if (actual_kit.get(prepack) != 1
                or physical_total(prepack, actual_kit, actual_prepack)
                != physical_total(prepack, kit_lines, prepack_lines)):
            pair.update(status='review', reason='Submitted components differ from the approved shelf pair')
        else:
            sequence, name, center, minutes = operation
            pair.update(status='ready_for_stage_review', boms=[
                {'sku': kit, 'type': 'phantom', 'quantity': 1, 'components': kit_lines, 'operations': []},
                {'sku': prepack, 'type': 'normal', 'quantity': 1, 'components': prepack_lines,
                 'operations': [{'sequence': sequence, 'name': name, 'work_center': center,
                                 'minutes': minutes, 'time_mode': 'manual'}]},
            ])
        plan.append(pair)
    return plan


class PivotError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__('Pivot validation failed.')


def code(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse(content, allow_empty=False):
    try:
        wb = read_book(content)
    except ValueError as exc:
        raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Choose a readable Excel workbook smaller than 5 MB containing the Pivot sheet.'}]) from exc
    try:
        candidates, issues = [], []
        for name in ALIASES:
            if name not in wb:
                continue
            ws = wb[name]
            if ws.max_row > 20032 or ws.max_column > 20:
                raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Pivot sheet exceeds the 20,000-row / 20-column limit.'}])
            rows = list(ws.iter_rows())
            header = next((i for i, r in enumerate(rows[:30]) if [code(c.value) for c in r[:3]] == HEADERS), None)
            if header is None:
                issues.append({'row': '', 'sku': '', 'material': '', 'reason': f'{name}: SKU / MATERIAL_SKU / Total headers are required in columns A:C.'})
                continue
            data, seen = [], set()
            for n, cells in enumerate(rows[header + 1:], header + 2):
                values = [c.value for c in cells]
                if not any(code(v) for v in values):
                    continue
                parent, material = code(values[0]), code(values[1])
                reason = ''
                if any(c.data_type == 'f' for c in cells):
                    reason = 'Paste values instead of formulas.'
                elif not parent or not material:
                    reason = 'SKU and MATERIAL_SKU must be present on every data row. Remove subtotals and grand totals.'
                elif any(code(v) for v in values[3:]):
                    reason = 'Only three data columns are supported: SKU / MATERIAL_SKU / Total.'
                elif (parent, material) in seen:
                    reason = 'Duplicate SKU / MATERIAL_SKU pair. Supply one quantity per pair.'
                try:
                    quantity = Decimal(code(values[2]).replace(',', '.'))
                    if (isinstance(values[2], bool) or not quantity.is_finite() or quantity < 0 or
                            not math.isfinite(float(quantity)) or (quantity != 0 and float(quantity) == 0)):
                        raise InvalidOperation()
                except (InvalidOperation, ValueError):
                    quantity = None
                    if not reason:
                        reason = 'Total must be a finite number greater than or equal to zero.'
                if reason:
                    issues.append({'row': n, 'sku': parent, 'material': material, 'reason': reason})
                else:
                    seen.add((parent, material))
                    data.append({'sku': parent, 'material': material, 'quantity': str(quantity), 'row': n})
            if data:
                candidates.append(data)
        if issues:
            raise PivotError(issues)
        if not candidates and allow_empty:
            return []
        if len(candidates) != 1:
            raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Supply exactly one populated Product MBOM Pivot or Product MBOMs - Pivot sheet.'}])
        return candidates[0]
    finally:
        wb.close()


NON_BOM_HEADERS = ['Product code', 'Name', 'Category', 'Unit', 'Supplier Code']


def parse_non_bom(content):
    """Read optional non-BOM product cards without interpreting them as BOM rows."""
    wb = read_book(content)
    try:
        if 'Non-BOM' not in wb:
            return []
        ws = wb['Non-BOM']
        if ws.max_row > 20001 or ws.max_column > 5:
            raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Non-BOM: maximum 20,000 rows and five columns.'}])
        rows = list(ws.iter_rows(min_col=1, max_col=5))
        if [code(c.value) for c in rows[0]] != NON_BOM_HEADERS:
            raise PivotError([{'row': 1, 'sku': '', 'material': '', 'reason': 'Non-BOM: keep headers Product code / Name / Category / Unit / Supplier Code.'}])
        cards, issues, seen = [], [], set()
        for number, cells in enumerate(rows[1:], 2):
            values = [code(c.value) for c in cells]
            if not any(values):
                continue
            sku, name, category, unit, supplier = values
            reason = ''
            if any(c.data_type == 'f' for c in cells):
                reason = 'Non-BOM: paste values instead of formulas.'
            elif not sku:
                reason = 'Non-BOM: Product code is required.'
            elif sku.casefold() in seen:
                reason = 'Non-BOM: duplicate Product code (including differences in letter case).'
            if reason:
                issues.append({'row': number, 'sku': sku, 'material': '', 'reason': reason})
            seen.add(sku.casefold())
            cards.append(dict(sku=sku, name=name, category=category, unit=unit, supplier=supplier, row=number))
        if issues:
            raise PivotError(issues)
        return cards
    finally:
        wb.close()


def check_non_bom(cards, catalogue, pivot_rows):
    """Freeze newness and validation against the catalogue captured at upload time."""
    if not cards:
        return {'new': [], 'existing': 0, 'checked': 0}
    if not catalogue:
        raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Non-BOM: load a catalogue before checking whether product codes are new.'}])
    products = catalogue['products']
    folded = {}
    for sku in products:
        folded.setdefault(sku.casefold(), []).append(sku)
    parents = {r['sku'].casefold() for r in pivot_rows}
    parents.update(b['sku'].casefold() for b in catalogue['boms'].values())
    units = {}
    for label in {p['uom'] for p in products.values()}:
        units.setdefault(label.strip().casefold(), set()).add(label)
    new, issues, existing = [], [], 0
    for card in cards:
        sku = card['sku']
        reason = ''
        matching_codes = folded.get(sku.casefold(), [])
        if sku in products or len(matching_codes) == 1:
            existing += 1
            continue
        if sku.casefold() in parents:
            reason = 'Non-BOM: this new product has a BOM in the workbook. Remove its row from Non-BOM and keep its BOM in the pivot sheet.'
        elif matching_codes:
            reason = 'Non-BOM: ambiguous Product code. Catalogue matches: ' + ', '.join(sorted(matching_codes))
        elif not all(card[k] for k in ('name', 'category', 'unit')):
            reason = 'Non-BOM: new items require Name, Category and Unit.'
        else:
            entered_unit = card['unit']
            key = entered_unit.strip().casefold()
            matches = units.get(key, set())
            if not matches and key in ('unit', 'units'):
                matches = units.get('units' if key == 'unit' else 'unit', set())
            if len(matches) == 1:
                card = dict(card, unit=next(iter(matches)))
            elif matches:
                reason = f'Non-BOM: ambiguous Unit {entered_unit!r}. Catalogue matches: {", ".join(sorted(matches))}.'
            else:
                reason = f'Non-BOM: unknown Unit {entered_unit!r}. Use a unit from the current catalogue.'
        if reason:
            issues.append({'row': card['row'], 'sku': sku, 'material': '', 'reason': reason})
        else:
            new.append(card)
    if issues:
        raise PivotError(issues)
    return {'new': new, 'existing': existing, 'checked': len(cards),
            'source': catalogue.get('source', ''), 'captured_at': catalogue.get('captured_at', '')}


def compare(before, after, scope='uploaded'):
    if not after:
        scope = 'uploaded'  # A non-BOM-only upload cannot remove BOMs.
    new = {(r['sku'], r['material']): r for r in after}
    uploaded_skus = {r['sku'] for r in after}
    old = {(r['sku'], r['material']): r for r in before
           if scope == 'all' or r['sku'] in uploaded_skus}
    result, unchanged = [], 0
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        x, y = (Decimal(a['quantity']) if a else None), (Decimal(b['quantity']) if b else None)
        if a and b and x == y:
            unchanged += 1
            continue
        result.append({'sku': key[0], 'material': key[1], 'old': str(x) if a else None,
                       'new': str(y) if b else None, 'difference': str((y or Decimal(0)) - (x or Decimal(0))),
                       'status': 'Added' if not a else 'Removed' if not b else 'Quantity changed',
                       'old_row': a['row'] if a else None, 'new_row': b['row'] if b else None})
    return {'changes': result, 'unchanged': unchanged, 'old_count': len(old), 'new_count': len(after),
            'scope': scope, 'ignored': len(before) - len(old),
            'added': sum(r['status'] == 'Added' for r in result),
            'removed': sum(r['status'] == 'Removed' for r in result),
            'changed': sum(r['status'] == 'Quantity changed' for r in result)}


def displayed_report(before, saved, scope=None):
    """Reconstruct legacy full comparisons without changing their stored evidence."""
    after = saved.get('uploaded_rows')
    if after is None:
        changed = {(r['sku'], r['material']): r for r in saved['changes']}
        after = [r for r in before if (r['sku'], r['material']) not in changed]
        after += [{'sku': r['sku'], 'material': r['material'], 'quantity': r['new'], 'row': r['new_row']}
                  for r in saved['changes'] if r['new'] is not None]
    selected = scope if scope in ('uploaded', 'all') else saved.get('scope', 'uploaded')
    report = compare(before, after, selected)
    report['non_bom'] = saved.get('non_bom')
    if 'production' in saved:
        report['production'] = saved['production']
    return report


def schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS pivot_discards (result_id TEXT PRIMARY KEY, actor TEXT NOT NULL, created TEXT NOT NULL, package_digest TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS pivot_confirmations (result_id TEXT PRIMARY KEY, actor TEXT NOT NULL, created TEXT NOT NULL, package_digest TEXT NOT NULL, payload BLOB NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS pivot_references (id TEXT PRIMARY KEY, label TEXT, filename TEXT, actor TEXT, created TEXT, sha256 TEXT, payload BLOB)')
    conn.execute('CREATE TABLE IF NOT EXISTS pivot_comparisons (id TEXT PRIMARY KEY, reference_id TEXT, filename TEXT, actor TEXT, created TEXT, sha256 TEXT, payload BLOB)')
    conn.execute('CREATE TABLE IF NOT EXISTS pivot_originals (result_id TEXT PRIMARY KEY NOT NULL REFERENCES pivot_comparisons(id), workbook BLOB NOT NULL)')


def save_reference(conn, rows, label, filename, sha256, reference_id=None, captured_at=None):
    schema(conn)
    key = reference_id or secrets.token_hex(16)
    existing = conn.execute('SELECT * FROM pivot_references WHERE id=?', (key,)).fetchone()
    if existing:
        if existing['sha256'] != sha256:
            raise ValueError('An immutable reference with this identifier already exists.')
        return key
    conn.execute('INSERT INTO pivot_references VALUES (?,?,?,?,?,?,?)',
                 (key, label, filename, owner() if has_request_context() else 'Furnibox import', captured_at or now(), sha256, pack(rows)))
    return key


def reference(conn, key=None):
    schema(conn)
    if not key:
        return conn.execute(
            'SELECT * FROM pivot_references WHERE filename <> ? ORDER BY created DESC LIMIT 1',
            ('odoo-production',)).fetchone()
    row = conn.execute('SELECT * FROM pivot_references WHERE id=?', (key,)).fetchone()
    if row and row['filename'] == 'odoo-production' and has_request_context() and not admin():
        abort(404)
    return row


def upload(candidate=False):
    file = request.files.get('file')
    if not file or not file.filename.lower().endswith(('.xlsx', '.xlsm')):
        raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Select an .xlsx or .xlsm workbook containing the Pivot sheet.'}])
    raw = file.stream.read(LIMIT + 1)
    return file.filename[:200], raw, parse(raw, allow_empty=candidate)


def page(result_id=None, issues=None, status=200):
    with db() as conn:
        schema(conn)
        item = conn.execute('SELECT * FROM pivot_comparisons WHERE id=?', (result_id,)).fetchone() if result_id else None
        if result_id and not item:
            abort(404)
        ref = reference(conn, item['reference_id'] if item else None)
        confirmation = conn.execute('SELECT * FROM pivot_confirmations WHERE result_id=?', (result_id,)).fetchone() if item else None
        summary = (unpack(confirmation['payload']) if confirmation else displayed_report(unpack(ref['payload']), unpack(item['payload']), request.args.get('scope'))) if item else None
        discarded = conn.execute('SELECT * FROM pivot_discards WHERE result_id=?', (result_id,)).fetchone() if item else None
        package_digest = confirmation_digest(ref, item, summary) if item else ''
        query = request.args.get('q', '').strip()[:200]
        changed = summary['changes'] if summary else []
        if query:
            changed = [r for r in changed if query.casefold() in (r['sku'] + ' ' + r['material']).casefold()]
        try:
            number = max(1, int(request.args.get('page', 1)))
        except ValueError:
            number = 1
        pages = max(1, (len(changed) + 99) // 100)
        number = min(number, pages)
        visible = changed[(number - 1) * 100:number * 100]
        base_count = len(unpack(ref['payload'])) if ref else 0
        recent = conn.execute('SELECT p.id,p.filename,p.actor,p.created, (? OR p.actor = ?) AS can_download_original, EXISTS (SELECT 1 FROM pivot_originals o WHERE o.result_id=p.id) AS has_original, r.label AS base_label,r.created AS base_created,r.filename AS base_file,c.actor AS confirmed_by,c.created AS confirmed_at,d.actor AS discarded_by,d.created AS discarded_at FROM pivot_comparisons p LEFT JOIN pivot_references r ON r.id=p.reference_id LEFT JOIN pivot_confirmations c ON c.result_id=p.id LEFT JOIN pivot_discards d ON d.result_id=p.id WHERE ? OR r.filename IS NULL OR r.filename <> ? ORDER BY p.created DESC LIMIT 50', (admin(), owner(), admin(), 'odoo-production')).fetchall()
    return render_template('reform_pivot_compare.html', reference=ref, base_count=base_count,
                           result=item, summary=summary, rows=visible, issues=(issues or [])[:200],
                           issue_count=len(issues or []), query=query, page=number, pages=pages,
                           confirmation=confirmation, discarded=discarded, package_digest=package_digest, recent=recent,
                           history=request.args.get('view') == 'history', is_admin=admin(), username=owner(),
                           can_discard=bool(item and (item['actor'] == owner() or admin())),
                           resume=next((r for r in recent if r['actor'] == owner() and not r['confirmed_by'] and not r['discarded_by']), None)), status


@reform.get('/pivot-compare')
def pivot_compare():
    return page()


@reform.post('/pivot-compare/reference')
def pivot_reference_upload():
    try:
        filename, raw, rows = upload()
        label = request.form.get('label', '').strip()[:100]
        if not label:
            raise ValueError('Enter a reference version name, for example BOM v10.')
        with db() as conn:
            save_reference(conn, rows, label, filename, hashlib.sha256(raw).hexdigest())
        flash('Reference Pivot saved. Earlier references and reports are preserved.')
        return redirect(url_for('reform.pivot_compare'))
    except PivotError as exc:
        return page(issues=exc.issues, status=400)
    except ValueError as exc:
        return page(issues=[{'row': '', 'sku': '', 'material': '', 'reason': str(exc)}], status=400)


def production_reference(rows):
    """Read active Odoo BOMs for the uploaded parent SKUs."""
    from collections import defaultdict
    from urllib.parse import urlsplit
    from xmlrpc.client import Error

    from config import load_settings
    from odoo_client import OdooClient

    parents = sorted({row['sku'] for row in rows})
    try:
        settings = load_settings()
        if urlsplit(settings.url).hostname != 'odoo.furnibox.lt':
            raise ValueError('Production host required')
        read = OdooClient(settings).search_read_all
        products = read('product.product', [('default_code', 'in', parents)],
                        ['default_code', 'product_tmpl_id', 'uom_id']) if parents else []
        templates = sorted({p['product_tmpl_id'][0] for p in products})
        boms = read('mrp.bom', [('active', '=', True), ('product_tmpl_id', 'in', templates)],
                    ['product_tmpl_id', 'product_id', 'product_qty', 'product_uom_id', 'sequence', 'company_id']) if templates else []
        bom_ids = [b['id'] for b in boms]
        lines = read('mrp.bom.line', [('bom_id', 'in', bom_ids)],
                     ['bom_id', 'product_id', 'product_qty', 'product_uom_id',
                      'bom_product_template_attribute_value_ids']) if bom_ids else []
        component_ids = sorted({line['product_id'][0] for line in lines if line['product_id']})
        components = read('product.product', [('id', 'in', component_ids)],
                          ['default_code', 'uom_id'], context={'active_test': False}) if component_ids else []
    except (ValueError, Error, OSError, RuntimeError) as exc:
        raise ValueError('Could not read the Furnibox Odoo Production baseline.') from exc

    by_code, by_template, by_bom = defaultdict(list), defaultdict(list), defaultdict(list)
    for product in products:
        by_code[product['default_code']].append(product)
    for bom in boms:
        by_template[bom['product_tmpl_id'][0]].append(bom)
    for line in lines:
        by_bom[line['bom_id'][0]].append(line)
    by_id = {p['id']: p for p in components}

    snapshot, issues, matched = [], [], {}
    for sku in parents:
        matches = by_code[sku]
        if len(matches) != 1:
            if matches:
                issues.append({'sku': sku, 'reason': 'More than one active product has this SKU.'})
            continue
        product = matches[0]
        candidates = [b for b in by_template[product['product_tmpl_id'][0]]
                      if not b['product_id'] or b['product_id'][0] == product['id']]
        candidates = [b for b in candidates if not b['company_id'] or b['company_id'][0] == 1]
        if not candidates:
            continue
        priority = min(b['sequence'] for b in candidates)
        preferred = [b for b in candidates if b['sequence'] == priority]
        if len(preferred) != 1:
            ids = ', '.join(str(b['id']) for b in preferred)
            issues.append({'sku': sku, 'reason': f'Active BOMs with the same highest priority ({priority}): {ids}.'})
            continue
        bom = preferred[0]
        base = Decimal(str(bom['product_qty']))
        if base <= 0 or bom['product_uom_id'] != product['uom_id']:
            issues.append({'sku': sku, 'reason': f'BOM {bom["id"]} has an incompatible output quantity or unit.'})
            continue
        quantities = defaultdict(Decimal)
        for line in by_bom[bom['id']]:
            component = by_id.get(line['product_id'][0]) if line['product_id'] else None
            if (not component or not code(component['default_code']) or
                    line['product_uom_id'] != component['uom_id'] or
                    line['bom_product_template_attribute_value_ids']):
                issues.append({'sku': sku, 'reason': f'BOM {bom["id"]} line {line["id"]} requires component, unit or variant review.'})
                break
            quantities[code(component['default_code'])] += Decimal(str(line['product_qty']))
        else:
            matched[sku] = bom['id']
            snapshot.extend({'sku': sku, 'material': material, 'quantity': str(quantity / base), 'row': None}
                            for material, quantity in sorted(quantities.items()))
    return snapshot, issues, matched


@reform.post('/pivot-compare')
def pivot_compare_upload():
    try:
        filename, raw, rows = upload(candidate=True)
        cards = parse_non_bom(raw)
        if not rows and not cards:
            raise PivotError([{'row': '', 'sku': '', 'material': '', 'reason': 'Supply BOM Pivot rows or Non-BOM items.'}])
        source = request.form.get('baseline_source', 'v10')
        if source not in ('v10', 'production'):
            abort(400, 'Unknown comparison baseline.')
        if source == 'production' and not admin():
            abort(403)
        if source == 'production':
            old_rows, issues, bom_ids = production_reference(rows)
            captured_at = now()
        with db() as conn:
            if source == 'production':
                digest = hashlib.sha256(json.dumps(old_rows, sort_keys=True).encode()).hexdigest()
                ref_id = save_reference(conn, old_rows, 'Odoo Production', 'odoo-production', digest, captured_at=captured_at)
                ref = reference(conn, ref_id)
                blocked = {item['sku'] for item in issues}
                compared_rows = [row for row in rows if row['sku'] not in blocked]
            else:
                ref = reference(conn, request.form.get('reference_id', ''))
                if ref and ref['filename'] == 'odoo-production':
                    abort(400, 'Choose a workbook baseline.')
                compared_rows = rows
            if not ref:
                abort(409, 'Choose an existing reference Pivot before uploading the new version.')
            selected = 'all' if request.form.get('scope') == 'all' else 'uploaded'
            report = compare(unpack(ref['payload']), compared_rows, selected)
            report['uploaded_rows'] = compared_rows
            if source == 'production':
                report['production'] = {'issues': issues, 'bom_ids': bom_ids, 'captured_at': captured_at}
            report['non_bom'] = check_non_bom(cards, baseline(conn), rows)
            key = secrets.token_hex(16)
            conn.execute('INSERT INTO pivot_comparisons VALUES (?,?,?,?,?,?,?)',
                         (key, ref['id'], filename, owner(), now(), hashlib.sha256(raw).hexdigest(), pack(report)))
            conn.execute('INSERT INTO pivot_originals (result_id, workbook) VALUES (?,?)', (key, raw))
        return redirect(url_for('reform.pivot_compare_result', result_id=key))
    except PivotError as exc:
        return page(issues=exc.issues, status=400)
    except ValueError as exc:
        return page(issues=[{'row': '', 'sku': '', 'material': '', 'reason': str(exc)}], status=400)


@reform.get('/pivot-compare/results/<result_id>')
def pivot_compare_result(result_id):
    return page(result_id)


def confirmation_digest(ref, item, report):
    report = {key: value for key, value in report.items() if key != 'shelf_stage_plan'}
    package = {'reference_id': ref['id'], 'reference_sha256': ref['sha256'],
               'result_id': item['id'], 'upload_sha256': item['sha256'], 'report': report}
    return hashlib.sha256(json.dumps(package, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


@reform.post('/pivot-compare/results/<result_id>/confirm')
def pivot_compare_confirm(result_id):
    if not request.form.get('confirm') == 'yes':
        abort(400, 'Confirm that you have reviewed all changes.')
    with db() as conn:
        schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        item = conn.execute('SELECT * FROM pivot_comparisons WHERE id=?', (result_id,)).fetchone()
        if not item:
            abort(404)
        ref = reference(conn, item['reference_id'])
        if conn.execute('SELECT 1 FROM pivot_discards WHERE result_id=?', (result_id,)).fetchone():
            abort(409, 'This upload was discarded. Upload a corrected workbook to continue.')
        existing = conn.execute('SELECT * FROM pivot_confirmations WHERE result_id=?', (result_id,)).fetchone()
        if existing:
            if request.form.get('package_digest') != existing['package_digest']:
                abort(409, 'This report was already confirmed with a different scope. Refresh the result.')
        else:
            scope = request.form.get('scope')
            if scope not in ('uploaded', 'all'):
                abort(400, 'Choose a comparison scope.')
            report = displayed_report(unpack(ref['payload']), unpack(item['payload']), scope)
            if (report.get('production') or {}).get('issues'):
                abort(409, 'Resolve the flagged Odoo BOMs before submitting.')
            expected = confirmation_digest(ref, item, report)
            if request.form.get('package_digest') != expected:
                abort(409, 'The reviewed package does not match. Refresh and review the result.')
            if not report['changes'] and not (report.get('non_bom') or {}).get('new'):
                abort(400, 'There are no changes to confirm.')
            report['shelf_stage_plan'] = shelf_stage_plan(unpack(ref['payload']), report)
            conn.execute('INSERT INTO pivot_confirmations VALUES (?,?,?,?,?)',
                         (result_id, owner(), now(), expected, pack(report)))
    flash('Changes confirmed and submitted to Furnibox. The reviewed package is locked.')
    return redirect(url_for('reform.pivot_compare_result', result_id=result_id))



@reform.post('/pivot-compare/results/<result_id>/discard')
def pivot_compare_discard(result_id):
    with db() as conn:
        schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        item = conn.execute('SELECT * FROM pivot_comparisons WHERE id=?', (result_id,)).fetchone()
        if not item:
            abort(404)
        if item['actor'] != owner() and not admin():
            abort(403, 'Only the uploader or Furnibox can discard this upload.')
        if conn.execute('SELECT 1 FROM pivot_confirmations WHERE result_id=?', (result_id,)).fetchone():
            abort(409, 'A submitted package cannot be discarded.')
        ref = reference(conn, item['reference_id'])
        report = displayed_report(unpack(ref['payload']), unpack(item['payload']), request.form.get('scope'))
        expected = confirmation_digest(ref, item, report)
        if request.form.get('package_digest') != expected:
            abort(409, 'The reviewed package does not match. Refresh before discarding.')
        conn.execute('INSERT OR IGNORE INTO pivot_discards VALUES (?,?,?,?)',
                     (result_id, owner(), now(), expected))
    flash('Upload discarded. Correct your workbook and upload it again.')
    return redirect(url_for('reform.pivot_compare'))


def workbook(headers, rows, title):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(headers)
    for values in rows:
        ws.append(values)
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='24496B')
        cell.font = Font(bold=True, color='FFFFFF')
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 38 if col[0].column in (2, 3) else 22
        for cell in col[1:]:
            if isinstance(cell.value, str):
                cell.data_type = 's'
            elif isinstance(cell.value, (int, float)):
                cell.number_format = '0.########'
    return wb


@reform.get('/pivot-compare/template')
def pivot_compare_template():
    wb = workbook(HEADERS, [], NAME)
    ws = wb.create_sheet('Non-BOM')
    ws.append(NON_BOM_HEADERS)
    ws.freeze_panes = 'A2'
    for col in 'ABCDE':
        ws.column_dimensions[col].width = 32
    data = io.BytesIO()
    wb.save(data)
    data.seek(0)
    return send_file(data, as_attachment=True, download_name='Reform-Pivot-Comparison-Template.xlsx')


@reform.get('/pivot-compare/results/<result_id>/original')
def pivot_compare_original(result_id):
    with db() as conn:
        schema(conn)
        item = conn.execute(
            'SELECT p.filename, o.workbook FROM pivot_originals o '
            'JOIN pivot_comparisons p ON p.id=o.result_id '
            'WHERE o.result_id=? AND (? OR p.actor=?)',
            (result_id, admin(), owner()),
        ).fetchone()
        if not item:
            abort(404)
    mime = ('application/vnd.ms-excel.sheet.macroEnabled.12'
            if item['filename'].lower().endswith('.xlsm')
            else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response = send_file(io.BytesIO(item['workbook']), mimetype=mime, as_attachment=True,
                         download_name=item['filename'], max_age=0)
    response.cache_control.no_store = True
    response.cache_control.private = True
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@reform.get('/pivot-compare/results/<result_id>/download')
def pivot_compare_download(result_id):
    with db() as conn:
        schema(conn)
        item = conn.execute('SELECT * FROM pivot_comparisons WHERE id=?', (result_id,)).fetchone()
        if not item:
            abort(404)
        if conn.execute('SELECT 1 FROM pivot_discards WHERE result_id=?', (result_id,)).fetchone():
            abort(409, 'This upload was discarded. Upload a corrected workbook to continue.')
        ref = reference(conn, item['reference_id'])
        confirmation = conn.execute('SELECT * FROM pivot_confirmations WHERE result_id=?', (result_id,)).fetchone()
        report = unpack(confirmation['payload']) if confirmation else displayed_report(unpack(ref['payload']), unpack(item['payload']), request.args.get('scope'))
    numeric = lambda q: None if q is None else float(Decimal(q))
    wb = workbook(['Change', 'SKU', 'MATERIAL_SKU', 'Reference quantity', 'New quantity', 'Difference', 'Reference row', 'New row'],
                  [[r['status'], r['sku'], r['material'], numeric(r['old']), numeric(r['new']), numeric(r['difference']), r['old_row'], r['new_row']] for r in report['changes']], 'Changes')
    non_bom = report.get('non_bom')
    if non_bom is not None:
        cards = wb.create_sheet('New Non-BOM items')
        cards.append(NON_BOM_HEADERS + ['Source row'])
        for card in non_bom['new']:
            cards.append([card[k] for k in ('sku', 'name', 'category', 'unit', 'supplier', 'row')])
        cards.freeze_panes = 'A2'
        cards.auto_filter.ref = cards.dimensions
        for col in cards.columns:
            cards.column_dimensions[col[0].column_letter].width = 32
            for cell in col:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    if confirmation and admin():
        shelf_plan = report.get('shelf_stage_plan')
        if shelf_plan is None:
            shelf_plan = shelf_stage_plan(unpack(ref['payload']), report)
        if shelf_plan:
            shelf = wb.create_sheet('Stage shelf BOMs')
            shelf.append(['Pair', 'Pre-pack', 'Status', 'Reason', 'BOM SKU', 'BOM type', 'Base quantity',
                          'Component', 'Component quantity', 'Operation sequence', 'Operation', 'Work center',
                          'Duration (min)', 'Duration mode'])
            for pair in shelf_plan:
                identity = [pair['kit'], pair.get('prepack'), pair['status'], pair.get('reason')]
                if pair['status'] == 'review':
                    shelf.append(identity)
                for bom in pair.get('boms', []):
                    details = [bom['sku'], bom['type'], bom['quantity']]
                    for component, quantity in bom['components'].items():
                        shelf.append(identity + details + [component, float(quantity)])
                    for operation in bom['operations']:
                        shelf.append(identity + details + [None, None, operation['sequence'], operation['name'],
                                     operation['work_center'], operation['minutes'], operation['time_mode']])
            for row in shelf.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str):
                        cell.data_type = 's'
            shelf.freeze_panes = 'A2'
            shelf.auto_filter.ref = shelf.dimensions
    info = wb.create_sheet('Sources')
    for row in [['Reference version', ref['label']], ['Reference file', ref['filename']], ['Reference SHA256', ref['sha256']],
                ['New version file', item['filename']], ['New version SHA256', item['sha256']], ['Uploaded by', item['actor']],
                ['Compared at (UTC)', item['created']], ['Added', report['added']], ['Removed', report['removed']],
                ['Quantity changed', report['changed']], ['Unchanged', report['unchanged']],
                ['Comparison scope', 'Complete version: absent rows are removals' if report['scope'] == 'all' else 'Uploaded SKUs: missing components are removals; absent SKUs are unchanged'],
                ['Reference rows outside scope', report['ignored']],
                ['Comparison', 'No Odoo data used. Codes are compared exactly after trimming surrounding spaces.']]:
        info.append(row)
        for cell in info[info.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = 's'
    if confirmation:
        for values in [['Status', 'Submitted to Furnibox'], ['Confirmed by', confirmation['actor']],
                       ['Confirmed at (UTC)', confirmation['created']], ['Confirmed package SHA256', confirmation['package_digest']]]:
            info.append(values)
            for cell in info[info.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    if non_bom is not None:
        for values in [['New Non-BOM items', len(non_bom['new'])], ['Existing Non-BOM items ignored', non_bom['existing']],
                       ['Non-BOM catalogue source', non_bom.get('source', '')], ['Non-BOM catalogue captured (UTC)', non_bom.get('captured_at', '')]]:
            info.append(values)
            for cell in info[info.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    info.column_dimensions['A'].width, info.column_dimensions['B'].width = 28, 110
    data = io.BytesIO()
    wb.save(data)
    data.seek(0)
    return send_file(data, as_attachment=True, download_name='Reform-Pivot-Changes.xlsx')


def reconcile_non_bom(cards, products, supplier_rows):
    """Classify submitted rows without changing the catalogue or the submission."""
    from collections import defaultdict

    def key(value):
        return str(value or '').strip().casefold()

    internal, vendor, variants = defaultdict(set), defaultdict(set), defaultdict(set)
    by_id = {product['id']: product for product in products}
    for product in products:
        if product.get('default_code'):
            internal[key(product['default_code'])].add(product['id'])
        variants[product['product_tmpl_id'][0]].add(product['id'])
    for supplier in supplier_rows:
        code = key(supplier.get('product_code'))
        if code in ('', '0', '(blank)'):
            continue
        if supplier.get('product_id'):
            vendor[code].add(supplier['product_id'][0])
        elif supplier.get('product_tmpl_id'):
            vendor[code].update(variants[supplier['product_tmpl_id'][0]])

    result = []
    for card in cards:
        internal_ids = internal.get(key(card['sku']), set())
        vendor_ids = vendor.get(key(card['sku']), set()) | vendor.get(key(card.get('supplier')), set())
        ids = internal_ids | vendor_ids
        matches = [dict(by_id[pid], internal_match=pid in internal_ids, vendor_match=pid in vendor_ids)
                   for pid in sorted(ids) if pid in by_id]
        if len(ids) > 1:
            status = 'conflict'
        elif not ids:
            status = 'candidate'
        elif not matches:
            status = 'unresolved'
        elif not matches[0]['active']:
            status = 'archived'
        elif key(matches[0]['name']) != key(card['name']):
            status = 'name_review'
        else:
            status = 'existing'
        result.append(dict(card, status=status, matches=matches))
    return result


@reform.get('/pivot-compare/results/<result_id>/furnibox-non-bom-check')
def furnibox_non_bom_check(result_id):
    if not admin():
        abort(403)
    with db() as conn:
        schema(conn)
        confirmed = conn.execute(
            'SELECT * FROM pivot_confirmations WHERE result_id=?', (result_id,)
        ).fetchone()
        if not confirmed:
            abort(404)
        report = unpack(confirmed['payload'])

    from urllib.parse import urlsplit
    from config import load_settings
    from odoo_client import OdooClient

    settings = load_settings()
    if urlsplit(settings.url).hostname != 'odoo.furnibox.lt':
        abort(503, 'Furnibox production catalogue connection is required.')
    client = OdooClient(settings)
    context = {'active_test': False}
    suppliers = client.search_read_all('res.partner',
        [('name', '=', 'Reform Supply & Logistics, UAB')], ['id'], context=context)
    if len(suppliers) != 1:
        abort(503, 'The Reform supplier could not be uniquely identified.')
    products = client.search_read_all('product.product', [],
        ['id', 'default_code', 'name', 'active', 'product_tmpl_id'], context=context)
    supplier_rows = client.search_read_all('product.supplierinfo',
        [('partner_id', '=', suppliers[0]['id'])],
        ['product_id', 'product_tmpl_id', 'product_code'], context=context)
    rows = reconcile_non_bom((report.get('non_bom') or {}).get('new', []), products, supplier_rows)
    return {'result_id': result_id, 'checked_at': now(), 'rows': rows}

