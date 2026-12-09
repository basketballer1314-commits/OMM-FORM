import io, os, base64, math
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from PIL import Image as PILImage

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
ORIGINAL_PDF = os.path.join(BASE_DIR, "formulaire_original.pdf")
PAGE_H = 842.04
PAGE_W = 594.96


# ── Signature par défaut (paraphe stylisé) ───────────────────────────────────
def _make_default_signature() -> bytes:
    W, H = 380, 110
    img = PILImage.new("RGBA", (W, H), (255, 255, 255, 0))
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)

    def curve(pts, color=(12, 12, 12, 245), w=2):
        for i in range(len(pts) - 1):
            d.line([pts[i], pts[i + 1]], fill=color, width=w)

    # Grande boucle initiale
    loop1 = []
    for t in range(101):
        a = t / 100 * 2 * math.pi
        loop1.append((32 + 18 * math.cos(a) * 0.7, 52 + 22 * math.sin(a)))
    curve(loop1, w=2)

    # Ondulation centrale
    wave = []
    for i in range(80):
        wave.append((52 + i * 2.8,
                     52 + math.sin(i * 0.32 + 1) * 9 + math.sin(i * 0.7) * 4))
    curve(wave, w=2)

    # Boucle finale
    x0 = wave[-1][0]
    boucle = []
    for t in range(81):
        a = t / 80 * 2 * math.pi
        boucle.append((x0 + 10 + 12 * math.cos(a), 48 + 15 * math.sin(a)))
    curve(boucle, w=2)

    # Queue
    queue = []
    for i in range(40):
        queue.append((x0 + 22 + i * 2.2, 52 + math.sin(i * 0.5) * 5 + i * 0.3))
    curve(queue, w=2)

    # Soulignement
    curve([(14, 78), (W - 20, 78)], color=(12, 12, 12, 180), w=1)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


DEFAULT_SIG_PNG = _make_default_signature()


# ── Helpers ──────────────────────────────────────────────────────────────────
def py(top):
    """Coordonnée pdfplumber → ReportLab y."""
    return PAGE_H - top


def _png_to_jpeg(png_bytes: bytes) -> bytes:
    """PNG RGBA → JPEG fond blanc."""
    img = PILImage.open(io.BytesIO(png_bytes)).convert("RGBA")
    bg  = PILImage.new("RGB", img.size, (255, 255, 255))
    bg.paste(img, mask=img.split()[3])
    out = io.BytesIO()
    bg.save(out, "JPEG", quality=95)
    return out.getvalue()


