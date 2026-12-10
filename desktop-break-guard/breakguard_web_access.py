"""Keep Douyin blocked during study, breaks, and after the application exits."""

from __future__ import annotations

import ctypes
import json
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from breakguard_logging import log_error, logger
from breakguard_site_policy import BLOCKED_DOMAINS, PersistentBrowserPolicy
from breakguard_state import BreakSession

HOST = "127.0.0.1"
PORT = 18467
PAC_URL = f"http://{HOST}:{PORT}/proxy.pac"
SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
OWNER_KEY = r"Software\ExamPlanner\BreakGuard\WebAccess"
_PROXY_NOTIFY_LOCK = threading.Lock()


def _broadcast_proxy_settings() -> None:
    """Tell WinINet the PAC URL changed without waiting on hung windows."""
    if not _PROXY_NOTIFY_LOCK.acquire(blocking=False):
        return
    try:
        windll = getattr(ctypes, "windll", None)
        user32 = getattr(windll, "user32", None) if windll is not None else None
        if user32 is None or not hasattr(user32, "SendMessageTimeoutW"):
            return
        result = ctypes.c_size_t()
        # HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG, 300ms.
        user32.SendMessageTimeoutW(
            0xFFFF,
            0x001A,
            0,
            SETTINGS_KEY,
            0x0002,
            300,
            ctypes.byref(result),
        )
    except Exception as exc:
        log_error("Douyin proxy settings broadcast failed", exc)
    finally:
        _PROXY_NOTIFY_LOCK.release()


def access_allowed(session: BreakSession | None, now: float | None = None) -> bool:
    # Legacy eligibility fields remain readable, but can never unlock the site.
    return False


def is_douyin_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in BLOCKED_DOMAINS)


def pac_script() -> bytes:
    return (
        'function FindProxyForURL(url, host) {\n'
        '  host = host.toLowerCase();\n'
        '  if (' + ' || '.join(
            f'host == "{domain}" || dnsDomainIs(host, ".{domain}")' for domain in BLOCKED_DOMAINS
        ) + ')\n'
        f'    return "PROXY {HOST}:{PORT}";\n'
        '  return "DIRECT";\n'
        '}\n'
    ).encode("ascii")


