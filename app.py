import os, io, json, re, sqlite3, secrets, csv
from datetime import datetime
from functools import wraps
from flask import (Flask, request, send_file, render_template, jsonify,
                   redirect, url_for, session, flash, abort)
from werkzeug.security import generate_password_hash, check_password_hash
from fill_form import fill_form
from merchant_dashboard import (case_detail, compare_imports, dashboard_data,
                                 export_rows, import_upload, prepare_upload)
from dom_case_dashboard import (
    dom_connection, get_dom_case_detail, get_dom_cases_page, get_dom_dashboard,
    get_dom_cases_for_export,
    import_dom_snapshot, make_dom_cases_xlsx, make_dom_kpi_png,
    make_dom_kpi_xlsx, parse_export_datetime, prepare_dom_workbook,
    preview_dom_import, save_dom_settings, undo_last_dom_import,
)

try:
    import cv2
    import numpy as np
    _CV2_OK = True
except Exception:
    _CV2_OK = False


# ── Chemin Tesseract (nix store) ─────────────────────────────────────────────
try:
    import pytesseract as _pt
    import shutil as _sh
    _tess = _sh.which('tesseract') or \
        '/nix/store/v14yhii5s8vdrlqg3kklzqa92pxdqi4c-tesseract-5.5.0/bin/tesseract'
    _pt.pytesseract.tesseract_cmd = _tess
except Exception:
    pass

# ── OCR : parse text extrait d'une CNI / passeport ───────────────────────────
def _strip_accents(s):
    """Normalise les accents pour la comparaison de labels (é→e, â→a, etc.)."""
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', s)
                   if unicodedata.category(c) != 'Mn')


def _fix_ocr_text(text):
    """
    Corrige les confusions OCR fréquentes dans les dates et normalise les séparateurs.
    Exemples : O→0, l/I→1 dans un contexte de date, espaces autour des séparateurs.
    """
    # Remplacer lettre O par 0 entre séparateurs de dates (/.-) et chiffres
    text = re.sub(r'(?<=\d)[Oo](?=\d)', '0', text)
    text = re.sub(r'(?<=[/\.\-])[Oo](?=\d)', '0', text)
    text = re.sub(r'(?<=\d)[Oo](?=[/\.\-])', '0', text)
    # Espacements parasites autour des séparateurs dans les dates
    text = re.sub(r'(\d)\s+([/\.\-])\s+(\d)', r'\1\2\3', text)
    # Espace parasite à l'intérieur d'une année : "2 022" → "2022"
    text = re.sub(r'([/\.\-])(\d)\s+(\d{3})\b', r'\1\2\3', text)
    # Espace parasite dans le siècle : "20 22" → "2022"
    text = re.sub(r'([/\.\-])(\d{2})\s+(\d{2})\b', r'\1\2\3', text)
    return text


def _clean_place(raw):
    """
    Extrait le premier toponyme propre depuis une ligne OCR bruitée.
    Ex. : "k - MBOUR ; ,ÎÎ.' MEDINE"  →  "MBOUR"
    Ex. : "MEDINE"                      →  "MEDINE"
    Retourne None si rien de plausible n'est trouvé.
    """
    if not raw:
        return None
    # Chercher les suites de lettres majuscules (avec tirets/espaces entre eux)
    # qui ont au moins 2 caractères latins/français
    candidates = re.findall(
        r'[A-ZÀÂÄÉÈÊËÎÏÔÙÛÜÇ]{2,}(?:[\-\' ][A-ZÀÂÄÉÈÊËÎÏÔÙÛÜÇ]{2,})*',
        raw.upper())
    # Filtrer les fragments parasites (< 2 vraies lettres latines A-Z)
    clean = [c for c in candidates if len(re.sub(r'[^A-Z]', '', c)) >= 2]
    return clean[0].strip() if clean else None


def _clean_name(raw):
    """
    Extrait un nom propre depuis une ligne OCR bruitée.
    - Retire les caractères parasites en début/fin
    - Supprime les mots d'UNE seule lettre majuscule : "S" (Sexe), "F" (Féminin),
      "M" (Masculin), "k" (artefact puce) qui s'insèrent souvent dans les noms.
    - Filtre les mots-clés CNI qui peuvent fuir dans les champs noms.
    """
    if not raw:
        return None
    # Retirer les caractères parasites au début (tirets, chiffres, ponctuation)
    cleaned = re.sub(r'^[^A-ZÀ-Üa-zà-ü]+', '', raw, flags=re.IGNORECASE)
    # Couper à la première ponctuation forte
    cleaned = re.sub(r'[;,\|_\\/\[\]{}!@#$%^&*<>©®°]+.*$', '', cleaned)
    # Supprimer les mots d'une seule lettre (maj OU min) — artefacts OCR fréquents
    # "S" de Sexe, "F" de Féminin, "k" de la puce de la carte, etc.
    cleaned = re.sub(r'(?<!\w)\b[A-Za-z]\b(?!\w)', '', cleaned)
    # Retirer un éventuel préfixe parasite restant ("- ", "— " etc.)
    cleaned = re.sub(r'^[\s\-—]+', '', cleaned)
    # Supprimer les mots-clés CNI qui débordent dans les champs noms
    _NOISE = r'\b(?:SEXE|TAILLE|SIGN(?:ATURE)?|REPUBLIQUE|SENEGAL|NATIONALE|CARTE|CNI|NIN|BIOMETRIQUE)\b'
    cleaned = re.sub(_NOISE, '', cleaned, flags=re.IGNORECASE)
    # Retirer les tirets/espaces traînants en fin de chaîne
    cleaned = re.sub(r'[\s\-—]+$', '', cleaned)
    # Normaliser les espaces multiples
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned if len(cleaned) >= 2 else None


