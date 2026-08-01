"""Local web app for turning policy schedules into reviewed proposal forms."""
from __future__ import annotations

import json
import base64
import re
import shutil
import tempfile
import uuid
import zipfile
import os
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "assets" / "proposal-template.pdf"
WORK = Path(tempfile.gettempdir()) / "proposal-autofill"
WORK.mkdir(exist_ok=True)
APP_VERSION = "v3.0 - Gemini extraction with reviewed PDF filling"

# PASTE YOUR GOOGLE AI STUDIO GEMINI API KEY BETWEEN THE QUOTES BELOW.
# Keep this file private; do not put this key in the browser JavaScript.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-3.6-flash"

FIELDS = [
    ("insured_name", "Owner's full name"),
    ("insured_address", "Permanent address"),
    ("pincode", "PIN code"),
    ("mobile", "Mobile number"),
    ("email", "Email"),
    ("gstin", "GSTIN"),
    ("agency_intermediary", "Agency/Intermediary code & name"),
    ("policy_period", "Proposed policy period"),
    ("registration_number", "Registration number"),
    ("chassis_number", "Chassis number"),
    ("engine_number", "Engine number"),
    ("make", "Make"),
    ("model_variant", "Model & variant"),
    ("year_of_manufacture", "Year of manufacture"),
    ("fuel_type", "Fuel type"),
    ("colour", "Colour"),
    ("cubic_capacity", "Cubic capacity"),
    ("seating_capacity", "Seating capacity"),
    ("registration_authority", "Registration authority"),
    ("financier", "Financier"),
    ("idv", "Insured declared value (IDV)"),
    ("previous_insurer", "Previous insurer"),
    ("previous_policy_number", "Previous policy number"),
    ("compulsory_owner_driver_pa", "Compulsory Owner Driver PA (Yes if applicable, else leave blank)"),
    ("policy_number", "Policy number (printed as watermark on last page)"),
]

# Coordinates use PDF points from the lower-left corner.  The vehicle block is
# on page 1 (index 0), previous-insurance particulars are on page 2, and the
# last page (index 2) carries the policy-number watermark.
POSITIONS = {
    0: [
        ("insured_name", 24, 701, 210, 8, 8),
        ("mobile", 462, 695, 104, 7, 6.5),
        ("email", 152, 677, 84, 7, 6.5),
        ("gstin", 457, 652, 34, 7, 6.2),
        # The address has two blank rows.  Long addresses wrap onto row two.
        ("insured_address", 25, 636, 208, 18, 6.3),
        ("insured_address", 319, 636, 250, 18, 6.3),
        # PIN code starts directly after the printed Pin label in both columns.
        ("pincode", 120, 620, 67, 8, 6.3),
        ("pincode", 415, 620, 68, 8, 6.3),
        # Blank cell to the right of "Agency/Intermediary Code & Name
        # (Office Use Only)" in the top-right of the Insured Details block.
        # Kept narrow/small with a margin on all sides so it stays inside
        # the printed cell border instead of overflowing it.
        ("agency_intermediary", 500, 734, 80, 55, 5.6),
        # Row 5, "Period proposed for insurance" -- printed as before.
        ("policy_start", 374, 396, 71, 8, 6.5),
        ("policy_end", 519, 396, 49, 8, 6.2),
        # NOTE: Row 4 ("Other Insurance Details" -- previous insurer name
        # and previous policy number) is intentionally left blank per
        # instructions. Those two fields are only placed on page 2 (row 10,
        # "Previous Insurance Particulars"), never here.
        ("registration_number", 239, 371, 75, 8, 7),
        ("chassis_number", 239, 360, 75, 8, 5.6),
        ("engine_number", 496, 360, 78, 8, 5.6),
        ("make", 239, 349, 75, 8, 7),
        ("model_variant", 496, 349, 78, 8, 5.6),
        ("cubic_capacity", 239, 338, 75, 8, 6.2),
        ("fuel_type", 496, 338, 78, 8, 6.0),
        ("year_of_manufacture", 239, 327, 75, 8, 7),
        ("colour", 496, 316, 78, 8, 5.6),
        ("idv", 255, 306, 59, 8, 6.2),
        ("seating_capacity", 496, 305, 78, 8, 7),
        ("registration_authority", 239, 294, 75, 8, 4.8),
    ],
    1: [
        ("previous_insurer", 239, 544, 75, 8, 5.5),
        # This is the small right-hand value cell, not the label column.
        ("previous_policy_number", 496, 544, 78, 8, 6.2),
        # "Do You Hold Valid Driving License" Yes/No box, which is the
        # checkbox tied to Section 8, Compulsory Owner Driver PA.
        ("compulsory_owner_driver_pa", 248, 655, 20, 8, 6.5),
    ],
    2: [
        # Small watermark in the blank area of the last page, bottom-left,
        # under the New India Assurance logo.  Drawn in light gray in
        # make_proposal() below so it reads as a watermark, not a form value.
        ("policy_number", 110, 255, 150, 10, 7),
    ],
}


