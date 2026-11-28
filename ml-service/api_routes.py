import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import BaseModel

from audio_detector import score_voice_audio
from scorer import get_risk_level, score_message

router = APIRouter(prefix="/api")

# ---------------------------------------------------------------------------
# Optional MongoDB connection (falls back to thread-safe memory store if unset)
# ---------------------------------------------------------------------------
_mongo_db = None
_mongo_attempted = False
_mongo_lock = threading.Lock()
_memory_reports: dict[tuple[str, str], dict] = {}
_rate_limit_hits: dict[str, list[float]] = {}
_ocr_engine = None
_ocr_lock = threading.Lock()


def get_db():
    """Return connected MongoDB database if MONGODB_URI is configured, else None."""
    global _mongo_db, _mongo_attempted
    uri = os.environ.get("MONGODB_URI", "").strip()
    if not uri:
        return None
    if _mongo_db is not None:
        return _mongo_db
    with _mongo_lock:
        if _mongo_db is not None:
            return _mongo_db
        if _mongo_attempted:
            return None
        _mongo_attempted = True
        try:
            from pymongo import MongoClient

            client = MongoClient(uri, serverSelectionTimeoutMS=4000)
            client.admin.command("ping")
            _mongo_db = client["rakshashield"]
        except Exception as exc:
            print(f"MongoDB unavailable in ml-service, using fallback store: {exc}")
            _mongo_db = None
    return _mongo_db


def log_check(check_type: str, input_snippet: str, risk_level: str, reasons: list[str]) -> None:
    """Best-effort audit log write to MongoDB checklogs collection."""
    db = get_db()
    if db is None:
        return
    try:
        db["checklogs"].insert_one(
            {
                "checkType": check_type,
                "inputSnippet": (input_snippet or "")[:200],
                "riskLevel": risk_level,
                "reasons": reasons,
                "createdAt": datetime.now(timezone.utc),
            }
        )
    except Exception as exc:
        print(f"Failed to log check ({check_type}): {exc}")


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def extract_text_from_image_bytes(content: bytes, filename: str = "image.png") -> tuple[str, float]:
    """Zero-bloat OCR helper that fits comfortably inside Render's 512MB RAM limit.

    Uses local tesseract CLI if installed on PATH, otherwise falls back to
    lightweight HTTPS OCR API so no heavy ONNX/OpenCV models consume server RAM.
    """
    tesseract_bin = shutil.which("tesseract")
    if tesseract_bin:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            pil_img = Image.open(io.BytesIO(content)).convert("RGB")
            if max(pil_img.size) > 1280:
                pil_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
            pil_img.save(tmp_path, format="PNG")
            proc = subprocess.run(
                [tesseract_bin, tmp_path, "stdout", "-l", "eng"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), 85.0
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    # Lightweight HTTP OCR fallback (0 MB server RAM overhead)
    pil_img = Image.open(io.BytesIO(content)).convert("RGB")
    if max(pil_img.size) > 1280:
        pil_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    png_buf = io.BytesIO()
    pil_img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    api_key = os.environ.get("OCR_SPACE_API_KEY", "helloworld")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            "https://api.ocr.space/parse/image",
            data={"apikey": api_key, "language": "eng", "OCREngine": "2"},
            files={"file": (filename or "screenshot.png", png_bytes, "image/png")},
        )
        if resp.status_code == 200:
            data = resp.json()
            parsed = data.get("ParsedResults") or []
            if parsed:
                txt = (parsed[0].get("ParsedText") or "").strip()
                if txt:
                    return txt, 85.0
    return "", 0.0


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
@router.get("/health")
def api_health_check():
    return {"status": "ok", "service": "rakshaShield-api"}


# ---------------------------------------------------------------------------
# 01: Check Message & OCR
# ---------------------------------------------------------------------------
class CheckMessageBody(BaseModel):
    text: Optional[str] = None


