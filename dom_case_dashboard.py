"""Business logic and PostgreSQL access for the Suivi Cas DOM service."""

from __future__ import annotations

import io
import json
import math
import os
import re
import statistics
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

import psycopg
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.datetime import from_excel
from PIL import Image, ImageDraw, ImageFont
from psycopg.rows import dict_row


SHEET_NAME = "Vue Recherche avancée Cases"
EXPECTED_COLUMNS = (
    "(Ne pas modifier) Incident",
    "(Ne pas modifier) Somme de contrôle de la ligne",
    "(Ne pas modifier) Modifié le",
    "Titre du case",
    "Motif",
    "Complexité",
    "Statut",
    "Créé le",
    "Groupe de traitement de l'agent",
    "Description",
    "Numéro du case",
    "Modifié par",
    "Numéro",
    "Régime fiscal",
    "Numéro Appelant",
    "Type Offre",
)

CASE_FIELDS = (
    "incident_guid",
    "row_checksum",
    "modified_at",
    "title",
    "motif",
    "complexity",
    "source_status",
    "created_at",
    "processing_group",
    "description",
    "modified_by",
    "case_number",
    "tax_regime",
    "caller_number",
    "offer_type",
    "category",
)

SORT_COLUMNS = {
    "case_id": "case_id",
    "created_at": "created_at",
    "age_hours": "created_at",
    "modified_at": "modified_at",
    "motif": "motif",
    "offer_type": "offer_type",
    "complexity": "complexity",
    "category": "category",
    "caller_number": "caller_number",
    "tax_regime": "tax_regime",
    "modified_by": "modified_by",
    "closed_at": "closed_at",
    "close_duration_hours": "close_duration_hours",
}

OFFICIAL_KPIS = (
    ("En instance", "open_count", "lower"),
    ("En cours (Case du jour)", "today_count", "lower"),
    ("Instances hors marchand", "nonmerchant_count", "lower"),
    ("Temps de cycle", "cycle_rate", "higher"),
    ("backlog + 24H", "backlog_count", "lower"),
    ("backlog + 24H (Hors marchand)", "nonmerchant_backlog", "lower"),
)


_SCHEMA_READY = False
_SCHEMA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dom_case_schema.sql")


