from __future__ import annotations

import os
import sys
import threading
import time
import traceback

from breakguard_logging import logger


class SessionLockMonitor:
    """Sample the Windows lock screen off the Tk thread.

    ``OpenInputDesktop`` runs on the thread that calls it. During a lock,
    unlock, or secure-desktop transition that call can stop returning, and
    the Tk message pump stops with it. A stale sample means the sampler
    itself is stuck in that transition, which is the locked state the timer
    needs to exclude.
    """

    def __init__(self, interval: float = 0.5, stale_after: float = 3.0):
        self.interval = max(0.1, float(interval))
        self.stale_after = max(self.interval, float(stale_after))
        self._locked = False
        self._sampled_at = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="BreakGuardSessionLock", daemon=True)

    def start(self) -> None:
        self._sampled_at = time.monotonic()
        self._thread.start()

    def is_locked(self) -> bool:
        if time.monotonic() - self._sampled_at > self.stale_after:
            return True
        return self._locked

    def close(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                locked = windows_session_locked()
            except Exception:
                logger.warning("session lock sample failed", exc_info=True)
                locked = self._locked
            self._locked = bool(locked)
            self._sampled_at = time.monotonic()
            self._stop.wait(self.interval)


class UiWatchdog:
    def __init__(self, threshold: float = 4.0):
        self.threshold = threshold
        self.stop_event = threading.Event()
        self.last_pulse = time.monotonic()
        self.ui_thread = threading.get_ident()
        self.thread = threading.Thread(target=self._watch, name="BreakGuardUiWatchdog", daemon=True)

    def pulse(self) -> None:
        self.last_pulse = time.monotonic()

    def start(self) -> None:
        self.pulse()
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()

    def _watch(self) -> None:
        reported_pulse = None
        while not self.stop_event.wait(1):
            pulse = self.last_pulse
            delay = time.monotonic() - pulse
            if delay < self.threshold or pulse == reported_pulse:
                continue
            frame = sys._current_frames().get(self.ui_thread)
            if frame is not None:
                stack = "".join(traceback.format_list(traceback.extract_stack(frame, limit=24)))
                logger.warning("UI event loop unresponsive for %.1fs\n%s", delay, stack)
                reported_pulse = pulse


class RuntimeActivityGuard:
    """Detect periods the desktop timer could not reliably observe."""

    def __init__(self, long_gap_seconds: int = 90):
        self.long_gap_seconds = max(10, int(long_gap_seconds))
        self.last_tick_at: float | None = None
        self.locked_at: float | None = None

    def observe(self, now: float | None = None, locked: bool = False) -> int:
        now = float(now if now is not None else time.time())
        gap_excluded = 0
        if self.last_tick_at is not None:
            elapsed = max(0.0, now - self.last_tick_at)
            if elapsed > self.long_gap_seconds:
                gap_excluded = max(0, int(elapsed - 1))
        self.last_tick_at = now

        if locked:
            if self.locked_at is None:
                self.locked_at = now
            return gap_excluded

        lock_excluded = 0
        if self.locked_at is not None:
            lock_excluded = max(0, int(now - self.locked_at))
            self.locked_at = None
        return max(gap_excluded, lock_excluded)


def windows_session_locked() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        desktop = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0100)
        if not desktop:
            return True
        ctypes.windll.user32.CloseDesktop(desktop)
    except (AttributeError, OSError):
        return False
    return False
