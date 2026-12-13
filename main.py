# ── UTF-8 stdout/stderr (prevents charmap crash on Windows with emoji) ──
import sys as _sys
for _s in (_sys.stdout, _sys.stderr):
    if _s and hasattr(_s, 'reconfigure'):
        try: _s.reconfigure(encoding='utf-8', errors='replace')
        except Exception: pass
del _sys, _s

import os
# Cap native BLAS/OMP/ONNX thread pools early to prevent 1GB+ virtual memory reservations
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("ORT_LOGGING_LEVEL", "3")

from fastapi import FastAPI, Request, Depends, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

import database as db
import subprocess
import gc
import json
import time
import threading
import base64
import urllib.parse
import requests
from pydantic import BaseModel
import asyncio
import traceback
from app_paths import BUNDLE_DIR, DATA_DIR as BASE_DIR, load_app_env
load_app_env()

APP_HOST = os.getenv("WINVOICE_HOST", "127.0.0.1")
APP_PORT = int(os.getenv("WINVOICE_PORT", "47821"))

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://127.0.0.1:8000/auth/callback")
GOOGLE_SCOPES = " ".join([
    "openid", "email", "profile",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
])

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8000/auth/spotify/callback")
SPOTIFY_SCOPES = " ".join([
    "user-modify-playback-state",
    "user-read-playback-state",
    "user-read-currently-playing",
    "playlist-read-private",
    "user-library-read",
    "streaming",
])

# ── Files ──────────────────────────────────────────────────────────────
SESSION_FILE = os.path.join(BASE_DIR, "session.json")
from tools import session_lock as _session_lock
SPOTIFY_CACHE = os.path.join(BASE_DIR, ".spotify_token")
CURRENT_USER_FILE = os.path.join(BASE_DIR, "current_user.json")
PREFERENCES_FILE = os.path.join(BASE_DIR, "preferences.json")
# Root of the drive that BASE_DIR lives on — used for disk usage in the dashboard
_disk_path = os.path.splitdrive(BASE_DIR)[0] + os.sep  # e.g. "C:\\"

import datetime as dt

# ── GLOBAL CACHE STORAGE ──────────────────────────────────────────────
# This prevents the 30-second lag by keeping "slow" data in memory
_db_cache = {
    "slow_data": {
        "emails": [],
        "events": [],
        "weather": {}
    },
    "last_update": 0
}

_command_lock = None  # initialised in lifespan after asyncio is available
_wake_event = None    # initialised in lifespan after asyncio is available (BUG-7)
_notif_event = None   # signals SSE /notifications/stream with zero polling
_rich_update_lock: "asyncio.Lock | None" = None  # initialised in lifespan (PERF-3)
_reset_saved_task = None  # tracks the last _reset_saved task (MED-15)
_macro_recording = {"name": None, "steps": []}

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app_instance):
    global _command_lock, _wake_event, _notif_event, _rich_update_lock
    _command_lock = asyncio.Lock()       # safe to create here — event loop is running
    _wake_event = asyncio.Event()        # BUG-7: moved here so event loop exists
    _notif_event = asyncio.Event()
    _rich_update_lock = asyncio.Lock()   # PERF-3: prevents dashboard cache race
    loop = asyncio.get_event_loop()
    try:
        from state_store import init_state_db
        from background_jobs import start_background_jobs
        init_state_db()
        start_background_jobs()
        print("[State] Local history/macros/scheduler ready")
    except Exception as e:
        print(f"[State] Startup skipped: {e}")

    # 1. Check Ollama (skip forced 4.7GB model warmup when auto-started --hidden at login)
    def _init_ollama():
        try:
            from ai_backend import initialize_ai
            is_hidden = os.getenv("WINVOICE_HIDDEN") == "1"
            initialize_ai(warmup=not is_hidden)
        except Exception as e:
            print(f"[Ollama] Init error: {e}")

    loop.run_in_executor(None, _init_ollama)

    # 2. Microphone calibration (wait cleanly before opening WakeWordListener so PortAudio streams don't collide)
    calibrate_done = threading.Event()
    def _run_calibrate():
        try:
            import voice
            voice.calibrate()
            print("[Voice] Calibration done (Whisper lazy)")
        except Exception as e:
            print(f"[Voice] Calibration skipped: {e}")
        finally:
            calibrate_done.set()

    loop.run_in_executor(None, _run_calibrate)

    # 3. Start wake-word background listener (respects saved wake_word_enabled setting)
    def _start_wake_word():
        try:
            calibrate_done.wait(timeout=3.5)
            time.sleep(0.2)
            import voice_auth
            if voice_auth.start_background_listener():
                print("[WakeWord] Background listener started — say 'Hey WinVoice'")
            else:
                print("[WakeWord] Wake word disabled in preferences — background listener off")
        except Exception as e:
            print(f"[WakeWord] Could not start listener: {e}")

    threading.Thread(target=_start_wake_word, daemon=True, name="WakeWordStarter").start()

    # 4. Gentle startup memory compaction once init settles
    def _post_boot_gc():
        time.sleep(8)
        gc.collect()

    threading.Thread(target=_post_boot_gc, daemon=True, name="BootGC").start()

    yield

    for _bp in list(_oauth_bridges.keys()):
        _stop_oauth_bridge(_bp)


app = FastAPI(lifespan=lifespan)

# Try to initialize DB, but gracefully handle connection errors
try:
    db.init_db()
    print("[DB] Database initialized successfully")
except Exception as e:
    print(f"[DB] Database initialization deferred (may retry on first request): {e}")

# Mount static files only if directory exists
_static_dir = os.path.join(BUNDLE_DIR, "static")
if not os.path.isdir(_static_dir):
    _static_dir = os.path.join(BASE_DIR, "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

_assets_dir = os.path.join(BUNDLE_DIR, "assets")
if not os.path.isdir(_assets_dir):
    _assets_dir = os.path.join(BASE_DIR, "assets")
if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

_templates_dir = os.path.join(BUNDLE_DIR, "templates")
if not os.path.isdir(_templates_dir):
    _templates_dir = os.path.join(BASE_DIR, "templates")
templates = Jinja2Templates(directory=_templates_dir)


def get_db():
    database = db.SessionLocal()
    try:
        yield database
    finally:
        database.close()


# ═══════════════════════════════════════════════════════════════════════
# PREFERENCES HELPERS
# ═══════════════════════════════════════════════════════════════════════

def _read_preferences():
    if os.path.exists(PREFERENCES_FILE):
        try:
            with open(PREFERENCES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"ask_before_send_email": True, "ask_before_deleting_emails": True, "context_length": 5, "whatsapp_delay": 2.0, "tts_enabled": True}


def _write_preferences(data: dict):
    with open(PREFERENCES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ═══════════════════════════════════════════════════════════════════════
# AGENT HELPERS (extracted from gui.py — no Qt/PySide6 imports needed)
# ═══════════════════════════════════════════════════════════════════════

AGENT_MAP = {
    "GMAIL_TASK": "gmail",
    "CALENDAR_TASK": "calendar",
    "TASKS_TASK": "tasks",
    "DOCS_TASK": "docs",
    "SHEETS_TASK": "sheets",
    "CONTACTS_TASK": "contacts",
    "WHATSAPP_TASK": "whatsapp",
    "SPOTIFY_TASK": "spotify",
    "WEATHER_TASK": "weather",
    "TIMER_TASK": "timer",
    "SYSTEM_TASK": "system",
    "MAPS_TASK": "maps",
    "GENERAL_TASK": "general",
    "MEMORY_TASK": "memory",
    "FILES_TASK": "files",
    "FILE_TASK": "files",
    "FIND_FILE": "files",
}

GOOGLE_REQUIRED = {
    "GMAIL_TASK", "CALENDAR_TASK", "TASKS_TASK", "DOCS_TASK",
    "SHEETS_TASK", "CONTACTS_TASK",
}

_stateless_agents: dict = {}
_google_agents: dict = {}
_google_session_cache = None
_last_session_mtime = None


def _load_session() -> dict | None:
    if os.path.exists(SESSION_FILE):
        try:
            with _session_lock, open(SESSION_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


def _get_agents() -> dict:
    global _stateless_agents, _google_agents, _last_session_mtime, _google_session_cache

    # Initialise stateless agents once
    if not _stateless_agents:
        try:
            from weather_agent import WeatherAgent
            from timer_agent import TimerAgent
            from system_agent import SystemAgent
            from maps_agent import MapsAgent
            from general_agent import GeneralAgent
            from memory_agent import MemoryAgent
            from files_agent import FilesAgent
            from whatsapp_agent import WhatsAppAgent
            _stateless_agents = {
                "weather": WeatherAgent(),
                "timer": TimerAgent(),
                "system": SystemAgent(),
                "maps": MapsAgent(),
                "general": GeneralAgent(),
                "memory": MemoryAgent(),
                "files": FilesAgent(),
                "whatsapp": WhatsAppAgent(),
            }
        except Exception as e:
            print(f"[Agents] Stateless init error: {e}")

    # Spotify (re-init each call — token may change)
    try:
        from spotify_agent import SpotifyAgent
        _stateless_agents["spotify"] = SpotifyAgent()
    except Exception:
        pass

    # Google agents — reload only when session.json changes
    if os.path.exists(SESSION_FILE):
        try:
            mtime = os.path.getmtime(SESSION_FILE)
            if _last_session_mtime != mtime:
                _last_session_mtime = mtime
                with _session_lock, open(SESSION_FILE, "r", encoding="utf-8") as f:
                    _google_session_cache = json.load(f)
                
                if _google_session_cache:
                    from gmail_agent import GmailAgent
                    from calendar_agent import CalendarAgent
                    from tasks_agent import TasksAgent
                    from docs_agent import DocsAgent
                    from sheets_agent import SheetsAgent
                    from contacts_agent import ContactsAgent
                    from whatsapp_agent import WhatsAppAgent
                    _google_agents = {
                        "gmail": GmailAgent(_google_session_cache),
                        "calendar": CalendarAgent(_google_session_cache),
                        "tasks": TasksAgent(_google_session_cache),
                        "docs": DocsAgent(_google_session_cache),
                        "sheets": SheetsAgent(_google_session_cache),
                        "contacts": ContactsAgent(_google_session_cache),
                        "whatsapp": WhatsAppAgent(contacts_session=_google_session_cache),
                    }
        except Exception as e:
            print(f"[Agents] Google agents init error: {e}")

    return {**_stateless_agents, **_google_agents}


def _sanitize(steps: list) -> list:
    """Remove 'shutdown' steps if a Stop-Process step exists (safety guard)."""
    has_stop = any(
        "Stop-Process" in str(s.get("command", ""))
        for s in steps if s.get("action") == "POWERSHELL"
    )
    has_shut = any(
        "shutdown" in str(s.get("command", ""))
        for s in steps if s.get("action") == "POWERSHELL"
    )
    if has_stop and has_shut:
        return [s for s in steps if "shutdown" not in str(s.get("command", ""))]
    return steps


# ═══════════════════════════════════════════════════════════════════════
# CORE ROUTES
# ═══════════════════════════════════════════════════════════════════════

@app.get("/healthz")
async def healthz():
    return {"status": "ok", "ok": True, "app": "WinVoice"}


@app.get("/startup/summary")
async def startup_summary():
    try:
        from weather_agent import WeatherAgent
        text = await asyncio.to_thread(WeatherAgent().run, "weather today")
        return {"status": "success", "message": "Daily summary", "summary": text}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── Shell window reference (set by app_shell.py) ───────────────────────
_shell_window = None  # BrowserWindow instance injected by app_shell


@app.post("/shell/expand")
async def shell_expand():
    """
    Called by the in-page expand button to tell the Qt window to go fullscreen.
    app_shell.py sets _shell_window so we can call set_full_mode() here.
    """
    import main as _self
    if _self._shell_window is not None:
        try:
            from PySide6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(_self._shell_window, "set_full_mode", Qt.QueuedConnection)
        except Exception as e:
            print(f"[shell/expand] Qt invoke error: {e}")
    return {"ok": True}


@app.post("/shell/popup")
async def shell_popup():
    """
    Called by UI mode toggle to return Qt window to popup mode.
    """
    import main as _self
    if _self._shell_window is not None:
        try:
            from PySide6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(_self._shell_window, "set_popup_mode", Qt.QueuedConnection)
        except Exception as e:
            print(f"[shell/popup] Qt invoke error: {e}")
    return {"ok": True}


# ── ELECTRON BRIDGE (Wake Word) ──────────────────────────────────────────
# _wake_event is now initialised inside lifespan() to avoid BUG-7
# (asyncio.Event() created before the event loop exists at module import time)


def _trigger_ollama_warmup():
    try:
        from ai_backend import warmup_if_needed
        threading.Thread(target=warmup_if_needed, daemon=True, name="OllamaWarmup").start()
    except Exception:
        pass


@app.post("/ai/warmup")
async def ai_warmup():
    _trigger_ollama_warmup()
    return {"ok": True}


_wake_seq = 0


@app.post("/wake/trigger")  # called by voice_auth when wake fires
async def wake_trigger():
    global _wake_seq
    _wake_seq += 1
    if _wake_event:
        _wake_event.set()
    _trigger_ollama_warmup()
    return {"ok": True, "seq": _wake_seq}


@app.get("/wake/stream")  # Electron listens on this SSE stream
async def wake_stream():
    async def generate():
        last_seen = _wake_seq
        yield b": connected\n\n"
        while True:
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=20.0)
                if _wake_event:
                    _wake_event.clear()
                if _wake_seq != last_seen:
                    last_seen = _wake_seq
                    yield b"data: wake\n\n"
            except asyncio.TimeoutError:
                if _wake_seq != last_seen:
                    last_seen = _wake_seq
                    yield b"data: wake\n\n"
                else:
                    yield b": keepalive\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/", response_class=HTMLResponse)
async def root():
    return RedirectResponse("/homepage")


@app.get("/homepage", response_class=HTMLResponse)
async def homepage(request: Request):
    return templates.TemplateResponse("homepage.html", {"request": request})


# ═══════════════════════════════════════════════════════════════════════
# AUTH — USER
# ═══════════════════════════════════════════════════════════════════════

def _is_db_network_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__} {exc}".lower()
    return any(tok in msg for tok in (
        "operationalerror", "interfaceerror", "could not translate host name",
        "name or service not known", "connection refused", "timed out", "timeout",
        "network is unreachable", "server closed the connection",
    ))