def _ensure_schema(connection):
    """Crée les tables du service DOM au premier accès (CREATE TABLE IF NOT EXISTS)."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with open(_SCHEMA_FILE, encoding="utf-8") as f:
        connection.execute(f.read())
    connection.commit()
    _SCHEMA_READY = True


@contextmanager
def dom_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("La base PostgreSQL du service n'est pas configurée.")
    # Render fournit parfois une URL en "postgres://" : psycopg attend "postgresql://"
    if database_url.startswith("postgres://"):
        database_url = "postgresql://" + database_url[len("postgres://"):]
    connection = psycopg.connect(database_url, row_factory=dict_row)
    _ensure_schema(connection)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _clean(value):
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    return str(value).strip()


def _number_as_text(value):
    """Render caller numbers as plain text, never scientific notation or .0."""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return str(int(value)) if value.is_integer() else format(value, ".15g")
    text = str(value).strip()
    if not text:
        return ""
    if re.fullmatch(r"[+-]?\d+\.0+", text):
        return text.split(".", 1)[0]
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?[eE][+-]?\d+", text):
        try:
            number = Decimal(text)
            if number == number.to_integral_value():
                return format(number.quantize(Decimal("1")), "f")
            return format(number.normalize(), "f")
        except InvalidOperation:
            return text
    return text


def _date_time(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, (int, float)):
        try:
            converted = from_excel(value)
            return converted.replace(tzinfo=None) if isinstance(converted, datetime) else datetime.combine(converted, time.min)
        except (ValueError, OverflowError, TypeError):
            return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def parse_export_datetime(filename, override=None):
    if override:
        parsed = _date_time(override)
        if not parsed:
            raise ValueError("La date/heure de l'export est invalide.")
        return parsed
    match = re.search(
        r"(20\d{2}-\d{2}-\d{2})T(\d{2})(\d{2})(\d{2})(?:\.\d+)?",
        filename or "",
    )
    if match:
        try:
            return datetime.strptime(
                f"{match.group(1)} {match.group(2)}:{match.group(3)}:{match.group(4)}",
                "%Y-%m-%d %H:%M:%S",
            )
        except ValueError:
            pass
    return datetime.now().replace(microsecond=0)


def _category_from_title(title):
    first = str(title or "").split("|", 1)[0].strip()
    return first or "Non renseignée"


def prepare_dom_workbook(file_bytes, filename, export_override=None):
    """Read the DOM_BO sheet, verify the CRM schema and normalize each case."""
    if not filename.lower().endswith(".xlsx"):
        raise ValueError("Format non pris en charge : sélectionnez un fichier .xlsx.")
    try:
        workbook = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"Le fichier Excel ne peut pas être lu : {exc}") from exc
    if SHEET_NAME not in workbook.sheetnames:
        workbook.close()
        raise ValueError(f"La feuille « {SHEET_NAME} » est absente du classeur.")
    sheet = workbook[SHEET_NAME]
    iterator = sheet.iter_rows(values_only=True)
    try:
        header_values = next(iterator)
    except StopIteration:
        workbook.close()
        raise ValueError("La feuille DOM_BO est vide.")
    headers = [_clean(value) for value in header_values]
    missing = [column for column in EXPECTED_COLUMNS if column not in headers]
    if missing:
        workbook.close()
        raise ValueError("Colonnes manquantes : " + ", ".join(missing))
    positions = {column: headers.index(column) for column in EXPECTED_COLUMNS}

    unique = {}
    total_rows = 0
    empty_id_count = 0
    for values in iterator:
        if not any(value is not None and _clean(value) for value in values):
            continue
        total_rows += 1
        case_id = _clean(values[positions["Numéro du case"]])
        if not case_id:
            empty_id_count += 1
            continue
        title = _clean(values[positions["Titre du case"]])
        record = {
            "case_id": case_id,
            "incident_guid": _clean(values[positions["(Ne pas modifier) Incident"]]),
            "row_checksum": _clean(values[positions["(Ne pas modifier) Somme de contrôle de la ligne"]]),
            "modified_at": _date_time(values[positions["(Ne pas modifier) Modifié le"]]),
            "title": title,
            "motif": _clean(values[positions["Motif"]]),
            "complexity": _clean(values[positions["Complexité"]]),
            "source_status": _clean(values[positions["Statut"]]),
            "created_at": _date_time(values[positions["Créé le"]]),
            "processing_group": _clean(values[positions["Groupe de traitement de l'agent"]]),
            "description": _clean(values[positions["Description"]]),
            "modified_by": _clean(values[positions["Modifié par"]]),
            "case_number": _number_as_text(values[positions["Numéro"]]),
            "tax_regime": _clean(values[positions["Régime fiscal"]]),
            "caller_number": _number_as_text(values[positions["Numéro Appelant"]]),
            "offer_type": _clean(values[positions["Type Offre"]]),
            "category": _category_from_title(title),
        }
        # If a malformed export repeats an ID, retain the row with the newest
        # modification date instead of failing the complete import.
        previous = unique.get(case_id)
        if previous is None or (record["modified_at"] or datetime.min) >= (
            previous["modified_at"] or datetime.min
        ):
            unique[case_id] = record
    workbook.close()
    if empty_id_count:
        raise ValueError(
            f"{empty_id_count} ligne(s) n'ont pas de « Numéro du case » ; "
            "l'import est arrêté pour éviter de perdre des dossiers."
        )
    if not unique:
        raise ValueError("Aucun cas exploitable n'a été trouvé dans ce fichier.")
    if any(not row["created_at"] for row in unique.values()):
        invalid = sum(not row["created_at"] for row in unique.values())
        raise ValueError(
            f"{invalid} cas n'ont pas de date « Créé le » exploitable ; "
            "corrigez le fichier avant l'import."
        )
    return {
        "filename": filename,
        "exported_at": parse_export_datetime(filename, export_override),
        "row_count": total_rows,
        "duplicate_count": total_rows - len(unique),
        "unique_count": len(unique),
        "records": list(unique.values()),
    }


def _latest_import(cursor, before=None):
    if before is None:
        cursor.execute(
            "SELECT * FROM dom_imports ORDER BY exported_at DESC, id DESC LIMIT 1"
        )
    else:
        cursor.execute(
            "SELECT * FROM dom_imports WHERE exported_at < %s "
            "ORDER BY exported_at DESC, id DESC LIMIT 1",
            (before,),
        )
    return cursor.fetchone()


def _import_ids(cursor, import_id):
    if not import_id:
        return set()
    cursor.execute(
        "SELECT case_id FROM dom_import_rows WHERE import_id=%s", (import_id,)
    )
    return {row["case_id"] for row in cursor.fetchall()}


def _get_settings(cursor, offer_types=None):
    cursor.execute("SELECT * FROM dom_settings WHERE id=1")
    row = cursor.fetchone()
    if row is None:
        cursor.execute(
            """INSERT INTO dom_settings(id, cycle_target_hours, merchant_offer_types)
               VALUES (1, 24, NULL)
               ON CONFLICT (id) DO NOTHING"""
        )
        cursor.execute("SELECT * FROM dom_settings WHERE id=1")
        row = cursor.fetchone()
    available = sorted({item for item in (offer_types or []) if item})
    configured = row["merchant_offer_types"]
    if configured is None:
        merchants = [item for item in available if "MARCHAND" in item.upper()]
    elif isinstance(configured, str):
        merchants = json.loads(configured)
    else:
        merchants = list(configured)
    return {
        "cycle_target_hours": float(row["cycle_target_hours"] or 24),
        "merchant_offer_types": merchants,
        "auto_merchant_types": configured is None,
        "available_offer_types": available,
    }


def _insert_import_row(cursor, import_id, record):
    values = [import_id, record["case_id"]]
    values.extend(record[field] for field in CASE_FIELDS)
    cursor.execute(
        """INSERT INTO dom_import_rows
        (import_id, case_id, incident_guid, row_checksum, modified_at, title,
         motif, complexity, source_status, created_at, processing_group,
         description, modified_by, case_number, tax_regime, caller_number,
         offer_type, category)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        values,
    )