# ── Moteur principal ──────────────────────────────────────────────────────────
def fill_form(data: dict, cni_files=None) -> bytes:
    original  = PdfReader(ORIGINAL_PDF)
    orig_page = original.pages[0]
    packet    = io.BytesIO()
    c         = canvas.Canvas(packet, pagesize=(PAGE_W, PAGE_H))

    # ── Texte sur ligne pointillée ───────────────────────────────────────────
    def text(x, top, value, size=12, bold=True):
        if not value:
            return
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.setFillColor(colors.black)
        # Texte placé AU-DESSUS de la ligne pointillée (et non sur la ligne)
        c.drawString(x, py(top) + 3, str(value))

    # ── Chiffres centrés dans boîtes |__|__| ─────────────────────────────────
    def fill_boxes(boxes_def, value):
        val = (str(value).replace(" ", "").replace("-", "").replace("/", "")
               if value else "")
        for i, (x0, x1, top, bottom) in enumerate(boxes_def):
            if i >= len(val):
                break
            c.setFont("Helvetica-Bold", 11)
            c.setFillColor(colors.black)
            c.drawCentredString((x0 + x1) / 2, py((top + bottom) / 2) - 3.5, val[i])

    # ── Définitions exactes des boîtes ───────────────────────────────────────
    DATE_NAI = []
    for i in range(2): x0=134.2+i*18.6;   DATE_NAI.append((x0, x0+18.6,   152.9, 163.9))
    for i in range(2): x0=173.9+i*18.55;  DATE_NAI.append((x0, x0+18.55,  152.9, 163.9))
    for i in range(4): x0=213.5+i*17.275; DATE_NAI.append((x0, x0+17.275, 152.9, 163.9))

    TEL_DOM = []
    for i in range(2): x0=108.7+i*18.5;   TEL_DOM.append((x0, x0+18.5,   234.9, 245.9))
    for i in range(3): x0=148.2+i*17.7;   TEL_DOM.append((x0, x0+17.7,   234.9, 245.9))
    for i in range(2): x0=203.8+i*18.55;  TEL_DOM.append((x0, x0+18.55,  234.9, 245.9))
    for i in range(2): x0=243.4+i*18.55;  TEL_DOM.append((x0, x0+18.55,  234.9, 245.9))

    OM = []
    for i in range(2): x0=378.8+i*18.6;   OM.append((x0, x0+18.6,   257.4, 268.5))
    for i in range(3): x0=418.5+i*17.7;   OM.append((x0, x0+17.7,   257.4, 268.5))
    for i in range(2): x0=474.1+i*18.55;  OM.append((x0, x0+18.55,  257.4, 268.5))
    for i in range(2): x0=513.6+i*18.55;  OM.append((x0, x0+18.55,  257.4, 268.5))

    PIECE = [(145.0, 166.0, 302.3, 313.4)]
    for i in range(3): x0=168.5+i*17.73;  PIECE.append((x0, x0+17.73,  302.3, 313.4))
    for i in range(4): x0=224.2+i*17.275; PIECE.append((x0, x0+17.275, 302.3, 313.4))
    for i in range(7): x0=295.8+i*16.76;  PIECE.append((x0, x0+16.76,  302.3, 313.4))

    DEL = []
    for i in range(2): x0=64.1+i*18.6;    DEL.append((x0, x0+18.6,   324.9, 335.9))
    for i in range(2): x0=103.7+i*18.55;  DEL.append((x0, x0+18.55,  324.9, 335.9))
    for i in range(4): x0=143.2+i*17.325; DEL.append((x0, x0+17.325, 324.9, 335.9))

    EXP = []
    for i in range(2): x0=259.5+i*18.6;   EXP.append((x0, x0+18.6,   324.9, 335.9))
    for i in range(2): x0=299.2+i*18.55;  EXP.append((x0, x0+18.55,  324.9, 335.9))
    for i in range(4): x0=338.8+i*17.275; EXP.append((x0, x0+17.275, 324.9, 335.9))

    # ── Remplissage des champs ────────────────────────────────────────────────
    text(92,   139, data.get("prenom_nom",    ""), size=10)
    fill_boxes(DATE_NAI, (data.get("date_naissance","") or "").replace("/","").replace("-",""))
    text(14.2, 176, data.get("lieu_naissance",""), size=10)
    text(57.6, 198, data.get("adresse",       ""), size=10)
    text(343,  198, data.get("ville",         ""), size=10)
    text(100,  221, data.get("profession",    ""), size=10)
    text(298,  221, data.get("email",         ""), size=9)   # email peut être long
    fill_boxes(TEL_DOM, (data.get("telephone_domicile","") or "").replace(" ","").replace("-",""))
    fill_boxes(OM,      (data.get("numero_orange_money","") or "").replace(" ","").replace("-",""))

    piece = data.get("piece_identite", "cni")
    ccy   = py((279.9 + 290.9) / 2) - 3.0
    c.setFont("Helvetica-Bold", 10)
    c.setFillColor(colors.black)
    if   piece == "cni":       c.drawCentredString(136.2, ccy, "X")
    elif piece == "passeport": c.drawCentredString(218.0, ccy, "X")
    elif piece == "autre":
        c.drawCentredString(273.7, ccy, "X")
        text(310, 288, data.get("piece_autre",""), size=10)

    fill_boxes(PIECE, (data.get("numero_piece",    "") or "").replace(" ",""))
    fill_boxes(DEL,   (data.get("date_delivrance", "") or "").replace("/","").replace("-",""))
    fill_boxes(EXP,   (data.get("date_expiration", "") or "").replace("/","").replace("-",""))

    text(165, 356, data.get("representant",          ""), size=10)
    text(238, 378, data.get("contact_urgence",        ""), size=10)
    text(191, 401, data.get("tel_contact",            ""), size=10)
    text(456, 461, data.get("prospection_ofms",       ""), size=10, bold=True)
    text(529, 484, data.get("prospection_partenaires",""), size=10, bold=True)
    text(56,  594, data.get("fait_a",  ""), size=10)
    text(226, 594, data.get("fait_le", ""), size=10)

    # ── Signature ────────────────────────────────────────────────────────────
    # Priorité : dessinée par l'agent → signature par défaut (toujours visible)
    sig_uri = data.get("signature", "")
    if sig_uri and sig_uri.startswith("data:image/png;base64,"):
        sig_png = base64.b64decode(sig_uri.split(",", 1)[1])
    else:
        sig_png = DEFAULT_SIG_PNG

    try:
        jpeg_bytes = _png_to_jpeg(sig_png)
        ir = ImageReader(io.BytesIO(jpeg_bytes))
        # Zone SIGNATURE DU CLIENT — remontée (y=65 au lieu de 28)
        c.drawImage(ir, 16, 65, width=165, height=150,
                    preserveAspectRatio=True, anchor="sw")
    except Exception:
        pass

    # ── Fusion overlay + page originale ──────────────────────────────────────
    c.save()
    packet.seek(0)
    # pypdf 7 : la page doit d'abord appartenir au writer avant la fusion
    writer = PdfWriter()
    page = writer.add_page(orig_page)
    page.merge_page(PdfReader(packet).pages[0])

    # ── Ajout CNI / pièces jointes (multiples) ───────────────────────────────
    if cni_files:
        if isinstance(cni_files, (bytes, bytearray)):
            cni_files = [cni_files]
        for cb in cni_files:
            if cb:
                _add_cni(writer, cb)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ── Ajout de la pièce d'identité ─────────────────────────────────────────────