@app.post("/signup")
async def signup(
        name: str = Form(...),
        email: str = Form(...),
        password: str = Form(...),
        session: Session = Depends(get_db),
):
    from sqlalchemy import func
    clean_name = name.strip()
    clean_email = email.strip().lower()
    if not clean_name or not clean_email or len(password) < 6:
        return {"status": "error", "message": "Please fill in all fields (password min 6 chars)."}
    try:
        if session.query(db.User).filter(func.lower(db.User.email) == clean_email).first():
            return {"status": "error", "message": "Email already registered"}

        pw_hash = db.get_password_hash(password)
        session.add(db.User(
            username=clean_name,
            email=clean_email,
            hashed_password=pw_hash,
        ))
        session.commit()
        db.sync_local_user_cache(clean_name, clean_email, pw_hash)
        return {"status": "success", "message": "Account created"}
    except Exception as e:
        session.rollback()
        print(f"[Signup Error] {e}")
        if _is_db_network_error(e):
            return {"status": "error", "message": "Cannot reach cloud database. Check your internet connection."}
        return {"status": "error", "message": f"Signup failed: {e}"}


@app.post("/login")
async def login(
        email: str = Form(...),
        password: str = Form(...),
        session: Session = Depends(get_db),
):
    from sqlalchemy import func
    clean_email = email.strip().lower()
    try:
        user = session.query(db.User).filter(func.lower(db.User.email) == clean_email).first()
        if not user or not db.verify_password(password, user.hashed_password):
            return {"status": "error", "message": "Invalid credentials"}

        db.sync_local_user_cache(user.username, user.email, user.hashed_password)
        with open(CURRENT_USER_FILE, "w", encoding="utf-8") as f:
            json.dump({"email": user.email, "username": user.username}, f)

        # Return both status and redirect for compatibility with old/new frontends
        return {"status": "success", "redirect": "/homepage"}
    except Exception as e:
        print(f"[Login Error] {e}")
        if _is_db_network_error(e):
            cached = db.get_local_cached_user(clean_email)
            if cached and db.verify_password(password, cached["hashed_password"]):
                with open(CURRENT_USER_FILE, "w", encoding="utf-8") as f:
                    json.dump({"email": cached["email"], "username": cached["username"]}, f)
                return {"status": "success", "redirect": "/homepage"}
            return {"status": "error", "message": "Cannot reach cloud server. Check your internet connection."}
        return {"status": "error", "message": f"Login failed: {e}"}


@app.post("/logout")
async def logout():
    try:
        if os.path.exists(CURRENT_USER_FILE):
            os.remove(CURRENT_USER_FILE)
    except Exception:
        pass
    return {"status": "success"}


@app.get("/me")
async def me(session: Session = Depends(get_db)):
    if not os.path.exists(CURRENT_USER_FILE):
        return {"status": "error", "message": "Not logged in"}
    email = ""
    try:
        from sqlalchemy import func
        with open(CURRENT_USER_FILE, "r", encoding="utf-8") as f:
            cur = json.load(f)
        email = cur.get("email", "").strip().lower()
        if not email:
            return {"status": "error", "message": "Not logged in"}
        user = session.query(db.User).filter(func.lower(db.User.email) == email).first()
        if not user or not (user.hashed_password or "").strip():
            # Never auto-provision a passwordless account; clear stale local session.
            try:
                os.remove(CURRENT_USER_FILE)
            except Exception:
                pass
            return {"status": "error", "message": "Account not found. Please sign in."}
        return {
            "status": "success",
            "email": user.email,
            "username": user.username,
            "user": {"username": user.username, "email": user.email}
        }
    except Exception as e:
        if _is_db_network_error(e) and email:
            cached = db.get_local_cached_user(email)
            if cached:
                return {
                    "status": "success",
                    "email": cached["email"],
                    "username": cached["username"],
                    "user": {"username": cached["username"], "email": cached["email"]},
                }
            return {"status": "error", "message": "Cannot reach cloud server. Check your internet connection."}
        return {"status": "error", "message": str(e)}


@app.post("/profile/update")
async def profile_update(
        username: str = Form(...),
        email: str = Form(...),
        session: Session = Depends(get_db),
):
    if not os.path.exists(CURRENT_USER_FILE):
        return {"status": "error", "message": "Not logged in"}

    from sqlalchemy import func
    with open(CURRENT_USER_FILE, "r", encoding="utf-8") as f:
        cur = json.load(f)

    current_email = cur.get("email", "").strip().lower()
    new_email = email.strip().lower()
    clean_username = username.strip()
    if not clean_username or not new_email:
        return {"status": "error", "message": "Name and email cannot be empty"}

    clean_email = email.strip().lower()
    if "@" not in new_email or not clean_username:
        return {"status": "error", "message": "Valid name and email are required"}

    user = session.query(db.User).filter(func.lower(db.User.email) == current_email).first()
    if not user:
        return {"status": "error", "message": "User not found"}

    if new_email != user.email.lower():
        exists = session.query(db.User).filter(func.lower(db.User.email) == new_email).first()
        if exists:
            return {"status": "error", "message": "Email already in use"}

    try:
        saved_shortcuts = []
        if new_email != user.email.lower():
            old_sc = session.query(db.Shortcut).filter(func.lower(db.Shortcut.owner_email) == user.email.lower()).all()
            saved_shortcuts = [(s.trigger, s.action) for s in old_sc]
            for s in old_sc:
                session.delete(s)
            session.flush()

        user.username = clean_username
        user.email = new_email
        session.flush()

        for trig, act in saved_shortcuts:
            session.add(db.Shortcut(trigger=trig, action=act, owner_email=new_email))
        session.commit()
        db.sync_local_user_cache(user.username, user.email, user.hashed_password)
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": f"Profile update failed: {e}"}

    with open(CURRENT_USER_FILE, "w", encoding="utf-8") as f:
        json.dump({"email": user.email, "username": user.username}, f)

    return {"status": "success", "message": "Profile updated"}


@app.post("/profile/change-password")
async def profile_change_password(
        current_password: str = Form(...),
        new_password: str = Form(...),
        session: Session = Depends(get_db),
):
    # SEC-3: require current password before allowing a change
    if not os.path.exists(CURRENT_USER_FILE):
        return {"status": "error", "message": "Not logged in"}

    if len(new_password or "") < 6:
        return {"status": "error", "message": "New password must be at least 6 characters"}

    from sqlalchemy import func
    with open(CURRENT_USER_FILE, "r", encoding="utf-8") as f:
        cur = json.load(f)

    email = cur.get("email", "").strip().lower()
    user = session.query(db.User).filter(func.lower(db.User.email) == email).first()
    if not user:
        return {"status": "error", "message": "User not found"}

    if not db.verify_password(current_password, user.hashed_password):
        return {"status": "error", "message": "Current password is incorrect"}

    user.hashed_password = db.get_password_hash(new_password)
    session.commit()
    db.sync_local_user_cache(user.username, user.email, user.hashed_password)
    return {"status": "success", "message": "Password updated"}


# ═══════════════════════════════════════════════════════════════════════
# PREFERENCES API
# ═══════════════════════════════════════════════════════════════════════

@app.get("/preferences")
async def get_preferences():
    prefs = _read_preferences()
    try:
        import voice_auth
        prefs["wake_word_enabled"] = voice_auth.is_wake_word_enabled()
        prefs["voice_id_enabled"] = voice_auth.is_voice_id_enabled()
    except Exception:
        prefs.setdefault("wake_word_enabled", True)
        prefs.setdefault("voice_id_enabled", False)
    resp = {"status": "success", "data": prefs}
    resp.update(prefs)
    return resp


@app.post("/preferences")
async def set_preferences(request: Request):
    payload = await request.json()
    prefs = _read_preferences()
    if "ask_before_send_email" in payload:
        prefs["ask_before_send_email"] = bool(payload["ask_before_send_email"])
    if "ask_before_deleting_emails" in payload:
        prefs["ask_before_deleting_emails"] = bool(payload["ask_before_deleting_emails"])
    if "context_length" in payload:
        try:
            prefs["context_length"] = int(payload["context_length"])
        except Exception:
            prefs["context_length"] = 5
        if prefs["context_length"] not in (2, 3, 5, 8, 10):
            prefs["context_length"] = 5
    if "whatsapp_delay" in payload:
        try:
            val = float(payload["whatsapp_delay"])
            prefs["whatsapp_delay"] = max(2.0, min(10.0, val))
        except Exception:
            pass
    if "tts_enabled" in payload:
        prefs["tts_enabled"] = bool(payload["tts_enabled"])
    if "wake_word_enabled" in payload:
        import voice_auth
        voice_auth.set_wake_word_enabled(bool(payload["wake_word_enabled"]))
        prefs["wake_word_enabled"] = voice_auth.is_wake_word_enabled()
    if "voice_id_enabled" in payload:
        import voice_auth
        want_vid = bool(payload["voice_id_enabled"])
        if want_vid and not voice_auth.is_enrolled():
            return {"status": "needs_enrollment", "message": "Enroll your voice first to enable Only My Voice.", "data": prefs}
        voice_auth.set_voice_id_enabled(want_vid)
        prefs["voice_id_enabled"] = voice_auth.is_voice_id_enabled()
    # Persist any extra preference keys (theme, voice, rate, etc.)
    for k, v in payload.items():
        if k not in prefs:
            prefs[k] = v

    _write_preferences(prefs)
    resp = {"status": "success", "data": prefs}
    resp.update(prefs)
    return resp


class ConfirmSendPayload(BaseModel):
    to_addr: str | None = None
    to_name: str | None = None
    subject: str | None = None
    body_html: str | None = None
    type: str | None = None
    thread_id: str | None = None
    message_id_header: str | None = None
    message_id: str | None = None
    attachments: list[str] = []
    scheduled_send_at: float | None = None
    contact_name: str | None = None
    message: str | None = None
    file_path: str | None = None
    file_name: str | None = None
    pending: dict | None = None


