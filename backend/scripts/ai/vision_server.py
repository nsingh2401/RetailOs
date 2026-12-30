#!/usr/bin/env python3
"""
BillFlow AI Vision Server — powered by Ollama LLaVA.

Prerequisites:
  1. Install Ollama: https://ollama.com/download
  2. Pull model:  ollama pull llava
  3. Start Ollama (runs automatically as a service on Windows after install)

Install server deps:
  pip install -r requirements_moondream.txt

Run:
  uvicorn vision_server:app --host 0.0.0.0 --port 8001 --reload
  (or double-click start_ai_server.bat)
"""

import asyncio
import base64
import contextlib
import io
import json
import os
import platform
import re
import time
from contextlib import asynccontextmanager
from typing import Optional

import cv2
import httpx
import numpy as np
import pytesseract
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from PIL import Image

# Tesseract binary path — Windows only
if platform.system() == "Windows":
    pytesseract.pytesseract.tesseract_cmd = (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    )

# ── Config ─────────────────────────────────────────────────────

OLLAMA_URL    = "http://localhost:11434"
OLLAMA_MODEL  = "llava"
QWEN_MODEL    = "qwen2.5:7b"
QWEN_VL_MODEL = "qwen2.5vl:7b"
VISION_MODEL  = os.getenv("VISION_MODEL", "tesseract")  # default mode when a request sends none

# Bill-scan modes selectable per request (form field `mode`) so each can be
# tested on the same bill without restarting the server.
#   tesseract      image -> Tesseract OCR -> QWEN_MODEL (text)
#   qwen2.5-vl     image -> QWEN_VL_MODEL (vision, no Tesseract)
#   qwen2.5-vl-3b  image -> QWEN_VL_3B_MODEL (smaller vision model)
QWEN_VL_3B_MODEL = "qwen2.5vl:3b"
BILL_MODES = {
    "tesseract":     {"ocr": True,  "model": QWEN_MODEL},
    "qwen2.5-vl":    {"ocr": False, "model": QWEN_VL_MODEL},
    "qwen2.5-vl-3b": {"ocr": False, "model": QWEN_VL_3B_MODEL},
}

PRODUCT_PROMPT = (
    "You are a product identification AI for an Indian retail POS system. "
    "Analyze this product image and return ONLY a JSON object with these fields: "
    "product_name, brand, category, "
    "weight_or_volume, unit (one of: PCS/KG/GM/LTR/ML/MTR/BOX/PAIR/DOZEN/SQFT/PACK), "
    "color, material, "
    "hsn_code_suggestion (4-digit HSN code if determinable), "
    "mrp_if_visible (number only, no currency symbol, null if not visible), "
    "expiry_date_if_visible (YYYY-MM-DD format, null if not visible), "
    "barcode_if_visible (null if not readable), "
    "industry_type (one of: GROCERY/PHARMACY/APPAREL/FOOTWEAR/OPTICAL/BAKERY/"
    "HARDWARE/ELECTRONICS/ELECTRICAL/JEWELRY/FURNITURE/PAINT/STATIONERY/GIFT/"
    "KITCHENWARE/TOYS/TEA_CAFE/BAGS/GENERAL), "
    "confidence (0.0-1.0). "
    "Return null for unknown fields. Return ONLY the JSON object, no other text."
)

