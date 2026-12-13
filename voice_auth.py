"""
voice_auth.py — Wake-word detection and Speaker Verification for WinVoice.
Uses openwakeword ONNX model for "Hey WinVoice" and lightweight pure NumPy/SciPy
MFCC acoustic embeddings for local Speaker Verification (~15ms, no PyTorch bloat).

Also shares its single PyAudio microphone stream with voice.py STT capture
so Windows audio drivers (Realtek/Intel SST) never crash from competing input streams.
"""

import os
import queue
import time
import threading
from collections import deque
from pathlib import Path
import requests

# ── Paths ──────────────────────────────────────────────────────────────
from app_paths import BUNDLE_PATH, DATA_PATH as BASE_DIR

MODEL_FILE = BUNDLE_PATH / "hey_win_voice.onnx"
if not MODEL_FILE.exists():
    MODEL_FILE = BASE_DIR / "hey_win_voice.onnx"
PROFILE_FILE = BASE_DIR / ".voice_profile.npy"

# ── Config ─────────────────────────────────────────────────────────────
WAKE_THRESHOLD = float(os.getenv("WAKE_THRESHOLD", "0.028"))
WAKE_CUMULATIVE_MIN = float(os.getenv("WAKE_CUMULATIVE_MIN", "0.040"))
WAKE_FRAME_FLOOR = float(os.getenv("WAKE_FRAME_FLOOR", "0.010"))
WAKE_MIN_RMS = float(os.getenv("WAKE_MIN_RMS", "22.0"))
_raw_verify_th = float(os.getenv("VERIFY_THRESHOLD", "0.72"))
VERIFY_THRESHOLD = _raw_verify_th if _raw_verify_th >= 0.45 else 0.72
WAKE_WORD = "Hey WinVoice"

# ── Audio constants ────────────────────────────────────────────────────
FORMAT   = 8       # pyaudio.paInt16 = 8
CHANNELS = 1
RATE     = 16000
CHUNK    = 1280    # 80ms — required frame size for openwakeword

# ── Enrollment & STT shared stream state ───────────────────────────────
is_enrolling: bool     = False
temp_enroll_wavs: list = []
_enroll_buffer: list   = []

_stt_capturing: bool   = False
_stt_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=400)
_listener_active: bool = False
_listener_instance     = None
_listener_lock         = threading.Lock()

# ── Lazy singletons ────────────────────────────────────────────────────
_oww              = None
_oww_lock         = threading.Lock()
_model_key        = None
_profile_emb      = None
_mel_fb_cache     = None
_voice_id_enabled: "bool | None"  = None
_wake_word_enabled: "bool | None" = None
_PREFS_FILE       = BASE_DIR / "preferences.json"


def is_listener_active() -> bool:
    return _listener_active


def start_stt_capture() -> "queue.Queue[bytes]":
    """Drain stale audio and route live 80ms PCM frames to the STT queue."""
    global _stt_capturing
    while not _stt_queue.empty():
        try:
            _stt_queue.get_nowait()
        except queue.Empty:
            break
    _stt_capturing = True
    return _stt_queue


def stop_stt_capture() -> None:
    global _stt_capturing
    _stt_capturing = False
    while not _stt_queue.empty():
        try:
            _stt_queue.get_nowait()
        except queue.Empty:
            break


def _get_oww():
    global _oww, _model_key
    if _oww is not None:
        return _oww, _model_key, None
    with _oww_lock:
        if _oww is not None:
            return _oww, _model_key, None
        if not MODEL_FILE.exists():
            return None, None, f"Model file not found: {MODEL_FILE}"
        try:
            import onnxruntime as ort
            ort.set_default_logger_severity(3)
            _orig_so = ort.SessionOptions

            def _quiet_session_options(*args, **kwargs):
                so = _orig_so(*args, **kwargs)
                so.intra_op_num_threads = 1
                so.inter_op_num_threads = 1
                try:
                    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    so.add_session_config_entry("session.inter_op.allow_spinning", "0")
                except Exception:
                    pass
                return so

            ort.SessionOptions = _quiet_session_options
            try:
                from openwakeword.model import Model
                _oww = Model(wakeword_models=[str(MODEL_FILE)])
            finally:
                ort.SessionOptions = _orig_so
            _model_key = list(_oww.models.keys())[0]
            print(f"[VoiceAuth] Wake model loaded: '{_model_key}'  threshold={WAKE_THRESHOLD}")
            return _oww, _model_key, None
        except Exception as e:
            return None, None, str(e)