@app.post("/agent/confirm-send")
async def agent_confirm_send(payload: ConfirmSendPayload):
    try:
        if payload.type == "whatsapp_send":
            from whatsapp_agent import WhatsAppAgent
            agent = WhatsAppAgent()
            res = await asyncio.to_thread(agent.execute_pending, {
                "type": "whatsapp_send",
                "contact_name": payload.contact_name,
                "message": payload.message,
                "file_path": payload.file_path,
                "file_name": payload.file_name,
            })
            if "❌" in res:
                return {"status": "error", "message": res}
            return {"status": "success", "message": res}

        session = _load_session()
        if not session:
            return {"status": "error", "message": "Google not connected."}

        if payload.type == "delete_event":
            from calendar_agent import CalendarAgent
            agent = CalendarAgent(session)
            res = await asyncio.to_thread(agent.execute_pending, payload.pending)
            if "❌" in res:
                return {"status": "error", "message": res}
            return {"status": "success", "message": res}
            
        if payload.type == "complete_task":
            from tasks_agent import TasksAgent
            agent = TasksAgent(session)
            res = await asyncio.to_thread(agent.execute_pending, payload.pending)
            if "❌" in res:
                return {"status": "error", "message": res}
            return {"status": "success", "message": res}

        if payload.type in ("delete_row", "clear_sheet_range"):
            from sheets_agent import SheetsAgent
            agent = SheetsAgent(session)
            res = await asyncio.to_thread(agent.execute_pending, payload.pending)
            if "❌" in res:
                return {"status": "error", "message": res}
            return {"status": "success", "message": res}

        if payload.type in ("archive_email", "delete_email"):
            from tools import modify_labels, trash_email
            try:
                if payload.type == "archive_email":
                    modify_labels(session, payload.message_id, remove_labels=["INBOX"])
                    return {"status": "success", "message": f"✅ Email archived: {payload.subject}"}
                else:
                    trash_email(session, payload.message_id)
                    return {"status": "success", "message": f"✅ Email deleted: {payload.subject}"}
            except Exception as e:
                return {"status": "error", "message": f"❌ Failed to {payload.type.split('_')[0]}: {e}"}

        from tools import send_email
        from email.utils import parseaddr

        user_email = session.get("user", {}).get("email")
        if not user_email:
            return {"status": "error", "message": "User email not found in session."}

        _, parsed_to = parseaddr(payload.to_addr or "")
        if "@" not in parsed_to:
            return {"status": "error", "message": "Invalid recipient email."}

        if payload.type == "schedule_send" and payload.scheduled_send_at:
            from state_store import add_scheduled_email
            send_id = add_scheduled_email(
                payload.to_name, parsed_to, payload.subject, payload.body_html,
                payload.attachments or [], float(payload.scheduled_send_at),
            )
            return {"status": "success", "message": f"Email scheduled. Queue #{send_id}"}

        if payload.type == "reply" and payload.thread_id:
            from tools import reply_email
            reply_email(
                session, user_email, parsed_to, payload.subject, payload.body_html,
                payload.thread_id, payload.message_id_header,
            )
            # MED-17: update command status to success after confirmed reply send
            try:
                from state_store import update_command
                command_id = getattr(payload, "command_id", None)
                if command_id:
                    update_command(command_id, {}, "success")
            except Exception:
                pass
            return {"status": "success", "message": f"Reply sent to {payload.to_name}"}

        send_email(session, user_email, parsed_to, payload.subject, payload.body_html, attachments=payload.attachments)
        # MED-17: update command status to success after confirmed email send
        try:
            from state_store import update_command
            command_id = getattr(payload, "command_id", None)
            if command_id:
                update_command(command_id, {}, "success")
        except Exception:
            pass
        return {"status": "success", "message": f"Email sent to {payload.to_name}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# ON-DEMAND TEMPORARY OAUTH CALLBACK BRIDGE (keeps port 8000 free at rest)
# ═══════════════════════════════════════════════════════════════════════

_oauth_bridge_lock = threading.Lock()
_oauth_bridges: dict[int, dict] = {}


def _stop_oauth_bridge(port: int) -> None:
    with _oauth_bridge_lock:
        entry = _oauth_bridges.pop(port, None)
    if not entry:
        return
    timer = entry.get("timer")
    if timer:
        try:
            timer.cancel()
        except Exception:
            pass
    srv = entry.get("server")
    if srv:
        try:
            srv.shutdown()
            srv.server_close()
            print(f"[OAuthBridge] Released temporary callback port {port}")
        except Exception:
            pass


def _schedule_bridge_stop(port: int, delay: float) -> None:
    with _oauth_bridge_lock:
        entry = _oauth_bridges.get(port)
        if not entry:
            return
        old = entry.get("timer")
        if old:
            try:
                old.cancel()
            except Exception:
                pass
        t = threading.Timer(delay, _stop_oauth_bridge, args=(port,))
        t.daemon = True
        entry["timer"] = t
        t.start()


def _ensure_oauth_bridge_for(redirect_uri: str) -> tuple[bool, str | None]:
    """
    Temporarily bind a loopback OAuth callback bridge (e.g. 127.0.0.1:8000) ONLY while
    completing Google/Spotify sign-in, forwarding requests to the active WinVoice backend
    port (e.g. 47821) and releasing the OAuth port automatically right afterward.
    """
    import socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    parsed = urllib.parse.urlparse(redirect_uri or "")
    host = (parsed.hostname or "127.0.0.1").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    if host not in ("127.0.0.1", "localhost") or port == APP_PORT:
        return True, None

    with _oauth_bridge_lock:
        if port in _oauth_bridges:
            old_t = _oauth_bridges[port].get("timer")
            if old_t:
                try:
                    old_t.cancel()
                except Exception:
                    pass
            t = threading.Timer(180.0, _stop_oauth_bridge, args=(port,))
            t.daemon = True
            _oauth_bridges[port]["timer"] = t
            t.start()
            return True, None

        class _BridgeServer(ThreadingHTTPServer):
            allow_reuse_address = False
            daemon_threads = True

            def server_bind(self):
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    try:
                        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except Exception:
                        pass
                super().server_bind()

        class _BridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if not (
                    self.path.startswith("/auth/callback")
                    or self.path.startswith("/auth/spotify/callback")
                    or self.path.startswith("/assets/")
                    or self.path.startswith("/static/")
                ):
                    self.send_response(404)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                try:
                    r = requests.get(
                        f"http://{APP_HOST}:{APP_PORT}{self.path}",
                        timeout=20,
                        allow_redirects=False,
                    )
                    self.send_response(r.status_code)
                    ct = r.headers.get("Content-Type")
                    if ct:
                        self.send_header("Content-Type", ct)
                    loc = r.headers.get("Location")
                    if loc:
                        self.send_header("Location", loc)
                    self.send_header("Content-Length", str(len(r.content)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(r.content)
                except Exception as exc:
                    body = f"WinVoice OAuth bridge error: {exc}".encode("utf-8", errors="replace")
                    self.send_response(502)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    if self.path.startswith(("/auth/callback", "/auth/spotify/callback")):
                        _schedule_bridge_stop(port, 4.0)

        try:
            srv = _BridgeServer(("127.0.0.1", port), _BridgeHandler)
        except OSError:
            return (
                False,
                f"Port {port} is currently in use by another app. Stop that server briefly to sign in, "
                f"then restart it — WinVoice stays on port {APP_PORT} and releases port {port} automatically."
            )

        threading.Thread(target=srv.serve_forever, daemon=True, name=f"OAuthBridge-{port}").start()
        t = threading.Timer(180.0, _stop_oauth_bridge, args=(port,))
        t.daemon = True
        t.start()
        _oauth_bridges[port] = {"server": srv, "timer": t}
        print(f"[OAuthBridge] Listening temporarily on 127.0.0.1:{port} -> 127.0.0.1:{APP_PORT}")
        return True, None


# ═══════════════════════════════════════════════════════════════════════
# OAUTH: GOOGLE
# ═══════════════════════════════════════════════════════════════════════

@app.get("/auth/google")
async def auth_google():
    if not GOOGLE_CLIENT_ID:
        return JSONResponse({"status": "error", "message": "GOOGLE_CLIENT_ID missing"})
    ok, err_msg = await asyncio.to_thread(_ensure_oauth_bridge_for, GOOGLE_REDIRECT_URI)
    if not ok:
        return JSONResponse({"status": "error", "message": err_msg})
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@app.get("/auth/google/url")
async def auth_google_url():
    """
    Returns the Google OAuth URL as JSON instead of redirecting.
    Used by the Electron frontend to open the URL in the system browser (Chrome)
    so the user sees their saved Google accounts (account picker).
    """
    if not GOOGLE_CLIENT_ID:
        return JSONResponse({"status": "error", "message": "GOOGLE_CLIENT_ID missing"})
    ok, err_msg = await asyncio.to_thread(_ensure_oauth_bridge_for, GOOGLE_REDIRECT_URI)
    if not ok:
        return JSONResponse({"status": "error", "message": err_msg})
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "select_account consent",
    })
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    return JSONResponse({"status": "success", "url": url})


def _oauth_result_html(service: str, success: bool = True, detail: str = "") -> HTMLResponse:
    """Render a clean WinVoice-themed OAuth result page instructing the user to return to the app."""
    import html as _html
    svc = _html.escape(service)
    if success:
        title_txt = f"Connected to {svc}"
        sub_txt = detail or "Authorization complete. Please return to the WinVoice app."
        badge_bg = "rgba(16, 185, 129, 0.14)"
        badge_bdr = "rgba(16, 185, 129, 0.35)"
        badge_col = "#10b981"
        icon_svg = '<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="#10b981" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>'
    else:
        title_txt = f"{svc} Connection Failed"
        sub_txt = _html.escape(detail or "Could not complete authorization. Please return to the WinVoice app and try again.")
        badge_bg = "rgba(239, 68, 68, 0.14)"
        badge_bdr = "rgba(239, 68, 68, 0.35)"
        badge_col = "#ef4444"
        icon_svg = '<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="#ef4444" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>WinVoice — {title_txt}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    background:
      radial-gradient(ellipse at 50% 0%, rgba(245, 158, 11, 0.08) 0%, transparent 55%),
      linear-gradient(180deg, #0a0c12 0%, #050608 100%);
    color: #f0f2f6;
    font-family: 'Inter', 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .card {{
    width: min(440px, 100%);
    background: #0e1018;
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 16px;
    padding: 32px 28px 28px;
    text-align: center;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.78);
  }}
  .brand {{
    display: inline-flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 24px;
  }}
  .logo-wrap {{
    width: 28px;
    height: 28px;
    border-radius: 50%;
    overflow: hidden;
    background: #08090d;
    box-shadow: 0 0 14px rgba(245, 158, 11, 0.35);
  }}
  .logo-wrap img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    transform: scale(1.06);
  }}
  .brand-name {{
    font-size: 15px;
    font-weight: 700;
    letter-spacing: -0.2px;
    color: #f0f2f6;
  }}
  .status-ring {{
    width: 60px;
    height: 60px;
    margin: 0 auto 18px;
    border-radius: 50%;
    background: {badge_bg};
    border: 1px solid {badge_bdr};
    display: grid;
    place-items: center;
  }}
  h1 {{
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.3px;
    margin-bottom: 8px;
    color: #f0f2f6;
  }}
  .sub {{
    font-size: 14px;
    line-height: 1.55;
    color: #9ca3af;
    margin-bottom: 22px;
  }}
  .pill {{
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 9px 16px;
    border-radius: 9px;
    background: rgba(245, 158, 11, 0.11);
    border: 1px solid rgba(245, 158, 11, 0.28);
    color: #f59e0b;
    font-size: 13px;
    font-weight: 600;
  }}
  .foot {{
    margin-top: 16px;
    font-size: 12px;
    color: #6b7280;
  }}
</style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <div class="logo-wrap"><img src="/assets/logo.png" alt="WinVoice" /></div>
      <span class="brand-name">WinVoice</span>
    </div>
    <div class="status-ring">{icon_svg}</div>
    <h1>{title_txt}</h1>
    <p class="sub">{sub_txt}</p>
    <div class="pill">Please return to the WinVoice app</div>
    <div class="foot">You can safely close this browser tab.</div>
  </div>
  <script>
    setTimeout(() => {{ try {{ window.close(); }} catch (e) {{}} }}, 1800);
  </script>