BILL_OCR_PROMPT = """\
You are a bill/invoice parser. The OCR text below is from an Indian vendor/supplier bill.

EXTRACTION RULES:

VENDOR (SELLER):
- vendor_name = the company at the TOP of the bill that is SELLING to you
  Look for: the first company name, text before "Invoice No", text after "From:", letterhead company
  Do NOT use the buyer/consignee/ship-to company name
- vendor_gstin = GSTIN/UIN of the SELLER/VENDOR (top section), labeled 'GSTIN/UIN', 'GSTIN', 'GST No'
  Do NOT use the buyer's GSTIN

BILL NUMBER AND DATE:
- bill_number = invoice/bill reference number, labeled 'Invoice No.', 'Invoice No', 'Bill No', 'Invoice #'
  Example formats: 'PS26-27/1248', 'INV-001', 'TAX/2024/001'
- bill_date = the date NEXT TO the invoice number, labeled 'Date', 'Dated', 'Invoice Date'
  Convert ALL date formats to YYYY-MM-DD. NEVER return the date in its original format.
  Examples:
    '28-Sep-26'       -> '2026-09-28'
    '28/09/26'        -> '2026-09-28'
    '28/09/2026'      -> '2026-09-28'
    '28 Sep 2026'     -> '2026-09-28'
    'September 28 2026' -> '2026-09-28'
    '28-09-2026'      -> '2026-09-28'
    '2-digit year: always assume 20XX (26 -> 2026, 27 -> 2027, 28 -> 2028)'

ITEMS TABLE:
- Find the table with columns: Description/Item, HSN/SAC, Qty, Rate, Amount (and optionally Batch, Expiry, Tax%)
- Extract ONLY data rows — not headers, not totals, not blank rows
- name = FULL product description from Description/Item column
  If the product name wraps across multiple lines, JOIN all lines into one string
  Example: line1="CP PLUS" line2="16CH 5MP-N DVR 1601F1-HC" → name="CP PLUS 16CH 5MP-N DVR 1601F1-HC"
  Do NOT drop any leading words — brand prefix (e.g. "CP PLUS", "HIKVISION") is part of the name
- hsn_code = numeric code from column labeled 'HSN/SAC', 'HSN', 'SAC' (e.g. 30049099, 1006)
- quantity = NUMBER only, strip units (KG/PCS/Bags/Nos etc.)
- unit = the unit label stripped from quantity (KG/PCS/NOS/BOX etc.), or "" if not present
- rate = TAXABLE VALUE / BASE PRICE per unit BEFORE tax — PRESERVE DECIMALS EXACTLY
  '8305.08' stays '8305.08' — do NOT strip decimal point or remove digits
  PRIORITY ORDER for rate column (use the FIRST match found):
    1. Column labeled 'Taxable Value', 'Taxable Amt', 'Basic Amt' → divide by quantity to get per-unit rate
    2. Column labeled 'Rate', 'Basic Rate', 'Price' (without tax qualifier)
    3. Column labeled 'Rate (Excl. Tax)', 'Rate (Ex. GST)'
  NEVER use 'Rate (Incl. of Tax)', 'Rate (Incl. GST)', 'MRP' or any tax-inclusive column
  Example: bill shows Rate(Incl. of Tax)=9799.99 AND Taxable Value=8305.08 → rate=8305.08
  Do NOT use the 'Amount' column value as rate
- discount = discount amount if shown, null otherwise
- gst_rate = GST percentage as a single number (e.g. 18, 12, 5), null if not shown
  Look for columns: GST%, Tax Rate, IGST%, CGST%+SGST%
  If bill shows CGST% and SGST% separately, add them: CGST=9% + SGST=9% → gst_rate=18
  If bill shows IGST%, use that directly: IGST=18% → gst_rate=18
  Extract the NUMBER only, not the % symbol
- amount = line total for that item (quantity × rate, before or after tax per bill format)
- batch_number = from Batch/Lot column, null if not present
- expiry_date = from Exp/Expiry column, convert to YYYY-MM-DD, null if not present

PHARMACY BILL SPECIFIC RULES (apply when bill has PACK/BATCH/EXP/MRP/DIS% columns):
- PACK column (e.g. '1*10', '2*15'): this is pack size, NOT quantity — ignore for quantity
- quantity = value from QTY column only
- batch_number = value from BATCH column
- EXP column: expiry in M/YY format → convert to YYYY-MM-DD (last day not needed, use 01):
    7/28  → 2028-07-01
    12/26 → 2026-12-01
    3/27  → 2027-03-01
- MRP column: Maximum Retail Price — NOT the taxable rate
- DIS% column: discount percentage → discount = MRP × DIS% / 100
- rate = MRP - (MRP × DIS% / 100)   [taxable value per unit after discount]
- amount = rate × quantity
- SGST + CGST: add both percentages for gst_rate (SGST=2.5 + CGST=2.5 → gst_rate=5, NOT 13)
- HSN codes for medicines are 8 digits max (30049029, 30041070). If OCR gives more digits, take last 8.
- Decimals: '470.50' must stay '470.50' — never drop or shift decimal point
- GSTIN is exactly 15 alphanumeric chars. If extracted value is shorter or garbled, return it as-is with a note in vendor_gstin

TOTALS:
- subtotal = taxable amount before GST (sum of all line amounts before tax)
- gst_total = total GST/tax amount
- total_amount = final invoice amount (bottom-right grand total)

Return ONLY valid JSON, no explanation:
{{"vendor_name": "", "vendor_gstin": null, "bill_number": "", "bill_date": "", "items": [{{"name": "", "hsn_code": null, "quantity": 0, "unit": "", "rate": 0, "discount": null, "gst_rate": null, "amount": 0, "batch_number": null, "expiry_date": null}}], "subtotal": null, "gst_total": null, "total_amount": 0}}

OCR TEXT:
{ocr_text}"""

