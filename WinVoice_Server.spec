# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ('templates', 'templates'),
    ('static', 'static'),
    ('assets', 'assets'),
    ('hey_win_voice.onnx', '.'),
]
if os.path.exists('.env.oauth'):
    datas.append(('.env.oauth', '.'))
datas += collect_data_files('openwakeword')
datas += collect_data_files('chromadb')

hiddenimports = [
    # Local WinVoice modules (lazy-imported across router/executor/main)
    'ai_backend',
    'app_paths',
    'background_jobs',
    'calendar_agent',
    'contacts_agent',
    'contacts_store',
    'database',
    'docs_agent',
    'executor',
    'files_agent',
    'general_agent',
    'gmail_agent',
    'google_services',
    'macro_recorder',
    'maps_agent',
    'memory_agent',
    'memory_store',
    'os_agent',
    'router',
    'sheets_agent',
    'spotify_agent',
    'state_store',
    'system_agent',
    'tasks_agent',
    'timer_agent',
    'tools',
    'tts',
    'voice',
    'voice_auth',
    'weather_agent',
    'whatsapp_agent',
    # Third-party runtime & dynamic drivers
    'bcrypt',
    'psycopg2',
    'python_multipart',
    'jinja2',
    'sqlalchemy.sql.default_comparator',
    'pydantic',
    'requests',
    'httpx',
    'dotenv',
    'tzdata',
    'pytz',
    'sounddevice',
    'soundfile',
    'speech_recognition',
    'pyaudio',
    'onnxruntime',
    'spotipy',
    'googleapiclient',
    'google.oauth2',
    'google_auth_oauthlib',
    'google.auth.transport.requests',
    'pycaw',
    'pycaw.pycaw',
    'comtypes',
    'comtypes.stream',
    'pygame',
    'selenium',
    'webdriver_manager',
    'psutil',
    'sqlite3',
    'keyboard',
    'pyautogui',
    'pyperclip',
    'winshell',
    'win32api',
    'win32com',
    'win32com.client',
    'win32gui',
    'win32con',
    'win32process',
    'win32clipboard',
    'pywintypes',
    'scipy.fft',
    'tkinter',
    'tkinter.ttk',
]

hiddenimports += collect_submodules('uvicorn')
hiddenimports += collect_submodules('pyttsx3')
hiddenimports += collect_submodules('edge_tts')
hiddenimports += collect_submodules('apscheduler')
hiddenimports += collect_submodules('openwakeword')
hiddenimports += collect_submodules('chromadb', filter=lambda name: 'server' not in name)
hiddenimports += collect_submodules('ddgs', filter=lambda name: 'dht' not in name)
hiddenimports += collect_submodules('spotipy')
hiddenimports += collect_submodules('googleapiclient')
hiddenimports += collect_submodules('google_auth_oauthlib')
datas += collect_data_files('googleapiclient')

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['PyQt5', 'PySide6', 'torch', 'whisper'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='winvoice_server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='winvoice_server',
)