</body>
</html>"""
    return HTMLResponse(content=page)


@app.get("/auth/callback")
async def auth_google_callback(code: str = None, error: str = None):
    if error or not code:
        return _oauth_result_html("Google", success=False)

    r = await asyncio.to_thread(requests.post, 
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": GOOGLE_REDIRECT_URI,
        },
        timeout=15,
    )
    tokens = r.json()
    if "error" in tokens:
        return _oauth_result_html("Google", success=False)

    r_user = await asyncio.to_thread(requests.get, 
        "https://www.googleapis.com/oauth2/v1/userinfo",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        timeout=10,
    )
    user_info = r_user.json()

    tokens["expires_at"] = time.time() + int(tokens.get("expires_in", 3600))

    with _session_lock, open(SESSION_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "user": user_info,
            "tokens": tokens,
        }, f, indent=2)

    # Reset cached google agents so they reload with new session
    global _google_agents, _last_session_mtime
    _google_agents = {}
    _last_session_mtime = None
    _db_cache["last_update"] = 0

    acct = user_info.get("email", "")
    msg = f"Signed in as {acct}." if acct else "Your Google account is now linked."
    return _oauth_result_html("Google", success=True, detail=msg)


@app.get("/auth/status/google")
async def auth_status_google():
    if not os.path.exists(SESSION_FILE):
        return {"connected": False, "email": ""}
    try:
        with _session_lock, open(SESSION_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)

        email = d.get("user", {}).get("email", "")
        expires_at = d.get("tokens", {}).get("expires_at", 0)

        if not expires_at or time.time() > expires_at - 300:  # refresh if missing or within 5 min
            refresh = d.get("tokens", {}).get("refresh_token", "")
            if refresh:
                nr = await asyncio.to_thread(requests.post, 
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": d.get("client_id", GOOGLE_CLIENT_ID),
                        "client_secret": d.get("client_secret", GOOGLE_CLIENT_SECRET),
                        "refresh_token": refresh,
                        "grant_type": "refresh_token",
                    },
                    timeout=10,
                )
                if nr.status_code == 200:
                    nd = nr.json()
                    d["tokens"]["access_token"] = nd["access_token"]
                    d["tokens"]["expires_at"] = time.time() + int(nd.get("expires_in", 3600))
                    with _session_lock, open(SESSION_FILE, "w", encoding="utf-8") as wf:
                        json.dump(d, wf, indent=2)

        return {"connected": True, "email": email}
    except Exception:
        return {"connected": False, "email": ""}


@app.post("/auth/disconnect/google")
async def auth_disconnect_google():
    try:
        with _session_lock:
            if os.path.exists(SESSION_FILE):
                os.remove(SESSION_FILE)
        global _google_agents, _last_session_mtime
        _google_agents = {}
        _last_session_mtime = None
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# OAUTH: SPOTIFY
# ═══════════════════════════════════════════════════════════════════════

@app.get("/auth/spotify")
async def auth_spotify():
    if not SPOTIFY_CLIENT_ID:
        return JSONResponse({"status": "error", "message": "SPOTIFY_CLIENT_ID missing"})
    ok, err_msg = await asyncio.to_thread(_ensure_oauth_bridge_for, SPOTIFY_REDIRECT_URI)
    if not ok:
        return JSONResponse({"status": "error", "message": err_msg})
    params = urllib.parse.urlencode({
        "client_id": SPOTIFY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": SPOTIFY_REDIRECT_URI,
        "scope": SPOTIFY_SCOPES,
    })
    return RedirectResponse(f"https://accounts.spotify.com/authorize?{params}")


@app.get("/auth/spotify/url")
async def auth_spotify_url():
    """Returns the Spotify OAuth URL as JSON for Electron to open in system browser."""
    if not SPOTIFY_CLIENT_ID:
        return JSONResponse({"status": "error", "message": "SPOTIFY_CLIENT_ID missing"})
    ok, err_msg = await asyncio.to_thread(_ensure_oauth_bridge_for, SPOTIFY_REDIRECT_URI)
    if not ok:
        return JSONResponse({"status": "error", "message": err_msg})
    params = urllib.parse.urlencode({
        "client_id": SPOTIFY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": SPOTIFY_REDIRECT_URI,
        "scope": SPOTIFY_SCOPES,
    })
    url = f"https://accounts.spotify.com/authorize?{params}"
    return JSONResponse({"status": "success", "url": url})


@app.get("/auth/spotify/callback")
async def auth_spotify_callback(code: str = None, error: str = None):
    if error or not code:
        return _oauth_result_html("Spotify", success=False)

    creds = base64.b64encode(f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()).decode()
    r = await asyncio.to_thread(requests.post, 
        "https://accounts.spotify.com/api/token",
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": SPOTIFY_REDIRECT_URI,
        },
        timeout=15,
    )
    tokens = r.json()
    if "error" in tokens or "access_token" not in tokens:
        return _oauth_result_html("Spotify", success=False)

    cache_data = {
        "access_token": tokens["access_token"],
        "token_type": tokens.get("token_type", "Bearer"),
        "expires_in": tokens.get("expires_in", 3600),
        "refresh_token": tokens.get("refresh_token", ""),
        "scope": tokens.get("scope", SPOTIFY_SCOPES),
        "expires_at": int(time.time()) + int(tokens.get("expires_in", 3600)),
    }
    with open(SPOTIFY_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache_data, f)
    
    _db_cache["last_update"] = 0
    return _oauth_result_html("Spotify", success=True, detail="Your Spotify account is now linked to WinVoice.")


@app.get("/auth/status/spotify")
async def auth_status_spotify():
    if not os.path.exists(SPOTIFY_CACHE):
        return {"connected": False, "display_name": ""}
    try:
        with open(SPOTIFY_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)

        access_token = d.get("access_token", "")
        if time.time() > d.get("expires_at", 0) - 60:
            refresh = d.get("refresh_token", "")
            if refresh:
                creds = base64.b64encode(f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()).decode()
                nr = await asyncio.to_thread(requests.post, 
                    "https://accounts.spotify.com/api/token",
                    headers={
                        "Authorization": f"Basic {creds}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data={"grant_type": "refresh_token", "refresh_token": refresh},
                    timeout=10,
                )
                if nr.status_code == 200:
                    nd = nr.json()
                    d["access_token"] = nd["access_token"]
                    d["expires_at"] = int(time.time()) + int(nd.get("expires_in", 3600))
                    if "refresh_token" in nd:
                        d["refresh_token"] = nd["refresh_token"]
                    with open(SPOTIFY_CACHE, "w", encoding="utf-8") as wf:
                        json.dump(d, wf)
                    access_token = d["access_token"]
                else:
                    os.remove(SPOTIFY_CACHE)
                    return {"connected": False, "display_name": ""}

        me = await asyncio.to_thread(requests.get, 
            "https://api.spotify.com/v1/me",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=8,
        )
        if me.status_code == 200:
            return {"connected": True, "display_name": me.json().get("display_name", "")}
        return {"connected": False, "display_name": ""}
    except Exception:
        return {"connected": False, "display_name": ""}


@app.post("/auth/disconnect/spotify")
async def auth_disconnect_spotify():
    try:
        if os.path.exists(SPOTIFY_CACHE):
            os.remove(SPOTIFY_CACHE)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# WHATSAPP
# ═══════════════════════════════════════════════════════════════════════

_wa_cal_state = {"running": False, "error": None}


@app.get("/auth/status/whatsapp")
async def auth_status_whatsapp():
    """
    WhatsApp is considered connected (calibrated) when:
      - .ww_session file exists (user has logged in to WhatsApp Web), AND
      - .ww_calibration.json exists (search bar position has been saved)
    """
    session_file = os.path.join(BASE_DIR, ".ww_session")
    calibration_file = os.path.join(BASE_DIR, ".ww_calibration.json")
    connected = os.path.exists(session_file) and os.path.exists(calibration_file)
    return {
        "connected": connected,
        "calibrating": _wa_cal_state["running"],
        "error": _wa_cal_state["error"],
    }


@app.post("/auth/whatsapp/connect")
async def auth_connect_whatsapp():
    """
    Trigger the WhatsApp calibration wizard directly (no subprocess script).
    Runs calibrate_whatsapp() in a background thread so the HTTP response
    returns immediately while the GUI wizard opens.
    """
    import threading
    if _wa_cal_state["running"]:
        return {"status": "success", "message": "WhatsApp calibration window is already open"}

    _wa_cal_state["running"] = True
    _wa_cal_state["error"] = None

    def _run_calibration():
        try:
            from whatsapp_agent import calibrate_whatsapp, WW_SESSION_FILE
            result = calibrate_whatsapp()
            print(f"[WhatsApp Calibration] {result}")
            if "✅" in result:
                with open(WW_SESSION_FILE, "w", encoding="utf-8") as f:
                    f.write("connected")
                _wa_cal_state["error"] = None
            else:
                _wa_cal_state["error"] = result
        except Exception as e:
            print(f"[WhatsApp Calibration] Error: {e}")
            _wa_cal_state["error"] = str(e)
        finally:
            _wa_cal_state["running"] = False

    threading.Thread(target=_run_calibration, daemon=True).start()
    return {"status": "success", "message": "WhatsApp calibration wizard started"}


@app.post("/auth/whatsapp/capture")
async def auth_capture_whatsapp():
    """Capture current cursor coordinates directly (used by Electron calibration window)."""
    try:
        from whatsapp_agent import capture_whatsapp_cursor, WW_SESSION_FILE
        x, y = await asyncio.to_thread(capture_whatsapp_cursor)
        with open(WW_SESSION_FILE, "w", encoding="utf-8") as f:
            f.write("connected")
        _wa_cal_state["running"] = False
        _wa_cal_state["error"] = None
        return {"status": "success", "x": x, "y": y}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/auth/disconnect/whatsapp")
async def auth_disconnect_whatsapp():
    """Delete both marker files so status shows disconnected."""
    try:
        for fname in (".ww_session", ".ww_calibration.json"):
            fpath = os.path.join(BASE_DIR, fname)
            if os.path.exists(fpath):
                os.remove(fpath)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# SHORTCUTS
# ═══════════════════════════════════════════════════════════════════════

@app.get("/get-shortcuts")
async def get_shortcuts(email: str, session: Session = Depends(get_db)):
    from sqlalchemy import func
    clean_email = email.strip().lower()
    user = session.query(db.User).filter(func.lower(db.User.email) == clean_email).first()
    if not user:
        return {"status": "error", "message": "User not found"}
    return {
        "status": "success",
        "shortcuts": [{"id": s.id, "trigger": s.trigger, "action": s.action}
                      for s in user.shortcuts],
    }


@app.post("/save-shortcut")
async def save_shortcut(
        trigger: str = Form(...),
        action: str = Form(...),
        email: str = Form(...),
        session: Session = Depends(get_db),
):
    from sqlalchemy import func
    clean_email = email.strip().lower()
    user = session.query(db.User).filter(func.lower(db.User.email) == clean_email).first()
    if not user:
        return {"status": "error", "message": "User not found"}
    clean_trigger = trigger.strip()
    clean_action = action.strip()
    if not clean_trigger or not clean_action:
        return {"status": "error", "message": "Trigger and action cannot be empty"}
    try:
        session.add(db.Shortcut(trigger=clean_trigger, action=clean_action, owner_email=user.email))
        session.commit()
        return {"status": "success", "message": "Shortcut saved"}
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": str(e)}


@app.post("/delete-shortcut")
async def delete_shortcut(
        shortcut_id: int | None = Form(None),
        trigger: str | None = Form(None),
        email: str | None = Form(None),
        session: Session = Depends(get_db),
):
    from sqlalchemy import func
    try:
        query = session.query(db.Shortcut)
        if shortcut_id is not None:
            query = query.filter(db.Shortcut.id == shortcut_id)
        elif trigger:
            query = query.filter(db.Shortcut.trigger == trigger)
            if email:
                query = query.filter(func.lower(db.Shortcut.owner_email) == email.strip().lower())
        else:
            return {"status": "error", "message": "shortcut_id or trigger required"}

        row = query.first()
        if row:
            session.delete(row)
            session.commit()
        return {"status": "success"}
    except Exception as e:
        session.rollback()
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# AGENT EXECUTE — Smart AI Voice Integration & RAG
# ═══════════════════════════════════════════════════════════════════════

def _summarize_with_llm(domain_label: str, query: str, raw_text: str, max_sentences: int = 5) -> str:
    """Summarize raw agent output into natural spoken prose via Ollama, with clean plain fallback."""
    from ai_backend import call_ollama_raw
    prompt = (
        f"You are WinVoice, a clear, natural, human-sounding voice assistant.\n"
        f"Summarize the {domain_label} data below in plain conversational English so it sounds great when read aloud.\n"
        f"RULES:\n"
        f"- Cover ALL distinct items concisely (group identical duplicate items together naturally, e.g. 'two security alerts from Google').\n"
        f"- Speak naturally in 2 to {max_sentences} clear sentences.\n"
        f"- Plain text ONLY: NO markdown (** or _), NO bullet lists, NO emojis, NO URLs.\n"
        f"- Start directly with the summary (e.g. 'You have 5 recent emails...').\n\n"
        f"User asked: {query!r}\n\n"
        f"Raw Data:\n{(raw_text or '')[:2600]}"
    )
    try:
        ans = (call_ollama_raw(prompt) or "").strip()
        if ans and not ans.startswith("❌"):
            return ans
    except Exception as e:
        print(f"[Summary LLM Error] {e}")
    import re as _re
    plain = _re.sub(r'[*_`#📧📅📋🔗✅❌⚠️⏳🎵🔊🎙️]', '', raw_text or "")
    lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    return " ".join(lines[:6])[:600] if lines else "Here is your update."


def _should_summarize_read(agent_key: str, raw_result: str) -> tuple[bool, str, str]:
    """Return (should_summarize, domain_label, icon) for read/listing responses."""
    raw = (raw_result or "").strip()
    low = raw.lower()
    if not raw or raw.startswith("❌") or ("❌" in raw and "✅" not in raw):
        return False, "", ""
    if agent_key == "gmail" and "📧" in raw:
        return True, "inbox emails", "📧"
    if agent_key == "calendar" and ("📅" in raw or "your upcoming events" in low) and not any(
        w in low for w in ("created", "deleted", "cancelled", "no upcoming events")
    ):
        return True, "calendar schedule", "📅"
    if agent_key == "tasks" and ("•" in raw or "📋" in raw) and not any(
        w in low for w in ("created", "completed", "deleted", "all caught up")
    ):
        return True, "to-do tasks", "📋"
    return False, "", ""


async def generate_smart_voice_response(agent_name: str, action: str, query: str, raw_result: str) -> str:
    """
    Converts raw agent output into a natural, conversational spoken response.
    """
    import asyncio
    import re as _re
    import random as _random

    agent_name = (agent_name or "").lower()
    action     = (action or "").lower()
    raw        = (raw_result or "").strip()
    raw_lower  = raw.lower()
    q_lower    = (query or "").lower()

    # ── ERRORS ────────────────────────────────────────────────────────────
    if raw_lower.startswith("❌") or ("❌" in raw and "✅" not in raw) or ("failed" in raw_lower and "✅" not in raw):
        err_clean = _re.sub(r'[❌⚠️🔗]|https?://\S+', '', raw).strip().splitlines()[0] if raw else ""
        if err_clean and len(err_clean) < 160:
            return f"Sorry, {err_clean[0].lower() + err_clean[1:] if len(err_clean) > 1 else err_clean}"
        return "Sorry, something went wrong with that request. Please check the activity panel for details."

    # ── SYSTEM / APP CONTROL ──────────────────────────────────────────────
    if action in ("open_app", "open_url") or "open_app" in action:
        words = [w for w in q_lower.split() if w not in
                 ("open","launch","start","the","a","an","please","my","up")]
        hint = words[0].capitalize() if words else ""
        return _random.choice([
            f"Opening {hint} for you." if hint else "Opening that for you.",
            f"Sure, launching {hint}." if hint else "On it.",
            f"Got it, opening {hint}." if hint else "Got it.",
        ])

    if action == "find_file" or "find_file" in action:
        return _random.choice([
            "Searching your computer for that file.",
            "Looking for that file now.",
        ])

    if action in ("native", "powershell", "press", "shutdown", "sleep", "restart"):
        combined = (q_lower + " " + action).lower()
        if "volume" in combined:
            m = _re.search(r"(\d+)", combined)
            return f"I've set the volume to {m.group(1)} percent." if m else "I've adjusted the volume."
        if "brightness" in combined:
            m = _re.search(r"(\d+)", combined)
            return f"Brightness is now at {m.group(1)} percent." if m else "I've adjusted the brightness."
        if "lock" in combined:      return "Locking your computer now."
        if "sleep" in combined:     return "Putting your computer to sleep."
        if "shutdown" in combined:  return "Shutting down now. Goodbye!"
        if "restart" in combined:   return "Restarting your computer now."
        if "screenshot" in combined:return "I've taken a screenshot for you."
        return "All done."

    # ── TIMER ─────────────────────────────────────────────────────────────
    if "timer" in agent_name:
        m = _re.search(r"(\d+)\s*(minute|second|hour)", raw_lower)
        if m: return f"I've set a timer for {m.group(1)} {m.group(2)}s and I'll let you know when time's up."
        if "alarm" in raw_lower: return "Your alarm is set."
        return "Your timer has started."

    # ── SPOTIFY ───────────────────────────────────────────────────────────
    if "spotify" in agent_name:
        if "paused" in raw_lower:   return "Playback paused."
        if "resumed" in raw_lower:  return "Resuming playback."
        if "shuffle on" in raw_lower:  return "Shuffle is now on."
        if "shuffle off" in raw_lower: return "Shuffle is now off."
        m_track = _re.search(r'"([^"]+)"\s*(?:by\s+([^\n]+))?', raw)
        if "now playing" in raw_lower or "playing" in raw_lower:
            if m_track:
                song = m_track.group(1).strip()
                artist = (m_track.group(2) or "").strip()
                return f"Now playing {song} by {artist}." if artist else f"Now playing {song}."
            return "Playing your music on Spotify."
        if "skipped" in raw_lower or "next" in raw_lower:
            return f"Skipped to {m_track.group(1)}." if m_track else "Skipped to the next track."
        m_vol = _re.search(r"(\d+)%", raw)
        if "volume" in raw_lower:
            return f"Spotify volume is set to {m_vol.group(1)} percent." if m_vol else "Spotify volume updated."
        return "Spotify updated."

    # ── GMAIL ─────────────────────────────────────────────────────────────
    if "gmail" in agent_name:
        if "draft" in raw_lower:
            return "I've saved that email draft for you in Gmail."
        if "sent" in raw_lower:
            m = _re.search(r"to\s+([A-Za-z0-9_.@ -]+)", raw, _re.IGNORECASE)
            return f"Your email to {m.group(1).strip()} has been sent." if m else "Your email has been sent."
        if "reply" in raw_lower:
            return "Your reply has been sent."
        if "no emails found" in raw_lower:
            return "Your inbox is completely clear with no matching emails."
        if "📧" in raw:
            return await asyncio.to_thread(_summarize_with_llm, "inbox emails", query, raw, 5)
        return "Here is the update from your inbox."

    # ── CALENDAR ──────────────────────────────────────────────────────────
    if "calendar" in agent_name:
        if "✅" in raw or "created" in raw_lower:
            m = _re.search(r'"([^"]+)"', raw)
            title = m.group(1) if m else "that event"
            return f"Done, I've scheduled {title} on your calendar."
        if "deleted" in raw_lower or "cancelled" in raw_lower:
            return "I've removed that event from your calendar."
        if "no upcoming" in raw_lower or "no events" in raw_lower:
            return "Your schedule looks completely free with no upcoming events."
        if "📅" in raw or "upcoming events" in raw_lower:
            return await asyncio.to_thread(_summarize_with_llm, "calendar schedule", query, raw, 5)
        return "Here is your calendar update."

    # ── TASKS ─────────────────────────────────────────────────────────────
    if "task" in agent_name:
        if "✅" in raw or "created" in raw_lower:
            m = _re.search(r'"([^"]+)"', raw)
            task = m.group(1) if m else "that item"
            return f"Got it, I've added {task} to your tasks."
        if "completed" in raw_lower: return "I've marked that task as completed."
        if "all caught up" in raw_lower: return "You're all caught up with no pending tasks."
        return await asyncio.to_thread(_summarize_with_llm, "to-do tasks", query, raw, 4)

    # ── CONTACTS ──────────────────────────────────────────────────────────
    if "contact" in agent_name:
        if "saved" in raw_lower or "✅" in raw:
            m = _re.search(r"saved[^\w]*([A-Za-z ]+)", raw, _re.IGNORECASE)
            name = m.group(1).strip() if m else ""
            return f"I've saved {name} to your contacts." if name else "Contact saved."
        if "deleted" in raw_lower: return "That contact has been removed."
        return await asyncio.to_thread(_summarize_with_llm, "contacts", query, raw, 3)

    # ── WHATSAPP ──────────────────────────────────────────────────────────
    if "whatsapp" in agent_name:
        if "sent" in raw_lower or "✅" in raw:
            m = _re.search(r"to\s+([A-Za-z0-9 _]+)", raw, _re.IGNORECASE)
            return f"Your WhatsApp message to {m.group(1).strip()} has been sent." if m else "Your WhatsApp message is sent."
        return "WhatsApp task complete."

    # ── FILES ─────────────────────────────────────────────────────────────
    if "files" in agent_name:
        if "opened" in raw_lower:
            m = _re.search(r'\*\*([^\*]+)\*\*', raw)
            fn = m.group(1) if m else "that file"
            return f"I found and opened {fn} for you."
        if "located" in raw_lower or "found" in raw_lower:
            m = _re.search(r'\*\*([^\*]+)\*\*', raw)
            fn = m.group(1) if m else "the file"
            return f"I found {fn}."
        return "File search is finished."

    # ── DOCS / SHEETS ─────────────────────────────────────────────────────
    if "doc" in agent_name or "sheet" in agent_name:
        m = _re.search(r'"([^"]+)"', raw)
        title = m.group(1) if m else ""
        if "written to" in raw_lower:
            return f"I've written that into your {title} document." if title else "I've added that content to the document."
        if "✅" in raw or "created" in raw_lower:
            return f"I've created {title} for you." if title else "Document created."
        if "opened" in raw_lower:
            return f"Opening {title} in your browser." if title else "Opening it in your browser."
        if raw.startswith("📄") or (raw.startswith("📊") and len(raw.splitlines()) > 3):
            return await asyncio.to_thread(_summarize_with_llm, "document or spreadsheet", query, raw, 4)
        if "📊" in raw:
            return raw.replace("📊", "").strip()
        return "Document update complete."

    # ── MAPS ──────────────────────────────────────────────────────────────
    if "map" in agent_name:
        m = _re.search(r"Navigating to[: ]+([^\n]+)", raw, _re.IGNORECASE)
        if m: return f"Opening directions to {m.group(1).strip()} in Google Maps."
        return "Opening Google Maps."

    # ── SYSTEM INFO ───────────────────────────────────────────────────────
    if "system" in agent_name:
        if "battery" in q_lower:
            m = _re.search(r"Battery[: ]+(\d+)%", raw, _re.IGNORECASE)
            if m:
                pct = int(m.group(1))
                charging = "charging" in raw_lower
                adj = "low" if pct < 20 else ("looking good" if pct > 60 else "moderate")
                return f"Your battery is at {pct} percent{', and charging' if charging else ''}, which is {adj}."
        if "cpu" in q_lower:
            m = _re.search(r"CPU[: ]+(\d+)%", raw, _re.IGNORECASE)
            if m: return f"CPU usage is currently {m.group(1)} percent."
        if "ram" in q_lower or "memory" in q_lower:
            m = _re.search(r"RAM[: ]+(\d+)%", raw, _re.IGNORECASE)
            if m: return f"Memory usage is at {m.group(1)} percent."
        return await asyncio.to_thread(_summarize_with_llm, "system status", query, raw, 3)

    # ── MEMORY AGENT ──────────────────────────────────────────────────────
    if "memory" in agent_name:
        if "✅" in raw: return "Got it, I'll remember that for you."
        return await asyncio.to_thread(_summarize_with_llm, "memory note", query, raw, 3)

    # ── GENERAL AGENT (Already conversational) ────────────────────────────
    if "general" in agent_name:
        return raw

    # ── WEATHER / SEARCH / FALLBACK — Natural summary ─────────────────────
    return await asyncio.to_thread(_summarize_with_llm, "assistant response", query, raw, 4)


@app.post("/agent/execute")
async def agent_execute(request: Request, command: str = Form(...), session: Session = Depends(get_db)):
    wants_stream = "text/event-stream" in (request.headers.get("accept") or "")

    async def events():
        async for ev in _agent_execute_events(command, session):
            yield ev

    if wants_stream:
        return StreamingResponse(events(), media_type="text/event-stream")

    final = {"status": "success", "message": "Command executed", "logs": []}
    async for ev in _agent_execute_events(command, session, raw=True):
        if ev.get("event") == "result":
            final["logs"].append(ev.get("message", ""))
        elif ev.get("event") == "error":
            return {"status": "error", "message": ev.get("message", "Error"), "logs": final["logs"]}
        elif ev.get("event") == "confirmation":
            return {"status": "needs_confirmation", "message": "Email requires confirmation",
                    "pending": ev.get("pending"), "logs": final["logs"]}
    return final


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _emit(payload: dict, raw: bool):
    return payload if raw else _sse(payload)


def _macro_name(text: str, prefixes: list[str]) -> str:
    q = text.strip().lower()
    for p in prefixes:
        if q.startswith(p):
            return q[len(p):].strip().strip('"\'')
    return ""


def _undo_steps(last: dict | None) -> list[dict]:
    if not last:
        return []
    steps = (last.get("plan") or {}).get("steps", [])
    if any(s.get("action") in ("OPEN_APP", "OPEN_URL") for s in steps):
        return [{"action": "PRESS", "keys": ["alt", "f4"]}]
    return []


async def _agent_execute_events(command: str, session: Session, raw: bool = False):
    global _macro_recording
    try:
        from router import route_intent
        from executor import execute_step
        from state_store import add_command, update_command, get_recent_commands, get_last_command, save_macro, \
            get_macro, list_macros

        original_query = command.strip().rstrip(".?!")
        if not original_query:
            yield await _emit({"event": "error", "message": "Empty command"}, raw)
            return

        yield await _emit({"event": "queued", "message": "Queued"}, raw)

        # Acquire the lock with a 15s timeout — prevents hanging if a previous command crashed
        # CRASH-1: use lock_acquired flag so the finally block never releases a lock we don't own
        lock_acquired = False
        try:
            await asyncio.wait_for(_command_lock.acquire(), timeout=15.0)
            lock_acquired = True
        except asyncio.TimeoutError:
            yield await _emit({"event": "error",
                "message": "WinVoice is busy. Please wait a moment and try again."}, raw)
            return

        try:
            yield await _emit({"event": "progress", "message": "Starting"}, raw)
            lower = original_query.lower()

            if lower in ("repeat that", "repeat last command", "do that again"):
                last = get_last_command(exclude=original_query)
                if not last:
                    yield await _emit({"event": "error", "message": "No previous command to repeat."}, raw)
                    return
                original_query = last["command"]
                lower = original_query.lower()
                yield await _emit({"event": "progress", "message": f"Repeating: {original_query}"}, raw)

            if lower in ("undo that", "undo last command", "undo the last command"):
                last = get_last_command(exclude=command)
                steps = _undo_steps(last)
                if not steps:
                    yield await _emit(
                        {"event": "result", "message": "I do not have a safe undo action for the last command."}, raw)
                    return
                plan = {"steps": steps}
                command_id = add_command(command, plan, "running")
                for step in steps:
                    await asyncio.to_thread(execute_step, step)
                    yield await _emit({"event": "result", "message": "Undo step completed."}, raw)
                update_command(command_id, plan, "success")
                return

            name = _macro_name(lower, ["record a macro called ", "record macro called ", "start recording macro "])
            if name:
                _macro_recording = {"name": name, "steps": []}
                yield await _emit(
                    {"event": "result", "message": f"Recording macro '{name}'. Say 'stop recording macro' when done."},
                    raw)
                return

            if lower in ("stop recording macro", "stop macro recording", "save macro"):
                if not _macro_recording.get("name"):
                    yield await _emit({"event": "error", "message": "No macro is currently recording."}, raw)
                    return
                save_macro(_macro_recording["name"], _macro_recording["steps"])
                count = len(_macro_recording["steps"])
                macro_name = _macro_recording["name"]
                _macro_recording = {"name": None, "steps": []}
                yield await _emit({"event": "result", "message": f"Saved macro '{macro_name}' with {count} step(s)."},
                                  raw)
                return

            if lower in ("list macros", "show macros", "show my macros"):
                macros = list_macros()
                msg = "No macros saved yet." if not macros else "Saved macros:\n" + "\n".join(
                    f"- {m['name']}" for m in macros)
                yield await _emit({"event": "result", "message": msg}, raw)
                return

            macro_to_run = _macro_name(lower, ["run the macro ", "run macro ", "execute macro ", "run the ", "run "])
            if macro_to_run.endswith(" macro"):
                macro_to_run = macro_to_run[:-6].strip()
            
            # If the user explicitly asked to run a macro but we couldn't find it
            is_explicit_macro = lower.startswith("run macro") or lower.startswith("run the macro") or lower.startswith("execute macro")
            macro = get_macro(macro_to_run) if macro_to_run else None
            
            if macro:
                plan = {"steps": macro["steps"]}
                command_id = add_command(original_query, plan, "running")
                steps = _sanitize(plan["steps"])
                yield await _emit(
                    {"event": "progress", "message": f"Running macro '{macro['name']}' ({len(steps)} steps)"}, raw)
            elif is_explicit_macro:
                yield await _emit({"event": "error", "message": f"I couldn't find a saved macro named '{macro_to_run}'."}, raw)
                return
            else:
                query = original_query
                if os.path.exists(CURRENT_USER_FILE):
                    try:
                        with open(CURRENT_USER_FILE, "r", encoding="utf-8") as f:
                            cur = json.load(f)
                        user_email = cur.get("email")
                        if user_email:
                            from sqlalchemy import func
                            clean_q = query.strip().rstrip(".!?,;:")
                            match = session.query(db.Shortcut).filter(
                                func.lower(db.Shortcut.owner_email) == user_email.strip().lower(),
                                func.lower(db.Shortcut.trigger).in_([query.strip().lower(), clean_q.lower()]),
                            ).first()
                            if match:
                                query = match.action
                                yield await _emit({"event": "progress", "message": f"Shortcut expanded: {query}"}, raw)
                    except Exception as e:
                        print(f"[Shortcut Check Error] {e}")

                prefs = _read_preferences()
                context_len = int(prefs.get("context_length", 5))
                context = [x["command"] for x in reversed(get_recent_commands(context_len))]

                yield await _emit({"event": "progress", "message": "Routing command"}, raw)

                # Run memory recall and routing IN PARALLEL — saves ~500ms
                # Memory recall is fire-and-forget; routing starts immediately
                # Memory is only used by the general agent, NOT injected into router context
                # (injecting memories into router was causing garbled responses)
                def _recall_lazy(q_text):
                    import memory_store as _ms
                    return _ms.recall(q_text)

                memory_task = asyncio.create_task(
                    asyncio.to_thread(_recall_lazy, query.lower())
                )
                
                plan = await asyncio.to_thread(route_intent, query.lower(), context)
                # Now get memories (likely already done while routing ran)
                try:
                    memories = await asyncio.wait_for(memory_task, timeout=1.0)
                except Exception:
                    memories = []
                if not plan:
                    yield await _emit({"event": "error", "message": "I didn't understand that command."}, raw)
                    return
                if "steps" not in plan:
                    # Robust recovery for small local LLMs or single-action router outputs
                    if "action" in plan and isinstance(plan["action"], str):
                        plan = {"steps": [dict(plan)]}
                    elif "action" in plan and isinstance(plan["action"], list):
                        recovered_steps = []
                        actions_list = plan["action"]
                        contexts_list = plan.get("context_from_step", [])
                        
                        for i, act in enumerate(actions_list):
                            # Handle case where model outputs 'type' instead of 'action'
                            if "type" in act and "action" not in act:
                                act["action"] = act.pop("type")
                                
                            # Re-attach context if model put it in a parallel array
                            if isinstance(contexts_list, list):
                                for ctx in contexts_list:
                                    if isinstance(ctx, dict) and ctx.get("step") == (i + 1):
                                        # Handle either it putting it as 'context_from_step' inside the dict, or we just use 'step'
                                        # Or if it's a completely messy schema, try to map it safely
                                        pass
                                    elif isinstance(ctx, dict) and ctx.get("task_type") == act.get("action"):
                                         act["context_from_step"] = ctx.get("context_from_step", ctx.get("step", []))

                            recovered_steps.append(act)
                        plan["steps"] = recovered_steps
                    else:
                        yield await _emit({"event": "error", "message": "I didn't understand that command."}, raw)
                        return

                steps = _sanitize(plan["steps"])
                plan = {"steps": steps}
                command_id = add_command(original_query, plan, "running")

                # --- AUTO-MEMORY TRIGGER ---
                try:
                    from memory_agent import trigger_auto_memory
                    trigger_auto_memory(original_query)
                except Exception as e:
                    print(f"Auto-memory trigger failed: {e}")

                if _macro_recording.get("name"):
                    _macro_recording["steps"].extend(steps)
                    yield await _emit({"event": "progress",
                                       "message": f"Added {len(steps)} step(s) to macro '{_macro_recording['name']}'"},
                                      raw)

            agents = _get_agents()
            pending_confirmation_payload = None  # Bug 5 fix: collect confirmations without halting
            step_results = {}  # Cross-agent pipeline: store results keyed by step index
            prefs = _read_preferences()
            tts_enabled = prefs.get("tts_enabled", True)
            
            # Find all steps whose output is consumed by a later step
            consumed_steps = set()
            for s in steps:
                ctx = s.get("context_from_step")
                if ctx is None:
                    continue
                if isinstance(ctx, int):
                    consumed_steps.add(ctx)
                elif isinstance(ctx, list):
                    for c in ctx:
                        if isinstance(c, int):
                            consumed_steps.add(c)


            for i, step in enumerate(steps, start=1):
                action = step.get("action", "")
                yield await _emit({"event": "step", "index": i, "total": len(steps), "action": action,
                                   "message": f"[{i}/{len(steps)}] {action}"}, raw)

                # Fetch query representing user input for TTS context
                q = step.get("query", original_query)

                if action in AGENT_MAP:
                    agent_key = AGENT_MAP[action]
                    if action in GOOGLE_REQUIRED and not _load_session():
                        update_command(command_id, plan, "error")
                        yield await _emit({"event": "error",
                                           "message": "Google not connected. Go to Connections and connect Google."},
                                          raw)
                        return
                    agent = agents.get(agent_key)
                    if not agent:
                        yield await _emit({"event": "result", "message": f"{agent_key} agent unavailable"}, raw)
                        continue

                    # Inject memories into agents that frequently require personal context to resolve names/preferences
                    # We inject just the raw facts to avoid confusing the local LLMs
                    if agent_key in ["general", "gmail", "whatsapp", "calendar", "tasks", "docs"] and memories:
                        mem_facts = "; ".join(memories[:3])  # max 3 memories, most relevant first
                        q = f"[User Context (Use this to resolve names/preferences if needed): {mem_facts}]\n{q}"

                    # ── Cross-agent pipeline: inject context from a previous step ──
                    ctx_step = step.get("context_from_step")
                    if ctx_step is not None:
                        ctx_list = ctx_step if isinstance(ctx_step, list) else [ctx_step]
                        ctx_data_combined = []
                        valid_sources = []
                        for c in ctx_list:
                            if isinstance(c, int) and c in step_results:
                                data = step_results[c]
                                if data and len(str(data)) > 5:
                                    ctx_data_combined.append(f"--- DATA FROM STEP {c} ---\n{data}")
                                    valid_sources.append(str(c))
                        
                        if ctx_data_combined:
                            q = (
                                f"[CONTEXT DATA FROM PREVIOUS STEPS — use this data to complete the task below]\n"
                                f"{chr(10).join(ctx_data_combined)}\n\n"
                                f"[TASK]\n{q}"
                            )
                            sources_str = ", ".join(valid_sources)
                            yield await _emit(
                                {"event": "progress", "message": f"Piping data from step(s) {sources_str} → step {i}"}, raw)

                    loop = asyncio.get_running_loop()
                    progress_queue = asyncio.Queue()

                    def status_callback(msg):
                        loop.call_soon_threadsafe(progress_queue.put_nowait, {"event": "progress", "message": msg})

                    # Run agent in background thread, while polling the progress queue
                    agent_task = asyncio.create_task(asyncio.to_thread(agent.run, q, status_callback))
                    
                    while not agent_task.done():
                        try:
                            ev = await asyncio.wait_for(progress_queue.get(), timeout=0.1)
                            yield await _emit(ev, raw)
                        except asyncio.TimeoutError:
                            continue

                    res = agent_task.result()
                    
                    # Yield any remaining progress events
                    while not progress_queue.empty():
                        ev = progress_queue.get_nowait()
                        yield await _emit(ev, raw)

                    if isinstance(res, dict) and res.get("pending_confirmation"):
                        ptype = res.get("type")
                        res["tts"] = tts_enabled  # Pass TTS state to frontend
                        if ptype in ("send", "schedule_send") and prefs.get("ask_before_send_email", True):
                            pending_confirmation_payload = res
                            update_command(command_id, plan, "needs_confirmation")
                            if tts_enabled:
                                import tts
                                tts.speak("Email drafted. Please review it on the screen before sending.")
                            yield await _emit({"event": "result", "message": "📧 Email queued — awaiting your confirmation."}, raw)
                            step_results[i] = "Email pending confirmation"
                            continue
                        elif ptype == "whatsapp_send":
                            pending_confirmation_payload = res
                            update_command(command_id, plan, "needs_confirmation")
                            if tts_enabled:
                                import tts
                                tts.speak("WhatsApp drafted. Please confirm on screen.")
                            yield await _emit({"event": "result", "message": "💬 WhatsApp queued — awaiting your confirmation."}, raw)
                            step_results[i] = "WhatsApp pending confirmation"
                            continue
                        elif ptype in ("archive_email", "delete_email") and prefs.get("ask_before_deleting_emails", True):
                            pending_confirmation_payload = res
                            update_command(command_id, plan, "needs_confirmation")
                            if tts_enabled:
                                import tts
                                act_str = "archiving" if ptype == "archive_email" else "deleting"
                                tts.speak(f"Please review the email on screen before {act_str}.")
                            yield await _emit({"event": "result", "message": f"⏳ Pending {ptype.replace('_email', '')} confirmation."}, raw)
                            step_results[i] = f"{ptype} pending confirmation"
                            continue
                        elif ptype in ("delete_event", "complete_task", "delete_row", "clear_sheet_range"):
                            pending_confirmation_payload = res
                            update_command(command_id, plan, "needs_confirmation")
                            if tts_enabled:
                                import tts
                                act_str = ptype.replace("_", " ")
                                tts.speak(f"Please review the action on screen before proceeding.")
                            yield await _emit({"event": "result", "message": f"⏳ Pending confirmation for {ptype.replace('_', ' ')}."}, raw)
                            step_results[i] = f"{ptype} pending confirmation"
                            continue
                            
                        # If confirmation is disabled, execute immediately
                        if ptype in ("send", "schedule_send"):
                            agent_obj = agents.get("gmail")
                            res = await asyncio.to_thread(agent_obj.execute_pending, res) if agent_obj else "Gmail agent unavailable"
                        elif ptype in ("archive_email", "delete_email"):
                            from tools import modify_labels, trash_email
                            session = _load_session()
                            try:
                                if ptype == "archive_email":
                                    modify_labels(session, res["message_id"], remove_labels=["INBOX"])
                                    res = f"✅ Email archived: {res['subject']}"
                                else:
                                    trash_email(session, res["message_id"])
                                    res = f"✅ Email deleted: {res['subject']}"
                            except Exception as _e:
                                res = f"❌ Failed: {_e}"

                    # Store result for potential use by later steps
                    step_results[i] = str(res) if res else ""

                    # If this step was a file search for a downstream sending task and failed, abort pipeline cleanly
                    if action == "FILES_TASK" and i in consumed_steps and ("❌" in str(res) or "Could not find" in str(res)):
                        update_command(command_id, plan, "error")
                        yield await _emit({"event": "error", "message": str(res)}, raw)
                        return

                    # Skip UI output and TTS if this step's output is strictly meant for a subsequent step
                    if i in consumed_steps:
                        continue

                    # 1. Natural-language summary for read/list results (inbox, calendar, tasks)
                    do_sum, domain_lbl, sum_icon = _should_summarize_read(agent_key, str(res))
                    if do_sum:
                        summary_text = await asyncio.to_thread(
                            _summarize_with_llm, domain_lbl, q, str(res), 6
                        )
                        display_msg = f"{sum_icon} {summary_text}" if summary_text else str(res)
                        yield await _emit({"event": "result", "message": display_msg}, raw)
                        if tts_enabled and summary_text:
                            import tts
                            tts.speak(summary_text)
                    else:
                        # 1. INSTANT UI UPDATE: Send result to screen
                        yield await _emit({"event": "result", "message": str(res)}, raw)

                        # 2. SMART TTS VOICE: Generate and speak the humanized response
                        if tts_enabled:
                            voice_out = await generate_smart_voice_response(agent_key, step.get('action', ''), q, str(res))
                            import tts
                            if hasattr(voice_out, '__iter__') and not isinstance(voice_out, str):
                                tts.speak_stream(voice_out)
                            else:
                                tts.speak(voice_out)

                else:
                    if step.get("action") == "INPUT_REPLAY":
                        # Real input macro replay
                        try:
                            from macro_recorder import replay
                            events = step.get("events", [])
                            result = await asyncio.to_thread(replay, events)
                            step_results[i] = str(result)
                            yield await _emit({"event": "result", "message": result}, raw)
                        except Exception as rpe:
                            step_results[i] = f"Replay error: {rpe}"
                            yield await _emit({"event": "result", "message": f"Replay error: {rpe}"}, raw)
                    else:
                        await asyncio.to_thread(execute_step, step)
                        step_results[i] = "Done"
                        yield await _emit({"event": "result", "message": "Done"}, raw)

                        if tts_enabled:
                            voice_out = await generate_smart_voice_response("system", step.get("action", ""), q, "Done")
                            import tts
                            if hasattr(voice_out, '__iter__') and not isinstance(voice_out, str):
                                tts.speak_stream(voice_out)
                            else:
                                tts.speak(voice_out)

            # Bug 5 fix: after all steps are done, emit the confirmation if one is pending
            if pending_confirmation_payload:
                yield await _emit({"event": "confirmation", "message": "Email requires confirmation",
                                   "pending": pending_confirmation_payload}, raw)
            else:
                update_command(command_id, plan, "success")
                yield await _emit({"event": "done", "message": "Command executed"}, raw)

        except Exception as _inner_e:
            traceback.print_exc()
            yield await _emit({"event": "error", "message": str(_inner_e)}, raw)
        finally:
            # CRASH-1: only release if WE acquired the lock (lock_acquired flag)
            if lock_acquired:
                _command_lock.release()

    except Exception as e:
        traceback.print_exc()
        prefs = _read_preferences()
        if prefs.get("tts_enabled", True):
            import tts
            tts.speak("Sorry, an unexpected error occurred during execution.")
        yield await _emit({"event": "error", "message": str(e)}, raw)


@app.get("/macros")
async def macros_list():
    from state_store import list_macros
    return {"status": "success", "macros": list_macros()}


@app.get("/command-history")
async def command_history():
    from state_store import get_recent_commands
    return {"status": "success", "commands": get_recent_commands(20)}


@app.get("/timers")
async def get_active_timers():
    """Returns all active timers with remaining seconds for the dashboard widget."""
    try:
        from timer_agent import _timers, _timer_lock
        import time as _time
        from datetime import datetime as _dt
        result = []
        with _timer_lock:
            for entry in list(_timers):
                try:
                    elapsed = (_dt.now() - entry["started_at"]).total_seconds()
                    remaining = max(0, entry["duration"] - int(elapsed))
                    result.append({
                        "id": entry.get("id", 0),
                        "label": entry.get("label", "Timer"),
                        "type": entry.get("type", "timer"),
                        "duration": entry.get("duration", 0),
                        "duration_text": entry.get("duration_text", ""),
                        "remaining": remaining,
                    })
                except Exception:
                    pass
        return {"status": "success", "timers": result}
    except Exception as e:
        return {"status": "success", "timers": []}


# ═══════════════════════════════════════════════════════════════════════
# AUDIO LEVEL — for live waveform animation in frontend
# ═══════════════════════════════════════════════════════════════════════

@app.get("/audio/level")
async def audio_level():
    """Returns current microphone input level 0.0–1.0 for waveform animation."""
    try:
        import voice
        return {"level": voice.get_audio_level(), "listening": voice.is_listening()}
    except Exception:
        return {"level": 0.0, "listening": False}


# ═══════════════════════════════════════════════════════════════════════
# SCHEDULED EMAILS — list and delete
# ═══════════════════════════════════════════════════════════════════════

@app.get("/scheduled-emails")
async def get_scheduled_emails():
    try:
        from state_store import list_scheduled_emails
        emails = list_scheduled_emails(50)
        # Format send_at as human-readable
        import datetime as _dt
        for em in emails:
            try:
                em["send_at_str"] = _dt.datetime.fromtimestamp(em["send_at"]).strftime("%b %d, %I:%M %p")
            except Exception:
                em["send_at_str"] = "Unknown"
        return {"status": "success", "emails": emails}
    except Exception as e:
        return {"status": "error", "message": str(e), "emails": []}


@app.post("/scheduled-emails/delete")
async def delete_scheduled_email(request: Request):
    try:
        body = await request.json()
        email_id = int(body.get("id", 0))
        from state_store import _connect, _LOCK
        with _LOCK, _connect() as conn:
            conn.execute("DELETE FROM scheduled_emails WHERE id=? AND status='pending'", (email_id,))
            conn.commit()
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# MACRO RECORDING — real input capture via pynput
# ═══════════════════════════════════════════════════════════════════════

_input_macro_recording_name: str | None = None
_macro_ui_instance = None  # holds the MacroRecorderUI so stop can close it
_macro_stop_lock = threading.Lock()  # prevents double-stop races
_macro_already_saved: bool = False  # prevents sequential double-save (Ctrl+Q then Stop button)


@app.post("/macros/start-recording")
async def macro_start_recording(request: Request):
    global _input_macro_recording_name, _macro_ui_instance
    try:
        body = await request.json()
        name = (body.get("name") or "").strip()
        if not name:
            return {"status": "error", "message": "Macro name is required"}

        from macro_recorder import start_recording, register_stop_hotkey_callback
        msg = start_recording()
        if isinstance(msg, str) and msg.startswith("❌"):
            return {"status": "error", "message": msg}
        _input_macro_recording_name = name

        # Ctrl+Q inside pynput → call stop endpoint (same as clicking Stop)
        def _ctrl_q_stop():
            try:
                import requests as _req
                _req.post(f"http://{APP_HOST}:{APP_PORT}/macros/stop-recording", timeout=5)
            except Exception:
                pass

        register_stop_hotkey_callback(_ctrl_q_stop)

        # Launch UI — on_stop just calls the stop endpoint (idempotent)
        def _launch_ui():
            global _macro_ui_instance
            try:
                from macro_ui import MacroRecorderUI
                def _on_ui_stop():
                    try:
                        import requests as _req
                        _req.post(f"http://{APP_HOST}:{APP_PORT}/macros/stop-recording", timeout=5)
                    except Exception:
                        pass

                ui = MacroRecorderUI(on_stop_callback=_on_ui_stop)
                _macro_ui_instance = ui
                ui.show()
                if ui.window:
                    ui.window.mainloop()
            except Exception as e:
                print(f"[Macro UI] Failed: {e}")
            finally:
                _macro_ui_instance = None

        threading.Thread(target=_launch_ui, daemon=True).start()
        return {"status": "success", "message": msg}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/macros/stop-recording")
async def macro_stop_recording():
    global _input_macro_recording_name, _macro_ui_instance, _macro_already_saved

    # Close UI first regardless (idempotent)
    ui = _macro_ui_instance
    if ui:
        try:
            ui.close_from_outside()
        except Exception:
            pass
        _macro_ui_instance = None

    # If already saved by a previous call (e.g. Ctrl+Q saved, then Stop button fires)
    if _macro_already_saved:
        _macro_already_saved = False
        return {"status": "success", "message": "Already saved."}

    # Prevent truly simultaneous calls
    if not _macro_stop_lock.acquire(blocking=False):
        return {"status": "success", "message": "Already stopping."}

    try:
        from macro_recorder import stop_recording, get_summary, is_recording
        from state_store import save_macro

        events, msg = stop_recording()
        name = _input_macro_recording_name or "untitled"
        _input_macro_recording_name = None

        if not events:
            return {"status": "error", "message": "No events recorded."}

        steps = [{"action": "INPUT_REPLAY", "events": events}]
        save_macro(name, steps)
        _macro_already_saved = True  # mark saved — next call will skip
        summary = get_summary(events)
        return {"status": "success", "message": f"✅ Macro '{name}' saved — {summary}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        try:
            _macro_stop_lock.release()
        except Exception:
            pass

        # MED-15: cancel any previous reset task before creating a new one (task leak fix)
        async def _reset_saved():
            import asyncio
            await asyncio.sleep(3)
            global _macro_already_saved
            _macro_already_saved = False

        global _reset_saved_task
        if _reset_saved_task and not _reset_saved_task.done():
            _reset_saved_task.cancel()
        _reset_saved_task = asyncio.create_task(_reset_saved())


@app.get("/macros/recording-status")
async def macro_recording_status():
    try:
        from macro_recorder import is_recording
        return {"recording": is_recording(), "name": _input_macro_recording_name}
    except Exception:
        return {"recording": False, "name": None}


@app.delete("/macros/{name}")
async def macro_delete(name: str):
    try:
        from state_store import delete_macro
        deleted = delete_macro(name)
        return {"status": "success" if deleted else "error",
                "message": "Deleted" if deleted else "Macro not found"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# SPOTIFY WIDGET CONTROL
# ═══════════════════════════════════════════════════════════════════════

@app.post("/spotify/control")
async def spotify_control(action: str = Form(...)):
    try:
        from spotify_agent import SpotifyAgent, _get_spotify
        sp, err = _get_spotify()  # Get the authenticated client directly
        if err: return {"status": "error", "message": err}

        agent = SpotifyAgent()
        # Direct API calls - NO OLLAMA HERE
        if action == "prev":
            out = agent._prev(sp)
        elif action == "next":
            out = agent._next(sp)
        elif action == "toggle":
            out = agent._toggle(sp)
        else:
            return {"status": "error", "message": "Unknown action"}

        return {"status": "success", "message": out}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# SPEECH — voice input/output
# ═══════════════════════════════════════════════════════════════════════

@app.post("/speech-to-text")
async def speech_to_text():
    """
    Runs voice.listen() in a thread executor so the FastAPI event loop
    stays free — this is the fix for /speech/stop being queued and firing
    immediately after /speech-to-text starts.
    """
    import voice
    _trigger_ollama_warmup()
    try:
        loop = asyncio.get_event_loop()
        text = await loop.run_in_executor(None, voice.listen)
        if text and text.strip():
            return {"status": "success", "text": text.strip()}
        return {"status": "error", "message": "No speech detected. Please try again."}
    except Exception as e:
        return {"status": "error", "message": f"Speech error: {e}"}


@app.post("/speech/stop")
async def speech_stop():
    try:
        import voice
        voice.force_stop_listening()
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/speech/status")
async def speech_status():
    """Let the frontend poll whether a listen session is active."""
    try:
        import voice
        return {"listening": voice.is_listening()}
    except Exception:
        return {"listening": False}


@app.get("/dashboard/snapshot")
async def dashboard_snapshot():
    data = {
        "weather": "Unavailable",
        "spotify": "Not connected",
        "system": "Unavailable",
    }

    # System
    try:
        import psutil
        parts = []
        bat = psutil.sensors_battery()
        if bat:
            status = "🔌 Charging" if bat.power_plugged else "🔋 On Battery"
            parts.append(f"🔋 Battery: {round(bat.percent)}% — {status}")
        cpu_pct = psutil.cpu_percent(interval=0.5)
        parts.append(f"⚙️ CPU: {cpu_pct}%")
        vm = psutil.virtual_memory()
        parts.append(f"💾 RAM: {vm.percent}% ({vm.used / 1024 ** 3:.1f}/{vm.total / 1024 ** 3:.1f} GB)")
        data["system"] = "\n".join(parts)
    except Exception as e:
        data["system"] = f"System unavailable: {e}"

    # Weather
    try:
        import requests as req
        geo = req.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": "Hyderabad", "count": 1, "language": "en", "format": "json"},
            timeout=5,
        ).json().get("results", [])
        if geo:
            lat, lon = geo[0]["latitude"], geo[0]["longitude"]
            w = req.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat, "longitude": lon,
                    "current": "temperature_2m,apparent_temperature,weather_code,relative_humidity_2m,wind_speed_10m",
                    "timezone": "auto",
                },
                timeout=5,
            ).json().get("current", {})
            temp = round(w.get("temperature_2m", 0))
            feels = round(w.get("apparent_temperature", 0))
            humidity = w.get("relative_humidity_2m", 0)
            wind = round(w.get("wind_speed_10m", 0))
            data["weather"] = f"🌡️ {temp}°C (feels {feels}°C)\n💧 Humidity: {humidity}%\n💨 Wind: {wind} km/h"
    except Exception as e:
        data["weather"] = f"Weather unavailable: {e}"

    # Spotify
    try:
        from spotify_agent import _get_spotify
        sp, err = _get_spotify()
        if err:
            data["spotify"] = err
        else:
            curr = sp.current_playback()
            if curr and curr.get("item"):
                item = curr["item"]
                name = item["name"]
                artists = ", ".join(a["name"] for a in item["artists"])
                state = "▶️" if curr.get("is_playing") else "⏸️"
                data["spotify"] = f"{state} {name}\nby {artists}"
            else:
                data["spotify"] = "🎵 Nothing playing"
    except Exception as e:
        data["spotify"] = f"Spotify unavailable: {e}"

    return {"status": "success", "data": data}


@app.get("/dashboard/rich")
async def dashboard_rich():
    import psutil
    import os
    import json

    current_time = time.time()

    # 1. ALWAYS REFRESH "FAST" DATA (Local System Stats)
    # This part runs every 3 seconds and is near-instant
    try:
        bat = psutil.sensors_battery()
        cpu = psutil.cpu_percent(interval=None)  # interval=None is faster than 0.4
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(_disk_path)

        system_data = {
            "cpu": cpu,
            "ram_pct": vm.percent,
            "ram_used_gb": round(vm.used / 1024 ** 3, 1),
            "ram_total_gb": round(vm.total / 1024 ** 3, 1),
            "disk_pct": round(disk.percent),
            "disk_used_gb": round(disk.used / 1024 ** 3, 1),
            "disk_total_gb": round(disk.total / 1024 ** 3, 1),
            "battery_pct": round(bat.percent) if bat else None,
            "charging": bat.power_plugged if bat else None
        }
    except Exception as e:
        system_data = {"error": str(e)}

    # 2. ONLY REFRESH "SLOW" DATA EVERY 300 SECONDS (Google/Weather)
    # PERF-3: guard the slow-data update block with an async lock to prevent race conditions
    if current_time - _db_cache["last_update"] > 300:
        async with _rich_update_lock:
            if current_time - _db_cache["last_update"] > 300:
                slow_update = {
                    "emails": list(_db_cache["slow_data"].get("emails", [])),
                    "events": list(_db_cache["slow_data"].get("events", [])),
                    "weather": _db_cache["slow_data"].get("weather", {})
                }

                # --- Full Weather Logic (wttr.in) ---
                try:
                    import requests as req
                    w = req.get("https://wttr.in/Hyderabad?format=j1", timeout=5).json()
                    cur = w.get("current_condition", [{}])[0]
                    daily = w.get("weather", [{}])[0]

                    def wttr_icon(desc):
                        d = desc.lower()
                        if "sun" in d or "clear" in d: return "☀️"
                        if "cloud" in d or "overcast" in d: return "☁️"
                        if "fog" in d or "mist" in d or "haze" in d: return "🌫️"
                        if "rain" in d or "drizzle" in d: return "🌧️"
                        if "snow" in d or "ice" in d: return "❄️"
                        if "thunder" in d or "storm" in d: return "⛈️"
                        if "shower" in d: return "🌦️"
                        return "🌡️"

                    desc_val = cur.get("weatherDesc", [{"value": ""}])[0]["value"]
                    slow_update["weather"] = {
                        "temp": int(cur.get("temp_C", 0)),
                        "feels": int(cur.get("FeelsLikeC", 0)),
                        "humidity": int(cur.get("humidity", 0)),
                        "wind": int(cur.get("windspeedKmph", 0)),
                        "icon": wttr_icon(desc_val),
                        "city": "Hyderabad",
                        "high": int(daily.get("maxtempC", 0)),
                        "low": int(daily.get("mintempC", 0))
                    }
                except Exception as e:
                    print(f"[Dashboard] error: {e}")

                # --- Full Gmail & Calendar Logic ---
                if os.path.exists(SESSION_FILE):
                    try:
                        with open(SESSION_FILE, "r", encoding="utf-8") as f:
                            google_session = json.load(f)
                        from tools import refresh_token_if_needed, _auth_headers, GMAIL_MESSAGES_URL, CALENDAR_EVENTS_URL
                        refresh_token_if_needed(google_session)
                        headers = _auth_headers(google_session)

                        # Emails
                        em_res = req.get(GMAIL_MESSAGES_URL, headers=headers, params={"maxResults": 5, "labelIds": ["INBOX"]},
                                         timeout=5)
                        if em_res.status_code == 200:
                            new_emails = []
                            for msg in em_res.json().get("messages", []):
                                d = req.get(f"{GMAIL_MESSAGES_URL}/{msg['id']}", headers=headers,
                                            params={"format": "metadata", "metadataHeaders": ["Subject", "From", "Date"]},
                                            timeout=4).json()
                                hdrs = d.get("payload", {}).get("headers", [])
                                sender = next((h["value"] for h in hdrs if h["name"] == "From"), "Unknown")
                                date_r = next((h["value"] for h in hdrs if h["name"] == "Date"), "")
                                if "<" in sender: sender = sender.split("<")[0].strip().strip('"')
                                try:
                                    from email.utils import parsedate_to_datetime
                                    date_str = parsedate_to_datetime(date_r).strftime("%b %d, %I:%M %p")
                                except Exception as e:
                                    print(f"[Dashboard] error: {e}")
                                    date_str = date_r[:16]
                                thread_id = d.get("threadId") or msg.get("threadId") or msg["id"]
                                user_email = google_session.get("user", {}).get("email", "") if isinstance(google_session, dict) else ""
                                new_emails.append({
                                    "id": msg["id"],
                                    "thread_id": thread_id,
                                    "user_email": user_email,
                                    "from": sender,
                                    "subject": next((h["value"] for h in hdrs if h["name"] == "Subject"), "No Subject")[:60],
                                    "date": date_str, "unread": "UNREAD" in d.get("labelIds", [])
                                })
                            if new_emails:
                                slow_update["emails"] = new_emails

                        # Calendar
                        import pytz
                        tz = pytz.timezone("Asia/Kolkata")
                        now = dt.datetime.now(tz)
                        cal_res = req.get(CALENDAR_EVENTS_URL, headers=headers, params={"maxResults": 8,
                                                                                        "timeMin": now.replace(hour=0, minute=0,
                                                                                                               second=0).isoformat(),
                                                                                        "timeMax": now.replace(hour=23,
                                                                                                               minute=59,
                                                                                                               second=59).isoformat(),
                                                                                        "singleEvents": "true",
                                                                                        "orderBy": "startTime"}, timeout=5)
                        if cal_res.status_code == 200:
                            for ev in cal_res.json().get("items", []):
                                start = ev.get("start", {})
                                dt_raw = start.get("dateTime", start.get("date", ""))
                                time_str = "All day"
                                if "T" in dt_raw:
                                    time_str = dt.datetime.fromisoformat(dt_raw).strftime("%I:%M %p").lstrip("0")
                                slow_update["events"].append(
                                    {"id": ev.get("id", ""), "title": ev.get("summary", "Untitled")[:50], "time": time_str})
                    except Exception as e:
                        print(f"[Dashboard] error: {e}")

                # Update cache
                _db_cache["slow_data"] = slow_update
                _db_cache["last_update"] = current_time

    # 3. SPOTIFY REFRESH (Medium speed - refreshes every call)
    spotify_data = ""
    try:
        from spotify_agent import _get_spotify
        sp, err = _get_spotify()
        if not err:
            curr = sp.current_playback()
            if curr and curr.get("item"):
                item = curr["item"]
                track_id = item.get("id")
                images = item.get("album", {}).get("images", [])
                img_url = images[0]["url"] if images else None
                
                color = "#f97316"
                if track_id and img_url:
                    if "spotify_colors" not in _db_cache:
                        _db_cache["spotify_colors"] = {}
                    
                    if track_id in _db_cache["spotify_colors"]:
                        color = _db_cache["spotify_colors"][track_id]
                    else:
                        try:
                            import requests, io, colorsys
                            from PIL import Image
                            r = await asyncio.to_thread(requests.get, img_url, timeout=2)
                            if r.status_code == 200:
                                img = Image.open(io.BytesIO(r.content)).convert("RGB")
                                img.thumbnail((50, 50))
                                colors = img.getcolors(50 * 50)
                                if colors:
                                    colors = sorted(colors, key=lambda x: x[0], reverse=True)
                                    best_color = colors[0][1]
                                    best_score = -1
                                    for count, (r_c, g_c, b_c) in colors[:15]:
                                        h, s, v = colorsys.rgb_to_hsv(r_c/255.0, g_c/255.0, b_c/255.0)
                                        score = s * v * (count ** 0.5)
                                        if score > best_score:
                                            best_score = score
                                            best_color = (r_c, g_c, b_c)
                                    r_c, g_c, b_c = best_color
                                    if r_c < 40 and g_c < 40 and b_c < 40:
                                        r_c, g_c, b_c = min(r_c+50, 255), min(g_c+50, 255), min(b_c+50, 255)
                                    color = f"#{r_c:02x}{g_c:02x}{b_c:02x}"
                                _db_cache["spotify_colors"][track_id] = color
                        except Exception as e:
                            pass

                spotify_data = {
                    "track": item["name"],
                    "artist": ", ".join(a["name"] for a in item["artists"]),
                    "playing": curr.get("is_playing", False),
                    "progress": curr.get("progress_ms", 0),
                    "duration": item.get("duration_ms", 0),
                    "color": color
                }
    except Exception as e:
        print(f"[Dashboard] error: {e}")

    # Combine everything
    return {
        "status": "success",
        "data": {
            "system": system_data,
            "spotify": spotify_data,
            "emails": _db_cache["slow_data"]["emails"],
            "events": _db_cache["slow_data"]["events"],
            "weather": _db_cache["slow_data"]["weather"],
            "google_connected": os.path.exists(SESSION_FILE),
            "google_email": _load_session().get("user", {}).get("email", "") if _load_session() else ""
        }
    }


# ═══════════════════════════════════════════════════════════════════════
# VOICE AUTHENTICATION (SPEAKER VERIFICATION)
# ═══════════════════════════════════════════════════════════════════════

@app.get("/voice-auth/status")
async def voice_auth_status():
    import voice_auth
    return {
        "model_ready": voice_auth.is_model_ready(),
        "enrolled": voice_auth.is_enrolled(),
        "wake_word_enabled": voice_auth.is_wake_word_enabled(),
        "voice_id_enabled": voice_auth.is_voice_id_enabled(),
        "listener_active": voice_auth.is_listener_active(),
    }


@app.post("/voice-auth/toggle")
async def voice_auth_toggle(request: Request):
    import voice_auth
    try:
        body = await request.json()
    except Exception:
        body = {}

    if "wake_word_enabled" in body or "voice_id_enabled" in body:
        want_wake = bool(body.get("wake_word_enabled", voice_auth.is_wake_word_enabled()))
        want_vid  = bool(body.get("voice_id_enabled", False)) if want_wake else False
    else:
        want_vid  = bool(body.get("enabled", False))
        want_wake = True

    if want_wake and want_vid and not voice_auth.is_enrolled():
        return {
            "status": "needs_enrollment",
            "enrolled": False,
            "wake_word_enabled": voice_auth.is_wake_word_enabled(),
            "voice_id_enabled": False,
            "message": "Record 3 samples to wake only when you say Hey WinVoice (Beta).",
        }

    actual_vid  = voice_auth.set_voice_id_enabled(want_vid)
    actual_wake = voice_auth.set_wake_word_enabled(want_wake)
    return {
        "status": "success",
        "enrolled": voice_auth.is_enrolled(),
        "wake_word_enabled": actual_wake,
        "voice_id_enabled": actual_vid if actual_wake else False,
    }


@app.post("/voice/enroll/start")
async def voice_enroll_start():
    import voice_auth
    voice_auth.clear_pending_enrollment()
    return {"status": "success"}


@app.post("/voice/enroll/record")
async def voice_enroll_record():
    import voice_auth
    import asyncio
    try:
        # Pushed to thread so FastAPI doesn't block for 3 seconds
        await asyncio.to_thread(voice_auth.record_sample, 3.0)
        return {"status": "success", "samples_collected": len(voice_auth.temp_enroll_wavs)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/voice/enroll/commit")
async def voice_enroll_commit():
    import voice_auth
    import asyncio
    try:
        success = await asyncio.to_thread(voice_auth.commit_enrollment)
        if success:
            voice_auth.set_voice_id_enabled(True)
            voice_auth.set_wake_word_enabled(True)
            return {
                "status": "success",
                "message": "Voice profile saved!",
                "enrolled": True,
                "wake_word_enabled": True,
                "voice_id_enabled": True,
            }
        return {"status": "error", "message": "Failed to save profile. Did you record samples?"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/voice/enroll/delete")
async def voice_enroll_delete():
    import voice_auth
    voice_auth.delete_enrollment()
    return {"status": "success", "message": "Voice profile deleted.", "enrolled": False, "voice_id_enabled": False}


@app.post("/voice/enroll/cancel")
async def voice_enroll_cancel():
    import voice_auth
    voice_auth.temp_enroll_wavs.clear()
    voice_auth.is_enrolling = False
    return {"status": "success"}


# ═══════════════════════════════════════════════════════════════════════
# LONG-TERM MEMORY (RAG) ROUTES
# ═══════════════════════════════════════════════════════════════════════

@app.get("/memory/all")
async def memory_all():
    import memory_store
    import asyncio
    try:
        mems = await asyncio.to_thread(memory_store.get_all_memories)
        return {"status": "success", "memories": mems}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.delete("/memory/{mem_id}")
async def memory_delete(mem_id: str):
    import memory_store
    import asyncio
    try:
        success = await asyncio.to_thread(memory_store.delete_memory, mem_id)
        if success:
            return {"status": "success"}
        return {"status": "error", "message": "Failed to delete"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

_notifications = []

@app.post("/notify")
async def add_notification(req: Request):
    data = await req.json()
    _notifications.append(data)
    if _notif_event:
        _notif_event.set()
    return {"status": "success"}

@app.get("/notifications")
async def get_notifications():
    global _notifications
    if not _notifications:
        return {"notifications": []}
    n = list(_notifications)
    _notifications.clear()
    return {"notifications": n}

@app.get("/notifications/stream")
async def notifications_stream():
    async def generate():
        # Flush any queued notifications immediately on connect
        if _notifications:
            n = list(_notifications)
            _notifications.clear()
            yield f"data: {json.dumps({'notifications': n})}\n\n".encode("utf-8")
        while True:
            if _notif_event:
                await _notif_event.wait()
                _notif_event.clear()
            else:
                await asyncio.sleep(5)
            if _notifications:
                n = list(_notifications)
                _notifications.clear()
                yield f"data: {json.dumps({'notifications': n})}\n\n".encode("utf-8")

    return StreamingResponse(generate(), media_type="text/event-stream")

@app.get("/auth/config")
async def get_oauth_config():
    return {
        "google_configured": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
        "spotify_configured": bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET),
    }


@app.post("/auth/config")
async def save_oauth_config(req: Request):
    global GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET
    data = await req.json()
    env_path = os.path.join(BASE_DIR, ".env")

    existing = {}
    if os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s and not s.startswith("#") and "=" in s:
                        k, v = s.split("=", 1)
                        existing[k.strip()] = v.strip()
        except Exception:
            pass

    updates = {
        "GOOGLE_CLIENT_ID": str(data.get("google_client_id", "")).strip(),
        "GOOGLE_CLIENT_SECRET": str(data.get("google_client_secret", "")).strip(),
        "SPOTIFY_CLIENT_ID": str(data.get("spotify_client_id", "")).strip(),
        "SPOTIFY_CLIENT_SECRET": str(data.get("spotify_client_secret", "")).strip(),
    }
    for k, v in updates.items():
        if v:
            existing[k] = v
            os.environ[k] = v

    if updates["GOOGLE_CLIENT_ID"]:
        GOOGLE_CLIENT_ID = updates["GOOGLE_CLIENT_ID"]
    if updates["GOOGLE_CLIENT_SECRET"]:
        GOOGLE_CLIENT_SECRET = updates["GOOGLE_CLIENT_SECRET"]
    if updates["SPOTIFY_CLIENT_ID"]:
        SPOTIFY_CLIENT_ID = updates["SPOTIFY_CLIENT_ID"]
    if updates["SPOTIFY_CLIENT_SECRET"]:
        SPOTIFY_CLIENT_SECRET = updates["SPOTIFY_CLIENT_SECRET"]

    with open(env_path, "w", encoding="utf-8") as f:
        for k, v in existing.items():
            f.write(f"{k}={v}\n")

    return {
        "status": "success",
        "google_configured": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
        "spotify_configured": bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET),
    }


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    import uvicorn

    uvicorn.run(app, host=APP_HOST, port=APP_PORT)