def preview_dom_import(cursor, prepared):
    exported_at = prepared["exported_at"]
    cursor.execute(
        "SELECT id FROM dom_imports WHERE exported_at=%s", (exported_at,)
    )
    duplicate = cursor.fetchone() is not None
    previous = _latest_import(cursor, exported_at)
    previous_ids = _import_ids(cursor, previous["id"]) if previous else set()
    current_ids = {record["case_id"] for record in prepared["records"]}
    cursor.execute("SELECT case_id FROM dom_cases WHERE status='CLOSED'")
    closed_before = {row["case_id"] for row in cursor.fetchall()}
    cursor.execute(
        "SELECT MAX(exported_at) AS latest_export FROM dom_imports"
    )
    latest = cursor.fetchone()["latest_export"]
    new_count = len(current_ids - previous_ids)
    closed_count = len(previous_ids - current_ids)
    reopened_count = len(current_ids & closed_before) if not latest or exported_at > latest else 0
    return {
        "exported_at": exported_at.isoformat(timespec="seconds"),
        "row_count": prepared["row_count"],
        "unique_count": prepared["unique_count"],
        "duplicate_count": prepared["duplicate_count"],
        "new_count": new_count,
        "closed_count": closed_count,
        "reopened_count": reopened_count,
        "previous_active_count": len(previous_ids),
        "duplicate_export": duplicate,
        "older_than_latest": bool(latest and exported_at < latest),
        "latest_export": latest.isoformat(timespec="seconds") if latest else None,
    }


def _rebuild_current_state(cursor):
    """Recompute case lifecycle from the chronological snapshot history."""
    cursor.execute("DELETE FROM dom_case_events")
    cursor.execute("DELETE FROM dom_cases")
    cursor.execute(
        "SELECT id, exported_at FROM dom_imports ORDER BY exported_at, id"
    )
    imports = cursor.fetchall()
    states = {}
    previous_active = set()

    for import_row in imports:
        import_id = import_row["id"]
        exported_at = import_row["exported_at"]
        cursor.execute(
            "SELECT * FROM dom_import_rows WHERE import_id=%s", (import_id,)
        )
        rows = cursor.fetchall()
        current = {row["case_id"]: row for row in rows}
        current_ids = set(current)
        new_count = 0
        closed_count = 0
        reopened_count = 0

        if states:
            for case_id in previous_active - current_ids:
                state = states[case_id]
                created_at = state["record"]["created_at"]
                duration = max(0.0, (exported_at - created_at).total_seconds() / 3600)
                state["status"] = "CLOSED"
                state["closed_at"] = exported_at
                state["close_duration_hours"] = duration
                cursor.execute(
                    """INSERT INTO dom_case_events
                    (case_id, import_id, event_type, event_at, duration_hours, metadata)
                    VALUES (%s,%s,'CLOSED',%s,%s,%s::jsonb)""",
                    (case_id, import_id, exported_at, duration,
                     json.dumps({
                         "estimated": True,
                         "modified_by": state["record"].get("modified_by") or "",
                     })),
                )
                closed_count += 1

        for case_id, record in current.items():
            state = states.get(case_id)
            if state is None:
                new_count += 1
                state = {
                    "first_seen_at": exported_at,
                    "reopen_count": 0,
                    "status": "OPEN",
                    "closed_at": None,
                    "close_duration_hours": None,
                }
                states[case_id] = state
                cursor.execute(
                    """INSERT INTO dom_case_events
                    (case_id, import_id, event_type, event_at, metadata)
                    VALUES (%s,%s,'FIRST_SEEN',%s,%s::jsonb)""",
                    (case_id, import_id, exported_at,
                     json.dumps({"estimated": True})),
                )
            elif state["status"] == "CLOSED":
                state["status"] = "OPEN"
                state["closed_at"] = None
                state["close_duration_hours"] = None
                state["reopen_count"] += 1
                reopened_count += 1
                cursor.execute(
                    """INSERT INTO dom_case_events
                    (case_id, import_id, event_type, event_at, metadata)
                    VALUES (%s,%s,'REOPENED',%s,%s::jsonb)""",
                    (case_id, import_id, exported_at,
                     json.dumps({"estimated": True})),
                )
            state["record"] = record
            state["last_seen_at"] = exported_at
            state["status"] = "OPEN"

        cursor.execute(
            """UPDATE dom_imports SET new_count=%s, closed_count=%s,
               reopened_count=%s, active_count=%s, previous_active_count=%s
               WHERE id=%s""",
            (new_count, closed_count, reopened_count, len(current_ids),
             len(previous_active), import_id),
        )
        previous_active = current_ids

    for case_id, state in states.items():
        record = state["record"]
        values = [case_id]
        values.extend(record[field] for field in CASE_FIELDS)
        values.extend((
            state["first_seen_at"],
            state["last_seen_at"],
            state["closed_at"],
            state["status"],
            state["reopen_count"],
            state["close_duration_hours"],
        ))
        cursor.execute(
            """INSERT INTO dom_cases
            (case_id, incident_guid, row_checksum, modified_at, title, motif,
             complexity, source_status, created_at, processing_group,
             description, modified_by, case_number, tax_regime, caller_number,
             offer_type, category, first_seen_at, last_seen_at, closed_at,
             status, reopen_count, close_duration_hours)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s)""",
            values,
        )