BILL_DEFAULTS: dict = {
    "vendor_name":  "",
    "vendor_gstin": None,
    "bill_number":  "",
    "bill_date":    "",
    "items":        [],
    "subtotal":     None,
    "gst_total":    None,
    "total_amount": 0,
}

# Industries that never record batch/expiry (mirrors the app's add-product rules).
NO_BATCH_INDUSTRIES = {
    "JEWELRY", "APPAREL", "FOOTWEAR", "BAGS", "HARDWARE", "ELECTRICAL",
    "ELECTRONICS", "FURNITURE", "PAINT", "STATIONERY", "GIFT", "KITCHENWARE",
    "TOYS", "OPTICAL",
}
# Industries whose bills carry the seller's FSSAI licence number.
FSSAI_INDUSTRIES = {"GROCERY", "PHARMACY", "BAKERY", "TEA_CAFE", "PAN_SHOP"}

# Short keys the model is asked to emit -> full names used everywhere else.
TOP_KEYS = {
    "vn": "vendor_name", "vg": "vendor_gstin", "bn": "bill_number",
    "bd": "bill_date", "fs": "fssai_no", "st": "subtotal",
    "gt": "gst_total", "tt": "total_amount", "it": "items",
}
ITEM_KEYS = {
    "n": "name", "h": "hsn_code", "q": "quantity", "u": "unit", "r": "rate",
    "d": "discount", "g": "gst_rate", "a": "amount",
    "b": "batch_number", "e": "expiry_date",
}
ITEM_DEFAULTS: dict = {
    "name": "", "hsn_code": None, "quantity": None, "unit": "", "rate": None,
    "discount": None, "gst_rate": None, "amount": None,
    "batch_number": None, "expiry_date": None,
}


def build_bill_prompt(industry: Optional[str], with_ocr_text: bool) -> str:
    """Bill prompt asking for compact short-key JSON, tailored to the store's industry."""
    ind = (industry or "").upper()
    head = BILL_OCR_PROMPT.split("Return ONLY valid JSON, no explanation:")[0]
    use_batch = ind not in NO_BATCH_INDUSTRIES
    use_fssai = ind in FSSAI_INDUSTRIES

    if not use_batch:
        head = re.sub(r"^- (batch_number|expiry_date) = .*\n", "", head, flags=re.MULTILINE)
        head = re.sub(r"PHARMACY BILL SPECIFIC RULES.*?(?=\nTOTALS:)", "", head, flags=re.DOTALL)
    if use_fssai:
        head = head.replace(
            "\nBILL NUMBER AND DATE:",
            "\n- fssai_no = 14-digit FSSAI licence number of the SELLER if printed, else omit\n"
            "\nBILL NUMBER AND DATE:", 1)

    item_keys = "n=name, h=hsn_code, q=quantity, u=unit, r=rate, d=discount, g=gst_rate, a=amount"
    if use_batch:
        item_keys += ", b=batch_number, e=expiry_date"
    top_keys = "vn=vendor_name, vg=vendor_gstin, bn=bill_number, bd=bill_date, "
    if use_fssai:
        top_keys += "fs=fssai_no, "
    top_keys += "st=subtotal, gt=gst_total, tt=total_amount, it=items"

    tail = (
        "OUTPUT FORMAT: return ONLY JSON on ONE line (no line breaks, no indentation, no spaces after "
        "':' or ','), using these SHORT KEYS (no explanation, no markdown).\n"
        f"Top level keys: {top_keys}\n"
        f"Each item in it: {item_keys}\n"
        "OMIT any key whose value is null, empty, or not shown on the bill. Never write null.\n"
        'Example: {"vn":"ABC Traders","bn":"INV-1","bd":"2026-09-28",'
        '"it":[{"n":"Steel Pan 24cm","h":"7323","q":2,"u":"PCS","r":450,"g":18,"a":900}],"tt":1062}'
    )
    if with_ocr_text:
        return head + tail + "\n\nOCR TEXT:\n{ocr_text}"
    return head + tail + "\n\nAnalyze the bill image and extract all data per the rules above."


