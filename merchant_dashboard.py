"""Business logic for the Merchant Incident Dashboard.

The module deliberately keeps the raw upload alongside normalized fields.  It
does not depend on Flask so it can be exercised independently and keeps the
existing Orange Money form routes untouched.
"""

import csv
import hashlib
import io
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone


CATEGORIES = [
    "MERCHANT", "P2P", "RÉSILIATION", "ANNULATION", "BANK", "CARD",
    "RETRAIT", "DÉPÔT", "TRANSFERT", "TECHNIQUE", "AUTRES",
]

FIELD_LABELS = {
    "case_id": "Case ID",
    "client": "Client",
    "client_number": "Numéro client",
    "case_date": "Date",
    "payment_date": "Date de paiement",
    "modified_at": "Dernière modification",
    "amount": "Montant",
    "case_type": "Type",
    "title": "Titre du case",
    "motif": "Motif",
    "category_source": "Catégorie",
    "partner": "Partenaire",
    "merchant": "Marchand",
    "reference": "Référence",
    "transaction_id": "ID transaction",
    "channel": "Canal",
    "status": "Statut",
    "processing_group": "Groupe de traitement",
    "agent": "Agent / Modifié par",
    "contact_number": "Numéro de contact",
    "merchant_code_entered": "Code marchand saisi",
    "merchant_code_correct": "Bon code marchand",
    "partner_return": "Retour partenaire",
    "description": "Description",
    "group": "Groupe principal",
    "is_merchant": "Cas marchand",
    "incident_uuid": "Incident Salesforce",
}

FIELD_ALIASES = {
    "case_id": ["case", "case id", "caseid", "numero case", "num case",
                "numero du case", "numéro du case",
                "numero dossier", "dossier", "ticket", "incident id"],
    "client": ["client", "nom client", "customer", "customer name"],
    "client_number": ["numero client", "num client", "telephone", "tel",
                      "phone", "msisdn", "numero telephone", "numero appelant",
                      "numéro appelant"],
    "case_date": ["date", "date paiement", "date creation", "date de creation",
                  "cree le", "créé le",
                  "date incident", "created at", "opened at"],
    "modified_at": ["modifie le", "modifié le", "last modified",
                    "date modification", "derniere modification"],
    "amount": ["montant", "amount", "montant transaction", "valeur"],
    "case_type": ["type", "type reclamation", "type de reclamation",
                  "nature", "nature du dossier", "incident type"],
    "title": ["titre du case", "titre case", "case title", "titre"],
    "motif": ["motif", "intitule", "intitule reclamation", "reclamation",
              "probleme", "reason", "libelle"],
    "category_source": ["categorie", "category", "famille", "segment"],
    "partner": ["partenaire", "partner", "provider", "prestataire"],
    "merchant": ["merchant", "marchand", "nom marchand", "merchant name",
                 "enseigne"],
    "reference": ["reference", "ref", "reference dossier", "reference client"],
    "transaction_id": ["id transaction", "transaction id", "transaction",
                       "trx id", "numero transaction", "id trx"],
    "channel": ["canal", "channel", "source", "point de contact"],
    "status": ["statut", "status", "etat", "state", "resolution"],
    "processing_group": ["groupe traitement", "groupe de traitement",
                         "groupe de traitement de l agent",
                         "groupe agent", "team", "equipe"],
    "agent": ["modifie par", "modifié par", "agent", "owner",
              "assigned to", "assigne a"],
    "contact_number": ["numero contact", "numero de contact",
                       "numero joignabilite", "contact"],
    "partner_return": ["retour partenaire", "partner return", "feedback",
                       "reponse partenaire", "commentaire partenaire"],
    "description": ["description", "details", "detail", "commentaire"],
    "incident_uuid": ["incident", "incident id", "uuid incident"],
}

CRM_SUBCATEGORIES = {
    "PAI-SER-DOUBLE PAIEMENT": "Double Paiement",
    "REC-SER-PAIEMENT NON PRIS EN COMPTE": "Paiement non pris en compte",
    "ASS-SER-ERREUR CODE MARCHAND": "Erreur code marchand",
    "REC-SER-ERREUR PAIEMENT": "Erreur paiement",
    "REC-SER- ECHEC PAIEMENT": "Echec paiement",
    "REC-SER-ECHEC PAIEMENT": "Echec paiement",
    "REC-SER-PERTE UV": "Perte UV",
    "GEST-SER-RETABLISSEMENT COMPTE": "Rétablissement compte",
    "GEST-SER-DEMANDE SUSPENSION": "Demande suspension",
    "GEST-ACT-LEVEE DE SUSPENSION POUR MOTIF VOL/PERTE":
        "Levée suspension vol/perte",
    "REC-SER-ECHEC TRANSACTION": "Echec transaction",
    "REC-SER-ECHEC TRANSFERT NATIONAL": "Echec transfert",
    "REC-SER-ECHEC OUVERTURE COMPTE": "Echec ouverture compte",
    "REC-SER-ECHEC INSCRIPTION": "Echec inscription",
    "REC-SER-RETRAITS MULTIPLES SUITE NOTIF NON RECUE":
        "Retraits multiples",
    "GEST-SER-DEPLAFONNEMENT": "Déplafonnement",
    "REC-SER-PASS ACHETE NON POSITIONNE": "Pass non positionné",
    "REC-SER-RETARD RETABLISSEMENT": "Retard rétablissement",
    "REC-SER-ECHEC CONSULTATION HISTORIQUE":
        "Echec consultation historique",
    "REC-SER-ECHEC VISUALISATION": "Echec visualisation",
    "ASS-SER-ASSISTANCE RENVOI CODE/NOTIFICATION":
        "Renvoi code/notification",
    "DEBLOCAGE ET REINITIALISATION COMPTE OM TVO":
        "Déblocage/Réinitialisation compte",
}

MERCHANT_MOTIFS = {
    "PAI-SER-DOUBLE PAIEMENT",
    "REC-SER-PAIEMENT NON PRIS EN COMPTE",
    "ASS-SER-ERREUR CODE MARCHAND",
    "REC-SER-ERREUR PAIEMENT",
    "REC-SER- ECHEC PAIEMENT",
    "REC-SER-ECHEC PAIEMENT",
    "REC-SER-PASS ACHETE NON POSITIONNE",
}