class UserProxySettings:
    def __init__(self):
        if sys.platform != "win32":
            raise OSError("Windows proxy settings are unavailable")
        import winreg
        import win32api
        import win32con
        import win32security

        self.registry = winreg
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        self.root = winreg.HKEY_USERS
        self.settings_path = f"{sid}\\{SETTINGS_KEY}"
        self.owner_path = f"{sid}\\{OWNER_KEY}"

    def _notify(self) -> None:
        # WinINet's InternetSetOptionW broadcasts WM_SETTINGCHANGE and waits
        # for every top-level window, including ours. Calling it on the UI
        # thread freezes Break Guard; calling it on a worker while the UI
        # thread is inside SetForegroundWindow or joining that worker never
        # returns. A timed broadcast cannot pin either thread.
        def broadcast() -> None:
            _broadcast_proxy_settings()

        threading.Thread(target=broadcast, name="BreakGuardProxyNotify", daemon=True).start()

    def is_active(self) -> bool:
        reg = self.registry
        with reg.OpenKey(getattr(self, "root", reg.HKEY_CURRENT_USER), getattr(self, "settings_path", SETTINGS_KEY), 0, reg.KEY_READ) as settings:
            try:
                current, _ = reg.QueryValueEx(settings, "AutoConfigURL")
                manual, _ = reg.QueryValueEx(settings, "ProxyEnable")
            except OSError:
                return False
            return current == PAC_URL and not manual

    def install(self) -> None:
        reg = self.registry
        access = reg.KEY_READ | reg.KEY_WRITE
        root = getattr(self, "root", reg.HKEY_CURRENT_USER)
        with reg.OpenKey(root, getattr(self, "settings_path", SETTINGS_KEY), 0, access) as settings:
            try:
                current, _ = reg.QueryValueEx(settings, "AutoConfigURL")
            except OSError:
                current = ""
            try:
                manual, _ = reg.QueryValueEx(settings, "ProxyEnable")
            except OSError:
                manual = 0
            if manual or (current and current != PAC_URL):
                raise RuntimeError("已有系统代理配置，未覆盖；请先关闭其他系统代理")
            with reg.CreateKeyEx(root, getattr(self, "owner_path", OWNER_KEY), 0, access) as owner:
                reg.SetValueEx(owner, "Installed", 0, reg.REG_DWORD, 1)
                reg.SetValueEx(settings, "AutoConfigURL", 0, reg.REG_SZ, PAC_URL)
        self._notify()

    def restore(self) -> None:
        reg = self.registry
        access = reg.KEY_READ | reg.KEY_WRITE
        root = getattr(self, "root", reg.HKEY_CURRENT_USER)
        with reg.OpenKey(root, getattr(self, "settings_path", SETTINGS_KEY), 0, access) as settings:
            try:
                current, _ = reg.QueryValueEx(settings, "AutoConfigURL")
            except OSError:
                current = ""
            if current != PAC_URL:
                return
            reg.DeleteValue(settings, "AutoConfigURL")
            with reg.CreateKeyEx(root, getattr(self, "owner_path", OWNER_KEY), 0, access) as owner:
                reg.SetValueEx(owner, "Installed", 0, reg.REG_DWORD, 0)
        self._notify()


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, session_getter):
        self.session_getter = session_getter
        super().__init__((HOST, PORT), _ProxyHandler)

    def allowed(self) -> bool:
        return access_allowed(self.session_getter())

    def health(self) -> dict:
        guard = getattr(self, "guard", None)
        return {
            "proxy_active": bool(guard and guard.active),
            "repair_running": bool(guard and guard.maintenance_thread and guard.maintenance_thread.is_alive()),
            "available": bool(guard and guard.available),
            "permanent_block": True,
            "browser_policy_active": bool(guard and guard.policy_active),
        }


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        pass

    def _reject(self, code: int, message: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(message)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(message)
        self.close_connection = True

    def do_GET(self) -> None:
        if self.path == "/guard-status":
            body = json.dumps(self.server.health()).encode("ascii")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/proxy.pac":
            script = pac_script()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(script)))
            self.end_headers()
            self.wfile.write(script)
            return
        target = urlsplit(self.path)
        if target.scheme != "http" or not target.hostname or not is_douyin_host(target.hostname):
            self._reject(403, b"Break Guard: proxy is reserved for douyin.com")
            return
        if not self.server.allowed():
            self._reject(403, b"Break Guard: Douyin access is permanently blocked")
            return
        destination = f"https://{target.netloc}{target.path or '/'}"
        if target.query:
            destination += f"?{target.query}"
        self.send_response(307)
        self.send_header("Location", destination)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_CONNECT(self) -> None:
        host, separator, port_text = self.path.rpartition(":")
        if not separator or not is_douyin_host(host) or port_text != "443":
            self._reject(403, b"Break Guard: proxy is reserved for douyin.com:443")
            return
        if not self.server.allowed():
            self._reject(403, b"Break Guard: Douyin access is permanently blocked")
            return
        try:
            upstream = socket.create_connection((host, 443), timeout=8)
        except OSError:
            self._reject(502, b"Break Guard: Douyin connection failed")
            return
        try:
            self.send_response(200, "Connection Established")
            self.end_headers()
            self.wfile.flush()
            self.connection.settimeout(2)
            upstream.settimeout(2)
            endpoints = (self.connection, upstream)
            while self.server.allowed():
                ready, _, _ = select.select(endpoints, [], [], 0.2)
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    destination = upstream if source is self.connection else self.connection
                    destination.sendall(data)
        except OSError:
            pass
        finally:
            upstream.close()
            self.close_connection = True


