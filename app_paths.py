"""
app_paths.py — Centralized bundle & persistent user-data path resolution.

In development (running from source), BUNDLE_DIR and DATA_DIR both point to
the repository root so existing workflows remain unchanged.
In packaged mode (PyInstaller frozen executable), read-only assets live in
BUNDLE_DIR (sys._MEIPASS) while all writable databases, tokens, memory, and
preferences live in %APPDATA%/WinVoice so they persist across restarts and
do not require administrator permissions.
"""

import os
import sys
from pathlib import Path


def _resolve_dirs():
    if getattr(sys, "frozen", False):
        bundle_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
        appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
        data_dir = os.path.join(appdata, "WinVoice")
        os.makedirs(data_dir, exist_ok=True)
        return bundle_dir, data_dir
    root = os.path.dirname(os.path.abspath(__file__))
    return root, root


BUNDLE_DIR, DATA_DIR = _resolve_dirs()
BUNDLE_PATH = Path(BUNDLE_DIR)
DATA_PATH = Path(DATA_DIR)


def get_bundle_path(*parts: str) -> str:
    """Return path to a bundled read-only asset, falling back to DATA_DIR."""
    cand = os.path.join(BUNDLE_DIR, *parts)
    if os.path.exists(cand):
        return cand
    return os.path.join(DATA_DIR, *parts)


def get_data_path(*parts: str) -> str:
    """Return path inside persistent user-writable WinVoice data directory."""
    return os.path.join(DATA_DIR, *parts)


def load_app_env() -> None:
    """Load .env and optional .env.oauth defaults from DATA_DIR, BUNDLE_DIR, or cwd."""
    try:
        from dotenv import load_dotenv
        for directory in (DATA_DIR, BUNDLE_DIR):
            for fname in (".env", ".env.oauth"):
                env_file = os.path.join(directory, fname)
                if os.path.isfile(env_file):
                    load_dotenv(env_file, override=False)
        load_dotenv(override=False)
    except Exception:
        pass