def import_dom_snapshot(cursor, prepared, imported_by):
    stats = preview_dom_import(cursor, prepared)
    if stats["duplicate_export"]:
        raise ValueError("Un import existe déjà pour cette date/heure d'export.")
    exported_at = prepared["exported_at"]
    cursor.execute(
        """INSERT INTO dom_imports
        (filename, imported_by, exported_at, row_count, duplicate_count)
        VALUES (%s,%s,%s,%s,%s) RETURNING id""",
        (prepared["filename"], imported_by, exported_at,
         prepared["unique_count"], prepared["duplicate_count"]),
    )
    import_id = cursor.fetchone()["id"]
    for record in prepared["records"]:
        _insert_import_row(cursor, import_id, record)
    _rebuild_current_state(cursor)
    cursor.execute("SELECT * FROM dom_imports WHERE id=%s", (import_id,))
    return cursor.fetchone()


def undo_last_dom_import(cursor):
    cursor.execute(
        "SELECT id, filename FROM dom_imports ORDER BY imported_at DESC, id DESC LIMIT 1"
    )
    latest = cursor.fetchone()
    if not latest:
        return None
    cursor.execute("DELETE FROM dom_imports WHERE id=%s", (latest["id"],))
    _rebuild_current_state(cursor)
    return latest


def save_dom_settings(cursor, target_hours, merchant_offer_types):
    hours = float(target_hours)
    if not math.isfinite(hours) or hours <= 0 or hours > 720:
        raise ValueError("Le délai cible doit être compris entre 0 et 720 heures.")
    cursor.execute(
        """SELECT DISTINCT offer_type FROM dom_import_rows
           WHERE offer_type IS NOT NULL AND offer_type <> ''"""
    )
    available = {row["offer_type"] for row in cursor.fetchall()}
    unknown = sorted(set(merchant_offer_types) - available)
    if unknown:
        raise ValueError("Une ou plusieurs offres sélectionnées ne sont pas reconnues.")
    cursor.execute(
        """INSERT INTO dom_settings(id, cycle_target_hours, merchant_offer_types, updated_at)
           VALUES (1,%s,%s::jsonb,now())
           ON CONFLICT (id) DO UPDATE SET
             cycle_target_hours=EXCLUDED.cycle_target_hours,
             merchant_offer_types=EXCLUDED.merchant_offer_types,
             updated_at=now()""",
        (hours, json.dumps(sorted(set(merchant_offer_types)))),
    )


def _kpi_values(rows, exported_at, merchant_types, cycle_durations, target_hours):
    open_count = len(rows)
    ages_hours = []
    merchants = []
    for row in rows:
        created = row["created_at"]
        age = (exported_at - created).total_seconds() / 3600 if created else None
        ages_hours.append(age)
        merchants.append(row["offer_type"] in merchant_types)
    today_count = sum(age is not None and 0 <= age < 24 for age in ages_hours)
    backlog_count = sum(age is not None and age >= 24 for age in ages_hours)
    nonmerchant_count = sum(not value for value in merchants)
    nonmerchant_backlog = sum(
        not merchants[index] and age is not None and age >= 24
        for index, age in enumerate(ages_hours)
    )
    on_time = sum(duration <= target_hours for duration in cycle_durations)
    cycle_rate = (
        (on_time / len(cycle_durations) * 100) if cycle_durations else None
    )
    valid_days = [max(0.0, age / 24) for age in ages_hours if age is not None]
    closed_durations = list(cycle_durations)
    return {
        "open_count": open_count,
        "today_count": today_count,
        "nonmerchant_count": nonmerchant_count,
        "cycle_rate": cycle_rate,
        "cycle_closed_count": len(cycle_durations),
        "cycle_on_time_count": on_time,
        "backlog_count": backlog_count,
        "nonmerchant_backlog": nonmerchant_backlog,
        "average_age_days": statistics.mean(valid_days) if valid_days else 0,
        "median_age_days": statistics.median(valid_days) if valid_days else 0,
        "oldest_days": max(valid_days, default=0),
        "backlog_7_days": sum(days > 7 for days in valid_days),
        "backlog_30_days": sum(days > 30 for days in valid_days),
        "average_treatment_hours": (
            statistics.mean(closed_durations) if closed_durations else None
        ),
    }


def _load_import_rows(cursor, import_id):
    if not import_id:
        return []
    cursor.execute(
        "SELECT * FROM dom_import_rows WHERE import_id=%s ORDER BY case_id",
        (import_id,),
    )
    return cursor.fetchall()