def _get_mel_filterbank(sr: int = RATE, n_fft: int = 512, n_mels: int = 40):
    global _mel_fb_cache
    if _mel_fb_cache is not None:
        return _mel_fb_cache
    import numpy as np
    fmin = 2595.0 * np.log10(1.0 + 250.0 / 700.0)
    fmax = 2595.0 * np.log10(1.0 + (sr / 2.0 - 400.0) / 700.0)
    mels = np.linspace(fmin, fmax, n_mels + 2)
    hz = 700.0 * (10.0 ** (mels / 2595.0) - 1.0)
    bins = np.floor((n_fft + 1) * hz / sr).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        a, b, c = bins[m - 1], bins[m], bins[m + 1]
        if b > a:
            fb[m - 1, a:b] = (np.arange(a, b) - a) / float(b - a)
        if c > b:
            fb[m - 1, b:c] = (c - np.arange(b, c)) / float(c - b)
    _mel_fb_cache = fb
    return fb


def _extract_embedding(pcm_bytes: bytes):
    """Extract a 174-dim L2-normalized vocal-tract MFCC embedding using NumPy & SciPy."""
    import numpy as np
    from scipy.fft import rfft, dct

    pcm = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if pcm.size < 800:
        raise ValueError("Audio sample too short.")

    y = np.append(pcm[0], pcm[1:] - 0.97 * pcm[:-1]).astype(np.float32)
    n_fft = 512
    hop = 160
    if len(y) < n_fft:
        y = np.pad(y, (0, n_fft - len(y)))
    frames = np.lib.stride_tricks.sliding_window_view(y, n_fft)[::hop]

    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    peak = float(np.max(rms)) if rms.size else 0.0
    if peak < 0.002:
        raise ValueError("Microphone input appears silent. Speak closer to the mic.")
    active = rms >= max(0.003, 0.15 * peak)
    if int(np.sum(active)) >= 8:
        frames = frames[active]

    win = np.hanning(n_fft).astype(np.float32)
    power = np.abs(rfft(frames * win, n=n_fft)) ** 2
    fb = _get_mel_filterbank(RATE, n_fft, 40)
    log_mel = np.log(np.maximum(power @ fb.T, 1e-9))

    mfcc = dct(log_mel, type=2, axis=1, norm="ortho")[:, 1:30].T
    if mfcc.shape[1] < 3:
        mfcc = np.pad(mfcc, ((0, 0), (0, 3 - mfcc.shape[1])), mode="edge")
    d1 = np.gradient(mfcc, axis=1)
    d2 = np.gradient(d1, axis=1)
    feats = np.concatenate([mfcc, d1, d2], axis=0)
    vec = np.concatenate([np.mean(feats, axis=1), np.std(feats, axis=1)]).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / (norm + 1e-9)


def _load_profile():
    """Load saved NumPy voiceprint embedding from disk."""
    global _profile_emb
    if PROFILE_FILE.exists():
        try:
            import numpy as np
            arr = np.load(PROFILE_FILE, allow_pickle=False).astype(np.float32)
            if arr.ndim == 1 and arr.size == 174:
                _profile_emb = arr / (float(np.linalg.norm(arr)) + 1e-9)
                print("[VoiceAuth] Speaker profile loaded successfully.")
            else:
                print("[VoiceAuth] Incompatible legacy profile dimension; please re-enroll.")
                PROFILE_FILE.unlink(missing_ok=True)
                _profile_emb = None
        except Exception as e:
            print(f"[VoiceAuth] Error loading profile, resetting: {e}")
            PROFILE_FILE.unlink(missing_ok=True)
            _profile_emb = None