def _add_cni(writer: PdfWriter, cni_bytes: bytes):
    """Ajoute la CNI comme page(s) supplémentaire(s)."""

    # Tentative PDF
    try:
        reader = PdfReader(io.BytesIO(cni_bytes))
        for p in reader.pages:
            writer.add_page(p)
        return
    except Exception:
        pass

    # Tentative image (JPEG, PNG, etc.)
    try:
        img    = PILImage.open(io.BytesIO(cni_bytes)).convert("RGB")
        iw, ih = img.size
        max_w  = PAGE_W - 60
        max_h  = PAGE_H - 80
        scale  = min(max_w / iw, max_h / ih)
        dw, dh = iw * scale, ih * scale
        xo     = (PAGE_W - dw) / 2
        yo     = (PAGE_H - dh) / 2 + 10

        pg_buf = io.BytesIO()
        pc     = canvas.Canvas(pg_buf, pagesize=(PAGE_W, PAGE_H))

        # Bandeau titre orange
        pc.setFillColor(colors.HexColor("#FF6600"))
        pc.rect(0, PAGE_H - 38, PAGE_W, 38, fill=1, stroke=0)
        pc.setFillColor(colors.white)
        pc.setFont("Helvetica-Bold", 13)
        pc.drawCentredString(PAGE_W / 2, PAGE_H - 24, "Pièce d'Identité — Copie")

        # Image CNI — utiliser ImageReader pour les BytesIO
        jpg_buf = io.BytesIO()
        img.save(jpg_buf, "JPEG", quality=92)
        jpg_buf.seek(0)
        ir = ImageReader(jpg_buf)
        pc.drawImage(ir, xo, yo, width=dw, height=dh)
        pc.save()

        pg_buf.seek(0)
        writer.add_page(PdfReader(pg_buf).pages[0])
    except Exception:
        pass