def get_dom_dashboard(cursor):
    cursor.execute(
        "SELECT * FROM dom_imports ORDER BY exported_at DESC, id DESC"
    )
    imports = cursor.fetchall()
    cursor.execute(
        "SELECT * FROM dom_imports ORDER BY imported_at DESC, id DESC LIMIT 1"
    )
    last_import_action = cursor.fetchone()
    cursor.execute("SELECT * FROM dom_cases ORDER BY created_at DESC, case_id")
    cases = cursor.fetchall()
    cursor.execute(
        """SELECT DISTINCT offer_type FROM dom_import_rows
           WHERE offer_type IS NOT NULL AND offer_type <> '' ORDER BY offer_type"""
    )
    offer_types = [row["offer_type"] for row in cursor.fetchall()]
    settings = _get_settings(cursor, offer_types)
    merchants = set(settings["merchant_offer_types"])
    target_hours = settings["cycle_target_hours"]

    latest = imports[0] if imports else None
    previous = imports[1] if len(imports) > 1 else None
    latest_rows = _load_import_rows(cursor, latest["id"]) if latest else []
    previous_rows = _load_import_rows(cursor, previous["id"]) if previous else []

    def durations_for(import_id):
        if not import_id:
            return []
        cursor.execute(
            """SELECT duration_hours FROM dom_case_events
               WHERE import_id=%s AND event_type='CLOSED'
                 AND duration_hours IS NOT NULL""",
            (import_id,),
        )
        return [float(row["duration_hours"]) for row in cursor.fetchall()]

    latest_durations = durations_for(latest["id"]) if latest else []
    previous_durations = durations_for(previous["id"]) if previous else []
    latest_kpis = _kpi_values(
        latest_rows, latest["exported_at"], merchants, latest_durations, target_hours
    ) if latest else None
    previous_kpis = _kpi_values(
        previous_rows, previous["exported_at"], merchants, previous_durations, target_hours
    ) if previous else None

    if latest_kpis:
        for label, key, direction in OFFICIAL_KPIS:
            old_value = previous_kpis.get(key) if previous_kpis else None
            new_value = latest_kpis.get(key)
            if old_value is None or new_value is None:
                latest_kpis[key + "_delta"] = None
                latest_kpis[key + "_improved"] = None
            else:
                delta = new_value - old_value
                latest_kpis[key + "_delta"] = delta
                latest_kpis[key + "_improved"] = (
                    delta > 0 if direction == "higher" else delta < 0
                )

    open_cases = [case for case in cases if case["status"] == "OPEN"]
    closed_cases = [case for case in cases if case["status"] == "CLOSED"]

    # Current distributions and age pyramid.
    motif_counts = Counter()
    partner_counts = Counter()
    offer_counts = Counter()
    category_counts = Counter()
    complexity_counts = Counter()
    age_buckets = Counter()
    heat = [[0 for _ in range(24)] for _ in range(7)]
    overdue_by_motif = Counter()
    for case in open_cases:
        motif = case["motif"] or "Non renseigné"
        motif_counts[motif] += 1
        offer = case["offer_type"] or "Non renseigné"
        offer_counts[offer] += 1
        category_counts[case["category"] or "Non renseignée"] += 1
        complexity_counts[case["complexity"] or "Non renseignée"] += 1
        if case["tax_regime"]:
            partner_counts[case["tax_regime"]] += 1
        if latest and case["created_at"]:
            age_hours = (latest["exported_at"] - case["created_at"]).total_seconds() / 3600
            if age_hours < 24:
                bucket = "< 24 h"
            elif age_hours < 48:
                bucket = "24–48 h"
            elif age_hours < 72:
                bucket = "48–72 h"
            elif age_hours < 168:
                bucket = "3–7 j"
            elif age_hours < 720:
                bucket = "7–30 j"
            else:
                bucket = "> 30 j"
            age_buckets[(bucket, case["offer_type"] in merchants)] += 1
            if age_hours >= 24:
                overdue_by_motif[motif] += 1
            weekday = case["created_at"].weekday()
            heat[weekday][case["created_at"].hour] += 1

    # Summarize import history using SQL aggregation to avoid loading every
    # historical snapshot into application memory.
    cursor.execute(
        """SELECT i.id, i.exported_at, i.new_count, i.closed_count, i.reopened_count,
                  i.active_count, i.previous_active_count,
                  COUNT(r.case_id) AS open_count,
                  COUNT(r.case_id) FILTER
                    (WHERE r.created_at > i.exported_at - INTERVAL '24 hours'
                       AND r.created_at <= i.exported_at) AS today_count,
                  COUNT(r.case_id) FILTER
                    (WHERE NOT (r.offer_type = ANY(%s))) AS nonmerchant_count,
                  COUNT(r.case_id) FILTER
                    (WHERE r.created_at <= i.exported_at - INTERVAL '24 hours') AS backlog_count,
                  COUNT(r.case_id) FILTER
                    (WHERE NOT (r.offer_type = ANY(%s))
                       AND r.created_at <= i.exported_at - INTERVAL '24 hours')
                    AS nonmerchant_backlog
           FROM dom_imports i
           LEFT JOIN dom_import_rows r ON r.import_id=i.id
           GROUP BY i.id
           ORDER BY i.exported_at, i.id""",
        (list(merchants), list(merchants)),
    )
    trend_rows = cursor.fetchall()
    cursor.execute(
        """SELECT import_id, COUNT(*) AS closed_count,
                  COUNT(*) FILTER (WHERE duration_hours <= %s) AS on_time_count,
                  AVG(duration_hours) AS average_hours
           FROM dom_case_events
           WHERE event_type='CLOSED' AND duration_hours IS NOT NULL
           GROUP BY import_id""",
        (target_hours,),
    )
    cycle_by_import = {row["import_id"]: row for row in cursor.fetchall()}
    trends = []
    for row in trend_rows:
        cycle = cycle_by_import.get(row["id"])
        close_count = cycle["closed_count"] if cycle else 0
        trends.append({
            "import_id": row["id"],
            "date": row["exported_at"].isoformat(timespec="minutes"),
            "label": row["exported_at"].strftime("%d/%m"),
            "open_count": row["open_count"],
            "today_count": row["today_count"],
            "backlog_count": row["backlog_count"],
            "nonmerchant_count": row["nonmerchant_count"],
            "nonmerchant_backlog": row["nonmerchant_backlog"],
            "new_count": row["new_count"],
            "closed_count": row["closed_count"],
            "reopened_count": row["reopened_count"],
            "cycle_rate": (
                cycle["on_time_count"] / close_count * 100 if close_count else None
            ),
        })

    cursor.execute(
        """SELECT e.metadata->>'modified_by' AS modified_by, COUNT(*) AS total
           FROM dom_case_events e
           WHERE e.event_type='CLOSED'
             AND COALESCE(e.metadata->>'modified_by','') <> ''
             AND e.metadata->>'modified_by' NOT ILIKE 'CRMAdminProd-OSN%%'
           GROUP BY e.metadata->>'modified_by' ORDER BY total DESC LIMIT 10"""
    )
    closure_agents = [
        {"label": row["modified_by"], "value": row["total"]}
        for row in cursor.fetchall()
    ]

    cursor.execute(
        """SELECT COALESCE(AVG(duration_hours),0) AS average_hours
           FROM dom_case_events WHERE event_type='CLOSED' AND duration_hours IS NOT NULL"""
    )
    all_cycle = cursor.fetchone()["average_hours"]
    if latest_kpis:
        latest_kpis["average_treatment_hours"] = (
            float(all_cycle) if all_cycle is not None else None
        )

    import_payload = []
    for item in imports:
        data = dict(item)
        for key in ("exported_at", "imported_at"):
            if data.get(key):
                data[key] = data[key].isoformat(timespec="seconds")
        import_payload.append(data)
    last_import_payload = dict(last_import_action) if last_import_action else None
    if last_import_payload:
        for key in ("exported_at", "imported_at"):
            if last_import_payload.get(key):
                last_import_payload[key] = last_import_payload[key].isoformat(
                    timespec="seconds"
                )

    age_order = ["< 24 h", "24–48 h", "48–72 h", "3–7 j", "7–30 j", "> 30 j"]
    age_stack = [
        {
            "label": bucket,
            "merchant": age_buckets[(bucket, True)],
            "nonmerchant": age_buckets[(bucket, False)],
        }
        for bucket in age_order
    ]
    return {
        "has_import": bool(latest),
        "latest_export": latest["exported_at"].isoformat(timespec="seconds") if latest else None,
        "metrics": latest_kpis,
        "previous_metrics": previous_kpis,
        "imports": import_payload,
        "last_import": last_import_payload,
        "settings": settings,
        "trends": trends,
        "age_stack": age_stack,
        "motifs": [
            {"label": label, "value": value, "backlog": overdue_by_motif[label]}
            for label, value in motif_counts.most_common(10)
        ],
        "offers": offer_counts.most_common(10),
        "categories": category_counts.most_common(),
        "complexities": complexity_counts.most_common(),
        "partners": partner_counts.most_common(10),
        "heat": heat,
        "closure_agents": closure_agents,
        "closed_case_count": len(closed_cases),
    }