def expand_bill(parsed: dict) -> dict:
    """Map short keys back to full names and fill omitted fields (accepts full names too)."""
    out: dict = {}
    for k, v in parsed.items():
        out[TOP_KEYS.get(k, k)] = v
    items = []
    for it in out.get("items") or []:
        if not isinstance(it, dict):
            continue
        full = {ITEM_KEYS.get(k, k): v for k, v in it.items()}
        for k, v in ITEM_DEFAULTS.items():
            full.setdefault(k, v)
        items.append(full)
    out["items"] = items
    for k, v in BILL_DEFAULTS.items():
        out.setdefault(k, v)
    out.setdefault("fssai_no", None)
    return out


GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]\b")
ROW_RE = re.compile(
    r"(?P<hsn>\b\d{4,8}\b)\s+(?P<qty>\d+(?:[.,]\d+)?)\s+(?P<unit>[A-Za-z][A-Za-z.]{0,7})\s+"
    r"(?P<rate>\d[\d,]*(?:\.\d+)?)\b(?:\s+(?P<gst>\d{1,2}(?:\.\d+)?|[Oo])(?=\s))?")
GST_SLABS = {0, 0.25, 3, 5, 12, 18, 28}
EXPIRY_RE = re.compile(r"\b(?:(?:0?[1-9]|[12]\d|3[01])[-/.])?(0?[1-9]|1[0-2])[-/.](20\d{2})\b")


def _num(txt) -> Optional[float]:
    try:
        return float(str(txt).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _words(txt: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (txt or "").lower()) if len(w) >= 3}


def _find_row(item: dict, lines: list, used: set) -> Optional[str]:
    """OCR line for this item: best name-word overlap (+2 for the same HSN), one line per item.
    HSN alone is not enough, several rows of a bill often share one HSN code."""
    hsn = re.sub(r"\D", "", str(item.get("hsn_code") or ""))
    nw = _words(item.get("name"))
    best, best_score = None, 0
    for i, ln in enumerate(lines):
        if i in used:
            continue
        score = len(nw & _words(ln))
        if len(hsn) >= 4 and hsn in re.sub(r"\s", "", ln):
            score += 2
        if score > best_score:
            best, best_score = i, score
    if best is None or best_score < 2:
        return None
    used.add(best)
    return lines[best]