class WebAccessGuard:
    def __init__(self, session_getter, settings=None, server_factory=None, policy_settings=None):
        self.session_getter = session_getter
        self.settings = settings or UserProxySettings()
        self.server_factory = server_factory or _ProxyServer
        self.policy_settings = policy_settings if policy_settings is not None else PersistentBrowserPolicy()
        self.server = None
        self.thread = None
        self.maintenance_thread = None
        self.stop_event = threading.Event()
        self.repair_lock = threading.Lock()
        self.last_error = ""
        self.available = False
        self.last_repair_at = 0.0
        self.inactive_logged = False
        self._blocked = False
        self._policy_install_attempted = False

    def start(self) -> bool:
        with self.repair_lock:
            started = self.available or self._install_proxy()
            self._blocked = self.active or self.policy_active
        self.start_background()
        return started

    def start_background(self) -> None:
        if self.maintenance_thread and self.maintenance_thread.is_alive():
            return
        self.stop_event.clear()
        self.maintenance_thread = threading.Thread(target=self._maintain, name="BreakGuardProxyHealth", daemon=True)
        self.maintenance_thread.start()

    def _install_proxy(self) -> bool:
        self.last_repair_at = time.time()
        if not self._policy_install_attempted:
            self._policy_install_attempted = True
            try:
                self.policy_settings.install()
            except Exception as exc:
                log_error("Persistent Douyin browser policy installation failed", exc)
        try:
            self.server = self.server_factory(self.session_getter)
            self.server.guard = self
            self.thread = threading.Thread(target=self.server.serve_forever, name="BreakGuardDouyinProxy", daemon=True)
            self.thread.start()
            self.settings.install()
            self.available = True
            self.last_error = ""
            return True
        except Exception as exc:
            if str(exc) != self.last_error:
                log_error("Douyin access guard unavailable", exc)
            self.last_error = str(exc)
            try:
                self.settings.restore()
            except Exception as restore_exc:
                log_error("Douyin proxy settings restore failed", restore_exc)
            self._close_proxy_server()
            return False

    def reconcile(self, session: BreakSession | None, now: float | None = None) -> bool:
        return self.ensure_active(now) and access_allowed(session, now)

    def _maintain(self) -> None:
        try:
            while not self.stop_event.is_set():
                try:
                    self._blocked = self.ensure_active() or self.policy_active
                except Exception as exc:
                    log_error("Douyin proxy maintenance failed", exc)
                self.stop_event.wait(2)
        finally:
            self._stop_proxy()

    def ensure_active(self, now: float | None = None) -> bool:
        if self.stop_event.is_set():
            return False
        now = time.time() if now is None else now
        if self.active:
            self.inactive_logged = False
            return True
        if self.last_repair_at and not self.inactive_logged:
            logger.warning("Douyin proxy setting missing; attempting recovery")
            self.inactive_logged = True
        if now - self.last_repair_at < (5 if self.available else 30):
            return False
        if not self.repair_lock.acquire(blocking=False):
            return False
        try:
            self.last_repair_at = now
            try:
                if not self.available:
                    return self._install_proxy()
                self.settings.install()
                self.last_error = ""
                logger.info("Douyin proxy setting restored")
                return self.active
            except Exception as exc:
                if str(exc) != self.last_error:
                    log_error("Douyin proxy settings repair failed", exc)
                self.last_error = str(exc)
                return False
        finally:
            self.repair_lock.release()

    @property
    def active(self) -> bool:
        try:
            return self.available and self.settings.is_active()
        except OSError:
            return False

    @property
    def policy_active(self) -> bool:
        try:
            return self.policy_settings.is_active()
        except OSError:
            return False

    @property
    def blocked(self) -> bool:
        return self._blocked

    def _close_proxy_server(self) -> None:
        if self.server:
            if self.thread and self.thread.is_alive():
                self.server.shutdown()
            self.server.server_close()
        self.server = None
        self.thread = None

    def _stop_proxy(self) -> None:
        with self.repair_lock:
            if self.available:
                try:
                    self.settings.restore()
                except Exception as exc:
                    log_error("Douyin proxy settings restore failed", exc)
            self._close_proxy_server()
            self.available = False
            self._blocked = self.policy_active

    def close(self) -> None:
        self.stop_event.set()
        if self.maintenance_thread and self.maintenance_thread.is_alive():
            self.maintenance_thread.join(timeout=3)
