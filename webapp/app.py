from __future__ import annotations

import csv
import hashlib
import json
import os
import secrets
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.utils import secure_filename
from openpyxl import load_workbook


BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from so_pricing_rules import (
    load_config,
    migrate_legacy_workbook,
    save_config,
    validate_config,
)
from cabinet_parts_price_parameters import (
    load_parameters as load_cabinet_parts_parameters,
    save_parameters as save_cabinet_parts_parameters,
    validate_parameters as validate_cabinet_parts_parameters,
)
from purchase_price_adjustments import (
    load_adjustments as load_purchase_price_adjustments,
    save_adjustments as save_purchase_price_adjustments,
    validate_adjustment as validate_purchase_price_adjustment,
)
from purchase_price_adjustments_import import (
    build_adjustment_preview,
    load_purchase_price_excel_adjustments,
    summarize_preview,
)
from webapp import pickc_zero_demand
from webapp.invoice_delivery_check import invoice_check_status, set_invoice_check
from webapp.product_engine import ProductEngineSettings, load_actions
import pricing_scenario
from pricing_table_view import snapshot as pricing_snapshot, summary as pricing_summary, steps as pricing_steps, ADDONS as TABLE_ADDONS
from odoo_tools import OdooConfig
from odoo_tools.bootstraps.sale_delivered_manual import (
    ACTION_NAME as DELIVERED_ACTION_NAME,
    WRITE_CONFIRMATION,
    BootstrapClient,
    install as install_delivered_bootstrap,
    status as delivered_bootstrap_status,
    uninstall as uninstall_delivered_bootstrap,
)


SETTINGS = ProductEngineSettings.from_env(BASE_DIR)
STATE_DIR = SETTINGS.state_dir
SHARED_DATA_DIR = SETTINGS.shared_data_dir
BOOTSTRAP_AUDIT_FILE = STATE_DIR / "bootstrap-audit.jsonl"
BOOTSTRAP_ENVIRONMENTS = {"stage": "Stage", "production": "Production"}
# Available only behind the Product Engine password-protected session.
BOOTSTRAP_MANAGER_ENABLED = bool(SETTINGS.web_password)
PICKC_BOOTSTRAP_LOCK = threading.Lock()

UPLOAD_DIR = STATE_DIR / "uploads"
CHUNK_UPLOAD_DIR = UPLOAD_DIR / ".chunks"
RUN_DIR = STATE_DIR / "runs"
PRICE_LIST_DIR = STATE_DIR / "price_lists"
PRICE_LIST_INDEX_PATH = PRICE_LIST_DIR / "index.json"

PRODUCTION_DATASET_DIR = (
    SHARED_DATA_DIR
    / "validated_datasets"
    / "production"
)
PRODUCTION_DATASET_PATH = (
    PRODUCTION_DATASET_DIR
    / "latest.json"
)

SO_PRICING_CONFIG_PATH = (
    SHARED_DATA_DIR
    / "so_pricing_rules.json"
)

CABINET_PARTS_PARAMETERS_PATH = (
    SHARED_DATA_DIR
    / "cabinet_parts_price_parameters.json"
)

PURCHASE_PRICE_ADJUSTMENTS_PATH = (
    SHARED_DATA_DIR
    / "purchase_price_adjustments.json"
)
LEGACY_PURCHASE_PRICE_ADJUSTMENTS_PATH = (
    SHARED_DATA_DIR
    / "tamara_adjustments.json"
)
PURCHASE_PRICE_IMPORT_DIR = (
    STATE_DIR
    / "purchase_price_imports"
)

DEFAULT_SO_PRICING_CONFIG_PATH = (
    BASE_DIR
    / "manifest"
    / "so_pricing_rules.json"
)

MAX_UPLOAD_BYTES = SETTINGS.max_upload_mb * 1024 * 1024


app = Flask(__name__)
from webapp.reform_versions import versions
app.config['REFORM_VERSION_UPLOADS'] = UPLOAD_DIR
app.config['REFORM_VERSION_REPORTS'] = STATE_DIR / 'version_reports'
app.register_blueprint(versions)
from webapp.reports import reports
app.register_blueprint(reports)
from webapp.sales_quantities import sales_quantities
app.register_blueprint(sales_quantities)
from webapp.calculators import calculators
app.register_blueprint(calculators)
from webapp.detail_calculators import detail_calculators
app.config['DETAIL_CALCULATOR_PATHS'] = {
    'copy': SHARED_DATA_DIR / 'detail_calculator_settings.json',
    'cabinet': CABINET_PARTS_PARAMETERS_PATH,
    'dataset': PRODUCTION_DATASET_PATH,
}
app.register_blueprint(detail_calculators)
from webapp.furnibox_comparison import comparison
app.register_blueprint(comparison)

app.secret_key = SETTINGS.web_secret or secrets.token_hex(32)

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES


for directory in (
    UPLOAD_DIR,
    CHUNK_UPLOAD_DIR,
    RUN_DIR,
    PRICE_LIST_DIR,
    PRODUCTION_DATASET_DIR,
    PURCHASE_PRICE_IMPORT_DIR,
):
    directory.mkdir(
        parents=True,
        exist_ok=True,
    )


def _chunk_upload_paths(upload_id: str) -> tuple[Path, Path]:
    try:
        normalized = uuid.UUID(upload_id).hex
    except (ValueError, AttributeError):
        abort(404)
    return (
        CHUNK_UPLOAD_DIR / f"{normalized}.json",
        CHUNK_UPLOAD_DIR / f"{normalized}.part",
    )


def _read_chunk_upload(upload_id: str) -> tuple[dict[str, Any], Path, Path]:
    metadata_path, part_path = _chunk_upload_paths(upload_id)
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        abort(404, "Įkėlimo sesija nerasta.")
    return metadata, metadata_path, part_path
if (
    not PURCHASE_PRICE_ADJUSTMENTS_PATH.exists()
    and LEGACY_PURCHASE_PRICE_ADJUSTMENTS_PATH.exists()
):
    PURCHASE_PRICE_ADJUSTMENTS_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    shutil.copy2(
        LEGACY_PURCHASE_PRICE_ADJUSTMENTS_PATH,
        PURCHASE_PRICE_ADJUSTMENTS_PATH,
    )


if (
    not SO_PRICING_CONFIG_PATH.exists()
    and DEFAULT_SO_PRICING_CONFIG_PATH.exists()
):
    SO_PRICING_CONFIG_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    shutil.copy2(
        DEFAULT_SO_PRICING_CONFIG_PATH,
        SO_PRICING_CONFIG_PATH,
    )


BUILTIN_ACTIONS: dict[str, dict[str, Any]] = {
    "resolve_bom_archive_blockers": {
        "title": "Išspręsti BOM archyvavimo blokatorius",
        "description": (
            "Pagal vieną ar kelis produkto kodus saugiai laikinai nunulina tik "
            "nepristatytas ir neišrašytas SO eilutes, archyvuoja aktyvius BOM ir "
            "visada atkuria pradinius kiekius. Dalinai įvykdytos eilutės sustabdo operaciją."
        ),
        "script": "run_resolve_bom_archive_blockers.py",
        "requires_upload": False,
        "requires_so_number": True,
        "requires_confirmation": True,
        "confirmation_label": "Patvirtinu laikinus SO kiekių pakeitimus, BOM archyvavimą ir kiekių atkūrimą",
        "input_label": "Produktų kodai arba BOM ID (atskirti tarpais ar kableliais)",
        "input_placeholder": "EUB-P-ACC02-MIS804, EUB-P-ACC02-MIS805",
        "args": ["--queries", "{so_number}", "--output-dir", "{output_dir}", "--apply"],
    },
    "bom_archive_blockers": {
        "title": "Patikrinti BOM archyvavimo blokatorius",
        "description": (
            "Pagal BOM arba jo pagrindinį produktą parodo susijusias SO eilutes, "
            "kiekius, realius blokatorius ir saugų veiksmą. Komponentų "
            "savarankiški pardavimai neįtraukiami; Odoo duomenys nekeičiami."
        ),
        "script": "run_bom_archive_blocker_check.py",
        "requires_upload": False,
        "requires_so_number": True,
        "input_label": "BOM ID, BOM nuoroda arba pagrindinio produkto kodas",
        "input_placeholder": "EUB-P-ACC02-MIS806 arba 48385",
        "args": ["--query", "{so_number}", "--output-dir", "{output_dir}"],
    },
    "mo_component_consumption_audit": {
        "title": "Audituoti užbaigtų MO komponentų sunaudojimą",
        "description": (
            "Tik skaitymo būdu randa užbaigtus MO, kuriuose faktiškai "
            "sunaudota mažiau komponentų negu buvo suplanuota pagal MO BOM. "
            "Parodo planuotą, sunaudotą ir trūkstamą kiekį."
        ),
        "script": "run_mo_component_consumption_audit.py",
        "requires_upload": False,
        "collect_changed_outputs": False,
        "args": ["--output-dir", "{output_dir}", "--days", "550"],
    },
    "odoo_supply_chain_audit": {
        "title": "Audituoti Odoo tiekimo grandines",
        "description": (
            "Tik skaitymo būdu atskiria galiojančius WH/INT pagal WH/INPC "
            "būseną, randa aktyvius MO su Invoiced SO ir patikrina "
            "WH/Input-Custom likučius. Odoo duomenų nekeičia."
        ),
        "script": "run_odoo_supply_chain_audit.py",
        "requires_upload": False,
        "collect_changed_outputs": False,
        "args": [
            "--output-dir",
            "{output_dir}",
        ],
    },
    "inventory_aging": {
        "title": "Generuoti atsargų senėjimo ataskaitą",
        "description": "Visos įmonės atsargų senėjimas pagal SKU ir sutikrinimas su On Hand.",
        "module": "run_inventory_aging",
        "args": ["--output-dir", "{output_dir}"],
        "collect_changed_outputs": False,
        "requires_upload": False,
    },
    "stock_by_exact_location": {
        "title": "Generuoti SKU likučius kiekvienoje lokacijoje",
        "description": (
            "Viena eilutė kiekvienai SKU ir konkrečios vidinės lokacijos porai: "
            "faktinis, rezervuotas ir laisvas kiekis. Sublokacijos nesujungiamos."
        ),
        "module": "run_stock_by_exact_location",
        "args": ["--output-dir", "{output_dir}"],
        "collect_changed_outputs": False,
        "requires_upload": False,
    },
    "stock_by_location": {
        "title": "Generuoti SKU likučius pagal lokaciją",
        "description": (
            "Nuskaito Production likučius WH/Stock ir C/Stock "
            "lokacijose bei paskutinius faktinius pirkimų gavimus."
        ),
        "module": "run_stock_by_location",
        "requires_upload": False,
    },
    "so_supply_status": {
        "title": "Patikrinti SO tiekimo būklę",
        "description": (
            "Pagal SO parodo, ar faktinis MO poreikis rezervuotas "
            "ir kur dabar yra Furnix detalės: PO, gavime, "
            "rūšiavime ar WH/Stock."
        ),
        "script": "run_so_supply_status.py",
        "requires_upload": False,
        "requires_so_number": True,
        "args": [
            "--so-number",
            "{so_number}",
            "--output-dir",
            "{output_dir}",
        ],
    },
    "so_reservation_audit": {
        "title": "Audituoti SO komponentų rezervacijas",
        "description": (
            "Tiesiogiai ir tik skaitymo būdu patikrina konkretaus SO "
            "gamybos užsakymų komponentų poreikį, rezervuotą kiekį ir trūkumą. "
            "Validated Dataset nereikalingas."
        ),
        "script": "run_so_reservation_audit.py",
        "requires_upload": False,
        "requires_so_number": True,
        "collect_changed_outputs": False,
        "args": [
            "--so-number",
            "{so_number}",
            "--output-dir",
            "{output_dir}",
        ],
    },
    "reform_production_evidence": {
        "title": "Reform – nuskaityti produkcijos ir PLM duomenis",
        "description": "Tik skaitymas: aktyvios ir archyvuotos kortelės, Reform tiekėjo kodai, BOM prioritetai, komponentai, operacijos ir esamos ECO revizijos. Kortelių ir ECO nekuria.",
        "script": "run_reform_production_evidence.py",
        "requires_upload": False,
    },
    "odoo_snapshot": {
        "title": "Nuskaityti Odoo duomenis",
        "description": (
            "Atnaujina tik skaitomą Odoo produktų, BOM ir "
            "kainų momentinę kopiją."
        ),
        "script": "main.py",
        "requires_upload": False,
    },
    "odoo_map": {
        "title": "Generuoti Odoo MAP",
        "description": (
            "Nuskaito aktyvius Odoo BOM ir sukuria Dataset "
            "generavimui reikalingą Odoo_MAP.xlsx."
        ),
        "script": "odoo_map.py",
        "requires_upload": False,
    },
    "bom_operations_reference": {
        "title": "Generuoti BOM operacijų etaloną",
        "description": (
            "Nuskaito Production BOM operacijas ir sukuria "
            "Validated Dataset reikalingą operacijų etaloną."
        ),
        "script": "bom_operations_reference_v1.py",
        "requires_upload": False,
    },
    "product_lifecycle_audit": {
        "title": "Audituoti nebeaktualius Odoo produktus ir BOM",
        "description": (
            "Tik skaitymo būdu palygina Production Odoo su Target Dataset, "
            "patikrina likučius, aktyvius dokumentus ir BOM priklausomybes. "
            "Pateikia archyvavimo kandidatus, bet Odoo nieko nearchyvuoja."
        ),
        "script": "product_lifecycle_audit.py",
        "requires_upload": False,
        "collect_changed_outputs": False,
        "needs_full_target_dataset_arg": True,
        "args": [
            "--pricing-config",
            str(SO_PRICING_CONFIG_PATH),
        ],
    },
    "purchase_prices": {
        "title": "Nuskaityti paskutines pirkimo kainas",
        "description": (
            "Atnaujina komponentų paskutinių pirkimų kainų failą."
        ),
        "script": "last_purchase_prices.py",
        "requires_upload": False,
    },
    "refresh_reform_pricing": {
        "title": "Atnaujinti Reform kainodarą",
        "description": (
            "Vienu paleidimu atnaujina faktines ir Furnibox (Tamaros) pirkimo "
            "kainas, Cabinet Parts kainas, "
            "perskaičiuoja visą Reform BOM kainodarą. Jei yra BLOCKED pozicijų, "
            "pateikia saugų COMPLETE_ONLY failą be jų; pilną galutinį failą "
            "pateikia tik tada, kai BLOCKED nėra. Odoo nekeičia."
        ),
        "script": "refresh_reform_pricing.py",
        "requires_upload": True,
        "collect_changed_outputs": False,
        "blocked_return_codes": [2],
        "args": [
            "--bom-input",
            "{upload}",
            "--rules",
            str(SO_PRICING_CONFIG_PATH),
            "--output-dir",
            "{output_dir}",
            "--production-bom-scope",
            str(BASE_DIR / "manifest" / "production_pricing_scope.json"),
        ],
    },
    "so_line_prices": {
        "title": "Generuoti Reform SO kainas",
        "description": (
            "Pagal aktualų Reform BOM, komponentų kainas ir "
            "aplikacijoje valdomas taisykles sukuria "
            "audituojamą SO kainoraštį."
        ),
        "script": "reform_so_line_prices.py",
        "requires_upload": True,
        "args": [
            "--bom-input",
            "{upload}",
            "--rules",
            str(SO_PRICING_CONFIG_PATH),
            "--price-input",
            str(
                BASE_DIR
                / "output"
                / "production"
                / "Reform_Final_Prices.xlsx"
            ),
            "--output-dir",
            "{output_dir}",
        ],
    },
    "validated_dataset": {
        "title": "Generuoti Validated Dataset",
        "description": (
            "Iš įkelto Reform BOM ir Production etalonų "
            "sukuria patikrintą duomenų rinkinį."
        ),
        "script": "generate_full_validated_dataset.py",
        "requires_upload": True,
        "args": [
            "--bom-input",
            "{upload}",
        ],
    },
    "diagnostic_validated_dataset": {
        "title": "Generuoti diagnostinį Validated Dataset",
        "description": (
            "Tik SO tiekimo diagnostikai sukuria Dataset, aiškiai "
            "praleisdamas neišspręsto BOM tipo pozicijas. "
            "Nenaudoti BOM release ar Odoo importui."
        ),
        "script": "generate_full_validated_dataset.py",
        "requires_upload": True,
        "args": [
            "--bom-input",
            "{upload}",
            "--skip-unresolved-bom-types",
        ],
    },
    "product_import": {
        "title": "Paruošti produktų importo failą",
        "description": (
            "Generuoja Odoo importui skirtą Excel; "
            "Odoo duomenų nekeičia."
        ),
        "script": "product_import_v10.py",
        "requires_upload": True,
        "args": [
            "--bom-input",
            "{upload}",
        ],
    },
    "release_analysis": {
        "title": "Analizuoti BOM release",
        "description": (
            "Palygina naujausią Validated Dataset su Production "
            "ir parengia release planą."
        ),
        "script": "analyze_bom_release.py",
        "requires_upload": False,
    },
    "acceptance": {
        "title": "Paleisti acceptance patikrą",
        "description": (
            "Patikrina naujausią Validated Dataset ir pateikia "
            "PASS arba FAIL ataskaitą."
        ),
        "script": "pre_activation_acceptance.py",
        "requires_upload": False,
        "args": [
            "--source",
            "dataset",
        ],
    },
    "release_files": {
        "title": "Generuoti BOM importo failus",
        "description": (
            "Generuoja Excel importo failus iš patvirtinto Dataset; "
            "Odoo duomenų nekeičia."
        ),
        "script": "generate_bom_release.py",
        "requires_upload": False,
        "needs_dataset_arg": True,
    },
}