_GST_FIX_DIGIT = {"O": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2"}
_GST_FIX_ALPHA = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z"}


def repair_gstin(raw: str) -> Optional[str]:
    """Fix typical OCR confusions in a 15-char GSTIN (position 14 is always Z)."""
    g = re.sub(r"[^A-Z0-9]", "", (raw or "").upper())
    if len(g) == 16:                           # one stray character: drop one, then apply the 15-char repairs
        # Real GSTINs have entity number 1 (13th char) in the vast majority of cases, so prefer candidates with it.
        # Several different candidates = ambiguous: return None and let the user correct it.
        # a deletion must leave the Z in position 14 on its own (not rely on the forced Z), which pins the stray position
        cands = {c for c in (repair_gstin(d) for d in (g[:i] + g[i + 1:] for i in range(16)) if d[13] == "Z") if c}
        pref = {c for c in cands if c[12] == "1"}
        pick = pref or cands
        return next(iter(pick)) if len(pick) == 1 else None
    if len(g) != 15:
        return None
    out = []
    for i, ch in enumerate(g):
        if i in (0, 1, 7, 8, 9, 10):          # digits
            ch = _GST_FIX_DIGIT.get(ch, ch)
        elif i in (2, 3, 4, 5, 6, 11):        # letters
            ch = _GST_FIX_ALPHA.get(ch, ch)
        elif i == 13:                          # always Z
            ch = "Z"
        out.append(ch)
    g = "".join(out)
    return g if GSTIN_RE.fullmatch(g) else None


def find_gstin(ocr_text: str) -> Optional[str]:
    """First GSTIN-looking token after a 'GSTIN' label, repaired for OCR confusions."""
    for m in re.finditer(r"GSTIN\W{0,3}([A-Z0-9]{14,17})\b", ocr_text.upper()):
        g = repair_gstin(m.group(1))
        if g:
            return g
    return None


def refine_bill(parsed: dict, ocr_text: str, industry: Optional[str]) -> dict:
    """Deterministic fixes on top of the LLM output. Table rows are column-aligned, so the OCR
    line is more reliable than the 7B model for qty/unit/rate and for batch/expiry."""
    if not ocr_text:
        return parsed
    lines = [ln.strip() for ln in ocr_text.splitlines() if ln.strip()]

    # Vendor GSTIN: keep the model's value only if it is a valid 15-char GSTIN; else repair or re-read it.
    g = re.sub(r"\s", "", str(parsed.get("vendor_gstin") or "")).upper()
    if not GSTIN_RE.fullmatch(g):
        g = repair_gstin(g) or find_gstin(ocr_text) or g
    # The model also mangles characters inside a valid-looking GSTIN (e.g. checksum 2 -> Z). If the OCR text
    # holds a repairable GSTIN that is only 1-2 characters away, trust the OCR reading.
    ocr_g = find_gstin(ocr_text)
    if ocr_g and g and ocr_g != g and sum(a != b for a, b in zip(ocr_g, g)) <= 2:
        g = ocr_g
    parsed["vendor_gstin"] = g or parsed.get("vendor_gstin")

    use_batch = (industry or "").upper() not in NO_BATCH_INDUSTRIES
    # only trust the number after the rate when the bill has a GST% column header
    has_gst_col = bool(re.search(r"(?:C|S|I)?GST\s*(?:%|rate)|\bTax\s*%", ocr_text, re.I))
    used: set = set()
    for it in parsed.get("items") or []:
        row = _find_row(it, lines, used)
        if not row:
            continue
        nums = [_num(x) for x in re.findall(r"\d[\d,]*\.\d{2}\b", row)]
        amount_row = nums[-1] if nums else None
        m = ROW_RE.search(row)
        if m:
            # Full description from the row (the model tends to drop sizes like "1kg" or "Set of 3")
            desc = re.sub(r"^\W*\d{1,3}[.)]?\s+", "", row[: m.start("hsn")]).strip(" |:-")
            old_w = _words(it.get("name"))
            if desc and old_w and len(old_w & _words(desc)) / len(old_w) >= 0.6 and len(desc) <= 80:
                it["name"] = desc
        if m and amount_row:
            q, r = _num(m["qty"].replace(",", ".")), _num(m["rate"])
            # OCR sometimes drops the decimal point of the rate (14250 for 142.50)
            if q and r and "." not in m["rate"] and abs(q * r / 100 - amount_row) <= max(1.0, 0.015 * amount_row):
                r = r / 100
            if q and r and abs(q * r - amount_row) <= max(1.0, 0.015 * amount_row):
                it["quantity"], it["rate"], it["amount"] = q, r, amount_row
                it["unit"] = m["unit"].rstrip(".")
        if m and m.group("gst") and has_gst_col:
            gv = 0.0 if m.group("gst") in ("O", "o") else _num(m.group("gst"))
            # GST% column straight from the bill; only accept real GST slabs (guards against batch numbers)
            if gv is not None and gv in GST_SLABS:
                it["gst_rate"] = gv
        if use_batch:
            em = EXPIRY_RE.search(row)
            if em and not it.get("expiry_date"):
                it["expiry_date"] = f"{int(em.group(1)):02d}-{em.group(2)}"
            if em and not it.get("batch_number"):
                before = row[: em.start()].split()
                for tok in reversed(before[-3:]):
                    t = tok.replace("$", "S").strip(".,;:")
                    if re.fullmatch(r"[A-Za-z0-9/-]{3,15}", t) and re.search(r"\d", t) and re.search(r"[A-Za-z]", t):
                        it["batch_number"] = t.upper()
                        break
    return parsed


RESPONSE_DEFAULTS: dict = {
    "product_name":           "",
    "brand":                  "",
    "category":               "",
    "weight_or_volume":       "",
    "unit":                   "PCS",
    "color":                  "",
    "material":               "",
    "hsn_code_suggestion":    "",
    "mrp_if_visible":         None,
    "expiry_date_if_visible": None,
    "barcode_if_visible":     None,
    "industry_type":          "GENERAL",
    "confidence":             0.5,
}

# ── Lifespan ───────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Verify Ollama is reachable on startup."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{OLLAMA_URL}/api/tags")
            models = [m["name"] for m in r.json().get("models", [])]
            llava_ready = any(OLLAMA_MODEL in m for m in models)
            if llava_ready:
                print(f"Ollama ready — {OLLAMA_MODEL} available.")
            else:
                print(
                    f"WARNING: {OLLAMA_MODEL} not pulled yet. "
                    f"Run: ollama pull {OLLAMA_MODEL}"
                )
                print(f"Available models: {models or 'none'}")
    except Exception as e:
        print(f"WARNING: Cannot reach Ollama at {OLLAMA_URL}: {e}")
        print("Start Ollama first, then retry requests.")

    yield


app = FastAPI(
    title="BillFlow AI Vision Server",
    description="Product identification via Ollama LLaVA",
    version="2.0.0",
    lifespan=lifespan,
)


# ── Helpers ────────────────────────────────────────────────────

async def load_image(
    file:         Optional[UploadFile],
    base64_image: Optional[str],
) -> bytes:
    """Read raw image bytes from either a multipart upload or a base64 string."""
    if file is not None:
        data = await file.read()
    elif base64_image:
        b64 = re.sub(r"^data:image/[^;]+;base64,", "", base64_image.strip())
        try:
            data = base64.b64decode(b64)
        except Exception as e:
            raise HTTPException(400, detail=f"Invalid base64: {e}")
    else:
        raise HTTPException(
            400,
            detail="Provide 'file' (multipart upload) or 'base64_image' (form field)",
        )
    if not data:
        raise HTTPException(400, detail="Empty image data")
    return data


def image_to_base64(data: bytes) -> str:
    """Resize large images before sending to Ollama (keeps inference fast)."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    max_side = 1024
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def preprocess_for_ocr(img: Image.Image) -> np.ndarray:
    """Simple preprocessing for printed bills — upscale + grayscale + Otsu threshold."""
    arr  = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)

    # Upscale 2x for better character recognition
    h, w = gray.shape
    gray = cv2.resize(gray, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)

    # Simple Otsu threshold — best for clean printed bills
    _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return thresh


def parse_llava_response(raw: str) -> dict:
    """Extract JSON from LLaVA response text."""
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\s*```$",          "", raw, flags=re.MULTILINE)
    raw = raw.strip()

    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON in response: {raw[:200]}")

    parsed = json.loads(match.group())

    for k, v in RESPONSE_DEFAULTS.items():
        parsed.setdefault(k, v)

    try:
        parsed["confidence"] = max(0.0, min(1.0, float(parsed["confidence"])))
    except (TypeError, ValueError):
        parsed["confidence"] = 0.5

    return parsed


# ── Endpoints ──────────────────────────────────────────────────

@app.get("/health")
async def health():
    """Check if Ollama is running and llava model is available."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{OLLAMA_URL}/api/tags")
            r.raise_for_status()
            models = [m["name"] for m in r.json().get("models", [])]
            llava_ready = any(OLLAMA_MODEL in m for m in models)
            return {
                "status":       "ready" if llava_ready else "model_not_pulled",
                "ollama":       "running",
                "model":        OLLAMA_MODEL,
                "vision_model": VISION_MODEL,
                "llava_ready":  llava_ready,
                "models":       models,
            }
    except httpx.ConnectError:
        return JSONResponse(status_code=503, content={
            "status": "error",
            "ollama": "not_running",
            "detail": f"Cannot connect to Ollama at {OLLAMA_URL}. "
                      "Install from https://ollama.com/download and start it.",
        })
    except Exception as e:
        return JSONResponse(status_code=503, content={
            "status": "error",
            "detail": str(e),
        })