def _case_records(cursor, filters=None, page=None, page_size=50):
    filters = filters or {}
    cursor.execute(
        "SELECT exported_at FROM dom_imports ORDER BY exported_at DESC, id DESC LIMIT 1"
    )
    latest = cursor.fetchone()
    export_at = latest["exported_at"] if latest else datetime.now()
    kind = "CLOSED" if filters.get("kind") == "closed" else "OPEN"
    clauses = ["status=%s"]
    params = [kind]
    q = (filters.get("q") or "").strip()
    if q:
        clauses.append(
            "(case_id ILIKE %s OR caller_number ILIKE %s OR description ILIKE %s)"
        )
        pattern = f"%{q}%"
        params.extend([pattern, pattern, pattern])
    for key, column in (
        ("motif", "motif"),
        ("offer_type", "offer_type"),
        ("complexity", "complexity"),
        ("category", "category"),
    ):
        value = (filters.get(key) or "").strip()
        if value:
            clauses.append(f"{column}=%s")
            params.append(value)
    cursor.execute("SELECT merchant_offer_types FROM dom_settings WHERE id=1")
    setting = cursor.fetchone()
    raw = setting["merchant_offer_types"] if setting else None
    if raw is None:
        cursor.execute(
            """SELECT DISTINCT offer_type FROM dom_import_rows
               WHERE offer_type IS NOT NULL AND offer_type <> ''"""
        )
        merchant_types = [
            row["offer_type"] for row in cursor.fetchall()
            if "MARCHAND" in row["offer_type"].upper()
        ]
    else:
        merchant_types = json.loads(raw) if isinstance(raw, str) else list(raw)
    merchant = filters.get("merchant")
    if merchant in ("merchant", "nonmerchant"):
        clauses.append("offer_type = ANY(%s)" if merchant == "merchant"
                       else "NOT (offer_type = ANY(%s))")
        params.append(merchant_types)
    age_bucket = (filters.get("age") or "").strip()
    if age_bucket:
        if kind == "OPEN":
            age_expr = "(%s - created_at)"
            age_params = [export_at]
        else:
            age_expr = "close_duration_hours"
            age_params = []
        if age_bucket == "lt24":
            if kind == "OPEN":
                clauses.append(f"{age_expr} < INTERVAL '24 hours' AND created_at <= %s")
                params.extend([export_at, export_at])
            else:
                clauses.append(f"{age_expr} < 24")
        elif age_bucket == "24-48":
            if kind == "OPEN":
                clauses.append(f"{age_expr} >= INTERVAL '24 hours' AND {age_expr} < INTERVAL '48 hours'")
            else:
                clauses.append(f"{age_expr} >= 24 AND {age_expr} < 48")
            params.extend(age_params * 2)
        elif age_bucket == "48-72":
            if kind == "OPEN":
                clauses.append(f"{age_expr} >= INTERVAL '48 hours' AND {age_expr} < INTERVAL '72 hours'")
            else:
                clauses.append(f"{age_expr} >= 48 AND {age_expr} < 72")
            params.extend(age_params * 2)
        elif age_bucket == "3-7":
            if kind == "OPEN":
                clauses.append(f"{age_expr} >= INTERVAL '72 hours' AND {age_expr} < INTERVAL '168 hours'")
            else:
                clauses.append(f"{age_expr} >= 72 AND {age_expr} < 168")
            params.extend(age_params * 2)
        elif age_bucket == "7-30":
            if kind == "OPEN":
                clauses.append(f"{age_expr} >= INTERVAL '168 hours' AND {age_expr} < INTERVAL '720 hours'")
            else:
                clauses.append(f"{age_expr} >= 168 AND {age_expr} < 720")
            params.extend(age_params * 2)
        elif age_bucket == "gt30":
            clauses.append(f"{age_expr} >= INTERVAL '720 hours'" if kind == "OPEN"
                           else f"{age_expr} >= 720")
            params.extend(age_params)
    order = filters.get("sort") or "created_at"
    sort_column = SORT_COLUMNS.get(order, "created_at")
    direction = "ASC" if filters.get("direction") == "asc" else "DESC"
    if order == "age_hours":
        direction = "DESC" if direction == "ASC" else "ASC"
    if order == "is_merchant":
        sort_column = "CASE WHEN offer_type = ANY(%s) THEN 1 ELSE 0 END"
    where = " AND ".join(clauses)
    cursor.execute(f"SELECT COUNT(*) AS total FROM dom_cases WHERE {where}", params)
    total = cursor.fetchone()["total"]
    pagination = ""
    query_params = list(params)
    if order == "is_merchant":
        query_params.append(merchant_types)
    if page is not None:
        pagination = " LIMIT %s OFFSET %s"
        query_params.extend((page_size, (page - 1) * page_size))
    cursor.execute(
        f"""SELECT * FROM dom_cases WHERE {where}
            ORDER BY {sort_column} {direction} NULLS LAST, case_id
            {pagination}""",
        query_params,
    )
    records = [dict(row) for row in cursor.fetchall()]
    for record in records:
        record["is_merchant"] = record["offer_type"] in merchant_types
        if record["created_at"]:
            record["age_hours"] = (
                export_at - record["created_at"]
            ).total_seconds() / 3600
        else:
            record["age_hours"] = None
        for key in ("created_at", "modified_at", "first_seen_at", "last_seen_at", "closed_at"):
            if record.get(key):
                record[key] = record[key].isoformat(timespec="seconds")
    return records, export_at, total