def flat(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def find(text: str, pattern: str) -> str:
    found = re.search(pattern, text, re.I | re.S)
    return flat(found.group(1)) if found else ""


def find_agency_intermediary(text: str) -> str:
    """Pull the agent/intermediary name and code from the Business Channel block.

    The block typically lists the Development Officer / DI code first and the
    actual agency/intermediary entry second, e.g.:
        BUSINESS CHANNEL/CPSC User:
        NAME: DI_Shamli DI_Shamli - (DI340704)
        Mrs. Pooja Choudhary - (NIAAG00173537),
        PHONE NUMBER: ...
    We want the *last* "Name - (CODE)" pair in that block, not the first.
    """
    block = find(text, r"BUSINESS CHANNEL/CPSC User:\s*(.+?)\s*PHONE NUMBER")
    if not block:
        return ""
    matches = re.findall(r"([A-Za-z][A-Za-z.\s]*?)\s*-\s*\(([A-Za-z0-9]+)\)", block)
    if not matches:
        return ""
    name, code = matches[-1]
    return flat(f"{flat(name)} / {code}")


def find_compulsory_owner_driver_pa(text: str) -> str:
    """Return 'Yes' only if a Compulsory PA Premium for Owner Driver line exists."""
    if re.search(r"Compulsory\s+PA\s+Premium\s+for\s+Owner\s+Driver", text, re.I):
        return "Yes"
    return ""


def find_email(text: str) -> str:
    """Extract the insured's email, repairing a PDF line-wrap inside the domain.

    Some policy schedules wrap the email across a line break right in the
    domain, e.g. "Email  easy.trueinsurance@gmail.\ncom" or
    "Email  naveen.panwar228@gmail\n.com" -- a plain regex grabs only the
    first line and truncates the address. If the captured value has no
    "." in its domain part, pull the next short word from the text right
    after it and glue it back on.
    """
    match = re.search(r"Email\s+([^\s]+)", text, re.I)
    if not match:
        return ""
    email = match.group(1)
    if "@" in email:
        domain = email.split("@", 1)[1]
        if "." not in domain.strip("."):
            tail = text[match.end():]
            cont = re.match(r"\s*\.?([a-zA-Z]{2,6})\b", tail)
            if cont:
                email = email.rstrip(".") + "." + cont.group(1)
    return flat(email)


def extract_policy_regex(blob: bytes, source_name: str) -> dict:
    reader = PdfReader(BytesIO(blob))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    text = re.sub(r"\.([a-z])\s+([a-z]{2,3})\b", r".\1\2", text)

    chassis_engine = find(text, r"Chassis no\./Engine Number\s+(.+?)\s+Make / Model")
    chassis_engine = chassis_engine.replace(" ", "")
    parts = [flat(x) for x in chassis_engine.split("/")]

    make_line = find(text, r"Make / Model\s+(.+?)\s+Variant:\s*([^\n]+)")
    make = model = variant = ""
    if make_line:
        make, _, model = make_line.partition("/")
        variant = find(text, r"Make / Model\s+.+?\s+Variant:\s*([^\n]+)")

    policy_period = find(text, r"Period of cover\s+(.+?)\s+Receipt Number")
    dates = re.findall(r"\b\d{2}/\d{2}/\d{4}\b", policy_period)
    mobile = find(text, r"Contact Number\s+.*?([X\d]{4,})")

    insured_address = find(text, r"Insured Address\s+(.+?)\s+Contact Number")
    pincode_match = re.search(r"\b(\d{6})\b", insured_address)
    pincode = pincode_match.group(1) if pincode_match else ""
    insured_address = re.sub(
        r"(?:\s*,?)*\b\d{6}\b\s*$", "", insured_address
    ).strip(" ,")

    record = {
        "source_name": source_name,
        "insured_name": find(text, r"Insured Name\s+(.+?)\s+Customer ID"),
        "insured_address": insured_address,
        "pincode": pincode,
        "mobile": mobile,
        "email": find_email(text),
        "gstin": find(text, r"GSTIN\s+([^\s]+)\s+POLICY DETAILS"),
        "agency_intermediary": find_agency_intermediary(text),
        "policy_number": find(text, r"Policy Number\s*:?\s*([0-9A-Za-z\/]+)"),
        "policy_period": policy_period,
        "previous_insurer": find(text, r"Previous Insurer\s+(.+?)\s+Previous Policy Number"),
        "previous_policy_number": find(text, r"Previous Policy Number\s+([^\s]+)"),
        "registration_number": find(text, r"Registration Number\s+([^\s]+)"),
        "chassis_number": (parts[0].split("~")[0] if parts else ""),
        "engine_number": (parts[-1] if len(parts) > 1 else ""),
        "make": flat(make),
        "model_variant": flat(" ".join(x for x in (model, variant) if x)),
        "year_of_manufacture": find(text, r"Year of manufacture\s+(\d{4})"),
        "fuel_type": find(text, r"Type of body / Type of Fuel\s+[^/\n]+/([^\n]+)"),
        "colour": find(text, r"Colour\s+(.+?)\s+Cubic capacity"),
        "cubic_capacity": find(text, r"Cubic capacity\(cc\)\s*/Wattage\(kW\):\s*([^\n]+)"),
        "seating_capacity": find(text, r"Seating capacity including\s*\n?Driver\s+(\d+)"),
        "registration_authority": find(text, r"Name of registration\s*\n?authority\s+([^\n]+)"),
        "financier": find(text, r"Name of the Financier\s+([^\n]+)"),
        "idv": find(text, r"Vehicle Trailer Non-Elec Acc Electrical Acc Bi-fuel/CNG/LPG kit Total Value\s+([\d,]+)"),
        "compulsory_owner_driver_pa": find_compulsory_owner_driver_pa(text),
    }
    record["policy_start"] = dates[0] if dates else ""
    record["policy_end"] = dates[1] if len(dates) > 1 else ""
    return record


GEMINI_FIELDS = [
    "insured_name", "insured_address", "pincode", "mobile", "email", "gstin",
    "agency_intermediary", "policy_number",
    "policy_period", "policy_start", "policy_end", "registration_number",
    "chassis_number", "engine_number", "make", "model_variant",
    "year_of_manufacture", "fuel_type", "colour", "cubic_capacity",
    "seating_capacity", "registration_authority", "financier", "idv",
    "previous_insurer", "previous_policy_number", "compulsory_owner_driver_pa",
]


def extract_policy_with_gemini(blob: bytes, source_name: str) -> dict:
    """Extract one policy schedule with Gemini; the browser never receives the API key."""
    if len(blob) > 15 * 1024 * 1024:
        raise ValueError("This PDF is over the 15 MB limit configured for inline Gemini extraction.")

    fields = ", ".join(GEMINI_FIELDS)
    prompt = f'''Read this Indian motor-insurance policy schedule. Return ONLY one valid JSON object.
Use exactly these keys: {fields}.
Every value must be a string. Use an empty string when a value is unavailable or uncertain.
Rules: extract the insured/proposer's details, not the insurer/agent/branch details; preserve
registration, chassis, engine and policy numbers exactly; put only the six-digit postal code in
pincode and exclude it from insured_address; do not invent values; policy_start and policy_end
must use DD/MM/YYYY where dates are available. The schedule contains several email addresses
(insured, claim contact office, business channel agent) -- email must be the one printed in the
"INSURED DETAILS" table specifically, next to the insured's own name and address, not the claim
contact or agent email; if that email wraps across two lines in the layout, join it back into one
address rather than truncating it. mobile must come from "Contact Number" in the same INSURED
DETAILS table; if it is masked with X characters (e.g. XXXXXX9706), return it exactly as
printed, including the X characters -- do not blank it and do not try to guess the real digits. policy_number is the top-level "Policy Number" printed near the top of page 1 (not the
receipt number or previous policy number). For agency_intermediary, look at the "BUSINESS
CHANNEL/CPSC User" block in the middle column of page 1: it usually lists a Development
Officer/DI code first and then the actual agent or intermediary as "Name - (CODE)"; return that
second name and code formatted as "Name / CODE" (use an empty string if no such agent entry
exists). For compulsory_owner_driver_pa, return "Yes" only if the schedule's premium/liability
section explicitly shows a line item called "Compulsory PA Premium for Owner Driver" with a
non-zero amount; otherwise return an empty string (never write "No"). This is an extraction
task only.'''

    payload = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(blob).decode("ascii"),
            }},
        ]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(2):
        try:
            with urlopen(request, timeout=90) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ValueError(f"Gemini API error ({exc.code}): {detail[:400]}") from exc
        except URLError as exc:
            raise ValueError(f"Could not connect to Gemini: {exc.reason}") from exc
        except (ConnectionError, OSError, TimeoutError) as exc:
            # Covers WinError 10054 (connection forcibly closed) and similar
            # transient network drops that aren't a URLError subclass.
            if attempt == 0:
                continue
            raise ValueError(
                f"Connection to Gemini was interrupted ({exc}). This is usually a "
                "temporary network hiccup -- try again."
            ) from exc

    try:
        response_text = result["candidates"][0]["content"]["parts"][0]["text"]
        extracted = json.loads(response_text)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Gemini did not return usable JSON for this policy schedule.") from exc

    if not isinstance(extracted, dict):
        raise ValueError("Gemini returned an invalid extraction result.")

    record = {"source_name": source_name}
    for field in GEMINI_FIELDS:
        record[field] = flat(str(extracted.get(field, "")))

    # Ensure a model that includes the PIN in the address does not duplicate it.
    if not record["pincode"]:
        match = re.search(r"\b(\d{6})\b", record["insured_address"])
        record["pincode"] = match.group(1) if match else ""
    if record["pincode"]:
        record["insured_address"] = re.sub(
            rf"(?:\s*,?)*\b{re.escape(record['pincode'])}\b\s*$", "", record["insured_address"]
        ).strip(" ,")

    # Guard against the model writing "No" -- the form should stay blank
    # rather than show a negative for this field.
    if record.get("compulsory_owner_driver_pa", "").strip().lower() != "yes":
        record["compulsory_owner_driver_pa"] = ""
    return record


