"""Live progress on stderr: when each step starts and finishes, how long it took, and a note every minute while a
long step is still running. The report and the summary on stdout are unchanged.

GD_PROGRESS=0 turns it off. GD_PROGRESS_HEARTBEAT sets the "still running" interval in seconds (default 60, 0 = off).
"""
import os
import sys
import threading
import time
from contextlib import contextmanager

_lock = threading.Lock()
_start = None


def enabled():
    return os.environ.get("GD_PROGRESS", "1").strip().lower() not in ("0", "false", "no", "off")


def _clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def reset():
    """Start the run clock at zero."""
    global _start
    with _lock:
        _start = time.monotonic()


def say(message):
    if not enabled():
        return
    global _start
    with _lock:
        if _start is None:
            _start = time.monotonic()
        elapsed = int(time.monotonic() - _start)
        print(f"[{elapsed // 60:02d}:{elapsed % 60:02d}] {message}", file=sys.stderr, flush=True)


@contextmanager
def step(name, detail=""):
    """Report a step. Inside the block, set result["status"] to what happened (default "ok")."""
    result = {}
    if not enabled():
        yield result
        return
    say(f"start  {name}" + (f" ({detail})" if detail else ""))
    began = time.monotonic()
    stop = threading.Event()
    try:
        interval = float(os.environ.get("GD_PROGRESS_HEARTBEAT", "60"))
    except ValueError:
        interval = 60.0

    def heartbeat():
        while not stop.wait(interval):
            say(f"...    {name} still running ({_clock(time.monotonic() - began)})")
    if interval > 0:
        threading.Thread(target=heartbeat, daemon=True).start()
    try:
        yield result
    except BaseException:
        result.setdefault("status", "failed")
        raise
    finally:
        stop.set()
        say(f"done   {name}: {result.get('status', 'ok')} ({_clock(time.monotonic() - began)})")
