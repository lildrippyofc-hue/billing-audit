import os
import secrets
import hashlib
import sqlite3
import json
import re
import time
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, List, Any, Dict, Callable
from zoneinfo import ZoneInfo
from io import BytesIO
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests as req_lib
from requests import Session as ReqSession

from fastapi import FastAPI, HTTPException, Cookie, Response, Depends, UploadFile, File, Form
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import shift_report as _sr

# ── Paths & DB ────────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent

# On Railway set DATA_DIR to your mounted volume path so data survives deploys.
# Locally it defaults to the project folder (same as before).
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "audit.db"
EXPORTS_DIR = DATA_DIR / "shift_exports"
EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
HISTORICAL_DATA_PATH = BASE_DIR / "historical-data.js"

try:
    DMS_BUSINESS_TZ = ZoneInfo("America/Chicago")
except Exception:
    DMS_BUSINESS_TZ = timezone(timedelta(hours=int(os.environ.get("DMS_BUSINESS_UTC_OFFSET_HOURS", "-5"))))
DMS_NEXT_BUSINESS_DATE_HOUR = int(os.environ.get("DMS_NEXT_BUSINESS_DATE_HOUR", "19"))

# ── Auth config ───────────────────────────────────────────────────────────────

def _hash(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()

# To change the password set the APP_PASSWORD environment variable on Railway.
# Default password for local dev only — override it in production!
_APP_PASSWORD = os.environ.get("APP_PASSWORD", "N3747P9R")

# Role access system:
# admin   -> full access
# oks     -> ALDIOKS live portal and truck report
# minnesota -> Minnesota portal and truck report
# manager -> operations, audits, reporting
# lead    -> live board and lead tools
# clerk   -> live board, DMS stamp, clerk support
# client  -> clean read-only reporting
# guest   -> basic read-only reporting
# azaudit -> Arizona Time Audit tab, plus both My Portals and Performance by Name (view only; see _require_oks_view)
_USERS: Dict[str, str] = {
    "james":   _hash(_APP_PASSWORD),
    "aldioks": _hash(os.environ.get("ALDIOKS_PASSWORD", os.environ.get("APP_PASSWORD", "N3747P9R"))),
    "minnesota": _hash(os.environ.get("MINNESOTA_PASSWORD", "mn1")),
    "dean":    _hash(_APP_PASSWORD),
    "manager": _hash(os.environ.get("MANAGER_PASSWORD", "manager1")),
    "teamlead": _hash(os.environ.get("TEAMLEAD_PASSWORD", "lead1")),
    "clerk":   _hash(os.environ.get("CLERK_PASSWORD", "clerk1")),
    "client":  _hash(os.environ.get("CLIENT_PASSWORD", "client1")),
    "work":    _hash(os.environ.get("WORK_PASSWORD", "work1")),
    "guest":   _hash(os.environ.get("GUEST_PASSWORD", "guest1")),
}
# patrick (Arizona Time Audit only): no default password in code. Set
# PATRICK_PASSWORD on Railway to enable this login.
if os.environ.get("PATRICK_PASSWORD"):
    _USERS["patrick"] = _hash(os.environ["PATRICK_PASSWORD"])

# Logins still on the built-in fallback password (their Railway variable is not set). Not changed here, so nobody gets locked out;
# this just makes the risk visible in the deploy log so the variables can be set.
_FALLBACK_PW_VARS = {"aldioks": "ALDIOKS_PASSWORD", "minnesota": "MINNESOTA_PASSWORD", "manager": "MANAGER_PASSWORD",
                     "teamlead": "TEAMLEAD_PASSWORD", "clerk": "CLERK_PASSWORD", "client": "CLIENT_PASSWORD",
                     "work": "WORK_PASSWORD", "guest": "GUEST_PASSWORD"}
_on_fallback = [u for u, v in _FALLBACK_PW_VARS.items() if not os.environ.get(v) and not (u == "aldioks" and os.environ.get("APP_PASSWORD"))]
if _on_fallback:
    print("[security] These logins are using a built-in fallback password. Set these variables on Railway: "
          + ", ".join(_FALLBACK_PW_VARS[u] for u in _on_fallback))

# Role lookup
_ROLES: Dict[str, str] = {
    "james":   "admin",
    "aldioks": "oks",
    "minnesota": "minnesota",
    "dean":    "admin",
    "manager": "manager",
    "teamlead": "teamlead",
    "clerk":   "clerk",
    "client":  "client",
    "work":    "work",
    "guest":   "guest",
    "patrick": "azaudit",
}

# Login sessions. The dict below is a cache of the login_sessions table (see _session_user): a login survives a deploy or
# restart because it is looked up in the database the first time it is seen afterwards.
_SESSION_DAYS = 7                           # how long a login lasts (the cookie uses the same number)
_sessions: Dict[str, str] = {}              # token -> username
_session_expiry: Dict[str, float] = {}      # token -> epoch seconds it stops working (a token without an entry never expires in memory)
_session_misses: Dict[str, float] = {}      # tokens recently looked up and not found, so garbage cookies cost one lookup a minute

# Who is online: every signed-in page checks in every 30 s while it is on screen. A browser that has not checked in for
# _PRESENCE_TTL seconds stops counting, so closing the tab or locking the phone drops off within about a minute and a half.
# One session is one browser: two tabs count once, two people on the same login count twice. Kept in memory like _sessions,
# so it starts empty after a restart and refills within half a minute.
_presence: Dict[str, Dict[str, Any]] = {}
_PRESENCE_TTL = 90
_presence_peak: Dict[str, Any] = {"day": "", "count": 0, "at": ""}
_usage_seen: set = set()          # browsers (token hashes) seen on the current business date, loaded from the database

# ── App setup ─────────────────────────────────────────────────────────────────

app = FastAPI(title="Billing Audit API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


# ── DB helpers ────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS reports (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            filename    TEXT    NOT NULL,
            uploaded_at TEXT    NOT NULL,
            row_count   INTEGER NOT NULL DEFAULT 0,
            headers     TEXT    NOT NULL,
            rows        TEXT    NOT NULL,
            selectors   TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_decisions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            truck_key    TEXT    NOT NULL,
            decision     TEXT    NOT NULL,
            report_id    INTEGER,
            po_keys      TEXT    DEFAULT '[]',
            supplier_key TEXT,
            decided_at   TEXT    NOT NULL,
            UNIQUE(truck_key),
            FOREIGN KEY (report_id) REFERENCES reports(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS visits (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            username   TEXT    NOT NULL,
            visited_at TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS vendor_unload_times (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor      TEXT    NOT NULL,
            dock_min    INTEGER NOT NULL,
            shift_date  TEXT    NOT NULL,
            source      TEXT    NOT NULL DEFAULT 'Manual',
            truck_ref   TEXT,
            recorded_at TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS billing_audit_runs (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            site               TEXT    NOT NULL,
            week_start         TEXT    NOT NULL,
            run_at             TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_by_user    TEXT,
            ops_filename       TEXT,
            ops_sha256         TEXT,
            result_sha256      TEXT,
            result_json        TEXT    NOT NULL,
            is_baseline        INTEGER NOT NULL DEFAULT 0,
            deleted_at         TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_billing_audit_runs_key
            ON billing_audit_runs(site, week_start, run_at);

        CREATE TABLE IF NOT EXISTS container_log (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            trailer            TEXT    NOT NULL,
            location           TEXT    NOT NULL,
            status             TEXT    NOT NULL DEFAULT 'FULL',
            comments           TEXT    NOT NULL DEFAULT '',
            dropped_at         TEXT    NOT NULL,
            verified_at        TEXT,
            unloaded_at        TEXT,
            empty_verified_at  TEXT,
            picked_up_at       TEXT,
            created_by         TEXT    NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS door_notes (
            site           TEXT    NOT NULL,
            business_date  TEXT    NOT NULL,
            truck_key      TEXT    NOT NULL,
            note           TEXT    NOT NULL DEFAULT '',
            door           TEXT    NOT NULL DEFAULT '',
            updated_by     TEXT    NOT NULL DEFAULT '',
            updated_at     TEXT    NOT NULL,
            PRIMARY KEY (site, business_date, truck_key)
        );

        CREATE TABLE IF NOT EXISTS load_unloaders (
            site           TEXT    NOT NULL,
            business_date  TEXT    NOT NULL,
            truck_key      TEXT    NOT NULL,
            unloader       TEXT    NOT NULL,
            supplier       TEXT    NOT NULL DEFAULT '',
            area           TEXT    NOT NULL DEFAULT '',
            door           TEXT    NOT NULL DEFAULT '',
            pallets        INTEGER,
            unload_min     REAL,
            unload_start   TEXT,
            unload_finish  TEXT,
            updated_by     TEXT    NOT NULL DEFAULT '',
            updated_at     TEXT    NOT NULL,
            PRIMARY KEY (site, business_date, truck_key)
        );
        CREATE INDEX IF NOT EXISTS idx_load_unloaders_site_name ON load_unloaders(site, unloader);

        -- One finished night, summarised for the end-of-shift report's comparison with earlier nights.
        CREATE TABLE IF NOT EXISTS shift_summaries (
            site           TEXT    NOT NULL,
            business_date  TEXT    NOT NULL,
            summary        TEXT    NOT NULL,
            computed_at    TEXT    NOT NULL,
            PRIMARY KEY (site, business_date)
        );

        CREATE TABLE IF NOT EXISTS portal_chat (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            site        TEXT    NOT NULL,
            username    TEXT    NOT NULL,
            message     TEXT    NOT NULL,
            created_at  TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_portal_chat_site_id ON portal_chat(site, id);

        CREATE TABLE IF NOT EXISTS portal_announcements (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            site        TEXT    NOT NULL,
            message     TEXT    NOT NULL,
            created_by  TEXT    NOT NULL,
            created_at  TEXT    NOT NULL,
            cleared_at  TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_portal_announcements_site ON portal_announcements(site, id);

        -- Small facts about this database itself (for example when it was first created).
        CREATE TABLE IF NOT EXISTS app_meta (
            key    TEXT PRIMARY KEY,
            value  TEXT NOT NULL
        );

        -- Who has been using the site: the busiest moment of each shift, and one row per browser per shift.
        -- business_date is YYYY-MM-DD so it sorts. session_hash is a short hash of the login token, never the token.
        CREATE TABLE IF NOT EXISTS usage_daily (
            business_date TEXT PRIMARY KEY,
            peak_count    INTEGER NOT NULL DEFAULT 0,
            peak_at       TEXT
        );
        CREATE TABLE IF NOT EXISTS usage_sessions (
            business_date TEXT NOT NULL,
            session_hash  TEXT NOT NULL,
            username      TEXT NOT NULL,
            first_seen    TEXT NOT NULL,
            last_seen     TEXT NOT NULL,
            PRIMARY KEY (business_date, session_hash)
        );

        -- Logins, so a deploy or restart does not sign anyone out. Only a hash of the login token is stored, never the token.
        CREATE TABLE IF NOT EXISTS login_sessions (
            token_hash TEXT PRIMARY KEY,
            username   TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        -- One row per scheduled truck per night: when it was due and when (if ever) it checked in. Feeds the vendor
        -- no-show / late-arrival numbers. checkin_iso stays NULL for a truck that never came.
        CREATE TABLE IF NOT EXISTS vendor_arrivals (
            site          TEXT NOT NULL,
            shift_date    TEXT NOT NULL,
            truck_ref     TEXT NOT NULL,
            vendor        TEXT NOT NULL,
            appt_iso      TEXT NOT NULL,
            checkin_iso   TEXT,
            recorded_at   TEXT NOT NULL,
            PRIMARY KEY (site, shift_date, truck_ref)
        );

        -- People who asked for text-message alerts from a dashboard. One row per phone number per site; kinds is a JSON list of
        -- the alert kinds they want. active goes to 0 when the person replies STOP (the phone carrier then refuses our messages).
        CREATE TABLE IF NOT EXISTS sms_subscriptions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            site        TEXT NOT NULL,
            username    TEXT NOT NULL,
            phone       TEXT NOT NULL,
            kinds       TEXT NOT NULL,
            active      INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT NOT NULL,
            UNIQUE (site, phone)
        );

        -- Slack/webhook alerts already sent on a business date, so a deploy does not send them all again.
        CREATE TABLE IF NOT EXISTS alert_sent (
            dedupe_key    TEXT PRIMARY KEY,
            business_date TEXT NOT NULL,
            sent_at       REAL NOT NULL
        );
    """)
    conn.execute("INSERT OR IGNORE INTO app_meta (key, value) VALUES ('db_created_at', ?)", (datetime.now(timezone.utc).isoformat(),))
    # Vendor turn-time history is kept per site; rows that predate the column
    # all came from OKS, which the column default covers.
    vendor_cols = [r[1] for r in conn.execute("PRAGMA table_info(vendor_unload_times)")]
    if "site" not in vendor_cols:
        conn.execute("ALTER TABLE vendor_unload_times ADD COLUMN site TEXT NOT NULL DEFAULT 'OKS'")
    # load_unloaders shipped without start/finish stamps; add them to existing databases.
    unloader_cols = [r[1] for r in conn.execute("PRAGMA table_info(load_unloaders)")]
    for col in ("unload_start", "unload_finish"):
        if col not in unloader_cols:
            conn.execute(f"ALTER TABLE load_unloaders ADD COLUMN {col} TEXT")
    conn.commit()
    conn.close()


init_db()


# ── Pydantic models ───────────────────────────────────────────────────────────

class ReportIn(BaseModel):
    filename: str
    headers: List[str]
    rows: List[Dict[str, Any]]
    selectors: Dict[str, str]


class DecisionIn(BaseModel):
    truck_key: str
    decision: str
    report_id: Optional[int] = None
    po_keys: Optional[List[str]] = []
    supplier_key: Optional[str] = None


class LoginIn(BaseModel):
    username: str
    password: str


_dms_session_cache: Dict[str, Any] = {}
_dms_mn_session_cache: Dict[str, Any] = {}


def _load_dms_config() -> Dict[str, Any]:
    cfg_path = BASE_DIR / "dms_config.json"
    cfg: Dict[str, Any] = {}
    parse_error: str = ""
    if cfg_path.exists():
        try:
            raw = cfg_path.read_text(encoding="utf-8-sig")  # utf-8-sig strips BOM if present
            cfg = json.loads(raw)
        except Exception as e:
            parse_error = str(e)
            cfg = {}
    username = os.environ.get("DMS_USERNAME") or cfg.get("username") or ""
    password = os.environ.get("DMS_PASSWORD") or cfg.get("password") or ""
    base = (os.environ.get("DMS_BASE_URL") or cfg.get("base_url") or "https://dms.eclipseia.com").rstrip("/")
    # The DMS API is served on 443; :5055 is dead and only causes connect timeouts.
    base = base.replace(":5055", "")
    return {
        "username": username,
        "password": password,
        "base_url": base,
        "location_code": os.environ.get("DMS_LOCATION_CODE") or cfg.get("location_code") or "OLA",
        "location_name": os.environ.get("DMS_LOCATION_NAME") or cfg.get("location_name") or "ALDIOKS",
        "timeout": int(os.environ.get("DMS_TIMEOUT_SECONDS") or cfg.get("timeout_seconds") or 25),
        "_parse_error": parse_error,
        "_cfg_path": str(cfg_path),
    }


def _load_dms_mn_config() -> Dict[str, Any]:
    cfg_path = BASE_DIR / "dms_mn_config.json"
    cfg: Dict[str, Any] = {}
    parse_error: str = ""
    if cfg_path.exists():
        try:
            raw = cfg_path.read_text(encoding="utf-8-sig")
            cfg = json.loads(raw)
        except Exception as e:
            parse_error = str(e)
            cfg = {}
    username = os.environ.get("DMS_MN_USERNAME") or cfg.get("username") or ""
    password = os.environ.get("DMS_MN_PASSWORD") or cfg.get("password") or ""
    base = (os.environ.get("DMS_MN_BASE_URL") or cfg.get("base_url") or "https://dms.eclipseia.com").rstrip("/")
    base = base.replace(":5055", "")
    return {
        "username": username,
        "password": password,
        "base_url": base,
        "location_id": os.environ.get("DMS_MN_LOCATION_ID") or cfg.get("location_id") or "",
        "location_code": os.environ.get("DMS_MN_LOCATION_CODE") or cfg.get("location_code") or "",
        "location_name": os.environ.get("DMS_MN_LOCATION_NAME") or cfg.get("location_name") or "MINNESOTA",
        "timeout": int(os.environ.get("DMS_MN_TIMEOUT_SECONDS") or cfg.get("timeout_seconds") or 25),
        "_parse_error": parse_error,
        "_cfg_path": str(cfg_path),
    }


# -- Tully NY (BETA) -- DMS config + session ----------------------------------------------------------------------------------
# Same DMS API as OKS/MN, with its own login. Unlike the other two sites nothing here has a built-in default: a value that is
# missing, or still a TODO_/YOUR_ placeholder from dms_tully_config.example.json, counts as "not configured" and the Tully
# routes answer 400 saying which keys are still needed. Only the james login can reach those routes (see _require_tully_beta).
_dms_tully_session_cache: Dict[str, Any] = {}


def _tully_value(*candidates: Any) -> str:
    """First candidate that is a real value (not blank, not a TODO_/YOUR_ placeholder)."""
    for raw in candidates:
        text = str(raw if raw is not None else "").strip()
        if text and not text.upper().startswith("TODO") and "YOUR_" not in text.upper():
            return text
    return ""


def _load_dms_tully_config() -> Dict[str, Any]:
    cfg_path = BASE_DIR / "dms_tully_config.json"
    cfg: Dict[str, Any] = {}
    parse_error: str = ""
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception as e:
            parse_error = str(e)
            cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    base = _tully_value(os.environ.get("DMS_TULLY_BASE_URL"), cfg.get("base_url")).rstrip("/")
    base = base.replace(":5055", "")
    try:
        timeout = int(_tully_value(os.environ.get("DMS_TULLY_TIMEOUT_SECONDS"), cfg.get("timeout_seconds")) or 25)
    except ValueError:
        timeout = 25
    return {
        "username": _tully_value(os.environ.get("DMS_TULLY_USERNAME"), cfg.get("username")),
        "password": _tully_value(os.environ.get("DMS_TULLY_PASSWORD"), cfg.get("password")),
        "base_url": base,
        "location_id": _tully_value(os.environ.get("DMS_TULLY_LOCATION_ID"), cfg.get("location_id")),
        "location_code": _tully_value(os.environ.get("DMS_TULLY_LOCATION_CODE"), cfg.get("location_code")),
        "location_name": _tully_value(os.environ.get("DMS_TULLY_LOCATION_NAME"), cfg.get("location_name")),
        "timeout": timeout,
        "_parse_error": parse_error,
        "_cfg_path": str(cfg_path),
    }


def _tully_location_matches(loc: Dict[str, Any], config: Dict[str, Any]) -> bool:
    # A location id, when given, must match exactly. The code/name fallback is only used when no id was configured.
    if config.get("location_id"):
        return str(loc.get("locid") or loc.get("id") or "").strip() == config["location_id"]
    return _dms_location_matches_config(loc, config)


def _ensure_dms_tully_session(force: bool = False) -> Dict[str, Any]:
    config = _load_dms_tully_config()
    missing = [k for k in ("base_url", "username", "password") if not config[k]]
    if not (config["location_id"] or config["location_code"] or config["location_name"]):
        missing.append("location_id (or location_code / location_name)")
    if missing:
        parse_err = config.get("_parse_error", "")
        raise HTTPException(status_code=400, detail=(
            "Tully DMS is not configured yet. Still needed: " + ", ".join(missing) + ". "
            f"Fill them in {config.get('_cfg_path', 'dms_tully_config.json')} (copy dms_tully_config.example.json) "
            "or set the DMS_TULLY_* environment variables."
            + (f" JSON parse error: {parse_err}." if parse_err else "")))

    cache_key = "|".join([config["base_url"], config["username"], config["location_id"], config["location_code"], config["location_name"]])
    if not force and _dms_tully_session_cache.get("cache_key") == cache_key and _dms_session_is_valid(_dms_tully_session_cache):
        return _dms_tully_session_cache

    dms_session = ReqSession()
    dms_session.headers.update(_EDGE_HEADERS)
    config["_session"] = dms_session
    try:
        dms_session.get(f"{config['base_url']}/login", timeout=config["timeout"])
    except Exception:
        pass

    last_error = None
    login_data: Dict[str, Any] = {}
    for payload in _dms_login_payloads(config["username"], config["password"]):
        try:
            response = _dms_post("api/login/trylogin", payload, config)
            ui = response.get("userinfo") or {}
            if isinstance(response, dict) and ui.get("login"):
                login_data = response
                break
        except HTTPException as exc:
            last_error = exc
    if not login_data:
        if last_error:
            raise last_error
        raise HTTPException(status_code=502, detail="Tully DMS login did not return session data. Credentials may be wrong.")

    # Fail closed on the location: if this login can see several DMS locations, only the one that matches the Tully config is
    # used. Unlike the MN loader there is no "take the first location" fallback, so a wrong or missing location id can never
    # show another site's trucks under the Tully label.
    sel_loc = login_data.get("selLoc")
    pool: List[Dict[str, Any]] = ([sel_loc] if isinstance(sel_loc, dict) and sel_loc else []) + _find_dms_locations(login_data)
    loc = next((x for x in pool if _tully_location_matches(x, config)), None)
    if loc is None:
        try:
            loc_response = _dms_json_request("api/location/getLocations", {"userinfo": login_data.get("userinfo") or login_data}, config)
            pool += [x for x in _first_list(loc_response) if isinstance(x, dict)]
        except HTTPException:
            pass
        loc = next((x for x in pool if _tully_location_matches(x, config)), None)
    if loc is None:
        seen = "; ".join(
            sorted({f"id={x.get('locid') or x.get('id')} code={x.get('cCode') or x.get('code')} name={x.get('name') or x.get('locName') or x.get('location')}" for x in pool})
        ) or "none returned"
        raise HTTPException(status_code=502, detail=(
            "Tully DMS login worked, but none of its locations match the Tully location settings "
            f"(location_id / location_code / location_name). Locations this login can see: {seen}."))

    session = {
        "base_url": config["base_url"],
        "userinfo": login_data.get("userinfo") or login_data.get("user") or login_data,
        "buck": login_data.get("buck") or login_data.get("bucket") or {},
        "loc": loc,
        "sel_loc": loc,
        "appts": login_data.get("appts") or [],
        "sel_appt": login_data.get("selAppt") or "",
        "config": config,
        "cache_key": cache_key,
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }
    _dms_tully_session_cache.clear()
    _dms_tully_session_cache.update(session)
    return session


_EDGE_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
}


def _dms_post(path: str, payload: Dict[str, Any], config: Dict[str, Any]) -> Any:
    url = f"{config['base_url']}/{path.lstrip('/')}"
    session = config.get("_session") or req_lib
    try:
        resp = session.post(url, json=payload, headers=_EDGE_HEADERS, timeout=config["timeout"])
        if not resp.ok:
            raise HTTPException(status_code=502, detail=f"DMS returned {resp.status_code} for {path}: {resp.text[:500]}")
        return resp.json() if resp.text.strip() else {}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach DMS ({path}): {exc}")


def _dms_json_request(path: str, payload: Dict[str, Any], config: Dict[str, Any]) -> Any:
    return _dms_post(path, payload, config)


def _dms_login_payloads(username: str, password: str) -> List[Dict[str, Any]]:
    return [
        {"un": username, "pw": password},
        {"username": username, "password": password},
        {"user": username, "password": password},
    ]


def _first_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        # NOTE: DMS api/stamp/getStamps wraps the rows under "list".
        for key in ("list", "data", "rows", "loads", "stamps", "result", "results", "Table"):
            found = _first_list(value.get(key))
            if found:
                return found
    return []


def _find_dms_locations(login_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    candidates = []
    for key in ("locations", "locs", "location", "loc"):
        value = login_data.get(key)
        if isinstance(value, list):
            candidates.extend([x for x in value if isinstance(x, dict)])
        elif isinstance(value, dict):
            candidates.append(value)
    userinfo = login_data.get("userinfo")
    if isinstance(userinfo, dict):
        for key in ("locations", "locs", "location", "loc"):
            value = userinfo.get(key)
            if isinstance(value, list):
                candidates.extend([x for x in value if isinstance(x, dict)])
            elif isinstance(value, dict):
                candidates.append(value)
    return candidates


def _select_dms_location(locations: List[Dict[str, Any]], config: Dict[str, Any]) -> Dict[str, Any]:
    loc_id = str(config.get("location_id") or "").strip()
    code = str(config["location_code"]).upper()
    name = str(config["location_name"]).upper()
    if loc_id:
        for loc in locations:
            if str(loc.get("locid") or loc.get("id") or "").strip() == loc_id:
                return loc
    for loc in locations:
        text = " ".join(str(loc.get(k, "")) for k in ("cCode", "code", "name", "locName", "location", "locid")).upper()
        if code and code in text:
            return loc
    for loc in locations:
        text = " ".join(str(v) for v in loc.values()).upper()
        if name and name in text:
            return loc
    if locations:
        return locations[0]
    raise HTTPException(status_code=502, detail="DMS login worked, but no DMS location was returned.")


def _dms_location_matches_config(loc: Dict[str, Any], config: Dict[str, Any]) -> bool:
    loc_id = str(config.get("location_id") or "").strip()
    code = str(config.get("location_code") or "").strip().upper()
    name = str(config.get("location_name") or "").strip().upper()
    if loc_id and str(loc.get("locid") or loc.get("id") or "").strip() == loc_id:
        return True
    text = " ".join(str(loc.get(k, "")) for k in ("cCode", "code", "name", "locName", "location", "locid")).upper()
    all_text = " ".join(str(v) for v in loc.values()).upper()
    return bool((code and code in text) or (name and name in all_text))


def _dms_session_is_valid(session: Dict[str, Any]) -> bool:
    """A cached session is only useful if DMS actually returned a real
    location/user, not an empty/all-null body with a 2xx status (seen
    intermittently from the DMS login endpoint). Without this check, one bad
    login response gets cached forever and every later request silently fails
    until the process is restarted."""
    loc = session.get("loc")
    userinfo = session.get("userinfo")
    if not isinstance(loc, dict) or not loc.get("locid"):
        return False
    if not isinstance(userinfo, dict) or not (userinfo.get("locid") or userinfo.get("login")):
        return False
    return True


def _ensure_dms_session(force: bool = False) -> Dict[str, Any]:
    config = _load_dms_config()
    if (
        not force
        and _dms_session_cache.get("base_url") == config["base_url"]
        and _dms_session_is_valid(_dms_session_cache)
    ):
        return _dms_session_cache

    username = str(config["username"]).strip()
    password = str(config["password"]).strip()
    if not username or not password or "YOUR_" in username or "YOUR_" in password:
        parse_err = config.get("_parse_error", "")
        cfg_path  = config.get("_cfg_path", "dms_config.json")
        detail = (
            f"DMS credentials are not configured. "
            f"Config file: {cfg_path}. "
            + (f"JSON parse error: {parse_err}. " if parse_err else "File parsed OK but username/password missing. ")
            + "Fill in username and password in dms_config.json."
        )
        raise HTTPException(status_code=400, detail=detail)

    # Use a requests Session so cookies persist across the login + data calls
    dms_session = ReqSession()
    dms_session.headers.update(_EDGE_HEADERS)
    config["_session"] = dms_session

    # Seed cookies by loading the login page first
    try:
        dms_session.get(f"{config['base_url']}/login", timeout=config["timeout"])
    except Exception:
        pass

    last_error = None
    login_data: Dict[str, Any] = {}
    for payload in _dms_login_payloads(username, password):
        try:
            response = _dms_post("api/login/trylogin", payload, config)
            ui = response.get("userinfo") or {}
            if isinstance(response, dict) and ui.get("login"):
                login_data = response
                break
        except HTTPException as exc:
            last_error = exc
    if not login_data:
        if last_error:
            raise last_error
        raise HTTPException(status_code=502, detail="DMS login did not return session data. Credentials may be wrong.")

    # DMS returns selLoc directly on login — use it if present
    sel_loc = login_data.get("selLoc")
    if isinstance(sel_loc, dict) and sel_loc:
        loc = sel_loc
    else:
        locations = _find_dms_locations(login_data)
        if not locations:
            try:
                loc_response = _dms_json_request("api/location/getLocations", {"userinfo": login_data.get("userinfo") or login_data}, config)
                locations = [x for x in _first_list(loc_response) if isinstance(x, dict)]
            except HTTPException:
                locations = []
        loc = _select_dms_location(locations, config) if locations else sel_loc or {}

    session = {
        "base_url": config["base_url"],
        "userinfo": login_data.get("userinfo") or login_data.get("user") or login_data,
        "buck": login_data.get("buck") or login_data.get("bucket") or {},
        "loc": loc,
        "sel_loc": sel_loc or loc,
        "appts": login_data.get("appts") or [],
        "sel_appt": login_data.get("selAppt") or "",
        "config": config,
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }
    _dms_session_cache.clear()
    _dms_session_cache.update(session)
    return session


def _ensure_dms_mn_session(force: bool = False) -> Dict[str, Any]:
    config = _load_dms_mn_config()
    cache_key = "|".join([
        config["base_url"],
        str(config.get("location_id") or ""),
        str(config.get("location_code") or ""),
        str(config.get("location_name") or ""),
    ])
    if (
        not force
        and _dms_mn_session_cache.get("cache_key") == cache_key
        and _dms_session_is_valid(_dms_mn_session_cache)
    ):
        return _dms_mn_session_cache

    username = str(config["username"]).strip()
    password = str(config["password"]).strip()
    if not username or not password or "YOUR_" in username or "YOUR_" in password:
        parse_err = config.get("_parse_error", "")
        cfg_path = config.get("_cfg_path", "dms_mn_config.json")
        detail = (
            f"Minnesota DMS credentials are not configured. "
            f"Config file: {cfg_path}. "
            + (f"JSON parse error: {parse_err}. " if parse_err else "File parsed OK but username/password missing. ")
            + "Set DMS_MN_USERNAME/DMS_MN_PASSWORD or fill in dms_mn_config.json."
        )
        raise HTTPException(status_code=400, detail=detail)

    dms_session = ReqSession()
    dms_session.headers.update(_EDGE_HEADERS)
    config["_session"] = dms_session

    try:
        dms_session.get(f"{config['base_url']}/login", timeout=config["timeout"])
    except Exception:
        pass

    last_error = None
    login_data: Dict[str, Any] = {}
    for payload in _dms_login_payloads(username, password):
        try:
            response = _dms_post("api/login/trylogin", payload, config)
            ui = response.get("userinfo") or {}
            if isinstance(response, dict) and ui.get("login"):
                login_data = response
                break
        except HTTPException as exc:
            last_error = exc
    if not login_data:
        if last_error:
            raise last_error
        raise HTTPException(status_code=502, detail="Minnesota DMS login did not return session data. Credentials may be wrong.")

    sel_loc = login_data.get("selLoc")
    loc: Dict[str, Any] = {}
    if isinstance(sel_loc, dict) and sel_loc and _dms_location_matches_config(sel_loc, config):
        loc = sel_loc
    else:
        locations = _find_dms_locations(login_data)
        if not locations:
            try:
                loc_response = _dms_json_request("api/location/getLocations", {"userinfo": login_data.get("userinfo") or login_data}, config)
                locations = [x for x in _first_list(loc_response) if isinstance(x, dict)]
            except HTTPException:
                locations = []
        loc = _select_dms_location(locations, config) if locations else (sel_loc if isinstance(sel_loc, dict) else {})

    session = {
        "base_url": config["base_url"],
        "userinfo": login_data.get("userinfo") or login_data.get("user") or login_data,
        "buck": login_data.get("buck") or login_data.get("bucket") or {},
        "loc": loc,
        "sel_loc": loc,
        "appts": login_data.get("appts") or [],
        "sel_appt": login_data.get("selAppt") or "",
        "config": config,
        "cache_key": cache_key,
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }
    _dms_mn_session_cache.clear()
    _dms_mn_session_cache.update(session)
    return session


def _dms_business_date(date_text: Optional[str]) -> str:
    if date_text:
        for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                dt = datetime.strptime(date_text, fmt)
                return f"{dt.month}/{dt.day}/{dt.year}"
            except ValueError:
                pass
    dt = datetime.now(DMS_BUSINESS_TZ)
    if dt.hour >= DMS_NEXT_BUSINESS_DATE_HOUR:
        dt = dt + timedelta(days=1)
    return f"{dt.month}/{dt.day}/{dt.year}"


def _parse_dms_time(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    # DMS stamp times look like "06/13/2026 03:46 AM UTC" (always UTC).
    # Strip a trailing UTC/GMT marker so the AM/PM formats below match; the
    # value is UTC either way and we tag it as such.
    text = text.replace("+00:00", "Z")
    low = text.lower()
    for suffix in (" utc", " gmt"):
        if low.endswith(suffix):
            text = text[: -len(suffix)].strip()
            break
    formats = [
        "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M:%S",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.isoformat()
        except ValueError:
            pass
    return text


def _dms_key(row: Dict[str, Any]) -> str:
    for key in ("rowid", "loadrowid", "ldrowid", "id", "loadid"):
        value = row.get(key)
        if value not in (None, ""):
            return f"id:{value}"
    for key in ("poNum", "po", "ponum", "trkNum", "trknum", "truck", "ref"):
        value = row.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    return ""


def _normalize_portal_truck(load: Dict[str, Any], stamp: Dict[str, Any]) -> Dict[str, Any]:
    # Merge load (truck info: qty/desc/notes) with stamp (the timestamps), joined
    # by rowid. DMS field names confirmed from a live shift:
    #   drchk = driver check-in, drdoor = driver at door, clrkchk = clerk check-in,
    #   unstart = unload start, unfin = unload finish, recstart = receiving start,
    #   recfin = receiving finish, drleft = driver left, drstat = status.
    merged = {**load, **stamp}
    appointment = _parse_dms_time(
        merged.get("appt") or merged.get("apptDisplay") or merged.get("appointment") or merged.get("appointmentTime")
    )
    # Real driver/clerk check-in only — do NOT fall back to the appointment, or
    # every scheduled-but-not-arrived truck would look "checked in".
    check_in = _parse_dms_time(
        merged.get("drchk") or merged.get("driverCheckIn") or merged.get("driver_check_in") or merged.get("clrkchk")
    )
    driver_at_door = _parse_dms_time(
        merged.get("drdoor") or merged.get("driverAtDoor") or merged.get("driver_at_door")
    )
    # The clerk's own check-in stamp (clrkchk): when the clerk logged the truck in, which comes a median 13 to 20 minutes after
    # the driver reaches the door. The "on the lot" warnings count from it.
    clerk_check_in = _parse_dms_time(
        merged.get("clrkchk") or merged.get("clerkCheckIn") or merged.get("clerk_check_in")
    )
    unload_start = _parse_dms_time(
        merged.get("unstart") or merged.get("unloadStart") or merged.get("unload_start")
    )
    unload_finish = _parse_dms_time(
        merged.get("unfin") or merged.get("unloadFinish") or merged.get("unload_finish")
    )
    receiving_start = _parse_dms_time(
        merged.get("recstart") or merged.get("receivingStart") or merged.get("receiving_start")
    )
    receiving_finish = _parse_dms_time(
        merged.get("recfin") or merged.get("receivingFinish") or merged.get("receiving_finish")
    )
    driver_left = _parse_dms_time(merged.get("drleft") or merged.get("driverLeft"))
    try:
        pallets = int(float(merged.get("qty"))) if merged.get("qty") not in (None, "") else None
    except (TypeError, ValueError):
        pallets = None
    ref = (
        merged.get("trkNum") or merged.get("trk") or merged.get("truck")
        or merged.get("cabNum") or merged.get("rowid") or merged.get("poNum") or ""
    )
    return {
        "id": f"dms-{_dms_key(merged) or ref}",
        "source": "DMS",
        "rowid": merged.get("rowid"),
        "ref": str(ref or "").strip(),
        "door": str(merged.get("doorNum") or merged.get("door") or "").strip(),
        "supplier": str(merged.get("sup") or merged.get("supplier") or merged.get("vendor") or "").strip(),
        "carrier": str(merged.get("trnum") or merged.get("carr") or "").strip(),
        "po": str(merged.get("poNum") or merged.get("po") or "").strip(),
        "area": str(merged.get("area") or "").strip(),
        "pallets": pallets,
        "comments": str(merged.get("comments") or merged.get("notes") or "").strip(),
        "appointmentIso": appointment,
        "checkInIso": check_in,
        "driverAtDoorIso": driver_at_door,
        "clerkCheckInIso": clerk_check_in,
        "unloadStartIso": unload_start,
        "unloadFinishIso": unload_finish,
        "receivingStartIso": receiving_start,
        "receivingFinishIso": receiving_finish,
        "driverLeftIso": driver_left,
        "finishIso": unload_finish or receiving_finish,
        "statusText": str(merged.get("drstat") or "").strip(),
    }


def _merge_dms_portal_rows(loads: List[Dict[str, Any]], stamps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    stamps_by_key: Dict[str, Dict[str, Any]] = {}
    for stamp in stamps:
        key = _dms_key(stamp)
        if key:
            stamps_by_key[key] = stamp
    seen = set()
    trucks = []

    def _keep(truck: Dict[str, Any]) -> bool:
        # Keep every real, non-rejected truck for the shift (whether or not it has
        # checked in yet) so shift progress can be measured against the FULL set.
        # The endpoint hides not-yet-checked-in trucks from the board separately.
        if str(truck.get("statusText") or "").strip().lower() == "rejected":
            return False  # rejected loads — we won't be unloading those trucks
        return bool(truck["checkInIso"] or truck["door"] or truck["ref"] or truck["po"])

    for load in loads:
        key = _dms_key(load)
        if key:
            seen.add(key)
        truck = _normalize_portal_truck(load, stamps_by_key.get(key, {}))
        if _keep(truck):
            trucks.append(truck)
    for stamp in stamps:
        key = _dms_key(stamp)
        if key and key in seen:
            continue
        truck = _normalize_portal_truck({}, stamp)
        if _keep(truck):
            trucks.append(truck)
    return trucks


def _record_arrivals(trucks: List[Dict[str, Any]], shift_date: str, site: str) -> None:
    """Remember, per vendor, when each scheduled truck was due and when it checked in. A truck that has not checked in is
    only written once the night is over (a truck that is merely late right now is not a no-show yet). Best-effort."""
    try:
        closed = _night_is_closed(shift_date)
        now_str = datetime.now(timezone.utc).isoformat()
        rows = []
        for t in trucks:
            vendor = (t.get("supplier") or "").strip().upper()
            appt = t.get("appointmentIso")
            ref = str(t.get("rowid") or t.get("ref") or "").strip()
            ci = t.get("checkInIso")
            if not vendor or not appt or not ref or (not ci and not closed):
                continue
            rows.append((site, shift_date, ref, vendor, appt, ci or None, now_str))
        if not rows:
            return
        conn = get_db()
        conn.executemany(
            "INSERT INTO vendor_arrivals (site, shift_date, truck_ref, vendor, appt_iso, checkin_iso, recorded_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(site, shift_date, truck_ref) DO UPDATE SET vendor=excluded.vendor, appt_iso=excluded.appt_iso, "
            "checkin_iso=COALESCE(excluded.checkin_iso, vendor_arrivals.checkin_iso)",
            rows,
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _learn_from_dms(trucks: List[Dict[str, Any]], shift_date: str, site: str = "OKS") -> int:
    """Record each completed truck's real turn time (check-in -> unload finish)
    per vendor so the completion estimate gets more accurate over time.
    Idempotent per (site, vendor, truck_ref, shift_date) so repeated pulls of the
    same shift don't double-count. Best-effort; never raises into the request."""
    inserted = 0
    try:
        conn = get_db()
        now_str = datetime.now(timezone.utc).isoformat()
        for t in trucks:
            vendor = (t.get("supplier") or "").strip().upper()
            ci = t.get("checkInIso")
            done = t.get("unloadFinishIso") or t.get("receivingFinishIso")
            ref = str(t.get("rowid") or t.get("ref") or "").strip()
            if not vendor or not ci or not done or not ref:
                continue
            try:
                dock_min = round((datetime.fromisoformat(done) - datetime.fromisoformat(ci)).total_seconds() / 60)
            except Exception:
                continue
            if dock_min <= 0 or dock_min > 720:
                continue
            exists = conn.execute(
                "SELECT 1 FROM vendor_unload_times WHERE site=? AND vendor=? AND truck_ref=? AND shift_date=? LIMIT 1",
                (site, vendor, ref, shift_date),
            ).fetchone()
            if exists:
                continue
            conn.execute(
                "INSERT INTO vendor_unload_times (vendor, dock_min, shift_date, source, truck_ref, recorded_at, site) "
                "VALUES (?,?,?,?,?,?,?)",
                (vendor, dock_min, shift_date, "DMS", ref, now_str, site),
            )
            inserted += 1
        conn.commit()
        conn.close()
    except Exception:
        pass
    return inserted


def _sync_unloader_stats(trucks: List[Dict[str, Any]], shift_date: str, site: str = "OKS") -> None:
    """Refresh pallets / unload time on loads that have an unloader assigned, so
    Performance by Name stays current as DMS stamps arrive. Best-effort."""
    try:
        conn = get_db()
        assigned = {
            r[0] for r in conn.execute(
                "SELECT truck_key FROM load_unloaders WHERE site=? AND business_date=?", (site, shift_date)
            ).fetchall()
        }
        if not assigned:
            conn.close()
            return
        grouped: Dict[str, Dict[str, Any]] = {}
        for t in trucks:
            key = str(t.get("ref") or t.get("po") or t.get("door") or "").strip()
            if key not in assigned:
                continue
            g = grouped.setdefault(key, {"supplier": "", "area": "", "door": "", "pallets": None, "start": None, "finish": None})
            g["supplier"] = g["supplier"] or t.get("supplier") or ""
            g["area"] = g["area"] or t.get("area") or ""
            g["door"] = g["door"] or t.get("door") or ""
            if t.get("pallets") is not None:
                g["pallets"] = (g["pallets"] or 0) + t["pallets"]
            if t.get("unloadStartIso") and (g["start"] is None or t["unloadStartIso"] < g["start"]):
                g["start"] = t["unloadStartIso"]
            if t.get("unloadFinishIso") and (g["finish"] is None or t["unloadFinishIso"] > g["finish"]):
                g["finish"] = t["unloadFinishIso"]
        for key, g in grouped.items():
            unload_min = None
            if g["start"] and g["finish"]:
                try:
                    mins = (datetime.fromisoformat(g["finish"]) - datetime.fromisoformat(g["start"])).total_seconds() / 60
                    if 0 < mins <= 480:
                        unload_min = round(mins, 1)
                except Exception:
                    pass
            conn.execute(
                "UPDATE load_unloaders SET supplier=?, area=?, door=?, pallets=?, unload_min=?, unload_start=?, unload_finish=? "
                "WHERE site=? AND business_date=? AND truck_key=?",
                (g["supplier"][:120], g["area"][:40], str(g["door"])[:20], g["pallets"], unload_min,
                 g["start"], g["finish"], site, shift_date, key),
            )
        conn.commit()
        conn.close()
    except Exception:
        pass


# ── Is the database on permanent storage? ─────────────────────────────────────
# Names, notes and history live in audit.db inside DATA_DIR. On Railway that folder only survives a redeploy when it
# is a mounted volume, so the app checks and says so instead of leaving anyone to find out by losing data.

def _on_separate_mount(path: Path) -> Optional[bool]:
    """True when `path` sits on its own mounted volume, False when it is on the container's own disk, None if unknown."""
    try:
        mounts = [ln.split()[1] for ln in open("/proc/mounts", encoding="utf-8").read().splitlines() if len(ln.split()) > 1]
    except OSError:
        return None
    here = str(path.resolve())
    system = ("/proc", "/sys", "/dev", "/etc", "/run")
    for m in mounts:
        if m == "/" or any(m == x or m.startswith(x + "/") for x in system):
            continue
        if here == m or here.startswith(m.rstrip("/") + "/"):
            return True
    return False


def _storage_status() -> Dict[str, Any]:
    env_set = bool(os.environ.get("DATA_DIR"))
    on_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT"))
    on_volume = _on_separate_mount(DATA_DIR)
    persistent: Optional[bool] = None            # None = running somewhere else (for example a laptop): not a deploy risk
    if on_railway:
        persistent = bool(env_set and on_volume)
    conn = get_db()
    row = conn.execute("SELECT value FROM app_meta WHERE key='db_created_at'").fetchone()
    notes = conn.execute("SELECT COUNT(*) FROM door_notes WHERE note != ''").fetchone()[0]
    named = conn.execute("SELECT COUNT(*) FROM load_unloaders").fetchone()[0]
    conn.close()
    return {"persistent": persistent, "on_railway": on_railway, "data_dir_set": env_set, "on_volume": on_volume,
            "since": row[0] if row else None, "door_notes": notes, "named_loads": named}


# ── Auth helpers ──────────────────────────────────────────────────────────────

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _session_store(token: str, username: str) -> None:
    """Remember a login in the database as well as in memory (only a hash of the token is stored)."""
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=_SESSION_DAYS)
    _sessions[token] = username
    _session_expiry[token] = expires.timestamp()
    try:
        conn = get_db()
        conn.execute(
            "INSERT OR REPLACE INTO login_sessions (token_hash, username, created_at, expires_at) VALUES (?,?,?,?)",
            (_token_hash(token), username, now.isoformat(), expires.isoformat()),
        )
        conn.commit()
        conn.close()
    except Exception as exc:
        print(f"[sessions] could not save a login: {exc}")      # it still works until the next restart


def _session_forget(token: str) -> None:
    _sessions.pop(token, None)
    _session_expiry.pop(token, None)
    try:
        conn = get_db()
        conn.execute("DELETE FROM login_sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _session_user(token: Optional[str]) -> Optional[str]:
    """Who a login token belongs to: None if it is unknown, expired, or its account no longer exists. After a deploy the
    in-memory list is empty, so the first request with a token loads it from the database and signs nobody out."""
    if not token:
        return None
    now = time.time()
    user = _sessions.get(token)
    if user is not None:
        exp = _session_expiry.get(token)
        if exp is not None and now > exp:
            _session_forget(token)
            return None
        return user
    if now - _session_misses.get(token, 0.0) < 60:
        return None
    try:
        conn = get_db()
        row = conn.execute("SELECT username, expires_at FROM login_sessions WHERE token_hash=?", (_token_hash(token),)).fetchone()
        conn.close()
    except Exception:
        return None                                   # database trouble: refuse this request, but do not remember it as a miss
    if row:
        try:
            exp = datetime.fromisoformat(row[1]).timestamp()
        except ValueError:
            exp = 0.0
        if exp > now and row[0] in _USERS:
            _sessions[token] = row[0]
            _session_expiry[token] = exp
            return row[0]
        _session_forget(token)                        # expired, or the account has been removed
    if len(_session_misses) > 2000:
        _session_misses.clear()
    _session_misses[token] = now
    return None


def _presence_touch(token: str, username: str) -> None:
    """Note that this signed-in browser is active right now. Every authenticated request counts, not only the page's own
    check-in, so a phone or TV that is still running an older copy of the page (for example right after a deploy), or a page
    that is only polling, is counted as online too."""
    prev = _presence.get(token)
    entry = {"username": username, "seen": time.time(), "db_at": prev.get("db_at", 0.0) if prev else 0.0}
    _presence[token] = entry
    _usage_record(token, username, entry)


def require_auth(session: Optional[str] = Cookie(default=None)) -> str:
    username = _session_user(session)
    if username is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _presence_touch(session, username)
    return username


def _require_roles(*roles: str):
    """Login required, and the role must be one of `roles` (admin always passes)."""
    allowed = set(roles) | {"admin"}

    def _dep(username: str = Depends(require_auth)) -> str:
        if _ROLES.get(username, "guest") not in allowed:
            raise HTTPException(status_code=403, detail="Not allowed for this login.")
        return username

    return _dep


# Mirrors ROLE_TABS in index.html: OKS-side DMS/portal routes serve the roles
# that can open My Portal; Minnesota routes serve only minnesota.
_require_oks_dms = _require_roles("oks", "manager", "teamlead", "clerk")
_require_mn_dms = _require_roles("minnesota")
# The Arizona-audit login (patrick) can also open both My Portals and Performance by Name. It reads the live boards and can take
# part in team chat and door notes, but it is kept out of everything that writes to DMS (stamps, schedule upload), assigns unloader
# names or posts announcements, so those routes stay on _require_oks_dms / _require_mn_dms / _require_unloader_write.
_require_oks_view = _require_roles("oks", "manager", "teamlead", "clerk", "azaudit")
_require_mn_view = _require_roles("minnesota", "azaudit")

# Tully NY beta: reachable by ONE named login, not by a role (dean is also "admin" and is deliberately kept out). Anyone else who
# is signed in gets a plain 404, so the routes look like they do not exist.
# OFF by default: with TULLY_BETA_ENABLED unset, nobody (not even james) sees or can call anything Tully. Set TULLY_BETA_ENABLED=1
# (locally or on Railway) to turn the beta back on for the james login.
_TULLY_BETA_USER = "james" if os.environ.get("TULLY_BETA_ENABLED", "").strip().lower() in ("1", "true", "yes", "on") else None


def _require_tully_beta(username: str = Depends(require_auth)) -> str:
    if username != _TULLY_BETA_USER:
        raise HTTPException(status_code=404, detail="Not found")
    return username


def _tully_beta_flag(username: str) -> Dict[str, Any]:
    """Merged into /api/login and /api/me. The key is only present for the beta login, so other logins never see it."""
    return {"tully_beta": True} if username == _TULLY_BETA_USER else {}


# ── Auth routes ───────────────────────────────────────────────────────────────

@app.post("/api/login")
def login(creds: LoginIn, response: Response):
    pw_hash = _hash(creds.password)
    stored  = _USERS.get(creds.username.strip().lower())
    if stored is None or stored != pw_hash:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    token = secrets.token_hex(32)
    uname = creds.username.strip().lower()
    _session_store(token, uname)
    response.set_cookie(
        "session", token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * _SESSION_DAYS,
        secure=os.environ.get("RAILWAY_ENVIRONMENT") is not None,
    )
    # Record visit for daily counter
    try:
        conn = get_db()
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("INSERT INTO visits (username, visited_at) VALUES (?, ?)", (uname, now))
        conn.commit()
        conn.close()
    except Exception:
        pass
    return {"ok": True, "username": uname, "role": _ROLES.get(uname, "guest"), **_tully_beta_flag(uname)}


@app.on_event("startup")
def _prune_login_sessions() -> None:
    try:
        conn = get_db()
        conn.execute("DELETE FROM login_sessions WHERE expires_at < ?", (datetime.now(timezone.utc).isoformat(),))
        conn.commit()
        conn.close()
    except Exception:
        pass


@app.post("/api/logout")
def logout(response: Response, session: Optional[str] = Cookie(default=None)):
    if session:
        _session_forget(session)
        _presence.pop(session, None)
    response.delete_cookie("session")
    return {"ok": True}


def _usage_day_key(day: str) -> str:
    """The business date as YYYY-MM-DD (the usage tables sort on it)."""
    d = _sr.parse_business_date(day)
    return d.strftime("%Y-%m-%d") if d else day


def _usage_load_day(day: str) -> None:
    """Start tracking a business date: reload its busiest moment and the browsers already seen from the database, so a
    deploy or restart in the middle of a shift loses nothing."""
    _presence_peak.update(day=day, count=0, at="")
    _usage_seen.clear()
    try:
        key = _usage_day_key(day)
        conn = get_db()
        row = conn.execute("SELECT peak_count, peak_at FROM usage_daily WHERE business_date=?", (key,)).fetchone()
        if row:
            _presence_peak.update(count=row[0] or 0, at=row[1] or "")
        for (h,) in conn.execute("SELECT session_hash FROM usage_sessions WHERE business_date=?", (key,)).fetchall():
            _usage_seen.add(h)
        old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")
        conn.execute("DELETE FROM usage_sessions WHERE business_date < ?", (old,))
        conn.execute("DELETE FROM usage_daily WHERE business_date < ?", (old,))
        conn.commit()
        conn.close()
    except Exception:
        pass                                          # the live counter keeps working without the history


def _usage_record(token: str, username: str, entry: Dict[str, Any]) -> None:
    """Note that this browser used the site on the current business date. The first check-in writes a row; after that it is
    refreshed at most every two minutes, so the database sees a handful of writes a minute, not one per check-in."""
    try:
        day = _dms_business_date(None)
        if _presence_peak["day"] != day:
            _usage_load_day(day)
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        now = time.time()
        if h in _usage_seen and now - entry.get("db_at", 0.0) < 120:
            return
        iso = datetime.now(timezone.utc).isoformat()
        conn = get_db()
        conn.execute(
            "INSERT INTO usage_sessions (business_date, session_hash, username, first_seen, last_seen) VALUES (?,?,?,?,?) "
            "ON CONFLICT(business_date, session_hash) DO UPDATE SET last_seen=excluded.last_seen",
            (_usage_day_key(day), h, username, iso, iso),
        )
        conn.commit()
        conn.close()
        _usage_seen.add(h)
        entry["db_at"] = now
    except Exception:
        pass


def _usage_save_peak(day: str) -> None:
    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO usage_daily (business_date, peak_count, peak_at) VALUES (?,?,?) "
            "ON CONFLICT(business_date) DO UPDATE SET peak_count=excluded.peak_count, peak_at=excluded.peak_at",
            (_usage_day_key(day), _presence_peak["count"], _presence_peak["at"]),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _presence_summary(now: Optional[float] = None) -> Dict[str, Any]:
    """Who is online right now: the total and a count per login, the busiest moment of the current business date and how
    many different browsers have used the site on it (the last two come from the database, so they survive a deploy)."""
    now = time.time() if now is None else now
    for token in [t for t, p in _presence.items() if now - p["seen"] > _PRESENCE_TTL or t not in _sessions]:
        _presence.pop(token, None)
    per_login: Dict[str, int] = {}
    for p in _presence.values():
        per_login[p["username"]] = per_login.get(p["username"], 0) + 1
    total = len(_presence)
    day = _dms_business_date(None)               # the shift's date, so the peak does not reset at midnight mid-shift
    if _presence_peak["day"] != day:
        _usage_load_day(day)
    if total > _presence_peak["count"]:
        _presence_peak.update(count=total, at=datetime.now(timezone.utc).isoformat())
        _usage_save_peak(day)
    logins = [{"username": u, "role": _ROLES.get(u, "guest"), "count": c} for u, c in per_login.items()]
    logins.sort(key=lambda x: (-x["count"], x["username"]))
    return {"ok": True, "total": total, "logins": logins, "browsers_today": len(_usage_seen),
            "peak": {"count": _presence_peak["count"], "at": _presence_peak["at"]}}


@app.post("/api/presence")
def presence_beat(username: str = Depends(require_auth)):
    """A signed-in page checks in (require_auth notes the session as active) and gets back who is online, any login."""
    return _presence_summary()


@app.get("/api/usage-history")
def usage_history(days: int = 14, username: str = Depends(_require_roles())):
    """Admin only: for each recent business date, the busiest moment and how many different browsers used the site, per login."""
    days = max(1, min(int(days), 120))
    cutoff = (datetime.now(DMS_BUSINESS_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = get_db()
    peaks = {r[0]: (r[1], r[2] or "") for r in conn.execute(
        "SELECT business_date, peak_count, peak_at FROM usage_daily WHERE business_date >= ?", (cutoff,)).fetchall()}
    per: Dict[str, Dict[str, int]] = {}
    for d, u, n in conn.execute(
            "SELECT business_date, username, COUNT(*) FROM usage_sessions WHERE business_date >= ? GROUP BY business_date, username",
            (cutoff,)).fetchall():
        per.setdefault(d, {})[u] = n
    conn.close()
    out = []
    for d in sorted(set(peaks) | set(per), reverse=True):
        logins = sorted(per.get(d, {}).items(), key=lambda kv: (-kv[1], kv[0]))
        out.append({"date": d, "peak": peaks.get(d, (0, ""))[0], "peak_at": peaks.get(d, (0, ""))[1],
                    "browsers": sum(n for _, n in logins), "logins": [{"username": u, "browsers": n} for u, n in logins]})
    return {"ok": True, "days": out}


@app.get("/api/me")
def me(username: str = Depends(require_auth)):
    return {"username": username, "role": _ROLES.get(username, "guest"), **_tully_beta_flag(username)}


@app.get("/api/daily-visitors")
def daily_visitors(username: str = Depends(require_auth)):
    """Return count of logins in the last 24 hours."""
    try:
        conn = get_db()
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM visits WHERE visited_at >= ?", (cutoff,)
        ).fetchone()
        conn.close()
        return {"count": row["cnt"] if row else 0}
    except Exception:
        return {"count": 0}


# ── Reports ───────────────────────────────────────────────────────────────────

@app.post("/api/reports", status_code=201)
def create_report(report: ReportIn, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        cur = conn.execute(
            """INSERT INTO reports (filename, uploaded_at, row_count, headers, rows, selectors)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                report.filename,
                datetime.now(timezone.utc).isoformat(),
                len(report.rows),
                json.dumps(report.headers),
                json.dumps(report.rows),
                json.dumps(report.selectors),
            ),
        )
        rid = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return {"id": rid, "filename": report.filename, "row_count": len(report.rows)}


@app.get("/api/reports")
def list_reports(_: str = Depends(require_auth)):
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, filename, uploaded_at, row_count FROM reports ORDER BY uploaded_at DESC"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


@app.get("/api/reports/{report_id}")
def get_report(report_id: int, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Report not found")
    return {
        "id":          row["id"],
        "filename":    row["filename"],
        "uploaded_at": row["uploaded_at"],
        "row_count":   row["row_count"],
        "headers":     json.loads(row["headers"]),
        "rows":        json.loads(row["rows"]),
        "selectors":   json.loads(row["selectors"]),
    }


@app.delete("/api/reports/{report_id}")
def delete_report(report_id: int, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM reports WHERE id = ?", (report_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ── Audit decisions ───────────────────────────────────────────────────────────

@app.get("/api/decisions")
def list_decisions(report_id: Optional[int] = None, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        if report_id is not None:
            rows = conn.execute(
                "SELECT * FROM audit_decisions WHERE report_id = ? ORDER BY decided_at DESC",
                (report_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_decisions ORDER BY decided_at DESC"
            ).fetchall()
    finally:
        conn.close()
    return [
        {**dict(r), "po_keys": json.loads(r["po_keys"] or "[]")}
        for r in rows
    ]


@app.post("/api/decisions")
def save_decision(d: DecisionIn, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO audit_decisions
                (truck_key, decision, report_id, po_keys, supplier_key, decided_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(truck_key) DO UPDATE SET
                decision     = excluded.decision,
                report_id    = excluded.report_id,
                po_keys      = excluded.po_keys,
                supplier_key = excluded.supplier_key,
                decided_at   = excluded.decided_at
            """,
            (
                d.truck_key,
                d.decision,
                d.report_id,
                json.dumps(d.po_keys or []),
                d.supplier_key,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.delete("/api/decisions")
def delete_decision(truck_key: str, _: str = Depends(require_auth)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM audit_decisions WHERE truck_key = ?", (truck_key,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}




# ── Frontend ──────────────────────────────────────────────────────────────────


def _dms_fetch_pair(session: Dict[str, Any], base_payload: Dict[str, Any]):
    """The two DMS reads behind a board (load details and stamps), made at the same time instead of one after the other, so a
    refresh takes as long as the slower call, not both."""
    config = session["config"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        loads_f = pool.submit(_dms_json_request, "api/load/getloaddetails", base_payload, config)
        stamps_f = pool.submit(_dms_json_request, "api/stamp/getStamps", base_payload, config)
        return loads_f.result(), stamps_f.result()


# One shared copy of each dock's board. Every open page polls, and each used to make its own pair of DMS calls (OKS had no sharing
# at all), so more people watching meant more load on DMS and no fresher data. Now at most one refresh per dock per
# _PORTAL_CACHE_SECONDS reaches DMS however many pages are open; a page that asks while a refresh is already running is handed the
# copy we have instead of queueing behind a slow DMS call; and the alert worker uses the same copy.
_PORTAL_CACHE_SECONDS = 8
_PORTAL_STALE_OK_SECONDS = 60          # a copy this old may still be handed out while a refresh is running
_PORTAL_CACHE_KEEP = 12                # business dates kept (people can browse other dates)
_portal_cache: Dict[str, Dict[str, Any]] = {}
_portal_cache_locks: Dict[str, "threading.Lock"] = {}
_portal_cache_guard = threading.Lock()
_portal_cache_gen = [0]                # bumped by every clear, so a refresh that started before a DMS write is not kept after it


def _portal_cached(site: str, date: Optional[str], force: bool, build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    key = f"{site}|{_dms_business_date(date)}"
    with _portal_cache_guard:
        lock = _portal_cache_locks.setdefault(key, threading.Lock())
        entry = _portal_cache.get(key)
    now = time.monotonic()
    if not force and entry and now - entry["at"] < _PORTAL_CACHE_SECONDS:
        return entry["payload"]
    if not force and entry and lock.locked() and now - entry["at"] < _PORTAL_STALE_OK_SECONDS:
        return entry["payload"]                      # someone is already refreshing: use what we have rather than wait
    with lock:                                       # a refresh is needed; callers arriving together share one
        entry = _portal_cache.get(key)
        if not force and entry and time.monotonic() - entry["at"] < _PORTAL_CACHE_SECONDS:
            return entry["payload"]
        gen = _portal_cache_gen[0]
        payload = build()
        with _portal_cache_guard:
            if gen != _portal_cache_gen[0]:
                return payload                       # something was written to DMS while we were reading: do not keep this copy
            _portal_cache[key] = {"at": time.monotonic(), "payload": payload}
            if len(_portal_cache) > _PORTAL_CACHE_KEEP:
                for old in sorted(_portal_cache, key=lambda k: _portal_cache[k]["at"])[: len(_portal_cache) - _PORTAL_CACHE_KEEP]:
                    _portal_cache.pop(old, None)
                    _portal_cache_locks.pop(old, None)
        return payload


def _portal_cache_clear() -> None:
    """Drop the shared copies, after something has been written to DMS, so the next poll shows it straight away."""
    with _portal_cache_guard:
        _portal_cache_gen[0] += 1
        _portal_cache.clear()


def _portal_payload_for(site: str, date: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """The board for a dock from the shared copy (building it from DMS only when the copy is old)."""
    if site == "MN":
        return _portal_cached("MN", date, force, lambda: _build_dms_portal_payload(_ensure_dms_mn_session(force=force), date))
    return _portal_cached("OKS", date, force, lambda: _build_oks_portal_payload(_ensure_dms_session(force=force), date))


def _build_dms_portal_payload(session: Dict[str, Any], date: Optional[str], history_site: Optional[str] = "MN") -> Dict[str, Any]:
    # history_site names the site the vendor turn times / arrivals / unloader stats are recorded under. The default ("MN") is what
    # Minnesota has always used. The Tully beta passes "TULLY" so a read of Tully's board is stored under Tully's own site key and
    # can never end up in Minnesota's tables (None would skip recording altogether).
    info = _dms_business_date(date)
    base_payload = {
        "info": info,
        "loc": session["loc"],
        "userinfo": session["userinfo"],
        "buck": session.get("buck") or {},
    }
    loads_response, stamps_response = _dms_fetch_pair(session, base_payload)
    loads = [x for x in _first_list(loads_response) if isinstance(x, dict)]
    stamps = [x for x in _first_list(stamps_response) if isinstance(x, dict)]
    all_trucks = _merge_dms_portal_rows(loads, stamps)
    board = [t for t in all_trucks if t.get("checkInIso")]
    # Minnesota's Vendors tab builds its turn-time history from completed trucks
    # on every pull (this builder only serves the MN portal).
    if history_site:
        _learn_from_dms(board, info, history_site)
        _record_arrivals(all_trucks, info, history_site)
        _sync_unloader_stats(board, info, history_site)

    def _stat(st):
        return str(st.get("drstat") or "").strip().lower()

    rejected_count = sum(1 for st in stamps if _stat(st) == "rejected")
    no_show_count = sum(
        1 for st in stamps
        if _stat(st) == "late" and not (st.get("drchk") or st.get("clrkchk"))
    )

    now_utc = datetime.now(timezone.utc)
    no_show_trucks = []
    for t in all_trucks:
        if t.get("checkInIso"):
            continue
        appt_iso = t.get("appointmentIso")
        if not appt_iso:
            continue
        try:
            appt_dt = datetime.fromisoformat(appt_iso)
            if appt_dt.tzinfo is None:
                appt_dt = appt_dt.replace(tzinfo=timezone.utc)
            if appt_dt < now_utc:
                no_show_trucks.append({
                    "ref": t.get("ref", ""),
                    "supplier": t.get("supplier", ""),
                    "door": t.get("door", ""),
                    "appointmentIso": appt_iso,
                })
        except Exception:
            pass

    area_summary: Dict[str, Dict[str, Any]] = {}
    for t in all_trucks:
        a = (t.get("area") or "").strip() or "-"
        s = area_summary.setdefault(a, {"area": a, "scheduled": 0, "checked_in": 0, "completed": 0})
        s["scheduled"] += 1
        if t.get("checkInIso"):
            s["checked_in"] += 1
        if t.get("unloadFinishIso") or t.get("receivingFinishIso"):
            s["completed"] += 1
    area_list = sorted(area_summary.values(), key=lambda x: -x["scheduled"])

    door_set = set()
    for t in all_trucks:
        dd = str(t.get("door") or "").strip()
        if dd.isdigit():
            door_set.add(int(dd))

    return {
        "ok": True,
        "business_date": info,
        "location": session["loc"],
        "load_count": len(loads),
        "stamp_count": len(stamps),
        "trucks": board,
        "scheduled_trucks": all_trucks,
        "total_expected": len(all_trucks),
        "checked_in_count": len(board),
        "rejected_count": rejected_count,
        "no_show_count": no_show_count,
        "no_show_trucks": no_show_trucks,
        "area_summary": area_list,
        "doors": sorted(door_set),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/dms/session")
def dms_session_status(_: str = Depends(_require_oks_view)):
    session = _ensure_dms_session()
    loc = session.get("loc") or {}
    return {
        "ok": True,
        "location": {
            "locid": loc.get("locid"),
            "name": loc.get("name") or loc.get("locName") or loc.get("location"),
            "cCode": loc.get("cCode") or loc.get("code"),
        },
        "cached_at": session.get("cached_at"),
    }


@app.get("/api/dms/mn/session")
def dms_mn_session_status(force: bool = False, _: str = Depends(_require_mn_view)):
    session = _ensure_dms_mn_session(force=force)
    loc = session.get("loc") or {}
    return {
        "ok": True,
        "location": {
            "locid": loc.get("locid"),
            "name": loc.get("name") or loc.get("locName") or loc.get("location"),
            "cCode": loc.get("cCode") or loc.get("code"),
        },
        "cached_at": session.get("cached_at"),
    }


def _portal_debug_payload(site: str, date: Optional[str], force: bool) -> Dict[str, Any]:
    """Diagnostic for the Status button: never 500s, returns whatever we can learn about the DMS pull. Read-only."""
    dbg: Dict[str, Any] = {}
    try:
        session = _ensure_dms_mn_session(force=force) if site == "MN" else _ensure_dms_session(force=force)
    except Exception as e:
        return {"ok": False, "debug": {"stage": "login", "error": str(e)}}
    info = _dms_business_date(date)
    base_payload = {
        "info": info, "loc": session["loc"],
        "userinfo": session["userinfo"], "buck": session.get("buck") or {},
    }
    dbg["business_date"] = info
    dbg["location"] = session["loc"]
    try:
        loads_response = _dms_json_request("api/load/getloaddetails", base_payload, session["config"])
        loads = [x for x in _first_list(loads_response) if isinstance(x, dict)]
    except Exception as e:
        loads, dbg["loads_error"] = [], str(e)
    try:
        stamps_response = _dms_json_request("api/stamp/getStamps", base_payload, session["config"])
        stamps = [x for x in _first_list(stamps_response) if isinstance(x, dict)]
    except Exception as e:
        stamps, dbg["stamps_error"] = [], str(e)
    trucks = _merge_dms_portal_rows(loads, stamps)
    dbg.update({
        "load_count": len(loads),
        "stamp_count": len(stamps),
        "load_keys": sorted(loads[0].keys()) if loads else [],
        "stamp_keys": sorted(stamps[0].keys()) if stamps else [],
        "sample_load": loads[0] if loads else None,
        "sample_stamp": stamps[0] if stamps else None,
        "first_truck_normalized": trucks[0] if trucks else None,
        "truck_count": len(trucks),
    })
    return {"ok": True, "debug": dbg}


@app.get("/api/dms/mn/portal")
def dms_mn_portal(date: Optional[str] = None, force: bool = False, debug: bool = False, username: str = Depends(_require_mn_view)):
    """Read Minnesota DMS load/stamp rows for the MN My Portal. This route never writes to DMS."""
    if debug:
        if _ROLES.get(username, "guest") == "azaudit":
            raise HTTPException(status_code=403, detail="Not allowed for this login.")
        return _portal_debug_payload("MN", date, force)
    # Every open Minnesota portal polls this route; the shared copy (see _portal_cached) keeps extra viewers from multiplying the
    # load on DMS. The Sync button (force) skips it.
    return _portal_payload_for("MN", date, force)


@app.get("/api/dms/portal")
def dms_portal(date: Optional[str] = None, force: bool = False, debug: bool = False, username: str = Depends(_require_oks_view)):
    """Read DMS load/stamp rows for My Portal. This route never writes to DMS."""
    # In debug mode, never 500 — capture and return whatever we can learn.
    if debug:
        if _ROLES.get(username, "guest") == "azaudit":
            raise HTTPException(status_code=403, detail="Not allowed for this login.")
        return _portal_debug_payload("OKS", date, force)

    # Every open OKS portal polls this route; the shared copy (see _portal_cached) means one refresh serves them all. The Sync
    # button (force) skips it.
    return _portal_payload_for("OKS", date, force)


def _build_oks_portal_payload(session: Dict[str, Any], date: Optional[str]) -> Dict[str, Any]:
    info = _dms_business_date(date)
    base_payload = {
        "info": info,
        "loc": session["loc"],
        "userinfo": session["userinfo"],
        "buck": session.get("buck") or {},
    }
    loads_response, stamps_response = _dms_fetch_pair(session, base_payload)
    loads = [x for x in _first_list(loads_response) if isinstance(x, dict)]
    stamps = [x for x in _first_list(stamps_response) if isinstance(x, dict)]
    all_trucks = _merge_dms_portal_rows(loads, stamps)
    # Board shows only trucks physically here (checked in). Not-yet-checked-in
    # trucks stay off the board but still count toward total_expected, so shift
    # progress is measured against the whole shift, not just what's on the dock.
    board = [t for t in all_trucks if t.get("checkInIso")]
    # Learn from completed trucks automatically (deduped) so the completion
    # estimate sharpens over time with zero manual save.
    _learn_from_dms(board, info)
    _record_arrivals(all_trucks, info, "OKS")
    _sync_unloader_stats(board, info)
    # Counts for the end-of-shift report.
    def _stat(st):
        return str(st.get("drstat") or "").strip().lower()
    rejected_count = sum(1 for st in stamps if _stat(st) == "rejected")
    no_show_count = sum(
        1 for st in stamps
        if _stat(st) == "late" and not (st.get("drchk") or st.get("clrkchk"))
    )
    # Trucks with a past appointment but still not checked in — shown in the
    # no-show tracker on the frontend.
    now_utc = datetime.now(timezone.utc)
    no_show_trucks = []
    for t in all_trucks:
        if t.get("checkInIso"):
            continue
        appt_iso = t.get("appointmentIso")
        if not appt_iso:
            continue
        try:
            appt_dt = datetime.fromisoformat(appt_iso)
            if appt_dt.tzinfo is None:
                appt_dt = appt_dt.replace(tzinfo=timezone.utc)
            if appt_dt < now_utc:
                no_show_trucks.append({
                    "ref":            t.get("ref", ""),
                    "supplier":       t.get("supplier", ""),
                    "door":           t.get("door", ""),
                    "appointmentIso": appt_iso,
                })
        except Exception:
            pass
    # Per-area summary across ALL scheduled (non-rejected) trucks — feeds both the
    # shift report and the Area Breakdown view.
    area_summary: Dict[str, Dict[str, Any]] = {}
    for t in all_trucks:
        a = (t.get("area") or "").strip() or "—"
        s = area_summary.setdefault(a, {"area": a, "scheduled": 0, "checked_in": 0, "completed": 0})
        s["scheduled"] += 1
        if t.get("checkInIso"):
            s["checked_in"] += 1
        if t.get("unloadFinishIso") or t.get("receivingFinishIso"):
            s["completed"] += 1
    area_list = sorted(area_summary.values(), key=lambda x: -x["scheduled"])
    # Every door used anywhere in today's schedule (so the door map can show the
    # full dock, not just doors with a truck on them right now).
    door_set = set()
    for t in all_trucks:
        dd = str(t.get("door") or "").strip()
        if dd.isdigit():
            door_set.add(int(dd))
    doors = sorted(door_set)
    return {
        "ok": True,
        "business_date": info,
        "location": session["loc"],
        "load_count": len(loads),
        "stamp_count": len(stamps),
        "trucks": board,
        "scheduled_trucks": all_trucks,
        "total_expected": len(all_trucks),
        "checked_in_count": len(board),
        "rejected_count": rejected_count,
        "no_show_count": no_show_count,
        "no_show_trucks": no_show_trucks,
        "area_summary": area_list,
        "doors": doors,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/portal/learn-history")
def portal_learn_history(days: int = 7, _: str = Depends(_require_oks_view)):
    """Backfill vendor learning from the last N days of real DMS shifts so the
    completion estimate is accurate right away instead of only over time."""
    return _learn_history(_ensure_dms_session(), days, "OKS")


@app.post("/api/portal/mn/learn-history")
def portal_mn_learn_history(days: int = 7, _: str = Depends(_require_mn_view)):
    """Same backfill for Minnesota's Vendors tab."""
    return _learn_history(_ensure_dms_mn_session(), days, "MN")


def _learn_history(session: Dict[str, Any], days: int, site: str) -> Dict[str, Any]:
    days = max(1, min(int(days or 7), 30))
    total_learned = 0
    dates_done = []
    base_loc = session["loc"]
    base_user = session["userinfo"]
    base_buck = session.get("buck") or {}
    today = datetime.now()
    for back in range(days):
        d = today - timedelta(days=back)
        info = f"{d.month}/{d.day}/{d.year}"
        payload = {"info": info, "loc": base_loc, "userinfo": base_user, "buck": base_buck}
        try:
            loads = [x for x in _first_list(_dms_json_request("api/load/getloaddetails", payload, session["config"])) if isinstance(x, dict)]
            stamps = [x for x in _first_list(_dms_json_request("api/stamp/getStamps", payload, session["config"])) if isinstance(x, dict)]
            trucks = _merge_dms_portal_rows(loads, stamps)
            learned = _learn_from_dms(trucks, info, site)
            _record_arrivals(trucks, info, site)
            total_learned += learned
            dates_done.append({"date": info, "trucks": len(trucks), "learned": learned})
        except Exception as e:
            dates_done.append({"date": info, "error": str(e)})
    return {"ok": True, "days": days, "total_learned": total_learned, "by_date": dates_done}

class DmsScheduleRowIn(BaseModel):
    row_number: Optional[int] = None
    dms_truck_number: Optional[int] = None
    reference: str = ""
    po: str = ""
    scheduled_text: str = ""
    scheduled_iso: str = ""
    pallets: Optional[int] = None
    quantity: str = ""
    supplier: str = ""
    dock: str = ""
    protection: str = ""
    product_category: str = ""
    incoterm: str = ""
    current_state: str = ""
    area: str = ""
    dock_type: str = ""


class DmsScheduleUploadIn(BaseModel):
    business_date: Optional[str] = None
    rows: List[DmsScheduleRowIn]
    skip_existing: bool = True
    dry_run: bool = False

def _schedule_digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _schedule_po_keys(value: Any) -> List[str]:
    text = str(value or "")
    keys = []
    for part in text.replace(";", ",").split(","):
        digits = _schedule_digits(part)
        if digits:
            keys.append(digits)
    if not keys:
        digits = _schedule_digits(text)
        if digits:
            keys.append(digits)
    return list(dict.fromkeys(keys))


def _schedule_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return max(0, int(float(str(value).strip())))
    except Exception:
        return default


def _schedule_appt_to_utc_string(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("scheduled time is missing")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        parsed = None
        for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                pass
        if parsed is None:
            raise ValueError(f"scheduled time is unreadable: {text}")
        dt = parsed.replace(tzinfo=DMS_BUSINESS_TZ)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=DMS_BUSINESS_TZ)
    return dt.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def _area_matches_hint(area: Any, hint: str) -> bool:
    area_text = " ".join(str(v) for v in area.values()) if isinstance(area, dict) else str(area or "")
    area_text = area_text.lower()
    hint = hint.lower()
    target = hint.split("|", 1)[0].strip()
    if target == "cold plants" and any(word in area_text for word in ("cold", "cooler", "chill", "plant", "produce")):
        return True
    if target == "plants" and any(word in area_text for word in ("plant", "produce", "floral")):
        return True
    if target == "produce" and any(word in area_text for word in ("produce", "fruit", "vegetable", "veggie", "veg")):
        return True
    if target and target not in ("cold plants", "plants"):
        return target in area_text
    pairs = [
        ("freezer", ("freezer", "frozen", "freeze")),
        ("produce", ("produce", "fruit", "fruits", "veg", "vegetable", "vegetables", "veggie", "veggies", "salad")),
        ("cooler", ("cooler", "chill", "chiller", "meat", "dairy", "refrigerated")),
        ("dry", ("dry", "ambient", "grocery", "pantry", "beverage", "household")),
    ]
    for area_key, words in pairs:
        if any(w in hint for w in words) and area_key in area_text:
            return True
    return False


def _schedule_match_text(value: Any) -> str:
    return " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in str(value or "")).split())


_SCHEDULE_TALL_DOOR_THRESHOLD = 0.68
_SCHEDULE_MANUAL_DOOR_RULES = (
    (("sonstegard", "sunrisefarm", "sunrise farm"), True),
    (("frito lay",), False),
    (("niagara", "niagara bottling"), False),
    (("cactus",), True),
    (("taylor farms retail",), True),
    (("taylor farms texas",), False),
    (("bonipak", "boni pak"), True),
    (("simply fresh",), True),
    (("ajm packaging", "snack king", "snak king", "post consumer brands", "aspen", "schulze", "birch"), True),
    (("mowi",), False),
    (("great lakes cheese",), True),
    (("cafe valley",), True),
    (("columbia fruit", "richelieu foods", "la fournee", "pdm vegetables", "bimbo bakehouse"), True),
    (("del monte",), False),
    (("ns brands", "ns brand"), True),
    (("absopure", "absopure water"), False),
    (("saputo cheese", "saputo"), False),
    (("southern corporate packing", "southern corp packing", "southern corp packers", "southern corp packers inc"), False),
    (("ganfer", "ganfer fresh"), False),
    (("aurora organic", "aurora organic dairy"), False),
    (("schrieber", "schreiber"), False),
    (("tanimura and antle", "tanimura antle fresh foods"), True),
)
_SCHEDULE_TALL_HISTORY_CACHE: Optional[List[Dict[str, Any]]] = None


def _schedule_supplier_key(value: Any) -> str:
    text = str(value or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\b(inc|incorporated|llc|ltd|limited|co|corp|corporation|company|lp|plc|usa|us)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _schedule_manual_tall_status(supplier: Any) -> Optional[bool]:
    key = _schedule_supplier_key(supplier)
    if not key:
        return None
    if key == "ns" or key.startswith("ns ") or "ns brand" in key:
        return True
    for patterns, needs_tall in _SCHEDULE_MANUAL_DOOR_RULES:
        for pattern in patterns:
            rule_key = _schedule_supplier_key(pattern)
            if rule_key and (rule_key in key or key in rule_key):
                return needs_tall
    return None


def _schedule_tall_history_rows() -> List[Dict[str, Any]]:
    global _SCHEDULE_TALL_HISTORY_CACHE
    if _SCHEDULE_TALL_HISTORY_CACHE is not None:
        return _SCHEDULE_TALL_HISTORY_CACHE
    rows: List[Dict[str, Any]] = []
    try:
        text = HISTORICAL_DATA_PATH.read_text(encoding="utf-8")
        match = re.search(r'"tallDoorSuppliers"\s*:\s*(\[.*?\])\s*,\s*"doorRanges"', text, re.S)
        if match:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        key = _schedule_supplier_key(item.get("key"))
                        if key:
                            rows.append({**item, "normalized_key": key})
    except Exception:
        rows = []
    _SCHEDULE_TALL_HISTORY_CACHE = rows
    return rows


def _schedule_tall_history_for(supplier: Any) -> Optional[Dict[str, Any]]:
    key = _schedule_supplier_key(supplier)
    if not key:
        return None
    compact_key = key.replace(" ", "")
    for item in _schedule_tall_history_rows():
        history_key = str(item.get("normalized_key") or "")
        compact_history = history_key.replace(" ", "")
        if key == history_key:
            return item
        if len(key) >= 8 and (history_key in key or key in history_key):
            return item
        if len(compact_key) >= 8 and (compact_history in compact_key or compact_key in compact_history):
            return item
    return None


# OKS Dry Produce / Cold Produce split -- once a schedule row is classified as
# "Produce" (see _schedule_dock_type), this decides which side of the dock that
# supplier's produce has actually landed on historically, per the same DMS
# Ranged Report door-history snapshot the Door Suggestor uses (JS side:
# doorRangeHistoryFor / HISTORICAL_DOOR_RANGE_MAP in index.html -- keep both in
# sync). Doors 1-74 = dry side, 75+ = cold side, per James.
_PRODUCE_DRY_DOOR_MAX = 74
_PRODUCE_MANUAL_DOOR_OVERRIDES = (
    (("taylor farms retail",), (80, 84, 86)),
    (("taylor farms texas",), (79, 80, 81, 82, 83, 84, 85, 86)),
    (("bonipak", "boni pak"), (80, 84, 86)),
    (("simply fresh",), (80, 84, 86)),
    (("del monte",), (79, 80, 81, 82, 83, 84, 85, 86, 69, 70, 71, 72, 73, 74)),
)
# C&C genuinely runs both sides depending on the load -- per James, don't guess.
# Always leave it as plain "Produce" rather than mislabeling it Dry or Cold.
_PRODUCE_DOOR_SIDE_EXCLUDED = ("c and c",)
_PRODUCE_DOOR_HISTORY_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def _produce_door_history_rows() -> Dict[str, Dict[str, Any]]:
    global _PRODUCE_DOOR_HISTORY_CACHE
    if _PRODUCE_DOOR_HISTORY_CACHE is not None:
        return _PRODUCE_DOOR_HISTORY_CACHE
    rows: Dict[str, Dict[str, Any]] = {}
    try:
        raw = json.loads((BASE_DIR / "historical_door_ranges.json").read_text(encoding="utf-8"))
        for item in raw:
            if isinstance(item, dict):
                key = _schedule_supplier_key(item.get("key"))
                if key:
                    rows[key] = item
    except Exception:
        rows = {}
    _PRODUCE_DOOR_HISTORY_CACHE = rows
    return rows


def _produce_door_top_doors(supplier: Any) -> Optional[List[Dict[str, Any]]]:
    key = _schedule_supplier_key(supplier)
    if not key:
        return None
    for patterns, doors in _PRODUCE_MANUAL_DOOR_OVERRIDES:
        for pattern in patterns:
            rule_key = _schedule_supplier_key(pattern)
            if rule_key and (rule_key in key or key in rule_key):
                return [{"door": d, "count": 1} for d in doors]
    history = _produce_door_history_rows()
    if key in history:
        return history[key].get("topDoors") or []
    compact_key = key.replace(" ", "")
    for hist_key, item in history.items():
        compact_hist = hist_key.replace(" ", "")
        if len(key) >= 8 and (hist_key in key or key in hist_key):
            return item.get("topDoors") or []
        if len(compact_key) >= 8 and (compact_hist in compact_key or compact_key in compact_hist):
            return item.get("topDoors") or []
    return None


def _produce_door_side(supplier: Any) -> Optional[str]:
    """'Dry' or 'Cold' based on which side of the dock that supplier's produce
    trucks have actually landed on historically. None if there's no history,
    or if the supplier is explicitly excluded (see _PRODUCE_DOOR_SIDE_EXCLUDED)."""
    key = _schedule_supplier_key(supplier)
    if any(key == excluded or key.startswith(excluded + " ") for excluded in _PRODUCE_DOOR_SIDE_EXCLUDED):
        return None
    top_doors = _produce_door_top_doors(supplier)
    if not top_doors:
        return None
    dry_hits = sum(int(d.get("count") or 0) for d in top_doors if int(d.get("door") or 0) <= _PRODUCE_DRY_DOOR_MAX)
    cold_hits = sum(int(d.get("count") or 0) for d in top_doors if int(d.get("door") or 0) > _PRODUCE_DRY_DOOR_MAX)
    if dry_hits == 0 and cold_hits == 0:
        return None
    return "Dry" if dry_hits >= cold_hits else "Cold"


_SCHEDULE_MULTI_PO_TALL_PALLET_THRESHOLD = 26


def _schedule_needs_tall_door(row: DmsScheduleRowIn) -> bool:
    manual = _schedule_manual_tall_status(row.supplier)
    if manual is not None:
        return manual
    # Multi-PO loads with no supplier listed and a heavy pallet count need a
    # tall door (confirmed with James, OKS-only).
    if not row.supplier.strip() and len(_schedule_po_keys(row.po)) > 1:
        if _schedule_int(row.pallets, 0) > _SCHEDULE_MULTI_PO_TALL_PALLET_THRESHOLD:
            return True
    history = _schedule_tall_history_for(row.supplier)
    if not history:
        return False
    total = _schedule_int(history.get("total"), 0)
    tall = _schedule_int(history.get("tall"), 0)
    return bool(total and tall / total >= _SCHEDULE_TALL_DOOR_THRESHOLD)


_SCHEDULE_BREAKDOWN_HISTORY_CACHE: Optional[List[Dict[str, Any]]] = None


def _schedule_breakdown_history_rows() -> List[Dict[str, Any]]:
    global _SCHEDULE_BREAKDOWN_HISTORY_CACHE
    if _SCHEDULE_BREAKDOWN_HISTORY_CACHE is not None:
        return _SCHEDULE_BREAKDOWN_HISTORY_CACHE
    rows: List[Dict[str, Any]] = []
    try:
        text = HISTORICAL_DATA_PATH.read_text(encoding="utf-8")
        match = re.search(r'"breakdownSuppliers"\s*:\s*(\[.*?\])\s*,\s*"tallDoorSuppliers"', text, re.S)
        if match:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        key = _schedule_supplier_key(item.get("key"))
                        if key:
                            rows.append({**item, "normalized_key": key})
    except Exception:
        rows = []
    _SCHEDULE_BREAKDOWN_HISTORY_CACHE = rows
    return rows


def _schedule_breakdown_history_for(supplier: Any) -> Optional[Dict[str, Any]]:
    key = _schedule_supplier_key(supplier)
    if not key:
        return None
    compact_key = key.replace(" ", "")
    for item in _schedule_breakdown_history_rows():
        history_key = str(item.get("normalized_key") or "")
        compact_history = history_key.replace(" ", "")
        if key == history_key:
            return item
        if len(key) >= 8 and (history_key in key or key in history_key):
            return item
        if len(compact_key) >= 8 and (compact_history in compact_key or compact_key in compact_history):
            return item
    return None


def _schedule_needs_breakdown(row: DmsScheduleRowIn) -> bool:
    history = _schedule_breakdown_history_for(row.supplier)
    if not history:
        return False
    total = _schedule_int(history.get("total"), 0)
    breakdowns = _schedule_int(history.get("breakdowns"), 0)
    return bool(total and breakdowns / total >= _SCHEDULE_TALL_DOOR_THRESHOLD)


def _schedule_tall_door_note(row: DmsScheduleRowIn) -> str:
    tall = "YES" if _schedule_needs_tall_door(row) else "NO"
    breakdown = "YES" if _schedule_needs_breakdown(row) else "NO"
    return f"Tall Door: {tall} / Breakdown: {breakdown}"


def _schedule_dock_type(row: DmsScheduleRowIn, use_oks_rules: bool = True) -> str:
    supplier_text = (row.supplier or "").lower()
    supplier_key = _schedule_match_text(row.supplier)
    dock_category_text = " ".join([
        row.dock or "",
        row.product_category or "",
    ]).lower()
    all_text = " ".join([
        row.supplier or "",
        row.area or "",
        row.protection or "",
        row.dock or "",
        row.product_category or "",
    ]).lower()
    dry_supplier_names = (
        "clasen quality chocolate",
        "perfetti van melle usa",
        "interbake foods",
        "silvestri sweets",
        "the hershey company",
        "hershey",
        "gilster mary lee",
    )
    if use_oks_rules and any(name in supplier_key for name in dry_supplier_names):
        return "Dry"
    if use_oks_rules and "falcon" in supplier_key and "farm" in supplier_key:
        return "Cold Plants"
    if use_oks_rules and (any(word in dock_category_text for word in ("plant", "plants", "floral", "flower")) or any(word in supplier_text for word in ("plant", "plants", "floral", "flower"))):
        if any(word in all_text for word in ("cold", "cooler", "chill", "refrigerated")) and "falcon" in supplier_text:
            return "Cold Plants"
        return "Plants"
    if any(word in dock_category_text for word in ("produce", "fruit", "fruits", "veg", "vegetable", "vegetables", "veggie", "veggies", "salad")):
        return "Produce"
    # OKS DMS has a dedicated FRESH MEAT area distinct from COOLER. Only the
    # Product Category column decides this -- not supplier/protection/dock,
    # which just signal temperature zone -- per James: "if it says meat or
    # fish in that column, upload it as dock type Fresh Meat." Minnesota does
    # not use this bucket (its area comes from the deterministic
    # protection/dock table instead), so this stays OKS-only.
    category_text = (row.product_category or "").lower()
    if use_oks_rules and any(word in category_text for word in ("meat", "fish")):
        return "Fresh Meat"
    if any(word in all_text for word in ("freezer", "frozen", "freeze")):
        return "Freezer"
    if any(word in all_text for word in ("cooler", "chill", "chiller", "dairy", "meat", "refrigerated")):
        return "Cooler"
    if any(word in all_text for word in ("dry", "ambient", "grocery", "pantry", "beverage", "household")):
        return "Dry"
    return row.dock_type or row.area or row.dock or ""


# Minnesota schedule uploader — deterministic area mapping ported from Orbit's
# PowerView ALDI schedule parser (orbit/app.py::_parse_aldi_schedule /
# _DMS_AREA_MAP). Confirmed 2026-09 against Minnesota's live DMS area list:
# AMB, CHL, EGGS, FLOOR LOADED, FRESH MEAT, FRZ, INTERNATIONAL,
# PLANTS/FLOWERS, PRODUCE, SLIP SHEET.
_MN_DMS_AREA_MAP: Dict[Any, str] = {
    ("ambient", "std. trailer dry"):     "AMB",
    ("ambient", "floor loaded"):         "FLOOR LOADED",
    ("ambient", "slip sheet"):           "SLIP SHEET",
    ("chiller", "std. trailer cooler"):  "CHL",
    ("chiller", "produce"):              "PRODUCE",
    ("chiller", "fresh meat"):           "FRESH MEAT",
    ("chiller", "eggs"):                 "EGGS",
    ("freezer", "std. trailer freezer"): "FRZ",
}
_MN_DMS_PROT_FALLBACK: Dict[str, str] = {"ambient": "AMB", "chiller": "CHL", "freezer": "FRZ"}
# Dock category alone can also signal these two areas, regardless of protection
# level (confirmed with James: dock type "International" / "Plants/Flowers").
_MN_DMS_DOCK_ONLY_MAP: Dict[str, str] = {
    "international":   "INTERNATIONAL",
    "plants/flowers":   "PLANTS/FLOWERS",
    "plants":           "PLANTS/FLOWERS",
    "flowers":          "PLANTS/FLOWERS",
}


def _mn_schedule_area(row: DmsScheduleRowIn) -> Optional[str]:
    dock_key = (row.dock or row.product_category or "").strip().lower()
    if dock_key in _MN_DMS_DOCK_ONLY_MAP:
        return _MN_DMS_DOCK_ONLY_MAP[dock_key]
    prot_key = (row.protection or "").strip().lower()
    mapped = _MN_DMS_AREA_MAP.get((prot_key, dock_key))
    if mapped:
        return mapped
    return _MN_DMS_PROT_FALLBACK.get(prot_key)


def _dms_area_for_schedule(row: DmsScheduleRowIn, session: Dict[str, Any], business_date: str, use_oks_rules: bool = True) -> Any:
    if not use_oks_rules:
        # Minnesota: try the deterministic PowerView-style table first; only
        # fall through to the fuzzy live-areas hint match below for a
        # protection/dock combination the table doesn't cover.
        mn_area = _mn_schedule_area(row)
        if mn_area:
            return mn_area
    buck = session.get("buck") or {}
    areas = buck.get("areas") if isinstance(buck, dict) else None
    if not areas:
        try:
            buck = _dms_json_request(
                "api/dash/getbucketdata",
                {"info": business_date, "loc": session["loc"]},
                session["config"],
            )
            if isinstance(buck, dict):
                session["buck"] = buck
                areas = buck.get("areas")
        except Exception:
            areas = None
    if isinstance(areas, list) and areas:
        dock_type = _schedule_dock_type(row, use_oks_rules)
        hint = " | " + " ".join([row.area, row.protection, row.dock, row.product_category, row.supplier])
        for area in areas:
            if _area_matches_hint(area, dock_type.lower() + hint):
                return area
        if dock_type in ("Produce", "Plants", "Cold Plants"):
            return dock_type
        return areas[0]
    return _schedule_dock_type(row, use_oks_rules)


def _dms_schedule_upload_model(session: Dict[str, Any]) -> Dict[str, Any]:
    candidates = [
        {"user": {"user": session["userinfo"]}},
        {"user": session["userinfo"]},
    ]
    last_error = None
    for payload in candidates:
        try:
            result = _dms_json_request("api/load/getuploadmodel", payload, session["config"])
            if isinstance(result, dict):
                return result
        except Exception as exc:
            last_error = str(exc)
    return {"_error": last_error or "DMS upload model was not returned."}


def _powerview_strip_commodity_code(value: str) -> str:
    """PowerView's cleanup (orbit/app.py::_strip_commodity_code): the ALDI
    schedule codes commodities as "0008 Fruits & Vegetables"; DMS wants just
    "Fruits & Vegetables". Only strips a leading run of digits + whitespace."""
    text = str(value or "").strip()
    return re.sub(r"^\s*\d+\s+", "", text) if text else ""


def _powerview_incoterm_tag_supplier(supplier: str, incoterm: str) -> str:
    """PowerView's incoterm 'vendor' tag mode (orbit/app.py::_apply_incoterm_tag):
    prefix the supplier with its Incoterm code in parentheses, e.g.
    "(DDP) Waterloo Sparkling Water Corp." or "(EXW) Some Vendor Inc."."""
    code = str(incoterm or "").strip().upper()
    if not code:
        return supplier
    return f"({code}) {supplier}".strip()


def _dms_schedule_insert_payload(
    row: DmsScheduleRowIn,
    session: Dict[str, Any],
    business_date: str,
    truck_number: int,
    upload_model: Optional[Dict[str, Any]] = None,
    use_oks_rules: bool = True,
) -> Dict[str, Any]:
    notes = _schedule_tall_door_note(row) if use_oks_rules else "Imported from schedule"

    base_insert: Dict[str, Any] = {}
    if isinstance(upload_model, dict) and isinstance(upload_model.get("insert"), dict):
        base_insert.update(upload_model["insert"])

    dock_type = _schedule_dock_type(row, use_oks_rules)
    if use_oks_rules and dock_type == "Produce":
        # Informational only -- appended to the free-text notes field so the
        # dock team sees which side history favors. Deliberately NOT fed into
        # dock_type/area/load: those drive live DMS area matching, and "Dry
        # Produce"/"Cold Produce" wouldn't match a real DMS area name.
        produce_side = _produce_door_side(row.supplier)
        if produce_side:
            side_range = "doors 1-74" if produce_side == "Dry" else "doors 75+"
            notes = f"{notes} / Produce: {produce_side.upper()} SIDE ({side_range})"
    if use_oks_rules:
        # OKS keeps the full PO string intact (even a multi-PO cell like
        # "7521444135,7522401186") -- that's what lets My Portal's search box
        # find the truck by typing any one of its PO numbers.
        po_number = row.po.strip()
    else:
        # Minnesota only wants the first PO written into DMS's actual PO
        # Number field (confirmed with James 2026-09-10) -- a multi-PO cell
        # like "7521444135,7522401186" becomes just "7521444135". This means
        # only the first PO is searchable/duplicate-detectable in DMS for MN
        # multi-PO loads; that tradeoff was accepted in exchange for DMS not
        # showing every PO jammed into one field.
        po_number = re.split(r"[,;]", row.po.strip())[0].strip() or row.po.strip()
    category_desc = row.product_category.strip() if use_oks_rules else _powerview_strip_commodity_code(row.product_category)
    supplier_fallback = "MULTI PO SUPPLIER NOT KNOWN" if use_oks_rules else "MULTI PO - VENDOR NOT SPECIFIED"
    supplier_value = row.supplier.strip() or supplier_fallback
    supplier_value = _powerview_incoterm_tag_supplier(supplier_value, row.incoterm)
    base_insert.update({
        "area": _dms_area_for_schedule(row, session, business_date, use_oks_rules),
        "poNum": po_number,
        "appt": _schedule_appt_to_utc_string(row.scheduled_iso or row.scheduled_text),
        "trkNum": max(1, int(truck_number or 1)),
        "doorNum": 0,
        "load": dock_type or row.protection.strip() or row.dock.strip() or "ALDI Schedule",
        "sup": supplier_value,
        "qty": _schedule_int(row.pallets, 0),
        "carr": str(base_insert.get("carr") or ""),
        "notes": notes,
        "desc": category_desc or dock_type or row.dock.strip(),
        "cabNum": str(base_insert.get("cabNum") or ""),
    })

    return {
        "ins": base_insert,
        "loc": session["loc"],
        "tzOffset": int(datetime.now().astimezone().utcoffset().total_seconds() / -60),
        "busDate": business_date,
    }


def _dms_success(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("operationSuccess") is False or result.get("ok") is False or result.get("success") is False:
            return False
        if result.get("error"):
            return False
    return True


def _run_dms_schedule_upload(session: Dict[str, Any], body: DmsScheduleUploadIn, use_oks_rules: bool = True) -> Dict[str, Any]:
    if not body.rows:
        raise HTTPException(status_code=400, detail="No schedule rows were provided.")
    if len(body.rows) > 300:
        raise HTTPException(status_code=400, detail="Schedule upload is limited to 300 rows at a time.")

    business_date = _dms_business_date(body.business_date)
    upload_model = _dms_schedule_upload_model(session)
    model_error = upload_model.get("_error") if isinstance(upload_model, dict) else "DMS upload model was not returned."
    existing_keys = set()
    if body.skip_existing:
        try:
            existing_payload = {
                "info": business_date,
                "loc": session["loc"],
                "userinfo": session["userinfo"],
                "buck": session.get("buck") or {},
            }
            existing_loads = [
                x for x in _first_list(_dms_json_request("api/load/getloaddetails", existing_payload, session["config"]))
                if isinstance(x, dict)
            ]
            for item in existing_loads:
                for key in _schedule_po_keys(item.get("poNum") or item.get("po")):
                    existing_keys.add(f"po:{key}")
        except Exception as exc:
            # Never carry on as if DMS were empty: that would re-insert every PO that is already there.
            raise HTTPException(
                status_code=502,
                detail="Could not check DMS for loads that already exist (" + str(exc)[:160] + "). "
                       "Nothing was uploaded. Try again in a moment.",
            )

    results = []
    inserted = skipped = failed = 0
    next_truck_number = 1
    truck_number_by_reference: Dict[str, int] = {}
    for index, row in enumerate(body.rows, start=1):
        po_keys = _schedule_po_keys(row.po)
        row_id = row.row_number or index
        reference_key = _schedule_digits(row.reference) or row.reference.strip().upper()
        truck_number = 0
        try:
            if not po_keys:
                raise ValueError("PO number is missing")
            if not row.scheduled_iso and not row.scheduled_text:
                raise ValueError("scheduled time is missing")
            if body.skip_existing and any(f"po:{key}" in existing_keys for key in po_keys):
                skipped += 1
                results.append({"row": row_id, "status": "Skipped", "message": "Already appears to exist in DMS.", "reference": row.reference, "po": row.po})
                continue

            if reference_key:
                if reference_key not in truck_number_by_reference:
                    truck_number_by_reference[reference_key] = next_truck_number
                    next_truck_number += 1
                truck_number = truck_number_by_reference[reference_key]
            else:
                truck_number = next_truck_number
                next_truck_number += 1

            payload = _dms_schedule_insert_payload(row, session, business_date, truck_number, upload_model, use_oks_rules)
            if body.dry_run:
                skipped += 1
                results.append({"row": row_id, "status": "Ready", "message": "Ready to upload.", "reference": row.reference, "po": row.po, "truck_number": truck_number})
                continue

            result = _dms_json_request("api/load/insertLoadDetails", payload, session["config"])
            if not _dms_success(result):
                failed += 1
                results.append({
                    "row": row_id,
                    "status": "Failed",
                    "message": str((result or {}).get("userMessage") or (result or {}).get("error") or "DMS rejected the row."),
                    "reference": row.reference,
                    "po": row.po,
                    "truck_number": truck_number,
                })
                continue
            inserted += 1
            _portal_cache_clear()
            for key in po_keys:
                existing_keys.add(f"po:{key}")
            results.append({"row": row_id, "status": "Inserted", "message": "Created in DMS.", "reference": row.reference, "po": row.po, "truck_number": truck_number})
        except Exception as exc:
            failed += 1
            results.append({"row": row_id, "status": "Failed", "message": str(exc), "reference": row.reference, "po": row.po, "truck_number": truck_number})

    return {
        "ok": failed == 0,
        "business_date": business_date,
        "inserted": inserted,
        "skipped": skipped,
        "failed": failed,
        "model_error": model_error,
        "results": results,
    }


@app.get("/api/dms/schedule-upload-model")
def dms_schedule_upload_model(_: str = Depends(_require_oks_dms)):
    session = _ensure_dms_session()
    model = _dms_schedule_upload_model(session)
    insert_model = model.get("insert") if isinstance(model, dict) else None
    buck = session.get("buck") if isinstance(session.get("buck"), dict) else {}
    return {
        "ok": not bool(isinstance(model, dict) and model.get("_error")),
        "model_error": model.get("_error") if isinstance(model, dict) else "DMS upload model was not returned.",
        "insert_fields": sorted(insert_model.keys()) if isinstance(insert_model, dict) else [],
        "areas": buck.get("areas") if isinstance(buck, dict) else [],
    }


@app.post("/api/dms/schedule-upload")
def dms_schedule_upload(body: DmsScheduleUploadIn, _: str = Depends(_require_oks_dms)):
    session = _ensure_dms_session()
    return _run_dms_schedule_upload(session, body, use_oks_rules=True)


@app.get("/api/dms/mn/schedule-upload-model")
def dms_mn_schedule_upload_model(_: str = Depends(_require_mn_dms)):
    session = _ensure_dms_mn_session()
    model = _dms_schedule_upload_model(session)
    insert_model = model.get("insert") if isinstance(model, dict) else None
    buck = session.get("buck") if isinstance(session.get("buck"), dict) else {}
    return {
        "ok": not bool(isinstance(model, dict) and model.get("_error")),
        "model_error": model.get("_error") if isinstance(model, dict) else "DMS upload model was not returned.",
        "insert_fields": sorted(insert_model.keys()) if isinstance(insert_model, dict) else [],
        "areas": buck.get("areas") if isinstance(buck, dict) else [],
    }


@app.post("/api/dms/mn/schedule-upload")
def dms_mn_schedule_upload(body: DmsScheduleUploadIn, _: str = Depends(_require_mn_dms)):
    session = _ensure_dms_mn_session()
    return _run_dms_schedule_upload(session, body, use_oks_rules=False)


# ── PowerView-style billing audit ──────────────────────────────────────────────
# Ported from Orbit's /api/audit/billing (orbit/app.py). One OPS invoice XLSX is
# uploaded; the DMS ranged report is pulled live (no second manual file), then
# cross-referenced for missing/mis-dated/mis-counted pallet breakdowns and rate
# mismatches (Straight Pull tiers, breakdown $/pallet, restack $/pallet).
#
# Rates below come from Orbit's own source (dms_settings.py DEFAULTS for
# ALDIFMN/Minnesota; the ALDIOKS SEED_BILL_CODES table in orbit/app.py for OKS).
# ALDIOKS's Internal Breakdown bill code has no cap in that table, so bd_max_charge
# is left uncapped (0) for OKS -- confirm with the real OPS rate agreement if that's
# wrong.
POWERVIEW_RATES: Dict[str, Dict[str, Any]] = {
    "oks": {
        "bd_rate_per_pallet": 5.0,
        "bd_max_charge": 0.0,
        "restack_rate_per_pallet": 5.0,
        "sp_tiers": {
            "8":    {"min_pal": 1,  "max_pal": 12,   "rate": 60.0},
            "8.01": {"min_pal": 13, "max_pal": 24,   "rate": 95.0},
            "8.02": {"min_pal": 25, "max_pal": 48,   "rate": 105.0},
            "8.03": {"min_pal": 49, "max_pal": None, "rate": 115.0},
        },
    },
    "mn": {
        "bd_rate_per_pallet": 6.0,
        "bd_max_charge": 150.0,
        "restack_rate_per_pallet": 25.0,
        "sp_tiers": {
            "8":    {"min_pal": 1,  "max_pal": 12,   "rate": 42.0},
            "8.01": {"min_pal": 13, "max_pal": 24,   "rate": 85.0},
            "8.02": {"min_pal": 25, "max_pal": 60,   "rate": 92.0},
        },
    },
}

_PV_COL_MAP: Dict[str, List[str]] = {
    "date":       ["Entry Date", "Date", "EntryDate"],
    "po":         ["PONumber", "PO Number", "PO #", "PO"],
    "load_type":  ["Load Type", "LoadType"],
    "desc":       ["Long Description", "Description", "LongDescription"],
    "bill_to":    ["Bill To", "BillTo"],
    "task_qty":   ["Task Qty", "TaskQty"],
    "init_pal":   ["Init Pallets", "InitPallets"],
    "pal_bd":     ["Pallet Brk Down", "Pallet Breakdown", "PalletBrkDown"],
    "carrier":    ["Carrier"],
    "vendor":     ["Vendor"],
    "eclipse_mgr":["Eclipse MGR", "EclipseMgr", "Eclipse Mgr", "Manager", "Mgr"],
    "revenue":    ["Revenue Totals", "Revenue", "Amount"],
    "backhaul":   ["Backhaul"],
    "csh":        ["Csh Chk Card", "CshChkCard", "Cash Check Card"],
}

_PV_BD_RE = re.compile(r'\b(\d+)\s*[Cc](?:\s*([\$\*]))?')


def _pv_fcol(headers: List[str], aliases: List[str]) -> Optional[str]:
    hl = {h.lower().strip(): h for h in headers}
    for a in aliases:
        if a.lower() in hl:
            return hl[a.lower()]
    for a in aliases:
        al = a.lower()
        for kl, korig in hl.items():
            if al in kl or kl in al:
                return korig
    return None


def _pv_parse_date(v: Any) -> Optional[Any]:
    if v is None:
        return None
    if hasattr(v, "date") and callable(getattr(v, "date")):
        return v.date()
    if hasattr(v, "year"):
        return v
    s = str(v).strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            pass
    return None


def _pv_parse_dms_date(s: Any) -> Optional[Any]:
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            pass
    return None


def _pv_dms_row_date(row: Dict[str, Any]) -> Optional[Any]:
    for key in ("bizDate", "Bus. Date", "Business Date", "businessDate", "date", "Date"):
        parsed = _pv_parse_dms_date(row.get(key, ""))
        if parsed:
            return parsed
    return None


def _pv_norm_po(po: Any) -> str:
    return re.sub(r'[^0-9]', '', str(po or ''))[:10]


def _pv_tier_for_pallets(tiers: Dict[str, Dict[str, Any]], pallets: float) -> Dict[str, Any]:
    """Pick the tier card whose [min_pal, max_pal] contains `pallets`; falls back
    to the highest tier if `pallets` is above every bounded tier's max."""
    ordered = sorted(tiers.values(), key=lambda t: t["min_pal"])
    for card in ordered:
        if pallets >= card["min_pal"] and (card["max_pal"] is None or pallets <= card["max_pal"]):
            return card
    return ordered[-1] if ordered else {"min_pal": 0, "max_pal": None, "rate": 0.0}


# ── Billing audit export + run history (ported from Orbit's PowerView) ────────
# _billing_audit_tables/_xlsx_bytes/_csv_zip_bytes and the diff helpers below
# are near-verbatim ports of orbit/app.py's billing-audit export and
# "what changed since last audit" comparison, adapted to this app's site
# labels (string "oks"/"mn" instead of a numeric DMS locid).

def _billing_audit_tables(payload: Dict[str, Any]) -> List[Any]:
    """Return [(title, headers, rows, money_col_indices)] from an audit payload."""
    wk = payload.get("week", {}) or {}
    smy = payload.get("summary", {}) or {}
    rec = payload.get("breakdown_recon", {}) or {}
    rng = payload.get("ops_date_range", {}) or {}
    client = payload.get("client_label") or payload.get("dms_location") or "ALDI"
    tables = []

    dms_state = payload.get("dms_status", "")
    if payload.get("dms_error"):
        dms_state = f"{dms_state} ({payload['dms_error']})"
    summary_rows = [
        ["Revenue Week", wk.get("label", "")],
        ["DMS Site", payload.get("dms_location", "")],
        ["OPS Date Range", f"{rng.get('min', '')} - {rng.get('max', '')}"],
        ["DMS Status", dms_state],
        ["", ""],
        ["Total Revenue", smy.get("total_revenue", 0)],
        ["FSPAY Revenue", smy.get("fspay_revenue", 0)],
        [f"{client} Revenue", smy.get("aldi_revenue", 0)],
        ["Total Loads", smy.get("total_loads", 0)],
        ["Total Task Qty", smy.get("total_task_qty", 0)],
        ["Billing Flags", smy.get("flag_count", 0)],
        ["", ""],
        ["DMS c$ Trucks", rec.get("dms_bd_total", 0)],
        ["OPS BD POs", rec.get("ops_bd_total", 0)],
        ["Matched - Correct Date", rec.get("matched_correct", 0)],
        ["Matched - Wrong Date", rec.get("matched_wrong_date", 0)],
        ["Truly Missing", rec.get("truly_missing", 0)],
        ["Est. Unbilled Revenue", rec.get("est_missing_revenue", 0)],
        ["OPS - No DMS c$", rec.get("ops_no_dms", 0)],
        ["Qty Mismatch (revenue)", rec.get("count_mismatch", 0)],
        ["Qty Mismatch Rev Impact", rec.get("count_mismatch_revenue_delta", 0)],
        ["Data Integrity Warnings", rec.get("integrity_warning", 0)],
    ]
    tables.append(("Summary", ["Metric", "Value"], summary_rows, []))

    act_rows = [[
        a.get("load_type", ""), a.get("description", ""), a.get("po_count", 0),
        a.get("task_qty", 0), a.get("total_revenue", 0), a.get("fspay_revenue", 0),
        a.get("aldi_revenue", 0), a.get("avg_rev_po", 0), a.get("rev_pct", 0),
    ] for a in payload.get("activity_breakdown", [])]
    tables.append(("Activity Breakdown",
        ["Load Type", "Description", "PO Count", "Task Qty", "Total Revenue",
         "FSPAY Revenue", f"{client} Revenue", "Avg Rev/PO", "Rev %"],
        act_rows, [5, 6, 7, 8]))

    days = wk.get("days", []) or []
    labels = wk.get("day_labels", []) or []
    dc = payload.get("daily_counts", {}) or {}
    dr = payload.get("daily_revenue", {}) or {}
    daily_rows = []
    for i, dk in enumerate(days):
        counts = dc.get(dk, {}) or {}
        revs = dr.get(dk, {}) or {}
        acts = sorted(set(list(counts.keys()) + list(revs.keys())))
        lbl = labels[i] if i < len(labels) else ""
        for act in acts:
            rv = revs.get(act, {}) or {}
            daily_rows.append([f"{lbl} {dk}".strip(), act, counts.get(act, 0),
                               rv.get("fspay", 0), rv.get("aldi", 0)])
    tables.append(("Daily Load & Revenue",
        ["Day", "Activity", "Loads", "FSPAY Revenue", f"{client} Revenue"],
        daily_rows, [4, 5]))

    bd_rows = []
    for e in rec.get("wrong_date_detail", []):
        bd_rows.append(["Wrong Date", e.get("dms_date", ""), e.get("ops_date", ""),
            e.get("po", ""), e.get("supplier", ""), e.get("carrier", ""),
            e.get("dms_bd", ""), e.get("ops_bd", e.get("ops_task_qty", "")),
            e.get("day_delta", ""), e.get("revenue", ""), e.get("eclipse_mgr", ""),
            e.get("comment", "")])
    for e in rec.get("missing_detail", []):
        bd_rows.append(["Truly Missing", e.get("dms_date", ""), "", e.get("po", ""),
            e.get("supplier", ""), e.get("carrier", ""), e.get("dms_bd", ""), "",
            "", e.get("est_rev", ""), "", e.get("comment", "")])
    for e in rec.get("no_billing_detail", []):
        bd_rows.append(["No Billing Attempt", e.get("dms_date", ""), "", e.get("po", ""),
            e.get("supplier", ""), e.get("carrier", ""), e.get("dms_bd", ""), "",
            "", e.get("est_rev", ""), "", e.get("comment", "")])
    for e in rec.get("count_mismatch_detail", []):
        bd_rows.append(["Qty Mismatch (revenue)", e.get("dms_date", ""), e.get("ops_date", ""),
            e.get("po", ""), e.get("supplier", ""), e.get("carrier", ""),
            e.get("dms_bd", ""), e.get("ops_task_qty", ""), e.get("count_delta", ""),
            e.get("revenue", ""), e.get("eclipse_mgr", ""),
            f"exp ${e.get('expected_rev', 0):g}, delta ${e.get('rev_delta', 0):g} | {e.get('comment', '')}".strip()])
    for e in rec.get("integrity_warning_detail", []):
        bd_rows.append(["Data Integrity (no rev impact)", e.get("dms_date", ""), e.get("ops_date", ""),
            e.get("po", ""), e.get("supplier", ""), e.get("carrier", ""),
            e.get("dms_bd", ""), e.get("ops_bd", ""), e.get("count_delta", ""),
            e.get("revenue", ""), e.get("eclipse_mgr", ""),
            f"ops_bd {e.get('ops_bd','')} vs task_qty {e.get('ops_task_qty','')} | {e.get('comment', '')}".strip()])
    for e in rec.get("ops_no_dms_detail", []):
        bd_rows.append(["Over-billed (OPS no DMS)", "", e.get("ops_date", ""),
            e.get("po", ""), e.get("vendor", ""), e.get("carrier", ""), "",
            e.get("task_qty", ""), "", e.get("revenue", ""), e.get("eclipse_mgr", ""),
            ""])
    tables.append(("Breakdown Detail",
        ["Category", "DMS Date", "OPS Date", "PO", "Supplier/Vendor", "Carrier",
         "DMS c$", "OPS Qty", "Delta", "Revenue/Est", "Eclipse Mgr", "Comment"],
        bd_rows, [10]))

    flag_rows = [[
        f.get("severity", ""), f.get("flag_type", ""), f.get("po", ""), f.get("date", ""),
        f.get("bill_to", ""), f.get("eclipse_mgr", ""), f.get("activity", ""),
        f.get("issue", ""), f.get("billed", ""), f.get("expected", ""),
        f.get("delta", ""), f.get("action", ""),
    ] for f in payload.get("billing_flags", [])]
    tables.append(("Billing Flags",
        ["Severity", "Flag", "PO", "Date", "Bill To", "Eclipse Mgr", "Activity",
         "Issue", "Billed", "Expected", "Delta", "Action"],
        flag_rows, [9, 10, 11]))

    board_rows = [[
        m.get("manager", ""), m.get("total", 0), m.get("errors", 0), m.get("warnings", 0),
        m.get("qty_mismatch", 0), m.get("over_billed", 0), m.get("exposure", 0),
    ] for m in payload.get("error_leaderboard", [])]
    tables.append(("Error Attribution",
        ["Eclipse Manager", "Total Issues", "Rate Errors", "Reviews",
         "Qty Mismatch", "Over-billed", "$ Exposure"],
        board_rows, [7]))

    return tables


def _billing_audit_xlsx_bytes(payload: Dict[str, Any]) -> bytes:
    """Render the audit payload to a styled, multi-sheet, filter/sort-friendly
    workbook: branded header band, zebra striping, borders, number/percent
    formats, text wrapping, and per-sheet highlighting."""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
    HEADER_FONT = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    BASE_FONT = Font(name="Calibri", size=10)
    BOLD_FONT = Font(name="Calibri", size=10, bold=True)
    ZEBRA_FILL = PatternFill("solid", fgColor="EEF2F7")
    _edge = Side(style="thin", color="D9DEE4")
    BORDER = Border(left=_edge, right=_edge, top=_edge, bottom=_edge)
    MONEY_FMT = '$#,##0.00'
    PCT_FMT = '0.0"%"'
    WRAP_COLS = {"Issue", "Action", "Comment"}
    WRAP_WIDTH = 42

    SEV_STYLES = {
        "error": (PatternFill("solid", fgColor="F8D7DA"), Font(name="Calibri", size=10, bold=True, color="842029")),
        "warn": (PatternFill("solid", fgColor="FFF3CD"), Font(name="Calibri", size=10, bold=True, color="664D03")),
        "info": (PatternFill("solid", fgColor="E2E3E5"), Font(name="Calibri", size=10, color="41464B")),
    }
    CAT_FILLS = {
        "Wrong Date": PatternFill("solid", fgColor="FFF3CD"),
        "Truly Missing": PatternFill("solid", fgColor="F8D7DA"),
        "No Billing Attempt": PatternFill("solid", fgColor="F3D9EC"),
        "Qty Mismatch": PatternFill("solid", fgColor="FFE5D0"),
        "Over-billed (OPS no DMS)": PatternFill("solid", fgColor="D1E7DD"),
    }
    POS_FONT = Font(name="Calibri", size=10, bold=True, color="B02A37")
    TOP_FILL = PatternFill("solid", fgColor="FDE2E4")

    wb = Workbook()
    first = True
    for title, headers, rows, money_cols in _billing_audit_tables(payload):
        ws = wb.active if first else wb.create_sheet()
        first = False
        ws.title = title[:31]
        ws.sheet_view.showGridLines = False
        ws.sheet_properties.tabColor = "1F3A5F"
        ncols = len(headers)
        wrap_idx = {i + 1 for i, h in enumerate(headers) if h in WRAP_COLS}
        pct_idx = {i + 1 for i, h in enumerate(headers) if h.strip() == "Rev %"}

        ws.append(headers)
        ws.row_dimensions[1].height = 22
        for c in range(1, ncols + 1):
            cell = ws.cell(row=1, column=c)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = BORDER

        for ri, r in enumerate(rows, start=2):
            ws.append(r)
            blank = all((v is None or v == "") for v in r)
            if blank:
                continue
            zebra = ZEBRA_FILL if (ri % 2 == 0) else None
            for c in range(1, ncols + 1):
                cell = ws.cell(row=ri, column=c)
                cell.font = BASE_FONT
                cell.border = BORDER
                if zebra:
                    cell.fill = zebra
                is_num = isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
                if c in wrap_idx:
                    cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
                else:
                    cell.alignment = Alignment(horizontal=("right" if is_num else "left"), vertical="center")
                if c in money_cols:
                    cell.number_format = MONEY_FMT
                elif c in pct_idx:
                    cell.number_format = PCT_FMT

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{max(len(rows) + 1, 1)}"

        for c in range(1, ncols + 1):
            if c in wrap_idx:
                ws.column_dimensions[get_column_letter(c)].width = WRAP_WIDTH
                continue
            widths = [len(str(headers[c - 1]))]
            widths += [len(str(r[c - 1])) for r in rows if c - 1 < len(r) and r[c - 1] not in (None, "")]
            ws.column_dimensions[get_column_letter(c)].width = min(max(max(widths) + 2, 10), 48)

        if title == "Summary":
            for ri in range(2, len(rows) + 2):
                ws.cell(row=ri, column=1).font = BOLD_FONT
        elif title == "Billing Flags":
            sev_c = 1
            delta_c = headers.index("Delta") + 1 if "Delta" in headers else None
            for ri, r in enumerate(rows, start=2):
                sev = str(r[sev_c - 1]).lower()
                if sev in SEV_STYLES:
                    fill, font = SEV_STYLES[sev]
                    cell = ws.cell(row=ri, column=sev_c)
                    cell.fill = fill; cell.font = font
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                if delta_c:
                    dcell = ws.cell(row=ri, column=delta_c)
                    if isinstance(dcell.value, (int, float)) and dcell.value > 0:
                        dcell.font = POS_FONT
        elif title == "Breakdown Detail":
            for ri, r in enumerate(rows, start=2):
                fill = CAT_FILLS.get(str(r[0]))
                if fill:
                    cell = ws.cell(row=ri, column=1)
                    cell.fill = fill; cell.font = BOLD_FONT
        elif title == "Error Attribution" and rows:
            for c in range(1, ncols + 1):
                cell = ws.cell(row=2, column=c)
                cell.fill = TOP_FILL
                cell.font = BOLD_FONT

    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _billing_audit_csv_zip_bytes(payload: Dict[str, Any]) -> bytes:
    """Render the audit payload to a zip of one CSV per table."""
    import csv as _csv
    import io as _io
    import zipfile as _zip
    buf = BytesIO()
    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as zf:
        for idx, (title, headers, rows, _money) in enumerate(_billing_audit_tables(payload), 1):
            sio = _io.StringIO()
            w = _csv.writer(sio)
            w.writerow(headers)
            w.writerows(rows)
            slug = re.sub(r'[^A-Za-z0-9]+', '-', title).strip('-').lower()
            zf.writestr(f"{idx:02d}-{slug}.csv", sio.getvalue())
    return buf.getvalue()


# ── Billing-audit run comparison — "what changed since the last audit" ───────
def _ba_norm_po(po: Any) -> str:
    return re.sub(r'[^0-9]', '', str(po or ''))[:10]


_BA_PROBLEM_LISTS = (
    ("truly_missing", "missing_detail"),
    ("no_billing", "no_billing_detail"),
    ("qty_mismatch", "count_mismatch_detail"),
    ("integrity_warn", "integrity_warning_detail"),
    ("wrong_date", "wrong_date_detail"),
    ("ops_no_dms", "ops_no_dms_detail"),
)


def _ba_state_map(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """normalized PO -> {state, entry} over the problem lists. POs that are
    clean (matched) aren't enumerated in the payload, so absence == clean."""
    rec = (payload or {}).get("breakdown_recon", {}) or {}
    out: Dict[str, Any] = {}
    for state, key in _BA_PROBLEM_LISTS:
        for e in (rec.get(key) or []):
            po = _ba_norm_po(e.get("po", ""))
            if po and po not in out:
                out[po] = {"state": state, "entry": e}
    return out


def _ba_entry_fields(e: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "supplier": e.get("supplier") or e.get("vendor") or "",
        "carrier": e.get("carrier", ""),
        "dms_bd": e.get("dms_bd"),
        "ops_bd": e.get("ops_bd", e.get("ops_task_qty")),
        "est_rev": e.get("est_rev"),
        "revenue": e.get("revenue"),
        "dms_date": e.get("dms_date", ""),
        "ops_date": e.get("ops_date", ""),
        "eclipse_mgr": e.get("eclipse_mgr", ""),
        "comment": e.get("comment", ""),
    }


def _ba_sig(e: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "dms": (e.get("dms_bd"), e.get("dms_date", ""), e.get("comment", "")),
        "ops": (e.get("ops_bd", e.get("ops_task_qty")), e.get("ops_date", ""), e.get("revenue")),
    }


def _billing_audit_diff(old_payload: Optional[Dict[str, Any]], new_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    old_map, new_map = _ba_state_map(old_payload), _ba_state_map(new_payload)
    resolved, new_issues, still_open, changed = [], [], [], []
    for po in (set(old_map) | set(new_map)):
        o, n = old_map.get(po), new_map.get(po)
        if o and not n:
            resolved.append({"po": po, "was": o["state"], **_ba_entry_fields(o["entry"])})
        elif n and not o:
            new_issues.append({"po": po, "now": n["state"], **_ba_entry_fields(n["entry"])})
        else:
            os_, ns_ = _ba_sig(o["entry"]), _ba_sig(n["entry"])
            if o["state"] == n["state"] and os_ == ns_:
                still_open.append({"po": po, "state": n["state"], **_ba_entry_fields(n["entry"])})
            else:
                changed.append({
                    "po": po, "old_state": o["state"], "new_state": n["state"],
                    "ops_changed": os_["ops"] != ns_["ops"],
                    "dms_changed": os_["dms"] != ns_["dms"],
                    "old": _ba_entry_fields(o["entry"]), "new": _ba_entry_fields(n["entry"]),
                })

    def _flagkey(f: Dict[str, Any]) -> Any:
        return (_ba_norm_po(f.get("po", "")), f.get("flag_type", ""))
    old_flags = {_flagkey(f): f for f in ((old_payload or {}).get("billing_flags") or [])}
    new_flags = {_flagkey(f): f for f in ((new_payload or {}).get("billing_flags") or [])}
    flags_resolved = [old_flags[k] for k in old_flags if k not in new_flags]
    flags_new = [new_flags[k] for k in new_flags if k not in old_flags]

    orec = (old_payload or {}).get("breakdown_recon", {}) or {}
    nrec = (new_payload or {}).get("breakdown_recon", {}) or {}
    osum = (old_payload or {}).get("summary", {}) or {}
    nsum = (new_payload or {}).get("summary", {}) or {}

    def _agg(o: Any, n: Any) -> Dict[str, float]:
        o, n = (o or 0), (n or 0)
        return {"old": round(o, 2), "new": round(n, 2), "delta": round(n - o, 2)}
    aggregate = {
        "est_unbilled": _agg((orec.get("est_missing_revenue", 0) or 0) + (orec.get("est_no_billing_revenue", 0) or 0),
                             (nrec.get("est_missing_revenue", 0) or 0) + (nrec.get("est_no_billing_revenue", 0) or 0)),
        "truly_missing": _agg(orec.get("truly_missing", 0), nrec.get("truly_missing", 0)),
        "no_billing_attempt": _agg(orec.get("no_billing_attempt", 0), nrec.get("no_billing_attempt", 0)),
        "qty_mismatch": _agg(orec.get("count_mismatch", 0), nrec.get("count_mismatch", 0)),
        "qty_mismatch_rev": _agg(orec.get("count_mismatch_revenue_delta", 0), nrec.get("count_mismatch_revenue_delta", 0)),
        "integrity_warn": _agg(orec.get("integrity_warning", 0), nrec.get("integrity_warning", 0)),
        "ops_no_dms": _agg(orec.get("ops_no_dms", 0), nrec.get("ops_no_dms", 0)),
        "matched_correct": _agg(orec.get("matched_correct", 0), nrec.get("matched_correct", 0)),
        "flags": _agg(osum.get("flag_count", 0), nsum.get("flag_count", 0)),
        "total_revenue": _agg(osum.get("total_revenue", 0), nsum.get("total_revenue", 0)),
    }
    return {
        "aggregate": aggregate,
        "resolved": sorted(resolved, key=lambda x: x["po"]),
        "new_issues": sorted(new_issues, key=lambda x: x["po"]),
        "changed": sorted(changed, key=lambda x: x["po"]),
        "still_open": sorted(still_open, key=lambda x: x["po"]),
        "flags_resolved": flags_resolved,
        "flags_new": flags_new,
        "counts": {"resolved": len(resolved), "new_issues": len(new_issues),
                   "changed": len(changed), "still_open": len(still_open),
                   "flags_resolved": len(flags_resolved), "flags_new": len(flags_new)},
    }


def _archive_billing_audit_run(site: str, week_start_str: str, payload: Dict[str, Any],
                                ops_filename: str, ops_bytes: bytes, username: str) -> None:
    """Auto-save this run (result JSON only — DMS is a live, non-reproducible
    pull, so the computed result is the frozen snapshot to diff against later).
    Skips exact-duplicate results (re-run with no change) to avoid clutter."""
    try:
        result_text = json.dumps(payload, sort_keys=True, default=str)
        result_sha = hashlib.sha256(result_text.encode("utf-8")).hexdigest()
        ops_sha = hashlib.sha256(ops_bytes).hexdigest() if ops_bytes else None
        conn = get_db()
        try:
            prev = conn.execute(
                "SELECT result_sha256 FROM billing_audit_runs "
                "WHERE site=? AND week_start=? AND deleted_at IS NULL "
                "ORDER BY run_at DESC, id DESC LIMIT 1",
                (site, week_start_str),
            ).fetchone()
            if not prev or prev["result_sha256"] != result_sha:
                conn.execute(
                    "INSERT INTO billing_audit_runs "
                    "(site, week_start, created_by_user, ops_filename, ops_sha256, result_sha256, result_json) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (site, week_start_str, username, ops_filename, ops_sha, result_sha, result_text),
                )
                conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"billing audit archive error: {exc}")


def _run_powerview_billing_audit(site: str, ops_bytes: bytes, week_start_str: str) -> Dict[str, Any]:
    rates = POWERVIEW_RATES[site]
    bd_rate = rates["bd_rate_per_pallet"]
    bd_max = rates["bd_max_charge"]
    rs_rate = rates["restack_rate_per_pallet"]
    sp_tiers = rates["sp_tiers"]

    try:
        ws_date = datetime.strptime(week_start_str, "%Y-%m-%d").date()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid week_start (expected YYYY-MM-DD).")
    we_date = ws_date + timedelta(days=6)

    # ── Parse OPS XLSX ─────────────────────────────────────────────────────
    try:
        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(ops_bytes), data_only=True, read_only=True)
        ws_xl = wb.active
        all_xl = list(ws_xl.iter_rows(values_only=True))
        wb.close()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not parse OPS file: {exc}")
    if not all_xl:
        raise HTTPException(status_code=400, detail="OPS file is empty.")
    hdrs = [str(c or "").strip() for c in all_xl[0]]
    ops_rows_raw = [
        {hdrs[i]: (cell if cell is not None else "") for i, cell in enumerate(row) if i < len(hdrs)}
        for row in all_xl[1:]
        if any(cell is not None for cell in row)
    ]

    cols = {k: _pv_fcol(hdrs, v) for k, v in _PV_COL_MAP.items()}

    def rv(row: Dict[str, Any], key: str, default: float = 0) -> float:
        c = cols.get(key)
        if not c:
            return default
        v = row.get(c, default)
        if v is None or v == "":
            return default
        try:
            return float(v)
        except Exception:
            return default

    def sv(row: Dict[str, Any], key: str) -> str:
        c = cols.get(key)
        if not c:
            return ""
        return str(row.get(c, "") or "").strip()

    def ops_rev(row: Dict[str, Any]) -> float:
        r = rv(row, "revenue")
        if r:
            return r
        return rv(row, "backhaul") + rv(row, "csh")

    # ── Split OPS rows into week vs wider window ──────────────────────────
    week_rows: List[Any] = []
    all_dated: List[Any] = []
    for r in ops_rows_raw:
        d = _pv_parse_date(sv(r, "date") or r.get(cols.get("date") or "", ""))
        if d is None:
            continue
        all_dated.append((d, r))
        if ws_date <= d <= we_date:
            week_rows.append((d, r))

    # ── Activity breakdown (target week) ───────────────────────────────────
    act_stats: Dict[Any, Dict[str, float]] = defaultdict(lambda: {"total": 0.0, "fspay": 0.0, "aldi": 0.0, "pos": 0, "tq": 0.0})
    for d, r in week_rows:
        lt = sv(r, "load_type")
        desc = sv(r, "desc")
        bt = sv(r, "bill_to").upper()
        rev = ops_rev(r)
        tq = rv(r, "task_qty")
        key = (lt, desc)
        act_stats[key]["total"] += rev
        act_stats[key]["pos"] += 1
        act_stats[key]["tq"] += tq
        if "FSPAY" in bt:
            act_stats[key]["fspay"] += rev
        else:
            act_stats[key]["aldi"] += rev

    total_rev = sum(v["total"] for v in act_stats.values())
    fspay_rev = sum(v["fspay"] for v in act_stats.values())
    aldi_rev = sum(v["aldi"] for v in act_stats.values())
    total_loads = sum(v["pos"] for v in act_stats.values())
    total_tq = sum(v["tq"] for v in act_stats.values())

    act_out = []
    for (lt_raw, desc), v in sorted(act_stats.items(), key=lambda x: -x[1]["total"]):
        pos = v["pos"]
        tot = v["total"]
        act_out.append({
            "load_type": lt_raw,
            "description": desc,
            "total_revenue": round(tot, 2),
            "fspay_revenue": round(v["fspay"], 2),
            "aldi_revenue": round(v["aldi"], 2),
            "po_count": pos,
            "task_qty": round(v["tq"], 1),
            "avg_rev_po": round(tot / pos, 2) if pos else 0,
            "rev_pct": round(tot / total_rev * 100, 1) if total_rev else 0,
        })

    # ── Daily load count + revenue ─────────────────────────────────────────
    day_keys = [(ws_date + timedelta(days=i)).strftime("%m/%d") for i in range(7)]
    day_labels = ["Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]
    daily_counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    daily_rev: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(lambda: defaultdict(lambda: {"fspay": 0.0, "aldi": 0.0}))
    for d, r in week_rows:
        dkey = d.strftime("%m/%d")
        desc = sv(r, "desc") or sv(r, "load_type")
        bt = sv(r, "bill_to").upper()
        rev = ops_rev(r)
        daily_counts[dkey][desc] += 1
        if "FSPAY" in bt:
            daily_rev[dkey][desc]["fspay"] += rev
        else:
            daily_rev[dkey][desc]["aldi"] += rev

    # ── Breakdown detection ─────────────────────────────────────────────────
    def has_bd(comment: Any) -> bool:
        return bool(_PV_BD_RE.search(str(comment or '')))

    def bd_cnt(comment: Any) -> int:
        m = _PV_BD_RE.search(str(comment or ''))
        return int(m.group(1)) if m else 0

    def bd_billed(comment: Any) -> bool:
        m = _PV_BD_RE.search(str(comment or ''))
        return bool(m and m.group(2))

    def lt_key(r: Dict[str, Any]) -> str:
        s = sv(r, "load_type")
        try:
            f = float(s)
        except (ValueError, TypeError):
            return s
        return str(int(f)) if f == int(f) else ("%g" % f)

    def is_bd_row(r: Dict[str, Any]) -> bool:
        if "pallet breakdown" in sv(r, "desc").lower():
            return True
        return lt_key(r) == "70"

    # ── Fetch DMS range data live ───────────────────────────────────────────
    dms_rows_ba: List[Dict[str, Any]] = []
    dms_rows_unfiltered = 0
    dms_err: Optional[str] = None
    dms_loc_label = ""
    for attempt, force_session in enumerate((False, True)):
        try:
            if site == "oks":
                session = _ensure_dms_session(force=force_session)
            else:
                session = _ensure_dms_mn_session(force=force_session)
            config = session["config"]
            loc = session.get("loc") or {}
            dms_loc_label = loc.get("location") or loc.get("locName") or loc.get("name") or ""
            dms_resp = _dms_post("api/ranged/getRanged", {
                "start": f"{ws_date.month}/{ws_date.day}/{ws_date.year}",
                "end":   f"{we_date.month}/{we_date.day}/{we_date.year}",
                "loc":   loc,
            }, config)
            dms_rows_ba = dms_resp.get("rows", []) or []
            dms_rows_unfiltered = len(dms_rows_ba)
            dated_dms_rows = [r for r in dms_rows_ba if _pv_dms_row_date(r)]
            if dated_dms_rows:
                dms_rows_ba = [
                    r for r in dated_dms_rows
                    if ws_date <= _pv_dms_row_date(r) <= we_date
                ]
            dms_err = None
            break
        except HTTPException as exc:
            dms_err = str(exc.detail)
        except Exception as exc:
            dms_err = str(exc)
        # DMS occasionally answers a login with an empty/null 200 that only
        # shows up as garbage further downstream; retry once with a forced
        # fresh login before giving up.

    # ── Breakdown reconciliation ────────────────────────────────────────────
    dms_bd = [r for r in dms_rows_ba if has_bd(r.get("comments", ""))]
    dms_by_po: Dict[str, Dict[str, Any]] = {}
    for r in dms_bd:
        po = _pv_norm_po(r.get("ponum", ""))
        if po:
            dms_by_po[po] = r

    ops_bd_all = [(d, r) for d, r in all_dated if is_bd_row(r)]
    ops_by_po: Dict[str, Any] = {}
    for d, r in ops_bd_all:
        po = _pv_norm_po(sv(r, "po"))
        if po:
            ops_by_po[po] = (d, r)
    ops_bd_week_pos = {
        _pv_norm_po(sv(r, "po"))
        for d, r in ops_bd_all
        if ws_date <= d <= we_date and _pv_norm_po(sv(r, "po"))
    }

    matched_ok: List[Dict[str, Any]] = []
    matched_wd: List[Dict[str, Any]] = []
    truly_miss: List[Dict[str, Any]] = []
    no_billing: List[Dict[str, Any]] = []
    ops_no_dms: List[Dict[str, Any]] = []

    for dpo, dr in dms_by_po.items():
        dd_date = _pv_parse_dms_date(dr.get("bizDate", ""))
        bdc = bd_cnt(dr.get("comments", ""))
        entry = {
            "dms_date": dd_date.strftime("%m/%d/%Y") if dd_date else "",
            "po": dr.get("ponum", ""),
            "supplier": dr.get("sup", ""),
            "carrier": dr.get("carr", ""),
            "dms_bd": bdc,
            "comment": dr.get("comments", ""),
        }
        if dpo in ops_by_po:
            od, orow = ops_by_po[dpo]
            ops_tq = int(rv(orow, "task_qty"))
            ops_pbd = int(rv(orow, "pal_bd") or ops_tq)
            entry["ops_date"] = od.strftime("%m/%d/%Y") if od else ""
            entry["ops_task_qty"] = ops_tq
            entry["ops_bd"] = ops_pbd
            entry["eclipse_mgr"] = sv(orow, "eclipse_mgr")
            entry["qty_match"] = (ops_tq == bdc) if (ops_tq and bdc) else None
            entry["integrity_match"] = ((ops_pbd == ops_tq == bdc) if (ops_pbd and ops_tq and bdc) else None)
            entry["revenue"] = round(ops_rev(orow), 2)
            entry["day_delta"] = (od - dd_date).days if (od and dd_date) else None
            if dd_date and od and dd_date == od:
                matched_ok.append(entry)
            else:
                matched_wd.append(entry)
        else:
            est_rev = min(bdc * bd_rate, bd_max) if (bdc and bd_max) else (bdc * bd_rate if bdc else 0)
            entry.update({
                "plt_count": int(float(dr.get("qty") or 0)),
                "est_rev": est_rev,
                "billed_flag": bd_billed(dr.get("comments", "")),
            })
            if entry["billed_flag"]:
                truly_miss.append(entry)
            else:
                no_billing.append(entry)

    for opo, (od, orow) in ops_by_po.items():
        if opo not in dms_by_po and opo in ops_bd_week_pos:
            ops_no_dms.append({
                "ops_date": od.strftime("%m/%d/%Y") if od else "",
                "po": sv(orow, "po"),
                "vendor": sv(orow, "vendor"),
                "carrier": sv(orow, "carrier"),
                "eclipse_mgr": sv(orow, "eclipse_mgr"),
                "task_qty": int(rv(orow, "task_qty")),
                "revenue": round(ops_rev(orow), 2),
            })

    def _bd_expected(pallets: float) -> float:
        return min(pallets * bd_rate, bd_max) if bd_max else pallets * bd_rate

    count_mismatch = [e for e in (matched_ok + matched_wd) if e.get("qty_match") is False]
    for e in count_mismatch:
        e["count_delta"] = (e.get("ops_task_qty", 0) or 0) - (e.get("dms_bd", 0) or 0)
        exp_rev = _bd_expected(e.get("dms_bd", 0) or 0)
        e["expected_rev"] = round(exp_rev, 2)
        e["rev_delta"] = round(exp_rev - (e.get("revenue", 0) or 0), 2)

    integrity_warn = [e for e in (matched_ok + matched_wd) if e.get("qty_match") is not False and e.get("integrity_match") is False]
    for e in integrity_warn:
        e["count_delta"] = (e.get("ops_bd", 0) or 0) - (e.get("dms_bd", 0) or 0)

    count_mismatch_rev_delta = round(sum(e.get("rev_delta", 0) or 0 for e in count_mismatch), 2)

    # ── Billing flags ────────────────────────────────────────────────────────
    flags: List[Dict[str, Any]] = []
    for d, r in week_rows:
        lt = sv(r, "load_type")
        ltn = lt_key(r)
        rev = ops_rev(r)
        po = sv(r, "po")
        bt = sv(r, "bill_to")
        dsc = sv(r, "desc")
        emgr = sv(r, "eclipse_mgr")
        ds = d.strftime("%m/%d/%Y") if d else ""
        try:
            ip = float(rv(r, "init_pal"))
        except Exception:
            ip = 0
        try:
            tq = float(rv(r, "task_qty"))
        except Exception:
            tq = 0
        try:
            bd = float(rv(r, "pal_bd"))
        except Exception:
            bd = 0

        if rev < 0:
            flags.append({
                "flag_type": "Credit", "po": po, "date": ds, "bill_to": bt, "eclipse_mgr": emgr,
                "activity": dsc or lt,
                "issue": f"Negative revenue ${rev:.2f}. Verify credit matches agreement.",
                "billed": rev, "expected": None, "delta": None,
                "action": "Confirm credit amount matches current rate agreement.",
                "severity": "info",
            })
            continue

        if ltn in sp_tiers and ip > 0:
            card = sp_tiers[ltn]
            if ip < card["min_pal"] or (card["max_pal"] is not None and ip > card["max_pal"]):
                exp_card = _pv_tier_for_pallets(sp_tiers, ip)
                exp_rate = exp_card["rate"]
                if abs(exp_rate - card["rate"]) > 0.01:
                    flags.append({
                        "flag_type": "Wrong Tier", "po": po, "date": ds, "bill_to": bt, "eclipse_mgr": emgr,
                        "activity": dsc or lt,
                        "issue": (f"{int(ip)} pallets coded {dsc} (rate ${card['rate']:.0f}); "
                                  f"pallet count falls in ${exp_rate:.0f} tier."),
                        "billed": rev, "expected": exp_rate, "delta": round(exp_rate - rev, 2),
                        "action": f"Re-invoice at ${exp_rate}. Delta = ${exp_rate - rev:.0f}.",
                        "severity": "error",
                    })
        elif ltn == "70" or "pallet breakdown" in dsc.lower():
            bd_qty = tq if tq > 0 else bd
            if bd_qty > 0:
                exp_rev = _bd_expected(bd_qty)
                if abs(rev - exp_rev) > 0.01:
                    flags.append({
                        "flag_type": "Rate Mismatch", "po": po, "date": ds, "bill_to": bt, "eclipse_mgr": emgr,
                        "activity": dsc or "Pallet Breakdown",
                        "issue": (f"{int(bd_qty)} BD pallets; expected ${exp_rev:.0f} (${bd_rate:g}/pal"
                                  f"{f', cap ${bd_max:g}' if bd_max else ''}). Billed ${rev:.0f}."),
                        "billed": rev, "expected": exp_rev, "delta": round(exp_rev - rev, 2),
                        "action": f"Review billing. Delta = ${abs(exp_rev - rev):.0f}.",
                        "severity": "error" if rev < exp_rev else "warn",
                    })
        elif ltn == "71.04":
            if ip > 0:
                exp_rev = ip * rs_rate
                if abs(rev - exp_rev) > 0.01:
                    flags.append({
                        "flag_type": "Rate Mismatch", "po": po, "date": ds, "bill_to": bt, "eclipse_mgr": emgr,
                        "activity": dsc or "Pallet Restack",
                        "issue": (f"{int(ip)} pallets; expected ${exp_rev:.0f} (${rs_rate:g}/pal). Billed ${rev:.0f}."),
                        "billed": rev, "expected": exp_rev, "delta": round(exp_rev - rev, 2),
                        "action": f"Re-invoice at ${exp_rev:.0f}. Delta = ${abs(exp_rev - rev):.0f}.",
                        "severity": "error",
                    })

    truly_miss.sort(key=lambda x: x.get("dms_date", ""))
    no_billing.sort(key=lambda x: x.get("dms_date", ""))

    ops_dates = [d for d, _ in all_dated if d]
    ops_min = min(ops_dates).strftime("%m/%d/%Y") if ops_dates else "—"
    ops_max = max(ops_dates).strftime("%m/%d/%Y") if ops_dates else "—"

    est_miss_rev = sum(_bd_expected(r.get("dms_bd", 0)) for r in truly_miss)
    est_no_billing_rev = sum(_bd_expected(r.get("dms_bd", 0)) for r in no_billing)

    # ── Error attribution (Eclipse MGR = OPS PO submitter) ──────────────────
    mgr_stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"errors": 0, "warnings": 0, "qty_mismatch": 0, "over_billed": 0, "exposure": 0.0})
    for f in flags:
        m = (f.get("eclipse_mgr") or "").strip() or "(unattributed)"
        if f.get("severity") == "error":
            mgr_stats[m]["errors"] += 1
        elif f.get("severity") in ("warn", "warning"):
            mgr_stats[m]["warnings"] += 1
        if f.get("delta") not in (None, ""):
            try:
                mgr_stats[m]["exposure"] += abs(float(f["delta"]))
            except (TypeError, ValueError):
                pass
    for e in count_mismatch:
        m = (e.get("eclipse_mgr") or "").strip() or "(unattributed)"
        mgr_stats[m]["qty_mismatch"] += 1
    for e in integrity_warn:
        m = (e.get("eclipse_mgr") or "").strip() or "(unattributed)"
        mgr_stats[m]["warnings"] += 1
    for e in ops_no_dms:
        m = (e.get("eclipse_mgr") or "").strip() or "(unattributed)"
        mgr_stats[m]["over_billed"] += 1
    error_leaderboard = sorted(
        ({"manager": m, "errors": s["errors"], "warnings": s["warnings"],
          "qty_mismatch": s["qty_mismatch"], "over_billed": s["over_billed"],
          "total": s["errors"] + s["warnings"] + s["qty_mismatch"] + s["over_billed"],
          "exposure": round(s["exposure"], 2)}
         for m, s in mgr_stats.items()),
        key=lambda x: (-x["total"], -x["exposure"]),
    )
    error_leaderboard = [x for x in error_leaderboard if x["total"] > 0]

    return {
        "week": {
            "start": ws_date.isoformat(), "end": we_date.isoformat(),
            "label": f"{ws_date.strftime('%m/%d/%Y')} – {we_date.strftime('%m/%d/%Y')}",
            "days": day_keys, "day_labels": day_labels,
        },
        "ops_date_range": {"min": ops_min, "max": ops_max},
        "summary": {
            "total_revenue": round(total_rev, 2), "fspay_revenue": round(fspay_rev, 2),
            "aldi_revenue": round(aldi_rev, 2), "total_loads": total_loads,
            "total_task_qty": round(total_tq, 1), "flag_count": len(flags),
        },
        "activity_breakdown": act_out,
        "daily_counts": {k: dict(v) for k, v in daily_counts.items()},
        "daily_revenue": {k: {a: dict(rv2) for a, rv2 in v.items()} for k, v in daily_rev.items()},
        "breakdown_recon": {
            "dms_bd_total": len(dms_bd), "ops_bd_total": len(ops_bd_all),
            "ops_bd_in_week": sum(1 for d, _ in ops_bd_all if ws_date <= d <= we_date),
            "matched_correct": len(matched_ok), "matched_wrong_date": len(matched_wd),
            "truly_missing": len(truly_miss), "no_billing_attempt": len(no_billing),
            "ops_no_dms": len(ops_no_dms), "count_mismatch": len(count_mismatch),
            "integrity_warning": len(integrity_warn),
            "count_mismatch_revenue_delta": count_mismatch_rev_delta,
            "est_missing_revenue": round(est_miss_rev, 2),
            "est_no_billing_revenue": round(est_no_billing_rev, 2),
            "wrong_date_detail": matched_wd, "missing_detail": truly_miss,
            "no_billing_detail": no_billing, "ops_no_dms_detail": ops_no_dms,
            "count_mismatch_detail": count_mismatch, "integrity_warning_detail": integrity_warn,
        },
        "billing_flags": flags,
        "error_leaderboard": error_leaderboard,
        "dms_status": "error" if dms_err else "ok",
        "dms_error": dms_err,
        "dms_location": dms_loc_label or site.upper(),
        "client_label": dms_loc_label or ("ALDIOKS" if site == "oks" else "ALDIFMN"),
        "audit_rates": {
            "bd_rate_per_pallet": bd_rate, "bd_max_charge": bd_max,
            "restack_rate_per_pallet": rs_rate,
            "sp_tiers": sp_tiers,
        },
        "ops_col_detected": {k: v for k, v in cols.items() if v},
        "ops_rows_total": len(ops_rows_raw),
        "ops_rows_in_week": len(week_rows),
        "dms_rows_total": len(dms_rows_ba),
        "dms_rows_unfiltered": dms_rows_unfiltered,
    }


def _billing_audit_response(payload: Dict[str, Any], fmt: Optional[str]) -> Any:
    """JSON payload, or a downloadable xlsx/csv-zip file if `fmt` asks for one."""
    fmt = (fmt or "").lower()
    if fmt not in ("xlsx", "csv"):
        return payload
    site_slug = re.sub(r'[^A-Za-z0-9]+', '', str(payload.get("dms_location") or "site")) or "site"
    stamp = re.sub(r'[^0-9]', '', str((payload.get("week") or {}).get("start") or ""))[:8] or "latest"
    if fmt == "xlsx":
        body = _billing_audit_xlsx_bytes(payload)
        ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        fname = f"BillingAudit_{site_slug}_{stamp}.xlsx"
    else:
        body = _billing_audit_csv_zip_bytes(payload)
        ctype = "application/zip"
        fname = f"BillingAudit_{site_slug}_{stamp}_csv.zip"
    return Response(content=body, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _billing_audit_run_summary(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        p = json.loads(row["result_json"])
    except (TypeError, ValueError):
        p = {}
    rec = p.get("breakdown_recon", {}) or {}
    smy = p.get("summary", {}) or {}
    return {
        "id": row["id"], "run_at": row["run_at"],
        "ops_filename": row["ops_filename"] or "",
        "is_baseline": bool(row["is_baseline"]),
        "dms_status": p.get("dms_status"),
        "truly_missing": rec.get("truly_missing", 0),
        "no_billing_attempt": rec.get("no_billing_attempt", 0),
        "qty_mismatch": rec.get("count_mismatch", 0),
        "matched_correct": rec.get("matched_correct", 0),
        "flag_count": smy.get("flag_count", 0),
        "est_unbilled": round((rec.get("est_missing_revenue", 0) or 0) + (rec.get("est_no_billing_revenue", 0) or 0), 2),
    }


@app.post("/api/dms/billing-audit")
async def dms_billing_audit(
    ops_file: UploadFile = File(...),
    week_start: str = Form(...),
    format: Optional[str] = Form(None),
    username: str = Depends(require_auth),
) -> Any:
    ops_bytes = await ops_file.read()
    payload = _run_powerview_billing_audit("oks", ops_bytes, week_start)
    _archive_billing_audit_run("oks", payload["week"]["start"], payload, ops_file.filename or "", ops_bytes, username)
    return _billing_audit_response(payload, format)


@app.post("/api/dms/mn/billing-audit")
async def dms_mn_billing_audit(
    ops_file: UploadFile = File(...),
    week_start: str = Form(...),
    format: Optional[str] = Form(None),
    username: str = Depends(require_auth),
) -> Any:
    ops_bytes = await ops_file.read()
    payload = _run_powerview_billing_audit("mn", ops_bytes, week_start)
    _archive_billing_audit_run("mn", payload["week"]["start"], payload, ops_file.filename or "", ops_bytes, username)
    return _billing_audit_response(payload, format)


class BillingAuditExportIn(BaseModel):
    format: str
    payload: Dict[str, Any]


@app.post("/api/dms/billing-audit/export")
def dms_billing_audit_export(body: BillingAuditExportIn, _: str = Depends(require_auth)) -> Any:
    fmt = (body.format or "").lower()
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(status_code=400, detail="format must be 'xlsx' or 'csv'.")
    if "breakdown_recon" not in body.payload:
        raise HTTPException(status_code=400, detail="Missing or invalid audit payload.")
    return _billing_audit_response(body.payload, fmt)


@app.get("/api/dms/billing-audit/runs")
def dms_billing_audit_runs(site: str, week: str, _: str = Depends(require_auth)) -> Dict[str, Any]:
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, run_at, ops_filename, is_baseline, result_json FROM billing_audit_runs "
            "WHERE site=? AND week_start=? AND deleted_at IS NULL ORDER BY run_at DESC, id DESC",
            (site, week),
        ).fetchall()
    finally:
        conn.close()
    return {"runs": [_billing_audit_run_summary(r) for r in rows]}


@app.get("/api/dms/billing-audit/diff")
def dms_billing_audit_diff(
    site: Optional[str] = None,
    week: Optional[str] = None,
    from_id: Optional[int] = None,
    to_id: Optional[int] = None,
    _: str = Depends(require_auth),
) -> Dict[str, Any]:
    conn = get_db()
    try:
        if from_id and to_id:
            a = conn.execute("SELECT * FROM billing_audit_runs WHERE id=? AND deleted_at IS NULL", (from_id,)).fetchone()
            b = conn.execute("SELECT * FROM billing_audit_runs WHERE id=? AND deleted_at IS NULL", (to_id,)).fetchone()
            if not a or not b:
                raise HTTPException(status_code=404, detail="Run not found.")
            old_run, new_run = a, b
        else:
            if not site or not week:
                raise HTTPException(status_code=400, detail="site and week (or from_id and to_id) are required.")
            runs = conn.execute(
                "SELECT * FROM billing_audit_runs WHERE site=? AND week_start=? AND deleted_at IS NULL "
                "ORDER BY run_at DESC, id DESC",
                (site, week),
            ).fetchall()
            if not runs:
                return {"comparison": None, "reason": "no runs"}
            new_run = runs[0]
            baseline = next((r for r in runs if r["is_baseline"] and r["id"] != new_run["id"]), None)
            old_run = baseline or (runs[1] if len(runs) > 1 else None)
            if old_run is None:
                return {"comparison": None, "reason": "no prior run", "current": _billing_audit_run_summary(new_run)}
        try:
            diff = _billing_audit_diff(json.loads(old_run["result_json"]), json.loads(new_run["result_json"]))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"Could not parse stored runs: {exc}")
        return {
            "comparison": diff,
            "from": _billing_audit_run_summary(old_run),
            "to": _billing_audit_run_summary(new_run),
            "baseline_used": bool(old_run["is_baseline"]),
        }
    finally:
        conn.close()


class BillingAuditBaselineIn(BaseModel):
    baseline: bool = True


@app.post("/api/dms/billing-audit/runs/{run_id}/baseline")
def dms_billing_audit_set_baseline(run_id: int, body: BillingAuditBaselineIn, _: str = Depends(require_auth)) -> Dict[str, Any]:
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT site, week_start FROM billing_audit_runs WHERE id=? AND deleted_at IS NULL", (run_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Run not found.")
        conn.execute(
            "UPDATE billing_audit_runs SET is_baseline=0 WHERE site=? AND week_start=?",
            (row["site"], row["week_start"]),
        )
        if body.baseline:
            conn.execute("UPDATE billing_audit_runs SET is_baseline=1 WHERE id=?", (run_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": run_id, "is_baseline": bool(body.baseline)}


@app.delete("/api/dms/billing-audit/runs/{run_id}")
def dms_billing_audit_delete_run(run_id: int, _: str = Depends(require_auth)) -> Dict[str, Any]:
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM billing_audit_runs WHERE id=? AND deleted_at IS NULL", (run_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Run not found.")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute("UPDATE billing_audit_runs SET deleted_at=?, is_baseline=0 WHERE id=?", (now, run_id))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "id": run_id, "deleted_at": now}


class ShiftExportIn(BaseModel):
    shift_date: str
    filename: str
    truck_count: int
    csv: str
    trucks: List[Dict[str, Any]] = []

@app.post("/api/portal/export", status_code=201)
def save_shift_export(body: ShiftExportIn, _: str = Depends(_require_oks_dms)):
    safe_name = "".join(c for c in body.filename if c.isalnum() or c in "-_.")
    if not safe_name.endswith(".csv"):
        safe_name += ".csv"
    csv_path = EXPORTS_DIR / safe_name
    csv_path.write_text(body.csv, encoding="utf-8")
    meta_path = EXPORTS_DIR / (safe_name[:-4] + ".json")
    meta_path.write_text(json.dumps({
        "shift_date": body.shift_date,
        "filename": safe_name,
        "truck_count": body.truck_count,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "trucks": body.trucks,
    }, indent=2), encoding="utf-8")
    return {"ok": True, "filename": safe_name}

@app.get("/api/portal/exports")
def list_shift_exports(_: str = Depends(_require_oks_dms)):
    exports = []
    for meta_file in sorted(EXPORTS_DIR.glob("*.json"), reverse=True):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            exports.append({
                "shift_date": data.get("shift_date", ""),
                "filename": data.get("filename", ""),
                "truck_count": data.get("truck_count", 0),
                "saved_at": data.get("saved_at", ""),
            })
        except Exception:
            pass
    return {"ok": True, "exports": exports}

@app.get("/api/portal/exports/{filename}")
def download_shift_export(filename: str, _: str = Depends(_require_oks_dms)):
    safe_name = "".join(c for c in filename if c.isalnum() or c in "-_.")
    csv_path = EXPORTS_DIR / safe_name
    if not csv_path.exists() or csv_path.suffix != ".csv":
        raise HTTPException(status_code=404, detail="Export not found.")
    return FileResponse(str(csv_path), media_type="text/csv", filename=safe_name)

class VendorLearnTruck(BaseModel):
    supplier: Optional[str] = None
    dock_min: Optional[int] = None
    shift_date: Optional[str] = None
    source: Optional[str] = "Manual"
    ref: Optional[str] = None

class VendorLearnIn(BaseModel):
    trucks: List[VendorLearnTruck] = []

@app.post("/api/portal/learn", status_code=201)
def portal_learn(body: VendorLearnIn, _: str = Depends(_require_oks_dms)):
    if not body.trucks:
        return {"ok": True, "inserted": 0}
    conn = get_db()
    now_str = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for t in body.trucks:
        vendor = (t.supplier or "").strip().upper()
        if not vendor or t.dock_min is None or t.dock_min <= 0:
            continue
        if t.dock_min > 720:
            continue  # ignore implausible values (>12 hrs)
        conn.execute(
            "INSERT INTO vendor_unload_times (vendor, dock_min, shift_date, source, truck_ref, recorded_at) VALUES (?,?,?,?,?,?)",
            (vendor, t.dock_min, t.shift_date or "", t.source or "Manual", t.ref or "", now_str)
        )
        inserted += 1
    conn.commit()
    conn.close()
    return {"ok": True, "inserted": inserted}

_require_vendor_stats = _require_roles("oks", "manager", "teamlead", "clerk", "minnesota", "azaudit")


def _site_param(site: str) -> str:
    key = str(site).strip().upper()
    if key == "TULLY":
        return "TULLY"          # beta site; _check_site_role makes it james-only. Never fall through to OKS.
    return "MN" if key == "MN" else "OKS"


def _dms_session_for_site(site: str, force: bool = False) -> Dict[str, Any]:
    if site == "MN":
        return _ensure_dms_mn_session(force=force)
    if site == "TULLY":
        return _ensure_dms_tully_session(force=force)
    return _ensure_dms_session(force=force)


def _check_site_role(username: str, site: str) -> None:
    """Each site's data is only readable/writable by that site's roles (admin and the Arizona-audit login see either)."""
    if site == "TULLY":
        # Beta site: the one named login only (not a role: dean is also admin). 404 so it looks like it does not exist.
        if username != _TULLY_BETA_USER:
            raise HTTPException(status_code=404, detail="Not found")
        return
    role = _ROLES.get(username, "guest")
    if role not in ("admin", "azaudit") and (role == "minnesota") != (site == "MN"):
        raise HTTPException(status_code=403, detail="Not allowed for this login.")


@app.get("/api/portal/vendor-stats")
def portal_vendor_stats(site: str = "OKS", free_min: int = 120, username: str = Depends(_require_vendor_stats)):
    site = _site_param(site)
    free_min = max(30, min(int(free_min or 120), 480))
    _check_site_role(username, site)
    conn = get_db()
    rows = conn.execute("""
        SELECT vendor, dock_min, recorded_at
        FROM vendor_unload_times
        WHERE dock_min > 0 AND dock_min <= 720 AND site = ?
        ORDER BY vendor, recorded_at DESC
    """, (site,)).fetchall()
    conn.close()
    from collections import defaultdict
    by_vendor = defaultdict(list)
    for r in rows:
        by_vendor[r[0]].append(r[1])
    latest_seen = {}
    for r in rows:
        if r[0] not in latest_seen:
            latest_seen[r[0]] = r[2]
    stats = []
    for vendor, mins in sorted(by_vendor.items()):
        mins_sorted = sorted(mins)
        n = len(mins_sorted)
        avg = round(sum(mins_sorted) / n)
        p75 = mins_sorted[int(n * 0.75)]
        over = [x for x in mins_sorted if x > free_min]
        stats.append({
            "vendor": vendor,
            "over_count": len(over),                         # trucks that took longer than the free time (check-in to unload finish)
            "over_min": sum(x - free_min for x in over),     # total minutes past the free time
            "avg_min": avg,
            "p75_min": p75,
            "min_min": mins_sorted[0],
            "max_min": mins_sorted[-1],
            "count": n,
            "last_seen": latest_seen.get(vendor, ""),
        })
    return {"ok": True, "stats": stats}


def _iso_to_dt(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@app.get("/api/portal/arrival-stats")
def portal_arrival_stats(site: str = "OKS", days: int = 30, late_min: int = 30, username: str = Depends(_require_vendor_stats)):
    """Per vendor over the last N nights: trucks scheduled, no-shows (never checked in), and trucks that arrived more than
    late_min minutes after their appointment. Only nights recorded so far are counted."""
    site = _site_param(site)
    _check_site_role(username, site)
    days = max(1, min(int(days or 30), 180))
    late_min = max(5, min(int(late_min or 30), 240))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    conn = get_db()
    rows = conn.execute(
        "SELECT vendor, shift_date, appt_iso, checkin_iso FROM vendor_arrivals WHERE site=?", (site,)
    ).fetchall()
    conn.close()
    by_vendor: Dict[str, Dict[str, Any]] = {}
    for vendor, shift_date, appt_iso, checkin_iso in rows:
        appt = _iso_to_dt(appt_iso)
        if appt is None or appt < cutoff:
            continue
        v = by_vendor.setdefault(vendor, {"vendor": vendor, "scheduled": 0, "no_shows": 0, "late": 0, "late_min_total": 0, "last_no_show": ""})
        v["scheduled"] += 1
        ci = _iso_to_dt(checkin_iso)
        if ci is None:
            v["no_shows"] += 1
            v["last_no_show"] = max(v["last_no_show"], str(shift_date))
            continue
        late = round((ci - appt).total_seconds() / 60)
        if late > late_min:
            v["late"] += 1
            v["late_min_total"] += late
    stats = []
    for v in by_vendor.values():
        v["avg_late_min"] = round(v["late_min_total"] / v["late"]) if v["late"] else 0
        v.pop("late_min_total")
        stats.append(v)
    stats.sort(key=lambda x: (-x["no_shows"], -x["late"], x["vendor"]))
    return {"ok": True, "days": days, "late_min": late_min, "stats": stats}


class DoorNoteIn(BaseModel):
    business_date: str
    truck_key: str
    note: str = ""
    door: str = ""


@app.get("/api/portal/door-notes")
def get_door_notes(site: str = "OKS", business_date: str = "", username: str = Depends(_require_vendor_stats)):
    site = _site_param(site)
    _check_site_role(username, site)
    business_date = business_date.strip()
    if not business_date:
        return {"ok": True, "notes": {}}
    conn = get_db()
    rows = conn.execute(
        "SELECT truck_key, note, updated_by, updated_at FROM door_notes "
        "WHERE site=? AND business_date=? AND note != ''",
        (site, business_date),
    ).fetchall()
    conn.close()
    notes = {r[0]: {"note": r[1], "updated_by": r[2], "updated_at": r[3]} for r in rows}
    return {"ok": True, "notes": notes}


@app.post("/api/portal/door-notes")
def save_door_note(body: DoorNoteIn, site: str = "OKS", username: str = Depends(_require_vendor_stats)):
    site = _site_param(site)
    _check_site_role(username, site)
    business_date = body.business_date.strip()
    truck_key = body.truck_key.strip()[:200]
    if not business_date or not truck_key:
        raise HTTPException(status_code=400, detail="business_date and truck_key are required.")
    note = body.note.strip()[:500]
    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    if note:
        conn.execute(
            "INSERT INTO door_notes (site, business_date, truck_key, note, door, updated_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(site, business_date, truck_key) DO UPDATE SET "
            "note=excluded.note, door=excluded.door, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (site, business_date, truck_key, note, body.door.strip()[:20], username, now_str),
        )
    else:
        conn.execute(
            "DELETE FROM door_notes WHERE site=? AND business_date=? AND truck_key=?",
            (site, business_date, truck_key),
        )
    # Best-effort prune of old shifts so this table doesn't grow forever.
    conn.execute("DELETE FROM door_notes WHERE updated_at < ?", ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),))
    conn.commit()
    conn.close()
    return {"ok": True, "updated_by": username, "updated_at": now_str}


# ── Unloader names (OKS only) ───────────────────────────────────────────────
# An optional name attached to a load from the door map popup. Everyone on OKS
# My Portal sees it; Performance by Name aggregates it per person.

_require_unloader_write = _require_roles("oks", "manager", "teamlead", "clerk", "minnesota")
_require_unloader_read = _require_roles("oks", "manager", "teamlead", "clerk", "minnesota", "azaudit")     # the boards show the names; only the others may change them
_require_performance_read = _require_roles("oks", "manager", "teamlead", "minnesota", "azaudit")


def _clean_unloader_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip()[:40]
    if name and (name.islower() or name.isupper()):
        name = name.title()
    return name


def _unloader_date_iso(business_date: str) -> Optional[str]:
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(business_date.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


class UnloaderIn(BaseModel):
    site: str = "OKS"
    business_date: str
    truck_key: str
    unloader: str = ""
    door: str = ""
    supplier: str = ""
    area: str = ""


@app.get("/api/portal/unloaders")
def get_unloaders(business_date: str = "", site: str = "OKS", username: str = Depends(_require_unloader_read)):
    site = _site_param(site)
    _check_site_role(username, site)
    business_date = business_date.strip()
    conn = get_db()
    assigned: Dict[str, Any] = {}
    if business_date:
        rows = conn.execute(
            "SELECT truck_key, unloader, updated_by, updated_at FROM load_unloaders WHERE site=? AND business_date=?",
            (site, business_date),
        ).fetchall()
        assigned = {r[0]: {"unloader": r[1], "updated_by": r[2], "updated_at": r[3]} for r in rows}
    roster_rows = conn.execute(
        "SELECT unloader, COUNT(*) AS n, MAX(updated_at) AS last FROM load_unloaders WHERE site=? "
        "GROUP BY unloader ORDER BY last DESC LIMIT 80",
        (site,),
    ).fetchall()
    conn.close()
    return {"ok": True, "unloaders": assigned, "roster": [r[0] for r in roster_rows]}


@app.post("/api/portal/unloaders")
def save_unloader(body: UnloaderIn, username: str = Depends(_require_unloader_write)):
    site = _site_param(body.site)
    _check_site_role(username, site)
    business_date = body.business_date.strip()
    truck_key = body.truck_key.strip()[:200]
    if not business_date or not truck_key:
        raise HTTPException(status_code=400, detail="business_date and truck_key are required.")
    name = _clean_unloader_name(body.unloader)
    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    if name:
        # Reuse an existing spelling so "john" and "John" are one person in the stats.
        existing = conn.execute(
            "SELECT unloader FROM load_unloaders WHERE site=? AND lower(unloader)=lower(?) LIMIT 1", (site, name)
        ).fetchone()
        if existing:
            name = existing[0]
        conn.execute(
            "INSERT INTO load_unloaders (site, business_date, truck_key, unloader, supplier, area, door, updated_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(site, business_date, truck_key) DO UPDATE SET "
            "unloader=excluded.unloader, updated_by=excluded.updated_by, updated_at=excluded.updated_at, "
            "supplier=CASE WHEN excluded.supplier != '' THEN excluded.supplier ELSE load_unloaders.supplier END, "
            "area=CASE WHEN excluded.area != '' THEN excluded.area ELSE load_unloaders.area END, "
            "door=CASE WHEN excluded.door != '' THEN excluded.door ELSE load_unloaders.door END",
            (site, business_date, truck_key, name, body.supplier.strip()[:120], body.area.strip()[:40],
             body.door.strip()[:20], username, now_str),
        )
    else:
        conn.execute(
            "DELETE FROM load_unloaders WHERE site=? AND business_date=? AND truck_key=?",
            (site, business_date, truck_key),
        )
    conn.execute("DELETE FROM load_unloaders WHERE updated_at < ?", ((datetime.now(timezone.utc) - timedelta(days=200)).isoformat(),))
    conn.commit()
    conn.close()
    return {"ok": True, "unloader": name, "updated_by": username, "updated_at": now_str}


# Zone grouping for the team comparison. Must match PORTAL_ZONE_GROUPS in index.html and ZONES in
# build_zone_model.py; areas outside these three are compared among themselves as "other".
_PERF_ZONES = [
    ("freezer", ("frz", "freezer")),
    ("chilled", ("chl", "chill", "cooler", "eggs", "egg", "fresh meat", "meat", "produce")),
    ("dry", ("dry", "amb", "ambient", "slip sheet", "slip", "floor loaded", "floor load", "floor",
             "plant", "plants", "plants flowers", "cold plant", "cold plants", "plant load", "plant loads", "floral", "flowers")),
]
_PERF_MIN_SAMPLE = 5                    # finished loads / gaps needed before a measure is rated

# The unloader pace target (user, 2026-10-03): 2 trucks per hour. A person's trucks per hour is their finished, timed loads divided by
# the hours they were on the clock: unload time plus the idle gaps up to the page's break cutoff (a longer gap is a break and is left
# out), summed over the nights shown. Fewer than _TPH_MIN_LOADS loads is too few to judge. Hitting the target is an A.
# UNLOADER_TARGET_TRUCKS_PER_HOUR (Railway variable) changes the target without a code change.
try:
    _UNLOADER_TARGET_TPH = float(os.environ.get("UNLOADER_TARGET_TRUCKS_PER_HOUR", "2"))
except ValueError:
    _UNLOADER_TARGET_TPH = 2.0
if _UNLOADER_TARGET_TPH <= 0:
    _UNLOADER_TARGET_TPH = 2.0
_TPH_MIN_LOADS = 3
_TPH_GRADES = ((1.00, "A", "green"), (0.90, "B", "even"), (0.80, "C", "yellow"), (0.70, "D", "red"), (0.0, "F", "red"))   # share of the target


def _target_grade(tph: Optional[float]) -> Optional[Dict[str, Any]]:
    """How a trucks-per-hour figure sits against the target: percent of target, letter and colour band."""
    if tph is None:
        return None
    ratio = tph / _UNLOADER_TARGET_TPH
    for floor, letter, band in _TPH_GRADES:
        if ratio + 1e-9 >= floor:
            return {"per_hour": _UNLOADER_TARGET_TPH, "pct": int(100 * ratio + 1e-9), "letter": letter, "band": band}   # rounded down, so 100% always means an A
    return None


def _target_info() -> Dict[str, Any]:
    return {"trucks_per_hour": _UNLOADER_TARGET_TPH, "min_loads": _TPH_MIN_LOADS,
            "grades": [{"letter": g[1], "min_pct": round(g[0] * 100)} for g in _TPH_GRADES]}
_PERF_RATIO_CAP = (0.25, 2.0)           # one wild measure cannot swamp the overall score


def _perf_zone(area: str) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(area or "").lower()).strip()
    for key, names in _PERF_ZONES:
        if text in names:
            return key
    if re.search(r"\bplants?\b", text):        # any other plant area name still belongs to the dry zone
        return "dry"
    return "other"


def _perf_band(ratio: float) -> str:
    if ratio >= 1.10:
        return "green"
    if ratio >= 0.90:
        return "even"
    if ratio >= 0.75:
        return "yellow"
    return "red"


_PERF_LABELS = {"green": "Above the team", "even": "On par with the team", "yellow": "Below the team", "red": "Well below the team"}


def _unloader_ratings(people: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Rate each unloader against the team average (1.00 = the team's pace).

    Speed measures are compared like-for-like: a person's pallets are priced at what the team
    takes per pallet in the SAME zones, so someone working Dry is not marked down for Dry being
    slower than Freezer. Ratios above 1 are better than the team on every measure.
    """
    lo, hi = _PERF_RATIO_CAP

    def clamp(x: float) -> float:
        return max(lo, min(hi, x))

    zone_pallets: Dict[str, float] = {}
    zone_hours: Dict[str, float] = {}
    zone_n: Dict[str, int] = {}
    zone_min: Dict[str, float] = {}
    team_gap_total = team_gap_count = team_loads = team_nights = 0
    for p in people.values():
        for z, a in p["zp"].items():
            zone_pallets[z] = zone_pallets.get(z, 0) + a["pallets"]
            zone_hours[z] = zone_hours.get(z, 0) + a["hours"]
        for z, a in p["zt"].items():
            zone_n[z] = zone_n.get(z, 0) + a["n"]
            zone_min[z] = zone_min.get(z, 0) + a["min"]
        team_gap_total += p["gap_total"]
        team_gap_count += p["gap_count"]
        team_loads += p["loads"]
        team_nights += len(p["dates"])

    def measure(value: float, team_value: float, ratio: float, n: int) -> Dict[str, Any]:
        r = clamp(ratio)
        return {"value": round(value, 1), "team": round(team_value, 1), "index": round(r * 100), "band": _perf_band(r), "n": n}

    ratings: Dict[str, Any] = {}
    if len(people) < 2:      # a team of one would just be compared with itself
        for name in people:
            ratings[name] = {"ready": False, "measures": {}, "needs": "Needs at least 2 unloaders with data before anyone can be compared with the team."}
        return {"people": ratings, "team": {"people": len(people), "pallets_per_hour": None, "avg_unload_min": None, "avg_gap_min": None, "loads_per_night": None}}
    team_pph = (sum(zone_pallets.values()) / sum(zone_hours.values())) if sum(zone_hours.values()) > 0 else None
    team_avg_min = (sum(zone_min.values()) / sum(zone_n.values())) if sum(zone_n.values()) > 0 else None
    for name, p in people.items():
        ms: Dict[str, Any] = {}
        pal_loads = sum(a["n"] for a in p["zp"].values())
        if pal_loads >= _PERF_MIN_SAMPLE:
            actual_hours = sum(a["hours"] for a in p["zp"].values())
            expected_hours = sum(a["pallets"] / (zone_pallets[z] / zone_hours[z]) for z, a in p["zp"].items() if zone_hours.get(z, 0) > 0 and zone_pallets.get(z, 0) > 0)
            pallets = sum(a["pallets"] for a in p["zp"].values())
            if actual_hours > 0 and expected_hours > 0:
                ms["pph"] = measure(pallets / actual_hours, pallets / expected_hours, expected_hours / actual_hours, pal_loads)
        if p["timed_loads"] >= _PERF_MIN_SAMPLE:
            actual_avg = sum(a["min"] for a in p["zt"].values()) / p["timed_loads"]
            expected_avg = sum(a["n"] * (zone_min[z] / zone_n[z]) for z, a in p["zt"].items() if zone_n.get(z, 0) > 0) / p["timed_loads"]
            if actual_avg > 0 and expected_avg > 0:
                ms["time"] = measure(actual_avg, expected_avg, expected_avg / actual_avg, p["timed_loads"])
        if p["gap_count"] >= _PERF_MIN_SAMPLE and team_gap_count > 0:
            person_gap = p["gap_total"] / p["gap_count"]
            team_gap = team_gap_total / team_gap_count
            ms["gap"] = measure(person_gap, team_gap, (team_gap / person_gap) if person_gap > 0 else hi, p["gap_count"])
        if p["loads"] >= _PERF_MIN_SAMPLE and team_nights > 0 and len(p["dates"]) > 0:
            per_night = p["loads"] / len(p["dates"])
            team_per_night = team_loads / team_nights
            ms["volume"] = measure(per_night, team_per_night, per_night / team_per_night, p["loads"])
        if len(ms) >= 2:
            index = sum(m["index"] for m in ms.values()) / len(ms)
            band = _perf_band(index / 100)
            ratings[name] = {"ready": True, "index": round(index), "band": band, "label": _PERF_LABELS[band], "measures": ms}
        else:
            ratings[name] = {"ready": False, "measures": ms,
                             "needs": "Needs at least %d finished loads with timing to compare with the team." % _PERF_MIN_SAMPLE}
    return {"people": ratings, "team": {
        "people": len(people), "pallets_per_hour": round(team_pph, 1) if team_pph else None,
        "avg_unload_min": round(team_avg_min, 1) if team_avg_min else None,
        "avg_gap_min": round(team_gap_total / team_gap_count, 1) if team_gap_count else None,
        "loads_per_night": round(team_loads / team_nights, 1) if team_nights else None}}


_UNLOADER_COLS = "unloader, business_date, supplier, area, pallets, unload_min, unload_start, unload_finish"


def _unloader_people(rows: List[Any], accept: Callable[[str], bool], max_gap: int):
    """Per-person sums (loads, pallets, unload minutes, downtime gaps, zone splits) over every
    assigned load whose night passes `accept(iso_date)`. Performance by Name and the end-of-shift
    report both build on this, so they always read the same numbers."""
    people: Dict[str, Dict[str, Any]] = {}
    daily: Dict[str, Dict[str, int]] = {}
    spans: Dict[Any, List[Any]] = {}   # (person, night) -> [(start, finish, unload_min)]
    for name, bdate, supplier, area, pallets, unload_min, u_start, u_finish in rows:
        iso = _unloader_date_iso(bdate)
        if not iso or not accept(iso):
            continue
        if u_start and u_finish:
            try:
                spans.setdefault((name, iso), []).append(
                    (datetime.fromisoformat(u_start), datetime.fromisoformat(u_finish), unload_min or 0)
                )
            except ValueError:
                pass
        p = people.setdefault(name, {
            "name": name, "loads": 0, "pallets": 0, "timed_loads": 0, "timed_pallets": 0,
            "unload_min_total": 0.0, "dates": set(), "areas": {},
            "gap_total": 0.0, "gap_count": 0, "gap_longest": 0.0, "long_gaps": 0, "gap_work_min": 0.0,
            "clock_min": 0.0, "clock_loads": 0,      # time on the clock and the timed loads in it, for trucks per hour
            "zp": {}, "zt": {},     # per-zone sums for the team comparison: pallets/hours and loads/minutes
            "items": [],            # every named load (night, start, finish, pallets, area) for the report's timeline
        })
        p["loads"] += 1
        p["items"].append({"iso": iso, "start": u_start, "finish": u_finish, "pallets": pallets, "area": area, "supplier": supplier})
        p["pallets"] += pallets or 0
        p["dates"].add(iso)
        if area:
            p["areas"][area] = p["areas"].get(area, 0) + 1
        if unload_min:
            p["timed_loads"] += 1
            p["unload_min_total"] += unload_min
            p["timed_pallets"] += pallets or 0
            zone = _perf_zone(area)
            t = p["zt"].setdefault(zone, {"n": 0, "min": 0.0})
            t["n"] += 1
            t["min"] += unload_min
            if pallets and pallets > 0:
                q = p["zp"].setdefault(zone, {"pallets": 0, "hours": 0.0, "n": 0})
                q["pallets"] += pallets
                q["hours"] += unload_min / 60
                q["n"] += 1
        daily.setdefault(iso, {})
        daily[iso][name] = daily[iso].get(name, 0) + 1

    # Downtime between loads: per person per night, the gap from the latest finish so
    # far to the next load's start. Overlapping loads count as a 0-minute gap.
    for (name, _iso), items in spans.items():
        p = people[name]
        items.sort(key=lambda s: s[0])
        p["first_start"] = items[0][0].isoformat()      # only meaningful when a single night is selected
        p["last_finish"] = max(s[1] for s in items).isoformat()
        latest_finish = items[0][1]
        p["gap_work_min"] += items[0][2]
        p["clock_loads"] += len(items)
        p["clock_min"] += max(0.0, (items[0][1] - items[0][0]).total_seconds() / 60)
        for start, finish, mins in items[1:]:
            gap = max(0.0, (start - latest_finish).total_seconds() / 60)
            if gap > max_gap:
                p["long_gaps"] += 1
                p["clock_min"] += max(0.0, (finish - start).total_seconds() / 60)          # a break: only the unload itself is on the clock
            else:
                p["gap_total"] += gap
                p["gap_count"] += 1
                p["gap_longest"] = max(p["gap_longest"], gap)
                p["gap_work_min"] += mins
                p["clock_min"] += max(0.0, (finish - latest_finish).total_seconds() / 60)  # the idle gap plus the unload, overlap counted once
            latest_finish = max(latest_finish, finish)

    return people, daily


def _unloader_row(p: Dict[str, Any], rating: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    timed = p["timed_loads"]
    hours = p["unload_min_total"] / 60
    gaps = p["gap_count"]
    clock_hours = p["clock_min"] / 60
    tph = p["clock_loads"] / clock_hours if p["clock_loads"] >= _TPH_MIN_LOADS and clock_hours > 0 else None
    return {
        "rating": rating,
        "clock_loads": p["clock_loads"],
        "clock_hours": round(clock_hours, 2),
        "trucks_per_hour": round(tph, 2) if tph is not None else None,
        "target": _target_grade(tph),
        "name": p["name"],
        "loads": p["loads"],
        "pallets": p["pallets"],
        "timed_loads": timed,
        "avg_unload_min": round(p["unload_min_total"] / timed, 1) if timed else None,
        "pallets_per_hour": round(p["timed_pallets"] / hours, 1) if hours > 0 and p["timed_pallets"] else None,
        "days_worked": len(p["dates"]),
        "last_date": max(p["dates"]) if p["dates"] else "",
        "top_area": max(p["areas"], key=p["areas"].get) if p["areas"] else "",
        "gap_count": gaps,
        "avg_gap_min": round(p["gap_total"] / gaps, 1) if gaps else None,
        "idle_total_min": round(p["gap_total"], 1),
        "idle_pct": round(100 * p["gap_total"] / (p["gap_total"] + p["gap_work_min"]), 1) if gaps and (p["gap_total"] + p["gap_work_min"]) > 0 else None,
        "longest_gap_min": round(p["gap_longest"], 1) if gaps else None,
        "long_gaps": p["long_gaps"],
    }


@app.get("/api/storage-status")
def storage_status(username: str = Depends(require_auth)):
    return {"ok": True, **_storage_status()}


_perf_sync_at: Dict[str, float] = {}


def _recent_business_dates(site: str) -> List[str]:
    """The business date running now and the one before it (the previous night can still be finishing when the next starts)."""
    today = _dms_business_date(None)
    d = _sr.parse_business_date(today)
    prev = d - timedelta(days=1)
    return [today, "%d/%d/%d" % (prev.month, prev.day, prev.year)]


def _refresh_unloader_stats(site: str) -> None:
    """Fill in pallets and unload times for named loads straight from DMS, so Performance by Name is current even when
    nobody has My Portal open (the portal only refreshes them while someone is looking at it). At most once a minute."""
    now = time.time()
    if now - _perf_sync_at.get(site, 0.0) < 60:
        return
    _perf_sync_at[site] = now
    try:
        dates = _recent_business_dates(site)
        conn = get_db()
        pending = conn.execute(
            "SELECT COUNT(*) FROM load_unloaders WHERE site=? AND business_date IN (?,?) AND unload_finish IS NULL",
            (site, dates[0], dates[1]),
        ).fetchone()[0]
        conn.close()
        if not pending:
            return                                  # every named load on those nights is already finished and recorded
        session = _dms_session_for_site(site)
        for info in dates:
            trucks, _rej, _rows = _fetch_dms_night(session, info)
            _sync_unloader_stats([t for t in trucks if t.get("checkInIso")], info, site)
    except Exception:
        pass                                        # no DMS right now: show what is saved


@app.get("/api/portal/performance")
def get_unloader_performance(days: int = 30, max_gap: int = 60, site: str = "OKS", username: str = Depends(_require_performance_read)):
    site = _site_param(site)
    _check_site_role(username, site)
    _refresh_unloader_stats(site)
    days = max(1, min(int(days), 180))
    # A gap longer than this is treated as a break / waiting on trucks, not idle time.
    max_gap = max(10, min(int(max_gap), 240))
    cutoff = (datetime.now(DMS_BUSINESS_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = get_db()
    rows = conn.execute("SELECT " + _UNLOADER_COLS + " FROM load_unloaders WHERE site=?", (site,)).fetchall()
    conn.close()
    people, daily = _unloader_people(rows, lambda iso: iso >= cutoff, max_gap)
    comparison = _unloader_ratings(people)
    out = [_unloader_row(p, comparison["people"][p["name"]]) for p in people.values()]
    out.sort(key=lambda x: (-x["loads"], x["name"].lower()))
    team_loads_clock = sum(p["clock_loads"] for p in people.values())
    team_hours_clock = sum(p["clock_min"] for p in people.values()) / 60
    team_tph = team_loads_clock / team_hours_clock if team_loads_clock >= _TPH_MIN_LOADS and team_hours_clock > 0 else None
    return {
        "ok": True,
        "days": days,
        "max_gap": max_gap,
        "target": _target_info(),
        "team_trucks_per_hour": round(team_tph, 2) if team_tph is not None else None,
        "team_target": _target_grade(team_tph),
        "team": comparison["team"],
        "people": out,
        "daily": [{"date": d, "counts": c} for d, c in sorted(daily.items())],
        "totals": {"loads": sum(x["loads"] for x in out), "pallets": sum(x["pallets"] for x in out), "people": len(out)},
    }


# ── End-of-shift report ───────────────────────────────────────────────────────

_REPORT_PERF_ROLES = {"oks", "manager", "teamlead", "minnesota", "admin", "azaudit"}     # same people who can open Performance by Name
_REPORT_GOAL_MIN = {"OKS": 540, "MN": 600}                                     # 4 AM and 5 AM, minutes after the 7 PM start
try:
    # TODO(beta): Tully's real finish goal. 600 (5 AM) is only a stand-in copied from MN.
    _REPORT_GOAL_MIN["TULLY"] = int(os.environ.get("TULLY_REPORT_GOAL_MIN", "600"))
except ValueError:
    _REPORT_GOAL_MIN["TULLY"] = 600


def _rejected_rows(loads: List[Dict[str, Any]], stamps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The loads DMS marked Rejected (the portal drops them from the schedule): supplier, area, pallets."""
    stamps_by_key: Dict[str, Dict[str, Any]] = {}
    for stamp in stamps:
        key = _dms_key(stamp)
        if key:
            stamps_by_key[key] = stamp
    out: List[Dict[str, Any]] = []
    seen = set()
    for load in loads:
        key = _dms_key(load)
        if key:
            seen.add(key)
        t = _normalize_portal_truck(load, stamps_by_key.get(key, {}))
        if str(t.get("statusText") or "").strip().lower() == "rejected":
            out.append({"supplier": t.get("supplier"), "area": t.get("area"), "pallets": t.get("pallets"), "ref": t.get("ref")})
    for stamp in stamps:
        key = _dms_key(stamp)
        if key and key in seen:
            continue
        t = _normalize_portal_truck({}, stamp)
        if str(t.get("statusText") or "").strip().lower() == "rejected":
            out.append({"supplier": t.get("supplier"), "area": t.get("area"), "pallets": t.get("pallets"), "ref": t.get("ref")})
    return out


def _fetch_dms_night(session: Dict[str, Any], info: str):
    """Read-only pull of one business date from DMS: (merged non-rejected trucks, rejected count, rejected loads)."""
    payload = {"info": info, "loc": session["loc"], "userinfo": session["userinfo"], "buck": session.get("buck") or {}}
    loads_response, stamps_response = _dms_fetch_pair(session, payload)
    loads = [x for x in _first_list(loads_response) if isinstance(x, dict)]
    stamps = [x for x in _first_list(stamps_response) if isinstance(x, dict)]
    rejected = sum(1 for st in stamps if str(st.get("drstat") or "").strip().lower() == "rejected")
    return _merge_dms_portal_rows(loads, stamps), rejected, _rejected_rows(loads, stamps)


def _night_is_closed(info: str) -> bool:
    """A night is settled once the 9 AM shift end has passed by a few hours (late stamps trickle in)."""
    start = _sr.shift_start(info, DMS_BUSINESS_TZ)
    return start is not None and datetime.now(timezone.utc) >= start + timedelta(hours=14 + 3)


def _store_night_summary(info: str, summary: Dict[str, Any], site: str = "OKS") -> None:
    # Only settled nights with trucks are kept: an empty answer could be a DMS hiccup, not a quiet night.
    if not summary.get("scheduled") or not _night_is_closed(info):
        return
    conn = get_db()
    conn.execute(
        "INSERT INTO shift_summaries (site, business_date, summary, computed_at) VALUES (?,?,?,?) "
        "ON CONFLICT(site, business_date) DO UPDATE SET summary=excluded.summary, computed_at=excluded.computed_at",
        (site, info, json.dumps(summary), datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()


def _previous_night_summary(session: Dict[str, Any], info: str, site: str = "OKS") -> Dict[str, Any]:
    conn = get_db()
    row = conn.execute("SELECT summary FROM shift_summaries WHERE site=? AND business_date=?", (site, info)).fetchone()
    conn.close()
    if row:
        try:
            cached = json.loads(row[0])
            if cached.get("v") == _sr.SUMMARY_VERSION:
                return cached
        except ValueError:
            pass
    trucks, rejected, rejected_rows = _fetch_dms_night(session, info)
    # Keep Performance by Name current for that night while the data is in hand.
    _sync_unloader_stats([t for t in trucks if t.get("checkInIso")], info, site)
    summary = _sr.summarize_night(trucks, info, DMS_BUSINESS_TZ, _perf_zone, rejected, _REPORT_GOAL_MIN[site], rejected_rows)
    _store_night_summary(info, summary, site)
    return summary


def _report_unloaders(info: str, previous_infos: List[str], site: str = "OKS") -> Optional[Dict[str, Any]]:
    """Per-unloader section for one night: that night's numbers, the team that night, each person's
    own recent average and their 30-day rating. None when nobody was recorded (nothing to show)."""
    night_iso = _unloader_date_iso(info)
    if not night_iso:
        return None
    prev_isos = {i for i in (_unloader_date_iso(p) for p in previous_infos) if i}
    d = _sr.parse_business_date(info)
    cutoff30 = (d - timedelta(days=30)).strftime("%Y-%m-%d")
    conn = get_db()
    rows = conn.execute("SELECT " + _UNLOADER_COLS + " FROM load_unloaders WHERE site=?", (site,)).fetchall()
    conn.close()
    tonight, _ = _unloader_people(rows, lambda iso: iso == night_iso, 60)
    if not tonight:
        return None
    earlier, _ = _unloader_people(rows, lambda iso: iso in prev_isos, 60)
    month, _ = _unloader_people(rows, lambda iso: cutoff30 <= iso <= night_iso, 60)
    rating30 = _unloader_ratings(month)["people"]

    hours = sum(p["unload_min_total"] for p in tonight.values()) / 60
    timed_pal = sum(p["timed_pallets"] for p in tonight.values())
    timed = sum(p["timed_loads"] for p in tonight.values())
    gap_n = sum(p["gap_count"] for p in tonight.values())
    team = {
        "people": len(tonight),
        "loads": sum(p["loads"] for p in tonight.values()),
        "pallets": sum(p["pallets"] for p in tonight.values()),
        "pallets_per_hour": round(timed_pal / hours, 1) if hours > 0 and timed_pal else None,
        "avg_unload_min": round(sum(p["unload_min_total"] for p in tonight.values()) / timed, 1) if timed else None,
        "avg_gap_min": round(sum(p["gap_total"] for p in tonight.values()) / gap_n, 1) if gap_n else None,
    }
    t_loads = sum(p["clock_loads"] for p in tonight.values())
    t_hours = sum(p["clock_min"] for p in tonight.values()) / 60
    team["trucks_per_hour"] = round(t_loads / t_hours, 2) if t_loads >= _TPH_MIN_LOADS and t_hours > 0 else None
    team["target"] = _target_grade(team["trucks_per_hour"])
    start_dt = _sr.shift_start(info, DMS_BUSINESS_TZ)

    def after_start(iso_text: Optional[str]) -> Optional[float]:
        dt = _sr.parse_iso(iso_text)
        return round((dt - start_dt).total_seconds() / 60, 1) if dt and start_dt else None

    # Team pace in each zone that night, so each person can be shown against the team on the SAME zone.
    z_min: Dict[str, float] = {}
    z_n: Dict[str, int] = {}
    z_pal: Dict[str, float] = {}
    z_hrs: Dict[str, float] = {}
    for p in tonight.values():
        for z, a in p["zt"].items():
            z_min[z] = z_min.get(z, 0) + a["min"]
            z_n[z] = z_n.get(z, 0) + a["n"]
        for z, a in p["zp"].items():
            z_pal[z] = z_pal.get(z, 0) + a["pallets"]
            z_hrs[z] = z_hrs.get(z, 0) + a["hours"]
    # One aggregate per night (tonight and each earlier night) for the per-person trend lines.
    night_list = sorted(prev_isos | {night_iso})
    per_night = {iso: _unloader_people(rows, lambda x, i=iso: x == i, 60)[0] for iso in night_list}
    team["history"] = []
    for iso in night_list:
        pp = per_night[iso]
        if not pp:
            continue
        hh = sum(q["unload_min_total"] for q in pp.values()) / 60
        tp = sum(q["timed_pallets"] for q in pp.values())
        tl = sum(q["timed_loads"] for q in pp.values())
        team["history"].append({"date": iso, "people": len(pp), "loads": sum(q["loads"] for q in pp.values()),
                                "pallets": sum(q["pallets"] for q in pp.values()),
                                "pallets_per_hour": round(tp / hh, 1) if hh > 0 and tp else None,
                                "avg_unload_min": round(sum(q["unload_min_total"] for q in pp.values()) / tl, 1) if tl else None})
    people = []
    for name, p in tonight.items():
        row = _unloader_row(p, rating30.get(name))
        row["first_start"] = p.get("first_start")
        row["last_finish"] = p.get("last_finish")
        row["areas"] = dict(sorted(p["areas"].items(), key=lambda kv: -kv[1])[:4])
        row["timeline"] = sorted(
            ({"s": after_start(i["start"]), "f": after_start(i["finish"]), "pallets": i["pallets"], "zone": _perf_zone(i["area"]), "area": i["area"] or ""}
             for i in p["items"] if i["iso"] == night_iso and i["start"] and i["finish"]),
            key=lambda x: (x["s"] is None, x["s"]))
        row["zone_table"] = []
        for z, a in p["zt"].items():
            pz = p["zp"].get(z)
            row["zone_table"].append({
                "zone": z, "loads": a["n"], "avg_unload_min": round(a["min"] / a["n"], 1),
                "team_avg_unload_min": round(z_min[z] / z_n[z], 1) if z_n.get(z) else None,
                "pph": round(pz["pallets"] / pz["hours"], 1) if pz and pz["hours"] > 0 else None,
                "team_pph": round(z_pal[z] / z_hrs[z], 1) if z_hrs.get(z, 0) > 0 and z_pal.get(z, 0) > 0 else None,
            })
        row["history"] = []
        for iso in night_list:
            q = per_night[iso].get(name)
            if q:
                qr = _unloader_row(q)
                row["history"].append({"date": iso, "loads": qr["loads"], "pallets": qr["pallets"], "pallets_per_hour": qr["pallets_per_hour"],
                                       "avg_unload_min": qr["avg_unload_min"], "avg_gap_min": qr["avg_gap_min"], "trucks_per_hour": qr["trucks_per_hour"]})
        e = earlier.get(name)
        if e:
            er = _unloader_row(e)
            row["earlier"] = {
                "nights": er["days_worked"], "loads_per_night": round(er["loads"] / er["days_worked"], 1) if er["days_worked"] else None,
                "pallets_per_hour": er["pallets_per_hour"], "avg_unload_min": er["avg_unload_min"], "avg_gap_min": er["avg_gap_min"],
                "trucks_per_hour": er["trucks_per_hour"],
            }
        else:
            row["earlier"] = None
        people.append(row)
    people.sort(key=lambda x: (-x["loads"], x["name"].lower()))
    return {"team": team, "people": people, "target": _target_info()}


@app.get("/api/portal/shift-report")
def get_shift_report(business_date: str = "", days: int = 7, site: str = "OKS", username: str = Depends(_require_vendor_stats)):
    """Everything the end-of-shift report needs for one business date: tonight's summary, the earlier
    nights it is compared with, their average, and (for roles that can see it) the per-unloader section.
    Reads DMS only. Settled earlier nights are cached, so only the first report is slow."""
    site = _site_param(site)
    _check_site_role(username, site)
    days = max(3, min(int(days or 7), 14))
    session = _dms_session_for_site(site)
    info = _dms_business_date(business_date)
    try:
        trucks, rejected, rejected_rows = _fetch_dms_night(session, info)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail="Could not read this shift from DMS: %s" % e)
    _sync_unloader_stats([t for t in trucks if t.get("checkInIso")], info, site)
    tonight = _sr.summarize_night(trucks, info, DMS_BUSINESS_TZ, _perf_zone, rejected, _REPORT_GOAL_MIN[site], rejected_rows)
    _store_night_summary(info, tonight, site)

    # Is the shift really over? Nothing still being unloaded and nobody left who could still arrive.
    now_utc = datetime.now(timezone.utc)
    pending = 0
    for t in trucks:
        if t.get("checkInIso") or t.get("unloadFinishIso") or t.get("receivingFinishIso"):
            continue
        appt = _sr.parse_iso(t.get("appointmentIso"))
        if appt is not None and appt > now_utc:
            pending += 1
    status = {"final": bool(tonight["arrived"]) and tonight["open"] == 0 and pending == 0,
              "open": tonight["open"], "pending": pending}

    d = _sr.parse_business_date(info)
    previous_infos = []
    for k in range(1, days + 1):
        x = d - timedelta(days=k)
        previous_infos.append("%d/%d/%d" % (x.month, x.day, x.year))
    previous: List[Dict[str, Any]] = []
    missing: List[str] = []
    for pinfo in previous_infos:
        try:
            previous.append(_previous_night_summary(session, pinfo, site))
        except Exception:
            missing.append(pinfo)
    previous.sort(key=lambda s: _sr.parse_business_date(s["business_date"]))

    unloaders = None
    unloaders_hidden = _ROLES.get(username, "guest") not in _REPORT_PERF_ROLES
    if not unloaders_hidden:
        unloaders = _report_unloaders(info, previous_infos, site)
    return {
        "ok": True,
        "site": site,
        "business_date": info,
        "generated_at": now_utc.isoformat(),
        "status": status,
        "tonight": tonight,
        "previous": previous,
        "missing": missing,
        "baseline": _sr.build_baseline(previous),
        "unloaders": unloaders,
        "unloaders_hidden": unloaders_hidden,
    }


class ChatMessageIn(BaseModel):
    message: str


@app.get("/api/portal/chat")
def get_portal_chat(site: str = "OKS", after_id: int = 0, username: str = Depends(_require_vendor_stats)):
    site = _site_param(site)
    _check_site_role(username, site)
    conn = get_db()
    if after_id > 0:
        rows = conn.execute(
            "SELECT id, username, message, created_at FROM portal_chat WHERE site=? AND id > ? ORDER BY id ASC LIMIT 200",
            (site, after_id),
        ).fetchall()
    else:
        rows = list(reversed(conn.execute(
            "SELECT id, username, message, created_at FROM portal_chat WHERE site=? ORDER BY id DESC LIMIT 50",
            (site,),
        ).fetchall()))
    conn.close()
    messages = [{"id": r[0], "username": r[1], "message": r[2], "created_at": r[3]} for r in rows]
    return {"ok": True, "messages": messages}


@app.post("/api/portal/chat", status_code=201)
def post_portal_chat(body: ChatMessageIn, site: str = "OKS", username: str = Depends(_require_vendor_stats)):
    site = _site_param(site)
    _check_site_role(username, site)
    text = body.message.strip()[:1000]
    if not text:
        raise HTTPException(status_code=400, detail="Message is empty.")
    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO portal_chat (site, username, message, created_at) VALUES (?,?,?,?)",
        (site, username, text, now_str),
    )
    msg_id = cur.lastrowid
    # Keep the table bounded -- shift chat doesn't need to be a permanent archive.
    conn.execute(
        "DELETE FROM portal_chat WHERE site=? AND id NOT IN "
        "(SELECT id FROM portal_chat WHERE site=? ORDER BY id DESC LIMIT 500)",
        (site, site),
    )
    conn.commit()
    conn.close()
    return {"ok": True, "message": {"id": msg_id, "username": username, "message": text, "created_at": now_str}}


# Reading an announcement is available to anyone who can open that site's My
# Portal; posting/clearing one is limited to the roles actually running the
# shift (not clerk -- announcements are meant to read as more authoritative
# than chat).
_require_announce_read = _require_vendor_stats
_require_announce_write = _require_roles("oks", "manager", "teamlead", "minnesota")


class AnnouncementIn(BaseModel):
    message: str


def _current_announcement(conn, site: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT id, message, created_by, created_at FROM portal_announcements "
        "WHERE site=? AND cleared_at IS NULL ORDER BY id DESC LIMIT 1",
        (site,),
    ).fetchone()
    if not row:
        return None
    return {"id": row[0], "message": row[1], "created_by": row[2], "created_at": row[3]}


@app.get("/api/portal/announcement")
def get_portal_announcement(site: str = "OKS", username: str = Depends(_require_announce_read)):
    site = _site_param(site)
    _check_site_role(username, site)
    conn = get_db()
    announcement = _current_announcement(conn, site)
    conn.close()
    return {"ok": True, "announcement": announcement}


@app.post("/api/portal/announcement", status_code=201)
def post_portal_announcement(body: AnnouncementIn, site: str = "OKS", username: str = Depends(_require_announce_write)):
    site = _site_param(site)
    _check_site_role(username, site)
    text = body.message.strip()[:280]
    if not text:
        raise HTTPException(status_code=400, detail="Message is empty.")
    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    # Only one announcement is pinned at a time per site -- a new one replaces it.
    conn.execute("UPDATE portal_announcements SET cleared_at=? WHERE site=? AND cleared_at IS NULL", (now_str, site))
    cur = conn.execute(
        "INSERT INTO portal_announcements (site, message, created_by, created_at) VALUES (?,?,?,?)",
        (site, text, username, now_str),
    )
    conn.commit()
    announcement = {"id": cur.lastrowid, "message": text, "created_by": username, "created_at": now_str}
    conn.close()
    return {"ok": True, "announcement": announcement}


@app.delete("/api/portal/announcement")
def clear_portal_announcement(site: str = "OKS", username: str = Depends(_require_announce_write)):
    site = _site_param(site)
    _check_site_role(username, site)
    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    conn.execute("UPDATE portal_announcements SET cleared_at=? WHERE site=? AND cleared_at IS NULL", (now_str, site))
    conn.commit()
    conn.close()
    return {"ok": True}


class ContainerLogAddIn(BaseModel):
    container: str
    location: str
    comments: Optional[str] = ""


class ContainerLogIdIn(BaseModel):
    id: int


class ContainerLogCommentIn(BaseModel):
    id: int
    comments: str


def _container_log_admin(username: str = Depends(require_auth)) -> str:
    if _ROLES.get(username, "guest") != "admin":
        raise HTTPException(status_code=403, detail="Not allowed for this login.")
    return username


def _container_log_now() -> str:
    return datetime.now(DMS_BUSINESS_TZ).replace(tzinfo=None, microsecond=0).isoformat()


@app.get("/api/container-log/list")
def container_log_list(username: str = Depends(_container_log_admin)):
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM container_log WHERE picked_up_at IS NULL ORDER BY id"
    ).fetchall()]
    conn.close()
    return {
        "ok": True,
        "to_be_unloaded": [r for r in rows if r["status"] == "FULL"],
        "empty_pickup": [r for r in rows if r["status"] == "EMPTY"],
    }


@app.post("/api/container-log/add", status_code=201)
def container_log_add(body: ContainerLogAddIn, username: str = Depends(_container_log_admin)):
    container = body.container.strip().upper()
    location = body.location.strip().upper()
    if not container:
        raise HTTPException(status_code=400, detail="Container / trailer # is required.")
    if not location:
        raise HTTPException(status_code=400, detail="Location (CURB or door #) is required.")
    now = _container_log_now()
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO container_log (trailer, location, status, comments, dropped_at, created_by) "
        "VALUES (?, ?, 'FULL', ?, ?, ?)",
        (container, location, (body.comments or "").strip(), now, username),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return {"ok": True, "id": new_id, "container": container, "location": location, "dropped_at": now}


@app.post("/api/container-log/verify-unloaded")
def container_log_verify_unloaded(body: ContainerLogIdIn, username: str = Depends(_container_log_admin)):
    now = _container_log_now()
    conn = get_db()
    conn.execute("UPDATE container_log SET verified_at = ? WHERE id = ? AND status = 'FULL'", (now, body.id))
    conn.commit()
    conn.close()
    return {"ok": True, "verified_at": now}


@app.post("/api/container-log/mark-empty")
def container_log_mark_empty(body: ContainerLogIdIn, username: str = Depends(_container_log_admin)):
    conn = get_db()
    row = conn.execute("SELECT status FROM container_log WHERE id = ?", (body.id,)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Container log entry not found.")
    if row["status"] == "EMPTY":
        conn.close()
        raise HTTPException(status_code=409, detail="Already marked empty.")
    now = _container_log_now()
    conn.execute("UPDATE container_log SET status = 'EMPTY', unloaded_at = ? WHERE id = ?", (now, body.id))
    conn.commit()
    conn.close()
    return {"ok": True, "unloaded_at": now}


@app.post("/api/container-log/verify-empty")
def container_log_verify_empty(body: ContainerLogIdIn, username: str = Depends(_container_log_admin)):
    now = _container_log_now()
    conn = get_db()
    conn.execute("UPDATE container_log SET empty_verified_at = ? WHERE id = ? AND status = 'EMPTY'", (now, body.id))
    conn.commit()
    conn.close()
    return {"ok": True, "empty_verified_at": now}


@app.post("/api/container-log/picked-up")
def container_log_picked_up(body: ContainerLogIdIn, username: str = Depends(_container_log_admin)):
    conn = get_db()
    row = conn.execute("SELECT id FROM container_log WHERE id = ?", (body.id,)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Container log entry not found.")
    now = _container_log_now()
    conn.execute("UPDATE container_log SET picked_up_at = ? WHERE id = ?", (now, body.id))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/container-log/comment")
def container_log_comment(body: ContainerLogCommentIn, username: str = Depends(_container_log_admin)):
    conn = get_db()
    conn.execute("UPDATE container_log SET comments = ? WHERE id = ?", (body.comments.strip(), body.id))
    conn.commit()
    conn.close()
    return {"ok": True}


def _container_log_xlsx_bytes(rows: List[Dict[str, Any]]) -> bytes:
    """Snapshot the current container log into a two-sheet workbook mirroring the
    original 'To Be Unloaded' / 'Empty for Pick Up' layout, styled like the app's
    other PowerView-style exports (branded header band, zebra striping, borders)."""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
    HEADER_FONT = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    BASE_FONT = Font(name="Calibri", size=10)
    ZEBRA_FILL = PatternFill("solid", fgColor="EEF2F7")
    _edge = Side(style="thin", color="D9DEE4")
    BORDER = Border(left=_edge, right=_edge, top=_edge, bottom=_edge)

    def fmt_ts(ts: Optional[str]) -> str:
        if not ts:
            return ""
        try:
            return datetime.fromisoformat(ts).strftime("%m/%d/%y %H:%M")
        except Exception:
            return ts

    def elapsed_hm(start_iso: Optional[str], end_iso: Optional[str]) -> str:
        if not start_iso:
            return ""
        try:
            start = datetime.fromisoformat(start_iso)
            end = datetime.fromisoformat(end_iso) if end_iso else datetime.now(DMS_BUSINESS_TZ).replace(tzinfo=None)
            total_min = max(0, int((end - start).total_seconds() // 60))
            return f"{total_min // 60}:{total_min % 60:02d}"
        except Exception:
            return ""

    def elapsed_days(start_iso: Optional[str], end_iso: Optional[str]):
        if not start_iso:
            return ""
        try:
            start = datetime.fromisoformat(start_iso)
            end = datetime.fromisoformat(end_iso) if end_iso else datetime.now(DMS_BUSINESS_TZ).replace(tzinfo=None)
            return max(0, (end - start).days)
        except Exception:
            return ""

    def style_sheet(ws, headers: List[str], data_rows: List[List[Any]], widths: List[int]):
        ws.sheet_view.showGridLines = False
        ws.append(headers)
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=c)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = BORDER
        for ri, r in enumerate(data_rows, start=2):
            ws.append(r)
            zebra = ZEBRA_FILL if ri % 2 == 0 else None
            for c in range(1, len(headers) + 1):
                cell = ws.cell(row=ri, column=c)
                cell.font = BASE_FONT
                cell.border = BORDER
                cell.alignment = Alignment(horizontal="center")
                if zebra:
                    cell.fill = zebra
        for c, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(c)].width = width

    to_be_unloaded = [r for r in rows if r["status"] == "FULL"]
    empty_pickup = [r for r in rows if r["status"] == "EMPTY"]

    wb = Workbook()
    ws1 = wb.active
    ws1.title = "To Be Unloaded"
    style_sheet(
        ws1,
        ["Trailer", "Full-Empty", "Location", "Date/Time Dropped", "Date/Time Verified", "Total Time To Unload", "Comments"],
        [[r["trailer"], r["status"], r["location"], fmt_ts(r["dropped_at"]), fmt_ts(r["verified_at"]),
          elapsed_hm(r["dropped_at"], r["verified_at"]), r["comments"]] for r in to_be_unloaded],
        [16, 12, 14, 18, 18, 18, 40],
    )
    ws2 = wb.create_sheet("Empty for Pick Up")
    style_sheet(
        ws2,
        ["Trailer", "Lot", "Date Unloaded", "Date Verified", "Days Before Pick up", "Comments"],
        [[r["trailer"], r["location"], fmt_ts(r["unloaded_at"]), fmt_ts(r["empty_verified_at"]),
          elapsed_days(r["unloaded_at"], r["empty_verified_at"]), r["comments"]] for r in empty_pickup],
        [16, 12, 18, 18, 18, 40],
    )

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.get("/api/container-log/export")
def container_log_export(username: str = Depends(_container_log_admin)):
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM container_log WHERE picked_up_at IS NULL ORDER BY id"
    ).fetchall()]
    conn.close()
    body = _container_log_xlsx_bytes(rows)
    stamp = datetime.now(DMS_BUSINESS_TZ).strftime("%Y-%m-%d")
    fname = f"ContainerLog_{stamp}.xlsx"
    ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=body, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ── Proactive dock alerts (Slack-style webhook) ──────────────────────────────
# Runs on the server so supervisors get pinged even when nobody has My Portal
# open. Off unless ALERT_WEBHOOK_URL (OKS) and/or ALERT_WEBHOOK_URL_MN is set.
# The rules mirror portalCalcStatus / portalDetentionExempt / portalBuildAlerts
# in index.html -- a second copy of the same logic, so keep the two in sync.

_ALERT_SITES = {
    "OKS": {"env": "ALERT_WEBHOOK_URL", "session": lambda: _ensure_dms_session()},
    "MN": {"env": "ALERT_WEBHOOK_URL_MN", "session": lambda: _ensure_dms_mn_session()},
}
_alert_sent: Dict[str, float] = {}
_alert_loaded_for = ""                      # the business date whose sent-alert keys have been loaded from the database


def _alert_load_sent(business_date: str) -> None:
    """Start a business date with the alerts already sent for it (kept in the database, so a deploy in the middle of a shift does
    not send every active alert again) and forget the earlier dates."""
    global _alert_loaded_for
    for key in [k for k in _alert_sent if k.split("|")[1] != business_date]:
        _alert_sent.pop(key, None)
    try:
        conn = get_db()
        for key, sent_at in conn.execute("SELECT dedupe_key, sent_at FROM alert_sent WHERE business_date=?", (business_date,)).fetchall():
            _alert_sent.setdefault(key, sent_at)
        conn.execute("DELETE FROM alert_sent WHERE business_date != ?", (business_date,))
        conn.commit()
        conn.close()
    except Exception as exc:
        print(f"[alerts] could not load the alerts already sent: {exc}")
    _alert_loaded_for = business_date


def _alert_save_sent(keys: List[str], business_date: str, sent_at: float) -> None:
    try:
        conn = get_db()
        conn.executemany("INSERT OR REPLACE INTO alert_sent (dedupe_key, business_date, sent_at) VALUES (?,?,?)",
                         [(k, business_date, sent_at) for k in keys])
        conn.commit()
        conn.close()
    except Exception as exc:
        print(f"[alerts] could not save the alerts just sent: {exc}")


def _alert_free_minutes() -> int:
    try:
        return max(30, int(os.environ.get("ALERT_FREE_TIME_MINUTES", "120")))
    except ValueError:
        return 120


def _alert_iso_ms(value: Any) -> Optional[float]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000


def _alert_exempt(truck: Dict[str, Any], appt_ms: Optional[float]) -> bool:
    if re.search(r"\blate\b", str(truck.get("statusText") or ""), re.I):
        return True
    if re.search(r"spill", str(truck.get("comments") or ""), re.I):
        return True
    if appt_ms:
        local = datetime.fromtimestamp(appt_ms / 1000, DMS_BUSINESS_TZ)
        if local.hour == 6 and local.minute == 0:
            return True
    return False


def _alert_shift_closed(business_date: str, now_ms: float) -> bool:
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", business_date)
    if not m:
        return False
    cutoff = datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)), 9, 0, tzinfo=DMS_BUSINESS_TZ)
    return now_ms >= cutoff.timestamp() * 1000


def _compute_dock_alerts(trucks: List[Dict[str, Any]], business_date: str, free_minutes: int, now_ms: float) -> List[Dict[str, str]]:
    MIN = 60000
    closed = _alert_shift_closed(business_date, now_ms)
    out: List[Dict[str, str]] = []
    # "Unload start overdue" warnings start at 10 PM: trucks get to the lot well before the dock starts working, so a truck is
    # never called overdue before 10 PM, and one that has been waiting since earlier is counted from 10 PM.
    shift_start = _sr.shift_start(business_date, DMS_BUSINESS_TZ)
    warn_from_ms = (shift_start.timestamp() * 1000 + 3 * 60 * MIN) if shift_start else 0.0
    for t in trucks:
        check_in = _alert_iso_ms(t.get("checkInIso"))
        if not check_in:
            continue
        appt = _alert_iso_ms(t.get("appointmentIso"))
        if _alert_exempt(t, appt):
            continue
        door_ms = _alert_iso_ms(t.get("driverAtDoorIso"))
        clerk_ms = _alert_iso_ms(t.get("clerkCheckInIso"))
        un_start = _alert_iso_ms(t.get("unloadStartIso"))
        un_fin = _alert_iso_ms(t.get("unloadFinishIso"))
        rec_start = _alert_iso_ms(t.get("receivingStartIso"))
        rec_fin = _alert_iso_ms(t.get("receivingFinishIso"))
        done = bool(un_fin or rec_fin)

        needs_start = bool(appt and door_ms and not un_start and now_ms >= appt + 30 * MIN)
        status = "active"
        if done:
            status = "complete"
        elif needs_start:
            status = "startsoon"
        else:
            base = appt or check_in
            mins_rem = round((base + free_minutes * MIN - now_ms) / MIN)
            status = "detention" if mins_rem < 0 else "urgent" if mins_rem < 30 else "active"

        if closed and status != "detention":
            continue
        if closed and status == "detention" and not un_start:
            continue

        who = str(t.get("supplier") or t.get("ref") or "Truck")
        door = "Door " + str(t.get("door") or "?")
        tid = str(t.get("id") or t.get("ref") or "")

        if un_fin and not rec_start and not rec_fin and now_ms >= un_fin + 45 * MIN:
            out.append({"kind": "recdelay", "tid": tid, "text": f"[Follow-Up] Receiving not started - {who} | {door} | Unload finished {int((now_ms - un_fin) // MIN)} min ago."})
        if done:
            continue
        if status == "detention":
            out.append({"kind": "detention", "tid": tid, "text": f"[Critical] Detention threshold reached - {who} | {door} | Past the {free_minutes}-minute free-time window."})
        # Same clock as the page: counted from 5 minutes before the clerk's check-in stamp, never before 10 PM. A truck the clerk
        # has not checked in yet has no clock, so there is no alert until they do.
        if door_ms and clerk_ms and not un_start:
            overdue_from = max(clerk_ms - 5 * MIN, warn_from_ms)
            waited = (now_ms - overdue_from) / MIN
            if 30 <= waited <= 720:
                out.append({"kind": "needstart", "tid": tid, "text": f"[Action] Unload start overdue - {who} | {door} | Driver on dock {int(waited)} min since the clerk check-in and the unload has not started."})
        if un_start and now_ms >= un_start + 45 * MIN:
            out.append({"kind": "unloaderdelay", "tid": tid, "text": f"[Action] Unloader delay - {who} | {door} | Unloading {int((now_ms - un_start) // MIN)} min with no unload-finish stamp."})
        if status == "urgent":
            out.append({"kind": "urgent", "tid": tid, "text": f"[Warning] Detention risk - {who} | {door} | Under 30 minutes before detention."})
    return out


def _post_alert_webhook(url: str, text: str) -> None:
    """Send an alert. The format follows the address: ntfy.sh (a free phone push app) gets plain text, Microsoft Teams (Workflows
    or the older connector) gets a message card, anything else gets the Slack / Discord JSON."""
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if host == "ntfy.sh" or host.endswith(".ntfy.sh"):
        # ntfy shows the first line as the notification and the rest when opened; the header must be plain ASCII.
        resp = req_lib.post(url, data=text.encode("utf-8"), headers={"Title": "Dock alerts", "Priority": "high"}, timeout=10)
    elif host.endswith("webhook.office.com") or host.endswith("logic.azure.com") or "powerautomate" in host or host.endswith("powerplatform.com"):
        card = {
            "type": "message",
            "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard", "version": "1.4",
                    "body": [{"type": "TextBlock", "text": text.replace("\n", "\n\n"), "wrap": True}],
                },
            }],
        }
        resp = req_lib.post(url, json=card, timeout=10)
    else:
        # "text" is Slack's key, "content" is Discord's; each ignores the other.
        resp = req_lib.post(url, json={"text": text, "content": text}, timeout=10)
    resp.raise_for_status()


# ── Text-message alerts (Twilio) ─────────────────────────────────────────────
# People turn these on from the "Text alerts" button on their dashboard: they enter their own phone number and pick which kinds of
# alert they want. Off until TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and either TWILIO_FROM (a Twilio number, +1...) or
# TWILIO_MESSAGING_SERVICE_SID are set on Railway. Carriers require the sender to be registered for business texting.

_SMS_KINDS = {
    "detention": "Detention threshold reached",
    "urgent": "Detention risk (under 30 minutes left)",
    "needstart": "Unload start overdue",
    "unloaderdelay": "Unloader delay",
    "recdelay": "Receiving not started",
}
_SMS_DEFAULT_KINDS = ["detention", "urgent", "needstart"]
_SMS_MAX_PER_SITE = 40
_SMS_MAX_PER_LOGIN = 5


def _sms_configured() -> bool:
    return bool(os.environ.get("TWILIO_ACCOUNT_SID", "").strip() and os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
                and (os.environ.get("TWILIO_FROM", "").strip() or os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "").strip()))


def _sms_normalize_phone(raw: str) -> str:
    """US numbers only: 10 digits (or 11 starting with 1), returned as +1XXXXXXXXXX. Empty string if it does not look right."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01" or digits[3] in "01":
        return ""
    return "+1" + digits


def _sms_mask(phone: str) -> str:
    return "(***) ***-" + phone[-4:] if len(phone) >= 4 else "***"


def _sms_send(to: str, body: str) -> Optional[int]:
    """Send one text. Returns None when it went out, or the Twilio error code (21610 = the person replied STOP)."""
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    data = {"To": to, "Body": body[:600]}
    if os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "").strip():
        data["MessagingServiceSid"] = os.environ["TWILIO_MESSAGING_SERVICE_SID"].strip()
    else:
        data["From"] = os.environ.get("TWILIO_FROM", "").strip()
    resp = req_lib.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data=data, auth=(sid, token), timeout=15)
    if resp.status_code < 300:
        return None
    try:
        code = int(resp.json().get("code") or resp.status_code)
    except Exception:
        code = resp.status_code
    if code != 21610:
        print(f"[sms] Twilio refused a text (code {code}): {resp.text[:200]}")
    return code


def _sms_subscribers(site: str) -> List[Dict[str, Any]]:
    try:
        conn = get_db()
        rows = conn.execute("SELECT id, phone, kinds FROM sms_subscriptions WHERE site=? AND active=1", (site,)).fetchall()
        conn.close()
    except Exception as exc:
        print(f"[sms] could not read subscribers: {exc}")
        return []
    out = []
    for sub_id, phone, kinds in rows:
        try:
            kind_list = [k for k in json.loads(kinds) if k in _SMS_KINDS]
        except Exception:
            kind_list = []
        if kind_list:
            out.append({"id": sub_id, "phone": phone, "kinds": set(kind_list)})
    return out


def _sms_send_alerts(sub: Dict[str, Any], site: str, texts: List[str]) -> None:
    """One text per cycle per person: the first few alerts, then how many more there are."""
    lines = [re.sub(r"^\[[^\]]+\]\s*", "", t) for t in texts[:4]]
    body = f"{site} dock alert:\n" + "\n".join(lines)
    if len(texts) > 4:
        body += f"\n+{len(texts) - 4} more on the dashboard"
    try:
        code = _sms_send(sub["phone"], body)
        if code == 21610:                       # they replied STOP: stop texting them
            conn = get_db()
            conn.execute("UPDATE sms_subscriptions SET active=0 WHERE id=?", (sub["id"],))
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[sms] send failed: {exc}")


class SmsSubscribeIn(BaseModel):
    site: str = "OKS"
    phone: str
    kinds: List[str] = []


def _sms_check_login(username: str, site: str) -> None:
    if site == "TULLY":
        raise HTTPException(status_code=404, detail="Not found")      # no text alerts for the Tully beta
    role = _ROLES.get(username, "guest")
    if role in ("azaudit", "client", "guest"):
        raise HTTPException(status_code=403, detail="Text alerts are not available for this login.")
    _check_site_role(username, site)


@app.get("/api/alerts/sms")
def sms_status(site: str = "OKS", username: str = Depends(require_auth)):
    site = _site_param(site)
    _sms_check_login(username, site)
    conn = get_db()
    rows = conn.execute("SELECT id, phone, kinds, active FROM sms_subscriptions WHERE site=? AND username=? ORDER BY id", (site, username)).fetchall()
    conn.close()
    mine = []
    for sub_id, phone, kinds, active in rows:
        try:
            kind_list = [k for k in json.loads(kinds) if k in _SMS_KINDS]
        except Exception:
            kind_list = []
        mine.append({"id": sub_id, "phone": _sms_mask(phone), "kinds": kind_list, "active": bool(active)})
    return {"ok": True, "enabled": _sms_configured(), "kinds": [{"key": k, "label": v} for k, v in _SMS_KINDS.items()],
            "default_kinds": _SMS_DEFAULT_KINDS, "mine": mine}


@app.post("/api/alerts/sms")
def sms_subscribe(body: SmsSubscribeIn, username: str = Depends(require_auth)):
    site = _site_param(body.site)
    _sms_check_login(username, site)
    if not _sms_configured():
        raise HTTPException(status_code=503, detail="Text alerts are not set up on the server yet.")
    phone = _sms_normalize_phone(body.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="Enter a 10-digit US mobile number.")
    kinds = [k for k in dict.fromkeys(body.kinds) if k in _SMS_KINDS]
    if not kinds:
        raise HTTPException(status_code=400, detail="Pick at least one kind of alert.")
    conn = get_db()
    try:
        existing = conn.execute("SELECT username FROM sms_subscriptions WHERE site=? AND phone=?", (site, phone)).fetchone()
        if existing and existing[0] != username:
            raise HTTPException(status_code=409, detail="That number is already signed up from another login.")
        if not existing:
            if conn.execute("SELECT COUNT(*) FROM sms_subscriptions WHERE site=? AND active=1", (site,)).fetchone()[0] >= _SMS_MAX_PER_SITE:
                raise HTTPException(status_code=400, detail="This dashboard has reached its limit of text-alert numbers.")
            if conn.execute("SELECT COUNT(*) FROM sms_subscriptions WHERE site=? AND username=?", (site, username)).fetchone()[0] >= _SMS_MAX_PER_LOGIN:
                raise HTTPException(status_code=400, detail="Remove a number before adding another from this login.")
        conn.execute(
            "INSERT INTO sms_subscriptions (site, username, phone, kinds, active, created_at) VALUES (?,?,?,?,1,?) "
            "ON CONFLICT(site, phone) DO UPDATE SET kinds=excluded.kinds, active=1",
            (site, username, phone, json.dumps(kinds), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    # A confirmation text doubles as a check that the number is right. If it cannot be sent, say so rather than pretend.
    try:
        code = _sms_send(phone, f"{site} dock alerts: you're signed up for text alerts. Reply STOP any time to stop. Msg & data rates may apply.")
    except Exception as exc:
        code = -1
        print(f"[sms] confirmation failed: {exc}")
    if code is not None:
        conn = get_db()
        conn.execute("DELETE FROM sms_subscriptions WHERE site=? AND phone=?", (site, phone))
        conn.commit()
        conn.close()
        raise HTTPException(status_code=502, detail="Could not send a text to that number, so it was not signed up. Check the number and try again.")
    return {"ok": True, "phone": _sms_mask(phone), "kinds": kinds}


@app.delete("/api/alerts/sms/{sub_id}")
def sms_unsubscribe(sub_id: int, username: str = Depends(require_auth)):
    conn = get_db()
    cur = conn.execute("DELETE FROM sms_subscriptions WHERE id=? AND username=?", (sub_id, username))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Not found.")
    return {"ok": True}


def _run_alert_cycle() -> None:
    free_minutes = _alert_free_minutes()
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    business_date = _dms_business_date(None)
    if _alert_loaded_for != business_date:
        _alert_load_sent(business_date)
    sms_on = _sms_configured()
    for site, cfg in _ALERT_SITES.items():
        url = os.environ.get(cfg["env"], "").strip()
        subscribers = _sms_subscribers(site) if sms_on else []
        if not url and not subscribers:
            continue
        try:
            # the same shared copy the portals use (at most a few seconds old), so the alert worker adds no DMS calls of its own
            trucks = _portal_payload_for(site)["scheduled_trucks"]
            fresh = []
            for a in _compute_dock_alerts(trucks, business_date, free_minutes, now_ms):
                dedupe = f"{site}|{business_date}|{a['kind']}|{a['tid']}"
                if dedupe not in _alert_sent:
                    fresh.append((dedupe, a["text"], a["kind"]))
            if fresh:
                if url:
                    _post_alert_webhook(url, f"{site} dock alerts ({len(fresh)} new)\n" + "\n".join("- " + text for _, text, _k in fresh))
                for sub in subscribers:
                    mine = [text for _, text, kind in fresh if kind in sub["kinds"]]
                    if mine:
                        _sms_send_alerts(sub, site, mine)
                for dedupe, _, _k in fresh:
                    _alert_sent[dedupe] = now_ms
                _alert_save_sent([d for d, _, _k in fresh], business_date, now_ms)
        except Exception as exc:
            print(f"[alerts] {site} cycle failed: {exc}")


def _alerts_worker() -> None:
    import time
    try:
        poll = max(60, int(os.environ.get("ALERT_POLL_SECONDS", "120")))
    except ValueError:
        poll = 120
    while True:
        _run_alert_cycle()
        time.sleep(poll)


@app.on_event("startup")
def _start_alert_worker() -> None:
    if _sms_configured() or any(os.environ.get(cfg["env"], "").strip() for cfg in _ALERT_SITES.values()):
        import threading
        threading.Thread(target=_alerts_worker, daemon=True, name="dock-alerts").start()


@app.post("/api/alerts/test")
def alerts_test(username: str = Depends(_container_log_admin)):
    sent = []
    for site, cfg in _ALERT_SITES.items():
        url = os.environ.get(cfg["env"], "").strip()
        if url:
            _post_alert_webhook(url, f"{site} dock alerts: test message from Billing Audit. Webhook is working.")
            sent.append(site)
    if not sent:
        raise HTTPException(status_code=400, detail="No alert webhook is configured (set ALERT_WEBHOOK_URL and/or ALERT_WEBHOOK_URL_MN).")
    return {"ok": True, "sent": sent}


@app.get("/")
def serve_app():
    # Never cache the app shell — the whole UI is inline in index.html, so a stale
    # cached copy serves stale JS and can blank the page after a deploy. Force the
    # browser to revalidate every load so users always get the latest code.
    return FileResponse(
        str(BASE_DIR / "index.html"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/az-time-audit.html")
def serve_az_time_audit(_user: str = Depends(_require_roles("azaudit"))):
    # Arizona Time Audit (Fareclock vs Turntime). Fully client-side: the two Excel
    # files are read in the browser and never uploaded. Mirrors ROLE_TABS azTimeAudit.
    return FileResponse(
        str(BASE_DIR / "az-time-audit.html"),
        media_type="text/html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# -- StormDesk (weather models) -- private to the "james" login ---------------------------------------------------------
# Static app lives in ./stormdesk. Every route checks the session cookie and only the james account gets through; anyone
# else is sent back to the portal (page) or gets a 404 (files). /weather/proxy fetches the few weather sources that do not
# allow browser requests from other sites, from an allowlist only, with a short in-memory cache.
STORMDESK_DIR = BASE_DIR / "stormdesk"
_STORMDESK_USER = "james"
_SD_NOCACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
_SD_PROXY_HOSTS = {"charts.ecmwf.int": 600, "geo.weather.gc.ca": 900, "www.nhc.noaa.gov": 300, "api.gdeltproject.org": 600,
                   "mag.ncep.noaa.gov": 1800, "www.cpc.ncep.noaa.gov": 3600, "www.spc.noaa.gov": 600}


def _sd_ttl(url: str, host: str) -> int:
    # MAG's .php listing pages (which runs/hours exist) change as new runs arrive: keep them only briefly.
    if host == "mag.ncep.noaa.gov" and ".php" in url:
        return 120
    if host == "geo.weather.gc.ca" and "GetCapabilities" in url:
        return 300
    return _SD_PROXY_HOSTS[host]
# NOAA's map server (MAG) can take 20-45 s per image, so maps are kept in memory (least-recently-used, ~150 MB budget):
# a map that has been viewed once loads instantly for the rest of its cache window.
from collections import OrderedDict as _SDOrderedDict
_sd_proxy_cache: "_SDOrderedDict[str, Any]" = _SDOrderedDict()
_sd_proxy_bytes = 0
_SD_PROXY_BUDGET = 150 * 1024 * 1024
_sd_proxy_lock = threading.Lock()


def _stormdesk_user(session: Optional[str]) -> bool:
    return _session_user(session) == _STORMDESK_USER


@app.get("/weather")
def stormdesk_redirect(session: Optional[str] = Cookie(default=None)):
    return RedirectResponse("/weather/" if _stormdesk_user(session) else "/", status_code=303)


@app.get("/weather/")
def stormdesk_page(session: Optional[str] = Cookie(default=None)):
    if not _stormdesk_user(session):
        return RedirectResponse("/", status_code=303)
    return FileResponse(str(STORMDESK_DIR / "index.html"), media_type="text/html", headers=_SD_NOCACHE)


@app.get("/weather/proxy")
def stormdesk_proxy(url: str, session: Optional[str] = Cookie(default=None)):
    if not _stormdesk_user(session):
        raise HTTPException(status_code=404, detail="Not found")
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if not url.startswith("https://") or host not in _SD_PROXY_HOSTS:
        raise HTTPException(status_code=403, detail="Host not allowed")
    global _sd_proxy_bytes
    with _sd_proxy_lock:
        hit = _sd_proxy_cache.get(url)
        if hit and time.time() - hit[0] < _sd_ttl(url, host):
            _sd_proxy_cache.move_to_end(url)
        else:
            hit = None
    if hit:
        body, ctype, status = hit[1], hit[2], hit[3]
    else:
        try:
            r = req_lib.get(url, timeout=(10, 90), headers={"User-Agent": "StormDesk/1.0 (jamehinna.net)"})
        except Exception:
            raise HTTPException(status_code=502, detail="Upstream unavailable")
        body, ctype, status = r.content, r.headers.get("Content-Type", "application/octet-stream"), r.status_code
        if status == 200 and len(body) < 8 * 1024 * 1024:
            with _sd_proxy_lock:
                old = _sd_proxy_cache.pop(url, None)
                if old:
                    _sd_proxy_bytes -= len(old[1])
                _sd_proxy_cache[url] = (time.time(), body, ctype, status)
                _sd_proxy_bytes += len(body)
                while _sd_proxy_bytes > _SD_PROXY_BUDGET and _sd_proxy_cache:
                    _, ev = _sd_proxy_cache.popitem(last=False)
                    _sd_proxy_bytes -= len(ev[1])
    if status == 200:
        return Response(content=body, status_code=200, media_type=ctype,
                        headers={"Cache-Control": f"private, max-age={_sd_ttl(url, host)}"})
    return Response(content=body, status_code=status, media_type=ctype)


@app.get("/weather/{path:path}")
def stormdesk_file(path: str, session: Optional[str] = Cookie(default=None)):
    if not _stormdesk_user(session):
        raise HTTPException(status_code=404, detail="Not found")
    target = (STORMDESK_DIR / path).resolve()
    if STORMDESK_DIR.resolve() not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(str(target), headers=_SD_NOCACHE)


# -- Tully NY portal (BETA) -- private to the "james" login -------------------------------------------------------------------
# Every route below uses _require_tully_beta (401 if signed out, 404 for any login other than james). The tab's own code is
# served from here too (tully_beta/ui.js), so other logins never even download it. Everything is read-only: no route here
# writes to DMS, and the board is built with record_history=False so nothing is written to Minnesota's history either.
TULLY_BETA_DIR = BASE_DIR / "tully_beta"


@app.get("/api/tully/beta/ui.js")
def tully_beta_ui(_: str = Depends(_require_tully_beta)):
    return FileResponse(str(TULLY_BETA_DIR / "ui.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})


# The Tully portal page is the Minnesota My Portal, pointed at Tully. Rather than keep a third hand-made copy of ~100 functions,
# the server builds it from index.html on request (so it follows any change to the MN portal) by retargeting every Minnesota
# route and site value to Tully, hiding the app shell, and adding a guard that refuses any request that is not Tully's. It is only
# ever served to the james login, and index.html itself (what every other login gets) is not changed by any of this.
_tully_page_cache: Dict[str, Any] = {"mtime": None, "html": ""}

_TULLY_PAGE_HEAD = r"""
<title>Tully NY (BETA)</title>
<script>
/* TULLY BETA GUARD. This page is the MN portal pointed at Tully. The server already rewrote every MN route and site
   value; this is the second line of defence: any request that is not Tully's is refused here before it leaves the browser. */
(function () {
  var nativeFetch = window.fetch.bind(window);
  function pathOf(input) {
    var u = String(typeof input === "string" ? input : (input && input.url) || "");
    try { var a = new URL(u, location.href); return a.pathname + a.search; } catch (e) { return u; }
  }
  function bodySite(init) {
    try {
      if (init && typeof init.body === "string") {
        var b = JSON.parse(init.body);
        return (b && typeof b === "object" && "site" in b) ? String(b.site) : "";
      }
    } catch (e) {}
    return null;
  }
  function allowed(path, init) {
    if (path.indexOf("/api/") !== 0) return true;
    if (path.indexOf("/api/dms/") === 0) return path.indexOf("/api/dms/tully/") === 0;
    if (path.indexOf("/api/alerts/") === 0) return false;
    if (path.indexOf("/api/portal/tully/") === 0) return true;
    if (path.indexOf("/api/portal/") === 0) {
      var m = /[?&]site=([^&]*)/.exec(path);
      if (m) return decodeURIComponent(m[1]).toUpperCase() === "TULLY";
      var bs = bodySite(init);
      return bs !== null && bs.toUpperCase() === "TULLY";
    }
    return true;
  }
  window.fetch = function (input, init) {
    var path = pathOf(input);
    if (!allowed(path, init)) {
      try { console.warn("[tully-beta] blocked request:", path); } catch (e) {}
      return Promise.resolve(new Response(JSON.stringify({ detail: "Blocked: not a Tully request." }), { status: 403, headers: { "Content-Type": "application/json" } }));
    }
    return nativeFetch(input, init);
  };
  // This page shares localStorage with the real app: keep it from changing which section the main app reopens on.
  try {
    var si = Storage.prototype.setItem;
    Storage.prototype.setItem = function (k, v) { if (k === "activeTab" || k === "landedHome") return; return si.apply(this, arguments); };
  } catch (e) {}
})();
</script>
<style>
  header, .toolbar, #sectionMenu, #statusLine, #presenceBar, #appTitleBlock, #portalMnScheduleToggleBtn, #portalMnSchedulePanel,
  #portalMnPhoneAlertsBtn, #unloaderPerfSite { display: none !important; }
  body { padding-top: 34px; }
  #tullyBetaRibbon { position: fixed; top: 0; left: 0; right: 0; z-index: 99999; background: #d69e2e; color: #fff; font: 700 13px/34px system-ui, sans-serif;
    text-align: center; letter-spacing: .04em; }
</style>
"""

_TULLY_PAGE_TAIL = r"""
<div id="tullyBetaRibbon">BETA &middot; Tully NY portal in testing &middot; only the james login can see this &middot; read-only on DMS</div>
<script>
/* Keep this copy of the page on the Tully portal (and Performance by Name, which the portal's Performance button opens). */
(function () {
  var ALLOWED = { myPortalMn: 1, unloaderPerformance: 1 };
  var orig = window.selectTab;
  if (typeof orig !== "function") return;
  window.selectTab = function (name) { return orig(ALLOWED[name] ? name : "myPortalMn"); };
  var tries = 0, t = setInterval(function () {
    tries++;
    try {
      if (state.auth.ready) {
        clearInterval(t);
        if (state.auth.username) window.selectTab("myPortalMn");
      }
    } catch (e) {}
    if (tries > 200) clearInterval(t);
  }, 100);
})();
</script>
"""


def _build_tully_page() -> str:
    src = BASE_DIR / "index.html"
    mtime = src.stat().st_mtime
    if _tully_page_cache["mtime"] == mtime and _tully_page_cache["html"]:
        return _tully_page_cache["html"]
    html = src.read_text(encoding="utf-8")
    # Retarget Minnesota -> Tully: routes first, then the site value the shared /api/portal/* routes are keyed by, then labels.
    html = html.replace("/api/dms/mn/", "/api/dms/tully/").replace("/api/portal/mn/", "/api/portal/tully/")
    html = html.replace("site=MN", "site=TULLY").replace('"MN"', '"TULLY"')
    for old, new in (("MN My Portal", "Tully NY My Portal"), ("Sync MN DMS", "Sync Tully DMS"), ("Upload to MN DMS", "Upload to Tully DMS"),
                     ("MN Portal - Pace Alert", "Tully Portal - Pace Alert"), ("[MN] ", "[TULLY] "), ("DMS_MN_", "DMS_TULLY_")):
        html = html.replace(old, new)
    html = html.replace("Minnesota", "Tully NY")
    html = html.replace("} tullyBetaSync(user);", "}")                  # this copy must not load the outer Tully tab inside itself
    html = re.sub(r"<title>.*?</title>", "", html, count=1, flags=re.S)
    leftovers = [p for p in ("/api/dms/mn/", "/api/portal/mn/", "site=MN", '"MN"', "} tullyBetaSync(user);") if p in html]
    if leftovers:
        # Fail closed: a page that could still talk to Minnesota or OKS is never served.
        raise RuntimeError("Minnesota references left after retargeting: " + ", ".join(leftovers))
    if "<head>" not in html or "</body>" not in html:
        raise RuntimeError("index.html layout changed: <head> or </body> not found")
    html = html.replace("<head>", "<head>" + _TULLY_PAGE_HEAD, 1)
    idx = html.rfind("</body>")
    html = html[:idx] + _TULLY_PAGE_TAIL + html[idx:]
    _tully_page_cache["mtime"], _tully_page_cache["html"] = mtime, html
    return html


@app.get("/tully/beta/")
def tully_beta_page(_: str = Depends(_require_tully_beta)):
    try:
        html = _build_tully_page()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Tully beta page could not be built: {exc}")
    return Response(content=html, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})


@app.get("/api/dms/tully/session")
def dms_tully_session_status(force: bool = False, _: str = Depends(_require_tully_beta)):
    session = _ensure_dms_tully_session(force=force)
    loc = session.get("loc") or {}
    return {
        "ok": True,
        "beta": True,
        "location": {
            "locid": loc.get("locid"),
            "name": loc.get("name") or loc.get("locName") or loc.get("location"),
            "cCode": loc.get("cCode") or loc.get("code"),
        },
        "cached_at": session.get("cached_at"),
    }


@app.get("/api/dms/tully/portal")
def dms_tully_portal(date: Optional[str] = None, force: bool = False, _: str = Depends(_require_tully_beta)):
    """Read Tully DMS load/stamp rows for the beta board. Never writes to DMS. Vendor history is recorded under site "TULLY"."""
    return _portal_cached(
        "TULLY", date, force,
        lambda: {**_build_dms_portal_payload(_ensure_dms_tully_session(force=force), date, history_site="TULLY"), "beta": True},
    )


@app.post("/api/portal/tully/learn-history")
def portal_tully_learn_history(days: int = 7, _: str = Depends(_require_tully_beta)):
    """Backfill vendor learning for Tully's Vendors tab from the last N days of DMS shifts (read-only on DMS)."""
    return _learn_history(_ensure_dms_tully_session(), days, "TULLY")


@app.get("/historical-data.js")
def serve_historical_data():
    return FileResponse(
        str(BASE_DIR / "historical-data.js"),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