def parse_id_text(text):
    result = {}

    # Correction des confusions OCR avant tout traitement
    text = _fix_ocr_text(text)
    lines = text.split('\n')

    # ── Helpers ──────────────────────────────────────────────────────────────
    # Accepte espaces optionnels autour des séparateurs (résidu OCR)
    DATE_NUM = re.compile(r'\b(\d{1,2})\s*[/.\-]\s*(\d{2})\s*[/.\-]\s*(\d{4})\b')
    MOIS = {'jan': 1, 'fev': 2, 'fév': 2, 'mar': 3, 'avr': 4, 'mai': 5,
            'juin': 6, 'juil': 7, 'aou': 8, 'aoû': 8,
            'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12, 'déc': 12}
    DATE_TXT = re.compile(r'\b(\d{1,2})\s+([a-zéûîà]{3,10})\s+(\d{4})\b', re.IGNORECASE)

    def extract_date(chunk):
        """Retourne la première date valide trouvée dans chunk (DD/MM/YYYY)."""
        for m in DATE_NUM.finditer(chunk):
            d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
            if 1 <= d <= 31 and 1 <= mo <= 12 and 1900 <= int(y) <= 2100:
                return f"{d:02d}/{mo:02d}/{y}"
        m = DATE_TXT.search(chunk)
        if m:
            d, mo_s, y = int(m.group(1)), _strip_accents(m.group(2).lower()), m.group(3)
            mo = next((v for k, v in MOIS.items() if mo_s.startswith(k)), 0)
            if mo and 1 <= d <= 31 and 1900 <= int(y) <= 2100:
                return f"{d:02d}/{mo:02d}/{y}"
        return None

    def norm_line(line):
        """Ligne en minuscules sans accents pour comparaison souple de labels."""
        return _strip_accents(line.lower())

    def label_search(patterns, window=5, which='first'):
        """
        Cherche un label (sans accents pour tolérer les erreurs OCR) puis extrait
        la date dans la même ligne OU les lignes suivantes.
        which='last' : prend la DERNIÈRE date de la ligne de valeurs
        (utile quand délivrance et expiration partagent la même ligne).
        """
        norm_pats = [_strip_accents(p.lower()) for p in patterns]
        for i, line in enumerate(lines):
            ll = norm_line(line)
            if not any(p in ll for p in norm_pats):
                continue
            for j in range(i, min(i + 1 + window, len(lines))):
                nxt = lines[j]
                matches = list(DATE_NUM.finditer(nxt))
                valid = [(m, int(m.group(1)), int(m.group(2)), m.group(3))
                         for m in matches
                         if 1 <= int(m.group(2)) <= 12
                         and 1 <= int(m.group(1)) <= 31
                         and 1900 <= int(m.group(3)) <= 2100]
                if valid:
                    m_d_mo_y = valid[-1] if which == 'last' else valid[0]
                    _, d, mo, y = m_d_mo_y
                    return f"{d:02d}/{mo:02d}/{y}"
                d = extract_date(nxt)
                if d:
                    return d
        return None

    def next_line_value(patterns, min_len=2, max_len=80, skip_date=True, start=0):
        """
        Trouve un label sans valeur inline et retourne (valeur_brute, index_ligne).
        start : commencer la recherche à partir de cette ligne (évite les doublons).
        """
        norm_pats = [_strip_accents(p.lower()) for p in patterns]
        for i in range(start, len(lines)):
            line = lines[i]
            ll = norm_line(line)
            if not any(re.search(r'\b' + re.escape(p) + r'\b', ll) for p in norm_pats):
                continue
            # Ignorer les lignes avec valeur inline (label: valeur)
            if re.search(r':\s*\S', line):
                continue
            for j in range(i + 1, min(i + 4, len(lines))):
                val = lines[j].strip()
                if not val:
                    continue
                if skip_date and DATE_NUM.search(val) and not re.search(r'[A-Za-z]', val):
                    continue
                if min_len <= len(val) <= max_len:
                    return val, j
        return None, -1

    # ── Dates — priorité labels, fallback chronologique ───────────────────────
    result['date_naissance'] = label_search(
        ['date de naissance', 'naissance', 'date of birth', 'born',
         'ne le', 'nee le', 'né le'],
        which='first')

    result['date_delivrance'] = label_search(
        ['date de delivrance', 'date de délivrance', 'delivrance', 'délivrance',
         'delivr', 'délivr', 'date d issue', "date d'issue", 'issued',
         'etabli', 'établi', 'date etabl'],
        which='first')

    # which='last' : quand les deux dates partagent la même ligne, l'expiration est à droite
    result['date_expiration'] = label_search(
        ['date d expiration', "date d'expiration", 'expiration', 'expir',
         'valable', 'expire', 'valid until', 'valid thru'],
        which='last')

    # Fallback chronologique (si labels non détectés)
    missing = not all([result.get('date_naissance'),
                       result.get('date_delivrance'),
                       result.get('date_expiration')])
    if missing:
        all_dates = []
        for m in DATE_NUM.finditer(text):
            d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
            if 1 <= d <= 31 and 1 <= mo <= 12 and 1900 <= int(y) <= 2100:
                all_dates.append((int(y) * 10000 + mo * 100 + d,
                                  f"{d:02d}/{mo:02d}/{y}"))
        all_dates = sorted(set(all_dates))
        if not result.get('date_naissance') and all_dates:
            result['date_naissance']  = all_dates[0][1]
        if not result.get('date_delivrance') and len(all_dates) >= 2:
            result['date_delivrance'] = all_dates[1][1]
        if not result.get('date_expiration') and len(all_dates) >= 3:
            result['date_expiration'] = all_dates[2][1]

    result = {k: v for k, v in result.items() if v}

    # ── NIN Sénégal — verso CNI (chiffres avec espaces) ──────────────────────
    nin = re.search(r'\bNIN\s*[:\-]?\s*([\d][\d ]{4,25}[\d])', text, re.IGNORECASE)
    if nin:
        cleaned = nin.group(1).replace(' ', '')
        if len(cleaned) >= 8:
            result['numero_piece'] = cleaned

    # ── Nom / Prénoms ─────────────────────────────────────────────────────────
    # Priorité 1 : MRZ (Machine Readable Zone) — données standardisées, très fiables.
    # La MRZ est normalisée ISO 7501 ; elle ne contient pas les artefacts visuels
    # (Sexe, Taille, hologramme…) qui polluent la lecture du texte visuel.
    mrz_nom = mrz_prenom = None

    # MRZ TD1 (CNI CEDEAO) — ligne 3 : NOM<<PRENOM1<PRENOM2<<<<<<
    mrz_td1 = re.search(
        r'^([A-Z]{2,}(?:<[A-Z]+)*)<<([A-Z]+(?:<[A-Z]+)*)<*\s*$',
        text, re.MULTILINE)
    if mrz_td1:
        n = mrz_td1.group(1).replace('<', ' ').strip()
        p = mrz_td1.group(2).replace('<', ' ').strip()
        if len(n) >= 2 and len(p) >= 2:
            mrz_nom, mrz_prenom = n, p

    # MRZ passeport — "P<SEN NOM<<PRENOM<<<"
    if not mrz_nom:
        mrz_p = re.search(r'P[<A-Z][A-Z]{3}([A-Z<]{5,39})', text)
        if mrz_p:
            parts = mrz_p.group(1).replace('<<', '|').split('|')
            if len(parts) >= 2:
                n = parts[0].replace('<', ' ').strip()
                p = parts[1].replace('<', ' ').strip()
                if len(n) >= 2 and len(p) >= 2:
                    mrz_nom, mrz_prenom = n, p

    if mrz_nom and mrz_prenom:
        result['prenom_nom'] = mrz_prenom + ' ' + mrz_nom
    else:
        # Priorité 2 : inline "NOM: LO" ou "PRENOMS: SALIMATA" (séparateur requis)
        nom_inline = re.search(
            r'\bNOM\b\s*[:/]\s*([A-ZÀ-Üa-zà-ü][A-ZÀ-Üa-zà-ü\-]{1,30})',
            text, re.IGNORECASE)
        prenom_inline = re.search(
            r'\bPR[EÉ]NOMS?\b\s*[:/]\s*([A-ZÀ-Üa-zà-ü][A-ZÀ-Üa-zà-ü\s\-]{1,35})',
            text, re.IGNORECASE)

        nom_val    = _clean_name(nom_inline.group(1).splitlines()[0])    if nom_inline    else None
        prenom_val = _clean_name(prenom_inline.group(1).splitlines()[0]) if prenom_inline else None

        # Priorité 3 : next-line CEDEAO — label seul sur une ligne, valeur sur la suivante
        if not nom_val:
            raw, _ = next_line_value(['nom', 'surname', 'last name', 'family name'])
            nom_val = _clean_name(raw)
        if not prenom_val:
            raw, _ = next_line_value(['prenoms', 'prénoms', 'prénom', 'prenom',
                                       'given name', 'first name'])
            prenom_val = _clean_name(raw)

        if nom_val and prenom_val:
            result['prenom_nom'] = prenom_val.strip() + ' ' + nom_val.strip()
        elif nom_val:
            result['prenom_nom'] = nom_val.strip()
        elif prenom_val:
            result['prenom_nom'] = prenom_val.strip()

    # ── Lieu de naissance ─────────────────────────────────────────────────────
    # Next-line (CEDEAO) en premier, puis regex inline "NÉ À VILLE"
    lieu_raw, lieu_line = next_line_value(
        ['lieu de naissance', 'lieu naissance', 'place of birth', 'birthplace'])
    lieu = _clean_place(lieu_raw)
    if lieu:
        result['lieu_naissance'] = lieu
    else:
        lieu_m = re.search(
            r'N[EÉ][E]?\s+(?:LE\s+[^\n]*?)?[AÀ]\s+([A-ZÀÂÄÉÈÊËÎÏÔÙÛÜÇ][^\n,;\.]{2,35})',
            text, re.IGNORECASE)
        if lieu_m:
            result['lieu_naissance'] = (_clean_place(lieu_m.group(1)) or
                                        lieu_m.group(1).strip().splitlines()[0].strip())

    # ── Adresse ───────────────────────────────────────────────────────────────
    # 1. Inline avec ':' (ancien format)
    adr_inline = re.search(r'\bADRESSE\b\s*[:/]\s*([^\n]{3,60})', text, re.IGNORECASE)
    if adr_inline:
        result['adresse'] = _clean_name(adr_inline.group(1)) or adr_inline.group(1).strip()
    else:
        # 2. Next-line (CEDEAO) — chercher APRÈS la ligne de lieu_naissance
        start_adr = lieu_line + 1 if lieu_line >= 0 else 0
        adr_raw, _ = next_line_value(
            ['adresse du domicile', 'adresse du', 'adresse', 'address'],
            start=start_adr)
        adr = _clean_place(adr_raw)
        if adr:
            result['adresse'] = adr

    # ── Profession ────────────────────────────────────────────────────────────
    prof_inline = re.search(r'\bPROFESSION\b\s*[:/]\s*([^\n]{3,40})', text, re.IGNORECASE)
    if prof_inline:
        result['profession'] = prof_inline.group(1).strip()
    else:
        prof_raw, _ = next_line_value(['profession'])
        if prof_raw:
            result['profession'] = _clean_name(prof_raw) or prof_raw.strip()

    return result


# ── Rapport transaction : filtrage et masquage ───────────────────────────────
def filter_rapport(df, client_number):
    import pandas as pd

    client_norm = re.sub(r'\D', '', str(client_number))
    client_norm = client_norm[-9:] if len(client_norm) >= 9 else client_norm
    if not client_norm:
        return df.copy()

    def norm_series(s):
        return s.fillna('').astype(str).str.replace(r'\D', '', regex=True).str[-9:]

    def find_col(*keywords):
        for kw in keywords:
            for c in df.columns:
                if kw.lower() in c.lower():
                    return c
        return None

    sender_col   = find_col('sender_msisdn')
    receiver_col = find_col('receiver_msisdn')

    if not sender_col and not receiver_col:
        return df.copy()

    df = df.copy()
    s_norm = norm_series(df[sender_col])   if sender_col   else pd.Series('', index=df.index)
    r_norm = norm_series(df[receiver_col]) if receiver_col else pd.Series('', index=df.index)

    is_sender   = s_norm == client_norm
    is_receiver = r_norm == client_norm

    # Ne garder que les lignes qui concernent ce client
    df = df[is_sender | is_receiver].copy()
    if df.empty:
        return df

    # Recalculer les masques sur le df filtré
    s_f = norm_series(df[sender_col])   if sender_col   else __import__('pandas').Series('', index=df.index)
    r_f = norm_series(df[receiver_col]) if receiver_col else __import__('pandas').Series('', index=df.index)
    is_s = s_f == client_norm
    is_r = r_f == client_norm

    # Colonnes à masquer côté destinataire (quand client = expéditeur)
    rcv_mask = [c for c in df.columns if any(k in c.lower() for k in
                ['receiver_pre_bal', 'receiver_post_bal',
                 'receiver_wallet_number', 'receiver_user_name'])]
    # Colonnes à masquer côté expéditeur (quand client = bénéficiaire)
    snd_mask = [c for c in df.columns if any(k in c.lower() for k in
                ['sender_pre_bal', 'sender_post_bal',
                 'sender_wallet_number', 'sender_user_name'])]

    # Convertir les colonnes à masquer en object pour accepter 'xx'
    for c in rcv_mask + snd_mask:
        df[c] = df[c].astype(object)

    for c in rcv_mask:
        df.loc[is_s, c] = 'xx'
    for c in snd_mask:
        df.loc[is_r, c] = 'xx'

    return df

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH  = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "data.db"))