@app.post("/analyze")
async def analyze(
    file:         Optional[UploadFile] = File(None),
    base64_image: Optional[str]        = Form(None),
):
    """
    Analyze a product image and return structured JSON via LLaVA.
    Accepts either:
      - multipart file upload (field name: 'file')
      - base64-encoded image string (field name: 'base64_image')
    """
    data = await load_image(file, base64_image)

    try:
        b64_img = image_to_base64(data)
    except Exception as e:
        raise HTTPException(400, detail=f"Cannot decode image: {e}")

    payload = {
        "model":  OLLAMA_MODEL,
        "prompt": PRODUCT_PROMPT,
        "images": [b64_img],
        "stream": False,
    }

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(f"{OLLAMA_URL}/api/generate", json=payload)
            r.raise_for_status()
            raw_text = r.json().get("response", "")
    except httpx.ConnectError:
        raise HTTPException(503, detail=(
            f"Cannot connect to Ollama at {OLLAMA_URL}. "
            "Is Ollama running? Start it or install from https://ollama.com/download"
        ))
    except httpx.TimeoutException:
        raise HTTPException(504, detail="Ollama inference timed out (>120s)")
    except Exception as e:
        raise HTTPException(502, detail=f"Ollama error: {e}")

    try:
        result = parse_llava_response(raw_text)
    except (json.JSONDecodeError, ValueError) as e:
        return JSONResponse(status_code=200, content={
            **{k: v for k, v in RESPONSE_DEFAULTS.items()},
            "confidence": 0.1,
            "_parse_error": str(e),
            "_raw": raw_text[:500],
        })

    return result