if os.getenv("RAILWAY_ENVIRONMENT_NAME") == "production":
    BUILTIN_ACTIONS["furnibox_43_preflight"] = {
        "title": "Furnibox #43 – sutikrinti ECO paketą",
        "description": "Sutikrina patvirtintą JSON paketą su produkciniais Odoo BOM.",
        "script": "run_furnibox_43_eco_batch.py",
        "requires_upload": False,
        "requires_eco_package": True,
        "args": ["{upload}"],
    }

    BUILTIN_ACTIONS["furnibox_43_create_revisions"] = {
        "title": "Furnibox #43 – kurti neaktyvias ECO revizijas",
        "description": "Sukuria arba sutikrina neaktyvias PLM revizijas pagal patvirtintą paketą.",
        "script": "run_furnibox_43_eco_batch.py",
        "requires_upload": False,
        "requires_eco_package": True,
        "requires_confirmation": True,
        "confirmation_label": "Patvirtinu neaktyvių ECO revizijų kūrimą Furnibox produkcijoje",
        "args": ["{upload}", "--write"],
    }

    BUILTIN_ACTIONS["furnibox_43_retry_revisions"] = {
        **BUILTIN_ACTIONS["furnibox_43_create_revisions"],
        "title": "Furnibox #43 – užbaigti 74 ECO revizijas",
        "description": "Tęsia tik ankstesnio paleidimo metu dėl ryšio klaidos nebaigtas revizijas.",
        "args": ["{upload}", "--write", "--retry-connection-refused"],
    }

    BUILTIN_ACTIONS["furnibox_43_activate_revisions"] = {
        **BUILTIN_ACTIONS["furnibox_43_create_revisions"],
        "title": "Furnibox #43 – aktyvuoti patikrintas ECO revizijas",
        "description": "Taiko tik patvirtinto paketo ECO, sutikrina naują aktyvią BOM ir registruoja kiekvieną rezultatą.",
        "confirmation_label": "Patvirtinu Furnibox #43 BOM pakeitimų įsigaliojimą produkcijoje",
        "args": ["{upload}", "--activate"],
    }

    BUILTIN_ACTIONS["furnibox_43_log_notes"] = {
        **BUILTIN_ACTIONS["furnibox_43_create_revisions"],
        "title": "Furnibox #43 – įrašyti ECO audito pastabas",
        "description": "Įrašo patvirtintų pakeitimų santrauką į įsigaliojusių ECO vidines pastabas.",
        "confirmation_label": "Patvirtinu Furnibox #43 vidines ECO pastabas",
        "args": ["{upload}", "--log-notes"],
    }

ACTIONS = load_actions(
    BUILTIN_ACTIONS,
    enabled_actions=SETTINGS.enabled_actions,
    action_modules=SETTINGS.action_modules,
)
if pricing_scenario.enabled():
    ACTIONS[pricing_scenario.ACTION] = {
        "title": "Perskaičiuoti pagal V10 bazę",
        "description": "Taiko Tamaros įvestis ir pasirinktus tarifus, pateikia Excel ir palyginimą su galiojančiu V10.",
        "script": "pricing_scenario.py",
        "requires_upload": False,
        "collect_changed_outputs": False,
        "args": ["--settings", "{upload}", "--state-dir", str(STATE_DIR), "--output-dir", "{output_dir}"],
    }
app.config['REPORT_ACTIONS'] = ACTIONS
app.config['REPORT_PRICING_ENABLED'] = SETTINGS.show_pricing_nav


_jobs_lock = threading.Lock()

_active_processes: dict[
    str,
    subprocess.Popen[str],
] = {}

_reserved_jobs: set[str] = set()

_stop_requested: set[str] = set()

JOB_RESULT_MARKER = ".product-engine-result.json"
TERMINAL_JOB_STATUSES = {"PASS", "BLOCKED", "FAIL", "ERROR", "STOPPED"}


def utc_now() -> str:
    return datetime.now(
        timezone.utc
    ).isoformat()


def auth_enabled() -> bool:
    return bool(SETTINGS.web_password)


@app.context_processor
def product_engine_context() -> dict[str, Any]:
    return {"product_engine": SETTINGS, "bootstrap_manager_enabled": BOOTSTRAP_MANAGER_ENABLED, "scenario_enabled": pricing_scenario.enabled()}


@app.before_request
def require_login():
    if (
        request.endpoint
        in {
            "login",
            "health",
            "static",
        }
        or not auth_enabled()
    ):
        return None

    if not session.get("authenticated"):
        return redirect(
            url_for(
                "login",
                next=request.path,
            )
        )

    return None


@app.route(
    "/login",
    methods=["GET", "POST"],
)
def login():
    error = None

    if request.method == "POST":
        expected = SETTINGS.web_password

        if secrets.compare_digest(
            request.form.get(
                "password",
                "",
            ),
            expected,
        ):
            session["authenticated"] = True

            return redirect(
                request.args.get("next")
                or url_for("index")
            )

        error = "Neteisingas slaptažodis."

    return render_template(
        "login.html",
        error=error,
    )


@app.post("/logout")
def logout():
    session.clear()

    return redirect(
        url_for("login")
    )


def read_job(
    job_dir: Path,
) -> dict[str, Any]:
    return json.loads(
        (
            job_dir
            / "job.json"
        ).read_text(
            encoding="utf-8"
        )
    )


def write_job(
    job_dir: Path,
    payload: dict[str, Any],
) -> None:
    temporary = (
        job_dir
        / "job.json.tmp"
    )

    temporary.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temporary.replace(
        job_dir
        / "job.json"
    )


def discover_job_files(output_dir: Path) -> list[dict[str, str]]:
    """Return only user-facing files already published for a job."""
    if not output_dir.exists():
        return []
    return [
        {"name": path.name, "path": str(path)}
        for path in sorted(output_dir.iterdir())
        if path.is_file() and not path.name.startswith(".")
    ]


def read_job_result_marker(output_dir: Path) -> dict[str, Any] | None:
    marker = output_dir / JOB_RESULT_MARKER
    try:
        result = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if result.get("status") not in {"PASS", "BLOCKED"}:
        return None
    if not isinstance(result.get("return_code"), int):
        return None
    expected_code = 0 if result["status"] == "PASS" else 2
    if result["return_code"] != expected_code:
        return None
    return result


def recover_interrupted_jobs() -> list[str]:
    """Resolve persisted non-terminal jobs left behind by a process restart."""
    recovered = []
    with _jobs_lock:
        protected = set(_reserved_jobs) | set(_active_processes)

    for job_dir in RUN_DIR.iterdir():
        if not job_dir.is_dir() or job_dir.name in protected:
            continue
        try:
            job = read_job(job_dir)
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("status") not in {"QUEUED", "RUNNING", "STOPPING"}:
            continue

        output_dir = job_dir / "files"
        marker = read_job_result_marker(output_dir)
        files = discover_job_files(output_dir)
        if marker is not None:
            job.update(
                status=marker["status"],
                return_code=marker["return_code"],
                finished_at=marker.get("finished_at") or utc_now(),
                files=files,
            )
            job.pop("error", None)
        else:
            (output_dir / "Pricing_Explain_Index.sqlite").unlink(missing_ok=True)
            job.update(
                status="ERROR",
                finished_at=utc_now(),
                files=discover_job_files(output_dir),
                error="Paleidimas nutrūko perkraunant aplikaciją.",
            )
        write_job(job_dir, job)
        recovered.append(job_dir.name)
    return recovered


def list_jobs(action: str | None = None) -> list[dict[str, Any]]:
    jobs = []

    for job_dir in RUN_DIR.iterdir():
        if (
            job_dir.is_dir()
            and (
                job_dir
                / "job.json"
            ).exists()
        ):
            try:
                job = read_job(job_dir)
                if action is None or job.get("action") == action:
                    jobs.append(job)
            except (
                OSError,
                json.JSONDecodeError,
            ):
                continue

    jobs.sort(key=lambda item: item["created_at"], reverse=True)
    return jobs[:50] if action is None else jobs


def latest_upload() -> Path | None:
    files = [
        path
        for path in UPLOAD_DIR.glob("*.xlsx")
        if path.is_file()
    ]

    if not files:
        return None

    return max(
        files,
        key=lambda path: path.stat().st_mtime,
    )


def prune_completed_jobs(keep_per_action: int = 2) -> list[str]:
    """Delete only old completed run directories inside RUN_DIR."""
    just_recovered = set(recover_interrupted_jobs())
    grouped: dict[str, list[tuple[str, Path]]] = {}
    protected = set(_reserved_jobs) | set(_active_processes) | just_recovered
    latest_target = latest_full_target_dataset()
    if latest_target is not None:
        protected.add(latest_target.parent.parent.name)

    for job_dir in RUN_DIR.iterdir():
        if not job_dir.is_dir() or job_dir.name in protected:
            continue
        metadata = job_dir / "job.json"
        if not metadata.exists():
            continue
        try:
            job = read_job(job_dir)
        except (OSError, json.JSONDecodeError):
            continue
        action = str(job.get("action") or "unknown")
        if action == pricing_scenario.ACTION:
            continue
        grouped.setdefault(action, []).append(
            (str(job.get("created_at") or ""), job_dir)
        )

    removed = []
    run_root = RUN_DIR.resolve()
    for jobs in grouped.values():
        jobs.sort(key=lambda item: item[0], reverse=True)
        for _, job_dir in jobs[keep_per_action:]:
            resolved = job_dir.resolve()
            if resolved.parent != run_root:
                raise RuntimeError(f"Nesaugi run valymo vieta: {resolved}")
            shutil.rmtree(resolved)
            removed.append(job_dir.name)
    return removed