app = Flask(__name__)
def _session_secret():
    """Clé de session stable : variable SESSION_SECRET, sinon un fichier partagé par
    tous les workers gunicorn (évite les déconnexions aléatoires)."""
    env = os.environ.get("SESSION_SECRET")
    if env:
        return env
    path = os.path.join(os.path.dirname(DB_PATH), ".session_secret")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    with open(path) as f:
        return f.read().strip()

app.secret_key = _session_secret()
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50 MB

ADMIN_USERNAME = "admin"
ADMIN_DEFAULT_PASSWORD = "admin123"

# ── DB ────────────────────────────────────────────────────────────────────────
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT,
            role TEXT NOT NULL DEFAULT 'agent',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS login_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            ip TEXT,
            user_agent TEXT,
            event TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS active_sessions (
            session_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            ip TEXT,
            last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS incident_imports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            uploaded_by TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            unique_row_count INTEGER NOT NULL DEFAULT 0,
            column_count INTEGER NOT NULL DEFAULT 0,
            period_start TEXT,
            period_end TEXT,
            status TEXT NOT NULL DEFAULT 'PROCESSING',
            reliable INTEGER NOT NULL DEFAULT 0,
            closure_allowed INTEGER NOT NULL DEFAULT 0,
            new_count INTEGER NOT NULL DEFAULT 0,
            closed_count INTEGER NOT NULL DEFAULT 0,
            active_count INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0,
            analysis_json TEXT
        );
        CREATE TABLE IF NOT EXISTS incident_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT UNIQUE NOT NULL,
            transaction_id TEXT,
            reference TEXT,
            client_number TEXT,
            client TEXT,
            case_date TEXT,
            amount REAL,
            case_type TEXT,
            motif TEXT,
            category TEXT,
            subcategory TEXT,
            partner TEXT,
            merchant TEXT,
            channel TEXT,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            partner_return TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            closed_at TEXT,
            import_count INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            raw_json TEXT,
            normalized_json TEXT,
            "group" TEXT,
            is_merchant INTEGER NOT NULL DEFAULT 0,
            incident_uuid TEXT,
            classification_confidence REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS incident_case_imports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_id INTEGER NOT NULL,
            case_id TEXT NOT NULL,
            category TEXT,
            subcategory TEXT,
            status TEXT,
            normalized_json TEXT,
            UNIQUE(import_id, case_id)
        );
        CREATE TABLE IF NOT EXISTS incident_case_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT NOT NULL,
            import_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            old_status TEXT,
            new_status TEXT,
            created_at TEXT NOT NULL,
            metadata_json TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_incident_cases_status
            ON incident_cases(status);
        CREATE INDEX IF NOT EXISTS idx_incident_cases_category
            ON incident_cases(category);
        CREATE INDEX IF NOT EXISTS idx_incident_case_history_case
            ON incident_case_history(case_id);
        """)
        # Keep existing installations compatible when the CRM-specific
        # fields are added after the first dashboard release.
        existing_columns = {
            row["name"] for row in c.execute(
                "PRAGMA table_info(incident_cases)"
            ).fetchall()
        }
        crm_columns = {
            "payment_date": "TEXT",
            "modified_at": "TEXT",
            "title": "TEXT",
            "processing_group": "TEXT",
            "agent": "TEXT",
            "contact_number": "TEXT",
            "merchant_code_entered": "TEXT",
            "merchant_code_correct": "TEXT",
            "description": "TEXT",
            "group": "TEXT",
            "is_merchant": "INTEGER NOT NULL DEFAULT 0",
            "incident_uuid": "TEXT",
        }
        for column, column_type in crm_columns.items():
            if column not in existing_columns:
                safe_column = f'"{column}"' if column == "group" else column
                c.execute(
                    f"ALTER TABLE incident_cases ADD COLUMN {safe_column} {column_type}"
                )
        row = c.execute("SELECT id FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()
        if not row:
            c.execute("""INSERT INTO users(username,password_hash,full_name,role,status,created_at)
                         VALUES(?,?,?,?,?,?)""",
                      (ADMIN_USERNAME, generate_password_hash(ADMIN_DEFAULT_PASSWORD),
                       "IBRAHIMA DIENG", "admin", "approved", datetime.utcnow().isoformat()))
        else:
            c.execute("UPDATE users SET full_name=? WHERE username=?",
                      ("IBRAHIMA DIENG", ADMIN_USERNAME))
        c.commit()

init_db()

# ── Helpers session / auth ───────────────────────────────────────────────────
def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def login_required(f):
    @wraps(f)
    def w(*a, **kw):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        touch_session()
        return f(*a, **kw)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **kw):
        u = current_user()
        if not u:
            return redirect(url_for("login"))
        if u["role"] != "admin":
            return render_template("forbidden.html", user=u), 403
        touch_session()
        return f(*a, **kw)
    return w

def touch_session():
    sid = session.get("sid")
    u = current_user()
    if not sid or not u:
        return
    with db() as c:
        c.execute("""INSERT INTO active_sessions(session_id,user_id,username,ip,last_seen)
                     VALUES(?,?,?,?,?)
                     ON CONFLICT(session_id) DO UPDATE SET last_seen=excluded.last_seen""",
                  (sid, u["id"], u["username"], request.remote_addr, datetime.utcnow().isoformat()))
        c.commit()

def log_event(user_id, username, event):
    with db() as c:
        c.execute("""INSERT INTO login_history(user_id,username,ip,user_agent,event,created_at)
                     VALUES(?,?,?,?,?,?)""",
                  (user_id, username, request.remote_addr,
                   request.headers.get("User-Agent","")[:255], event,
                   datetime.utcnow().isoformat()))
        c.commit()

# ── Routes auth ──────────────────────────────────────────────────────────────
@app.route("/login", methods=["GET","POST"])
def login():
    if current_user():
        return redirect(url_for("home"))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        with db() as c:
            row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not row or not check_password_hash(row["password_hash"], password):
            log_event(None, username, "login_failed")
            flash("Identifiants invalides.", "error")
            return render_template("login.html")
        if row["status"] == "pending":
            flash("Votre compte est en attente d'approbation par l'administrateur.", "error")
            return render_template("login.html")
        if row["status"] == "rejected":
            flash("Votre compte a été rejeté.", "error")
            return render_template("login.html")
        session.clear()
        session["user_id"] = row["id"]
        session["sid"] = secrets.token_hex(16)
        log_event(row["id"], row["username"], "login_success")
        touch_session()
        return redirect(url_for("home"))
    return render_template("login.html")

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        full_name = (request.form.get("full_name") or "").strip()
        password = request.form.get("password") or ""
        if not username or not password or len(password) < 4:
            flash("Champs requis: nom d'utilisateur, mot de passe (4+ car.).", "error")
            return render_template("register.html")
        try:
            with db() as c:
                c.execute("""INSERT INTO users(username,password_hash,full_name,role,status,created_at)
                             VALUES(?,?,?,?,?,?)""",
                          (username, generate_password_hash(password), full_name,
                           "agent", "pending", datetime.utcnow().isoformat()))
                c.commit()
        except sqlite3.IntegrityError:
            flash("Ce nom d'utilisateur existe déjà.", "error")
            return render_template("register.html")
        log_event(None, username, "register_request")
        flash("Compte créé. En attente de validation par l'administrateur.", "success")
        return redirect(url_for("login"))
    return render_template("register.html")

# Changement de mot de passe (utilisateur connecté)
@app.route("/account/password", methods=["GET","POST"])
@login_required
def change_password():
    u = current_user()
    if request.method == "POST":
        current = request.form.get("current_password") or ""
        new = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not check_password_hash(u["password_hash"], current):
            flash("Mot de passe actuel incorrect.", "error")
            return render_template("change_password.html", user=u)
        if len(new) < 4:
            flash("Le nouveau mot de passe doit contenir au moins 4 caractères.", "error")
            return render_template("change_password.html", user=u)
        if new != confirm:
            flash("La confirmation ne correspond pas.", "error")
            return render_template("change_password.html", user=u)
        with db() as c:
            c.execute("UPDATE users SET password_hash=? WHERE id=?",
                      (generate_password_hash(new), u["id"]))
            c.commit()
        log_event(u["id"], u["username"], "password_changed")
        flash("Mot de passe mis à jour avec succès.", "success")
        return redirect(url_for("home"))
    return render_template("change_password.html", user=u)

@app.route("/admin/create")
@admin_required
def admin_create():
    return redirect(url_for("register"))

# Promotion / rétrogradation admin
@app.route("/admin/role/<int:uid>", methods=["POST"])
@admin_required
def admin_set_role(uid):
    new_role = request.form.get("role") or "agent"
    if new_role not in ("agent","admin"):
        new_role = "agent"
    with db() as c:
        target = c.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
        if target and target["username"] == ADMIN_USERNAME:
            flash("Impossible de modifier le rôle de l'administrateur principal.", "error")
            return redirect(url_for("admin_dashboard"))
        c.execute("UPDATE users SET role=? WHERE id=?", (new_role, uid))
        c.commit()
    flash(f"Rôle mis à jour : {new_role}.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/logout")
def logout():
    u = current_user()
    if u:
        log_event(u["id"], u["username"], "logout")
        sid = session.get("sid")
        if sid:
            with db() as c:
                c.execute("DELETE FROM active_sessions WHERE session_id=?", (sid,))
                c.commit()
    session.clear()
    return redirect(url_for("login"))

# ── Pages principales ────────────────────────────────────────────────────────
@app.route("/home")
@login_required
def home():
    return render_template("home.html", user=current_user())

@app.errorhandler(RuntimeError)
def _db_not_configured(e):
    if "PostgreSQL" in str(e):
        return render_template("coming_soon.html", user=current_user(), service={
            "title": "Suivi Cas DOM",
            "description": "Ce service n'est pas encore configuré : la base PostgreSQL "
                           "(variable DATABASE_URL) est manquante sur le serveur.",
            "icon": "⚠️"}), 503
    raise e

@app.route("/suivi-cas-dom")
@login_required
def suivi_cas_dom():
    with dom_connection() as c:
        data = get_dom_dashboard(c.cursor())
    return render_template("dom_cases.html", user=current_user(),
                           dashboard=data)

@app.route("/suivi-cas-dom/preview", methods=["POST"])
@login_required
def suivi_cas_dom_preview():
    uploaded = request.files.get("dom_file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "Sélectionnez le fichier Excel DOM_BO."}), 400
    try:
        prepared = prepare_dom_workbook(
            uploaded.read(), uploaded.filename, request.form.get("exported_at")
        )
        with dom_connection() as c:
            result = preview_dom_import(c.cursor(), prepared)
        return jsonify(result)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        app.logger.exception("DOM import preview failed")
        return jsonify({"error": f"Impossible de préparer l'import : {exc}"}), 500

@app.route("/suivi-cas-dom/import", methods=["POST"])
@login_required
def suivi_cas_dom_import():
    uploaded = request.files.get("dom_file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "Sélectionnez le fichier Excel DOM_BO."}), 400
    try:
        prepared = prepare_dom_workbook(
            uploaded.read(), uploaded.filename, request.form.get("exported_at")
        )
        user = current_user()
        with dom_connection() as c:
            imported = import_dom_snapshot(c.cursor(), prepared, user["username"])
            result = {
                "id": imported["id"],
                "exported_at": imported["exported_at"].isoformat(timespec="seconds"),
                "row_count": imported["row_count"],
                "new_count": imported["new_count"],
                "closed_count": imported["closed_count"],
                "reopened_count": imported["reopened_count"],
                "active_count": imported["active_count"],
            }
        log_event(user["id"], user["username"],
                  f"suivi_cas_dom_import:{result['id']}")
        return jsonify(result)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        app.logger.exception("DOM import failed")
        return jsonify({"error": f"Échec de l'import : {exc}"}), 500

@app.route("/suivi-cas-dom/undo", methods=["POST"])
@login_required
def suivi_cas_dom_undo():
    if request.form.get("confirm") != "1":
        return jsonify({"error": "Confirmez l'annulation du dernier import."}), 400
    try:
        user = current_user()
        with dom_connection() as c:
            removed = undo_last_dom_import(c.cursor())
        if not removed:
            return jsonify({"error": "Aucun import à annuler."}), 404
        log_event(user["id"], user["username"],
                  f"suivi_cas_dom_undo:{removed['id']}")
        return jsonify({"filename": removed["filename"]})
    except Exception as exc:
        app.logger.exception("DOM import undo failed")
        return jsonify({"error": f"Impossible d'annuler l'import : {exc}"}), 500

@app.route("/suivi-cas-dom/settings", methods=["POST"])
@login_required
def suivi_cas_dom_settings():
    payload = request.get_json(silent=True) or {}
    try:
        hours = payload.get("cycle_target_hours", 24)
        offers = payload.get("merchant_offer_types", [])
        if not isinstance(offers, list) or any(not isinstance(item, str) for item in offers):
            raise ValueError("La liste des offres marchandes est invalide.")
        user = current_user()
        with dom_connection() as c:
            save_dom_settings(c.cursor(), hours, offers)
        log_event(user["id"], user["username"], "suivi_cas_dom_settings")
        return jsonify({"ok": True})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        app.logger.exception("DOM settings save failed")
        return jsonify({"error": f"Impossible d'enregistrer les réglages : {exc}"}), 500

@app.route("/suivi-cas-dom/cases")
@login_required
def suivi_cas_dom_cases():
    try:
        with dom_connection() as c:
            result = get_dom_cases_page(c.cursor(), request.args.to_dict())
        return jsonify(result)
    except Exception as exc:
        app.logger.exception("DOM cases query failed")
        return jsonify({"error": f"Impossible de charger les cas : {exc}"}), 500

@app.route("/suivi-cas-dom/cases/<path:case_id>")
@login_required
def suivi_cas_dom_case_detail(case_id):
    try:
        with dom_connection() as c:
            result = get_dom_case_detail(c.cursor(), case_id)
        if not result:
            return jsonify({"error": "Ce cas est introuvable."}), 404
        return jsonify(result)
    except Exception as exc:
        app.logger.exception("DOM case detail query failed")
        return jsonify({"error": f"Impossible de charger la fiche : {exc}"}), 500

@app.route("/suivi-cas-dom/export.xlsx")
@login_required
def suivi_cas_dom_export():
    filters = request.args.to_dict()
    filters.pop("page", None)
    with dom_connection() as c:
        records = get_dom_cases_for_export(c.cursor(), filters)
    output = make_dom_cases_xlsx(records)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="suivi_cas_dom.xlsx",
    )

@app.route("/suivi-cas-dom/kpi.xlsx")
@login_required
def suivi_cas_dom_kpi_xlsx():
    with dom_connection() as c:
        data = get_dom_dashboard(c.cursor())
    return send_file(
        make_dom_kpi_xlsx(data["metrics"]),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="kpi_case_dom_bo.xlsx",
    )

@app.route("/suivi-cas-dom/kpi.png")
@login_required
def suivi_cas_dom_kpi_png():
    with dom_connection() as c:
        data = get_dom_dashboard(c.cursor())
    return send_file(
        make_dom_kpi_png(data["metrics"]),
        mimetype="image/png",
        as_attachment=True,
        download_name="kpi_case_dom_bo.png",
    )

@app.route("/coming-soon")
@login_required
def coming_soon():
    services = {
        "rapport": {
            "title": "Retraitement rapport transaction",
            "description": "Filtrer et anonymiser vos rapports de transactions.",
            "icon": "📊",
        },
        "merchant": {
            "title": "Merchant Incident Dashboard",
            "description": "Piloter les réclamations, incidents et cas opérationnels.",
            "icon": "📈",
        },
    }
    service = services.get(request.args.get("service"), services["rapport"])
    return render_template("coming_soon.html", user=current_user(),
                           service=service)

@app.route("/")
@login_required
def index():
    return render_template("index.html", user=current_user())

@app.route("/rapport-transaction", methods=["GET","POST"])
@login_required
def rapport_transaction():
    user = current_user()
    if request.method == "GET":
        return redirect(url_for("coming_soon", service="rapport"))
    if request.method == "POST":
        return jsonify({
            "error": "Ce service est en cours de développement et sera bientôt disponible."
        }), 503

    client_number = (request.form.get("client_number") or "").strip()
    if not client_number:
        return jsonify({"error": "Numéro client requis"}), 400

    f = request.files.get("rapport_file")
    if not f or not f.filename:
        return jsonify({"error": "Fichier requis"}), 400

    ext = f.filename.rsplit('.', 1)[-1].lower()
    if ext not in ('csv', 'xlsx', 'xls'):
        return jsonify({"error": "Format non supporté (.csv, .xlsx, .xls)"}), 400

    try:
        import pandas as pd
        file_bytes = f.read()
        if ext == 'csv':
            try:
                df = pd.read_csv(io.BytesIO(file_bytes))
            except Exception:
                df = pd.read_csv(io.BytesIO(file_bytes), sep=';')
        else:
            df = pd.read_excel(io.BytesIO(file_bytes), engine='openpyxl')
    except Exception as e:
        return jsonify({"error": f"Impossible de lire le fichier : {e}"}), 400

    result_df = filter_rapport(df, client_number)
    log_event(user["id"], user["username"], f"rapport_transaction:{client_number}")

    out = io.BytesIO()
    if ext == 'csv':
        result_df.to_csv(out, index=False)
        mime     = 'text/csv'
        out_name = f"rapport_{client_number}.csv"
    else:
        result_df.to_excel(out, index=False, engine='openpyxl')
        mime     = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        out_name = f"rapport_{client_number}.xlsx"

    out.seek(0)
    resp = send_file(out, mimetype=mime, as_attachment=True, download_name=out_name)
    resp.headers['X-Row-Count'] = str(len(result_df))
    return resp


# ── Merchant Incident Dashboard ──────────────────────────────────────────────
@app.route("/merchant-incidents")
@login_required
def merchant_incidents():
    return redirect(url_for("coming_soon", service="merchant"))


@app.route("/merchant-incidents/preview", methods=["POST"])
@login_required
def merchant_incidents_preview():
    uploaded = request.files.get("incident_file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "Sélectionnez un fichier Excel ou CSV."}), 400
    try:
        prepared = prepare_upload(uploaded.read(), uploaded.filename)
        public = {key: value for key, value in prepared.items() if key != "records"}
        return jsonify(public)
    except Exception as exc:
        return jsonify({"error": f"Impossible de lire le fichier : {exc}"}), 400


@app.route("/merchant-incidents/import", methods=["POST"])
@login_required
def merchant_incidents_import():
    uploaded = request.files.get("incident_file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "Sélectionnez un fichier Excel ou CSV."}), 400
    try:
        mapping_raw = request.form.get("mapping", "{}")
        mapping = json.loads(mapping_raw) if mapping_raw else {}
        file_bytes = uploaded.read()
        prepared = prepare_upload(file_bytes, uploaded.filename, mapping)
        confirm = request.form.get("confirm_closure") == "1"
        u = current_user()
        with db() as c:
            result = import_upload(c, prepared, uploaded.filename,
                                   u["username"], confirm)
            c.commit()
        log_event(u["id"], u["username"],
                  f"merchant_incident_import:{uploaded.filename}")
        return jsonify(result)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Import impossible : {exc}"}), 400


@app.route("/merchant-incidents/case/<path:case_id>")
@login_required
def merchant_incident_case(case_id):
    with db() as c:
        result = case_detail(c, case_id)
    if not result:
        return jsonify({"error": "Cas introuvable"}), 404
    return jsonify(result)


@app.route("/merchant-incidents/compare")
@login_required
def merchant_incidents_compare():
    try:
        import_a = int(request.args.get("a", "0"))
        import_b = int(request.args.get("b", "0"))
    except ValueError:
        return jsonify({"error": "Imports invalides"}), 400
    with db() as c:
        return jsonify(compare_imports(c, import_a, import_b))


@app.route("/merchant-incidents/export")
@login_required
def merchant_incidents_export():
    export_format = (request.args.get("format") or "csv").lower()
    filters = request.args.to_dict()
    with db() as c:
        rows = export_rows(c, filters)
    headers = list(rows[0].keys()) if rows else [
        "Case ID", "Date", "Client", "Numéro client", "Catégorie",
        "Sous-catégorie", "Titre du case", "Motif", "Partenaire", "Marchand",
        "Montant", "Référence", "ID transaction", "Statut", "Canal",
        "Groupe de traitement", "Agent", "Numéro appelant",
        "Date de paiement", "Dernière modification",
        "Première apparition", "Dernière apparition", "Date de clôture",
        "Retour partenaire",
    ]
    if export_format == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([row[key] for key in headers])
        return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")),
                         mimetype="text/csv", as_attachment=True,
                         download_name="merchant_incidents.csv")
    if export_format in ("xlsx", "excel"):
        import pandas as pd
        frame = pd.DataFrame([dict(row) for row in rows], columns=headers)
        output = io.BytesIO()
        frame.to_excel(output, index=False, engine="openpyxl")
        output.seek(0)
        return send_file(
            output,
            mimetype="application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet",
            as_attachment=True, download_name="merchant_incidents.xlsx",
        )
    if export_format == "pdf":
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        output = io.BytesIO()
        pdf = canvas.Canvas(output, pagesize=A4)
        width, height = A4
        pdf.setFont("Helvetica-Bold", 16)
        pdf.drawString(40, height - 50, "Merchant Incident Dashboard")
        pdf.setFont("Helvetica", 9)
        pdf.drawString(40, height - 68, f"{len(rows)} cas exportés")
        y = height - 100
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(40, y, "Case ID")
        pdf.drawString(145, y, "Catégorie")
        pdf.drawString(250, y, "Motif")
        pdf.drawString(430, y, "Statut")
        pdf.setFont("Helvetica", 7)
        for row in rows[:55]:
            y -= 13
            if y < 40:
                pdf.showPage()
                y = height - 45
            pdf.drawString(40, y, str(row["Case ID"] or "")[:18])
            pdf.drawString(145, y, str(row["Catégorie"] or "")[:18])
            pdf.drawString(250, y, str(row["Motif"] or "")[:30])
            pdf.drawString(430, y, str(row["Statut"] or "")[:14])
        pdf.save()
        output.seek(0)
        return send_file(output, mimetype="application/pdf", as_attachment=True,
                         download_name="merchant_incidents.pdf")
    return jsonify({"error": "Format d'export inconnu"}), 400

@app.route("/healthz")
def healthz():
    return {"status": "ok"}, 200

# ── Recadrage automatique de la CNI ──────────────────────────────────────────
def _order_points(pts):
    """
    Ordonne 4 points dans l'ordre : haut-gauche, haut-droit, bas-droit, bas-gauche.
    Nécessaire avant toute transformation de perspective.
    """
    rect = np.zeros((4, 2), dtype=np.float32)
    s    = pts.sum(axis=1)
    diff = np.diff(pts, axis=1)
    rect[0] = pts[np.argmin(s)]     # haut-gauche  : x+y minimal
    rect[2] = pts[np.argmax(s)]     # bas-droit    : x+y maximal
    rect[1] = pts[np.argmin(diff)]  # haut-droit   : y-x minimal
    rect[3] = pts[np.argmax(diff)]  # bas-gauche   : y-x maximal
    return rect


def _crop_to_document(img):
    """
    Détecte le contour de la CNI/passeport et applique une transformation de
    perspective pour obtenir une vue de face recadrée (sans fond de table, mains…).

    Stratégie :
      1. Canny sur niveaux de gris floutés → contours des bords de la carte.
      2. On cherche le plus grand quadrilatère qui occupe ≥ 15 % de l'image.
      3. warpPerspective vers une vue frontale aux dimensions réelles de la carte.
      4. Si aucun quadrilatère valide n'est trouvé, on retourne l'original.
    """
    if not _CV2_OK:
        return img

    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    # Flou pour atténuer bruit et textures internes de la carte
    blurred = cv2.GaussianBlur(gray, (7, 7), 0)

    # Canny avec seuils adaptés aux photos de CNI (fond clair ou sombre)
    sigma   = 0.33
    median  = float(np.median(blurred))
    lo      = max(0,   int((1.0 - sigma) * median))
    hi      = min(255, int((1.0 + sigma) * median))
    edged   = cv2.Canny(blurred, lo, hi)

    # Dilater pour fermer les petits trous dans les contours
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    edged  = cv2.dilate(edged, kernel, iterations=3)

    # Trouver les contours externes, trier par aire décroissante
    cnts, _ = cv2.findContours(edged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cnts    = sorted(cnts, key=cv2.contourArea, reverse=True)

    doc_pts = None
    for cnt in cnts[:8]:
        peri  = cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, 0.02 * peri, True)
        area  = cv2.contourArea(approx)

        # Un quadrilatère couvrant au moins 15 % de l'image = la carte
        if len(approx) == 4 and area > 0.15 * w * h:
            doc_pts = approx.reshape(4, 2).astype(np.float32)
            break

    if doc_pts is None:
        # Fallback : essai avec un seuil de taille plus bas (10 %)
        for cnt in cnts[:8]:
            peri  = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.03 * peri, True)
            area  = cv2.contourArea(approx)
            if len(approx) == 4 and area > 0.10 * w * h:
                doc_pts = approx.reshape(4, 2).astype(np.float32)
                break

    if doc_pts is None:
        return img  # Pas de contour trouvé → image originale

    # Ordonner les coins et calculer les dimensions de sortie
    rect   = _order_points(doc_pts)
    tl, tr, br, bl = rect

    card_w = int(max(
        np.linalg.norm(br - bl),
        np.linalg.norm(tr - tl)
    ))
    card_h = int(max(
        np.linalg.norm(tr - br),
        np.linalg.norm(tl - bl)
    ))

    if card_w < 200 or card_h < 100:
        return img  # Trop petit → image originale

    # Assurer l'orientation paysage de la CNI (largeur > hauteur)
    if card_h > card_w:
        card_w, card_h = card_h, card_w
        rect = _order_points(np.array([bl, tl, tr, br], dtype=np.float32))

    dst = np.array([
        [0, 0],
        [card_w - 1, 0],
        [card_w - 1, card_h - 1],
        [0, card_h - 1]
    ], dtype=np.float32)

    M      = cv2.getPerspectiveTransform(rect, dst)
    warped = cv2.warpPerspective(img, M, (card_w, card_h))
    return warped


# ── OCR endpoint ──────────────────────────────────────────────────────────────
@app.route("/ocr", methods=["POST"])
@login_required
def ocr_route():
    try:
        import pytesseract

        all_text  = ""
        img_fields = {}
        for key in request.files:
            for f in request.files.getlist(key):
                if not f or not f.filename:
                    continue
                file_bytes = f.read()
                ext = f.filename.rsplit('.', 1)[-1].lower()

                # ── PDF : extraction texte directe ──────────────────────────
                if ext == 'pdf':
                    try:
                        from pypdf import PdfReader
                        rdr = PdfReader(io.BytesIO(file_bytes))
                        for pg in rdr.pages:
                            all_text += "\n" + (pg.extract_text() or "")
                        continue
                    except Exception:
                        pass

                # ── Image : OCR Tesseract ────────────────────────────────────
                nparr = np.frombuffer(file_bytes, np.uint8)
                img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                if img is None:
                    continue

                # ── Étape 1 : recadrage automatique (enlever fond/table) ─────
                # On travaille d'abord sur l'image originale pour que Canny
                # détecte bien le contour de la carte, puis on recadre.
                img = _crop_to_document(img)

                h, w = img.shape[:2]

                # ── Étape 2 : redresser si paysage ───────────────────────────
                if w > h * 1.3:
                    img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
                    h, w = img.shape[:2]

                # ── Étape 3 : agrandir à 1600 px minimum (côté long) ─────────
                long_side = max(h, w)
                if long_side < 1600:
                    scale = 1600 / long_side
                    img = cv2.resize(img, (int(w * scale), int(h * scale)),
                                     interpolation=cv2.INTER_CUBIC)
                    h, w = img.shape[:2]

                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

                # ── Preprocessing ─────────────────────────────────────────
                # Pipeline A : CLAHE + débruitage + binarisation Otsu
                clahe        = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
                gray_clahe   = clahe.apply(gray)
                gray_denoise = cv2.fastNlMeansDenoising(gray_clahe, h=10)
                bw_otsu      = cv2.threshold(
                    gray_denoise, 0, 255,
                    cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]

                # Pipeline B : seuil adaptatif gaussien (meilleur éclairage non uniforme)
                bw_adapt = cv2.adaptiveThreshold(
                    gray_denoise, 255,
                    cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)

                # Pipeline C : sharpening léger pour renforcer les bords de lettres
                kernel_sharp = np.array([[0,-1,0],[-1,5,-1],[0,-1,0]], dtype=np.float32)
                gray_sharp   = cv2.filter2D(gray_denoise, -1, kernel_sharp)
                bw_sharp     = cv2.threshold(
                    gray_sharp, 0, 255,
                    cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]

                # ── 4 passes Tesseract EN PARALLÈLE ──────────────────────────
                # --oem 1 = LSTM uniquement : ~2× plus rapide que --oem 3
                # preserve_interword_spaces : conserve les espaces entre colonnes CNI
                _LANG = 'fra+eng'
                _IWS  = '-c preserve_interword_spaces=1'
                _cfgs = [
                    (bw_otsu,  f'--psm 3 --oem 1 {_IWS}'),   # layout auto  (CLAHE+Otsu)
                    (bw_otsu,  f'--psm 6 --oem 1 {_IWS}'),   # bloc uniforme (CLAHE+Otsu)
                    (bw_adapt, f'--psm 11 --oem 1 {_IWS}'),  # texte épars  (adaptatif)
                    (bw_sharp, f'--psm 3 --oem 1 {_IWS}'),   # layout auto  (sharpen)
                ]

                def _run_tess(img_cfg):
                    img_arr, cfg = img_cfg
                    return pytesseract.image_to_string(img_arr, lang=_LANG, config=cfg)

                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=4) as _ex:
                    texts_parallel = list(_ex.map(_run_tess, _cfgs))

                # ── Fusion intelligente : chaque passe parsée indépendamment ─
                # On prend le premier champ trouvé toutes passes confondues.
                per_page_fields = {}
                all_page_texts  = []
                for t in texts_parallel:
                    if not t.strip():
                        continue
                    all_page_texts.append(t)
                    for k, v in parse_id_text(t).items():
                        if v and k not in per_page_fields:
                            per_page_fields[k] = v

                best_text = max(all_page_texts or [''],
                                key=lambda s: len(s.strip()))
                all_text += "\n" + best_text
                img_fields.update({k: v for k, v in per_page_fields.items()
                                   if k not in img_fields})

        # Fusionner les champs issus de l'analyse directe image + parse global
        global_fields = parse_id_text(all_text)
        final_fields = dict(global_fields)
        final_fields.update({k: v for k, v in img_fields.items()
                             if k not in final_fields or not final_fields[k]})

        return jsonify({"success": True, "fields": final_fields,
                        "raw_text": all_text.strip()})
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/generate", methods=["POST"])
@login_required
def generate():
    try:
        data = json.loads(request.form.get("data", "{}"))
        # Reformater fait_le si reçu sans slashes (DDMMYYYY → DD/MM/YYYY)
        fl = data.get("fait_le", "")
        if fl and re.match(r'^\d{8}$', fl):
            data["fait_le"] = fl[0:2] + '/' + fl[2:4] + '/' + fl[4:]
        if not data.get("fait_le"):
            data["fait_le"] = datetime.now().strftime("%d/%m/%Y")
        # Valeur par défaut pour fait_a
        if not data.get("fait_a"):
            data["fait_a"] = "Dakar"
        files = []
        # multi-fichiers : on accepte cni, cni[], pieces, etc.
        for key in request.files:
            for f in request.files.getlist(key):
                if f and f.filename:
                    files.append(f.read())
        pdf_bytes = fill_form(data, files)
        nom = data.get("prenom_nom", "formulaire").replace(" ", "_")
        filename = f"formulaire_OM_{nom}.pdf"
        u = current_user()
        log_event(u["id"], u["username"], f"generate:{nom}")
        return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf",
                         as_attachment=True, download_name=filename)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500

# ── Espace admin ─────────────────────────────────────────────────────────────
@app.route("/admin")
@admin_required
def admin_dashboard():
    with db() as c:
        pending = c.execute("SELECT * FROM users WHERE status='pending' ORDER BY created_at DESC").fetchall()
        users = c.execute("SELECT * FROM users WHERE username!=? ORDER BY created_at DESC",
                          (ADMIN_USERNAME,)).fetchall()
        history = c.execute("SELECT * FROM login_history ORDER BY id DESC LIMIT 200").fetchall()
        active = c.execute("""SELECT * FROM active_sessions
                              WHERE datetime(last_seen) > datetime('now','-15 minutes')
                              ORDER BY last_seen DESC""").fetchall()
    return render_template("admin.html", user=current_user(),
                           pending=pending, users=users,
                           history=history, active=active)

@app.route("/admin/approve/<int:uid>", methods=["POST"])
@admin_required
def admin_approve(uid):
    with db() as c:
        c.execute("UPDATE users SET status='approved' WHERE id=?", (uid,))
        c.commit()
    flash("Compte approuvé.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/reject/<int:uid>", methods=["POST"])
@admin_required
def admin_reject(uid):
    with db() as c:
        c.execute("UPDATE users SET status='rejected' WHERE id=?", (uid,))
        c.commit()
    flash("Compte rejeté.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/reset/<int:uid>", methods=["POST"])
@admin_required
def admin_reset(uid):
    new_pw = request.form.get("new_password") or "changeme123"
    with db() as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?",
                  (generate_password_hash(new_pw), uid))
        c.commit()
    flash(f"Mot de passe réinitialisé : {new_pw}", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/delete/<int:uid>", methods=["POST"])
@admin_required
def admin_delete(uid):
    with db() as c:
        c.execute("DELETE FROM users WHERE id=? AND username!=?", (uid, ADMIN_USERNAME))
        c.execute("DELETE FROM active_sessions WHERE user_id=?", (uid,))
        c.commit()
    flash("Compte supprimé.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/disconnect/<sid>", methods=["POST"])
@admin_required
def admin_disconnect(sid):
    with db() as c:
        c.execute("DELETE FROM active_sessions WHERE session_id=?", (sid,))
        c.commit()
    flash("Session déconnectée.", "success")
    return redirect(url_for("admin_dashboard"))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
