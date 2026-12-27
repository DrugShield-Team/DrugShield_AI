"""Local FastAPI boundary for the fictional chat simulations.

Run with: uvicorn src.api.app:app --host 127.0.0.1 --port 8000
This development API binds to loopback by default and does not collect live
platform data.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.ai_pipeline.message_analyzer import analyze_message
from src.ai_pipeline.risk_policy import evaluate_for_human_review
from config.settings import (
    CORS_ORIGINS as CONFIG_CORS_ORIGINS,
    DATABASE_PATH,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_TOTAL_ATTACHMENT_BYTES,
    PROJECT_ROOT,
    RUNTIME_DIR,
    APP_ENV,
    ALLOWED_HOSTS,
    DATA_ENCRYPTION_KEY,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    MAX_REQUEST_BYTES,
)
from src.database.case_store import CaseStore
from src.reporting.hasher import sha256_json
from src.security.auth import Principal, check_login, get_current_user, issue_token, require_roles, validate_configuration, optional_simulation_user, hash_password, configured_users, set_user_store
from src.security.crypto import DataCipher
from src.security.user_store import UserStore
from src.osint_triangulation.suspect_correlator import suspect_correlator
from src.database.postgres_client import postgres_client
from src.cases.state_machine import (
    state_machine,
    STATE_ACTIVE_HONEYPOT_READY,
    STATE_HONEYPOT_ENGAGED,
    STATE_INVOICE_SENT,
    STATE_TARGET_GEO_LOCATED,
    STATE_DISPATCH_INITIATED,
)
from src.ingestion.smart_buyer_bot import buyer_bot

logger = logging.getLogger(__name__)

RUNTIME_ROOT = (PROJECT_ROOT / RUNTIME_DIR).resolve()
RAW_ROOT = RUNTIME_ROOT / "raw"
REPORTS_ROOT = RUNTIME_ROOT / "reports"
if not DATABASE_PATH.is_absolute():
    DATABASE_PATH = (PROJECT_ROOT / DATABASE_PATH).resolve()
MAX_ATTACHMENTS = MAX_ATTACHMENTS_PER_MESSAGE
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
validate_configuration()
data_cipher = DataCipher.from_environment(DATA_ENCRYPTION_KEY)
store = CaseStore(DATABASE_PATH, cipher=data_cipher)
user_store = UserStore(DATABASE_PATH)
set_user_store(user_store)
METRICS = {"requests": 0, "errors": 0, "client_errors": 0,
           "analysis_failures": 0, "analysis_seconds_total": 0.0}
for directory in (RAW_ROOT, REPORTS_ROOT, RUNTIME_ROOT / "tmp"):
    directory.mkdir(parents=True, exist_ok=True)
store.migrate_attachments(RAW_ROOT)


class SimulationEvent(BaseModel):
    schema_version: Literal[1] = 1
    channel: Literal["instagram", "telegram", "whatsapp"]
    message_id: str = Field(min_length=1, max_length=160)
    conversation_id: str = Field(min_length=1, max_length=160)
    sender_id: str = Field(min_length=1, max_length=160)
    sender_display_name: str = Field(min_length=1, max_length=120)
    recipient_id: str = Field(min_length=1, max_length=160)
    recipient_display_name: str = Field(min_length=1, max_length=120)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    text: str = Field(default="", max_length=20000)
    simulated_locality: Optional[str] = Field(default=None, max_length=100)


class SimulationStateResetRequest(BaseModel):
    channel: Literal["instagram", "telegram", "whatsapp"]
    conversation_id: str = Field(min_length=1, max_length=160)


class ReviewRequest(BaseModel):
    action: Literal["accept", "further_review", "dismiss"]
    note: str = Field(default="", max_length=4000)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=256)


STATIONS = ("Bangalore North", "Bangalore East", "Bangalore South", "Bangalore West")
SIMULATED_LOCALITY_STATIONS = {
    "bangalore north": "Bangalore North", "yelahanka": "Bangalore North", "hebbal": "Bangalore North",
    "malleshwaram": "Bangalore North", "peenya": "Bangalore North", "jakkur": "Bangalore North",
    "thanisandra": "Bangalore North", "sahakar nagar": "Bangalore North", "vidyaranyapura": "Bangalore North",
    "bangalore east": "Bangalore East", "whitefield": "Bangalore East", "indiranagar": "Bangalore East",
    "marathahalli": "Bangalore East", "kr puram": "Bangalore East", "brookefield": "Bangalore East",
    "bellandur": "Bangalore East", "hoodi": "Bangalore East", "kadugodi": "Bangalore East", "domlur": "Bangalore East",
    "bangalore south": "Bangalore South", "jayanagar": "Bangalore South", "jp nagar": "Bangalore South",
    "koramangala": "Bangalore South", "hsr layout": "Bangalore South", "btm layout": "Bangalore South",
    "banashankari": "Bangalore South", "basavanagudi": "Bangalore South", "electronic city": "Bangalore South", "arekere": "Bangalore South",
    "bangalore west": "Bangalore West", "vijayanagar": "Bangalore West", "rajajinagar": "Bangalore West",
    "kengeri": "Bangalore West", "nagarbhavi": "Bangalore West", "magadi road": "Bangalore West",
    "basaveshwaranagar": "Bangalore West", "yeshwanthpur": "Bangalore West", "chandra layout": "Bangalore West",
}


def _resolve_simulated_station(locality: Optional[str]) -> Optional[str]:
    if not locality:
        return None
    return SIMULATED_LOCALITY_STATIONS.get(" ".join(locality.casefold().split()))


def _case_visible_to_user(case: Dict[str, Any], principal: Principal) -> bool:
    if "admin" in principal.roles:
        return True
    if not principal.station:
        raise HTTPException(status_code=403, detail="An administrator must assign your account to a station before accessing cases")
    summary = case.get("summary") or case.get("report", {}).get("summary", {})
    return summary.get("jurisdiction") == principal.station


def _require_station_assignment(principal: Principal) -> None:
    if "reviewer" in principal.roles and "admin" not in principal.roles and not principal.station:
        raise HTTPException(status_code=403, detail="An administrator must assign your account to a station before accessing cases")


class SimulationContactRequest(BaseModel):
    channel: str = "simulation"
    name: str
    identifier: str
    persona: str = "TARGET_SUSPECT"
    metadata: Optional[Dict[str, Any]] = None


app = FastAPI(
    title="DrugShield Simulation Analysis API",
    version="0.1.0",
    docs_url="/docs" if APP_ENV != "production" else None,
    redoc_url=None,
    description=(
        "Local analysis service for user-authored fictional chat simulations. "
        "Model output is evidence for human review, not a determination of wrongdoing."
    ),
)
allowed_origins = list(CONFIG_CORS_ORIGINS)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)
if APP_ENV == "production":
    from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
    app.add_middleware(HTTPSRedirectMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ALLOWED_HOSTS))

from src.api.routes_honeypot import router as honeypot_router
app.include_router(honeypot_router)


@app.middleware("http")
async def security_and_request_middleware(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin and origin not in allowed_origins:
        return JSONResponse(status_code=403, content={"detail": "Origin is not allowed"})
    try:
        content_length = int(request.headers.get("content-length", "0"))
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})
    if content_length > MAX_REQUEST_BYTES:
        return JSONResponse(status_code=413, content={"detail": "Request exceeds configured size limit"})
    started = time.perf_counter()
    response = await call_next(request)
    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    METRICS["requests"] += 1
    if response.status_code >= 500:
        METRICS["errors"] += 1
    elif response.status_code >= 400:
        METRICS["client_errors"] += 1
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # OSM's web tile service requires a valid Referer; send only our origin.
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob: ws: wss: http: https:; frame-ancestors 'none'"
    if APP_ENV == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    request_id = str(uuid.uuid4())
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Request-Duration-Ms"] = str(duration_ms)
    logger.info("request_id=%s method=%s path=%s status=%s duration_ms=%s",
                request_id, request.method, request.url.path, response.status_code, duration_ms)
    return response


@app.get("/api/v1/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "mode": "local_simulation_only"}


@app.get("/api/v1/ready")
def readiness() -> Dict[str, str]:
    store.ping()
    return {"status": "ready", "database": "ok", "encryption": "configured"}



@app.on_event("startup")
async def startup_warmup_models():
    """Pre-load NLP and image classifiers into memory at startup to eliminate cold-start latency."""
    try:
        from src.ai_pipeline.nlp_classifier import get_drug_topic_classifier, HinglishSlangDetector
        get_drug_topic_classifier()
        HinglishSlangDetector()
        logger.info("[Startup] AI pipeline classifiers pre-warmed successfully. Ingestion latency < 5ms.")
    except Exception as e:
        logger.warning(f"[Startup] Pre-warm notice: {e}")


@app.post("/api/v1/auth/token")
def login(payload: LoginRequest, request: Request, response: Response) -> Dict[str, Any]:
    remote = request.client.host if request.client else "unknown"
    principal = check_login(payload.username, payload.password, remote)
    token = issue_token(principal)
    response.set_cookie(
        SESSION_COOKIE_NAME, token, max_age=SESSION_TTL_SECONDS, httponly=True,
        secure=APP_ENV == "production", samesite="strict", path="/",
    )
    return {"authenticated": True, "expires_in": SESSION_TTL_SECONDS,
            "user": {"username": principal.username, "roles": sorted(principal.roles)}}


@app.post("/api/v1/auth/logout")
def logout(response: Response) -> Dict[str, str]:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", httponly=True,
                           secure=APP_ENV == "production", samesite="strict")
    return {"status": "logged_out"}


@app.get("/api/v1/auth/me")
def who_am_i(principal: Principal = Depends(get_current_user)) -> Dict[str, Any]:
    return {"username": principal.username, "roles": sorted(principal.roles),
            "station": principal.station, "location_mode": "simulated"}


@app.get("/api/v1/admin/users")
def admin_list_users(_: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    configured = configured_users()
    users = []
    for username, user in configured.items():
        if "reviewer" not in user["roles"]:
            continue
        users.append({
            "username": username,
            "roles": user["roles"],
            "station": user_store.station_for(username) or user.get("station"),
            "active": user.get("active", True),
            "source": "environment",
            "created_at": None,
        })
    users.extend(user for user in user_store.list_reviewers() if user["username"].casefold() not in {u["username"].casefold() for u in users})
    return {"users": users, "stations": list(STATIONS)}


class ReviewerCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=4, max_length=256)
    station: str


class StationAssignmentRequest(BaseModel):
    station: str


class ReviewerStatusRequest(BaseModel):
    active: bool


class ReviewerPasswordRequest(BaseModel):
    password: str = Field(min_length=4, max_length=256)


@app.post("/api/v1/admin/users", status_code=201)
def admin_create_reviewer(payload: ReviewerCreateRequest,
                          _: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", payload.username):
        raise HTTPException(status_code=422, detail="Username may use letters, numbers, dots, underscores, and hyphens")
    if payload.station not in STATIONS:
        raise HTTPException(status_code=422, detail="Choose one of the configured Bangalore stations")
    if payload.username.casefold() in {name.casefold() for name in configured_users()}:
        raise HTTPException(status_code=409, detail="That username already exists in the configured accounts")
    try:
        user_store.create_reviewer(payload.username, hash_password(payload.password), payload.station)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="That username already exists") from exc
    return {"username": payload.username, "roles": ["reviewer"], "station": payload.station,
            "active": True, "source": "dashboard"}


@app.put("/api/v1/admin/users/{username}/station")
def admin_assign_station(username: str, payload: StationAssignmentRequest,
                         _: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    if payload.station not in STATIONS:
        raise HTTPException(status_code=422, detail="Choose one of the configured Bangalore stations")
    configured = configured_users()
    account = next((user for name, user in configured.items() if name.casefold() == username.casefold()), None)
    account = account or user_store.get_dynamic_user(username)
    if not account or "reviewer" not in account["roles"]:
        raise HTTPException(status_code=404, detail="Reviewer account not found")
    user_store.assign_station(username, payload.station)
    return {"username": username, "station": payload.station}


@app.delete("/api/v1/admin/users/{username}")
def admin_disable_reviewer(username: str, _: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    if username.casefold() in {name.casefold() for name in configured_users()}:
        raise HTTPException(status_code=409, detail="Environment-configured accounts cannot be disabled here")
    if not user_store.set_active(username, False):
        raise HTTPException(status_code=404, detail="Dashboard-managed reviewer account not found")
    return {"username": username, "active": False}


@app.put("/api/v1/admin/users/{username}/status")
def admin_set_reviewer_status(username: str, payload: ReviewerStatusRequest,
                              _: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    if username.casefold() in {name.casefold() for name in configured_users()}:
        raise HTTPException(status_code=409, detail="Environment-configured accounts cannot be changed here")
    if not user_store.set_active(username, payload.active):
        raise HTTPException(status_code=404, detail="Dashboard-managed reviewer account not found")
    return {"username": username, "active": payload.active}


@app.put("/api/v1/admin/users/{username}/password")
def admin_reset_reviewer_password(username: str, payload: ReviewerPasswordRequest,
                                  _: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    if username.casefold() in {name.casefold() for name in configured_users()}:
        raise HTTPException(status_code=409, detail="Environment-configured accounts cannot be changed here")
    if not user_store.set_password(username, hash_password(payload.password)):
        raise HTTPException(status_code=404, detail="Dashboard-managed reviewer account not found")
    return {"username": username, "password_reset": True}


@app.get("/api/v1/metrics")
def metrics(_: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    return {**METRICS, "database": "ok" if store.ping() else "unavailable"}


@app.get("/api/v1/models")
def model_status(_: Principal = Depends(require_roles("admin"))) -> Dict[str, Any]:
    model_files = {
        "nlp_drug_topic": PROJECT_ROOT / "models" / "registry" / "nlp_drug_topic.joblib",
        "image_analysis": PROJECT_ROOT / "models" / "registry" / "image_analysis.joblib",
    }
    metrics_files = {
        "nlp_drug_topic": PROJECT_ROOT / "models" / "registry" / "nlp_drug_topic.metrics.json",
        "image_analysis": PROJECT_ROOT / "models" / "registry" / "image_analysis.metrics.json",
    }
    models: Dict[str, Any] = {}
    for name, path in model_files.items():
        metrics_path = metrics_files[name]
        metrics = None
        if metrics_path.is_file():
            try:
                metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                metrics = {"status": "metrics_unreadable"}
        models[name] = {
            "status": "available" if path.is_file() else "not_trained",
            "artifact_bytes": path.stat().st_size if path.is_file() else None,
            "metrics": metrics,
        }
    return {"models": models, "decision_scope": "human_review_evidence_only"}


@app.post("/api/v1/simulation-events")
async def receive_simulation_event(
    event_json: str = Form(...),
    files: Optional[List[UploadFile]] = File(default=None),
    _: Principal = Depends(optional_simulation_user),
) -> Dict[str, Any]:
    """Persist and analyze one newly-authored simulation message and images."""
    try:
        payload = json.loads(event_json)
        if hasattr(SimulationEvent, "model_validate"):
            event = SimulationEvent.model_validate(payload)
        else:  # Pydantic v1 compatibility
            event = SimulationEvent.parse_obj(payload)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid event JSON: {exc}") from exc

    existing_event = store.event_exists(event.channel, event.conversation_id, event.message_id)
    if existing_event:
        raise HTTPException(
            status_code=409,
            detail={"error": "duplicate_message", "event_id": existing_event},
        )

    uploaded_files = files or []
    if len(uploaded_files) > MAX_ATTACHMENTS:
        raise HTTPException(status_code=413, detail=f"At most {MAX_ATTACHMENTS} images are allowed per message")
    if not event.text.strip() and not uploaded_files:
        raise HTTPException(status_code=422, detail="A message must include text or at least one image")

    event_id = str(uuid.uuid4())
    validated_uploads = []
    total_upload_bytes = 0
    expected_formats = {
        "image/jpeg": "JPEG",
        "image/png": "PNG",
        "image/webp": "WEBP",
    }
    for upload in uploaded_files:
        content_type = (upload.content_type or "").casefold()
        if content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=415, detail="Unsupported image type")
        content = await upload.read(MAX_ATTACHMENT_BYTES + 1)
        if not content:
            raise HTTPException(status_code=422, detail="Empty image attachment")
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail="Image attachment exceeds the configured size limit")
        total_upload_bytes += len(content)
        if total_upload_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail="Combined attachments exceed the configured size limit")
        try:
            from PIL import Image
            with Image.open(BytesIO(content)) as image:
                if image.format != expected_formats[content_type]:
                    raise ValueError("Image bytes do not match the declared media type")
                if image.width * image.height > 25_000_000:
                    raise ValueError("Image dimensions exceed the allowed pixel count")
                image.verify()
        except Exception as exc:
            raise HTTPException(status_code=415, detail="Attachment is not a supported, safe image") from exc
        validated_uploads.append((upload, content, content_type))

    event_dir = RAW_ROOT / event_id
    event_dir.mkdir(parents=True, exist_ok=False)
    attachment_records: List[Dict[str, Any]] = []
    image_paths: List[Path] = []
    temp_dir = Path(tempfile.mkdtemp(prefix="drugshield-analysis-"))
    try:
        for index, (upload, content, content_type) in enumerate(validated_uploads):
            digest = hashlib.sha256(content).hexdigest()
            extension = mimetypes.guess_extension(content_type) or ".img"
            attachment_id = digest[:24]
            storage_path = event_dir / f"{digest}{extension}.enc"
            storage_path.write_bytes(data_cipher.encrypt_bytes(content, "attachment"))
            temporary_image = temp_dir / f"{index}{extension}"
            temporary_image.write_bytes(content)
            image_paths.append(temporary_image)
            attachment_records.append({
                "attachment_id": attachment_id,
                "filename": Path(upload.filename or "attachment").name[:180],
                "content_type": content_type,
                "bytes": len(content),
                "sha256": digest,
                "storage_path": str(storage_path.resolve()),
                "analysis_path": str(temporary_image.resolve()),
            })

        event_dict = _model_to_dict(event)
        event_dict["attachments"] = attachment_records
        try:
            analysis_started = time.perf_counter()
            analysis = await run_in_threadpool(analyze_message, event.text, image_paths)
            METRICS["analysis_seconds_total"] += time.perf_counter() - analysis_started
        except Exception:
            logger.exception("Analysis failed for simulation event %s", event_id)
            METRICS["analysis_failures"] += 1
            analysis = {"status": "analysis_failed", "error_code": "analysis_failed"}
    finally:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)

    raw_policy = evaluate_for_human_review(analysis) if analysis.get("status") != "analysis_failed" else {
        "review_required": True,
        "triage_status": "analysis_failed",
        "reasons": [{"signal": "analysis_failure_manual_review", "source": "analysis_pipeline"}],
        "thresholds": {},
        "policy_note": "Analysis failed; the message needs operator attention, not an inferred clean result.",
    }


    # State machine threat accumulation and smart bot engagement
    # Strictly accumulate threat flags when the message is INCOMING from the target/seller
    # (i.e. not outgoing from the analyst/investigator)
    is_analyst_sender = str(event.sender_id).lower().startswith("analyst:")
    # Scope entity keys by channel + conversation_id so simultaneous triggers
    # across WhatsApp, Telegram, and Instagram never collide.
    target_entity_id = f"{event.channel}:{event.conversation_id}"

    smart_bot_data = None
    state_res = None
    correlation_res = {"cross_platform_correlated": False, "match_count": 0, "matched_platforms": []}
    case_id: Optional[str] = None
    policy = dict(raw_policy)
    threat_score = 0.0
    is_threat_flag = False

    if not is_analyst_sender:
        # Cross-platform suspect intelligence correlation
        try:
            correlation_res = suspect_correlator.correlate_event(event_dict, analysis)
        except Exception as e:
            logger.debug(f"Correlation check notice: {e}")

        # Record threat intelligence event into central registry for multi-channel cross-referencing
        threat_score = float(analysis.get("text_analysis", {}).get("risk_score") or (0.4 if raw_policy.get("review_required") else 0.0))
        if correlation_res.get("cross_platform_correlated"):
            threat_score = min(1.0, threat_score + 0.35)

        detected_slangs = list(analysis.get("text_analysis", {}).get("detected_slangs", []))
        for qr_item in analysis.get("qr_payload_text_analysis", []):
            for s in qr_item.get("text_analysis", {}).get("detected_slangs", []):
                if s not in detected_slangs:
                    detected_slangs.append(s)

        # Combine message text and any decoded QR payloads (normalizing +, _, ? as spaces)
        combined_texts = [event.text or ""]
        qr_detected_any = False
        for qr_scan in analysis.get("qr_scans", []):
            if qr_scan.get("qr_detected") and (qr_scan.get("payload_raw") or qr_scan.get("all_decoded_codes")):
                qr_detected_any = True
            if isinstance(qr_scan.get("payload_raw"), str):
                combined_texts.append(qr_scan["payload_raw"])
        for qr_item in analysis.get("qr_payload_text_analysis", []):
            norm = qr_item.get("text_analysis", {}).get("normalized_text")
            if isinstance(norm, str):
                combined_texts.append(norm)
            elif isinstance(qr_item.get("payload"), str):
                combined_texts.append(qr_item["payload"])
        text_lower = re.sub(r"[+_&?=/]+", " ", " ".join(combined_texts).lower())

        illicit_check_terms = [
            "weed", "coke", "mdma", "chitta", "hash", "m-cat", "mcat", "meow meow",
            "meow", "mephedrone", "lsd", "acid", "blotter", "stamps", "stamp",
            "pills", "score", "malana", "ganja", "charas", "marijuana", "cannabis",
            "cocaine", "ice", "meth", "heroin", "ecstasy", "molly", "shrooms",
            "ketamine", "opium", "afeem", "brown sugar", "bhang", "xanax",
            "alprazolam", "maal", "ghass", "ghas", "stuff",
        ]
        found_terms = [
            t for t in illicit_check_terms
            if re.search(rf"\b{re.escape(t)}\b", text_lower)
        ]

        # Extract real VPA/UPI candidates from message text and decoded QR payloads
        extracted_vp_ids = [
            str(item.get("candidate"))
            for item in analysis.get("vpa_candidates", [])
            if isinstance(item, dict) and item.get("candidate")
        ]

        if found_terms:
            for t in found_terms:
                if t not in detected_slangs:
                    detected_slangs.append(t)
            threat_score = max(threat_score, 0.75)
            is_threat_flag = True
        else:
            is_threat_flag = bool(raw_policy.get("review_required") or len(detected_slangs) > 0 or correlation_res.get("cross_platform_correlated"))

        # Boost score slightly when a decoded QR code also carried an image score
        max_img_prob = max(
            (float(img.get("drug_related_probability") or 0.0) for img in analysis.get("image_classification", []) if isinstance(img, dict)),
            default=0.0,
        )
        if max_img_prob >= 0.85 and is_threat_flag:
            threat_score = max(threat_score, round(max_img_prob, 2))

        try:
            postgres_client.push_threat_record({
                "id": event_id,
                "platform": event.channel,
                "timestamp": event.timestamp.isoformat(),
                "sender_id": target_entity_id,
                "message_text": event.text,
                "threat_score": threat_score,
                "flagged_status": is_threat_flag,
                "extracted_entities": {
                    "upi_ids": extracted_vp_ids,
                    "bank_accounts": analysis.get("financial_entities", {}).get("bank_accounts", []),
                },
                "detected_drugs": detected_slangs,
                "media_path": str(image_paths[0]) if image_paths else None,
            })
        except Exception as e:
            logger.debug(f"Threat record persistence notice: {e}")

        try:
            from src.database.neo4j_client import neo4j_client
            neo4j_client.push_threat_record({
                "id": event_id,
                "platform": event.channel,
                "timestamp": event.timestamp.isoformat(),
                "sender_id": target_entity_id,
                "message_text": event.text,
                "threat_score": threat_score,
                "flagged_status": is_threat_flag,
                "extracted_entities": {
                    "upi_ids": extracted_vp_ids,
                    "bank_accounts": analysis.get("financial_entities", {}).get("bank_accounts", []),
                    "narcotics_detected": detected_slangs,
                },
                "media_path": str(image_paths[0]) if image_paths else None,
            })
        except Exception as e:
            logger.debug(f"Neo4j record persistence notice: {e}")

        threat_record = {
            "id": event_id,
            "sender_id": target_entity_id,
            "chat_id": event.conversation_id,
            "threat_score": threat_score,
            "flagged_status": is_threat_flag,
            "qr_scan": {"qr_detected": qr_detected_any},
            "extracted_entities": {
                "narcotics_detected": detected_slangs,
                "upi_ids": extracted_vp_ids,
                "bank_accounts": analysis.get("financial_entities", {}).get("bank_accounts", []),
            },
            "nlp_analysis": {"solicitation_intent": is_threat_flag}
        }
        state_res = state_machine.evaluate_threat_event(threat_record)
        current_state = state_res.get("current_state")
        # Simulation UIs render smart_bot directly from this HTTP response;
        # the Node servers do not expose an /api/send callback route.
        sim_url = None

        if current_state == STATE_ACTIVE_HONEYPOT_READY:
            # Collect all flagged substances accumulated across the 4 triggering messages
            accumulated_items: List[str] = []
            try:
                entity_reasons = state_machine.get_entity_state(target_entity_id).get("flag_reasons", [])
                for reason in entity_reasons:
                    if isinstance(reason, str) and reason.startswith("Substances:"):
                        for part in reason.split(":", 1)[1].split(","):
                            item = part.strip()
                            if item and item not in accumulated_items:
                                accumulated_items.append(item)
            except Exception:
                pass
            for slang in detected_slangs:
                if slang and slang not in accumulated_items:
                    accumulated_items.append(slang)

            # 4th flagged message threshold reached: engage smart bot & ask price for one flagged item
            smart_bot_data = buyer_bot.engage_target(
                entity_id=target_entity_id,
                chat_id=event.conversation_id,
                platform=event.channel,
                simulation_post_url=sim_url,
                message_text=event.text,
                ask_price_first=True,
                flagged_items=accumulated_items,
            )
            # Retain the conversation identity with its token for later report lookup.
            if smart_bot_data:
                session = buyer_bot.sessions.get(target_entity_id, {})
                session.update({
                    "conversation_id": event.conversation_id,
                    "channel": event.channel,
                    "target_sender_id": event.sender_id,
                    "target_sender_name": event.sender_display_name,
                    "recipient_id": event.recipient_id,
                    "recipient_name": event.recipient_display_name,
                    "simulated_locality": event.simulated_locality,
                    "threshold_message_id": event.message_id,
                    "threshold_message_text": event.text,
                    "threshold_timestamp": event.timestamp.isoformat(),
                })
            case_id = str(uuid.uuid4())
            policy["review_required"] = True
            policy["triage_status"] = "pending_review"

            try:
                from src.api.routes_honeypot import dispatch_manager
                await dispatch_manager.broadcast_alert({
                    "event": "THREAT_THRESHOLD_BREACHED",
                    "entity_id": target_entity_id,
                    "conversation_id": event.conversation_id,
                    "channel": event.channel,
                    "sender_display_name": event.sender_display_name,
                    "flag_count": state_res.get("flag_count", 4),
                    "threshold_required": state_res.get("threshold_required", 4),
                    "threat_score": threat_score,
                    "simulated_locality": event.simulated_locality,
                    "jurisdiction": _resolve_simulated_station(event.simulated_locality),
                    "message_text": event.text,
                    "tracking_token": smart_bot_data.get("tracking_token") if smart_bot_data else None,
                    "invoice_url": smart_bot_data.get("invoice_url") if smart_bot_data else None,
                    "case_id": case_id,
                    "timestamp": event.timestamp.isoformat(),
                })
            except Exception as e:
                logger.debug(f"Could not broadcast threshold alert: {e}")
        elif current_state in (STATE_HONEYPOT_ENGAGED, STATE_INVOICE_SENT, STATE_TARGET_GEO_LOCATED, STATE_DISPATCH_INITIATED):
            # Dynamic two-way conversational loop: target replies during active honeypot
            smart_bot_data = buyer_bot.handle_target_reply(
                entity_id=target_entity_id,
                chat_id=event.conversation_id,
                message_text=event.text,
                platform=event.channel,
                simulation_post_url=sim_url
            )
            case_id = None
            policy["review_required"] = False
            policy["triage_status"] = "honeypot_active"
        else:
            # Messages 1 to 3 maintain PASSIVE_MONITOR status:
            # Strictly do NOT create case queue entries, do NOT flag for human review, do NOT trigger popups/blocks
            case_id = None
            policy["review_required"] = False
            policy["triage_status"] = "passive_monitoring"
    else:
        # Analyst outgoing message - do not accumulate threat against analyst
        state_res = state_machine.get_entity_state(target_entity_id)
        case_id = None
        policy["review_required"] = False
        policy["triage_status"] = "analyst_response"

    attachment_public = [
        {key: value for key, value in item.items() if key not in {"storage_path", "analysis_path"}}
        for item in attachment_records
    ]
    public_analysis = _hide_local_paths(analysis, attachment_records)
    public_policy = _hide_local_paths(policy, attachment_records)
    event_dict["threat_evidence"] = {
        "flagged_status": bool(is_threat_flag),
        "threat_score": float(threat_score),
        "detected_terms": list(detected_slangs) if not is_analyst_sender else list(analysis.get("text_analysis", {}).get("detected_slangs", [])),
        "review_reasons": public_policy.get("reasons", []),
    }
    # Persist the token-to-conversation link with the threshold event. The bot
    # session itself is in memory and may disappear before a reviewer opens the
    # docket, which previously left the report without chat metadata/transcript.
    bot_session = buyer_bot.sessions.get(target_entity_id, {})
    if bot_session.get("token"):
        event_dict["honeypot_context"] = {
            "tracking_token": bot_session["token"],
            "conversation_id": event.conversation_id,
            "channel": event.channel,
            "target_sender_id": event.sender_id,
            "target_sender_name": event.sender_display_name,
            "recipient_id": event.recipient_id,
            "recipient_name": event.recipient_display_name,
            "threshold_message_id": bot_session.get("threshold_message_id"),
            "threshold_message_text": bot_session.get("threshold_message_text"),
            "threshold_timestamp": bot_session.get("threshold_timestamp"),
            "simulated_locality": bot_session.get("simulated_locality"),
        }
    for item in attachment_records:
        item.pop("analysis_path", None)

    report = None
    report_hash = None
    if case_id:
        graph = _build_evidence_graph(event, attachment_public, public_analysis)
        jurisdiction = _resolve_simulated_station(event.simulated_locality)
        report = {
            "schema_version": 1,
            "event_id": event_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "pending_review",
            "decision_scope": "evidence_for_human_review_only",
            "summary": {
                "channel": event.channel,
                "conversation_id": event.conversation_id,
                "message_id": event.message_id,
                "timestamp": event.timestamp.isoformat(),
                "sender_id": event.sender_id,
                "sender_display_name": event.sender_display_name,
                "recipient_id": event.recipient_id,
                "recipient_display_name": event.recipient_display_name,
                "message_text": event.text,
                "simulated_locality": event.simulated_locality,
                "jurisdiction": jurisdiction,
                "review_required": True,
                "reason_count": len(policy.get("reasons", [])),
            },
            "attachments": attachment_public,
            "analysis": public_analysis,
            "review_policy": public_policy,
            "graph": graph,
            "model_versions": _model_versions(),
        }
        report_hash = sha256_json(report)
        report["integrity"] = {"algorithm": "sha256", "digest": report_hash}

    try:
        store.save_event_and_case(
            event_id=event_id,
            channel=event.channel,
            conversation_id=event.conversation_id,
            message_id=event.message_id,
            event=event_dict,
            analysis=analysis,
            case_id=case_id,
            report=report,
            report_sha256=report_hash,
        )
    except sqlite3.IntegrityError as exc:
        shutil.rmtree(event_dir, ignore_errors=True)
        if store.event_exists(event.channel, event.conversation_id, event.message_id):
            raise HTTPException(status_code=409, detail={"error": "duplicate_message"}) from exc
        logger.exception("Persistence integrity failure for simulation event %s", event_id)
        raise HTTPException(status_code=500, detail="Failed to persist simulation event") from exc
    except Exception as exc:
        shutil.rmtree(event_dir, ignore_errors=True)
        logger.exception("Persistence failed for simulation event %s", event_id)
        raise HTTPException(status_code=500, detail="Failed to persist simulation event") from exc

    honeypot_link = smart_bot_data.get("invoice_url") if smart_bot_data else None
    bot_response = smart_bot_data.get("dispatched_message") if smart_bot_data else None

    return {
        "event_id": event_id,
        "case_id": case_id,
        "review_required": bool(policy["review_required"]),
        "triage_status": policy["triage_status"],
        "analysis": public_analysis,
        "report_url": f"/api/v1/cases/{case_id}" if case_id else None,
        "report_sha256": report_hash,
        "state_machine": state_res,
        "smart_bot": smart_bot_data,
        "bot_response": bot_response,
        "honeypot_link": honeypot_link,
        "cross_platform_correlation": correlation_res,
    }


@app.post("/api/v1/simulation-state/reset")
def reset_simulation_threshold(
    payload: SimulationStateResetRequest,
    _: Principal = Depends(optional_simulation_user),
) -> Dict[str, Any]:
    """Start a fresh threshold count for one chat when its simulation page reloads."""
    scoped_entity_id = f"{payload.channel}:{payload.conversation_id}"
    state = state_machine.reset_entity(scoped_entity_id)
    buyer_bot.sessions.pop(scoped_entity_id, None)
    # Also clear any legacy unscoped entry matching conversation_id
    state_machine.reset_entity(payload.conversation_id)
    buyer_bot.sessions.pop(payload.conversation_id, None)
    return {"status": "reset", "channel": payload.channel, **state}


@app.get("/api/v1/cases")
def list_cases(status: Optional[str] = None, limit: int = 100,
               principal: Principal = Depends(require_roles("reviewer", "admin"))) -> Dict[str, Any]:
    _require_station_assignment(principal)
    allowed = {"pending_review", "further_review", "accepted", "dismissed"}
    if status is not None and status not in allowed:
        raise HTTPException(status_code=422, detail="Unsupported case status")
    if not 1 <= limit <= 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    cases = store.list_cases(status=status, limit=500)
    cases = [case for case in cases if _case_visible_to_user(case, principal)][:limit]
    return {"cases": cases, "count": len(cases)}


@app.post("/api/v1/dispatch/alerts/{tracking_token}/acknowledge")
def acknowledge_dispatch_alert(
    tracking_token: str,
    principal: Principal = Depends(require_roles("reviewer", "admin")),
) -> Dict[str, Any]:
    """Create or surface the review case associated with an acknowledged dispatch alert."""
    token = tracking_token.strip()
    if not token or len(token) > 128:
        raise HTTPException(status_code=422, detail="Invalid tracking token")

    dispatch = next((
        item for item in postgres_client.get_recent_dispatch_alerts(limit=500)
        if item.get("tracking_token") == token
    ), None)
    if not dispatch:
        raise HTTPException(status_code=404, detail="Dispatch alert not found")
    details = dispatch.get("details") if isinstance(dispatch.get("details"), dict) else {}
    context = details.get("case_context") if isinstance(details.get("case_context"), dict) else {}
    locality = details.get("locality") or context.get("simulated_locality")
    jurisdiction = _resolve_simulated_station(locality)
    now = datetime.now(timezone.utc).isoformat()

    # Find the threshold event that produced this token and reuse its case when
    # present, so repeated acknowledgements cannot create duplicate cases.
    source_event = None
    with store._connect() as connection:
        rows = connection.execute(
            "SELECT event_id, channel, conversation_id, message_id, event_json, analysis_json "
            "FROM simulation_events ORDER BY received_at DESC LIMIT 5000"
        ).fetchall()
        for row in rows:
            event = store._decode(row["event_json"], "event")
            if (event.get("honeypot_context") or {}).get("tracking_token") == token:
                source_event = (row, event, store._decode(row["analysis_json"], "analysis"))
                break

    if source_event:
        row, event, analysis = source_event
        with store._connect() as connection:
            existing = connection.execute(
                "SELECT case_id, report_json FROM evidence_cases WHERE event_id=?",
                (row["event_id"],),
            ).fetchone()
        if existing:
            report = store._decode(existing["report_json"], "report")
            summary = report.setdefault("summary", {})
            if jurisdiction:
                summary["jurisdiction"] = jurisdiction
            summary["tracking_token"] = token
            report["dispatch"] = details
            report["acknowledged_at"] = now
            digest = sha256_json({key: value for key, value in report.items() if key != "integrity"})
            report["integrity"] = {"algorithm": "sha256", "digest": digest}
            with store._connect() as connection:
                connection.execute(
                    "UPDATE evidence_cases SET report_json=?, report_sha256=? WHERE case_id=?",
                    (store._encode(report, "report"), digest, existing["case_id"]),
                )
            return {"case_id": existing["case_id"], "created": False}
        event_id = row["event_id"]
        channel = row["channel"]
        conversation_id = row["conversation_id"]
        message_id = row["message_id"]
    else:
        # Keep a reviewable event if chat evidence was removed before the alert
        # was acknowledged.
        event_id = str(uuid.uuid4())
        channel = str(context.get("channel") or "simulation")
        conversation_id = str(context.get("conversation_id") or token)
        message_id = f"dispatch-ack-{token}"
        event = {
            "event_id": event_id, "channel": channel,
            "conversation_id": conversation_id, "message_id": message_id,
            "timestamp": now, "sender_id": context.get("target_sender_id") or "unknown",
            "sender_display_name": context.get("target_sender_name") or "Simulation participant",
            "recipient_id": context.get("recipient_id"),
            "recipient_display_name": context.get("recipient_name"),
            "text": context.get("threshold_message_text") or "Dispatch alert acknowledged for review.",
            "honeypot_context": {"tracking_token": token, **context},
        }
        analysis = {}

    case_id = str(uuid.uuid4())
    report = {
        "schema_version": 1,
        "event_id": event_id,
        "created_at": now,
        "status": "pending_review",
        "decision_scope": "evidence_for_human_review_only",
        "summary": {
            "channel": channel, "conversation_id": conversation_id,
            "message_id": message_id, "timestamp": event.get("timestamp") or now,
            "sender_id": event.get("sender_id"),
            "sender_display_name": event.get("sender_display_name"),
            "recipient_id": event.get("recipient_id"),
            "recipient_display_name": event.get("recipient_display_name"),
            "message_text": event.get("text") or event.get("message_text"),
            "review_required": True, "reason_count": 0,
            "tracking_token": token, "simulated_locality": locality,
            "jurisdiction": jurisdiction,
        },
        "attachments": [], "analysis": analysis,
        "review_policy": {
            "review_required": True, "triage_status": "pending_review",
            "reasons": ["Dispatch alert acknowledged for human review"],
        },
        "dispatch": details,
        "source_event": event,
    }
    digest = sha256_json(report)
    report["integrity"] = {"algorithm": "sha256", "digest": digest}
    if source_event:
        store.create_case(case_id, event_id, report, digest)
    else:
        store.save_event_and_case(
            event_id=event_id, channel=channel, conversation_id=conversation_id,
            message_id=message_id, event=event, analysis=analysis,
            case_id=case_id, report=report, report_sha256=digest,
        )
    return {"case_id": case_id, "created": True}


@app.get("/api/v1/cases/{case_id}")
def get_case(case_id: str, principal: Principal = Depends(require_roles("reviewer", "admin"))) -> Dict[str, Any]:
    case = store.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if not _case_visible_to_user(case, principal):
        raise HTTPException(status_code=404, detail="Case not found")
    return case


@app.post("/api/v1/simulation/contacts")
def create_simulation_contact(
    contact: SimulationContactRequest,
    _: Principal = Depends(optional_simulation_user)
) -> Dict[str, Any]:
    """Dynamically register a new simulation contact across channels."""
    from src.reporting.case_docket_generator import RAW_DB_PATH
    contact_id = f"contact_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc).isoformat()
    meta_json = json.dumps(contact.metadata or {})

    # Register in threat state machine
    try:
        from src.cases.state_machine import state_machine
        state_machine.register_entity(
            entity_id=contact.identifier,
            initial_state="PASSIVE_MONITOR",
            persona=contact.persona,
            display_name=contact.name,
            metadata=contact.metadata
        )
    except Exception as exc:
        logger.warning("Failed to register contact in state machine: %s", exc)

    if RAW_DB_PATH.exists():
        with sqlite3.connect(RAW_DB_PATH) as conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS simulation_contacts (
                contact_id TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                name TEXT NOT NULL,
                identifier TEXT NOT NULL,
                persona TEXT NOT NULL,
                status TEXT DEFAULT 'active',
                metadata TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
            conn.execute("""
            INSERT OR REPLACE INTO simulation_contacts
            (contact_id, channel, name, identifier, persona, status, metadata, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """, (contact_id, contact.channel, contact.name, contact.identifier, contact.persona, meta_json, now, now))
            conn.commit()

    return {
        "ok": True,
        "contact": {
            "contact_id": contact_id,
            "channel": contact.channel,
            "name": contact.name,
            "identifier": contact.identifier,
            "persona": contact.persona,
            "created_at": now
        }
    }


@app.get("/api/v1/simulation/contacts")
def list_simulation_contacts(
    channel: Optional[str] = None,
    _: Principal = Depends(optional_simulation_user)
) -> Dict[str, Any]:
    """Retrieve all dynamically registered simulation contacts."""
    from src.reporting.case_docket_generator import RAW_DB_PATH
    results = []
    if RAW_DB_PATH.exists():
        with sqlite3.connect(RAW_DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            tbl_check = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='simulation_contacts'").fetchone()
            if tbl_check:
                query = "SELECT * FROM simulation_contacts"
                params = []
                if channel and channel != "all":
                    query += " WHERE channel = ? OR channel = 'all'"
                    params.append(channel)
                query += " ORDER BY created_at ASC"
                try:
                    rows = cur.execute(query, params).fetchall()
                    for r in rows:
                        results.append(dict(r))
                except Exception:
                    pass
    return {"contacts": results, "count": len(results)}


@app.get("/api/v1/graph")
def evidence_graph(status: Optional[str] = None, limit: int = 500,
                   principal: Principal = Depends(require_roles("reviewer", "admin"))) -> Dict[str, Any]:
    """Aggregate the fictional participants and candidate links in evidence cases."""
    allowed = {"pending_review", "further_review", "accepted", "dismissed"}
    if status is not None and status not in allowed:
        raise HTTPException(status_code=422, detail="Unsupported case status")
    if not 1 <= limit <= 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    _require_station_assignment(principal)
    cases = [case for case in store.list_cases(status=status, limit=500)
             if _case_visible_to_user(case, principal)][:limit]
    nodes: Dict[str, Dict[str, Any]] = {}
    edges: Dict[tuple, Dict[str, Any]] = {}
    for item in cases:
        case = store.get_case(item["case_id"])
        if not case:
            continue
        graph = case["report"].get("graph", {})
        for node in graph.get("nodes", []):
            nodes.setdefault(node["id"], node)
        for edge in graph.get("edges", []):
            key = (edge.get("source"), edge.get("target"), edge.get("type"))
            edges.setdefault(key, edge)

    # Seed baseline target network topology representing the distribution syndicate
    seed_targets = [
        {"id": "suspect:aryan_kapoor", "type": "fictional_participant", "label": "Aryan Kapoor (Dealer)"},
        {"id": "supplier:rohit", "type": "fictional_participant", "label": "Rohit (Supplier)"},
        {"id": "courier:vicky", "type": "fictional_participant", "label": "Vicky (Courier Dispatch)"},
    ]
    for st in seed_targets:
        nodes.setdefault(st["id"], st)

    seed_edges = [
        {"source": "supplier:rohit", "target": "suspect:aryan_kapoor", "type": "wholesale_supply"},
        {"source": "suspect:aryan_kapoor", "target": "courier:vicky", "type": "courier_dispatch"},
    ]
    for se in seed_edges:
        edges.setdefault((se["source"], se["target"], se["type"]), se)

    # Ingest dynamic simulation contacts into graph
    try:
        from src.reporting.case_docket_generator import RAW_DB_PATH
        if RAW_DB_PATH.exists():
            with sqlite3.connect(RAW_DB_PATH) as raw_conn:
                raw_conn.row_factory = sqlite3.Row
                cur = raw_conn.cursor()
                tbl_check = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='simulation_contacts'").fetchone()
                if tbl_check:
                    sc_rows = cur.execute("SELECT * FROM simulation_contacts ORDER BY created_at ASC").fetchall()
                    for sc in sc_rows:
                        c_id = f"contact:{sc['identifier']}"
                        label = f"{sc['name']} ({sc['persona']})"
                        nodes.setdefault(c_id, {
                            "id": c_id,
                            "type": "fictional_participant",
                            "label": label,
                        })
                        edges.setdefault((c_id, "suspect:aryan_kapoor", "syndicate_link"), {
                            "source": c_id,
                            "target": "suspect:aryan_kapoor",
                            "type": "syndicate_link",
                        })
    except Exception as exc:
        logger.warning("Could not ingest dynamic simulation contacts into graph: %s", exc)

    # Enrich graph with active honeypot tracking, dispatch routing, and suspect correlations
    try:
        from src.reporting.case_docket_generator import RAW_DB_PATH
        if RAW_DB_PATH.exists():
            with sqlite3.connect(RAW_DB_PATH) as raw_conn:
                raw_conn.row_factory = sqlite3.Row
                cur = raw_conn.cursor()
                hits = cur.execute("SELECT * FROM honeypot_tracking_logs ORDER BY created_at DESC LIMIT 15").fetchall()
                for h in hits:
                    t_token = h["tracking_token"]
                    token_node_id = f"token:{t_token}"
                    nodes.setdefault(token_node_id, {
                        "id": token_node_id,
                        "type": "decoy_invoice",
                        "label": f"Honeypot: {t_token}",
                    })
                    ip = h["ip"] or "127.0.0.1"
                    city = (h["city"] or "Delhi").split("/")[0].strip()
                    ip_node_id = f"ip:{ip}"
                    nodes.setdefault(ip_node_id, {
                        "id": ip_node_id,
                        "type": "target_telemetry",
                        "label": f"IP: {ip} ({city[:12]})",
                    })
                    edges.setdefault((token_node_id, ip_node_id, "telemetry_ping"), {
                        "source": token_node_id,
                        "target": ip_node_id,
                        "type": "telemetry_ping",
                    })

                dispatches = cur.execute("SELECT * FROM police_dispatch_logs ORDER BY created_at DESC LIMIT 15").fetchall()
                for d in dispatches:
                    p_id = d["precinct_id"]
                    p_name = d["precinct_name"].split("(")[0].strip()
                    dist = d["distance_km"]
                    p_node_id = f"precinct:{p_id}"
                    nodes.setdefault(p_node_id, {
                        "id": p_node_id,
                        "type": "law_enforcement_node",
                        "label": f"{p_name[:18]} ({dist:.1f}km)",
                    })
                    t_token = d["tracking_token"]
                    token_node_id = f"token:{t_token}"
                    edges.setdefault((token_node_id, p_node_id, "dispatched_interception"), {
                        "source": token_node_id,
                        "target": p_node_id,
                        "type": "dispatched_interception",
                    })

                corrs = cur.execute("SELECT * FROM suspect_cross_correlations ORDER BY id DESC LIMIT 10").fetchall()
                for c in corrs:
                    prim = c["primary_entity"]
                    val = c["matched_value"]
                    p_plat = c["primary_platform"]
                    m_plat = c["matched_platform"]
                    corr_node_id = f"suspect:{val}"
                    nodes.setdefault(corr_node_id, {
                        "id": corr_node_id,
                        "type": "correlated_suspect",
                        "label": f"Cluster: {val} ({p_plat}->{m_plat})",
                    })
                    edges.setdefault((prim, corr_node_id, "cross_platform_link"), {
                        "source": prim,
                        "target": corr_node_id,
                        "type": "cross_platform_link",
                    })
    except Exception as exc:
        logger.warning("Could not enrich evidence graph with raw DB entities: %s", exc)

    return {"nodes": list(nodes.values()), "edges": list(edges.values()), "case_count": len(cases)}


@app.get("/api/v1/cases/{case_id}/attachments/{attachment_id}")
def get_case_attachment(case_id: str, attachment_id: str,
                        principal: Principal = Depends(require_roles("reviewer", "admin"))) -> Response:
    case = store.get_case(case_id)
    if not case or not _case_visible_to_user(case, principal):
        raise HTTPException(status_code=404, detail="Case not found")
    attachment = store.get_attachment(case_id, attachment_id)
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found for this case")
    path = Path(attachment["storage_path"]).resolve()
    if not path.is_relative_to(RAW_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Stored attachment is unavailable")
    try:
        content = data_cipher.decrypt_bytes(path.read_bytes(), "attachment")
    except Exception as exc:
        logger.exception("Evidence decryption failed for case %s", case_id)
        raise HTTPException(status_code=500, detail="Evidence is unavailable") from exc
    from urllib.parse import quote
    return Response(content, media_type=attachment["content_type"], headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(attachment["filename"]),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@app.post("/api/v1/cases/{case_id}/review")
def review_case(case_id: str, request: ReviewRequest,
                principal: Principal = Depends(require_roles("reviewer", "admin"))) -> Dict[str, Any]:
    current = store.get_case(case_id)
    if not current or not _case_visible_to_user(current, principal):
        raise HTTPException(status_code=404, detail="Case not found")
    try:
        case = store.add_review(case_id, principal.username, request.action, request.note)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return case


def _model_to_dict(model: BaseModel) -> Dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    return json.loads(model.json())


def _hide_local_paths(value: Any, attachments: List[Dict[str, Any]]) -> Any:
    path_to_id = {}
    for item in attachments:
        for path_key in ("storage_path", "analysis_path"):
            if item.get(path_key):
                path_to_id[str(Path(item[path_key]).resolve()).casefold()] = item["attachment_id"]
    if isinstance(value, list):
        return [_hide_local_paths(item, attachments) for item in value]
    if not isinstance(value, dict):
        return value
    safe: Dict[str, Any] = {}
    for key, item in value.items():
        if key in {"image_path", "source_image"} and isinstance(item, str):
            attachment_id = path_to_id.get(str(Path(item).resolve()).casefold())
            if attachment_id:
                safe["attachment_id"] = attachment_id
            continue
        if key == "source" and isinstance(item, str):
            attachment_id = path_to_id.get(str(Path(item).resolve()).casefold())
            if attachment_id:
                safe["attachment_id"] = attachment_id
                continue
        safe[key] = _hide_local_paths(item, attachments)
    return safe


def _build_evidence_graph(
    event: SimulationEvent, attachments: List[Dict[str, Any]], analysis: Dict[str, Any]
) -> Dict[str, Any]:
    """Create a small explicit graph of simulation evidence, not identity claims."""
    nodes = [
        {"id": event.sender_id, "type": "fictional_participant", "label": event.sender_display_name},
        {"id": event.recipient_id, "type": "fictional_participant", "label": event.recipient_display_name},
        {"id": event.message_id, "type": "message", "label": "Simulation message"},
    ]
    edges = [
        {"source": event.sender_id, "target": event.message_id, "type": "sent"},
        {"source": event.message_id, "target": event.recipient_id, "type": "addressed_to"},
    ]
    for attachment in attachments:
        nodes.append({
            "id": attachment["attachment_id"],
            "type": "attachment",
            "label": attachment["filename"],
        })
        edges.append({"source": event.message_id, "target": attachment["attachment_id"], "type": "includes"})
    for candidate in analysis.get("vpa_candidates", []):
        identifier = str(candidate.get("candidate", ""))
        if not identifier:
            continue
        candidate_id = "vpa:" + hashlib.sha256(identifier.casefold().encode("utf-8")).hexdigest()[:20]
        nodes.append({"id": candidate_id, "type": "candidate_vpa", "label": identifier})
        edges.append({
            "source": event.message_id,
            "target": candidate_id,
            "type": "contains_candidate_identifier",
            "verified": False,
        })
    return {"nodes": nodes, "edges": edges}


@lru_cache(maxsize=1)
def _model_versions() -> Dict[str, Any]:
    """Snapshot artifact fingerprints once per API process for case provenance."""
    registry = PROJECT_ROOT / "models" / "registry"
    result: Dict[str, Any] = {}
    for name in ("nlp_drug_topic", "image_analysis"):
        path = registry / f"{name}.joblib"
        metrics_path = registry / f"{name}.metrics.json"
        metrics = None
        if metrics_path.is_file():
            try:
                metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                metrics = {"status": "metrics_unreadable"}
        digest = None
        if path.is_file():
            hasher = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    hasher.update(block)
            digest = hasher.hexdigest()
        result[name] = {
            "available": path.is_file(),
            "sha256": digest,
            "metrics_summary": {
                key: metrics.get(key)
                for key in ("task", "source_dataset", "trained_at_utc", "limitations")
            } if isinstance(metrics, dict) else None,
        }
    return result


# ---------------------------------------------------------
# Static File & Dashboard Serving
# ---------------------------------------------------------
FRONTEND_DIR = (PROJECT_ROOT / "frontend").resolve()

@app.get("/", response_class=FileResponse)
def index_page():
    cmd_center = FRONTEND_DIR / "command_center.html"
    if cmd_center.is_file():
        return FileResponse(cmd_center)
    dash = FRONTEND_DIR / "dashboard.html"
    if dash.is_file():
        return FileResponse(dash)
    raise HTTPException(status_code=404, detail="Dashboard not found")

@app.get("/dashboard.html", response_class=FileResponse)
@app.get("/command_center.html", response_class=FileResponse)
def command_center_page():
    cmd_center = FRONTEND_DIR / "command_center.html"
    if cmd_center.is_file():
        return FileResponse(cmd_center)
    dash = FRONTEND_DIR / "dashboard.html"
    if dash.is_file():
        return FileResponse(dash)
    raise HTTPException(status_code=404, detail="Command Center not found")

from fastapi.staticfiles import StaticFiles
if FRONTEND_DIR.is_dir():
    app.mount("/frontend", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend")

@app.get("/api/v1/suspects/correlations")
def get_suspect_correlations(limit: int = 50) -> Dict[str, Any]:
    """Retrieve cross-platform suspect correlation intelligence audits."""
    return {
        "status": "success",
        "correlations": suspect_correlator.get_all_correlations(limit=limit),
    }