@router.post("/check-message")
def api_check_message(body: CheckMessageBody):
    text = (body.text or "").strip()
    if not text:
        return JSONResponse(status_code=400, content={"error": "Text is required"})

    result = score_message(text)
    score = result["score"]
    reasons = result["reasons"]
    risk_level = get_risk_level(score)

    log_check("message", text, risk_level, reasons)
    return {"riskLevel": risk_level, "score": score, "reasons": reasons}


@router.post("/check-message/ocr")
async def api_check_message_ocr(image: Optional[UploadFile] = File(None)):
    if image is None:
        return JSONResponse(status_code=400, content={"error": "Image file is required"})

    content = await image.read()
    if not content:
        return JSONResponse(status_code=400, content={"error": "Image file is required"})
    if len(content) > 10 * 1024 * 1024:
        return JSONResponse(status_code=400, content={"error": "Image exceeds 10MB limit"})

    try:
        pil_img = Image.open(io.BytesIO(content)).convert("RGB")
        if max(pil_img.size) > 1280:
            pil_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"error": "Could not read image file. Please upload a valid PNG, JPG, or WEBP."},
        )

    try:
        extracted_text, confidence = await extract_text_from_image_bytes(
            content, filename=image.filename or "screenshot.png"
        )
    except Exception as exc:
        print(f"OCR processing error: {exc}")
        return JSONResponse(status_code=500, content={"error": "Failed to process image OCR"})

    if not extracted_text:
        return {
            "riskLevel": "low",
            "score": 0,
            "reasons": ["Could not extract readable text from the image"],
            "extractedText": "",
            "ocrConfidence": confidence,
        }

    result = score_message(extracted_text)
    score = result["score"]
    reasons = result["reasons"]
    risk_level = get_risk_level(score)

    log_check("message", extracted_text, risk_level, reasons)
    return {
        "riskLevel": risk_level,
        "score": score,
        "reasons": reasons,
        "extractedText": extracted_text,
        "ocrConfidence": confidence,
    }


# ---------------------------------------------------------------------------
# 02: Audit Link / Domain
# ---------------------------------------------------------------------------
KNOWN_DOMAINS = [
    "tata.com", "flipkart.com", "paytm.com", "razorpay.com", "phonepe.com",
    "amazon.in", "myntra.com", "zomato.com", "swiggy.com", "ola.com",
    "uber.com", "hdfc.com", "icici.com", "sbi.co.in", "axisbank.com",
    "kotak.com", "bajaj.com", "reliance.com", "infosys.com", "wipro.com",
    "tcs.com", "google.com", "microsoft.com", "apple.com", "facebook.com",
    "instagram.com", "whatsapp.com", "telegram.org", "linkedin.com",
    "naukri.com", "indeed.com", "internshala.com", "upwork.com",
]

SUSPICIOUS_TLDS = (
    ".xyz", ".top", ".click", ".buzz", ".gq", ".tk", ".ml", ".cf", ".ga",
    ".work", ".rest", ".fit", ".icu", ".cam", ".monster", ".surf",
)


def levenshtein(a: str, b: str) -> int:
    m, n = len(a), len(b)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            cur = dp[j]
            if a[i - 1] == b[j - 1]:
                dp[j] = prev
            else:
                dp[j] = 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return dp[n]


def extract_domain(url_string: str) -> Optional[str]:
    if not url_string or not isinstance(url_string, str):
        return None
    clean = url_string.strip().lower().strip("<\"'()> ")
    if not clean:
        return None
    if not clean.startswith("http://") and not clean.startswith("https://"):
        clean = "https://" + clean

    try:
        parsed = urlparse(clean)
        host = (parsed.hostname or "").removeprefix("www.").strip()
        if host and "." in host:
            return host
    except Exception:
        pass

    match = re.search(r"(?:https?://)?(?:www\.)?([a-z0-9][a-z0-9-]*\.[a-z0-9.-]+)", clean, re.I)
    return match.group(1).lower() if match else None