PARTNER_KEYWORDS = [
    "AFRICA SATELLITE", "FLUTTERWAVE", "GAINDE2000", "GAINDE",
    "SEN TIMBRE", "FAY SAMA IMPOT", "SAMA IMPOT", "WIN WIN",
    "WIN BET", "WINBET", "MEGAPARI", "MELBET", "1XBET", "XBET",
    "BRIOCHE", "AUCHAN", "ATAC", "SHELL", "SETER", "JUMIA", "ELTON",
    "BRT", "ORBIS", "CANAL", "PARFOIS", "ZOTAP", "HORS BUS",
    "AFRICA BOX", "STARLINK", "SONATEL", "COMASEL", "TAF TAF", "TER",
    "E PAY", "DGID", "API",
]

SUBCATEGORY_RULES = [
    ("MERCHANT", "PAIEMENT NON PRIS EN COMPTE", [
        "paiement non pris", "paiement pas pris", "non pris en compte",
        "payment not received", "debite mais non recu", "débité mais non reçu",
        "paiement non recu", "paiement non reçu",
    ]),
    ("MERCHANT", "ERREUR CODE MARCHAND", [
        "code marchand", "code commercant", "code commerçant",
        "mauvais code", "wrong merchant code", "code incorrect",
    ]),
    ("MERCHANT", "ERREUR MONTANT", [
        "erreur montant", "montant incorrect", "mauvais montant",
        "wrong amount", "amount error",
    ]),
    ("MERCHANT", "DOUBLE PAIEMENT", [
        "double paiement", "paiement double", "paye deux fois",
        "payé deux fois", "duplicat paiement", "duplicate payment",
    ]),
    ("MERCHANT", "MAUVAIS MARCHAND", [
        "mauvais marchand", "mauvais commercant", "mauvais commerçant",
        "wrong merchant", "mauvaise enseigne",
    ]),
    ("MERCHANT", "ANNULATION PAIEMENT MARCHAND", [
        "annulation paiement marchand", "annulation marchand",
        "annuler paiement marchand",
    ]),
    ("P2P", "ANNULATION P2P", ["annulation p2p", "annuler transfert p2p"]),
    ("P2P", "P2P NON REÇU", ["p2p non recu", "p2p non reçu", "transfert p2p non"]),
    ("P2P", "ERREUR P2P", ["erreur p2p", "probleme p2p", "problème p2p"]),
    ("P2P", "DOUBLE TRANSFERT", ["double transfert", "transfert en double"]),
    ("P2P", "TRANSFERT VERS MAUVAIS NUMÉRO", [
        "mauvais numero", "mauvais numéro", "wrong number",
    ]),
    ("RÉSILIATION", "DEMANDE DE RÉSILIATION", [
        "demande de resiliation", "demande de résiliation", "resilier",
        "résilier", "resiliation", "résiliation",
    ]),
    ("ANNULATION", "ANNULATION DE PAIEMENT", [
        "annulation de paiement", "annuler paiement", "cancel payment",
    ]),
    ("ANNULATION", "ANNULATION DE TRANSFERT", [
        "annulation de transfert", "annuler transfert",
    ]),
    ("BANK", "WALLET TO BANK", ["wallet to bank", "wallet vers bank"]),
    ("BANK", "BANK TO WALLET", ["bank to wallet", "bank vers wallet"]),
    ("BANK", "PROBLÈME BANCAIRE", ["probleme bancaire", "problème bancaire",
                                    "paiement bancaire"]),
    ("CARD", "PAIEMENT CARTE", ["paiement carte", "card payment"]),
    ("CARD", "PROBLÈME CARTE", ["probleme carte", "problème carte"]),
    ("CARD", "RETRAIT CARTE", ["retrait carte", "card withdrawal"]),
    ("RETRAIT", "RETRAIT NON EFFECTUÉ", [
        "retrait non effectue", "retrait non effectué", "cashout failed",
    ]),
    ("RETRAIT", "RETRAIT DÉBITÉ", ["retrait debite", "retrait débité"]),
    ("RETRAIT", "ERREUR RETRAIT", ["erreur retrait", "probleme retrait",
                                    "problème retrait"]),
    ("DÉPÔT", "DÉPÔT NON PRIS EN COMPTE", [
        "depot non pris", "dépôt non pris", "depot non compte",
    ]),
    ("DÉPÔT", "ERREUR DÉPÔT", ["erreur depot", "erreur dépôt", "probleme depot",
                               "problème dépôt"]),
    ("TRANSFERT", "TRANSFERT NON REÇU", [
        "transfert non recu", "transfert non reçu", "non reception",
        "non réception",
    ]),
    ("TRANSFERT", "ERREUR TRANSFERT", ["erreur transfert", "probleme transfert",
                                       "problème transfert"]),
    ("TECHNIQUE", "BUG", ["bug", "defaut", "défaut"]),
    ("TECHNIQUE", "ERREUR SYSTÈME", ["erreur systeme", "erreur système",
                                      "system error"]),
    ("TECHNIQUE", "API", ["api", "web service"]),
    ("TECHNIQUE", "PROBLÈME PLATEFORME", ["probleme plateforme",
                                          "problème plateforme", "plateforme"]),
]

CATEGORY_WORDS = {
    "MERCHANT": ["merchant", "marchand", "commercant", "commerçant"],
    "P2P": ["p2p"],
    "RÉSILIATION": ["resiliation", "résiliation"],
    "ANNULATION": ["annulation", "annuler", "cancel"],
    "BANK": ["bank", "bancaire", "wallet to bank", "bank to wallet"],
    "CARD": ["card", "carte"],
    "RETRAIT": ["retrait", "cashout"],
    "DÉPÔT": ["depot", "dépôt"],
    "TRANSFERT": ["transfert", "transfer"],
    "TECHNIQUE": ["technique", "bug", "api", "systeme", "système",
                  "plateforme"],
}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def strip_accents(value):
    return "".join(c for c in unicodedata.normalize("NFD", str(value))
                   if unicodedata.category(c) != "Mn")


def normalize_text(value):
    if value is None:
        return ""
    value = strip_accents(str(value)).upper()
    return re.sub(r"\s+", " ", value).strip()


def normalize_header(value):
    return re.sub(r"[^a-z0-9]+", " ", strip_accents(str(value)).lower()).strip()


def as_text(value):
    if value is None:
        return ""
    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass
    return str(value).strip()