def get_dom_cases_page(cursor, filters=None):
    filters = filters or {}
    try:
        page = max(1, int(filters.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    page_size = 50
    records, export_at, total = _case_records(
        cursor, filters, page=page, page_size=page_size
    )
    options = {}
    for key, column in (
        ("motifs", "motif"),
        ("offer_types", "offer_type"),
        ("complexities", "complexity"),
        ("categories", "category"),
    ):
        cursor.execute(
            f"""SELECT DISTINCT {column} AS value FROM dom_cases
                WHERE {column} IS NOT NULL AND {column} <> '' ORDER BY value"""
        )
        options[key] = [row["value"] for row in cursor.fetchall()]
    return {
        "cases": records,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, math.ceil(total / page_size)),
        "options": options,
        "exported_at": export_at.isoformat(timespec="seconds"),
    }


def get_dom_cases_for_export(cursor, filters=None):
    records, _export_at, _total = _case_records(cursor, filters, page=None)
    return records


def get_dom_case_detail(cursor, case_id):
    cursor.execute("SELECT * FROM dom_cases WHERE case_id=%s", (case_id,))
    row = cursor.fetchone()
    if not row:
        return None
    result = dict(row)
    cursor.execute(
        """SELECT event_type, event_at, duration_hours
           FROM dom_case_events WHERE case_id=%s ORDER BY event_at, id""",
        (case_id,),
    )
    result["events"] = [
        {
            "event_type": event["event_type"],
            "event_at": event["event_at"].isoformat(timespec="seconds"),
            "duration_hours": event["duration_hours"],
        }
        for event in cursor.fetchall()
    ]
    if result.get("last_seen_at") and (
        not result.get("first_seen_at")
        or result["last_seen_at"] != result["first_seen_at"]
    ):
        result["events"].append({
            "event_type": "LAST_SEEN",
            "event_at": result["last_seen_at"].isoformat(timespec="seconds"),
            "duration_hours": None,
        })
    result["events"].sort(key=lambda item: item["event_at"])
    for key in ("modified_at", "created_at", "first_seen_at", "last_seen_at", "closed_at"):
        if result.get(key):
            result[key] = result[key].isoformat(timespec="seconds")
    return result


def make_dom_cases_xlsx(records):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Cas DOM"
    headers = (
        "Numéro du case", "Créé le", "Âge (h)", "Catégorie", "Motif",
        "Type Offre", "Marchand / Hors marchand", "Complexité",
        "Numéro Appelant", "Régime fiscal", "Modifié par", "Modifié le",
        "Statut", "Date clôture estimée",
    )
    sheet.append(headers)
    orange = PatternFill("solid", fgColor="FF7900")
    for cell in sheet[1]:
        cell.fill = orange
        cell.font = Font(bold=True, color="000000")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for record in records:
        sheet.append([
            record.get("case_id"),
            record.get("created_at"),
            round(record.get("age_hours") or 0, 1),
            record.get("category"),
            record.get("motif"),
            record.get("offer_type"),
            "Marchand" if record.get("is_merchant") else "Hors marchand",
            record.get("complexity"),
            record.get("caller_number"),
            record.get("tax_regime"),
            record.get("modified_by"),
            record.get("modified_at"),
            record.get("status"),
            record.get("closed_at"),
        ])
    widths = [28, 21, 12, 18, 40, 28, 24, 18, 20, 25, 28, 21, 14, 24]
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[chr(64 + index)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def _format_kpi_value(key, value):
    if value is None:
        return "—"
    if key == "cycle_rate":
        return f"{value:.2f}".replace(".", ",") + " %"
    return f"{int(value):,}".replace(",", " ")


def make_dom_kpi_xlsx(metrics):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Case DOM BO"
    sheet.append(["Items", "Case DOM BO"])
    labels = (
        ("En instance", "open_count"),
        ("En cours (Case du jour)", "today_count"),
        ("Instances hors marchand", "nonmerchant_count"),
        ("Temps de cycle", "cycle_rate"),
        ("backlog + 24H", "backlog_count"),
        ("backlog + 24H (Hors marchand)", "nonmerchant_backlog"),
    )
    orange = PatternFill("solid", fgColor="FFC000")
    salmon = PatternFill("solid", fgColor="F4B183")
    green = PatternFill("solid", fgColor="00B050")
    grey = PatternFill("solid", fgColor="808080")
    for cell in sheet[1]:
        cell.fill = grey
        cell.font = Font(bold=True, color="FFFFFF")
    for index, (label, key) in enumerate(labels, start=2):
        sheet.cell(index, 1, label)
        value = metrics.get(key) if metrics else None
        sheet.cell(index, 2, _format_kpi_value(key, value))
        sheet.cell(index, 1).fill = orange
        sheet.cell(index, 1).font = Font(bold=True, color="000000")
        sheet.cell(index, 2).fill = green if key == "cycle_rate" else (
            PatternFill(fill_type=None) if index % 2 == 0 else salmon
        )
        sheet.cell(index, 2).alignment = Alignment(horizontal="right")
    sheet.column_dimensions["A"].width = 38
    sheet.column_dimensions["B"].width = 22
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def make_dom_kpi_png(metrics):
    width, row_height, header_height = 960, 62, 54
    height = header_height + row_height * 6
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font_candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/nix/store/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    )
    font_path = next((path for path in font_candidates if os.path.exists(path)), None)
    font = ImageFont.truetype(font_path, 22) if font_path else ImageFont.load_default()
    regular_path = font_path.replace("-Bold", "") if font_path else None
    regular = ImageFont.truetype(regular_path, 22) if regular_path and os.path.exists(regular_path) else font
    split = 610
    draw.rectangle((0, 0, split, header_height), fill="#808080")
    draw.rectangle((split, 0, width, header_height), fill="#808080")
    draw.text((22, 14), "Items", fill="#111111", font=font)
    draw.text((split + 22, 14), "Case DOM BO", fill="#111111", font=font)
    labels = (
        ("En instance", "open_count"),
        ("En cours (Case du jour)", "today_count"),
        ("Instances hors marchand", "nonmerchant_count"),
        ("Temps de cycle", "cycle_rate"),
        ("backlog + 24H", "backlog_count"),
        ("backlog + 24H (Hors marchand)", "nonmerchant_backlog"),
    )
    for index, (label, key) in enumerate(labels):
        y = header_height + index * row_height
        draw.rectangle((0, y, split, y + row_height), fill="#FFC000")
        background = "#00B050" if key == "cycle_rate" else (
            "#F4B183" if index % 2 else "#FFFFFF"
        )
        draw.rectangle((split, y, width, y + row_height), fill=background)
        draw.rectangle((0, y, width, y + row_height), outline="#777777", width=1)
        draw.text((15, y + 19), label, fill="#111111", font=font)
        value = _format_kpi_value(key, metrics.get(key) if metrics else None)
        box = draw.textbbox((0, 0), value, font=regular)
        draw.text((width - 22 - (box[2] - box[0]), y + 19),
                  value, fill="#111111", font=regular)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer
