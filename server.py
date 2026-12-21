"""Voices of the North — FastAPI 後端。

本次升級重點（對應修復清單第 13 項與相關驗收）：
  * CORS 由 ``*`` 改為環境變數白名單（``VTN_ALLOWED_ORIGINS``）；
  * 加入每 IP 滑動視窗限流（轉寫、登入、問答分開額度）；
  * 音訊上傳改為分塊讀取並強制 10MB 上限，不再一次讀入無上限；
  * ``/api/records`` 與音訊端點按「擁有者 + 分享範圍」在伺服器端過濾；
  * 新增帳戶（電郵驗證碼／學校帳號）、更正審核、撤回、同意與稽核端點；
  * 健康檢查回傳 online / degraded / offline 三態，前端不再猜；
  * 刪除逐詞置信度的 0.92 假數值：取不到就回 null。

環境變數：
  VTN_ALLOWED_ORIGINS   逗號分隔的允許來源（預設本機 8421/5500/8000）
  VTN_MAX_AUDIO_BYTES   音訊上限，預設 10MB
  VTN_DEMO_AUTH         1 = 回傳示範驗證碼／接受示範學校帳號（預設 1，僅供黑客松）
  VTN_DEMO_ALLOW_ADMIN  1 = 允許以示範管理員登入（預設 1）
  VTN_ADMIN_EMAILS      逗號分隔的管理員電郵
  VTN_SECRET            token 簽名密鑰（未設定則每次啟動隨機）
  VTN_RECORDS_TOKEN     額外的維運存取令牌（可選）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from google.cloud import speech_v1p1beta1 as speech
from starlette.middleware.base import BaseHTTPMiddleware

from lab_api import lab_storage_ready, lab_storage_reason, router as lab_router
from map_api import router as map_router
from storage import (
    Connection,
    DATABASE_REQUIRED,
    backend_name,
    bootstrap_problem,
    check_postgres_schema,
    connect as db_connect,
    is_postgres,
    postgres_schema_is_managed,
    safe_error,
    schema_for,
)
from story_corpus import all_stories, is_visible, load_data, retrieve_answer, visible_stories

import auth_oidc

APP_VERSION = "2026.11.05"
DATA_DIR = Path(os.environ.get("VTN_DATA_DIR", "data"))

DEMO_AUTH = os.environ.get("VTN_DEMO_AUTH", "1") == "1"
DEMO_ALLOW_ADMIN = os.environ.get("VTN_DEMO_ALLOW_ADMIN", "1") == "1"
ADMIN_EMAILS = {
    item.strip().lower()
    for item in os.environ.get("VTN_ADMIN_EMAILS", "").split(",")
    if item.strip()
}
SECRET = os.environ.get("VTN_SECRET") or secrets.token_hex(24)
RECORDS_TOKEN = os.environ.get("VTN_RECORDS_TOKEN", "")

# ---------------------------------------------------------------------------
# Direct Google OIDC + invite allowlist (server-side).  Keep this configuration
# independent of the demo login so staging can fail closed when it is unsafe.
# ---------------------------------------------------------------------------
OIDC = auth_oidc.load_settings()
OIDC_ENV = os.environ.get("VTN_ENV", "local").strip().lower()
auth_oidc.require_config(
    OIDC,
    OIDC_ENV,
    demo_auth=DEMO_AUTH,
    demo_allow_admin=DEMO_ALLOW_ADMIN,
    database_required=os.environ.get("VTN_DATABASE_REQUIRED", "0") == "1",
    database_url=os.environ.get("DATABASE_URL", ""),
    records_dir=os.environ.get("VTN_RECORDS_DIR", ""),
    allowed_origins=os.environ.get("VTN_ALLOWED_ORIGINS", ""),
    records_token=RECORDS_TOKEN,
)

MAX_AUDIO_BYTES = int(os.environ.get("VTN_MAX_AUDIO_BYTES", str(10 * 1024 * 1024)))
MAX_RECORD_JSON = 512 * 1024
MAX_QUESTION_LEN = 300

DEFAULT_ORIGINS = [
    "http://localhost:8421",
    "http://127.0.0.1:8421",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
ALLOWED_ORIGINS = [
    item.strip().rstrip("/")
    for item in os.environ.get("VTN_ALLOWED_ORIGINS", ",".join(DEFAULT_ORIGINS)).split(",")
    if item.strip()
]

app = FastAPI(title="Voices of the North API", version=APP_VERSION)


@app.middleware("http")
async def invited_staging_writes(request: Request, call_next):
    path = request.url.path
    if (
        OIDC.enabled
        and request.method not in ("GET", "HEAD", "OPTIONS")
        and path.startswith("/api/")
        and not path.startswith("/api/auth/")
        and path not in ("/api/ask-village", "/api/map/geocode")
    ):
        if not _oidc_session(request):
            return JSONResponse({"detail": "SIGN_IN_REQUIRED"}, status_code=403)
        if request.headers.get("origin") not in ALLOWED_ORIGINS:
            return JSONResponse({"detail": "ORIGIN_NOT_ALLOWED"}, status_code=403)
    return await call_next(request)

# ---------------------------------------------------------------------------
# 限流（先加者為內層，故先加限流、後加 CORS，讓 429 亦帶 CORS 標頭）
# ---------------------------------------------------------------------------
RATE_LIMITS = [
    (re.compile(r"^/api/process$"), 10),
    (re.compile(r"^/api/auth/request-code$"), 5),
    (re.compile(r"^/api/auth/oidc/"), 30),
    (re.compile(r"^/api/ask-village$"), 30),
    (re.compile(r"^/api/map/geocode$"), 10),
    (re.compile(r"^/api/"), 90),
]
RATE_WINDOW = 60.0


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self._hits: dict[tuple[str, str], deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _limit_for(self, path: str) -> int:
        for pattern, limit in RATE_LIMITS:
            if pattern.match(path):
                return limit
        return 0

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method == "OPTIONS" or not path.startswith("/api/"):
            return await call_next(request)

        limit = self._limit_for(path)
        if not limit:
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        if os.environ.get("VTN_TRUST_PROXY") == "1":
            forwarded = request.headers.get("x-forwarded-for", "")
            if forwarded:
                client_ip = forwarded.split(",")[0].strip()

        now = time.monotonic()
        key = (client_ip, path)
        with self._lock:
            bucket = self._hits[key]
            while bucket and now - bucket[0] > RATE_WINDOW:
                bucket.popleft()
            if len(bucket) >= limit:
                retry = max(1, int(RATE_WINDOW - (now - bucket[0])) + 1)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "請求太頻繁，請稍後再試。", "code": "RATE_LIMITED", "retry_after": retry},
                    headers={"Retry-After": str(retry)},
                )
            bucket.append(now)
        return await call_next(request)


app.add_middleware(RateLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-VTN-User", "X-VTN-Role", "X-VTN-Token"],
    max_age=600,
)

app.include_router(lab_router)
app.include_router(map_router)


@app.get("/")
async def root_redirect():
    return RedirectResponse(url="/voices-of-the-north-app.html")


# ---------------------------------------------------------------------------
# STT / LLM 客戶端
# ---------------------------------------------------------------------------
stt_client = None
stt_reason = ""
try:
    stt_client = speech.SpeechClient()
except Exception as exc:  # 凭證缺失不應拖垮整個服務
    stt_client = None
    stt_reason = str(exc)[:300]

gemini_client = None
gemini_api_key = os.environ.get("GEMINI_API_KEY")
if gemini_api_key:
    try:
        from google import genai

        gemini_client = genai.Client(api_key=gemini_api_key)
    except Exception:
        try:
            import google.generativeai as gai

            gai.configure(api_key=gemini_api_key)
            gemini_client = gai.GenerativeModel("gemini-1.5-flash")
        except Exception:
            gemini_client = None

# ---------------------------------------------------------------------------
# SQLite：錄音、帳戶、更正、撤回、同意、稽核
# ---------------------------------------------------------------------------
RECORDS_DIR = Path(os.environ.get("VTN_RECORDS_DIR", "records"))
RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STORAGE_MODE = "token" if RECORDS_TOKEN else "scoped"
_db_lock = threading.Lock()
storage_ready = False
storage_reason = ""

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    status TEXT,
    source TEXT,
    has_audio INTEGER NOT NULL DEFAULT 0,
    audio_path TEXT,
    data_json TEXT NOT NULL,
    owner TEXT DEFAULT '',
    scope TEXT DEFAULT 'private'
);
CREATE TABLE IF NOT EXISTS deletion_events (
    log_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    deleted_at TEXT NOT NULL,
    audio_removed INTEGER NOT NULL,
    text_removed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_codes (
    email TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL,
    expires_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,
    name TEXT,
    school TEXT,
    role TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS corrections (
    id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    target_kind TEXT,
    field TEXT,
    current_text TEXT,
    proposed_text TEXT,
    reason TEXT,
    status TEXT NOT NULL,
    submitted_by TEXT,
    submitted_at TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    new_version INTEGER
);
CREATE TABLE IF NOT EXISTS story_versions (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    story_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    formal_text TEXT,
    previous_text TEXT,
    reason TEXT,
    approved_by TEXT,
    approved_at TEXT
);
CREATE TABLE IF NOT EXISTS withdrawals (
    story_id TEXT PRIMARY KEY,
    withdrawn_at TEXT,
    by_user TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    log_id TEXT PRIMARY KEY,
    at TEXT,
    action TEXT,
    actor TEXT,
    role TEXT,
    meta_json TEXT
);
CREATE TABLE IF NOT EXISTS consent_log (
    id TEXT PRIMARY KEY,
    at TEXT,
    action TEXT,
    target_id TEXT,
    actor TEXT,
    policy_version TEXT,
    detail_json TEXT
);
"""

RLS_TABLES = (
    "records",
    "deletion_events",
    "auth_codes",
    "users",
    "corrections",
    "story_versions",
    "withdrawals",
    "audit_log",
    "consent_log",
)


def _connect() -> Connection:
    return db_connect()


def _lock_record(conn, record_id: str) -> None:
    """Serialize submission/review state for a record across app workers."""
    if is_postgres():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
            (record_id,),
        )


def _init_storage():
    problem = bootstrap_problem()
    if problem:
        raise RuntimeError(problem)
    RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    conn = _connect()
    try:
        if postgres_schema_is_managed():
            check_postgres_schema(conn, RLS_TABLES)
            return
        conn.executescript(schema_for(SCHEMA))
        if is_postgres():
            conn.execute("ALTER TABLE records ADD COLUMN IF NOT EXISTS owner TEXT DEFAULT ''")
            conn.execute("ALTER TABLE records ADD COLUMN IF NOT EXISTS scope TEXT DEFAULT 'private'")
            conn.execute("ALTER TABLE records ALTER COLUMN created_at TYPE BIGINT USING created_at::BIGINT")
            conn.execute("ALTER TABLE records ALTER COLUMN updated_at TYPE BIGINT USING updated_at::BIGINT")
            for table in RLS_TABLES:
                conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        else:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(records)")}
            if "owner" not in columns:
                conn.execute("ALTER TABLE records ADD COLUMN owner TEXT DEFAULT ''")
            if "scope" not in columns:
                conn.execute("ALTER TABLE records ADD COLUMN scope TEXT DEFAULT 'private'")
        conn.commit()
    finally:
        conn.close()


try:
    _init_storage()
    storage_ready = True
except Exception as exc:
    storage_reason = safe_error(exc)


def _records_count() -> int:
    if not storage_ready:
        return 0
    try:
        conn = _connect()
        try:
            return conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return 0


def _check_token(request: Request):
    if not RECORDS_TOKEN:
        return
    supplied = request.headers.get("X-VTN-Token") or request.query_params.get("token")
    if supplied != RECORDS_TOKEN:
        raise HTTPException(status_code=401, detail="RECORDS_TOKEN_REQUIRED")


# ---------------------------------------------------------------------------
# 身份：Bearer token（HMAC 簽名）；無 token 者一律訪客
# ---------------------------------------------------------------------------
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def make_token(email: str, role: str, name: str = "", school: str = "") -> str:
    payload = {
        "email": email,
        "role": role,
        "name": name,
        "school": school,
        "exp": int(time.time()) + 7 * 24 * 3600,
    }
    body = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return body + "." + signature


def verify_token(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    body, signature = token.rsplit(".", 1)
    expected = hmac.new(SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_unb64(body))
    except Exception:
        return None
    if int(payload.get("exp") or 0) < int(time.time()):
        return None
    if payload.get("role") not in ("member", "admin"):
        payload["role"] = "member"
    return payload


def _oidc_session(request: Request) -> tuple[auth_oidc.Identity, int] | None:
    cookie = request.cookies.get(OIDC.session_cookie)
    return auth_oidc.read_session(OIDC, cookie) if cookie else None


def _require_oidc_origin(request: Request) -> None:
    if request.headers.get("origin") not in ALLOWED_ORIGINS:
        raise HTTPException(status_code=403, detail="ORIGIN_NOT_ALLOWED")


def viewer(request: Request) -> dict:
    if OIDC.enabled:
        session = _oidc_session(request)
        if session:
            identity, _ = session
            # The existing viewer key identifies the owner throughout the API.
            return {"email": identity.owner_id, "role": identity.role, "name": identity.name}
    else:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            payload = verify_token(auth[7:].strip())
            if payload:
                return {"email": str(payload.get("email") or "").lower(),
                        "role": payload.get("role") or "member",
                        "name": payload.get("name") or ""}
    user = request.headers.get("x-vtn-user", "")
    if not re.match(r"^visitor-[a-z0-9]{4,32}$", user):
        user = ""
    return {"email": user.lower() if user else "", "role": "visitor", "name": ""}


def _email_hash(code: str) -> str:
    return hmac.new(SECRET.encode("utf-8"), code.encode("utf-8"), hashlib.sha256).hexdigest()


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------------------
# 共用：分享範圍與紀錄擁有權
# ---------------------------------------------------------------------------
SCOPES = {"private", "family", "community", "public"}
SCOPE_ORDER = {"private": 0, "family": 1, "community": 2, "public": 3}
REVIEW_SENSITIVE_FIELDS = {
    "title", "titleEn", "keywords",
    "rawText", "formalText", "segments", "words", "qaList", "durationSec",
    "durationSource", "mime", "teller", "location", "villageKey", "year",
    "storyType", "topicKeys", "eraKey", "mood", "languageKey",
}


def _static_story_for_id(story_id: str) -> dict | None:
    """Resolve reserved corpus identities, including alternate case spellings."""
    identity = story_id.casefold()
    return next(
        (story for story in all_stories() if str(story.get("id") or "").casefold() == identity),
        None,
    )


def _can_manage_record(owner: str, who: dict) -> bool:
    if who["role"] == "admin":
        return True
    owner = (owner or "").lower()
    return bool(who["role"] == "member" and owner and owner == who["email"])


def _can_read_record(
    owner: str,
    who: dict,
    data_json: str = "",
    scope: str = "private",
    record_id: str = "",
    withdrawn_ids: set[str] | None = None,
) -> bool:
    if _can_manage_record(owner, who):
        return True
    if record_id and record_id in (withdrawn_ids or set()):
        return False
    payload = _json_record(data_json)
    return bool(
        (scope or "private") == "public"
        and payload.get("reviewStatus") == "approved"
    )


def _withdrawn_ids() -> set[str]:
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE")
    try:
        conn = _connect()
        try:
            return {row[0] for row in conn.execute("SELECT story_id FROM withdrawals")}
        finally:
            conn.close()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE") from exc


def _story_versions() -> dict[str, list[dict]]:
    if not storage_ready:
        return {}
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT story_id, version, formal_text, previous_text, reason, approved_by, approved_at "
            "FROM story_versions ORDER BY story_id, version"
        ).fetchall()
    except Exception:
        return {}
    finally:
        conn.close()
    versions: dict[str, list[dict]] = defaultdict(list)
    for story_id, version, text, previous, reason, by, at in rows:
        versions[story_id].append({
            "version": version,
            "formalText": text,
            "previousText": previous,
            "reason": reason,
            "approvedBy": by,
            "at": at,
        })
    return versions


def _ext_of_mime(mime: str) -> str:
    m = (mime or "").lower()
    if "webm" in m:
        return ".webm"
    if "ogg" in m:
        return ".ogg"
    if "mp4" in m or "m4a" in m:
        return ".m4a"
    if "mp3" in m or "mpeg" in m:
        return ".mp3"
    if "wav" in m:
        return ".wav"
    return ".bin"


def _media_type_of_path(path: str) -> str:
    ext = Path(path).suffix.lower()
    return {
        ".webm": "audio/webm", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg", ".wav": "audio/wav",
    }.get(ext, "application/octet-stream")


def _row_to_record(data_json: str, has_audio: int, rid: str, owner: str = "", scope: str = "private") -> dict:
    try:
        rec = json.loads(data_json)
    except Exception:
        rec = {"id": rid}
    if has_audio:
        rec["audioUrl"] = "/api/records/" + rid + "/audio"
    rec["sync"] = "synced"
    rec["owner"] = owner or ""
    rec["scope"] = scope or "private"
    return rec


CONTRIBUTION_STATUSES = {"ready", "submitted", "approved", "rejected", "withdrawn"}


def _load_contribution(conn, rid: str):
    return conn.execute(
        "SELECT data_json, has_audio, owner, scope, updated_at FROM records WHERE id=?",
        (rid,),
    ).fetchone()


def _json_record(data_json: str) -> dict:
    try:
        payload = json.loads(data_json)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _content_changed(previous: dict, incoming: dict, has_new_audio: bool) -> bool:
    if has_new_audio:
        return True
    for key in REVIEW_SENSITIVE_FIELDS:
        if key in incoming and incoming.get(key) != previous.get(key):
            return True
    return False


def _same_audio_file(path: str, data: bytes) -> bool:
    if not path or not data:
        return False
    source = Path(path)
    try:
        if not source.is_file() or source.stat().st_size != len(data):
            return False
        with source.open("rb") as handle:
            offset = 0
            while True:
                chunk = handle.read(512 * 1024)
                if not chunk:
                    return offset == len(data)
                if data[offset:offset + len(chunk)] != chunk:
                    return False
                offset += len(chunk)
    except OSError:
        return False


def _submission_version(payload: dict) -> str:
    return str(payload.get("submissionVersion") or payload.get("submittedAt") or "")


def _save_contribution(conn, rid: str, payload: dict, scope: str) -> None:
    conn.execute(
        "UPDATE records SET data_json=?, scope=?, updated_at=? WHERE id=?",
        (json.dumps(payload, ensure_ascii=False), scope, int(time.time() * 1000), rid),
    )


def _record_keywords(payload: dict) -> list[str]:
    values: list[str] = []
    for key in ("title", "titleEn", "villageKey"):
        value = str(payload.get(key) or "").strip()
        if len(value) >= 2:
            values.append(value)
    for key in ("keywords", "topicKeys"):
        raw = payload.get(key)
        if isinstance(raw, list):
            values.extend(str(item).strip() for item in raw if len(str(item).strip()) >= 2)
    return list(dict.fromkeys(values))[:30]


def _finite_seconds(value: object) -> float | None:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) else None


def _published_record_story(
    rid: str,
    data_json: str,
    has_audio: int,
    owner: str,
    scope: str,
) -> dict | None:
    payload = _json_record(data_json)
    if scope != "public" or payload.get("reviewStatus") != "approved":
        return None
    words = payload.get("words") if isinstance(payload.get("words"), list) else []
    measured_end = 0.0
    for word in words:
        if isinstance(word, dict):
            measured_end = max(measured_end, _finite_seconds(word.get("end")) or 0.0)
    duration = max(0.0, _finite_seconds(payload.get("durationSec")) or 0.0) or measured_end
    text = str(payload.get("formalText") or payload.get("rawText") or "").strip()
    segments = []
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list):
        for segment in raw_segments:
            if not isinstance(segment, dict) or not str(segment.get("text") or "").strip():
                continue
            start = _finite_seconds(segment.get("start") or 0)
            end = _finite_seconds(segment.get("end") or 0)
            if start is None or end is None:
                continue
            start = max(0.0, start)
            keywords = segment.get("keywords")
            segments.append({
                "start": start,
                "end": max(start, end),
                "text": str(segment.get("text") or "")[:5000],
                "keywords": [str(item) for item in keywords if str(item).strip()]
                if isinstance(keywords, list) else [],
            })
    if not segments and text:
        segments.append({
            "start": 0.0,
            "end": max(1.0, duration),
            "text": text,
            "keywords": _record_keywords(payload),
        })
    if not segments:
        return None
    location = payload.get("location")
    if not (
        isinstance(location, dict)
        and isinstance(location.get("lat"), (int, float))
        and isinstance(location.get("lng"), (int, float))
    ):
        location = None
    return {
        "id": rid,
        "title": str(payload.get("title") or text[:40] or "Community contribution"),
        "titleEn": str(payload.get("titleEn") or payload.get("title") or ""),
        "villageKey": str(payload.get("villageKey") or "other"),
        "topicKeys": payload.get("topicKeys") if isinstance(payload.get("topicKeys"), list) else ["community"],
        "eraKey": str(payload.get("eraKey") or ""),
        "storyType": str(payload.get("storyType") or "oral"),
        "mood": str(payload.get("mood") or ""),
        "year": payload.get("year") if isinstance(payload.get("year"), int) else None,
        "languageKey": str(payload.get("languageKey") or "yue"),
        "teller": str(payload.get("teller") or owner or "Contributor"),
        "rolePlayed": False,
        "authorized": True,
        "consentRef": str(payload.get("consentRef") or ""),
        "scope": "public",
        "owner": owner,
        "publishedAt": payload.get("reviewedAt") or payload.get("submittedAt"),
        "reviewStatus": "approved",
        "location": location,
        "audio": f"api/records/{rid}/audio" if has_audio else None,
        "durationSec": max(duration, max(seg["end"] for seg in segments)),
        "durationSource": "measured",
        "segments": segments,
        "sourceRecordId": rid,
    }


def _published_record_stories(excluded: set[str]) -> list[dict]:
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE")
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT id, data_json, has_audio, owner, scope FROM records ORDER BY created_at DESC"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE") from exc
    stories = []
    for rid, data_json, has_audio, owner, scope in rows:
        if rid in excluded:
            continue
        story = _published_record_story(rid, data_json, has_audio, owner, scope)
        if story:
            stories.append(story)
    return stories


# ---------------------------------------------------------------------------
# 錄音端點（原始錄音只對擁有者和審核者開放）
# ---------------------------------------------------------------------------
@app.post("/api/records")
async def create_record(request: Request):
    _check_token(request)
    who = viewer(request)
    if who["role"] not in ("member", "admin"):
        raise HTTPException(status_code=403, detail="請登入後儲存錄音")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE: " + storage_reason)

    raw = await request.body()
    if len(raw) > MAX_RECORD_JSON + MAX_AUDIO_BYTES * 2:
        raise HTTPException(status_code=413, detail="錄音資料過大")
    try:
        payload = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="請求必須為 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="錄音資料格式錯誤")

    rid = str(payload.get("id") or uuid.uuid4().hex)
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if _static_story_for_id(rid):
        raise HTTPException(status_code=409, detail="錄音 ID 已保留給故事庫；請使用其他 ID")

    duration = payload.get("durationSec")
    if duration is not None:
        seconds = _finite_seconds(duration)
        if seconds is None or seconds < 0:
            raise HTTPException(status_code=400, detail="錄音時長必須是有限的非負數")

    audio_data_url = payload.pop("audioDataURL", None)
    audio_b64 = payload.pop("audioBase64", None) or ""
    if not audio_b64 and isinstance(audio_data_url, str) and ";base64," in audio_data_url:
        audio_b64 = audio_data_url.split(";base64,", 1)[1]

    audio_bytes = b""
    if audio_b64:
        try:
            audio_bytes = base64.b64decode(audio_b64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="音訊 base64 解碼失敗")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"音訊超過 {MAX_AUDIO_BYTES // (1024 * 1024)}MB 上限",
            )

    has_scope_intent = "requestedScope" in payload or "scope" in payload
    requested_scope = str(payload.get("requestedScope") or payload.get("scope") or "private")
    if requested_scope not in SCOPES:
        requested_scope = "private"
    scope = "private"
    # 擁有者一律由伺服器決定，避免前端偽造
    owner = who["email"]

    clean = {k: v for k, v in payload.items() if k not in ("audioDataURL", "audioBase64", "owner")}
    clean["id"] = rid
    clean["scope"] = scope
    clean["sync"] = "synced"
    created_at = int(payload.get("createdAt") or time.time() * 1000)
    updated_at = int(time.time() * 1000)
    mime = str(clean.get("mime") or "audio/webm")
    status = str(clean.get("status") or "done")
    source = str(clean.get("source") or "live")

    conn = _connect()
    try:
        with _db_lock:
            _lock_record(conn, rid)
            case_conflict = conn.execute(
                "SELECT id FROM records WHERE lower(id)=lower(?) AND id<>?",
                (rid, rid),
            ).fetchone()
            if case_conflict:
                raise HTTPException(
                    status_code=409,
                    detail="錄音 ID 與現有錄音衝突；ID 不可只以大小寫區分",
                )
            existing = conn.execute(
                "SELECT audio_path, has_audio, owner, data_json, scope, created_at "
                "FROM records WHERE id=?",
                (rid,),
            ).fetchone()
            if not existing and status != "done":
                raise HTTPException(
                    status_code=400,
                    detail="只會將已完成錄音寫入正式資料庫；草稿及待轉寫內容只保留在瀏覽器",
                )
            if existing and not _can_manage_record(existing[2], who):
                raise HTTPException(status_code=403, detail="此錄音屬於其他帳戶")
            if existing:
                owner = existing[2]
                scope = existing[4] or "private"
                created_at = int(existing[5])
                previous = _json_record(existing[3])
                if not has_scope_intent:
                    requested_scope = str(
                        previous.get("requestedScope") or scope or "private"
                    )
                # Omitted fields keep the content the reviewer actually saw.
                for key in REVIEW_SENSITIVE_FIELDS & previous.keys():
                    clean.setdefault(key, previous[key])
                for key in (
                    "scope", "contributionFlow", "requestedScope", "reviewStatus",
                    "submittedAt", "submissionVersion", "reviewedSubmissionVersion",
                    "reviewedBy", "reviewedAt", "reviewNote", "withdrawnAt", "consentRef",
                ):
                    if key in previous:
                        clean[key] = previous[key]
                    else:
                        clean.pop(key, None)
            else:
                clean["scope"] = "private"
                clean["requestedScope"] = requested_scope
                clean["reviewStatus"] = "ready"
                clean.pop("submittedAt", None)
                clean.pop("submissionVersion", None)
                clean.pop("reviewedSubmissionVersion", None)
                clean.pop("reviewedBy", None)
                clean.pop("reviewedAt", None)
                clean.pop("reviewNote", None)
                clean.pop("withdrawnAt", None)
            clean["owner"] = owner
            audio_changed = bool(audio_bytes) and not _same_audio_file(
                str(existing[0]) if existing and existing[0] else "",
                audio_bytes,
            )
            content_changed = (
                _content_changed(previous, payload, audio_changed)
                if existing else False
            )
            previous_review = str(previous.get("reviewStatus") or "") if existing else ""
            if existing and content_changed and previous_review in ("submitted", "approved"):
                scope = "private"
                clean["scope"] = "private"
                clean["reviewStatus"] = "ready"
                clean.pop("submissionVersion", None)
                clean.pop("reviewedSubmissionVersion", None)
                clean.pop("submittedAt", None)
                clean.pop("reviewedBy", None)
                clean.pop("reviewedAt", None)
                clean.pop("reviewNote", None)
            elif (
                existing and previous_review == "approved"
                and has_scope_intent
                and SCOPE_ORDER[requested_scope] < SCOPE_ORDER.get(scope, SCOPE_ORDER["public"])
            ):
                scope = requested_scope
                clean["scope"] = scope
                clean["requestedScope"] = requested_scope
                clean["reviewStatus"] = "ready"
                clean.pop("submissionVersion", None)
                clean.pop("reviewedSubmissionVersion", None)
                clean.pop("submittedAt", None)
                clean.pop("reviewedBy", None)
                clean.pop("reviewedAt", None)
                clean.pop("reviewNote", None)
            audio_path, has_audio = "", 0
            previous_audio_path = str(existing[0]) if existing and existing[0] else ""
            new_audio_path = ""
            if audio_bytes:
                # Media filenames are independent of client-supplied record IDs.
                # This avoids case-insensitive filesystem aliases sharing one file.
                audio_path = str(RECORDS_DIR / (uuid.uuid4().hex + _ext_of_mime(mime)))
                new_audio_path = audio_path
                tmp = Path(audio_path + ".tmp")
                tmp.write_bytes(audio_bytes)
                tmp.replace(audio_path)
                has_audio = 1
            elif existing and existing[0]:
                audio_path, has_audio = existing[0], existing[1]
            try:
                conn.execute(
                    """INSERT INTO records
                       (id, created_at, updated_at, status, source, has_audio, audio_path, data_json, owner, scope)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         created_at=excluded.created_at,
                         updated_at=excluded.updated_at,
                         status=excluded.status,
                         source=excluded.source,
                         has_audio=excluded.has_audio,
                         audio_path=excluded.audio_path,
                         data_json=excluded.data_json,
                         owner=excluded.owner,
                         scope=excluded.scope""",
                    (rid, created_at, updated_at, status, source, has_audio, audio_path,
                     json.dumps(clean, ensure_ascii=False), owner, scope),
                )
                conn.commit()
            except Exception:
                if new_audio_path:
                    Path(new_audio_path).unlink(missing_ok=True)
                raise
            if new_audio_path and previous_audio_path and new_audio_path != previous_audio_path:
                Path(previous_audio_path).unlink(missing_ok=True)
    finally:
        conn.close()

    result = dict(clean)
    if has_audio:
        result["audioUrl"] = "/api/records/" + rid + "/audio"
    return {"ok": True, "id": rid, "savedAt": updated_at, "record": result}


@app.get("/api/records")
async def list_records(request: Request, response: Response):
    _check_token(request)
    response.headers["Cache-Control"] = "no-store"
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE: " + storage_reason)
    who = viewer(request)
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, data_json, has_audio, owner, scope FROM records ORDER BY created_at DESC"
        ).fetchall()
    finally:
        conn.close()
    excluded = _withdrawn_ids()
    records = [
        _row_to_record(data_json, has_audio, rid, owner, scope)
        for rid, data_json, has_audio, owner, scope in rows
        if _can_read_record(owner, who, data_json, scope, rid, excluded)
    ]
    return {"records": records, "count": len(records), "mode": STORAGE_MODE}


@app.get("/api/records/{rid}/audio")
async def get_record_audio(rid: str, request: Request):
    _check_token(request)
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE")
    # Invited staging authenticates media with the same host-only cookie as the API.
    token_q = None if OIDC.enabled else request.query_params.get("token")
    payload = verify_token(token_q) if token_q else None
    who = ({"email": str(payload.get("email") or "").lower(),
            "role": payload.get("role") or "member",
            "name": payload.get("name") or ""} if payload else viewer(request))
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT audio_path, has_audio, owner, data_json, scope FROM records WHERE id=?", (rid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="音訊檔不存在")
    if not _can_read_record(row[2], who, row[3], row[4], rid, _withdrawn_ids()):
        raise HTTPException(status_code=403, detail="未獲授權收聽此錄音")
    if not row[1] or not row[0] or not Path(row[0]).is_file():
        raise HTTPException(status_code=404, detail="音訊檔不存在")
    return FileResponse(
        row[0], media_type=_media_type_of_path(row[0]), headers={"Cache-Control": "no-store"}
    )


@app.get("/api/records/{rid}")
async def get_record(rid: str, request: Request, response: Response):
    _check_token(request)
    response.headers["Cache-Control"] = "no-store"
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE")
    who = viewer(request)
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT data_json, has_audio, owner, scope FROM records WHERE id=?", (rid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="找不到該錄音")
    if not _can_read_record(row[2], who, row[0], row[3], rid, _withdrawn_ids()):
        raise HTTPException(status_code=403, detail="未獲授權查看此錄音")
    return _row_to_record(row[0], row[1], rid, row[2], row[3])


@app.delete("/api/records/{rid}")
async def delete_record(rid: str, request: Request):
    """實體刪除：音訊檔 + 資料庫列，並留下不含個人資料的刪除稽核紀錄。"""
    _check_token(request)
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="STORAGE_UNAVAILABLE: " + storage_reason)

    who = viewer(request)
    deleted_at = datetime.now(timezone.utc).isoformat()
    log_id = uuid.uuid4().hex
    conn = _connect()
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT audio_path, owner FROM records WHERE id=?", (rid,)
            ).fetchone()
            if not row:
                return {"ok": True, "id": rid, "serverHad": False, "deletedAt": deleted_at}
            if not _can_manage_record(row[1], who):
                raise HTTPException(status_code=403, detail="只可刪除自己的錄音")

            audio_removed = False
            if row[0]:
                path = Path(row[0])
                if path.is_file():
                    path.unlink()
                    audio_removed = True
            conn.execute("DELETE FROM records WHERE id=?", (rid,))
            conn.execute(
                """INSERT INTO deletion_events
                   (log_id, record_id, deleted_at, audio_removed, text_removed)
                   VALUES (?, ?, ?, ?, ?)""",
                (log_id, rid, deleted_at, int(audio_removed), 1),
            )
            conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "id": rid,
        "serverHad": True,
        "audioRemoved": audio_removed,
        "textRemoved": True,
        "deletedAt": deleted_at,
        "deletionLogId": log_id,
    }


# ---------------------------------------------------------------------------
# Contributor submission and moderation
# ---------------------------------------------------------------------------
@app.post("/api/contributions/{rid}/submit")
async def submit_contribution(rid: str, request: Request):
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="提交服務未就緒")
    who = viewer(request)
    if who["role"] not in ("member", "admin") or not who["email"]:
        raise HTTPException(status_code=401, detail="請先以受邀帳戶登入")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if body.get("transcriptConfirmed") is not True:
        raise HTTPException(status_code=400, detail="提交前必須先確認逐字稿")
    requested_scope = str(body.get("requestedScope") or "private")
    if requested_scope not in SCOPES:
        raise HTTPException(status_code=400, detail="無效的分享範圍")
    policy_version = str(body.get("policyVersion") or "")
    expected_policy = str(load_data().get("consentPolicyVersion") or "")

    conn = _connect()
    try:
        with _db_lock:
            _lock_record(conn, rid)
            row = _load_contribution(conn, rid)
            if not row:
                raise HTTPException(status_code=404, detail="找不到該錄音")
            payload = _json_record(row[0])
            owner = row[2] or payload.get("owner") or ""
            if who["role"] != "admin" and owner != who["email"]:
                raise HTTPException(status_code=403, detail="只可提交自己的錄音")
            if not policy_version or policy_version != expected_policy:
                raise HTTPException(status_code=400, detail="同意書版本已變更，請重新確認")
            if payload.get("status") != "done":
                raise HTTPException(status_code=409, detail="只有已完成錄音可以提交")
            if payload.get("consentRef") != expected_policy:
                raise HTTPException(status_code=409, detail="錄音缺少目前版本的同意記錄")
            if not (payload.get("formalText") or payload.get("rawText")):
                raise HTTPException(status_code=409, detail="提交前必須有逐字稿")
            if payload.get("reviewStatus") == "withdrawn" or conn.execute(
                "SELECT 1 FROM withdrawals WHERE story_id=?", (rid,)
            ).fetchone():
                raise HTTPException(status_code=409, detail="已撤回的錄音不可重新提交")
            if payload.get("reviewStatus") == "submitted":
                raise HTTPException(status_code=409, detail="此錄音已在待審核佇列")
            payload["scope"] = "private"
            payload["requestedScope"] = requested_scope
            payload["reviewStatus"] = "submitted"
            payload["submittedAt"] = datetime.now(timezone.utc).isoformat()
            payload["submissionVersion"] = uuid.uuid4().hex
            payload["reviewedBy"] = None
            payload["reviewedAt"] = None
            payload["reviewNote"] = None
            payload.pop("reviewedSubmissionVersion", None)
            _save_contribution(conn, rid, payload, "private")
            conn.commit()
            updated = _load_contribution(conn, rid)
    finally:
        conn.close()
    data_json, has_audio, owner, scope, _updated_at = updated
    record = _row_to_record(data_json, has_audio, rid, owner, scope)
    record["id"] = rid
    return {"ok": True, "record": record}


@app.get("/api/contributions")
async def list_contributions(request: Request, status: str = "submitted"):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="審核服務未就緒")
    who = viewer(request)
    if who["role"] != "admin":
        raise HTTPException(status_code=403, detail="只有審核員可以查看待審核內容")
    if status not in CONTRIBUTION_STATUSES:
        raise HTTPException(status_code=400, detail="無效的審核狀態")
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, data_json, has_audio, owner, scope FROM records ORDER BY created_at DESC"
        ).fetchall()
    finally:
        conn.close()
    records = []
    for rid, data_json, has_audio, owner, scope in rows:
        payload = _json_record(data_json)
        if payload.get("reviewStatus") != status:
            continue
        record = _row_to_record(data_json, has_audio, rid, owner, scope)
        record["id"] = rid
        records.append(record)
    return {"records": records, "count": len(records), "status": status}


@app.get("/api/contributions/{rid}")
async def get_contribution(rid: str, request: Request):
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="提交服務未就緒")
    who = viewer(request)
    conn = _connect()
    try:
        row = _load_contribution(conn, rid)
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="找不到該錄音")
    if who["role"] != "admin" and (not who["email"] or row[2] != who["email"]):
        raise HTTPException(status_code=403, detail="未獲授權查看此提交")
    data_json, has_audio, owner, scope, _updated_at = row
    record = _row_to_record(data_json, has_audio, rid, owner, scope)
    record["id"] = rid
    return record


@app.post("/api/contributions/{rid}/review")
async def review_contribution(rid: str, request: Request):
    if not RECORD_ID_RE.match(rid):
        raise HTTPException(status_code=400, detail="無效的錄音 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="審核服務未就緒")
    who = viewer(request)
    if who["role"] != "admin":
        raise HTTPException(status_code=403, detail="只有審核員可以處理提交")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if not isinstance(body.get("approved"), bool):
        raise HTTPException(status_code=400, detail="approved 必須是 JSON boolean")
    approved = body["approved"]
    approved_scope = str(body.get("approvedScope") or "private")
    if approved_scope not in SCOPES:
        raise HTTPException(status_code=400, detail="無效的核准分享範圍")
    reviewed_version = str(
        body.get("submissionVersion") or body.get("submittedAt") or ""
    ).strip()
    if not reviewed_version:
        raise HTTPException(status_code=400, detail="審核必須指定已查看的提交版本")
    note = str(body.get("note") or "")[:400]
    conn = _connect()
    try:
        with _db_lock:
            _lock_record(conn, rid)
            row = _load_contribution(conn, rid)
            if not row:
                raise HTTPException(status_code=404, detail="找不到該錄音")
            payload = _json_record(row[0])
            if payload.get("reviewStatus") != "submitted":
                raise HTTPException(status_code=409, detail="此錄音不在待審核狀態")
            if conn.execute(
                "SELECT 1 FROM withdrawals WHERE story_id=?", (rid,)
            ).fetchone():
                raise HTTPException(status_code=409, detail="已撤回的錄音不可審核")
            current_version = _submission_version(payload)
            if not current_version or reviewed_version != current_version:
                raise HTTPException(
                    status_code=409,
                    detail="提交版本已更新；請重新載入並核對最新內容",
                )
            requested_scope = str(payload.get("requestedScope") or "private")
            scope_order = {"private": 0, "family": 1, "community": 2, "public": 3}
            if approved and scope_order[approved_scope] > scope_order.get(requested_scope, 0):
                raise HTTPException(
                    status_code=409,
                    detail="審核不可擴大長者原本同意的分享範圍",
                )
            now = datetime.now(timezone.utc).isoformat()
            payload["reviewStatus"] = "approved" if approved else "rejected"
            payload["scope"] = approved_scope if approved else "private"
            payload["reviewedBy"] = who["email"]
            payload["reviewedAt"] = now
            payload["reviewNote"] = note
            payload["reviewedSubmissionVersion"] = current_version
            _save_contribution(conn, rid, payload, payload["scope"])
            conn.commit()
            updated = _load_contribution(conn, rid)
    finally:
        conn.close()
    data_json, has_audio, owner, scope, _updated_at = updated
    record = _row_to_record(data_json, has_audio, rid, owner, scope)
    record["id"] = rid
    return {"ok": True, "approved": approved, "record": record}


# ---------------------------------------------------------------------------
# 故事庫（按授權＋分享範圍＋未撤回過濾）與問答
# ---------------------------------------------------------------------------
def parse_bbox(raw: str | None):
    """解析 west,south,east,north；無參數代表不过滤，格式错误返回 400。"""
    if raw is None or raw == "":
        return None
    parts = str(raw).split(",")
    if len(parts) != 4:
        raise HTTPException(status_code=400, detail="bbox 需為 west,south,east,north")
    try:
        west, south, east, north = (float(part.strip()) for part in parts)
    except ValueError:
        raise HTTPException(status_code=400, detail="bbox 必須是四個數字")
    if not (-180 <= west <= 180 and -180 <= east <= 180 and
            -90 <= south <= 90 and -90 <= north <= 90 and west < east and south < north):
        raise HTTPException(status_code=400, detail="bbox 範圍不合法")
    return (west, south, east, north)


def clip_to_bbox(stories: list[dict], bbox) -> list[dict]:
    """視口裁剪：地圖與問答都用這一份結果，不各寫一套。"""
    if not bbox:
        return list(stories)
    result = []
    for story in stories:
        loc = story.get("location") or {}
        lat, lng = loc.get("lat"), loc.get("lng")
        if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
            continue
        if bbox[0] <= lng <= bbox[2] and bbox[1] <= lat <= bbox[3]:
            result.append(story)
    return result


def current_visible_stories(request: Request) -> list[dict]:
    """全站唯一的可見故事集合。

    授權／分享範圍／撤回由 story_corpus.visible_stories 判定；這裡只補上
    audioUrl、transcriptOnly 與更正版本等顯示欄位。地圖與問答都從這一份
    出發，避免「問答說找到 3 則、地圖只有 1 個點」的口徑分叉。
    """
    who = viewer(request)
    excluded = _withdrawn_ids()
    versions = _story_versions()
    result = []
    candidates = all_stories() + _published_record_stories(excluded)
    seen_ids: set[str] = set()
    for story in candidates:
        story_id = str(story.get("id") or "")
        if not story_id or story_id in seen_ids:
            continue
        if not is_visible(story, who["email"], who["role"], excluded):
            continue
        seen_ids.add(story_id)
        item = dict(story)
        item["audioUrl"] = ("/" + str(story["audio"]).lstrip("/")) if story.get("audio") else None
        item["transcriptOnly"] = not bool(story.get("audio"))
        if versions.get(story["id"]):
            item["versions"] = versions[story["id"]]
            item["correctedText"] = versions[story["id"]][-1]["formalText"]
        result.append(item)
    return result


@app.get("/api/stories")
async def list_stories(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    bbox = parse_bbox(request.query_params.get("bbox"))
    visible = current_visible_stories(request)
    stories = clip_to_bbox(visible, bbox)
    data = load_data()
    result = {
        "stories": stories,
        "count": len(stories),
        "visibleCount": len(stories),
        "visibleIds": [str(s["id"]) for s in stories],
        "contentVersion": data.get("contentVersion"),
        "consentPolicyVersion": data.get("consentPolicyVersion"),
    }
    if bbox:
        result["bbox"] = list(bbox)
    return result


@app.post("/api/ask-village")
async def ask_village(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    question = str(body.get("question") or body.get("query") or "")[:MAX_QUESTION_LEN]
    lang = str(body.get("lang") or "zh-HK")
    if lang not in ("zh-HK", "zh-CN", "en"):
        lang = "zh-HK"
    who = viewer(request)
    bbox = parse_bbox(body.get("bbox"))
    scope = clip_to_bbox(current_visible_stories(request), bbox)
    # 客戶端的類型／年代等篩選只能收窄可見集合，不能繞過授權或撤回。
    # 空陣列代表目前沒有故事，與未傳此欄位（全域）不同。
    if "storyIds" in body:
        story_ids = body["storyIds"]
        if not isinstance(story_ids, list) or not all(isinstance(sid, str) for sid in story_ids):
            raise HTTPException(status_code=400, detail="storyIds 必須是故事 ID 字串陣列")
        selected = set(story_ids)
        scope = [s for s in scope if str(s["id"]) in selected]
    result = retrieve_answer(question, lang=lang, stories=scope)
    result["rank"] = who["role"]
    result["visibleCount"] = len(scope)
    result["visibleIds"] = [str(s["id"]) for s in scope]
    if bbox:
        result["bbox"] = list(bbox)
    return result


# ---------------------------------------------------------------------------
# 帳戶：電郵驗證碼 / 學校帳號
# ---------------------------------------------------------------------------
@app.post("/api/auth/request-code")
async def request_code(request: Request):
    if OIDC.enabled:
        raise HTTPException(status_code=404, detail="LEGACY_LOGIN_DISABLED")
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = str(body.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="請輸入有效電郵地址")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="信箱驗證暫不可用（儲存層未就緒）")

    code = f"{secrets.randbelow(1000000):06d}"
    now = time.time()
    conn = _connect()
    try:
        with _db_lock:
            conn.execute(
                "INSERT INTO auth_codes (email, code_hash, expires_at, attempts, created_at) "
                "VALUES (?, ?, ?, 0, ?) "
                "ON CONFLICT(email) DO UPDATE SET "
                "code_hash=excluded.code_hash, expires_at=excluded.expires_at, "
                "attempts=excluded.attempts, created_at=excluded.created_at",
                (email, _email_hash(code), now + 600, now),
            )
            conn.commit()
    finally:
        conn.close()

    response = {"ok": True, "expires_in": 600}
    if DEMO_AUTH:
        # 黑客松示範：未接 SMTP，直接把驗證碼回傳並在介面標明「不會寄出電郵」
        response["dev_code"] = code
        response["demo"] = True
    return response


@app.post("/api/auth/verify")
async def verify_login(request: Request):
    if OIDC.enabled:
        raise HTTPException(status_code=404, detail="LEGACY_LOGIN_DISABLED")
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = str(body.get("email") or "").strip().lower()
    school_id = str(body.get("school_id") or "").strip()
    password = str(body.get("password") or "")
    code = str(body.get("code") or "").strip()
    wants_admin = bool(body.get("admin"))

    if not email and school_id:
        email = school_id if "@" in school_id else f"{re.sub(r'[^a-zA-Z0-9._-]', '', school_id)}@school.demo"

    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="請輸入有效電郵地址")

    demo_path = False
    if code:
        if not storage_ready:
            raise HTTPException(status_code=503, detail="驗證服務未就緒")
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT code_hash, expires_at, attempts FROM auth_codes WHERE email=?", (email,)
            ).fetchone()
            if row and row[1] < int(time.time()):
                raise HTTPException(status_code=400, detail="驗證碼已過期，請重新發送")
            if row and row[2] >= 5:
                raise HTTPException(status_code=429, detail="嘗試次數過多，請重新發送驗證碼")
            if not row or not hmac.compare_digest(row[0], _email_hash(code)):
                if row:
                    with _db_lock:
                        conn.execute("UPDATE auth_codes SET attempts=attempts+1 WHERE email=?", (email,))
                        conn.commit()
                raise HTTPException(status_code=400, detail="驗證碼不正確")
            with _db_lock:
                conn.execute("DELETE FROM auth_codes WHERE email=?", (email,))
                conn.commit()
        finally:
            conn.close()
    elif school_id and password:
        if not DEMO_AUTH:
            raise HTTPException(status_code=401, detail="學校帳號登入未啟用")
        demo_path = True
    else:
        raise HTTPException(status_code=400, detail="請提供驗證碼或學校帳號")

    role = "admin" if email in ADMIN_EMAILS else "member"
    if wants_admin and DEMO_AUTH and DEMO_ALLOW_ADMIN and role != "admin":
        role = "admin"
        demo_path = True

    name = school_id or email.split("@")[0]
    school = "示範學校" if school_id else ""

    if storage_ready:
        conn = _connect()
        try:
            with _db_lock:
                conn.execute(
                    "INSERT INTO users (email, name, school, role, created_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(email) DO UPDATE SET "
                    "name=excluded.name, school=excluded.school, role=excluded.role, "
                    "created_at=excluded.created_at",
                    (email, name, school, role, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
        finally:
            conn.close()

    return {
        "token": make_token(email, role, name, school),
        "email": email,
        "role": role,
        "name": name,
        "school": school,
        "demo": demo_path or DEMO_AUTH,
    }


# ---------------------------------------------------------------------------
# 直接 Google OIDC（伺服器端驗證）＋邀請白名單
# ---------------------------------------------------------------------------
@app.get("/api/auth/oidc/status")
async def oidc_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    result = auth_oidc.status(OIDC)
    session = _oidc_session(request) if OIDC.enabled else None
    if session:
        identity, expires_at = session
        result["session"] = {
            "email": identity.email,
            "name": identity.name,
            "ownerId": identity.owner_id,
            "role": identity.role,
            "expiresAt": expires_at,
            "oidc": True,
        }
    else:
        result["session"] = None
    return result


@app.get("/api/auth/oidc/login")
async def oidc_login(next: str = auth_oidc.DEFAULT_NEXT):
    if not OIDC.enabled:
        raise HTTPException(status_code=404, detail="OIDC_DISABLED")
    try:
        url, cookie, max_age = auth_oidc.begin_login(OIDC, next)
    except auth_oidc.OIDCError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(
        auth_oidc.STATE_COOKIE,
        cookie,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=OIDC.secure_cookie,
        path="/api/auth/oidc",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/auth/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    if not OIDC.enabled:
        raise HTTPException(status_code=404, detail="OIDC_DISABLED")
    cookie = request.cookies.get(auth_oidc.STATE_COOKIE, "")
    fallback_next = auth_oidc.cookie_next(OIDC, cookie)
    try:
        identity, next_path = auth_oidc.complete_login(
            OIDC,
            code=code,
            state=state,
            cookie_value=cookie,
            provider_error=error,
        )
    except auth_oidc.OIDCError as exc:
        response = RedirectResponse(
            auth_oidc.error_target(fallback_next, exc.code), status_code=302
        )
        response.delete_cookie(auth_oidc.STATE_COOKIE, path="/api/auth/oidc")
        response.headers["Cache-Control"] = "no-store"
        return response
    response = RedirectResponse(next_path, status_code=302)
    response.delete_cookie(auth_oidc.STATE_COOKIE, path="/api/auth/oidc")
    response.set_cookie(
        OIDC.session_cookie,
        auth_oidc.make_session(OIDC, identity),
        max_age=OIDC.session_ttl,
        httponly=True,
        samesite="strict",
        secure=OIDC.secure_cookie,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/auth/oidc/logout", status_code=204)
async def oidc_logout(request: Request):
    if not OIDC.enabled:
        raise HTTPException(status_code=404, detail="OIDC_DISABLED")
    _require_oidc_origin(request)
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(OIDC.session_cookie, path="/", secure=OIDC.secure_cookie, httponly=True, samesite="strict")
    return response


# ---------------------------------------------------------------------------
# 更正（申請 → 審核 → 新版本；原文保留）
# ---------------------------------------------------------------------------
@app.post("/api/corrections")
async def create_correction(request: Request):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="更正服務未就緒")
    try:
        body = await request.json()
    except Exception:
        body = {}
    target_id = str(body.get("target_id") or "").strip()
    proposed = str(body.get("proposed_text") or "").strip()
    if not target_id or len(proposed) < 2:
        raise HTTPException(status_code=400, detail="請提供更正對象與建議內容")
    if len(proposed) > 2000:
        raise HTTPException(status_code=413, detail="建議內容過長")

    who = viewer(request)
    entry_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with _db_lock:
            conn.execute(
                """INSERT INTO corrections
                   (id, target_id, target_kind, field, current_text, proposed_text, reason,
                    status, submitted_by, submitted_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)""",
                (
                    entry_id, target_id, str(body.get("target_kind") or "story"),
                    str(body.get("field") or "other"), str(body.get("current_text") or "")[:4000],
                    proposed, str(body.get("reason") or "")[:400],
                    who["email"] or "visitor", now,
                ),
            )
            conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": entry_id, "status": "submitted", "submittedAt": now}


@app.get("/api/corrections")
async def list_corrections(request: Request):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="更正服務未就緒")
    who = viewer(request)
    conn = _connect()
    try:
        if who["role"] == "admin":
            rows = conn.execute(
                "SELECT id, target_id, target_kind, field, current_text, proposed_text, reason, "
                "status, submitted_by, submitted_at, reviewed_by, reviewed_at, new_version "
                "FROM corrections ORDER BY submitted_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, target_id, target_kind, field, current_text, proposed_text, reason, "
                "status, submitted_by, submitted_at, reviewed_by, reviewed_at, new_version "
                "FROM corrections WHERE submitted_by=? ORDER BY submitted_at DESC",
                (who["email"] or "visitor",),
            ).fetchall()
    finally:
        conn.close()
    keys = ["id", "target_id", "target_kind", "field", "current_text", "proposed_text",
            "reason", "status", "submitted_by", "submitted_at", "reviewed_by",
            "reviewed_at", "new_version"]
    return {"corrections": [dict(zip(keys, row)) for row in rows]}


@app.post("/api/corrections/{correction_id}/review")
async def review_correction(correction_id: str, request: Request):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="更正服務未就緒")
    who = viewer(request)
    if who["role"] != "admin":
        raise HTTPException(status_code=403, detail="只有管理員可以審核更正")

    try:
        body = await request.json()
    except Exception:
        body = {}
    approve = bool(body.get("approve"))
    note = str(body.get("note") or "")[:400]
    now = datetime.now(timezone.utc).isoformat()

    conn = _connect()
    try:
        row = conn.execute(
            "SELECT target_id, target_kind, current_text, proposed_text, reason, status "
            "FROM corrections WHERE id=?", (correction_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="找不到此更正申請")
        if row[5] != "submitted":
            raise HTTPException(status_code=409, detail="此申請已審核")

        new_version = None
        if approve:
            new_version = conn.execute(
                "SELECT COUNT(*) FROM story_versions WHERE story_id=?", (row[0],)
            ).fetchone()[0] + 2
            with _db_lock:
                conn.execute(
                    """INSERT INTO story_versions
                       (story_id, version, formal_text, previous_text, reason, approved_by, approved_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (row[0], new_version, row[3], row[2], row[4], who["email"], now),
                )
                if is_postgres():
                    record_update = (
                        "UPDATE records SET data_json=CAST(jsonb_set(CAST(data_json AS jsonb), "
                        "'{formalText}', COALESCE(to_jsonb(CAST(? AS text)), 'null'::jsonb)) AS text), "
                        "updated_at=? WHERE id=?"
                    )
                else:
                    record_update = (
                        "UPDATE records SET data_json=json_set(data_json, '$.formalText', ?), "
                        "updated_at=? WHERE id=?"
                    )
                conn.execute(record_update, (row[3], int(time.time() * 1000), row[0]))
                conn.execute(
                    "UPDATE corrections SET status='approved', reviewed_by=?, reviewed_at=?, new_version=? WHERE id=?",
                    (who["email"], now, new_version, correction_id),
                )
                conn.commit()
        else:
            with _db_lock:
                conn.execute(
                    "UPDATE corrections SET status='rejected', reviewed_by=?, reviewed_at=? WHERE id=?",
                    (who["email"], now, correction_id),
                )
                conn.commit()
    finally:
        conn.close()

    return {"ok": True, "id": correction_id, "approved": approve,
            "newVersion": new_version, "note": note}


# ---------------------------------------------------------------------------
# 撤回 / 同意 / 稽核
# ---------------------------------------------------------------------------
@app.post("/api/stories/{story_id}/withdraw")
async def withdraw_story(story_id: str, request: Request):
    who = viewer(request)
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", story_id):
        raise HTTPException(status_code=400, detail="無效的故事 ID")
    if not storage_ready:
        raise HTTPException(status_code=503, detail="撤回服務未就緒")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="撤回資料格式錯誤")
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with _db_lock:
            static_story = _static_story_for_id(story_id)
            record_row = None
            if static_story:
                # A legacy recording with this ID cannot grant corpus authority.
                if who["role"] != "admin":
                    raise HTTPException(status_code=403, detail="只有審核者可以撤回示範故事")
                story_id = str(static_story["id"])
            _lock_record(conn, story_id)
            if not static_story:
                record_row = conn.execute(
                    "SELECT data_json, has_audio, owner, scope FROM records WHERE id=?",
                    (story_id,),
                ).fetchone()
                if not record_row:
                    raise HTTPException(status_code=404, detail="找不到故事")
                if not _can_manage_record(record_row[2], who):
                    raise HTTPException(status_code=403, detail="只可撤回自己的故事")
            existing_withdrawal = conn.execute(
                "SELECT withdrawn_at FROM withdrawals WHERE story_id=?",
                (story_id,),
            ).fetchone()
            if existing_withdrawal:
                now = existing_withdrawal[0]
            else:
                conn.execute(
                    "INSERT INTO withdrawals (story_id, withdrawn_at, by_user, reason) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(story_id) DO NOTHING",
                    (story_id, now, who["email"] or "visitor", str(body.get("reason") or "")[:400]),
                )
                now = conn.execute(
                    "SELECT withdrawn_at FROM withdrawals WHERE story_id=?", (story_id,)
                ).fetchone()[0]
            if record_row:
                payload = _json_record(record_row[0])
                payload["reviewStatus"] = "withdrawn"
                payload["scope"] = "private"
                payload["requestedScope"] = "private"
                payload["withdrawnAt"] = now
                _save_contribution(conn, story_id, payload, "private")
            conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": story_id, "withdrawnAt": now}


@app.post("/api/audit")
async def write_audit(request: Request):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="稽核服務未就緒")
    try:
        body = await request.json()
    except Exception:
        body = {}
    who = viewer(request)
    log_id = uuid.uuid4().hex
    # 指標事件只允許數值／ID／模式欄位，拒絕逐字稿、標題等自由文字。
    metric_keys = ("storyId", "durationMs", "ratio", "zoom", "engine",
                   "view", "source", "count", "event")
    meta = {k: v for k, v in (body.get("meta") or {}).items()
            if k in ("from", "to", "note", "targetId", "version", "synced") + metric_keys}
    conn = _connect()
    try:
        with _db_lock:
            conn.execute(
                "INSERT INTO audit_log (log_id, at, action, actor, role, meta_json) VALUES (?, ?, ?, ?, ?, ?)",
                (log_id, datetime.now(timezone.utc).isoformat(), str(body.get("action") or "")[:80],
                 who["email"] or "visitor", who["role"], json.dumps(meta, ensure_ascii=False)),
            )
            conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": log_id}


@app.post("/api/consent")
async def write_consent(request: Request):
    if not storage_ready:
        raise HTTPException(status_code=503, detail="同意記錄服務未就緒")
    try:
        body = await request.json()
    except Exception:
        body = {}
    who = viewer(request)
    entry_id = uuid.uuid4().hex
    conn = _connect()
    try:
        with _db_lock:
            conn.execute(
                "INSERT INTO consent_log (id, at, action, target_id, actor, policy_version, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry_id, datetime.now(timezone.utc).isoformat(),
                 str(body.get("action") or "")[:80], str(body.get("targetId") or "")[:64],
                 who["email"] or "visitor", str(body.get("policyVersion") or "")[:64],
                 json.dumps({k: body.get(k) for k in ("to", "from", "reason") if body.get(k) is not None},
                            ensure_ascii=False)),
            )
            conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": entry_id}


# ---------------------------------------------------------------------------
# 健康檢查
# ---------------------------------------------------------------------------
@app.get("/api/health")
async def health_check():
    llm_ready = gemini_client is not None
    stt_ready = stt_client is not None
    try:
        story_count = len(load_data().get("stories") or [])
    except Exception:
        story_count = 0
    if stt_ready and llm_ready:
        ai_status = "online"
    elif stt_ready or llm_ready or storage_ready:
        ai_status = "degraded"
    else:
        ai_status = "offline"
    ready = not DATABASE_REQUIRED or (storage_ready and lab_storage_ready)
    health = {
        "status": "ok" if ready else "unavailable",
        "version": APP_VERSION,
        "ai_status": ai_status,
        "stt_ready": stt_ready,
        "stt_reason": stt_reason,
        "gemini_ready": llm_ready,
        "llm_ready": llm_ready,
        "storage_ready": storage_ready,
        "storage_reason": storage_reason,
        "lab_storage_ready": lab_storage_ready,
        "lab_storage_reason": lab_storage_reason,
        "storage_mode": STORAGE_MODE,
        "database_backend": backend_name(),
        "records_count": _records_count(),
        "ask_village_ready": story_count > 0,
        "story_count": story_count,
        "allowed_origins": len(ALLOWED_ORIGINS),
    }
    if not ready:
        return JSONResponse(health, status_code=503)
    return health


# ---------------------------------------------------------------------------
# 轉寫
# ---------------------------------------------------------------------------
@app.post("/api/process")
async def process_audio(request: Request, file: UploadFile = File(None)):
    is_live_upload = file is not None

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_AUDIO_BYTES + 1024 * 1024:
        raise HTTPException(status_code=413, detail="音訊超過大小上限")

    if is_live_upload:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(512 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_AUDIO_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"音訊超過 {MAX_AUDIO_BYTES // (1024 * 1024)}MB 上限，請縮短錄音。",
                )
            chunks.append(chunk)
        content = b"".join(chunks)
        if not content:
            raise HTTPException(status_code=400, detail="未收到有效的現場音訊內容。")
        filename = file.filename or ""
        content_type = file.content_type or ""
    else:
        demo_asset = "assets/Demo Story.wav"
        if not any(
            story.get("audio") == demo_asset
            for story in current_visible_stories(request)
        ):
            raise HTTPException(status_code=404, detail="找不到故事音訊")
        demo_paths = [
            f"frontend/{demo_asset}",
            demo_asset,
            "Demo Story.wav",
        ]
        content = b""
        filename = ""
        content_type = ""
        for path in demo_paths:
            if os.path.exists(path):
                with open(path, "rb") as handle:
                    content = handle.read(MAX_AUDIO_BYTES + 1)
                filename = path
                content_type = "audio/wav"
                break
        if not content:
            raise HTTPException(status_code=404, detail="示範故事音訊檔案不存在。")
        if len(content) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="示範音訊超過大小上限。")

    # 誠實原則：無憑證時絕不冒充已轉寫
    if not stt_client:
        raise HTTPException(
            status_code=503,
            detail="STT_UNCONFIGURED: 未設定 Google Cloud 憑證，錄音已保存為待轉寫。",
        )

    encoding = speech.RecognitionConfig.AudioEncoding.ENCODING_UNSPECIFIED
    sample_rate = 16000
    name_lower = filename.lower()
    if "webm" in name_lower or "webm" in content_type:
        encoding = speech.RecognitionConfig.AudioEncoding.WEBM_OPUS
        sample_rate = 48000
    elif "ogg" in name_lower or "ogg" in content_type:
        encoding = speech.RecognitionConfig.AudioEncoding.OGG_OPUS
        sample_rate = 48000
    elif "mp3" in name_lower or "mp3" in content_type:
        encoding = speech.RecognitionConfig.AudioEncoding.MP3
    elif "wav" in name_lower or "wav" in content_type:
        encoding = speech.RecognitionConfig.AudioEncoding.LINEAR16

    recognition_audio = speech.RecognitionAudio(content=content)
    try:
        config_kwargs = {
            "language_code": "yue-Hant-HK",
            "enable_word_time_offsets": True,
            "enable_automatic_punctuation": True,
        }
        if encoding != speech.RecognitionConfig.AudioEncoding.ENCODING_UNSPECIFIED:
            config_kwargs["encoding"] = encoding
            config_kwargs["sample_rate_hertz"] = sample_rate
        response = stt_client.recognize(
            config=speech.RecognitionConfig(**config_kwargs), audio=recognition_audio
        )
    except Exception:
        try:
            response = stt_client.recognize(
                config=speech.RecognitionConfig(
                    language_code="yue-Hant-HK",
                    enable_word_time_offsets=True,
                    enable_automatic_punctuation=True,
                ),
                audio=recognition_audio,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"語音辨識服務異常: {str(exc)[:200]}")

    raw_text = ""
    words: list[dict] = []
    max_end = 0.0
    for result in response.results:
        if not result.alternatives:
            continue
        alternative = result.alternatives[0]
        raw_text += alternative.transcript
        for word_info in alternative.words:
            start_sec = word_info.start_time.total_seconds()
            end_sec = word_info.end_time.total_seconds()
            max_end = max(max_end, end_sec)
            # 第 11 項：取不到逐詞置信度就回 None，不再繼承或寫死 0.92
            word_conf = getattr(word_info, "confidence", 0.0)
            words.append({
                "word": word_info.word,
                "start": round(start_sec, 2),
                "end": round(end_sec, 2),
                "confidence": round(float(word_conf), 2) if word_conf and word_conf > 0 else None,
            })
    raw_text = raw_text.strip()
    duration_sec = round(max_end, 2)

    if not raw_text:
        return {
            "mode": "online",
            "source": "live" if is_live_upload else "demo",
            "raw_text": "",
            "words": [],
            "duration_sec": duration_sec,
            "confidence_available": False,
            "llm_result": {
                "formal_text": "（未偵測到清晰語音或錄音時長過短，請重新嘗試講述故事。）",
                "qa_list": [],
            },
        }

    prompt = f"""你是一位嚴謹的口述歷史檔案整理員。
以下是用戶現場口述的原始粵語辨識結果（raw_text）：
「{raw_text}」

請嚴格遵守以下誠實性原則進行處理：
1. formal_text：將上面的口述文字進行標點修整及適度書面化，但【絕對嚴禁添加、編造、擴寫】任何原文未提及的情節、地點、時間或人物。原文只有一句話，整理結果也必須只有一句話！
2. qa_list：根據口述內容提取最多 2~3 個問答。每個問答必須指定該內容在口述中大概出現的秒數 timestamp（秒）。如果口述內容過短（例如少於10個字）無法提煉問答，qa_list 請直接返回空數組 []，嚴禁捏造問答！
3. 請直接輸出 JSON 格式：
{{
  "formal_text": "整理後文字",
  "qa_list": [
    {{"question": "問題", "answer": "回答", "timestamp": 0.0}}
  ]
}}"""

    llm_result = {"formal_text": raw_text, "qa_list": []}
    if gemini_client:
        try:
            if hasattr(gemini_client, "models"):
                res = gemini_client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
                text = res.text
            else:
                res = gemini_client.generate_content(prompt)
                text = res.text
            cleaned = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and isinstance(parsed.get("formal_text"), str):
                qa_list = []
                for qa in parsed.get("qa_list") or []:
                    if not isinstance(qa, dict):
                        continue
                    try:
                        stamp = float(qa.get("timestamp") or 0)
                    except (TypeError, ValueError):
                        stamp = 0.0
                    if duration_sec:
                        stamp = max(0.0, min(stamp, duration_sec))
                    qa_list.append({
                        "question": str(qa.get("question") or "")[:200],
                        "answer": str(qa.get("answer") or "")[:1000],
                        "timestamp": round(stamp, 2),
                    })
                llm_result = {"formal_text": parsed["formal_text"], "qa_list": qa_list[:3]}
        except Exception:
            llm_result = {"formal_text": raw_text, "qa_list": []}

    return {
        "mode": "online",
        "source": "live" if is_live_upload else "demo",
        "raw_text": raw_text,
        "words": words,
        "duration_sec": duration_sec,
        "confidence_available": any(w["confidence"] is not None for w in words),
        "llm_result": llm_result,
    }


class StoryStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        # Compare file identities so Windows aliases cannot bypass withdrawal.
        _, requested_stat = self.lookup_path(path)
        if requested_stat is None:
            return await super().get_response(path, scope)
        stories = []
        for story in all_stories():
            # 真實故事的影片走 mediaUrl；音訊走 audio。兩者都必須受撤回檢查保護。
            for field in ("audio", "mediaUrl"):
                value = story.get(field)
                if not value or "://" in str(value):
                    continue
                _, media_stat = self.lookup_path(str(value).lstrip("/"))
                if media_stat is not None and os.path.samestat(requested_stat, media_stat):
                    stories.append(story)
                    break
        if not stories:
            return await super().get_response(path, scope)
        excluded = _withdrawn_ids()
        who = viewer(Request(scope))
        if not any(is_visible(story, who["email"], who["role"], excluded) for story in stories):
            raise HTTPException(
                status_code=404, detail="找不到故事音訊", headers={"Cache-Control": "no-store"}
            )
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store"
        return response


# 掛載前端靜態目錄（必須最後，否則會攔截 /api）
if os.path.exists("frontend"):
    app.mount("/", StoryStaticFiles(directory="frontend", html=True), name="frontend")