def _load_voice_id_pref():
    global _voice_id_enabled, _wake_word_enabled
    import json
    if _PREFS_FILE.exists():
        try:
            with open(_PREFS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _wake_word_enabled = bool(data.get("wake_word_enabled", True))
                if "voice_id_enabled" in data:
                    _voice_id_enabled = bool(data["voice_id_enabled"])
                    return
        except Exception:
            pass
    if _wake_word_enabled is None:
        _wake_word_enabled = True
    _voice_id_enabled = PROFILE_FILE.exists()


def _save_voice_prefs():
    import json
    try:
        prefs = {}
        if _PREFS_FILE.exists():
            with open(_PREFS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                prefs = raw
        if _wake_word_enabled is not None:
            prefs["wake_word_enabled"] = bool(_wake_word_enabled)
        if _voice_id_enabled is not None:
            prefs["voice_id_enabled"] = bool(_voice_id_enabled)
        with open(_PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
    except Exception as e:
        print(f"[VoiceAuth] Failed saving voice preferences: {e}")


def _load_profile_deferred():
    import time as _t
    _t.sleep(2)
    _load_profile()
    _load_voice_id_pref()


threading.Thread(target=_load_profile_deferred, daemon=True, name="VoiceProfileLoader").start()


# ══════════════════════════════════════════════════════════════════════
# PUBLIC API
# ══════════════════════════════════════════════════════════════════════

def is_model_ready() -> bool:
    return MODEL_FILE.exists()


def is_enrolled() -> bool:
    return PROFILE_FILE.exists() and _profile_emb is not None


def is_wake_word_enabled() -> bool:
    if _wake_word_enabled is None:
        _load_voice_id_pref()
    return bool(_wake_word_enabled)


def start_background_listener() -> bool:
    """Start the background WakeWordListener if enabled and not already running."""
    global _listener_instance
    if not is_wake_word_enabled():
        return False
    with _listener_lock:
        if _listener_instance is not None and _listener_instance._running and _listener_instance._thread.is_alive():
            return True
        listener = WakeWordListener(on_wake=lambda: None)
        _listener_instance = listener
        listener.start()
        return True


def stop_background_listener() -> None:
    """Stop any active WakeWordListener and wait briefly for mic release."""
    global _listener_instance
    with _listener_lock:
        inst = _listener_instance
        _listener_instance = None
    if inst is not None:
        inst.stop()
        try:
            if inst._thread.is_alive() and inst._thread is not threading.current_thread():
                inst._thread.join(timeout=1.5)
        except Exception:
            pass
        print("[WakeWord] Background listener stopped.")


def set_wake_word_enabled(enabled: bool) -> bool:
    global _wake_word_enabled
    _wake_word_enabled = bool(enabled)
    _save_voice_prefs()
    if _wake_word_enabled:
        start_background_listener()
        print("[WakeWord] Wake word system ENABLED")
    else:
        stop_background_listener()
        print("[WakeWord] Wake word system DISABLED")
    return _wake_word_enabled


def is_voice_id_enabled() -> bool:
    if _voice_id_enabled is None:
        _load_voice_id_pref()
    return bool(_voice_id_enabled) and is_enrolled()


def set_voice_id_enabled(enabled: bool) -> bool:
    global _voice_id_enabled
    _voice_id_enabled = bool(enabled)
    _save_voice_prefs()
    state_lbl = "ENABLED (Only My Voice)" if _voice_id_enabled else "DISABLED (Anyone: Hey WinVoice)"
    print(f"[VoiceAuth] Voice ID lock {state_lbl}")
    return _voice_id_enabled


def clear_pending_enrollment() -> None:
    global is_enrolling
    is_enrolling = False
    temp_enroll_wavs.clear()
    _enroll_buffer.clear()


def _record_direct_fallback(duration: float) -> bytes:
    """Fallback direct PyAudio capture if background WakeWordListener isn't active."""
    import pyaudio
    pa = pyaudio.PyAudio()
    stream = None
    chunks = []
    try:
        stream = pa.open(format=FORMAT, channels=CHANNELS, rate=RATE, input=True, frames_per_buffer=CHUNK)
        num_frames = max(1, int((RATE * duration) / CHUNK))
        for _ in range(num_frames):
            chunks.append(stream.read(CHUNK, exception_on_overflow=False))
    finally:
        if stream:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        pa.terminate()
    return b"".join(chunks)


def record_sample(duration: float = 3.0) -> bytes:
    """
    Captures an enrollment sample by piping data from the background PyAudio
    listener thread, or via direct PyAudio capture when wake-word is turned off.
    """
    global is_enrolling, _enroll_buffer
    if _listener_active:
        _enroll_buffer.clear()
        is_enrolling = True
        time.sleep(duration)
        is_enrolling = False
        pcm = b"".join(_enroll_buffer)
        if not pcm:
            pcm = _record_direct_fallback(duration)
    else:
        pcm = _record_direct_fallback(duration)

    if not pcm:
        raise Exception("Failed to capture audio. Is a microphone connected?")

    temp_enroll_wavs.append(pcm)
    return pcm


def commit_enrollment() -> bool:
    import numpy as np
    global is_enrolling, _profile_emb
    if not temp_enroll_wavs:
        return False

    is_enrolling = True
    try:
        embeddings = [_extract_embedding(pcm) for pcm in temp_enroll_wavs]
        avg_emb = np.mean(np.stack(embeddings, axis=0), axis=0).astype(np.float32)
        avg_emb = avg_emb / (float(np.linalg.norm(avg_emb)) + 1e-9)

        np.save(PROFILE_FILE, avg_emb)
        _profile_emb = avg_emb
        temp_enroll_wavs.clear()
        print("[VoiceAuth] Enrollment committed successfully!")
        return True
    except Exception as e:
        print(f"[VoiceAuth] Enrollment failed: {e}")
        raise
    finally:
        is_enrolling = False


def delete_enrollment() -> bool:
    global _profile_emb
    temp_enroll_wavs.clear()
    _profile_emb = None
    if PROFILE_FILE.exists():
        PROFILE_FILE.unlink()
    set_voice_id_enabled(False)
    return True


def verify_speaker(pcm: bytes) -> bool:
    import numpy as np
    if not is_enrolled() or _profile_emb is None:
        return True

    emb = _extract_embedding(pcm)
    score = float(np.dot(emb, _profile_emb))
    print(f"[VoiceAuth] Verification Score: {score:.3f} (threshold={VERIFY_THRESHOLD})")
    return score >= VERIFY_THRESHOLD


# ══════════════════════════════════════════════════════════════════════
# WAKE WORD LISTENER
# ══════════════════════════════════════════════════════════════════════

def _condition_wake_frame(pcm_i16, noise_floor: float, smooth_gain: float = 1.0):
    """
    Remove DC offset and apply smooth peak-safe gain leveling so soft or distant
    laptop microphones remain natural without hard peak clipping or frame-to-frame
    envelope distortion.
    Returns (conditioned_int16, frame_rms, updated_noise_floor, updated_smooth_gain).
    """
    import numpy as np
    f = pcm_i16.astype(np.float32)
    if f.size == 0:
        return pcm_i16, 0.0, noise_floor, smooth_gain
    f = f - float(np.mean(f))
    rms = float(np.sqrt(np.mean(f * f)))
    peak = float(np.max(np.abs(f))) + 1e-6

    # Adapt ambient floor cleanly at any room volume (including >160 RMS fans/AC)
    if rms < noise_floor:
        noise_floor = 0.85 * noise_floor + 0.15 * rms
    elif rms < max(350.0, noise_floor * 1.9):
        noise_floor = 0.96 * noise_floor + 0.04 * rms

    speech_gate = max(WAKE_MIN_RMS, noise_floor * 1.20)
    if rms > speech_gate and rms < 1500.0:
        headroom_cap = 22000.0 / peak
        desired_gain = max(1.0, min(5.0, 1500.0 / rms, headroom_cap))
        smooth_gain = 0.75 * smooth_gain + 0.25 * desired_gain
    else:
        desired_gain = min(1.0, 26000.0 / peak)
        smooth_gain = 0.90 * smooth_gain + 0.10 * desired_gain

    if abs(smooth_gain - 1.0) > 0.02 or peak * smooth_gain > 32760.0:
        f = np.clip(f * smooth_gain, -32768.0, 32767.0)
    else:
        f = np.clip(f, -32768.0, 32767.0)
    return f.astype(np.int16), rms, noise_floor, smooth_gain


def _fire_wake_async(on_wake):
    """Run on_wake callback and Electron SSE trigger off the audio capture thread."""
    def _notify():
        try:
            on_wake()
        except Exception as e:
            print(f"[WakeWord] on_wake error: {e}")
        try:
            host = os.getenv("WINVOICE_HOST", "127.0.0.1")
            port = os.getenv("WINVOICE_PORT", "47821")
            requests.post(f"http://{host}:{port}/wake/trigger", timeout=2)
        except Exception as e:
            print(f"[WakeWord] SSE /wake/trigger notify failed: {e}")
    threading.Thread(target=_notify, daemon=True, name="WakeTriggerNotify").start()


class WakeWordListener:
    def __init__(self, on_wake):
        self.on_wake = on_wake
        self._running = False
        self._thread = threading.Thread(target=self._run, daemon=True, name="WakeWordListener")

    def start(self):
        global _listener_instance
        _listener_instance = self
        self._running = True
        self._thread.start()

    def stop(self):
        self._running = False

    def _run(self):
        global _listener_active
        import numpy as np
        import pyaudio
        oww, model_key, err = _get_oww()
        if err:
            print(f"[WakeWord] Cannot start: {err}")
            self._running = False
            return

        RING_CHUNKS = int((RATE * 1.8) / CHUNK)
        audio_buffer = deque(maxlen=RING_CHUNKS)
        score_window = deque(maxlen=4)   # 320ms sliding window for sustained utterances
        rms_window = deque(maxlen=8)     # 640ms energy gate window
        noise_floor = 35.0
        smooth_gain = 1.0
        cooldown_until = 0.0
        was_paused = False

        print(f"[WakeWord] Listening for '{WAKE_WORD}'… (threshold={WAKE_THRESHOLD}, cum={WAKE_CUMULATIVE_MIN})")

        while self._running and is_wake_word_enabled():
            pa = pyaudio.PyAudio()
            stream = None
            try:
                stream = pa.open(
                    format=FORMAT, channels=CHANNELS, rate=RATE,
                    input=True, frames_per_buffer=CHUNK,
                )
            except Exception as e:
                print(f"[WakeWord] Failed to open stream (retrying): {e}")
                try:
                    pa.terminate()
                except Exception:
                    pass
                time.sleep(2.0)
                continue

            _listener_active = True
            consecutive_glitches = 0
            try:
                while self._running:
                    try:
                        raw = stream.read(CHUNK, exception_on_overflow=False)
                        consecutive_glitches = 0
                    except Exception as read_err:
                        consecutive_glitches += 1
                        if consecutive_glitches == 1 or consecutive_glitches % 10 == 0:
                            print(f"[WakeWord] Stream read glitch ({consecutive_glitches}): {read_err}")
                        if consecutive_glitches >= 6:
                            print("[WakeWord] Audio device interrupted — reopening stream…")
                            break
                        time.sleep(0.05)
                        continue

                    if is_enrolling:
                        _enroll_buffer.append(raw)
                        was_paused = True
                        continue

                    if _stt_capturing:
                        try:
                            _stt_queue.put_nowait(raw)
                        except queue.Full:
                            try:
                                _stt_queue.get_nowait()
                                _stt_queue.put_nowait(raw)
                            except Exception:
                                pass
                        was_paused = True
                        continue

                    if was_paused:
                        # Reset openwakeword's rolling mel/embedding buffers right after STT/enrollment
                        # so old command audio never bleeds into the next wake check.
                        was_paused = False
                        try:
                            oww.reset()
                        except Exception:
                            pass
                        audio_buffer.clear()
                        score_window.clear()
                        rms_window.clear()
                        # Give 5 frames (~0.4s) after reset to refill openwakeword's warm context
                        cooldown_until = max(cooldown_until, time.monotonic() + 0.45)

                    now = time.monotonic()
                    audio_buffer.append(raw)
                    raw_pcm = np.frombuffer(raw, dtype=np.int16)
                    cond_pcm, frame_rms, noise_floor, smooth_gain = _condition_wake_frame(
                        raw_pcm, noise_floor, smooth_gain
                    )
                    rms_window.append(frame_rms)

                    # Keep feeding continuous frames into openwakeword even during cooldown
                    # so melspectrogram/feature buffers stay warm on real ambient audio
                    # (note: never reset on idle silence — prevents 400ms cold-start blind spots).
                    preds = oww.predict(cond_pcm)
                    score = float(preds.get(model_key, 0.0))

                    if now < cooldown_until:
                        continue

                    score_window.append(score)

                    if score >= 0.01:
                        print(f"[WakeWord Debug] Score: {score:.4f} (rms={frame_rms:.0f}, floor={noise_floor:.0f}, gain={smooth_gain:.2f})")

                    recent_peak_rms = max(rms_window) if rms_window else frame_rms
                    has_speech_energy = (
                        recent_peak_rms >= 15.0 if score >= 0.08
                        else recent_peak_rms >= max(WAKE_MIN_RMS, noise_floor * 1.15)
                    )
                    strong_hit = score >= WAKE_THRESHOLD and has_speech_energy
                    active_hits = sum(1 for s in score_window if s >= WAKE_FRAME_FLOOR)
                    sustained_hit = (
                        active_hits >= 2
                        and sum(score_window) >= WAKE_CUMULATIVE_MIN
                        and has_speech_energy
                    )

                    if strong_hit or sustained_hit:
                        print(
                            f"[WakeWord] '{WAKE_WORD}' detected! "
                            f"score={score:.3f} sum4={sum(score_window):.3f} rms={recent_peak_rms:.0f}"
                        )
                        try:
                            if is_voice_id_enabled() and is_enrolled():
                                buffered_raw = b"".join(audio_buffer)
                                print("[WakeWord] Verifying speaker...")
                                if not verify_speaker(buffered_raw):
                                    print("[WakeWord] ❌ Speaker verification failed. Ignoring.")
                                    try:
                                        oww.reset()
                                    except Exception:
                                        pass
                                    score_window.clear()
                                    audio_buffer.clear()
                                    cooldown_until = time.monotonic() + 0.9
                                    continue
                                print("[WakeWord] ✅ Speaker VERIFIED!")

                            _fire_wake_async(self.on_wake)
                        except Exception as e:
                            print(f"[WakeWord] ❌ Error during wake process: {e}")

                        try:
                            oww.reset()
                        except Exception:
                            pass
                        audio_buffer.clear()
                        score_window.clear()
                        cooldown_until = time.monotonic() + 1.5
            finally:
                _listener_active = False
                if stream:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                try:
                    pa.terminate()
                except Exception:
                    pass
                if self._running:
                    time.sleep(0.5)