def _read_price_lists() -> list[dict[str, Any]]:
    try:
        payload = json.loads(PRICE_LIST_INDEX_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def _write_price_lists(items: list[dict[str, Any]]) -> None:
    temporary = PRICE_LIST_INDEX_PATH.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(PRICE_LIST_INDEX_PATH)


def _price_list_view(item: dict[str, Any]) -> dict[str, Any]:
    labels = {
        "active": "Galioja",
        "awaiting_confirmation": "Laukia patvirtinimo",
        "expired": "Nebegalioja",
    }
    return {**item, "status_label": labels.get(item.get("status"), "Nežinoma")}


def list_price_lists() -> list[dict[str, Any]]:
    return [
        _price_list_view(item)
        for item in sorted(
            _read_price_lists(),
            key=lambda item: item.get("uploaded_at", ""),
            reverse=True,
        )
    ]


def price_list_summary() -> dict[str, Any]:
    items = list_price_lists()
    return {
        "active": next((item for item in items if item["status"] == "active"), None),
        "awaiting": [
            item for item in items if item["status"] == "awaiting_confirmation"
        ],
    }


def latest_dataset() -> Path | None:
    shared_roots = {SETTINGS.shared_data_dir}
    legacy_shared_data = os.getenv("FURNIBOX_SHARED_DATA", "").strip()
    if legacy_shared_data:
        shared_roots.add(Path(legacy_shared_data))

    candidates: list[Path] = []

    for root in shared_roots:
        if root.exists():
            candidates.extend(
                root.glob(
                    "validated_datasets/**/*.json"
                )
            )

    candidates = [
        path
        for path in candidates
        if (
            "Validated_Product_Dataset"
            in path.name
            or path.name == "latest.json"
        )
    ]

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda path: path.stat().st_mtime,
    )


def latest_full_target_dataset() -> Path | None:
    candidates = []
    for path in RUN_DIR.glob("*/files/Furnibox_Target_Dataset.json"):
        metadata = path.parent.parent / "job.json"
        try:
            job = read_job(path.parent.parent)
        except (OSError, json.JSONDecodeError):
            continue
        if metadata.exists() and job.get("status") in {"PASS", "BLOCKED"}:
            candidates.append(path)
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def snapshot_outputs() -> dict[str, int]:
    result: dict[str, int] = {}

    roots = [
        BASE_DIR / "output",
        BASE_DIR / "validated_datasets",
    ]

    roots.append(SETTINGS.shared_data_dir)

    for root in roots:
        if not root.exists():
            continue

        for path in root.rglob("*"):
            if path.is_file():
                result[
                    str(path.resolve())
                ] = path.stat().st_mtime_ns

    return result


def collect_outputs(
    before: dict[str, int],
    destination: Path,
) -> list[dict[str, str]]:
    files = []

    for absolute, mtime in snapshot_outputs().items():
        source = Path(absolute)

        if before.get(absolute) == mtime:
            continue

        target = (
            destination
            / source.name
        )

        counter = 2

        while target.exists():
            target = (
                destination
                / (
                    f"{source.stem}_"
                    f"{counter}"
                    f"{source.suffix}"
                )
            )

            counter += 1

        shutil.copy2(
            source,
            target,
        )

        files.append(
            {
                "name": target.name,
                "path": str(target),
            }
        )

    return sorted(
        files,
        key=lambda item: item["name"],
    )


def run_job(
    job_id: str,
    action_key: str,
    upload: Path | None,
    so_number: str | None = None,
) -> None:
    job_dir = (
        RUN_DIR
        / job_id
    )

    output_dir = (
        job_dir
        / "files"
    )

    output_dir.mkdir(
        exist_ok=True
    )

    job = read_job(job_dir)

    action = ACTIONS[
        action_key
    ]

    before = snapshot_outputs()

    if action.get("module"):
        command = [
            sys.executable,
            "-u",
            "-m",
            action["module"],
        ]
    else:
        command = [
            sys.executable,
            "-u",
            str(
                BASE_DIR
                / action["script"]
            ),
        ]

    for argument in action.get(
        "args",
        [],
    ):
        command.append(
            argument.format(
                upload=(
                    str(upload)
                    if upload
                    else ""
                ),
                so_number=(
                    so_number
                    or ""
                ),
                output_dir=str(
                    output_dir
                ),
            )
        )

    if action.get("needs_dataset_arg") or action.get("needs_full_target_dataset_arg"):
        dataset = (
            latest_full_target_dataset()
            if action.get("needs_full_target_dataset_arg")
            else latest_dataset()
        )

        if dataset is None:
            job.update(
                status="ERROR",
                finished_at=utc_now(),
                error=(
                    "Pilnas Target Dataset dar nesukurtas. "
                    "Pirmiausia paleiskite Reform kainodaros atnaujinimą."
                ),
            )

            write_job(
                job_dir,
                job,
            )

            with _jobs_lock:
                _reserved_jobs.discard(
                    job_id
                )

            return

        command.extend(
            [
                "--dataset",
                str(dataset),
                "--output-dir",
                str(output_dir),
            ]
        )

    env = os.environ.copy()

    env["PRODUCT_ENGINE_ENVIRONMENT"] = SETTINGS.environment
    env["FURNIBOX_ENVIRONMENT"] = SETTINGS.environment

    env[
        "PYTHONUTF8"
    ] = "1"

    shared_data = str(SHARED_DATA_DIR)

    # A job must read the exact same persisted pricing registry that the web
    # application writes.  Do not retain stale process-level aliases here.
    env["PRODUCT_ENGINE_SHARED_DATA_DIR"] = shared_data
    env["FURNIBOX_SHARED_DATA"] = shared_data
    env["FURNIBOX_SHARED_DATA_DIR"] = shared_data

    log_path = (
        job_dir
        / "run.log"
    )

    job.update(
        status="RUNNING",
        started_at=utc_now(),
    )

    write_job(
        job_dir,
        job,
    )

    try:
        with log_path.open(
            "w",
            encoding="utf-8",
        ) as log:
            with _jobs_lock:
                process = None
                if job_id not in _stop_requested:
                    process = subprocess.Popen(
                        command,
                        cwd=BASE_DIR,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        text=True,
                        start_new_session=True,
                    )
                    _active_processes[
                        job_id
                    ] = process

            if process is None:
                job.update(
                    status="STOPPED",
                    return_code=None,
                    finished_at=utc_now(),
                    files=discover_job_files(output_dir),
                )
                return

            return_code = (
                process.wait()
            )

        files = (
            collect_outputs(before, output_dir)
            if action.get("collect_changed_outputs", True)
            else []
        )

        known_paths = {
            item["path"]
            for item in files
        }

        for path in sorted(
            output_dir.iterdir()
        ):
            if (
                path.is_file()
                and not path.name.startswith(".")
                and str(path)
                not in known_paths
            ):
                files.append(
                    {
                        "name": path.name,
                        "path": str(path),
                    }
                )

        blocked_return_codes = set(action.get("blocked_return_codes", []))
        with _jobs_lock:
            was_stopped = job_id in _stop_requested
        marker = read_job_result_marker(output_dir)
        status = (
            "STOPPED"
            if was_stopped
            else (
                marker["status"]
                if marker is not None
                else (
                    "PASS"
                    if return_code == 0
                    else (
                        "BLOCKED"
                        if return_code in blocked_return_codes
                        else "FAIL"
                    )
                )
            )
        )
        job.update(
            status=status,
            return_code=return_code,
            finished_at=utc_now(),
            files=files,
        )

    except BaseException as exc:
        job.update(
            status="ERROR",
            finished_at=utc_now(),
            files=discover_job_files(output_dir),
            error=str(exc),
        )

    finally:
        with _jobs_lock:
            _active_processes.pop(
                job_id,
                None,
            )

            _reserved_jobs.discard(
                job_id
            )

            _stop_requested.discard(
                job_id
            )

        if job.get("status") not in TERMINAL_JOB_STATUSES:
            job.update(
                status="ERROR",
                finished_at=utc_now(),
                files=discover_job_files(output_dir),
                error="Paleidimas baigėsi be galutinės būsenos.",
            )

        write_job(
            job_dir,
            job,
        )


recover_interrupted_jobs()


@app.get("/")
def index():
    return render_template(
        "index.html",
        actions=ACTIONS,
        jobs=list_jobs(),
        upload=latest_upload(),
        dataset=latest_dataset(),
        auth_enabled=auth_enabled(),
        show_bom_workspace=SETTINGS.show_bom_workspace,
        price_lists=price_list_summary(),
    )


@app.get("/price-lists")
def price_lists():
    return render_template("price_lists.html", price_lists=list_price_lists())


@app.post("/price-lists")
def upload_price_list():
    file = request.files.get("file")
    name = request.form.get("name", "").strip()
    status = request.form.get("status", "awaiting_confirmation")
    effective_date = request.form.get("effective_date", "").strip()
    sent_date = request.form.get("sent_date", "").strip()

    if file is None or not file.filename:
        abort(400, "Nepasirinktas kainoraščio failas.")
    if status not in {"active", "awaiting_confirmation"}:
        abort(400, "Neteisinga kainoraščio būsena.")
    if status == "active" and not effective_date:
        abort(400, "Galiojančiam kainoraščiui būtina įsigaliojimo data.")

    original_name = secure_filename(file.filename)
    if not original_name:
        abort(400, "Neteisingas failo pavadinimas.")
    item_id = uuid.uuid4().hex
    stored_name = f"{item_id}_{original_name}"
    file.save(PRICE_LIST_DIR / stored_name)

    items = _read_price_lists()
    if status == "active":
        for item in items:
            if item.get("status") == "active":
                item["status"] = "expired"
                item["expired_at"] = effective_date

    items.append(
        {
            "id": item_id,
            "name": name or Path(original_name).stem,
            "original_name": original_name,
            "stored_name": stored_name,
            "status": status,
            "effective_date": effective_date or None,
            "sent_date": sent_date or None,
            "confirmed_at": utc_now() if status == "active" else None,
            "uploaded_at": utc_now(),
        }
    )
    _write_price_lists(items)
    flash("Kainoraštis išsaugotas.")
    return redirect(url_for("price_lists"))


@app.post("/price-lists/<item_id>/activate")
def activate_price_list(item_id: str):
    effective_date = request.form.get("effective_date", "").strip()
    if not effective_date:
        abort(400, "Nurodykite įsigaliojimo datą.")

    items = _read_price_lists()
    selected = next((item for item in items if item.get("id") == item_id), None)
    if selected is None:
        abort(404)
    for item in items:
        if item.get("status") == "active":
            item["status"] = "expired"
            item["expired_at"] = effective_date
    selected["status"] = "active"
    selected["effective_date"] = effective_date
    selected["confirmed_at"] = utc_now()
    _write_price_lists(items)
    flash("Kainoraštis pažymėtas kaip galiojantis.")
    return redirect(url_for("price_lists"))


@app.get("/price-lists/<item_id>/download")
def download_price_list(item_id: str):
    item = next(
        (item for item in _read_price_lists() if item.get("id") == item_id), None
    )
    if item is None:
        abort(404)
    path = PRICE_LIST_DIR / secure_filename(item["stored_name"])
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=item["original_name"])


@app.get("/purchase-pricing")
def purchase_pricing():
    parameters = (
        load_cabinet_parts_parameters(
            CABINET_PARTS_PARAMETERS_PATH
        )
    )

    purchase_price_adjustments = (
        load_purchase_price_adjustments(
            PURCHASE_PRICE_ADJUSTMENTS_PATH
        )
    )

    adjustment_query = request.args.get(
        "adjustment_q",
        "",
    ).strip()

    adjustment_rows = [
        {
            "sku": sku,
            **document,
        }
        for sku, document
        in purchase_price_adjustments.items()
    ]

    if adjustment_query:
        query = adjustment_query.casefold()

        adjustment_rows = [
            row
            for row in adjustment_rows
            if (
                query
                in row["sku"].casefold()
                or query
                in row["comment"].casefold()
            )
        ]

    return render_template(
        "purchase_pricing.html",
        parameters=parameters,
        adjustment_rows=adjustment_rows[:200],
        adjustment_total=len(
            purchase_price_adjustments
        ),
        adjustment_query=adjustment_query,
    )


def _latest_job_for(action: str) -> dict[str, Any] | None:
    return next(
        (
            job
            for job in list_jobs()
            if job.get("action") == action
        ),
        None,
    )


def _job_file(job: dict[str, Any] | None, *names: str) -> Path | None:
    if not job:
        return None
    by_name = {
        str(item.get("name")): Path(str(item.get("path")))
        for item in job.get("files", [])
        if item.get("name") and item.get("path")
    }
    for name in names:
        path = by_name.get(name)
        if path and path.exists() and path.is_file():
            return path
    return None


def _sheet_rows(path: Path, sheet_name: str) -> list[dict[str, Any]]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            return []
        rows = workbook[sheet_name].iter_rows(values_only=True)
        header = next(rows, ())
        names = [str(value or "").strip() for value in header]
        return [
            dict(zip(names, values))
            for values in rows
            if any(value not in (None, "") for value in values)
        ]
    finally:
        workbook.close()


