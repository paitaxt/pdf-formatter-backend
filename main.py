from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import io
import re
import pdfplumber
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.units import mm
import arabic_reshaper
from bidi.algorithm import get_display
import os

app = FastAPI(title="PDF Formatter API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Font registration ────────────────────────────────────────────────────────
FONT_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
    "/app/fonts/NotoNaskhArabic-Bold.ttf",
    "/app/fonts/NotoSansArabic-Regular.ttf",
]

def register_fonts():
    bold_path = next((p for p in FONT_PATHS if "Bold" in p and os.path.exists(p)), None)
    reg_path  = next((p for p in FONT_PATHS if "Regular" in p and os.path.exists(p)), None)
    if bold_path:
        pdfmetrics.registerFont(TTFont("ArabicBold", bold_path))
    if reg_path:
        pdfmetrics.registerFont(TTFont("ArabicReg", reg_path))

register_fonts()

# ── Arabic helpers ───────────────────────────────────────────────────────────
def ar(text: str) -> str:
    reshaped = arabic_reshaper.reshape(str(text))
    return get_display(reshaped)

# ── PDF Parsing ──────────────────────────────────────────────────────────────
def parse_pdf(file_bytes: bytes) -> dict:
    """Extract header info + rows from either FOOD or FLOUR pdf."""
    rows = []
    header = {}

    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        full_text = ""
        for page in pdf.pages:
            full_text += (page.extract_text() or "") + "\n"

        # Detect type
        agency_type = "FLOUR" if "FLOUR" in full_text or "ئارد" in full_text else "FOOD"

        # Extract header fields
        # Pattern: رقم الوكالة: XXXXX  or  رقم الوكالة XXXXX
        m = re.search(r'رقم الوكال[ة‌]\s*:?\s*(\d+)', full_text)
        header['agency_no'] = m.group(1) if m else ''

        m = re.search(r'اسم الوكيل\s*:?\s*([^\n]+?)(?:\s+نوع|\s+رقم المركز)', full_text)
        header['agent_name'] = m.group(1).strip() if m else ''

        m = re.search(r'رقم المركز\s*:?\s*(\d+)', full_text)
        header['center_no'] = m.group(1) if m else ''

        header['agency_type'] = agency_type

        # Extract month/year from Kurdish text
        m = re.search(r'لیستی مانگی\s*([\d٠-٩]+)', full_text)
        header['month'] = m.group(1) if m else '١'
        m = re.search(r'سالی\s*([\d٠-٩]+)', full_text)
        header['year'] = m.group(1) if m else '٢٠٢٦'

        # Extract rows — each page separately for accuracy
        for page in pdf.pages:
            text = page.extract_text() or ""
            for line in text.split('\n'):
                row = parse_row(line)
                if row:
                    rows.append(row)

    # Deduplicate by row number
    seen = set()
    unique_rows = []
    for r in rows:
        if r[0] not in seen:
            seen.add(r[0])
            unique_rows.append(r)

    unique_rows.sort(key=lambda x: x[0])
    return {"header": header, "rows": unique_rows}


def parse_row(line: str):
    """
    Try to parse a data line into (num, card, old_card, name, total, entitled, blocked).
    Lines look like: 1 8282283 170256 ابراهيم احمد محمد 2 2 0
    The numbers at the end are total / entitled / blocked.
    """
    line = line.strip()
    if not line:
        return None

    # Match: leading number, two card numbers, Arabic name, three trailing numbers
    pattern = r'^(\d+)\s+(\d{5,10})\s+(\d{5,10})\s+(.+?)\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s*$'
    m = re.match(pattern, line)
    if not m:
        return None

    num      = int(m.group(1))
    card     = m.group(2)
    old_card = m.group(3)
    name     = m.group(4).strip()
    total    = int(m.group(5))
    entitled = int(m.group(6))
    blocked  = int(m.group(7))

    # Sanity: row number reasonable, name contains Arabic
    if num < 1 or num > 2000:
        return None
    if not re.search(r'[\u0600-\u06FF]', name):
        return None

    return (num, card, old_card, name, total, entitled, blocked)