class ClientGone(Exception):
    """The caller dropped the connection while a scan was running."""


async def ollama_generate(request: Request, payload: dict, timeout: float) -> dict:
    """POST to Ollama /api/generate. If the caller disconnects, close the Ollama
    connection (which makes Ollama stop generating) and raise ClientGone."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        task = asyncio.create_task(
            client.post(f"{OLLAMA_URL}/api/generate", json=payload))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=1.0)
                if done:
                    break
                if await request.is_disconnected():
                    raise ClientGone()
            r = task.result()
            r.raise_for_status()
            return r.json()
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


def parse_model_json(raw_text: str) -> dict:
    raw = raw_text.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\s*```$",          "", raw, flags=re.MULTILINE)
    match = re.search(r"\{.*\}", raw.strip(), re.DOTALL)
    if not match:
        raise ValueError("No JSON in model response")
    return json.loads(match.group())


@app.post("/extract-bill-ocr")
async def extract_bill_ocr(
    request:      Request,
    file:         Optional[UploadFile] = File(None),
    base64_image: Optional[str]        = Form(None),
    mode:         Optional[str]        = Form(None),
    industry:     Optional[str]        = Form(None),
):
    """
    Extract line items from a vendor/supplier bill.
    mode (optional): tesseract | qwen2.5-vl | qwen2.5-vl-3b (default: VISION_MODEL env).
    industry (optional): store industry; drops fields that do not apply to it.
    Stops the Ollama call if the caller disconnects. Returns seconds taken.
    """
    t0 = time.perf_counter()
    mode = (mode or VISION_MODEL or "tesseract").strip().lower()
    if mode not in BILL_MODES:
        raise HTTPException(400, detail=f"Unknown mode '{mode}'. Use one of: {', '.join(BILL_MODES)}")
    cfg = BILL_MODES[mode]

    def meta(**extra) -> dict:
        return {"mode": mode, "model": cfg["model"],
                "seconds": round(time.perf_counter() - t0, 1), **extra}

    def fail(body: dict) -> JSONResponse:
        m = meta()
        print(f"[extract-bill-ocr] mode={mode} FAILED seconds={m['seconds']}")
        return JSONResponse(status_code=200, content={"success": False, **BILL_DEFAULTS, **body, **m})

    data = await load_image(file, base64_image)
    ocr_text = ""
    images = None
    timings: dict = {}

    try:
        if cfg["ocr"]:
            # Tesseract path
            t = time.perf_counter()

            def run_ocr() -> str:
                pil_img = Image.open(io.BytesIO(data)).convert("RGB")
                w, h = pil_img.size
                if max(w, h) < 1500:
                    scale   = 1500 / max(w, h)
                    pil_img = pil_img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
                processed = preprocess_for_ocr(pil_img)
                return pytesseract.image_to_string(processed, lang="eng", config="--psm 6 --oem 3")

            try:
                ocr_text = (await asyncio.to_thread(run_ocr)).strip()
            except Exception as e:
                raise HTTPException(500, detail=f"OCR failed: {e}")
            timings["ocr"] = round(time.perf_counter() - t, 1)
            if not ocr_text:
                return fail({"_error": "OCR returned empty text - check image quality"})
            print(f"[extract-bill-ocr] OCR complete - {len(ocr_text)} chars in {timings['ocr']}s")
            prompt = build_bill_prompt(industry, True).replace("{ocr_text}", ocr_text)
        else:
            # Vision path - no Tesseract
            try:
                images = [image_to_base64(data)]
            except Exception as e:
                raise HTTPException(400, detail=f"Cannot decode image: {e}")
            prompt = build_bill_prompt(industry, False)

        if await request.is_disconnected():
            raise ClientGone()

        payload = {"model": cfg["model"], "prompt": prompt, "stream": False}
        if images:
            payload["images"] = images
        t = time.perf_counter()
        try:
            resp = await ollama_generate(request, payload, timeout=900)
        except httpx.ConnectError:
            raise HTTPException(503, detail=(
                f"Cannot connect to Ollama at {OLLAMA_URL}. "
                "Is Ollama running? Start it or install from https://ollama.com/download"))
        except httpx.TimeoutException:
            raise HTTPException(504, detail=f"{cfg['model']} inference timed out (>900s)")
        except httpx.HTTPStatusError as e:
            raise HTTPException(502, detail=f"Ollama error: {e.response.text[:200]}")
        timings["llm"] = round(time.perf_counter() - t, 1)
    except ClientGone:
        print(f"[extract-bill-ocr] mode={mode} CANCELLED - caller disconnected, "
              f"Ollama call stopped after {round(time.perf_counter() - t0, 1)}s")
        return JSONResponse(status_code=499, content={"success": False, "_error": "client disconnected"})

    raw_text = resp.get("response", "")
    out_tokens = resp.get("eval_count")

    try:
        parsed = refine_bill(expand_bill(parse_model_json(raw_text)), ocr_text, industry)
    except (json.JSONDecodeError, ValueError) as e:
        return fail({"_parse_error": str(e), "_raw_ocr": ocr_text[:500], "_raw_llm": raw_text[:500],
                     "output_tokens": out_tokens, "timings": timings})

    m = meta(output_tokens=out_tokens, timings=timings)
    print(f"[extract-bill-ocr] mode={mode} model={cfg['model']} seconds={m['seconds']} "
          f"output_tokens={out_tokens} timings={timings} items={len(parsed['items'])}")
    return {"success": True, "data": parsed, "raw_ocr": ocr_text or None, **m}


# ── Entrypoint ─────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("vision_server:app", host="0.0.0.0", port=8001, reload=False)