def check_typosquatting(domain: str) -> Optional[str]:
    domain_base = domain.split(".")[0]
    for known in KNOWN_DOMAINS:
        if domain == known:
            return None
        known_base = known.split(".")[0]
        dist = levenshtein(domain_base, known_base)
        if 0 < dist <= 2:
            return known
    return None


async def get_domain_age_days(domain: str) -> Optional[int]:
    if not domain or "." not in domain:
        return None
    try:
        async with httpx.AsyncClient(timeout=4.5, follow_redirects=True) as client:
            res = await client.get(
                f"https://rdap.org/domain/{domain}",
                headers={"Accept": "application/rdap+json, application/json"},
            )
            if 200 <= res.status_code < 400:
                events = res.json().get("events") or []
                for ev in events:
                    if ev.get("eventAction") in ("registration", "transfer") and ev.get("eventDate"):
                        raw_dt = ev["eventDate"].replace("Z", "+00:00")
                        created = datetime.fromisoformat(raw_dt)
                        if created.tzinfo is None:
                            created = created.replace(tzinfo=timezone.utc)
                        age_days = (datetime.now(timezone.utc) - created).days
                        return max(0, age_days)
    except Exception:
        pass
    return None


def find_report(report_type: str, value: str) -> Optional[dict]:
    db = get_db()
    if db is not None:
        try:
            return db["scamreports"].find_one({"type": report_type, "value": value})
        except Exception as exc:
            print(f"ScamReport lookup failed: {exc}")
    with _mongo_lock:
        return _memory_reports.get((report_type, value))


class CheckLinkBody(BaseModel):
    url: Optional[str] = None


@router.post("/check-link")
async def api_check_link(body: CheckLinkBody):
    raw_url = (body.url or "").strip()
    if not raw_url:
        return JSONResponse(status_code=400, content={"error": "URL is required"})

    domain = extract_domain(raw_url)
    if not domain:
        return JSONResponse(
            status_code=400,
            content={
                "error": "Invalid domain format. Please enter a valid URL or domain (e.g. flipkart-offer.xyz or https://example.com)"
            },
        )

    score = 0
    reasons: list[str] = []

    domain_age_days = await get_domain_age_days(domain)
    if domain_age_days is not None:
        if domain_age_days < 30:
            score += 30
            plural = "" if domain_age_days == 1 else "s"
            reasons.append(
                f"Domain registered only {domain_age_days} day{plural} ago — very new domains are often used for scams"
            )
        elif domain_age_days < 90:
            score += 15
            reasons.append(f"Domain registered {domain_age_days} days ago — relatively new")
    else:
        reasons.append("Could not determine domain age — WHOIS/RDAP data unavailable")

    typosquat_match = check_typosquatting(domain)
    if typosquat_match:
        score += 35
        reasons.append(f"Domain closely mimics '{typosquat_match}' — possible typosquatting")

    if any(domain.endswith(tld) for tld in SUSPICIOUS_TLDS):
        score += 15
        reasons.append("Uses a TLD commonly associated with scam or disposable websites")

    report = find_report("domain", domain)
    if report:
        count = int(report.get("reportCount", 1))
        score += 25
        plural = "" if count == 1 else "s"
        reasons.append(f"This domain was reported {count} time{plural} by other users")

    score = min(score, 100)
    risk_level = get_risk_level(score)

    if not reasons:
        reasons.append("No suspicious patterns detected — always verify independently")

    log_check("link", raw_url, risk_level, reasons)
    return {
        "riskLevel": risk_level,
        "score": score,
        "reasons": reasons,
        "domainAgeDays": domain_age_days,
    }


# ---------------------------------------------------------------------------
# 03: Check UPI & QR Scanner
# ---------------------------------------------------------------------------
def extract_upi_id(value: str) -> str:
    trimmed = value.strip()
    if trimmed.lower().startswith("upi://"):
        try:
            parsed = urlparse(trimmed)
            pa_values = parse_qs(parsed.query).get("pa")
            if pa_values and pa_values[0]:
                return pa_values[0].strip().lower()
        except Exception:
            pass
    return trimmed.lower()