def extract_policy(blob: bytes, source_name: str) -> dict:
    """Use Gemini when configured; retain the offline parser until a key is added."""
    if GEMINI_API_KEY.strip():
        return extract_policy_with_gemini(blob, source_name)
    return extract_policy_regex(blob, source_name)


def draw_value(c: canvas.Canvas, value: str, x: float, y: float,
               width: float, height: float, size: float,
               align: str = "left") -> None:
    value = flat(str(value))
    if not value:
        return

    font = size

    def wrap(text: str, font_size: float) -> list[str]:
        words, lines, line = text.split(), [], ""
        for word in words:
            candidate = f"{line} {word}".strip()
            if line and c.stringWidth(candidate, "Helvetica", font_size) > width:
                lines.append(line)
                line = word
            else:
                line = candidate
        return lines + ([line] if line else [])

    lines = wrap(value, font)
    while (len(lines) > max(1, int(height // (font + 1))) or
           any(c.stringWidth(item, "Helvetica", font) > width for item in lines)) and font > 3.6:
        font -= 0.3
        lines = wrap(value, font)

    c.setFont("Helvetica", font)
    max_lines = max(1, int(height // (font + 1)))
    for row, item in enumerate(lines[:max_lines]):
        line_y = y - row * (font + 1)
        if align == "center":
            c.drawCentredString(x + width / 2, line_y, item)
        else:
            c.drawString(x, line_y, item)


def make_proposal(record: dict, path: Path) -> None:
    path = Path(path)
    reader = PdfReader(str(TEMPLATE))
    writer = PdfWriter()
    for page_number, page in enumerate(reader.pages):
        placements = POSITIONS.get(page_number, [])
        if not placements:
            writer.add_page(page)
            continue

        overlay = BytesIO()
        width, height = float(page.mediabox.width), float(page.mediabox.height)
        c = canvas.Canvas(overlay, pagesize=(width, height))
        for field, x, y, field_width, field_height, size in placements:
            if field == "previous_policy_number":
                value = flat(str(record.get(field, "")))
                if not value:
                    continue
                font = size
                while c.stringWidth(value, "Helvetica", font) > field_width and font > 4.0:
                    font -= 0.2
                c.setFont("Helvetica", font)
                c.drawString(x, y, value)
            elif field == "policy_number":
                # Draw as a light-gray watermark rather than a normal form value.
                c.setFillColorRGB(0.6, 0.6, 0.6)
                draw_value(
                    c, record.get(field, ""), x, y,
                    field_width, field_height, size,
                    align="left",
                )
                c.setFillColorRGB(0, 0, 0)
            else:
                draw_value(
                    c, record.get(field, ""), x, y,
                    field_width, field_height, size,
                    align="center" if field == "mobile" else "left",
                )
        c.save()
        overlay.seek(0)
        page.merge_page(PdfReader(overlay).pages[0])
        writer.add_page(page)

    with path.open("wb") as handle:
        writer.write(handle)


INDEX = r'''<!doctype html><html><head><meta charset="utf-8"><title>Proposal AutoFill</title>
<style>body{font:15px system-ui;background:#f5f7fb;color:#162033;margin:0}main{max-width:1100px;margin:auto;padding:38px 20px}h1{margin:0 0 8px}.sub{color:#526078;max-width:780px}section{background:#fff;border:1px solid #e0e6f0;border-radius:12px;padding:20px;margin:22px 0}input{box-sizing:border-box;width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:6px}button{background:#0f4c81;color:#fff;border:0;border-radius:7px;padding:10px 15px;font-weight:650;cursor:pointer}button:disabled{opacity:.5}.person{border-top:1px solid #e5eaf2;margin-top:18px;padding-top:16px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}label{font-size:12px;color:#46546b;display:block}small{display:block;color:#68768b;margin-top:4px}.notice{background:#fff5db;padding:12px;border-radius:8px;color:#704d00}.hidden{display:none}
.spinner-wrap{display:none;align-items:center;gap:12px;margin-top:12px}
.spinner-wrap.active{display:flex}
.spinner{width:46px;height:46px;border-radius:50%;background:conic-gradient(#0f4c81 var(--pct,0%),#e0e6f0 0);display:flex;align-items:center;justify-content:center;position:relative;flex:none}
.spinner::before{content:'';position:absolute;width:36px;height:36px;border-radius:50%;background:#fff}
.spinner span{position:relative;font-size:11px;font-weight:700;color:#0f4c81}
.spinner-label{color:#46546b;font-size:13px}
</style></head><body><main>
<h1>Hello, Varshank!Your Personal Proposal AutoFill<small></small></h1><p class="sub">Upload one New India Assurance policy schedules, review each extracted record, then download completed proposal forms.</p>
<section><form id="upload"><label>Policy schedule PDFs<input id="files" type="file" accept="application/pdf" multiple required></label><small>Digital PDFs are supported. Scan-only PDFs need manual completion for fields that cannot be read.</small><p><button>Extract details</button></p></form><div id="status"></div><div id="spinnerWrap" class="spinner-wrap"><div class="spinner" id="spinnerCircle"><span id="spinnerPct">0%</span></div><span class="spinner-label" id="spinnerLabel">Extracting details, please wait...</span></div></section>
<section id="review" class="hidden"><h2>Review before generating</h2><p class="notice">Please verify all fields. This tool copies data from the policy schedule; it does not select checkboxes, add signatures, or submit forms to the insurer.</p><div id="cards"></div><p><button id="generate">Generate proposal PDFs</button></p></section>
<script>let records=[];const fields=%FIELDS%;const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function startSpinner(){
  let pct=0;
  spinnerWrap.classList.add('active');
  spinnerCircle.style.setProperty('--pct','0%');
  spinnerPct.textContent='0%';
  return setInterval(()=>{
    if(pct<90){
      pct+=Math.random()*7+1;
      if(pct>90)pct=90;
      spinnerCircle.style.setProperty('--pct',pct+'%');
      spinnerPct.textContent=Math.round(pct)+'%';
    }
  },250);
}
function finishSpinner(){
  spinnerCircle.style.setProperty('--pct','100%');
  spinnerPct.textContent='100%';
  setTimeout(()=>spinnerWrap.classList.remove('active'),350);
}

document.querySelector('#upload').onsubmit=async e=>{
  e.preventDefault();
  let fd=new FormData();
  for(const f of files.files)fd.append('files',f);
  status.textContent='';
  let timer=startSpinner();
  try{
    let r=await fetch('/extract',{method:'POST',body:fd});
    let d=await r.json();
    clearInterval(timer);
    finishSpinner();
    if(!r.ok){status.textContent=d.error||'Unable to read PDF.';return}
    records=d.records;
    cards.innerHTML=records.map((p,i)=>`<div class="person"><h3>${esc(p.source_name)}</h3><div class="grid">${fields.map(([k,l])=>`<label>${l}<input data-person="${i}" data-key="${k}" value="${esc(p[k])}"></label>`).join('')}</div></div>`).join('');
    review.classList.remove('hidden');
    status.textContent=`${records.length} record(s) extracted.`;
  }catch(err){
    clearInterval(timer);
    spinnerWrap.classList.remove('active');
    status.textContent='Network error: '+err.message;
  }
};

generate.onclick=async()=>{document.querySelectorAll('input[data-person]').forEach(x=>records[x.dataset.person][x.dataset.key]=x.value);generate.disabled=true;generate.textContent='Generating...';let r=await fetch('/generate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({records})});if(!r.ok){alert((await r.json()).error||'Could not generate files');generate.disabled=false;generate.textContent='Generate proposal PDFs';return}let a=document.createElement('a');a.href=URL.createObjectURL(await r.blob());a.download='completed-proposals.zip';a.click();generate.disabled=false;generate.textContent='Generate proposal PDFs'};</script></main></body></html>'''.replace("%FIELDS%", json.dumps(FIELDS))


def parse_multipart(handler: BaseHTTPRequestHandler) -> list[tuple[str, bytes]]:
    length = int(handler.headers.get("Content-Length", "0"))
    body = handler.rfile.read(length)
    message = BytesParser(policy=policy.default).parsebytes(
        ("Content-Type: " + handler.headers["Content-Type"] + "\r\n\r\n").encode() + body
    )
    return [
        (part.get_filename() or "policy.pdf", part.get_payload(decode=True) or b"")
        for part in message.iter_attachments()
    ]


class App(BaseHTTPRequestHandler):
    def send_json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if urlparse(self.path).path != "/":
            self.send_error(404)
            return
        data = INDEX.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            if self.path == "/extract":
                parts = parse_multipart(self)
                if not parts:
                    raise ValueError("Choose at least one PDF.")
                self.send_json(200, {"records": [extract_policy(blob, name) for name, blob in parts]})
                return

            if self.path == "/generate":
                length = int(self.headers.get("Content-Length", "0"))
                records = json.loads(self.rfile.read(length))["records"]
                if not records:
                    raise ValueError("No records to generate.")
                job = WORK / uuid.uuid4().hex
                job.mkdir()
                for i, record in enumerate(records, 1):
                    safe_name = re.sub(
                        r"[^A-Za-z0-9_-]+", "_", record.get("insured_name") or f"person_{i}"
                    ).strip("_")
                    make_proposal(record, job / f"proposal_{i}_{safe_name}.pdf")

                archive = BytesIO()
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
                    for pdf in job.glob("*.pdf"):
                        z.write(pdf, pdf.name)
                shutil.rmtree(job)
                data = archive.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", "attachment; filename=completed-proposals.zip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(404)
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def log_message(self, fmt, *args):
        print(fmt % args)


if __name__ == "__main__":
    if not TEMPLATE.exists():
        raise SystemExit("Missing assets/proposal-template.pdf")
    print("Open http://127.0.0.1:8728")
    port = int(os.environ.get("PORT", 8720))
    ThreadingHTTPServer(("0.0.0.0", port), App).serve_forever()

print("\nMade with ❤️ By Arpit")