def _read_pricing_workbook_match(
    path: Path,
    normalized: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only matching rows; never materialize the large trace sheet."""
    workbook = load_workbook(path, data_only=True, read_only=True)
    match = None
    trace: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    try:
        if "PRICE RESULTS" not in workbook.sheetnames:
            return match, trace, candidates
        rows = workbook["PRICE RESULTS"].iter_rows(values_only=True)
        names = [str(value or "").strip() for value in next(rows, ())]
        for values in rows:
            row = dict(zip(names, values))
            sku = str(row.get("SKU") or "").strip()
            if normalized in sku.casefold() and len(candidates) < 20:
                candidates.append({"sku": sku, "name": row.get("Name") or ""})
            if sku.casefold() == normalized:
                match = {
                    "sku": sku,
                    "name": row.get("Name") or "",
                    "position_type": row.get("Position Type") or "",
                    "category": row.get("Product Category") or "",
                    "cost": row.get("Component / Purchase Cost"),
                    "addons": row.get("Pricing Add-ons Total"),
                    "adjustment": row.get("Adjustment Amount"),
                    "final": row.get("Final Reform SO Unit Price"),
                    "markup_percent": row.get("Final Markup Percent", 0),
                    "markup_amount": row.get("Final Markup Amount", 0),
                    "status": row.get("Control Status") or "",
                    "rules": row.get("Applied Rule IDs") or "",
                    "issues": row.get("Issues / Review Reason") or "",
                }

        if match and "PRICE TRACE" in workbook.sheetnames:
            rows = workbook["PRICE TRACE"].iter_rows(values_only=True)
            names = [str(value or "").strip() for value in next(rows, ())]
            found = False
            for values in rows:
                row = dict(zip(names, values))
                sku = str(row.get("SKU") or "").strip().casefold()
                if sku == normalized:
                    trace.append(row)
                    found = True
                elif found:
                    # pricing_control writes every SKU trace as one contiguous block.
                    break
        return match, trace, candidates
    finally:
        workbook.close()


def _read_pricing_index_match(
    path: Path,
    normalized: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        found = connection.execute(
            "SELECT payload FROM price_result WHERE sku_key = ?", (normalized,)
        ).fetchone()
        trace_rows = (
            connection.execute(
                "SELECT payload FROM price_trace WHERE sku_key = ? ORDER BY step_number",
                (normalized,),
            ).fetchall()
            if found else []
        )
        safe_fragment = normalized.replace("%", "").replace("_", "")
        suggestions = connection.execute(
            "SELECT sku, payload FROM price_result WHERE sku_key LIKE ? LIMIT 20",
            (f"%{safe_fragment}%",),
        ).fetchall()
        raw = json.loads(found[0]) if found else None
        match = None
        if raw:
            match = {
                "sku": raw.get("SKU") or "",
                "name": raw.get("Name") or "",
                "position_type": raw.get("Position Type") or "",
                "category": raw.get("Product Category") or "",
                "cost": raw.get("Component / Purchase Cost"),
                "addons": raw.get("Pricing Add-ons Total"),
                "adjustment": raw.get("Adjustment Amount"),
                "final": raw.get("Final Reform SO Unit Price"),
                "markup_percent": raw.get("Final Markup Percent", 0),
                "markup_amount": raw.get("Final Markup Amount", 0),
                "status": raw.get("Control Status") or "",
                "rules": raw.get("Applied Rule IDs") or "",
                "issues": raw.get("Issues / Review Reason") or "",
            }
        return (
            match,
            [json.loads(row[0]) for row in trace_rows],
            [
                {"sku": sku, "name": json.loads(payload).get("Name") or ""}
                for sku, payload in suggestions
            ],
        )
    finally:
        connection.close()


def _read_target_dataset_match(path: Path, normalized: str) -> dict[str, Any] | None:
    document = json.loads(path.read_text(encoding="utf-8"))
    for product in document.get("products") or []:
        sku = str(product.get("sku") or "").strip()
        if sku.casefold() != normalized:
            continue
        return {
            "sku": sku,
            "name": product.get("name_2") or product.get("name") or "",
            "position_type": "BOM",
            "category": product.get("product_type") or product.get("reform_category") or "",
            "cost": None,
            "addons": None,
            "adjustment": None,
            "final": None,
            "status": "NEĮTRAUKTAS",
            "rules": "",
            "issues": (
                "Produktas yra aktualiame Target Dataset, bet nepateko į "
                "paskutinio run'o kainodaros rezultatą."
            ),
        }
    return None


def _search_latest_pricing(job: dict[str, Any] | None, query: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "query": query,
        "match": None,
        "trace": [],
        "suggestions": [],
        "source_job": job,
    }
    normalized = query.strip().casefold()
    if not normalized or not job:
        return result

    pricing_path = _job_file(
        job,
        "Reform_SO_Line_Prices.xlsx",
        "Reform_SO_Line_Prices_COMPLETE_ONLY.xlsx",
    )
    blocker_path = _job_file(job, "Reform_Pricing_BLOCKED.xlsx")
    index_path = _job_file(job, "Pricing_Explain_Index.sqlite")
    dataset_path = _job_file(job, "Furnibox_Target_Dataset.json")

    pricing_match = None
    pricing_trace: list[dict[str, Any]] = []
    pricing_candidates: list[dict[str, Any]] = []
    if index_path:
        pricing_match, pricing_trace, pricing_candidates = (
            _read_pricing_index_match(index_path, normalized)
        )
    elif pricing_path:
        pricing_match, pricing_trace, pricing_candidates = (
            _read_pricing_workbook_match(pricing_path, normalized)
        )
    blockers = _sheet_rows(blocker_path, "BLOCKERS") if blocker_path else []
    candidates: list[dict[str, Any]] = pricing_candidates
    result["match"] = pricing_match

    for row in blockers:
        sku = str(row.get("SKU") or "").strip()
        if normalized in sku.casefold():
            candidates.append({"sku": sku, "name": ""})
        if sku.casefold() == normalized:
            result["match"] = {
                "sku": sku,
                "name": "",
                "position_type": row.get("Position Type") or "",
                "category": "",
                "cost": None,
                "addons": None,
                "adjustment": None,
                "final": None,
                "status": row.get("Status") or "BLOCKED",
                "rules": "R006",
                "issues": row.get("Issues") or "",
            }

    if result["match"] is None and dataset_path:
        result["match"] = _read_target_dataset_match(dataset_path, normalized)

    if result["match"] and pricing_path:
        result["trace"] = pricing_trace
        result["materials"] = [
            row for row in result["trace"]
            if str(row.get("Step Type") or "").upper() == "MATERIAL"
        ]
        for row in result["materials"]:
            row["Source Label"] = _price_source_label(row.get("Source"))
        result["tariffs"] = [
            row for row in result["trace"]
            if str(row.get("Step Type") or "").upper() == "PRICING ADD-ON"
        ]
    else:
        result["materials"] = []
        result["tariffs"] = []

    seen = set()
    for candidate in candidates:
        key = candidate["sku"].casefold()
        if key not in seen:
            result["suggestions"].append(candidate)
            seen.add(key)
        if len(result["suggestions"]) == 20:
            break
    return result


def _price_source_label(source: Any) -> str:
    labels = {
        "CABINET PART CALCULATION": "Apskaičiuota Cabinet Part kaina",
        "APPROVED PURCHASE PRICE ADJUSTMENT": "Patvirtinta koreguota pirkimo kaina",
        "APPROVED PURCHASE PRICE ADJUSTMENT × REFORM MARKUP": (
            "Patvirtinta koreguota pirkimo kaina × Reform koeficientas"
        ),
        "LAST PURCHASE PRICE × REFORM MARKUP": (
            "Paskutinė pirkimo kaina × Reform koeficientas"
        ),
        "LAST PURCHASE PRICE": "Paskutinė pirkimo kaina",
    }
    normalized = str(source or "").strip().upper()
    return labels.get(normalized, str(source or "").strip())


PRICING_RULE_LABELS = {
    "R001": (
        "Tiesioginė komponento kaina",
        "Panaudota paruošta faktinė arba patvirtinta pakoreguota pirkimo kaina.",
    ),
    "R002": (
        "Komponentų savikaina pagal BOM",
        "Savikaina gauta sudėjus BOM komponentų kainas, padaugintas iš jų kiekių.",
    ),
    "R003": (
        "Kategorijos darbų ir aptarnavimo priedai",
        "Pridėti kategorijai nustatyti surinkimo, sandėliavimo, pakavimo ir kiti tarifai.",
    ),
    "R004": (
        "Bendra priedų korekcija",
        "Bendras korekcijos procentas pritaikytas tik kainodaros priedams, ne komponentų savikainai.",
    ),
    "R005": (
        "Vidinio gamybos produkto savikaina",
        "APACK, HRD-A arba Shelf-PP komponentai įtraukti per jų vidinę BOM struktūrą.",
    ),
    "R006": (
        "Trūkstamų duomenų saugiklis",
        "Kaina blokuojama, kai nėra patikimos tiesioginės kainos arba išsprendžiamos BOM struktūros.",
    ),
    "R007": (
        "Ne BOM produkto kaina",
        "Prie pirkimo kainos pridėti paruošimo, sandėliavimo, maišelio ir lipduko tarifai.",
    ),
}


def _rule_explanations(match: dict[str, Any] | None) -> list[dict[str, str]]:
    if not match:
        return []
    result = []
    for rule_id in str(match.get("rules") or "").split(","):
        rule_id = rule_id.strip()
        if not rule_id:
            continue
        title, explanation = PRICING_RULE_LABELS.get(
            rule_id,
            ("Techninė kainodaros taisyklė", "Taisyklės paaiškinimas dar neaprašytas."),
        )
        result.append({"id": rule_id, "title": title, "explanation": explanation})
    return result


@app.get("/pricing-control")
def pricing_control():
    config = load_config(SO_PRICING_CONFIG_PATH)
    parameters = load_cabinet_parts_parameters(
        CABINET_PARTS_PARAMETERS_PATH
    )
    adjustments = load_purchase_price_adjustments(
        PURCHASE_PRICE_ADJUSTMENTS_PATH
    )

    parameter_updated_at = None
    if CABINET_PARTS_PARAMETERS_PATH.exists():
        parameter_updated_at = datetime.fromtimestamp(
            CABINET_PARTS_PARAMETERS_PATH.stat().st_mtime,
            timezone.utc,
        ).isoformat()

    pricing_job = _latest_job_for("refresh_reform_pricing")
    sku_query = request.args.get("sku", "").strip()
    sku_search = _search_latest_pricing(pricing_job, sku_query)
    table_data = pricing_snapshot(_job_file(pricing_job, "Reform_SO_Line_Prices.xlsx", "Reform_SO_Line_Prices_COMPLETE_ONLY.xlsx"))
    summary_query = request.args.get("filter", "").strip()
    try:
        summary_page = int(request.args.get("page", "1"))
    except ValueError:
        summary_page = 1

    return render_template(
        "pricing_control.html",
        config=config,
        parameters=parameters,
        adjustment_total=len(adjustments),
        pricing_job=pricing_job,
        sku_search=sku_search,
        price_steps=pricing_steps(table_data, sku_search["match"], sku_search.get("trace", [])),
        price_summary=pricing_summary(table_data, summary_query, summary_page),
        table_addons=TABLE_ADDONS,
        rule_explanations=_rule_explanations(sku_search["match"]),
        rule_catalog=[
            {"id": rule_id, "title": values[0], "explanation": values[1]}
            for rule_id, values in PRICING_RULE_LABELS.items()
        ],
        lifecycle_job=_latest_job_for("product_lifecycle_audit"),
        parameter_updated_at=parameter_updated_at,
    )


@app.post("/pricing-control/manual-values")
def update_pricing_control_manual_values():
    document = {
        "back_rate_per_m2": form_number("back_rate_per_m2"),
        "processing_rate_per_m2": form_number("processing_rate_per_m2"),
        "ww_material_rate_per_m2": form_number("ww_material_rate_per_m2"),
        "bb_material_rate_per_m2": form_number("bb_material_rate_per_m2"),
        "no_material_rate_per_m2": form_number("no_material_rate_per_m2"),
        "small_part_threshold_m2": form_number("small_part_threshold_m2"),
        "small_part_surcharge": form_number("small_part_surcharge"),
        "furnix_markup_percent": form_number("furnix_markup_percent"),
        "output_decimals": request.form.get("output_decimals", "").strip(),
    }

    try:
        parameters = validate_cabinet_parts_parameters(document)
        adjustment_percent = form_number("adjustment_percent")
        if not -100 < adjustment_percent <= 0:
            raise ValueError(
                "Bendra BOM korekcija turi būti didesnė nei -100 % "
                "ir ne didesnė nei 0 %."
            )

        config = load_config(SO_PRICING_CONFIG_PATH)
        config["adjustment_rate"] = adjustment_percent / 100

        # Validate both groups before either application-owned file is changed.
        config = validate_config(config)

        save_cabinet_parts_parameters(
            CABINET_PARTS_PARAMETERS_PATH,
            parameters,
        )
        save_config(SO_PRICING_CONFIG_PATH, config)
    except ValueError as exc:
        abort(400, str(exc))

    flash(
        "Rankiniu būdu valdomos kainodaros reikšmės išsaugotos. "
        "Naujos reikšmės bus naudojamos kitame kainodaros paleidime."
    )
    return redirect(url_for("pricing_control") + "#manual-values")


@app.post("/purchase-pricing")
def update_purchase_pricing():
    document = {
        "back_rate_per_m2": form_number(
            "back_rate_per_m2"
        ),
        "processing_rate_per_m2": form_number(
            "processing_rate_per_m2"
        ),
        "ww_material_rate_per_m2": form_number(
            "ww_material_rate_per_m2"
        ),
        "bb_material_rate_per_m2": form_number(
            "bb_material_rate_per_m2"
        ),
        "no_material_rate_per_m2": form_number(
            "no_material_rate_per_m2"
        ),
        "small_part_threshold_m2": form_number(
            "small_part_threshold_m2"
        ),
        "small_part_surcharge": form_number(
            "small_part_surcharge"
        ),
        "furnix_markup_percent": form_number(
            "furnix_markup_percent"
        ),
        "output_decimals": request.form.get(
            "output_decimals",
            "",
        ).strip(),
    }

    try:
        parameters = (
            validate_cabinet_parts_parameters(
                document
            )
        )

        save_cabinet_parts_parameters(
            CABINET_PARTS_PARAMETERS_PATH,
            parameters,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    flash(
        "Pirkimo kainodaros parametrai išsaugoti."
    )

    return redirect(
        url_for(
            "purchase_pricing"
        )
    )


@app.post(
    "/purchase-pricing/adjustments/excel-preview"
)
def preview_purchase_price_excel():
    file = request.files.get("file")

    if file is None or not file.filename:
        abort(
            400,
            "Pasirinkite pirkimo kainų Excel failą.",
        )

    filename = secure_filename(file.filename)

    if Path(filename).suffix.lower() != ".xlsx":
        abort(
            400,
            "Leidžiamas tik .xlsx failas.",
        )

    import_id = uuid.uuid4().hex

    excel_path = (
        PURCHASE_PRICE_IMPORT_DIR
        / f"{import_id}.xlsx"
    )

    metadata_path = (
        PURCHASE_PRICE_IMPORT_DIR
        / f"{import_id}.json"
    )

    file.save(excel_path)

    try:
        excel_adjustments = (
            load_purchase_price_excel_adjustments(
                excel_path
            )
        )

        current_adjustments = (
            load_purchase_price_adjustments(
                PURCHASE_PRICE_ADJUSTMENTS_PATH
            )
        )

        preview_rows = build_adjustment_preview(
            excel_adjustments,
            current_adjustments,
        )

        summary = summarize_preview(
            preview_rows
        )

        changed_rows = [
            row
            for row in preview_rows
            if row.status != "SAME"
        ]

        metadata_path.write_text(
            json.dumps(
                {
                    "source_filename": filename,
                    "created_at": utc_now(),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        return render_template(
            "purchase_price_adjustments_preview.html",
            import_id=import_id,
            source_filename=filename,
            summary=summary,
            rows=changed_rows[:500],
            changed_total=len(changed_rows),
        )

    except (ValueError, OSError) as exc:
        excel_path.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)
        abort(400, str(exc))


@app.post(
    "/purchase-pricing/adjustments/excel-apply/<import_id>"
)
def apply_purchase_price_excel(import_id: str):
    safe_import_id = secure_filename(import_id)

    if (
        not safe_import_id
        or safe_import_id != import_id
    ):
        abort(404)

    excel_path = (
        PURCHASE_PRICE_IMPORT_DIR
        / f"{import_id}.xlsx"
    )

    metadata_path = (
        PURCHASE_PRICE_IMPORT_DIR
        / f"{import_id}.json"
    )

    if (
        not excel_path.exists()
        or not metadata_path.exists()
    ):
        abort(
            404,
            "Excel peržiūra neberasta. Įkelkite failą iš naujo.",
        )

    try:
        metadata = json.loads(
            metadata_path.read_text(
                encoding="utf-8"
            )
        )

        excel_adjustments = (
            load_purchase_price_excel_adjustments(
                excel_path
            )
        )

        current_adjustments = (
            load_purchase_price_adjustments(
                PURCHASE_PRICE_ADJUSTMENTS_PATH
            )
        )

        preview_rows = build_adjustment_preview(
            excel_adjustments,
            current_adjustments,
        )

        rows_to_apply = [
            row
            for row in preview_rows
            if row.status in {
                "NEW",
                "CHANGED",
            }
        ]

        if not rows_to_apply:
            flash(
                "Pirkimo kainų Excel neturi naujų ar pakeistų kainų."
            )
            return redirect(
                url_for("purchase_pricing")
                + "#purchase-price-adjustments"
            )

        if PURCHASE_PRICE_ADJUSTMENTS_PATH.exists():
            backup_dir = (
                STATE_DIR
                / "shared_data"
                / "backups"
            )
            backup_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            timestamp = datetime.now().strftime(
                "%Y%m%d_%H%M%S_%f"
            )

            backup_path = (
                backup_dir
                / f"purchase_price_adjustments_{timestamp}.json"
            )

            shutil.copy2(
                PURCHASE_PRICE_ADJUSTMENTS_PATH,
                backup_path,
            )

        source_filename = str(
            metadata.get(
                "source_filename",
                "Pirkimo kainų Excel",
            )
        )

        for row in rows_to_apply:
            current_adjustments[row.sku] = {
                "adjusted_purchase_price":
                    row.new_adjustment,
                "comment": (
                    "Imported from "
                    f"{source_filename}"
                ),
            }

        save_purchase_price_adjustments(
            PURCHASE_PRICE_ADJUSTMENTS_PATH,
            current_adjustments,
        )

        flash(
            f"Pritaikyta {len(rows_to_apply)} "
            "Pirkimo kainų pakeitimų."
        )

    except (
        ValueError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        abort(400, str(exc))

    finally:
        excel_path.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)

    return redirect(
        url_for("purchase_pricing")
        + "#purchase-price-adjustments"
    )


@app.post(
    "/purchase-pricing/adjustments/<path:sku>"
)
def update_purchase_price_adjustment(
    sku: str,
):
    adjustments = (
        load_purchase_price_adjustments(
            PURCHASE_PRICE_ADJUSTMENTS_PATH
        )
    )

    if sku not in adjustments:
        abort(404)

    try:
        adjustments[sku] = (
            validate_purchase_price_adjustment(
                sku,
                {
                    "adjusted_purchase_price":
                        request.form.get(
                            "adjusted_purchase_price",
                            "",
                        ),
                    "comment":
                        request.form.get(
                            "comment",
                            "",
                        ),
                },
            )
        )

        save_purchase_price_adjustments(
            PURCHASE_PRICE_ADJUSTMENTS_PATH,
            adjustments,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    flash(
        f"Pirkimo kainos korekcija "
        f"{sku} išsaugota."
    )

    query = request.form.get(
        "return_query",
        "",
    ).strip()

    return redirect(
        url_for(
            "purchase_pricing",
            adjustment_q=query,
        )
        + "#purchase-price-adjustments"
    )


@app.get(
    "/purchase-pricing/adjustments/export"
)
def export_purchase_price_adjustments():
    if not PURCHASE_PRICE_ADJUSTMENTS_PATH.exists():
        abort(
            404,
            "Tamaros korekcijų saugykla dar nesukurta.",
        )

    return send_file(
        PURCHASE_PRICE_ADJUSTMENTS_PATH,
        as_attachment=True,
        download_name=(
            "purchase_price_adjustments.json"
        ),
    )


@app.post(
    "/purchase-pricing/adjustments/import"
)
def import_purchase_price_adjustments():
    file = request.files.get(
        "file"
    )

    if (
        file is None
        or not file.filename
    ):
        abort(
            400,
            "Pasirinkite Tamaros korekcijų JSON failą.",
        )

    filename = secure_filename(
        file.filename
    )

    if (
        Path(filename).suffix.lower()
        != ".json"
    ):
        abort(
            400,
            "Leidžiamas tik .json failas.",
        )

    temporary_path = (
        UPLOAD_DIR
        / (
            "purchase_price_adjustments_import_"
            f"{uuid.uuid4().hex}.json"
        )
    )

    file.save(
        temporary_path
    )

    try:
        adjustments = (
            load_purchase_price_adjustments(
                temporary_path
            )
        )

        if not adjustments:
            abort(
                400,
                (
                    "Importuojamas Tamaros korekcijų "
                    "failas neturi nė vienos korekcijos."
                ),
            )

        if PURCHASE_PRICE_ADJUSTMENTS_PATH.exists():
            backup_dir = (
                STATE_DIR
                / "shared_data"
                / "backups"
            )

            backup_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            timestamp = (
                datetime.now().strftime(
                    "%Y%m%d_%H%M%S"
                )
            )

            backup_path = (
                backup_dir
                / (
                    "purchase_price_adjustments_"
                    f"{timestamp}.json"
                )
            )

            shutil.copy2(
                PURCHASE_PRICE_ADJUSTMENTS_PATH,
                backup_path,
            )

        save_purchase_price_adjustments(
            PURCHASE_PRICE_ADJUSTMENTS_PATH,
            adjustments,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    finally:
        temporary_path.unlink(
            missing_ok=True
        )

    flash(
        f"Importuotos {len(adjustments)} "
        "Tamaros pirkimo kainų korekcijos."
    )

    return redirect(
        url_for(
            "purchase_pricing"
        )
        + "#purchase-price-adjustments"
    )


@app.get("/pricing-rules")
def pricing_rules():
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    query = request.args.get(
        "q",
        "",
    ).strip().casefold()

    assignments = document[
        "bom_skus"
    ]

    if query:
        assignments = [
            row
            for row in assignments
            if query
            in " ".join(
                str(value)
                for value
                in row.values()
            ).casefold()
        ]

    bom_counts = {}

    for row in document[
        "bom_skus"
    ]:
        category_id = row[
            "category_id"
        ]

        bom_counts[
            category_id
        ] = (
            bom_counts.get(
                category_id,
                0,
            )
            + 1
        )

    non_bom_counts = {}

    for row in document[
        "non_bom_skus"
    ]:
        category_id = row[
            "category_id"
        ]

        non_bom_counts[
            category_id
        ] = (
            non_bom_counts.get(
                category_id,
                0,
            )
            + 1
        )

    return render_template(
        "pricing_rules.html",
        config=document,
        assignments=assignments,
        bom_counts=bom_counts,
        non_bom_counts=non_bom_counts,
        configured=(
            SO_PRICING_CONFIG_PATH.exists()
        ),
        query=request.args.get(
            "q",
            "",
        ).strip(),
    )


@app.get("/pricing-scenario/comparison", defaults={"job_id": None})
@app.get("/pricing-scenario/comparison/<job_id>")
def pricing_scenario_comparison(job_id):
    if not pricing_scenario.enabled():
        abort(404)

    if job_id is None:
        project, _ = selected_pricing_project(request.args.get("project"))
        for job in pricing_project_history(project):
            if (
                job.get("status") == "PASS"
                and _job_file(job, "Reform_palyginimas_su_V10.csv")
                and _job_file(job, "Reform_SO_Line_Prices.xlsx")
            ):
                return redirect(url_for("pricing_scenario_comparison", job_id=job["id"]))
        return render_template("pricing_scenario_comparison.html", job=None)

    job_dir = RUN_DIR / secure_filename(job_id)
    if not (job_dir / "job.json").is_file() or job_dir.name != job_id:
        abort(404)
    job = read_job(job_dir)
    if job.get("action") != pricing_scenario.ACTION or job.get("status") != "PASS":
        abort(404)
    comparison_file = _job_file(job, "Reform_palyginimas_su_V10.csv")
    workbook = _job_file(job, "Reform_SO_Line_Prices.xlsx")
    reference = STATE_DIR / pricing_scenario.V10_REFERENCE_PATH
    if not comparison_file or not workbook or not reference.is_file():
        abort(404, "Kainoraščio palyginimo failai nepasiekiami.")

    def number(value):
        return Decimal(value.replace(",", ".")) if value else None

    # The export lists only differences. Restore equal rows from the exact V10 baseline.
    entries = {
        sku: (price, price, Decimal(0) if price is not None else None,
              Decimal(0) if price else None, status, status)
        for sku, (price, status) in pricing_scenario.read_prices(reference).items()
    }
    directions = {}
    with comparison_file.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, delimiter=";")
        next(reader)
        for sku, old, new, delta, percent, old_status, new_status in reader:
            change = number(delta)
            entries[sku] = (number(old), number(new), change, number(percent), old_status, new_status)
            directions[sku] = "up" if change and change > 0 else "down" if change and change < 0 else "other"

    query = request.args.get("q", "").strip()
    direction = request.args.get("direction", "")
    matching = [
        (sku, entries[sku], directions.get(sku, "same"))
        for sku in sorted(entries, key=str.casefold)
        if query.casefold() in sku.casefold()
        and (not direction or directions.get(sku, "same") == direction)
    ]
    page_size = 40
    pages = max(1, (len(matching) + page_size - 1) // page_size)
    page = max(1, min(pages, request.args.get("page", 1, type=int)))
    start = (page - 1) * page_size
    return render_template(
        "pricing_scenario_comparison.html", job=job, workbook=workbook.name,
        comparison_file=comparison_file.name,
        rows=matching[start:start + page_size], count=len(matching),
        total=len(entries), same=len(entries) - len(directions),
        increased=sum(value == "up" for value in directions.values()),
        decreased=sum(value == "down" for value in directions.values()),
        other=sum(value == "other" for value in directions.values()),
        query=query, direction=direction, page=page, pages=pages,
        first=start + 1, last=min(start + page_size, len(matching)),
    )


@app.get("/pricing-scenario/tamara-source")
def download_scenario_tamara_source():
    if not pricing_scenario.enabled():
        abort(404)
    path = STATE_DIR / pricing_scenario.TAMARA_INPUT_DIR / pricing_scenario.TAMARA_SOURCE_NAME
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=path.name)


def selected_pricing_project(project):
    project = pricing_scenario.INITIAL_PROJECT if project is None else project
    try:
        return project, pricing_scenario.project_directory(SHARED_DATA_DIR, project)
    except ValueError as error:
        abort(400, str(error))
    except FileNotFoundError:
        abort(404, "Kainoraščio projektas nerastas.")


def pricing_project_history(project):
    history = []
    for job in list_jobs(pricing_scenario.ACTION):
        if (job.get("pricing_project") or pricing_scenario.INITIAL_PROJECT) != project:
            continue
        settings = job.get("scenario_parameters")
        if settings is None:
            try:
                path = RUN_DIR / job["id"] / "pricing-scenario.json"
                if not path.is_file():
                    path = RUN_DIR / job["id"] / "files" / "Pricing_scenario_parameters.json"
                settings = pricing_scenario.validate(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                settings = None
        history.append(dict(job, scenario_parameters=settings))
    return history


@app.post("/pricing-scenario/projects")
def create_pricing_project():
    if not pricing_scenario.enabled():
        abort(404)
    project = request.form.get("effective_date", "")
    try:
        pricing_scenario.project_directory(SHARED_DATA_DIR, project, create=True)
    except ValueError as error:
        abort(400, str(error))
    except FileExistsError:
        flash("Šios datos kainoraščio projektas jau yra.")
    return redirect(url_for("pricing_scenario_page", project=project))


@app.get("/pricing-scenario")
def pricing_scenario_page():
    if not pricing_scenario.enabled():
        abort(404)
    project, project_dir = selected_pricing_project(request.args.get("project"))

    active = price_list_summary()["active"]
    reference_matches = bool(active and active["id"] == pricing_scenario.V10_REFERENCE_ID)
    source = STATE_DIR / pricing_scenario.TAMARA_INPUT_DIR
    changes_file = source / "Furnibox_2027_Tamara_component_changes.csv"
    from reform_so_line_prices import ADJUSTMENT, FPACK_LABOUR_COST_DIVISOR, FPACK_LABOUR_MAX, FPACK_LABOUR_MIN

    rules_path = STATE_DIR / pricing_scenario.V10_RULES_PATH
    v10_adjustment = None
    v10_cabinet_assembly = None
    tariff_rows = []
    if rules_path.is_file():
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
        v10_adjustment = Decimal(str(rules.get("adjustment_rate", ADJUSTMENT))) * 100
        for category in rules["bom_category_rates"]:
            if str(category["code"]) == pricing_scenario.CABINET_ASSEMBLY_CODE:
                v10_cabinet_assembly = category["assembly"]
            groups = {"business": [], "storage": [], "cabinet_assembly": []}
            for field, label in pricing_scenario.TARIFF_LABELS.items():
                if category[field]:
                    groups[pricing_scenario.tariff_parameter(field, category["code"])].append((label, category[field]))
            if any(groups.values()):
                tariff_rows.append({"code": category["code"], "name": category["name"], **groups})
    changes = []
    input_ready = (source / "Tamara_component_prices.xlsx").is_file() and changes_file.is_file()
    if input_ready:
        with changes_file.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                delta = Decimal(row["New Reform input"]) - Decimal(row["V10 Reform input"])
                changes.append({**row, "delta": delta})

    query = request.args.get("q", "").strip()
    direction = request.args.get("direction", "")
    matching = [
        row for row in changes
        if query.casefold() in row["SKU"].casefold()
        and (direction != "up" or row["delta"] > 0)
        and (direction != "down" or row["delta"] < 0)
    ]
    page_size = 20
    pages = max(1, (len(matching) + page_size - 1) // page_size)
    page = max(1, min(pages, request.args.get("page", 1, type=int)))
    start = (page - 1) * page_size
    return render_template(
        "pricing_scenario.html",
        active=active,
        reference_matches=reference_matches,
        input_ready=input_ready,
        history=pricing_project_history(project),
        project=project,
        projects=pricing_scenario.project_dates(SHARED_DATA_DIR),
        tamara_source_name=pricing_scenario.TAMARA_SOURCE_NAME,
        tamara_source_available=(source / pricing_scenario.TAMARA_SOURCE_NAME).is_file(),
        tariff_rows=tariff_rows,
        v10_adjustment=v10_adjustment,
        v10_cabinet_assembly=v10_cabinet_assembly,
        fpack_min=FPACK_LABOUR_MIN,
        fpack_max=FPACK_LABOUR_MAX,
        fpack_divisor=FPACK_LABOUR_COST_DIVISOR,
        total=len(changes),
        increased=sum(row["delta"] > 0 for row in changes),
        decreased=sum(row["delta"] < 0 for row in changes),
        rows=matching[start:start + page_size],
        matching_count=len(matching),
        first=start + 1,
        last=min(start + page_size, len(matching)),
        query=query,
        direction=direction,
        page=page,
        pages=pages,
        scenario=pricing_scenario.read_settings(project_dir),
        scenario_action=pricing_scenario.ACTION,
    )


@app.post("/pricing-rules/scenario")
def save_pricing_scenario():
    if not pricing_scenario.enabled():
        abort(404)
    project, project_dir = selected_pricing_project(request.form.get("project"))
    try:
        settings = pricing_scenario.validate(request.form)
    except ValueError as error:
        abort(400, str(error))
    pricing_scenario.save_settings(project_dir, settings)
    flash("Skaičiavimo parametrai išsaugoti.")
    return redirect(url_for("pricing_scenario_page", project=project) + "#parameters")


@app.post(
    "/pricing-rules/migrate"
)
def migrate_pricing_rules():
    file = request.files.get(
        "file"
    )

    if (
        file is None
        or not file.filename
        or Path(
            secure_filename(
                file.filename
            )
        ).suffix.lower()
        != ".xlsx"
    ):
        abort(
            400,
            "Pasirinkite seną kainodaros .xlsx failą.",
        )

    temporary = (
        UPLOAD_DIR
        / (
            "pricing_migration_"
            f"{uuid.uuid4().hex}.xlsx"
        )
    )

    file.save(
        temporary
    )

    try:
        document = (
            migrate_legacy_workbook(
                temporary
            )
        )

        save_config(
            SO_PRICING_CONFIG_PATH,
            document,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    finally:
        temporary.unlink(
            missing_ok=True
        )

    flash(
        "Taisyklės perkeltos į aplikaciją. "
        "Seno Excel kasdieniam darbui nebereikia."
    )

    return redirect(
        url_for(
            "pricing_rules"
        )
    )


def form_number(
    name: str,
) -> float:
    raw = (
        request.form.get(
            name,
            "",
        )
        .strip()
        .replace(
            ",",
            ".",
        )
    )

    try:
        return float(raw)

    except ValueError:
        abort(
            400,
            (
                f"Laukas „{name}“ "
                "turi būti skaičius."
            ),
        )


@app.post(
    "/pricing-rules/adjustment"
)
def update_pricing_adjustment():
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    document[
        "adjustment_rate"
    ] = (
        form_number(
            "adjustment_percent"
        )
        / 100
    )

    try:
        save_config(
            SO_PRICING_CONFIG_PATH,
            document,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    flash(
        "Bendra BOM kainodaros korekcija išsaugota."
    )

    return redirect(
        url_for(
            "pricing_rules"
        )
    )


@app.post(
    "/pricing-rules/business-categories/<code>"
)
def update_business_pricing_category(
    code: str,
):
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )
    match = next(
        (
            row
            for row in document.get("bom_category_rates", [])
            if str(row.get("code") or "").casefold() == code.casefold()
        ),
        None,
    )
    if match is None:
        abort(404)
    match["name"] = request.form.get("name", "").strip()
    for name in (
        "assembly",
        "storage",
        "packaging",
        "put_on_pallet",
        "other",
        "markup",
    ):
        match[name] = form_number(name)
    try:
        save_config(SO_PRICING_CONFIG_PATH, document)
    except ValueError as exc:
        abort(400, str(exc))
    flash(f"Verslo BOM kategorija {match['code']} išsaugota.")
    return redirect(url_for("pricing_rules") + "#business-categories")


@app.post(
    "/pricing-rules/categories/<category_id>"
)
def update_pricing_category(
    category_id: str,
):
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    match = next(
        (
            row
            for row
            in document[
                "bom_categories"
            ]
            if row["id"]
            == category_id
        ),
        None,
    )

    if match is None:
        abort(404)

    for name in (
        "name",
        "source_category_id",
        "odoo_category",
    ):
        match[name] = (
            request.form.get(
                name,
                "",
            ).strip()
        )

    for name in (
        "assembly",
        "storage",
        "packaging",
        "put_on_pallet",
        "other",
        "markup",
    ):
        match[name] = (
            form_number(name)
        )

    save_config(
        SO_PRICING_CONFIG_PATH,
        document,
    )

    flash(
        f"BOM kategorija "
        f"{match['name']} išsaugota."
    )

    return redirect(
        url_for(
            "pricing_rules"
        )
        + "#bom-categories"
    )


@app.post(
    "/pricing-rules/bom-skus/<path:sku>"
)
def update_bom_sku(
    sku: str,
):
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    match = next(
        (
            row
            for row
            in document[
                "bom_skus"
            ]
            if row[
                "sku"
            ].casefold()
            == sku.casefold()
        ),
        None,
    )

    if match is None:
        abort(404)

    match[
        "category_id"
    ] = request.form.get(
        "category_id",
        "",
    ).strip()

    try:
        save_config(
            SO_PRICING_CONFIG_PATH,
            document,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    flash(
        f"BOM SKU "
        f"{match['sku']} "
        "kategorija išsaugota."
    )

    return redirect(
        url_for(
            "pricing_rules",
            q=request.form.get(
                "return_query",
                "",
            ),
        )
        + "#bom-skus"
    )


@app.post(
    "/pricing-rules/non-bom-categories/<category_id>"
)
def update_non_bom_category(
    category_id: str,
):
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    match = next(
        (
            row
            for row
            in document[
                "non_bom_categories"
            ]
            if row["id"]
            == category_id
        ),
        None,
    )

    if match is None:
        abort(404)

    match["name"] = (
        request.form.get(
            "name",
            "",
        ).strip()
    )

    for name in (
        "preparation",
        "storage",
        "bag",
        "sticker",
    ):
        match[name] = (
            form_number(name)
        )

    save_config(
        SO_PRICING_CONFIG_PATH,
        document,
    )

    flash(
        f"Ne BOM kategorija "
        f"{match['name']} išsaugota."
    )

    return redirect(
        url_for(
            "pricing_rules"
        )
        + "#non-bom-categories"
    )


@app.post(
    "/pricing-rules/non-bom-skus/<path:sku>"
)
def update_non_bom_sku(
    sku: str,
):
    document = load_config(
        SO_PRICING_CONFIG_PATH
    )

    match = next(
        (
            row
            for row
            in document[
                "non_bom_skus"
            ]
            if row[
                "sku"
            ].casefold()
            == sku.casefold()
        ),
        None,
    )

    if match is None:
        abort(404)

    match[
        "category_id"
    ] = request.form.get(
        "category_id",
        "",
    ).strip()

    try:
        save_config(
            SO_PRICING_CONFIG_PATH,
            document,
        )

    except ValueError as exc:
        abort(
            400,
            str(exc),
        )

    flash(
        f"Ne BOM SKU "
        f"{match['sku']} "
        "kategorija išsaugota."
    )

    return redirect(
        url_for(
            "pricing_rules"
        )
        + "#non-bom-skus"
    )


@app.post("/upload")
def upload():
    file = request.files.get(
        "file"
    )

    if (
        file is None
        or not file.filename
    ):
        abort(
            400,
            "Nepasirinktas failas.",
        )

    filename = secure_filename(
        file.filename
    )

    if (
        Path(filename).suffix.lower()
        != ".xlsx"
    ):
        abort(
            400,
            "Leidžiamas tik .xlsx failas.",
        )

    timestamp = (
        datetime.now().strftime(
            "%Y%m%d_%H%M%S"
        )
    )

    target = (
        UPLOAD_DIR
        / (
            f"{timestamp}_"
            f"{filename}"
        )
    )

    file.save(
        target
    )

    return redirect(
        url_for("index")
    )


@app.post("/upload/chunked")
def start_chunked_upload():
    payload = request.get_json(silent=True) or {}
    filename = secure_filename(str(payload.get("filename", "")))
    try:
        size = int(payload.get("size", -1))
    except (TypeError, ValueError):
        size = -1

    if not filename or Path(filename).suffix.lower() != ".xlsx":
        abort(400, "Leidžiamas tik .xlsx failas.")
    if size <= 0 or size > MAX_UPLOAD_BYTES:
        abort(413, f"Failas turi būti ne didesnis kaip {SETTINGS.max_upload_mb} MB.")

    upload_id = uuid.uuid4().hex
    metadata_path, part_path = _chunk_upload_paths(upload_id)
    metadata = {"filename": filename, "size": size, "created_at": utc_now()}
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    part_path.touch(exist_ok=False)
    return jsonify({"upload_id": upload_id, "offset": 0})


@app.put("/upload/chunked/<upload_id>")
def append_chunked_upload(upload_id: str):
    metadata, _, part_path = _read_chunk_upload(upload_id)
    try:
        offset = int(request.headers.get("Upload-Offset", "-1"))
    except ValueError:
        offset = -1
    chunk = request.get_data(cache=False)
    current_size = part_path.stat().st_size

    if not chunk:
        abort(400, "Tuščia failo dalis.")
    if offset < 0 or offset + len(chunk) > metadata["size"]:
        abort(400, "Neteisingos failo dalies ribos.")

    if offset == current_size:
        with part_path.open("ab") as target:
            target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        current_size += len(chunk)
    elif offset + len(chunk) <= current_size:
        with part_path.open("rb") as target:
            target.seek(offset)
            if target.read(len(chunk)) != chunk:
                abort(409, "Failo dalis nesutampa su jau įkeltais duomenimis.")
    else:
        abort(409, f"Tikėtasi failo pozicijos {current_size}.")

    return jsonify({"offset": current_size, "size": metadata["size"]})


@app.post("/upload/chunked/<upload_id>/complete")
def complete_chunked_upload(upload_id: str):
    metadata, metadata_path, part_path = _read_chunk_upload(upload_id)
    actual_size = part_path.stat().st_size
    if actual_size != metadata["size"]:
        abort(409, f"Įkelta {actual_size} iš {metadata['size']} baitų.")

    expected_hash = str((request.get_json(silent=True) or {}).get("sha256", "")).lower()
    if expected_hash:
        digest = hashlib.sha256()
        with part_path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        actual_hash = digest.hexdigest()
        if not secrets.compare_digest(actual_hash, expected_hash):
            abort(409, "Įkelto failo kontrolinė suma nesutampa.")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = UPLOAD_DIR / f"{timestamp}_{metadata['filename']}"
    part_path.replace(target)
    metadata_path.unlink(missing_ok=True)
    return jsonify({"filename": target.name, "size": actual_size})


@app.post(
    "/upload/production-dataset"
)
def upload_production_dataset():
    """
    Store the active Production dataset in persistent web state.

    The validator resolves this exact path, so the original
    uploaded filename must not be used as the runtime filename.
    """

    file = request.files.get(
        "file"
    )

    if (
        file is None
        or not file.filename
    ):
        abort(
            400,
            "Nepasirinktas Validated Dataset JSON failas.",
        )

    if (
        Path(
            secure_filename(
                file.filename
            )
        ).suffix.lower()
        != ".json"
    ):
        abort(
            400,
            "Leidžiamas tik .json failas.",
        )

    payload = file.read()

    if not payload:
        abort(
            400,
            "Įkeltas failas tuščias.",
        )

    try:
        document = json.loads(
            payload
        )

    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
    ):
        abort(
            400,
            "Failas nėra korektiškas JSON.",
        )

    if not isinstance(
        document,
        (
            dict,
            list,
        ),
    ):
        abort(
            400,
            (
                "Validated Dataset JSON "
                "šaknis turi būti objektas "
                "arba sąrašas."
            ),
        )

    PRODUCTION_DATASET_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary = (
        PRODUCTION_DATASET_PATH
        .with_suffix(
            ".json.tmp"
        )
    )

    temporary.write_bytes(
        payload
    )

    temporary.replace(
        PRODUCTION_DATASET_PATH
    )

    return redirect(
        url_for("index")
    )


@app.post(
    "/run/<action_key>"
)
def start_job(
    action_key: str,
):
    action = ACTIONS.get(
        action_key
    )

    if action is None:
        abort(404)

    if action_key in {"furnibox_43_create_revisions", "furnibox_43_retry_revisions"}:
        preflight_dir = RUN_DIR / "2946ace5c715"
        if not (preflight_dir / "job.json").is_file():
            abort(409, "Reikalingas sėkmingas ECO paketo sutikrinimas.")
        preflight = read_job(preflight_dir)
        if preflight.get("action") != "furnibox_43_preflight" or preflight.get("status") != "PASS":
            abort(409, "ECO paketo sutikrinimas dar nepraėjo.")

    scenario_settings = None
    pricing_project = None
    if action_key == pricing_scenario.ACTION:
        if not pricing_scenario.enabled():
            abort(404)
        pricing_project, project_dir = selected_pricing_project(request.form.get("project"))
        try:
            scenario_settings = (
                pricing_scenario.validate(request.form)
                if request.form.get("adjustment") is not None
                else pricing_scenario.read_settings(project_dir)
            )
        except ValueError as error:
            abort(400, str(error))

    prune_completed_jobs()

    upload_path = latest_upload() if scenario_settings is None else None

    if (
        action[
            "requires_upload"
        ]
        and upload_path is None
    ):
        abort(
            409,
            (
                "Pirmiausia įkelkite "
                "Reform BOM .xlsx failą."
            ),
        )

    package_data = None
    if action.get("requires_eco_package"):
        if not session.get("authenticated"):
            abort(403)
        uploaded = request.files.get("eco_package")
        if not uploaded or not (uploaded.filename or "").lower().endswith(".json"):
            abort(400, "Įkelkite patvirtintą ECO paketo JSON.")
        package_data = uploaded.stream.read(1024 * 1024 + 1)
        if len(package_data) > 1024 * 1024:
            abort(413)

    so_number = (
        request.form.get(
            "so_number",
            "",
        )
        .strip()
        .upper()
    )

    if (
        action.get(
            "requires_so_number"
        )
        and not so_number
    ):
        abort(
            400,
            f"Įveskite {action.get('input_label', 'SO numerį')}.",
        )

    if action.get("requires_confirmation") and request.form.get("confirm_apply") != "yes":
        abort(400, "Prieš keičiant Odoo būtina pažymėti patvirtinimo lauką.")

    job_id = (
        uuid.uuid4()
        .hex[:12]
    )

    with _jobs_lock:
        if _reserved_jobs:
            abort(
                409,
                (
                    "Kitas veiksmas jau vykdomas. "
                    "Palaukite, kol jis baigsis."
                ),
            )

        _reserved_jobs.add(
            job_id
        )

    job_dir = (
        RUN_DIR
        / job_id
    )

    try:
        job_dir.mkdir()
        if scenario_settings is not None:
            pricing_scenario.save_settings(project_dir, scenario_settings)
            upload_path = job_dir / "pricing-scenario.json"
            upload_path.write_text(json.dumps(scenario_settings, indent=2), encoding="utf-8")
        if package_data is not None:
            upload_path = job_dir / "eco-package.json"
            upload_path.write_bytes(package_data)
    except OSError:
        with _jobs_lock:
            _reserved_jobs.discard(job_id)
        raise

    write_job(
        job_dir,
        {
            **({"pricing_project": pricing_project, "scenario_parameters": scenario_settings}
               if pricing_project else {}),
            "id": job_id,
            "action": action_key,
            "title": action["title"],
            "status": "QUEUED",
            "created_at": utc_now(),
            "upload": (
                upload_path.name
                if upload_path
                else None
            ),
            "so_number": (
                so_number
                or None
            ),
            "files": [],
        },
    )

    threading.Thread(
        target=run_job,
        args=(
            job_id,
            action_key,
            upload_path,
            so_number or None,
        ),
        daemon=True,
    ).start()

    return redirect(
        url_for(
            "job_detail",
            job_id=job_id,
        )
    )


@app.get(
    "/jobs/<job_id>"
)
def job_detail(
    job_id: str,
):
    job_dir = (
        RUN_DIR
        / secure_filename(
            job_id
        )
    )

    if not (
        job_dir
        / "job.json"
    ).exists():
        abort(404)

    job = read_job(
        job_dir
    )

    log_path = (
        job_dir
        / "run.log"
    )

    log = (
        log_path.read_text(
            encoding="utf-8",
            errors="replace",
        )
        if log_path.exists()
        else ""
    )

    return render_template(
        "job.html",
        job=job,
        log=log,
    )


@app.get(
    "/api/jobs/<job_id>"
)
def job_api(
    job_id: str,
):
    job_dir = (
        RUN_DIR
        / secure_filename(
            job_id
        )
    )

    if not (
        job_dir
        / "job.json"
    ).exists():
        abort(404)

    job = read_job(
        job_dir
    )

    log_path = (
        job_dir
        / "run.log"
    )

    job["log"] = (
        log_path.read_text(
            encoding="utf-8",
            errors="replace",
        )[-30000:]
        if log_path.exists()
        else ""
    )

    return jsonify(job)


@app.post(
    "/jobs/<job_id>/stop"
)
def stop_job(
    job_id: str,
):
    job_dir = RUN_DIR / secure_filename(job_id)
    if not (job_dir / "job.json").exists():
        abort(404)

    with _jobs_lock:
        job = read_job(job_dir)
        if job.get("status") in TERMINAL_JOB_STATUSES:
            return redirect(url_for("job_detail", job_id=job_id))
        _stop_requested.add(job_id)
        process = (
            _active_processes.get(
                job_id
            )
        )
        job.update(
            status="STOPPING" if process and process.poll() is None else "STOPPED",
            stop_requested_at=utc_now(),
        )
        if job["status"] == "STOPPED":
            job["finished_at"] = utc_now()
            _reserved_jobs.discard(job_id)
        write_job(job_dir, job)

    if process and process.poll() is None:
        termination_error = None
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                termination_error = exc
        except OSError as exc:
            termination_error = exc

        job = read_job(job_dir)
        if termination_error is not None:
            job.update(
                status="ERROR",
                finished_at=utc_now(),
                error=f"Nepavyko sustabdyti paleidimo: {termination_error}",
            )
            write_job(job_dir, job)
        elif job.get("status") not in TERMINAL_JOB_STATUSES:
            job.update(status="STOPPED", finished_at=utc_now())
            write_job(job_dir, job)

    return redirect(
        url_for(
            "job_detail",
            job_id=job_id,
        )
    )


@app.get(
    "/jobs/<job_id>/files/<filename>"
)
def download(
    job_id: str,
    filename: str,
):
    path = (
        RUN_DIR
        / secure_filename(
            job_id
        )
        / "files"
        / secure_filename(
            filename
        )
    )

    if not path.is_file():
        abort(404)

    return send_file(
        path,
        as_attachment=True,
        download_name=path.name,
    )



def _bootstrap_config(environment: str) -> OdooConfig:
    if environment not in BOOTSTRAP_ENVIRONMENTS:
        abort(404)
    prefix = "ODOO_STAGE_" if environment == "stage" else "ODOO_"
    values = {
        "url": os.getenv(prefix + "URL", "").strip().rstrip("/"),
        "database": (os.getenv(prefix + "DATABASE") or os.getenv(prefix + "DB", "")).strip(),
        "username": (os.getenv(prefix + "USERNAME") or os.getenv(prefix + "LOGIN", "")).strip(),
        "api_key": os.getenv(prefix + "API_KEY", "").strip(),
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ValueError(f"{BOOTSTRAP_ENVIRONMENTS[environment]} aplinkai trūksta nustatymų: " + ", ".join(missing))
    return OdooConfig(**values)


def _require_bootstrap_manager() -> None:
    if not BOOTSTRAP_MANAGER_ENABLED:
        abort(404)


def _read_bootstrap_audit() -> list[dict[str, Any]]:
    if not BOOTSTRAP_AUDIT_FILE.exists():
        return []
    entries = []
    for line in BOOTSTRAP_AUDIT_FILE.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return list(reversed(entries[-30:]))


def _write_bootstrap_audit(environment: str, operation: str, result: str) -> None:
    entry = {"created_at": utc_now(), "environment": environment, "operation": operation, "result": result, "actor": request.remote_addr or "unknown"}
    BOOTSTRAP_AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with BOOTSTRAP_AUDIT_FILE.open("a", encoding="utf-8") as target:
        target.write(json.dumps(entry, ensure_ascii=False) + "\n")


@app.get("/bootstraps")
def bootstraps():
    _require_bootstrap_manager()
    csrf_token = session.setdefault("bootstrap_csrf", secrets.token_urlsafe(32))
    environments = []
    for key, label in BOOTSTRAP_ENVIRONMENTS.items():
        try:
            state = delivered_bootstrap_status(BootstrapClient(_bootstrap_config(key)))
        except Exception as exc:
            state = {"state": "error", "detail": str(exc)}
        environments.append({"key": key, "label": label, **state})
    try:
        invoice_check = invoice_check_status(BootstrapClient(_bootstrap_config("production")))
    except Exception:
        app.logger.exception("Could not read invoice delivery check status")
        invoice_check = None
    pickc_environments = []
    for key, label in BOOTSTRAP_ENVIRONMENTS.items():
        try:
            state = pickc_zero_demand.status(BootstrapClient(_bootstrap_config(key)), key)
        except Exception:
            app.logger.exception("Could not read #41 automation status for %s", key)
            state = {"state": "error", "detail": "Taisyklės būsenos nuskaityti nepavyko."}
        pickc_environments.append({"key": key, "label": label, **state})
    return render_template("bootstraps.html", pickc_environments=pickc_environments, environments=environments, action_name=DELIVERED_ACTION_NAME, csrf_token=csrf_token, audit=_read_bootstrap_audit(), invoice_check=invoice_check)


@app.post("/bootstraps/invoice-delivery-check/<operation>")
def change_invoice_delivery_check(operation: str):
    _require_bootstrap_manager()
    if not session.get("authenticated"):
        abort(403)
    if operation not in {"install", "uninstall"}:
        abort(404)
    token = session.get("bootstrap_csrf")
    if not token or not secrets.compare_digest(request.form.get("csrf_token", ""), token):
        abort(400)
    if request.form.get("production_confirmation") != "PRODUCTION":
        flash("Production veiksmui įrašykite PRODUCTION.")
        return redirect(url_for("bootstraps"))
    try:
        result = set_invoice_check(BootstrapClient(_bootstrap_config("production")), operation == "install")
    except Exception:
        app.logger.exception("Could not change invoice delivery check")
        result = "Veiksmo patvirtinti nepavyko. Patikrinkite rodomą Odoo būseną."
    _write_bootstrap_audit("production", f"#44 {operation}", result)
    flash(f"#44 – {result}")
    return redirect(url_for("bootstraps"))


@app.post("/bootstraps/delivered-quantity/<environment>/<operation>")
def change_delivered_quantity_bootstrap(environment: str, operation: str):
    _require_bootstrap_manager()
    if environment not in BOOTSTRAP_ENVIRONMENTS or operation not in {"install", "uninstall"}:
        abort(404)
    if not secrets.compare_digest(request.form.get("csrf_token", ""), session.get("bootstrap_csrf", "")):
        abort(400, "Neteisingas saugos raktas. Atnaujinkite puslapį.")
    if environment == "production" and request.form.get("production_confirmation") != "PRODUCTION":
        flash("Production veiksmui įrašykite PRODUCTION.")
        return redirect(url_for("bootstraps"))
    try:
        client = BootstrapClient(_bootstrap_config(environment))
        if operation == "install":
            result = install_delivered_bootstrap(client, WRITE_CONFIRMATION)
            message = f"{BOOTSTRAP_ENVIRONMENTS[environment]}: bootstrap įdiegtas (ID {result})."
        else:
            result = uninstall_delivered_bootstrap(client, WRITE_CONFIRMATION)
            message = (f"{BOOTSTRAP_ENVIRONMENTS[environment]}: bootstrap pašalintas." if result else f"{BOOTSTRAP_ENVIRONMENTS[environment]}: bootstrap nebuvo įdiegtas.")
        _write_bootstrap_audit(environment, operation, "success")
        flash(message)
    except Exception as exc:
        _write_bootstrap_audit(environment, operation, f"error: {exc}")
        flash(f"Veiksmas nepavyko: {exc}")
    return redirect(url_for("bootstraps"))


@app.post("/bootstraps/pickc-zero-demand/<environment>/<operation>")
def change_pickc_zero_demand(environment: str, operation: str):
    _require_bootstrap_manager()
    if not session.get("authenticated"):
        abort(403)
    if environment not in BOOTSTRAP_ENVIRONMENTS or operation not in {"install", "uninstall"}:
        abort(404)
    token = session.get("bootstrap_csrf")
    if not token or not secrets.compare_digest(
        request.form.get("csrf_token", "").encode(), token.encode()
    ):
        abort(400)
    if environment == "production" and request.form.get("production_confirmation") != "PRODUCTION":
        flash("Production veiksmui įrašykite PRODUCTION.")
        return redirect(url_for("bootstraps"))
    try:
        with PICKC_BOOTSTRAP_LOCK:
            client = BootstrapClient(_bootstrap_config(environment))
            if operation == "install":
                rule_id = pickc_zero_demand.install(client, WRITE_CONFIRMATION, environment)
                result = f"Taisyklė įdiegta (ID {rule_id})."
                expected = "installed"
            else:
                archived = pickc_zero_demand.uninstall(client, WRITE_CONFIRMATION, environment)
                result = "Taisyklė archyvuota." if archived else "Taisyklė jau išjungta."
                expected = "not_installed"
            if pickc_zero_demand.status(client, environment)["state"] != expected:
                raise RuntimeError("Odoo automation state did not match the requested operation.")
    except Exception:
        app.logger.exception("Could not change #41 automation for %s", environment)
        result = "Veiksmo patvirtinti nepavyko. Patikrinkite rodomą Odoo būseną."
    _write_bootstrap_audit(environment, f"#41 {operation}", result)
    flash(f"#41 · {BOOTSTRAP_ENVIRONMENTS[environment]} · {result}")
    return redirect(url_for("bootstraps"))


@app.get("/health")
def health():
    return jsonify(
        status="ok"
    )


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
        elif matches[0]['vendor_match']:
            status = 'vendor_existing'
        elif not matches[0]['active']:
            status = 'archived'
        elif key(matches[0]['name']) != key(card['name']):
            status = 'name_review'
        else:
            status = 'existing'
        result.append(dict(card, status=status, matches=matches))
    return result



@app.route("/reform-review/non-bom", methods=["GET", "POST"])
def internal_reform_non_bom():
    from contextlib import closing
    from io import BytesIO
    from urllib.parse import urlsplit
    from zipfile import BadZipFile

    from flask import abort, render_template_string
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    from config import load_settings
    from odoo_client import OdooClient

    if not auth_enabled() or not session.get("authenticated"):
        abort(403)
    token = session.setdefault("reform_review_csrf", secrets.token_urlsafe(32))
    if request.method == "GET":
        return render_template_string("""
<h1>Reform Non-BOM review</h1>
<p><a href="{{ url_for('reform_interpretation_rules') }}">Reform taisyklių registras</a></p>
<form method="post" enctype="multipart/form-data">
<input type="hidden" name="csrf_token" value="{{ token }}">
<label>Submitted Reform export <input name="workbook" type="file" accept=".xlsx" required></label>
<button>Compare with Odoo</button></form>
""", token=token)

    if not secrets.compare_digest(request.form.get("csrf_token", ""), token):
        abort(403)
    upload = request.files.get("workbook")
    content = upload.read(2_000_001) if upload else b""
    if not content or len(content) > 2_000_000:
        abort(400, "Select a Reform XLSX export under 2 MB.")
    try:
        with closing(load_workbook(BytesIO(content), read_only=True, data_only=True)) as book:
            sources = dict(book["Sources"].values)
            if sources.get("Status") != "Submitted to Furnibox" or not sources.get("Confirmed package SHA256"):
                abort(400, "Select the export of a submitted Reform package.")
            sheet = book["New Non-BOM items"]
            if sheet.max_column != 6 or sheet.max_row > 10001:
                abort(400, "Invalid Non-BOM sheet size.")
            cards = [dict(zip(("sku", "name", "category", "unit", "supplier", "row"), row))
                     for row in sheet.iter_rows(min_row=2, values_only=True)]
    except (BadZipFile, InvalidFileException, KeyError, OSError, ValueError):
        abort(400, "Invalid Reform export.")
    if len(cards) != sources.get("New Non-BOM items") or any(not card["sku"] or not card["name"] for card in cards):
        abort(400, "The Non-BOM sheet is incomplete.")

    settings = load_settings()
    if urlsplit(settings.url).hostname != "odoo.furnibox.lt":
        abort(503, "Furnibox production catalogue connection is required.")
    client = OdooClient(settings)
    context = {"active_test": False}
    suppliers = client.search_read_all("res.partner",
        [("name", "=", "Reform Supply & Logistics, UAB")], ["id"], context=context)
    if len(suppliers) != 1:
        abort(503, "The Reform supplier could not be uniquely identified.")
    products = client.search_read_all("product.product", [],
        ["id", "default_code", "name", "active", "product_tmpl_id"], context=context)
    vendor_rows = client.search_read_all("product.supplierinfo",
        [("partner_id", "=", suppliers[0]["id"])],
        ["product_id", "product_tmpl_id", "product_code"], context=context)
    rows = reconcile_non_bom(cards, products, vendor_rows)
    from collections import Counter
    from hashlib import sha256
    from itsdangerous import URLSafeSerializer

    package = sha256(content).hexdigest()
    signer = URLSafeSerializer(app.secret_key, salt="reform-non-bom-decision")
    with closing(reform_decisions_db()) as db:
        for row in rows:
            if row["status"] in ("vendor_existing", "existing"):
                continue
            fingerprint = sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            row["decision_token"] = signer.dumps([package, fingerprint])
            row["decision"] = db.execute(
                "SELECT decision, note, saved_at FROM decisions WHERE package=? AND fingerprint=? ORDER BY id DESC LIMIT 1",
                (package, fingerprint),
            ).fetchone()

    counts = Counter(row["status"] for row in rows)
    groups = {
        "conflict": "Keli galimi atitikmenys",
        "archived": "Archyvuota kortelė",
        "name_review": "Skiriasi pavadinimas",
        "unresolved": "Neišspręstas atitikmuo",
        "candidate": "Kandidatai kurti",
        "existing": "Aktyvi kortelė",
        "vendor_existing": "Rasta pagal tiekėjo kodą · nauja kortelė nekuriama",
    }
    return render_template_string("""
<!doctype html><html lang="lt"><meta charset="utf-8"><title>Reform Non-BOM</title>
<style>
body {font: 16px system-ui; margin: 2rem; color: #19312a}
table {border-collapse: collapse; width: 100%; margin: 1rem 0}
th, td {border: 1px solid #d6dfda; padding: .5rem; text-align: left; vertical-align: top}
th {background: #edf4ef}
details {margin: 1rem 0}
summary {cursor: pointer; font-weight: 600}
</style>
<h1>Reform Non-BOM peržiūra</h1>
<p><a href="{{ url_for('reform_interpretation_rules') }}">Reform taisyklių registras</a></p>
<p>Patikrinta {{ rows|length }} eilučių. Pagal tiekėjo kodą rasta {{ vendor_count }}.</p>
<p>Paketo kontrolinė suma <code>{{ digest }}</code></p>
<p><a href="{{ url_for('internal_reform_non_bom') }}">Patikrinti kitą paketą</a></p>
{% for status, label in groups.items() if counts[status] %}
<details {% if status in ('conflict', 'name_review', 'unresolved') %}open{% endif %}>
<summary>{{ label }} ({{ counts[status] }})</summary>
<table><thead><tr><th>Excel eilutė</th><th>Reform kodas</th><th>Reform pavadinimas</th>
<th>Tiekėjo kodas</th><th>Odoo atitikmenys</th><th>Peržiūros sprendimas</th></tr></thead><tbody>
{% for row in rows if row.status == status %}
<tr><td>{{ row.row }}</td><td>{{ row.sku }}</td><td>{{ row.name }}</td>
<td>{{ row.supplier or '—' }}</td><td>
{% for match in row.matches %}
<div><strong>{{ match.default_code or 'Be vidinio kodo' }}</strong> · {{ match.name }}
· {{ 'aktyvi' if match.active else 'archyvuota' }}
{% if match.internal_match %} · Internal Reference{% endif %}
{% if match.vendor_match %} · Vendor Product Code{% endif %}</div>
{% else %}—{% endfor %}
</td><td>
{% if row.decision_token %}
{% if row.decision %}<p>{{ decisions[row.decision[0]] }} · {{ row.decision[2] }} UTC<br>{{ row.decision[1] }}</p>{% endif %}
<form method="post" target="_blank" action="{{ url_for('save_reform_decision') }}">
<input type="hidden" name="csrf_token" value="{{ token }}">
<input type="hidden" name="row_token" value="{{ row.decision_token }}">
<select name="decision" required><option value="">Pasirinkti</option>
{% for value, label in decisions.items() %}<option value="{{ value }}">{{ label }}</option>{% endfor %}
</select>
<input name="note" maxlength="500" placeholder="Pastaba arba Odoo kodas">
<button>Išsaugoti</button>
</form>
{% else %}Informacijai{% endif %}
</td></tr>
{% endfor %}
</tbody></table></details>
{% endfor %}
</html>
""", rows=rows, counts=counts, groups=groups,
        digest=sources["Confirmed package SHA256"], token=token, decisions=REFORM_DECISIONS,
        vendor_count=sum(any(match["vendor_match"] for match in row["matches"]) for row in rows))



REFORM_DECISIONS = {
    "existing": "Naudoti esamą kortelę",
    "restore": "Siūlyti atkurti kortelę",
    "new": "Siūlyti kurti",
    "reject": "Atmesti",
    "clarify": "Reikia patikslinti",
}


def reform_decisions_db():
    import sqlite3

    db = sqlite3.connect(STATE_DIR / "reform-review-decisions.sqlite3")
    db.execute("""CREATE TABLE IF NOT EXISTS decisions (
        id INTEGER PRIMARY KEY, package TEXT NOT NULL, fingerprint TEXT NOT NULL,
        decision TEXT NOT NULL, note TEXT NOT NULL, saved_at TEXT NOT NULL
    )""")
    return db


@app.post("/reform-review/non-bom/decision")
def save_reform_decision():
    from contextlib import closing

    from flask import abort, render_template_string
    from itsdangerous import BadSignature, URLSafeSerializer

    csrf_token = session.get("reform_review_csrf")
    if not auth_enabled() or not session.get("authenticated") or not csrf_token or not secrets.compare_digest(
        request.form.get("csrf_token", ""), csrf_token
    ):
        abort(403)
    signer = URLSafeSerializer(app.secret_key, salt="reform-non-bom-decision")
    try:
        package, fingerprint = signer.loads(request.form.get("row_token", ""))
    except BadSignature:
        abort(400, "Invalid review row.")
    decision = request.form.get("decision")
    note = request.form.get("note", "").strip()
    if decision not in REFORM_DECISIONS or len(note) > 500:
        abort(400, "Invalid review decision.")
    with closing(reform_decisions_db()) as db, db:
        db.execute(
            "INSERT INTO decisions (package, fingerprint, decision, note, saved_at) VALUES (?, ?, ?, ?, ?)",
            (package, fingerprint, decision, note, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
        )
    return render_template_string("<p>Sprendimas išsaugotas. Galite užverti šį skirtuką.</p>")



@app.get("/reform-review/rules")
def reform_interpretation_rules():
    from flask import abort, render_template

    if not auth_enabled() or not session.get("authenticated"):
        abort(403)
    source = (BASE_DIR / "docs" / "reform-interpretation-rules.md").read_text(encoding="utf-8")
    sections = {}
    section = ""
    for line in source.splitlines():
        if line.startswith("## "):
            section = line[3:]
            sections[section] = []
        else:
            sections.setdefault(section, []).append(line)

    def table_rows(name):
        return [
            [cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in sections.get(name, [])
            if line.startswith("|") and not line.startswith("|---")
        ]

    themes = {
        "products": "Prekių atitikmenys",
        "bom": "BOM struktūra",
        "process": "Pateikimas ir patvirtinimai",
    }
    rules = []
    for row in table_rows("Taisyklės")[1:]:
        if len(row) != 6:
            abort(500, "Invalid rule register table.")
        number = int(row[0][1:])
        category = "products" if 3 <= number <= 9 else "bom" if 10 <= number <= 13 else "process"
        rules.append(dict(
            id=row[0], title=row[1], conditions=row[2], example=row[3],
            agreement=row[4], implementation=row[5],
            category=category, category_label=themes[category],
            pending="tikslintin" in row[4].casefold(),
        ))
    support = []
    for name in ("Peržiūros rezultato reikalavimai", "Dar nepatvirtinti arba neatlikti darbai"):
        paragraphs = [text.strip() for text in "\n".join(sections.get(name, [])).split("\n\n") if text.strip()]
        if name.startswith("Dar "):
            paragraphs = [line.strip() for line in sections.get(name, []) if line.strip()]
        support.append((name, paragraphs))
    log = table_rows("Pakeitimų žurnalas")
    support.append(("Registro istorija", [" · ".join(row) for row in log[1:]]))
    version = next((line for line in sections.get("", []) if line.startswith("Versija ")), "")
    return render_template(
        "reform_rules.html", rules=rules, version=version,
        pending_count=sum(rule["pending"] for rule in rules),
        filters=[("all", "Visos"), *themes.items(), ("pending", "Reikia patikslinti")],
        examples=table_rows("Patikrinti LED BOM struktūros atvejai"), support=support,
    )


from reform_single_component_audit import register as register_single_component_audit
register_single_component_audit(app)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(
            os.getenv(
                "PORT",
                "8080",
            )
        ),
        debug=False,
    )