# ── PDF Generation ───────────────────────────────────────────────────────────
BG_BLUE  = colors.Color(0.878, 0.929, 0.973)
BG_HEAD  = colors.Color(1.0,  0.871, 0.820)
BG_WHITE = colors.white
BLACK    = colors.black
GRAY     = colors.Color(0.72, 0.72, 0.72)


def fit_text_size(c, text, font, max_size, max_width, min_size=7):
    for fs in range(int(max_size), int(min_size) - 1, -1):
        if c.stringWidth(ar(text), font, fs) <= max_width - 2 * mm:
            return fs
    return min_size


def draw_cell(c, x, y, w, h, text='', font='ArabicReg', fsize=10, bg=None):
    if bg:
        c.setFillColor(bg)
        c.rect(x, y, w, h, fill=1, stroke=0)
    c.setStrokeColor(GRAY)
    c.setLineWidth(0.4)
    c.rect(x, y, w, h, fill=0, stroke=1)
    if text:
        fs = fit_text_size(c, text, font, fsize, w)
        c.setFont(font, fs)
        c.setFillColor(BLACK)
        c.drawCentredString(x + w / 2, y + h / 2 - fs * 0.35, ar(str(text)))


def generate_pdf(data: dict) -> bytes:
    header = data["header"]
    rows   = data["rows"]

    total_all      = sum(r[4] for r in rows)
    total_entitled = sum(r[5] for r in rows)
    total_blocked  = sum(r[6] for r in rows)

    PW, PH = A4
    ML, MR, MT, MB = 8*mm, 8*mm, 8*mm, 8*mm
    TABLE_W = PW - ML - MR
    TABLE_X = ML

    W_NOTE = 14*mm
    W_BLKD = 18*mm
    W_ENTL = 20*mm
    W_TOTL = 18*mm
    W_OLD  = 26*mm
    W_CARD = 26*mm
    W_NUM  = 11*mm
    W_NAME = TABLE_W - W_NOTE - W_BLKD - W_ENTL - W_TOTL - W_OLD - W_CARD - W_NUM
    COL_W  = [W_NOTE, W_BLKD, W_ENTL, W_TOTL, W_NAME, W_OLD, W_CARD, W_NUM]

    ROW_H   = 7.5*mm
    HEAD_H  = 13*mm
    ROWS_PP = 34

    def page_header(c):
        y_top = PH - MT
        agency_type_label = f"{header['agency_type']}-ئارد" if header['agency_type'] == 'FLOUR' else header['agency_type']
        hstr = (f"رقم الوكالة: {header['agency_no']}    "
                f"اسم الوكيل: {header['agent_name']}    "
                f"نوع الوكالة: {agency_type_label}    "
                f"رقم المركز: {header['center_no']}")
        c.setFont('ArabicBold', 9.5)
        c.setFillColor(BLACK)
        c.drawCentredString(PW / 2, y_top - 6*mm, ar(hstr))

        sub_y = y_top - 13*mm
        sub_h = 6.5*mm
        bw = 36*mm
        cx = PW / 2
        month_label = f"لیستی مانگی {header['month']}"
        year_label  = f"سالی {header['year']}"
        for xc, lbl in [(cx, month_label), (cx - bw, year_label)]:
            c.setFillColor(BG_HEAD)
            c.rect(xc, sub_y, bw, sub_h, fill=1, stroke=0)
            c.setFillColor(BLACK)
            c.setFont('ArabicBold', 9.5)
            c.drawCentredString(xc + bw / 2, sub_y + 1.6*mm, ar(lbl))
        return sub_y - 2*mm

    def table_header(c, y):
        labels = ['تیبینی', 'الأفراد\nالمحجوبين', 'الأفراد\nالمستحقة',
                  'الأفراد\nالكلية', 'اسم رب الأسرة', 'رقم البطاقة\nالقديم',
                  'رقم البطاقة', 'ت']
        x = TABLE_X
        for w, lbl in zip(COL_W, labels):
            c.setFillColor(BG_HEAD)
            c.setStrokeColor(GRAY)
            c.setLineWidth(0.5)
            c.rect(x, y - HEAD_H, w, HEAD_H, fill=1, stroke=1)
            c.setFillColor(BLACK)
            c.setFont('ArabicBold', 8)
            parts = lbl.split('\n')
            if len(parts) == 2:
                c.drawCentredString(x + w/2, y - HEAD_H + 5.2*mm, ar(parts[0]))
                c.drawCentredString(x + w/2, y - HEAD_H + 1.5*mm, ar(parts[1]))
            else:
                c.drawCentredString(x + w/2, y - HEAD_H/2 - 1.5*mm, ar(lbl))
            x += w
        return y - HEAD_H

    def data_row(c, y, row_data, row_idx):
        num, card, old_card, name, total, entitled, blocked = row_data
        bg = BG_BLUE if row_idx % 2 == 0 else BG_WHITE
        vals  = ['', str(blocked), str(entitled), str(total), name, old_card, card, str(num)]
        fonts = ['ArabicReg', 'ArabicReg', 'ArabicBold', 'ArabicReg',
                 'ArabicReg', 'ArabicReg', 'ArabicReg', 'ArabicReg']
        sizes = [9, 12, 18, 12, 18, 12, 12, 12]
        x = TABLE_X
        for w, val, fnt, fsz in zip(COL_W, vals, fonts, sizes):
            draw_cell(c, x, y - ROW_H, w, ROW_H, val, fnt, fsz, bg=bg)
            x += w

    def totals_row(c, y):
        vals  = ['', str(total_blocked), str(total_entitled), str(total_all), '', '', '', '']
        fonts = ['ArabicReg', 'ArabicReg', 'ArabicBold', 'ArabicBold', '', '', '', '']
        sizes = [9, 14, 14, 14, 9, 9, 9, 9]
        x = TABLE_X
        for w, val, fnt, fsz in zip(COL_W, vals, fonts, sizes):
            c.setFillColor(BG_HEAD)
            c.setStrokeColor(GRAY)
            c.setLineWidth(0.5)
            c.rect(x, y - ROW_H, w, ROW_H, fill=1, stroke=1)
            if val and fnt:
                c.setFillColor(BLACK)
                c.setFont(fnt, fsz)
                c.drawCentredString(x + w/2, y - ROW_H + ROW_H/2 - fsz*0.35, ar(val))
            x += w

    def page_footer(c, page_num, total_pages):
        c.setFont('ArabicReg', 8)
        c.setFillColor(BLACK)
        c.drawCentredString(PW / 2, MB / 2, ar(f'لاپەڕەی {page_num} لە {total_pages}'))

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    pages = [rows[i:i + ROWS_PP] for i in range(0, len(rows), ROWS_PP)]
    total_pages = len(pages)

    for pg_idx, pg_rows in enumerate(pages):
        page_num = pg_idx + 1
        y = page_header(c)
        y = table_header(c, y)
        for ri, row in enumerate(pg_rows):
            data_row(c, y, row, ri)
            y -= ROW_H
        if page_num == total_pages:
            totals_row(c, y)
        page_footer(c, page_num, total_pages)
        c.showPage()

    c.save()
    buf.seek(0)
    return buf.read()


# ── Routes ───────────────────────────────────────────────────────────────────
@app.get("/")
def root():
    return {"status": "ok", "message": "PDF Formatter API"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/format")
async def format_pdf(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a PDF file.")

    file_bytes = await file.read()
    if len(file_bytes) > 10 * 1024 * 1024:  # 10MB limit
        raise HTTPException(status_code=400, detail="File too large (max 10MB).")

    try:
        data = parse_pdf(file_bytes)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Could not parse PDF: {str(e)}")

    if not data["rows"]:
        raise HTTPException(status_code=422, detail="No data rows found in PDF. Please check the file.")

    try:
        pdf_bytes = generate_pdf(data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF generation failed: {str(e)}")

    agent_name = data["header"].get("agent_name", "output").replace(" ", "_")
    agency_type = data["header"].get("agency_type", "")
    center_no = data["header"].get("center_no", "")
    filename = f"{center_no}-{agent_name}-{agency_type}.pdf"

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "X-Row-Count": str(len(data["rows"])),
                 "X-Agency-Type": agency_type,
                 "X-Agent-Name": data["header"].get("agent_name", "")}
    )