def assess_upi_risk(upi_id: str) -> dict:
    risk_level = "low"
    report_count = 0
    reasons = [
        "No prior reports found — this does not guarantee safety, only that no one has flagged it yet."
    ]

    report = find_report("upi", upi_id)
    if report:
        report_count = int(report.get("reportCount", 1))
        if report_count >= 4:
            risk_level = "high"
        elif report_count >= 2:
            risk_level = "medium"
        else:
            risk_level = "low"

        if report_count == 1:
            reasons = ["1 report on file — worth caution but not yet a strong signal"]
        else:
            reasons = [f"Reported {report_count} times by distinct users"]

        rep_reasons = report.get("reasons") or []
        if rep_reasons:
            unique_reasons = list(dict.fromkeys(rep_reasons))[:3]
            reasons.append(f"Community reports mention: {'; '.join(unique_reasons)}")

    log_check("upi", upi_id, risk_level, reasons)
    return {"riskLevel": risk_level, "reportCount": report_count, "reasons": reasons}


class CheckUPIBody(BaseModel):
    value: Optional[str] = None


@router.post("/check-upi")
def api_check_upi(body: CheckUPIBody):
    val = (body.value or "").strip()
    if not val:
        return JSONResponse(status_code=400, content={"error": "UPI ID or payment link is required"})

    upi_id = extract_upi_id(val)
    if "@" not in upi_id:
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid UPI ID format. Expected format: name@bank"},
        )

    return assess_upi_risk(upi_id)


@router.post("/check-upi/qr")
async def api_check_upi_qr(image: Optional[UploadFile] = File(None)):
    if image is None:
        return JSONResponse(status_code=400, content={"error": "Image file is required"})

    content = await image.read()
    if not content:
        return JSONResponse(status_code=400, content={"error": "Image file is required"})

    try:
        pil_img = Image.open(io.BytesIO(content)).convert("RGB")
        if max(pil_img.size) > 1280:
            pil_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"error": "Could not read image file. Please upload a clear PNG or JPG."},
        )

    try:
        import zxingcpp

        barcodes = zxingcpp.read_barcodes(pil_img)
        raw_qr = next((b.text for b in barcodes if getattr(b, "text", None)), None)
    except Exception as exc:
        print(f"QR decode error: {exc}")
        return JSONResponse(status_code=500, content={"error": "Failed to process QR code image"})

    if not raw_qr:
        return JSONResponse(
            status_code=400,
            content={"error": "No valid UPI QR code detected in this image."},
        )

    upi_id = extract_upi_id(raw_qr)
    if "@" not in upi_id:
        return JSONResponse(
            status_code=400,
            content={
                "error": "No valid UPI QR code detected in this image.",
                "rawQrContent": raw_qr,
                "detail": "QR code was read but does not contain a valid UPI payment address (pa= parameter).",
            },
        )

    result = assess_upi_risk(upi_id)
    return {**result, "decodedUpiId": upi_id, "rawQrContent": raw_qr}


# ---------------------------------------------------------------------------
# 04: Voice Deepfake Audit
# ---------------------------------------------------------------------------
@router.post("/check-voice")
async def api_check_voice(audio: Optional[UploadFile] = File(None)):
    if audio is None:
        return JSONResponse(
            status_code=400,
            content={"error": "Audio file is required (supports .mp3, .wav, .ogg, .opus, .m4a)"},
        )

    content = await audio.read()
    if not content:
        return JSONResponse(
            status_code=400,
            content={"error": "Audio file is required (supports .mp3, .wav, .ogg, .opus, .m4a)"},
        )
    if len(content) > 25 * 1024 * 1024:
        return JSONResponse(status_code=400, content={"error": "Audio file exceeds 25MB limit"})

    filename = audio.filename or "sample_voice.wav"
    try:
        result = score_voice_audio(content, filename=filename)
    except Exception as exc:
        print(f"Voice analysis error: {exc}")
        return JSONResponse(status_code=500, content={"error": f"Audio analysis error: {exc}"})

    log_check(
        "voice",
        f"Audio clip: {filename} ({len(content) / 1024:.1f} KB)",
        result["riskLevel"],
        result["reasons"],
    )

    return {
        "riskLevel": result["riskLevel"],
        "score": result["score"],
        "reasons": result["reasons"],
        "modelConfidence": result["modelConfidence"],
        "label": result["label"],
        "filename": filename,
        "fileSizeBytes": len(content),
    }


