"""Optional Windows SAPI5 speech fallback.

The assistant's reasoning stays in the cloud. This module is only an optional local
text-to-speech fallback, used when a caller explicitly requests offline speech.
All COM objects are created and used on one worker thread.
"""

import importlib.util
import queue
import socket
import sys
import threading
import time
from typing import Any, Dict

_speech_queue = queue.Queue()
_sapi_voice = None
_worker_lock = threading.Lock()
_worker_started = False
_worker_ready = threading.Event()
_stop_requested = threading.Event()
_worker_error = ""


def check_internet_connection(
    host: str = "generativelanguage.googleapis.com",
    port: int = 443,
    timeout: float = 1.5,
) -> bool:
    """Check reachability of Google's Gemini API host without leaking a socket."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _sapi_available() -> bool:
    """Whether this interpreter can load the Windows SAPI COM bindings."""
    if sys.platform != "win32":
        return False
    try:
        return importlib.util.find_spec("pythoncom") is not None and importlib.util.find_spec("win32com") is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _create_sapi_voice(pythoncom):
    """Create SAPI on the worker thread after COM has been initialized there."""
    global _sapi_voice
    import win32com.client

    pythoncom.CoInitialize()
    voice = win32com.client.Dispatch("SAPI.SpVoice")
    try:
        voice.Rate = 1
        voice.Volume = 100
    except Exception:
        pass
    _sapi_voice = voice
    return voice


def _tts_worker():
    """Run all COM operations on this single dedicated thread."""
    global _worker_started, _sapi_voice, _worker_error
    pythoncom = None
    voice = None
    initialized = False
    try:
        import pythoncom as com
        pythoncom = com
        voice = _create_sapi_voice(pythoncom)
        initialized = True
        _worker_error = ""
        _worker_ready.set()

        while True:
            item = _speech_queue.get()
            try:
                if item is None:
                    break
                if item is _STOP:
                    if voice:
                        voice.Speak("", 2)  # SVSFPurgeBeforeSpeak
                    continue

                text, done_event = item
                _stop_requested.clear()
                if voice:
                    voice.Speak(text, 1)  # SVSFlagsAsync; keep the worker responsive to Stop.
                    while not voice.WaitUntilDone(100):
                        if _stop_requested.is_set():
                            voice.Speak("", 2)
                            break
                if done_event:
                    done_event.set()
            except Exception as exc:
                _worker_error = str(exc)
                print(f"[VoiceFallback] TTS error: {exc}", flush=True)
                if isinstance(item, tuple) and item[1]:
                    item[1].set()
            finally:
                _speech_queue.task_done()
    except Exception as exc:
        _worker_error = str(exc)
        print(f"[VoiceFallback] SAPI worker could not start: {exc}", flush=True)
        _worker_ready.set()
    finally:
        _sapi_voice = None
        if initialized and pythoncom:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
        with _worker_lock:
            _worker_started = False


_STOP = object()


def start_worker() -> bool:
    """Start the COM worker once; return False when SAPI is unavailable."""
    global _worker_started, _worker_error
    if not _sapi_available():
        _worker_error = "Windows SAPI5 requires Windows and the pywin32 package."
        return False
    with _worker_lock:
        if not _worker_started:
            _worker_started = True
            _worker_ready.clear()
            _worker_error = ""
            threading.Thread(target=_tts_worker, daemon=True, name="VoiceFallbackWorker").start()
    _worker_ready.wait(timeout=5.0)
    return _sapi_voice is not None


def speak_offline(text: str, wait: bool = False) -> bool:
    """Speak using optional local Windows SAPI5. Returns False if unavailable or timed out."""
    if not isinstance(text, str) or not text.strip() or not start_worker():
        return False
    done = threading.Event() if wait else None
    _speech_queue.put((text.strip(), done))
    if wait and done:
        return done.wait(timeout=60.0)
    return True


def stop_speaking():
    """Interrupt current SAPI speech without touching its COM object from another thread."""
    _stop_requested.set()
    # Discard queued speech and release any synchronous waiters.
    while True:
        try:
            item = _speech_queue.get_nowait()
        except queue.Empty:
            break
        try:
            if isinstance(item, tuple) and item[1]:
                item[1].set()
        finally:
            _speech_queue.task_done()


def get_voice_status() -> Dict[str, Any]:
    """Report actual local SAPI capability and Gemini-host reachability."""
    available = _sapi_available()
    return {
        "internet_connected": check_internet_connection(),
        "offline_tts_engine": "Windows SAPI5 (Local)",
        "offline_tts_ready": available,
        "offline_tts_error": "" if available else "Windows SAPI5 requires Windows and pywin32.",
        "queue_depth": _speech_queue.qsize(),
        "worker_error": _worker_error,
    }