def parse_amount(value):
    text = as_text(value)
    if not text:
        return None
    text = text.upper().replace("FCFA", "").replace("CFA", "")
    text = text.replace("\u00a0", "").replace(" ", "")
    text = re.sub(r"[^0-9,.\-]", "", text)
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    elif "." in text:
        # CRM descriptions commonly write French thousands as "2.000".
        # Keep an actual decimal such as "12.50" as a decimal.
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", text):
            text = text.replace(".", "")
    try:
        return round(float(text), 2)
    except ValueError:
        return None


def parse_date(value):
    text = as_text(value)
    if not text:
        return ""
    # Salesforce exports Excel dates as serial numbers.  Treat integer-like
    # values as days from Excel's 1899-12-30 epoch before generic parsing.
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            serial = float(text)
            if 1 <= serial <= 100000:
                from datetime import timedelta
                return (datetime(1899, 12, 30) +
                        timedelta(days=serial)).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError):
            pass
    try:
        import pandas as pd
        parsed = pd.to_datetime(text, dayfirst=True, errors="coerce")
        if not pd.isna(parsed):
            return parsed.strftime("%Y-%m-%d")
    except Exception:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(text[:10], pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _description_value(description, labels, max_length=180):
    """Read a value after a CRM label, stopping at the next labelled line."""
    text = as_text(description).replace("\r", "\n")
    label_expr = "|".join(re.escape(strip_accents(label)) for label in labels)
    pattern = re.compile(
        rf"(?im)(?:^|\n)\s*(?:{label_expr})\s*:?\s*(.+?)(?=\n\s*[A-Za-zÀ-ÿ][^:\n]{{0,70}}\s*:|\Z)"
    )
    match = pattern.search(strip_accents(text))
    if not match:
        # Also accept labels embedded after a sentence or bullet.
        pattern = re.compile(
            rf"(?i)(?:{label_expr})\s*:?\s*([^;\n]+)"
        )
        match = pattern.search(strip_accents(text))
    return re.sub(r"\s+", " ", match.group(1)).strip()[:max_length] if match else ""


def extract_description_fields(description):
    """Extract business fields embedded in the CRM Description column."""
    description = as_text(description)
    payment_raw = _description_value(description, [
        "La date de paiement", "Date de paiement", "date paiement",
    ])
    number = _description_value(description, [
        "Le numéro ayant effectué la transaction",
        "Numéro ayant effectué la transaction", "ND", "Numéro client",
        "Numéro",
    ], 80)
    amount_raw = _description_value(description, [
        "Le montant de la transaction", "Montant de la transaction",
        "Le montant", "Montant",
    ], 80)
    transaction = _description_value(description, [
        "L’id de transaction", "L'id de transaction", "ID transaction",
        "Id", "Transaction ID", "Référence",
    ], 100)
    partner_raw = _description_value(description, [
        "Le nom du partenaire marchand", "Partenaire",
    ])
    merchant_raw = _description_value(description, [
        "Nom du marchand", "Marchand", "Merchant",
    ])
    channel_raw = _description_value(description, [
        "Canal de souscription", "Canal",
    ])
    contact = _description_value(description, [
        "Numéro de contact", "Numéro de joignabilité", "Contact",
    ], 80)
    entered_code = _description_value(description, [
        "Code marchand saisi par erreur", "Code marchand saisi",
        "Code commerçant saisi",
    ], 100)
    correct_code = _description_value(description, [
        "Bon code marchand", "Bon code commerçant", "Code marchand correct",
    ], 100)
    # A transaction number is a better fallback than a sentence fragment.
    if number:
        number_match = re.search(r"\b(?:\+?221\s*)?(7\d{8})\b", number)
        number = number_match.group(1) if number_match else number
    transaction_match = re.search(
        r"\b[A-Z]{1,5}\d{6}\.\d{4}\.[A-Z0-9]+\b", transaction.upper()
    )
    if transaction_match:
        transaction = transaction_match.group(0)
    partner = normalize_text(partner_raw).title() if partner_raw else ""
    merchant = normalize_text(merchant_raw).title() if merchant_raw else ""
    if partner_raw and not merchant:
        merchant = partner
    return {
        "payment_date": parse_date(payment_raw),
        "client_number": number,
        "amount": parse_amount(amount_raw),
        "transaction_id": transaction.strip(),
        "partner": partner,
        "merchant": merchant,
        "channel": normalize_channel(channel_raw),
        "contact_number": contact,
        "merchant_code_entered": entered_code,
        "merchant_code_correct": correct_code,
    }


def normalize_channel(value):
    text = normalize_text(value)
    if not text:
        return ""
    if text in ("MAXIT", "MAX IT", "MAX-IT"):
        return "MAX IT"
    if "APPLICATION" in text or text in ("APP", "MOBILE"):
        return "APPLICATION"
    if "USSD" in text:
        return "USSD"
    if "WEB" in text:
        return "WEB"
    if "API" in text:
        return "API"
    return text[:40]


def crm_motif_info(motif, description=""):
    """Return the CRM-defined group, readable subcategory and merchant flag."""
    original = normalize_text(motif)
    # Motif is the source of truth; tolerate accidental spaces after dashes.
    compact = re.sub(r"\s*-\s*", "-", original)
    group = "AUTRES"
    for prefix, label in (
        ("PAI-", "PAIEMENT"),
        ("GEST-", "GESTION"),
        ("REC-", "RECLAMATION"),
        ("ASS-", "ASSISTANCE"),
    ):
        if compact.startswith(prefix):
            group = label
            break
    subcategory = CRM_SUBCATEGORIES.get(original)
    if not subcategory:
        subcategory = CRM_SUBCATEGORIES.get(compact)
    if not subcategory:
        subcategory = original.split("-", 2)[-1].strip().title() if "-" in original else (
            original.title() if original else "À classifier"
        )
    is_merchant = int(original in MERCHANT_MOTIFS)
    return group, subcategory, is_merchant


def partner_from_description(description):
    """Recognize a known merchant partner, case-insensitively, from Description."""
    haystack = normalize_text(description)
    for keyword in sorted(PARTNER_KEYWORDS, key=len, reverse=True):
        if normalize_text(keyword) in haystack:
            return keyword.title()
    return "Autre marchand"


def normalize_status(value):
    text = normalize_text(value)
    if not text:
        return "ACTIVE"
    if text in ("ACTIF", "ACTIVE", "NOUVEAU", "NEW", "EN COURS", "IN PROGRESS"):
        return "OPEN"
    if any(word in text for word in ["CLOSED", "CLOTUR", "CLOTURE", "FERME",
                                     "RESOLU", "RESOLVED", "TERMINE"]):
        return "CLOSED"
    if any(word in text for word in ["PENDING", "ATTENTE", "PARTENAIRE"]):
        return "PENDING_PARTNER"
    if any(word in text for word in ["ESCALA", "ESCALATED"]):
        return "ESCALATED"
    if any(word in text for word in ["OPEN", "OUVERT", "EN COURS", "IN PROGRESS"]):
        return "OPEN"
    if any(word in text for word in ["REGULAR", "REGULARISE", "REGULARISÉ"]):
        return "RESOLVED"
    return text[:40]


def detect_mapping(columns):
    normalized = {column: normalize_header(column) for column in columns}
    result = {}
    used = set()
    for field, aliases in FIELD_ALIASES.items():
        aliases_norm = [normalize_header(alias) for alias in aliases]
        ranked = []
        for column, header in normalized.items():
            if column in used:
                continue
            score = 0
            for alias in aliases_norm:
                if header == alias:
                    score = max(score, 100)
                elif header.startswith(alias) or alias.startswith(header):
                    score = max(score, 82)
                elif alias in header:
                    score = max(score, 68)
            if score:
                ranked.append((score, column))
        if ranked:
            ranked.sort(key=lambda item: (-item[0], str(item[1])))
            result[field] = ranked[0][1]
            used.add(ranked[0][1])
        else:
            result[field] = None
    return result


def _source_value(row, mapping, field):
    source = mapping.get(field)
    return as_text(row.get(source)) if source else ""


def classify_case(row):
    mapping = row.get("_mapping", {})
    source_text = " ".join(
        _source_value(row, mapping, field)
        for field in ("motif", "title", "case_type", "category_source",
                      "description")
    )
    normalized = normalize_text(source_text).lower()
    motif_text = normalize_text(_source_value(row, mapping, "motif")).lower()
    title_text = normalize_text(_source_value(row, mapping, "title")).lower()
    description_text = normalize_text(
        _source_value(row, mapping, "description")
    ).lower()
    merchant_signal = any(term in normalized for term in (
        "merchant", "marchand", "commercant", "commerçant",
        "code marchand", "partenaire marchand", "paiement marchand",
    ))
    for category, subcategory, keywords in SUBCATEGORY_RULES:
        keyword_match = any(
            normalize_text(keyword).lower() in motif_text
            for keyword in keywords
        )
        keyword_match = keyword_match or any(
            normalize_text(keyword).lower() in (title_text or description_text)
            for keyword in keywords
        )
        # "Paiement non pris en compte" is not enough by itself to call a
        # case Merchant; the CRM description/title must corroborate it.
        if category == "MERCHANT" and keyword_match and not merchant_signal:
            continue
        if keyword_match:
            return category, subcategory, 0.96
    explicit = normalize_text(_source_value(row, mapping, "category_source"))
    for category, keywords in CATEGORY_WORDS.items():
        if any(normalize_text(keyword).lower() in explicit.lower()
               for keyword in keywords):
            return category, "AUTRE", 0.82
    for category, keywords in CATEGORY_WORDS.items():
        if any(normalize_text(keyword).lower() in normalized
               for keyword in keywords):
            return category, "AUTRE", 0.73
    return "AUTRES", "À CLASSIFIER", 0.35


def _identity(record):
    for field in ("case_id", "transaction_id", "reference"):
        value = normalize_text(record.get(field))
        if value:
            return value
    values = "|".join(normalize_text(record.get(field)) for field in (
        "client_number", "case_date", "amount", "partner", "motif",
    ))
    return "AUTO-" + hashlib.sha1(values.encode("utf-8")).hexdigest()[:18].upper()


def _read_dataframe(file_bytes, filename):
    import pandas as pd
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "csv":
        try:
            return pd.read_csv(io.BytesIO(file_bytes), dtype=object)
        except Exception:
            return pd.read_csv(io.BytesIO(file_bytes), sep=";", dtype=object)
    if ext in ("xlsx", "xls"):
        engine = "openpyxl" if ext == "xlsx" else None
        return pd.read_excel(io.BytesIO(file_bytes), engine=engine, dtype=object)
    raise ValueError("Format non supporté. Utilisez .xlsx, .xls ou .csv.")


def prepare_upload(file_bytes, filename, mapping_override=None):
    dataframe = _read_dataframe(file_bytes, filename)
    columns = [str(column) for column in dataframe.columns]
    detected = detect_mapping(columns)
    mapping = dict(detected)
    if mapping_override:
        for field, column in mapping_override.items():
            if field in FIELD_LABELS and column in columns:
                mapping[field] = column

    records = []
    raw_rows = []
    for _, source_row in dataframe.iterrows():
        raw = {str(key): (None if value is None else str(value))
               for key, value in source_row.to_dict().items()}
        if not any(as_text(value) for value in raw.values()):
            continue
        row = dict(raw)
        row["_mapping"] = mapping
        description = _source_value(row, mapping, "description")
        extracted = extract_description_fields(description)
        category, subcategory, confidence = classify_case(row)
        client = _source_value(row, mapping, "client")
        if not client and description:
            client_match = re.search(
                r"(?i)\b(?:mme|madame|mr|monsieur|m)\.?\s+"
                r"([A-ZÀ-ÿ][A-ZÀ-ÿ' -]{2,}?)(?=\s+(?:soutient|déclare|"
                r"signale|affirme|a fait|indique)\b)",
                description,
            )
            client = client_match.group(1).strip() if client_match else ""
        direct_client_number = _source_value(row, mapping, "client_number")
        direct_amount = _source_value(row, mapping, "amount")
        direct_transaction = _source_value(row, mapping, "transaction_id")
        direct_partner = _source_value(row, mapping, "partner")
        direct_merchant = _source_value(row, mapping, "merchant")
        direct_channel = _source_value(row, mapping, "channel")
        incident_uuid = _source_value(row, mapping, "incident_uuid")
        motif = _source_value(row, mapping, "motif")
        crm_group, crm_subcategory, is_merchant = crm_motif_info(
            motif, description
        )
        crm_partner = partner_from_description(description) if is_merchant else ""
        record = {
            "case_id": _source_value(row, mapping, "case_id"),
            "client": client,
            "client_number": direct_client_number or extracted["client_number"],
            "case_date": parse_date(_source_value(row, mapping, "case_date")),
            "payment_date": extracted["payment_date"],
            "modified_at": parse_date(_source_value(row, mapping, "modified_at")),
            "amount": parse_amount(direct_amount) if direct_amount else extracted["amount"],
            "case_type": _source_value(row, mapping, "case_type"),
            "title": _source_value(row, mapping, "title"),
            "motif": motif,
            "category_source": _source_value(row, mapping, "category_source"),
            "partner": (direct_partner or extracted["partner"] or crm_partner)
                       if is_merchant else "",
            "merchant": (direct_merchant or extracted["merchant"] or crm_partner)
                        if is_merchant else "",
            "reference": _source_value(row, mapping, "reference"),
            "transaction_id": direct_transaction or extracted["transaction_id"],
            "channel": normalize_channel(direct_channel) or extracted["channel"],
            "status": normalize_status(_source_value(row, mapping, "status")),
            "processing_group": _source_value(row, mapping, "processing_group"),
            "agent": _source_value(row, mapping, "agent"),
            "contact_number": _source_value(row, mapping, "contact_number") or extracted["contact_number"],
            "merchant_code_entered": extracted["merchant_code_entered"],
            "merchant_code_correct": extracted["merchant_code_correct"],
            "partner_return": _source_value(row, mapping, "partner_return"),
            "description": description,
            "group": crm_group,
            "is_merchant": is_merchant,
            "incident_uuid": incident_uuid,
            "category": category,
            "subcategory": crm_subcategory if motif else subcategory,
            "confidence": confidence,
            "raw": raw,
        }
        record["case_id"] = record["case_id"].strip() or _identity(record)
        record["case_id"] = normalize_text(record["case_id"])
        records.append(record)
        raw_rows.append(raw)

    seen = set()
    unique_records = []
    duplicate_count = 0
    for record in records:
        if record["case_id"] in seen:
            duplicate_count += 1
            continue
        seen.add(record["case_id"])
        unique_records.append(record)

    dates = [record["case_date"] for record in records if record["case_date"]]
    required_detected = any(mapping.get(field) for field in
                            ("case_id", "transaction_id", "reference"))
    content_detected = any(mapping.get(field) for field in
                           ("motif", "case_type", "category_source"))
    reliable_shape = bool(records and required_detected and content_detected)
    preview = []
    for record in records[:8]:
        preview.append({
            "case_id": record["case_id"],
            "case_date": record["case_date"],
            "motif": record["motif"] or record["case_type"] or "—",
            "category": record["category"],
            "partner": record["partner"] or "—",
            "amount": record["amount"],
            "status": record["status"],
        })
    return {
        "filename": filename,
        "file_size": len(file_bytes),
        "row_count": len(records),
        "unique_row_count": len(unique_records),
        "column_count": len(columns),
        "columns": columns,
        "mapping": mapping,
        "mapping_labels": FIELD_LABELS,
        "period_start": min(dates) if dates else "",
        "period_end": max(dates) if dates else "",
        "reliable_shape": reliable_shape,
        "duplicate_count": duplicate_count,
        "records": unique_records,
        "preview": preview,
    }


def _json(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def import_upload(conn, prepared, filename, uploaded_by, confirm_closure=False):
    records = prepared["records"]
    now = _now()
    previous = conn.execute(
        "SELECT * FROM incident_imports WHERE status='COMPLETED' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    previous_count = int(previous["unique_row_count"]) if previous else 0
    ratio_ok = not previous or prepared["unique_row_count"] >= previous_count * 0.2
    reliable = bool(prepared["reliable_shape"] and prepared["row_count"] > 0
                    and ratio_ok)
    # A reliable, structurally valid import is authoritative by default:
    # disappeared cases are closed automatically.  Confirmation is only
    # needed by callers that explicitly choose to gate a risky import.
    closure_allowed = bool(reliable or confirm_closure)
    if previous and prepared["unique_row_count"] < previous_count * 0.2:
        closure_allowed = False

    conn.execute(
        """INSERT INTO incident_imports
        (filename, uploaded_at, uploaded_by, row_count, unique_row_count,
         column_count, period_start, period_end, status, reliable,
         closure_allowed, new_count, closed_count, active_count,
         duplicate_count, analysis_json)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (filename, now, uploaded_by, prepared["row_count"],
         prepared["unique_row_count"], prepared["column_count"],
         prepared["period_start"], prepared["period_end"], "PROCESSING",
         int(reliable), int(closure_allowed), 0, 0, 0,
         prepared["duplicate_count"], "{}"),
    )
    import_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    previous_ids = set()
    if previous:
        previous_ids = {
            row[0] for row in conn.execute(
                "SELECT case_id FROM incident_case_imports WHERE import_id=?",
                (previous["id"],)
            ).fetchall()
        }
    current_ids = {record["case_id"] for record in records}
    new_count = len(current_ids - previous_ids) if previous else len(current_ids)
    closed_count = 0

    for record in records:
        case_id = record["case_id"]
        old = conn.execute(
            "SELECT * FROM incident_cases WHERE case_id=?", (case_id,)
        ).fetchone()
        normalized = {key: value for key, value in record.items()
                      if key not in ("raw", "confidence", "category_source")}
        normalized_json = _json(normalized)
        if old:
            old_status = old["status"]
            new_status = record["status"] or "ACTIVE"
            if new_status == "CLOSED" and old_status != "CLOSED":
                closed_at = now
            elif old_status == "CLOSED" and new_status != "CLOSED":
                closed_at = None
            else:
                closed_at = old["closed_at"]
            changed = any(str(old[field] or "") != str(record.get(field) or "")
                          for field in ("transaction_id", "reference",
                                         "client_number", "amount", "category",
                                         "subcategory", "partner", "merchant",
                                         "channel", "status", "payment_date",
                                         "modified_at", "title",
                                         "processing_group", "agent",
                                         "contact_number",
                                         "merchant_code_entered",
                                         "merchant_code_correct",
                                         "description", "group", "is_merchant",
                                         "incident_uuid"))
            conn.execute(
                """UPDATE incident_cases SET transaction_id=?, reference=?,
                client_number=?, client=?, case_date=?, payment_date=?,
                modified_at=?, amount=?, case_type=?, title=?, motif=?,
                category=?, subcategory=?, partner=?, merchant=?, channel=?,
                status=?, processing_group=?, agent=?, contact_number=?,
                merchant_code_entered=?, merchant_code_correct=?,
                partner_return=?, description=?, "group"=?, is_merchant=?,
                incident_uuid=?, last_seen_at=?,
                closed_at=?, import_count=import_count+1, updated_at=?,
                raw_json=?, normalized_json=?, classification_confidence=?
                WHERE case_id=?""",
                (record["transaction_id"], record["reference"],
                 record["client_number"], record["client"], record["case_date"],
                 record["payment_date"], record["modified_at"],
                 record["amount"], record["case_type"], record["title"],
                 record["motif"], record["category"], record["subcategory"],
                 record["partner"], record["merchant"], record["channel"],
                 new_status, record["processing_group"], record["agent"],
                 record["contact_number"], record["merchant_code_entered"],
                 record["merchant_code_correct"], record["partner_return"],
                 record["description"], record["group"], record["is_merchant"],
                 record["incident_uuid"], now, closed_at, now,
                 _json(record["raw"]), normalized_json, record["confidence"],
                 case_id),
            )
            event = "MODIFIED" if changed else "PRESENT"
            if old_status != new_status:
                event = "STATUS_CHANGED"
            conn.execute(
                """INSERT INTO incident_case_history
                (case_id, import_id, event_type, old_status, new_status,
                 created_at, metadata_json) VALUES (?,?,?,?,?,?,?)""",
                (case_id, import_id, event, old_status, new_status, now,
                 _json({"category": record["category"],
                        "subcategory": record["subcategory"]})),
            )
        else:
            new_status = record["status"] or "ACTIVE"
            conn.execute(
                """INSERT INTO incident_cases
                (case_id, transaction_id, reference, client_number, client,
                 case_date, payment_date, modified_at, amount, case_type, title,
                 motif, category, subcategory, partner, merchant, channel,
                 status, processing_group, agent, contact_number,
                 merchant_code_entered, merchant_code_correct, partner_return,
                 description, "group", is_merchant, incident_uuid,
                 first_seen_at, last_seen_at, closed_at,
                 import_count, created_at, updated_at, raw_json,
                 normalized_json, classification_confidence)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (case_id, record["transaction_id"], record["reference"],
                 record["client_number"], record["client"], record["case_date"],
                 record["payment_date"], record["modified_at"], record["amount"],
                 record["case_type"], record["title"], record["motif"],
                 record["category"], record["subcategory"], record["partner"],
                 record["merchant"], record["channel"], new_status,
                 record["processing_group"], record["agent"],
                 record["contact_number"], record["merchant_code_entered"],
                 record["merchant_code_correct"], record["partner_return"],
                 record["description"], record["group"], record["is_merchant"],
                 record["incident_uuid"], now, now,
                 now if new_status == "CLOSED" else None, 1, now, now,
                 _json(record["raw"]), normalized_json, record["confidence"]),
            )
            conn.execute(
                """INSERT INTO incident_case_history
                (case_id, import_id, event_type, old_status, new_status,
                 created_at, metadata_json) VALUES (?,?,?,?,?,?,?)""",
                (case_id, import_id, "NEW", None, new_status, now,
                 _json({"category": record["category"],
                        "subcategory": record["subcategory"]})),
            )
        conn.execute(
            """INSERT INTO incident_case_imports
            (import_id, case_id, category, subcategory, status, normalized_json)
            VALUES (?,?,?,?,?,?)""",
            (import_id, case_id, record["category"], record["subcategory"],
             new_status, normalized_json),
        )

    disappeared = previous_ids - current_ids if previous else set()
    if closure_allowed and disappeared:
        for case_id in disappeared:
            old = conn.execute(
                "SELECT status FROM incident_cases WHERE case_id=?", (case_id,)
            ).fetchone()
            if not old or old["status"] == "CLOSED":
                continue
            conn.execute(
                "UPDATE incident_cases SET status='CLOSED', closed_at=?, "
                "updated_at=? WHERE case_id=?", (now, now, case_id)
            )
            conn.execute(
                """INSERT INTO incident_case_history
                (case_id, import_id, event_type, old_status, new_status,
                 created_at, metadata_json) VALUES (?,?,?,?,?,?,?)""",
                (case_id, import_id, "CLOSED", old["status"], "CLOSED", now,
                 _json({"reason": "absent_from_complete_import"})),
            )
            closed_count += 1

    active_count = conn.execute(
        "SELECT COUNT(*) FROM incident_cases WHERE status!='CLOSED'"
    ).fetchone()[0]
    summary = {
        "rows_analyzed": prepared["row_count"],
        "unique_rows": prepared["unique_row_count"],
        "new_count": new_count,
        "closed_count": closed_count,
        "active_count": active_count,
        "duplicate_count": prepared["duplicate_count"],
        "reliable": reliable,
        "closure_allowed": closure_allowed,
        "warning": (
            "Import potentiellement incomplet : les cas absents ne sont pas "
            "clôturés automatiquement."
            if not reliable else ""
        ),
    }
    conn.execute(
        """UPDATE incident_imports SET status='COMPLETED', reliable=?,
        closure_allowed=?, new_count=?, closed_count=?, active_count=?,
        analysis_json=? WHERE id=?""",
        (int(reliable), int(closure_allowed), new_count, closed_count,
         active_count, _json(summary), import_id),
    )
    return {"import_id": import_id, **summary}


def _filter_sql(filters):
    clauses = ["1=1"]
    params = []
    for field in ("category", "partner", "merchant", "status", "channel", "motif"):
        value = (filters.get(field) or "").strip()
        if value:
            clauses.append(f"{field}=?")
            params.append(value)
    period = (filters.get("period") or "").strip()
    if period in ("today", "7", "30"):
        days = {"today": 0, "7": 7, "30": 30}[period]
        clauses.append("date(COALESCE(case_date, first_seen_at)) >= date('now', ?)")
        params.append(f"-{days} days")
    elif period == "month":
        clauses.append("strftime('%Y-%m', COALESCE(case_date, first_seen_at))="
                       "strftime('%Y-%m','now')")
    return " AND ".join(clauses), params


def _case_dict(row):
    item = dict(row)
    item["age_days"] = 0
    date_value = item.get("case_date") or (item.get("first_seen_at") or "")[:10]
    try:
        item["age_days"] = max(0, (datetime.now(timezone.utc).date() -
                                   datetime.strptime(date_value, "%Y-%m-%d").date()).days)
    except (ValueError, TypeError):
        pass
    return item


def dashboard_data(conn, filters=None):
    filters = filters or {}
    where, params = _filter_sql(filters)
    rows = [_case_dict(row) for row in conn.execute(
        f"SELECT * FROM incident_cases WHERE {where} "
        "ORDER BY CASE WHEN status='CLOSED' THEN 1 ELSE 0 END, "
        "first_seen_at DESC LIMIT 5000", params
    ).fetchall()]
    all_count = conn.execute("SELECT COUNT(*) FROM incident_cases").fetchone()[0]
    active_count = conn.execute(
        "SELECT COUNT(*) FROM incident_cases WHERE status!='CLOSED'"
    ).fetchone()[0]
    latest = conn.execute(
        "SELECT * FROM incident_imports WHERE status='COMPLETED' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    imports = [dict(row) for row in conn.execute(
        "SELECT * FROM incident_imports ORDER BY id DESC LIMIT 30"
    ).fetchall()]

    active_rows = [row for row in rows if row["status"] != "CLOSED"]
    closed_rows = [row for row in rows if row["status"] == "CLOSED"]
    counts = Counter(row["category"] for row in active_rows)
    group_counts = Counter(row["group"] or "AUTRES" for row in active_rows)
    group_closed_counts = Counter(row["group"] or "AUTRES" for row in closed_rows)
    motifs = Counter((row["motif"] or row["subcategory"] or "À CLASSIFIER")
                     for row in active_rows)
    partners = Counter(row["partner"] or "Non renseigné" for row in active_rows)
    merchants = Counter(row["merchant"] or "Non renseigné"
                        for row in active_rows if row["category"] == "MERCHANT")
    processing_groups = Counter(
        row["processing_group"] or "Non renseigné" for row in active_rows
    )
    agents = Counter(row["agent"] or "Non renseigné" for row in active_rows)
    channels = Counter(row["channel"] or "Non renseigné" for row in active_rows)
    amounts = [row["amount"] for row in active_rows if row["amount"] is not None]
    amount_buckets = Counter()
    for amount in amounts:
        if amount < 5000:
            amount_buckets["< 5 000"] += 1
        elif amount < 10000:
            amount_buckets["5 000 – 10 000"] += 1
        elif amount < 50000:
            amount_buckets["10 000 – 50 000"] += 1
        elif amount < 100000:
            amount_buckets["50 000 – 100 000"] += 1
        else:
            amount_buckets["> 100 000"] += 1
    age_buckets = Counter()
    for row in active_rows:
        age = row["age_days"]
        label = ("0–1 jour" if age <= 1 else "2–3 jours" if age <= 3 else
                 "4–7 jours" if age <= 7 else "8–15 jours" if age <= 15 else
                 "16–30 jours" if age <= 30 else "+30 jours")
        age_buckets[label] += 1

    weekday_names = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi",
                     "Samedi", "Dimanche"]
    weekday_counts = Counter()
    for row in active_rows:
        try:
            weekday_counts[weekday_names[datetime.strptime(
                row["case_date"], "%Y-%m-%d").weekday()]] += 1
        except (ValueError, TypeError):
            pass

    evolution = []
    for item in reversed(imports):
        evolution.append({
            "label": (item.get("uploaded_at") or "")[:10],
            "value": item.get("unique_row_count", 0),
            "new": item.get("new_count", 0),
            "closed": item.get("closed_count", 0),
        })
    recent_changes = sorted(
        [row for row in rows if row.get("modified_at")],
        key=lambda row: row.get("modified_at") or "",
        reverse=True,
    )[:10]
    all_closed = conn.execute(
        "SELECT * FROM incident_cases WHERE status='CLOSED'"
    ).fetchall()
    lifetimes = []
    for row in all_closed:
        try:
            start = datetime.strptime((row["case_date"] or "")[:10], "%Y-%m-%d")
            end = datetime.strptime((row["closed_at"] or "")[:10], "%Y-%m-%d")
            lifetimes.append(max(0, (end - start).days))
        except (TypeError, ValueError):
            continue
    top_motif = motifs.most_common(1)[0] if motifs else ("", 0)
    top_partner = partners.most_common(1)[0] if partners else ("", 0)
    old_count = sum(1 for row in active_rows if row["age_days"] > 7)
    total_active = len(active_rows)
    insights = []
    if total_active:
        insights.append(f"{total_active:,} cas actifs sont présents dans le périmètre filtré."
                        .replace(",", " "))
    if top_motif and total_active:
        insights.append(f"Le motif principal est « {top_motif[0]} » "
                        f"({round(top_motif[1] / total_active * 100)} % des cas actifs).")
    if top_partner and top_partner[0] != "Non renseigné":
        insights.append(f"Le partenaire à surveiller est {top_partner[0]} "
                        f"avec {top_partner[1]} cas actifs.")
    if old_count:
        insights.append(f"{old_count} cas sont ouverts depuis plus de 7 jours.")
    if weekday_counts.get("Lundi") and len(weekday_counts) >= 4:
        others = [value for key, value in weekday_counts.items() if key != "Lundi"]
        avg = sum(others) / len(others) if others else 0
        if avg:
            delta = round((weekday_counts["Lundi"] / avg - 1) * 100)
            if delta > 0:
                insights.append(f"Le lundi est {delta} % au-dessus de la moyenne des autres jours.")

    alerts = []
    if old_count:
        alerts.append({"level": "warning", "title": "Cas anciens",
                       "text": f"{old_count} cas dépassent 7 jours."})
    if latest and latest["duplicate_count"]:
        alerts.append({"level": "info", "title": "Doublons potentiels",
                       "text": f"{latest['duplicate_count']} doublon(s) détecté(s) au dernier import."})
    if latest and not latest["reliable"]:
        alerts.append({"level": "danger", "title": "Import à vérifier",
                       "text": "Les cas absents n'ont pas été clôturés automatiquement."})

    merchant_rows = [row for row in active_rows if row["category"] == "MERCHANT"]
    merchant_motifs = Counter((row["subcategory"] or "AUTRE")
                              for row in merchant_rows)
    return {
        "filters": filters,
        "latest_import": dict(latest) if latest else None,
        "imports": imports,
        "kpi": {
            "historical": all_count,
            "active": active_count if not any(filters.values()) else len(active_rows),
            "new": latest["new_count"] if latest else 0,
            "closed": latest["closed_count"] if latest else 0,
            "merchant": counts.get("MERCHANT", 0),
            "p2p": counts.get("P2P", 0),
            "resiliation": counts.get("RÉSILIATION", 0),
            "annulation": counts.get("ANNULATION", 0),
            "closed_total": conn.execute(
                "SELECT COUNT(*) FROM incident_cases WHERE status='CLOSED'"
            ).fetchone()[0],
            "upload_total": len(imports),
            "closure_rate": round(
                (conn.execute("SELECT COUNT(*) FROM incident_cases WHERE status='CLOSED'")
                 .fetchone()[0] / all_count * 100), 1
            ) if all_count else 0,
            "avg_lifetime_days": round(sum(lifetimes) / len(lifetimes), 1)
                                  if lifetimes else 0,
        },
        "groups": [
            {
                "label": key,
                "active": value,
                "closed": group_closed_counts.get(key, 0),
                "total": value + group_closed_counts.get(key, 0),
            }
            for key, value in sorted(
                group_counts.items(), key=lambda item: item[1], reverse=True
            )
        ],
        "categories": [{"label": key, "value": value}
                       for key, value in counts.most_common()],
        "motifs": [{"label": key, "value": value}
                   for key, value in motifs.most_common(10)],
        "partners": [{"label": key, "value": value}
                     for key, value in partners.most_common(10)],
        "merchants": [{"label": key, "value": value}
                      for key, value in merchants.most_common(10)],
        "processing_groups": [{"label": key, "value": value}
                              for key, value in processing_groups.most_common(10)],
        "agents": [{"label": key, "value": value}
                   for key, value in agents.most_common(10)],
        "channels": [{"label": key, "value": value}
                     for key, value in channels.most_common(10)],
        "recent_changes": recent_changes,
        "evolution": evolution,
        "age_buckets": [{"label": key, "value": age_buckets.get(key, 0)}
                        for key in ("0–1 jour", "2–3 jours", "4–7 jours",
                                    "8–15 jours", "16–30 jours", "+30 jours")],
        "amount_buckets": [{"label": key, "value": amount_buckets.get(key, 0)}
                           for key in ("< 5 000", "5 000 – 10 000",
                                       "10 000 – 50 000", "50 000 – 100 000",
                                       "> 100 000")],
        "weekdays": [{"label": key, "value": weekday_counts.get(key, 0)}
                     for key in weekday_names],
        "amounts": {
            "total": round(sum(amounts), 2) if amounts else 0,
            "average": round(sum(amounts) / len(amounts), 2) if amounts else 0,
            "max": max(amounts) if amounts else 0,
            "min": min(amounts) if amounts else 0,
        },
        "merchant_analysis": {
            "total": len(merchant_rows),
            "share": round(len(merchant_rows) / total_active * 100, 1)
                     if total_active else 0,
            "motifs": [{"label": key, "value": value}
                       for key, value in merchant_motifs.most_common(8)],
        },
        "insights": insights,
        "alerts": alerts,
        "cases": rows,
        "options": {
            "categories": CATEGORIES,
            "groups": ["MARCHAND", "GESTION", "RECLAMATION",
                       "ASSISTANCE", "PAIEMENT", "AUTRES"],
            "partners": sorted({row["partner"] for row in rows if row["partner"]}),
            "merchants": sorted({row["merchant"] for row in rows if row["merchant"]}),
            "statuses": sorted({row["status"] for row in rows if row["status"]}),
            "channels": sorted({row["channel"] for row in rows if row["channel"]}),
            "motifs": sorted({row["motif"] for row in rows if row["motif"]}),
        },
    }


def case_detail(conn, case_id):
    row = conn.execute("SELECT * FROM incident_cases WHERE case_id=?",
                       (case_id,)).fetchone()
    if not row:
        return None
    result = _case_dict(row)
    result["history"] = [dict(item) for item in conn.execute(
        "SELECT * FROM incident_case_history WHERE case_id=? "
        "ORDER BY id ASC", (case_id,)
    ).fetchall()]
    return result


def compare_imports(conn, import_a, import_b):
    rows_a = conn.execute(
        "SELECT case_id, normalized_json FROM incident_case_imports WHERE import_id=?",
        (import_a,)).fetchall()
    rows_b = conn.execute(
        "SELECT case_id, normalized_json FROM incident_case_imports WHERE import_id=?",
        (import_b,)).fetchall()
    a = {row["case_id"]: row["normalized_json"] for row in rows_a}
    b = {row["case_id"]: row["normalized_json"] for row in rows_b}
    shared = set(a) & set(b)
    modified = sum(1 for key in shared if a[key] != b[key])
    return {
        "import_a": import_a,
        "import_b": import_b,
        "new": sorted(set(b) - set(a))[:500],
        "closed": sorted(set(a) - set(b))[:500],
        "active": len(shared),
        "modified": modified,
    }


def export_rows(conn, filters=None):
    where, params = _filter_sql(filters or {})
    return conn.execute(
        f"""SELECT case_id AS 'Case ID', case_date AS 'Date',
        client AS 'Client', client_number AS 'Numéro client',
        category AS 'Catégorie', subcategory AS 'Sous-catégorie',
        title AS 'Titre du case', motif AS 'Motif',
        partner AS 'Partenaire', merchant AS 'Marchand',
        amount AS 'Montant', reference AS 'Référence',
        transaction_id AS 'ID transaction', status AS 'Statut',
        channel AS 'Canal', processing_group AS 'Groupe de traitement',
        agent AS 'Agent', client_number AS 'Numéro appelant',
        payment_date AS 'Date de paiement',
        modified_at AS 'Dernière modification',
        first_seen_at AS 'Première apparition',
        last_seen_at AS 'Dernière apparition', closed_at AS 'Date de clôture',
        partner_return AS 'Retour partenaire'
        FROM incident_cases WHERE {where} ORDER BY first_seen_at DESC""",
        params,
    ).fetchall()