# ---------------------------------------------------------------------------
# 05: Community Scam Report (with 5/hr/IP rate limit + IP SHA-256 dedup)
# ---------------------------------------------------------------------------
class ReportScamBody(BaseModel):
    type: Optional[str] = None
    value: Optional[str] = None
    reason: Optional[str] = None


@router.post("/report-scam")
def api_report_scam(body: ReportScamBody, request: Request):
    client_ip = get_client_ip(request)
    now_ts = time.time()
    window_start = now_ts - 3600

    with _mongo_lock:
        hits = [t for t in _rate_limit_hits.get(client_ip, []) if t > window_start]
        if len(hits) >= 5:
            _rate_limit_hits[client_ip] = hits
            return JSONResponse(
                status_code=429,
                content={"error": "Too many reports from this device. Try again later."},
            )
        hits.append(now_ts)
        _rate_limit_hits[client_ip] = hits

    report_type = (body.type or "").strip()
    valid_types = ("upi", "domain", "phone")
    if report_type not in valid_types:
        return JSONResponse(
            status_code=400,
            content={"error": f"Type must be one of: {', '.join(valid_types)}"},
        )

    raw_val = (body.value or "").strip()
    if not raw_val:
        return JSONResponse(status_code=400, content={"error": "Value is required"})

    normalized_val = raw_val.lower()
    if report_type == "upi":
        normalized_val = extract_upi_id(normalized_val)
    elif report_type == "domain":
        normalized_val = extract_domain(normalized_val) or normalized_val

    reporter_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()
    reason_text = (body.reason or "").strip()

    db = get_db()
    if db is not None:
        try:
            coll = db["scamreports"]
            existing = coll.find_one({"type": report_type, "value": normalized_val})
            if existing and reporter_hash in (existing.get("reporterHashes") or []):
                return {
                    "message": "Report submitted successfully. Thank you for helping keep others safe.",
                    "reportCount": int(existing.get("reportCount", 1)),
                }

            update_doc: dict = {
                "$inc": {"reportCount": 1},
                "$set": {"lastReportedAt": datetime.now(timezone.utc)},
                "$addToSet": {"reporterHashes": reporter_hash},
                "$setOnInsert": {
                    "type": report_type,
                    "value": normalized_val,
                    "createdAt": datetime.now(timezone.utc),
                },
            }
            if reason_text:
                update_doc["$push"] = {"reasons": reason_text}

            from pymongo import ReturnDocument

            updated = coll.find_one_and_update(
                {"type": report_type, "value": normalized_val},
                update_doc,
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            return {
                "message": "Report submitted successfully. Thank you for helping keep others safe.",
                "reportCount": int(updated.get("reportCount", 1)),
            }
        except Exception as exc:
            print(f"MongoDB report-scam error, falling back to memory store: {exc}")

    # Fallback store when MONGODB_URI is not configured on this service
    with _mongo_lock:
        key = (report_type, normalized_val)
        entry = _memory_reports.get(key)
        if entry is None:
            entry = {
                "type": report_type,
                "value": normalized_val,
                "reportCount": 1,
                "reasons": [reason_text] if reason_text else [],
                "reporterHashes": [reporter_hash],
            }
            _memory_reports[key] = entry
        elif reporter_hash not in entry["reporterHashes"]:
            entry["reportCount"] += 1
            entry["reporterHashes"].append(reporter_hash)
            if reason_text:
                entry["reasons"].append(reason_text)

        return {
            "message": "Report submitted successfully. Thank you for helping keep others safe.",
            "reportCount": entry["reportCount"],
        }
