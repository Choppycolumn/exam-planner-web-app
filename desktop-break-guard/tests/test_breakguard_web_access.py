from __future__ import annotations

import http.client
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from breakguard_state import BreakSession, BreakStateMachine
from breakguard_storage import BreakGuardStore
from breakguard_site_policy import BLOCKED_DOMAINS, POLICY_KEYS, PersistentBrowserPolicy
from breakguard_web_access import (
    PAC_URL, SETTINGS_KEY, UserProxySettings, WebAccessGuard, _ProxyServer,
    access_allowed, is_douyin_host, pac_script,
)


class FakeKey:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeRegistry:
    HKEY_CURRENT_USER = 1
    KEY_READ = 1
    KEY_WRITE = 2
    REG_DWORD = 4
    REG_SZ = 1

    def __init__(self):
        self.values = {SETTINGS_KEY: {"ProxyEnable": 0}}

    def CreateKeyEx(self, _root, path, _reserved, _access):
        self.values.setdefault(path, {})
        return FakeKey(path)

    def OpenKey(self, _root, path, _reserved, _access):
        if path not in self.values:
            raise FileNotFoundError(path)
        return FakeKey(path)

    def QueryValueEx(self, key, name):
        try:
            return self.values[key.path][name], self.REG_SZ
        except KeyError as exc:
            raise FileNotFoundError(name) from exc

    def SetValueEx(self, key, name, _reserved, _kind, value):
        self.values[key.path][name] = value

    def DeleteValue(self, key, name):
        del self.values[key.path][name]

    def QueryInfoKey(self, key):
        return 0, len(self.values[key.path]), 0

    def EnumValue(self, key, index):
        name, value = list(self.values[key.path].items())[index]
        return name, value, self.REG_SZ


class WebAccessTests(unittest.TestCase):
    def session(self, *, eligible=True, deadline=1600):
        return BreakSession("break-1", 1000, "1970-01-01T00:16:40Z", deadline, eligible)

    def test_no_study_or_break_state_can_unlock_douyin(self):
        self.assertFalse(access_allowed(self.session(eligible=False), 1100))
        self.assertFalse(access_allowed(self.session(), 999))
        self.assertFalse(access_allowed(self.session(), 1000))
        self.assertFalse(access_allowed(self.session(), 1599.9))
        self.assertFalse(access_allowed(self.session(), 1600))
        self.assertFalse(access_allowed(None, 1100))

    def test_legacy_eligibility_after_restart_does_not_unlock_douyin(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "break.sqlite"
            machine = BreakStateMachine(BreakGuardStore(database), 600, 60, 300)
            machine.start(now=1000, access_eligible=True)
            restored = BreakStateMachine(BreakGuardStore(database), 600, 60, 300)
            self.assertFalse(access_allowed(restored.session, 1100))
            self.assertFalse(access_allowed(restored.session, 1600))
            legacy = self.session().__dict__.copy()
            del legacy["access_eligible"]
            self.assertFalse(access_allowed(BreakSession(**legacy), 1100))

    def test_domain_filter_covers_subdomains_but_not_lookalikes(self):
        self.assertTrue(is_douyin_host("douyin.com"))
        self.assertTrue(is_douyin_host("www.douyin.com"))
        self.assertTrue(is_douyin_host("v.iesdouyin.com"))
        self.assertTrue(is_douyin_host("cdn.douyinvod.com"))
        self.assertFalse(is_douyin_host("douyin.com.evil.test"))
        self.assertFalse(is_douyin_host("bytedance.com"))
        self.assertIn(b"dnsDomainIs(host, \".douyin.com\")", pac_script())
        self.assertIn(b'return "DIRECT"', pac_script())

    def test_proxy_settings_preserve_unrelated_values_and_refuse_conflicts(self):
        registry = FakeRegistry()
        settings = UserProxySettings.__new__(UserProxySettings)
        settings.registry = registry
        settings._notify = Mock()
        registry.values[SETTINGS_KEY]["ProxyServer"] = "127.0.0.1:7897"
        settings.install()
        self.assertEqual(registry.values[SETTINGS_KEY]["AutoConfigURL"], PAC_URL)
        self.assertTrue(settings.is_active())
        settings.restore()
        self.assertFalse(settings.is_active())
        self.assertNotIn("AutoConfigURL", registry.values[SETTINGS_KEY])
        self.assertEqual(registry.values[SETTINGS_KEY]["ProxyServer"], "127.0.0.1:7897")
        registry.values[SETTINGS_KEY]["AutoConfigURL"] = "http://other/proxy.pac"
        with self.assertRaises(RuntimeError):
            settings.install()
        self.assertEqual(registry.values[SETTINGS_KEY]["AutoConfigURL"], "http://other/proxy.pac")

    def test_local_proxy_also_blocks_during_eligible_break(self):
        current = [None]
        with patch("breakguard_web_access.PORT", 0):
            server = _ProxyServer(lambda: current[0])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            connection.request("GET", "/proxy.pac")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            connection.request("GET", "http://www.douyin.com/")
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            current[0] = BreakSession("live", time.time() - 10, "", time.time() + 60, True)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            connection.request("GET", "http://www.douyin.com/watch")
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            self.assertIsNone(response.getheader("Location"))
            response.read()
            connection.request("GET", "http://douyin.com.evil.test/")
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
        finally:
            server.shutdown()
            server.server_close()

    def test_https_tunnel_never_opens_even_during_eligible_break(self):
        current = [BreakSession("live", time.time() - 1, "", time.time() + 60, True)]
        with patch("breakguard_web_access.PORT", 0):
            server = _ProxyServer(lambda: current[0])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = socket.create_connection(server.server_address, timeout=3)
            with patch("breakguard_web_access.socket.create_connection") as upstream:
                client.settimeout(3)
                client.sendall(b"CONNECT www.douyin.com:443 HTTP/1.1\r\nHost: www.douyin.com\r\n\r\n")
                self.assertIn(b"403", client.recv(4096))
                upstream.assert_not_called()
                client.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_guard_reports_proxy_configuration_failure(self):
        settings = Mock()
        settings.install.side_effect = RuntimeError("conflicting proxy")
        server = Mock()
        server.serve_forever = Mock()
        guard = WebAccessGuard(lambda: self.session(), settings, lambda _getter: server, policy_settings=Mock())
        try:
            with patch("breakguard_web_access.log_error"):
                self.assertFalse(guard.start())
            self.assertFalse(guard.reconcile(self.session(), 1100))
            server.server_close.assert_called_once()
        finally:
            guard.close()

    def test_proxy_notify_returns_while_the_broadcast_is_blocked(self):
        from breakguard_web_access import UserProxySettings

        started = threading.Event()
        release = threading.Event()
        worker = []

        def blocked_broadcast():
            worker.append(threading.current_thread())
            started.set()
            release.wait(3)

        settings = UserProxySettings.__new__(UserProxySettings)
        with patch("breakguard_web_access._broadcast_proxy_settings", side_effect=blocked_broadcast):
            started_at = time.monotonic()
            settings._notify()
            self.assertLess(time.monotonic() - started_at, 0.3)
            self.assertTrue(started.wait(1))
            self.assertNotEqual(worker[0], threading.current_thread())
        release.set()

    def test_slow_proxy_install_does_not_block_startup_and_runs_off_ui_thread(self):
        entered = threading.Event()
        release = threading.Event()
        caller = threading.current_thread()

        def install():
            self.assertIsNot(threading.current_thread(), caller)
            entered.set()
            release.wait(3)

        settings = Mock()
        settings.install.side_effect = install
        settings.is_active.return_value = True
        policy = Mock()
        policy.is_active.return_value = False
        guard = WebAccessGuard(lambda: None, settings, policy_settings=policy)
        try:
            with patch("breakguard_web_access.PORT", 0):
                guard.start_background()
                self.assertTrue(entered.wait(1))
                self.assertFalse(guard.blocked)
                settings.is_active.assert_not_called()
                release.set()
                deadline = time.monotonic() + 2
                while not guard.blocked and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(guard.blocked)
        finally:
            release.set()
            guard.close()
        settings.restore.assert_called_once()

    def test_guard_recovers_when_another_app_clears_the_pac_setting(self):
        registry = FakeRegistry()
        settings = UserProxySettings.__new__(UserProxySettings)
        settings.registry = registry
        settings._notify = Mock()
        guard = WebAccessGuard(lambda: self.session(), settings, policy_settings=Mock())
        with patch("breakguard_web_access.PORT", 0):
            self.assertTrue(guard.start())
        try:
            del registry.values[SETTINGS_KEY]["AutoConfigURL"]
            self.assertTrue(guard.ensure_active(time.time() + 6))
            self.assertEqual(registry.values[SETTINGS_KEY]["AutoConfigURL"], PAC_URL)
        finally:
            guard.close()

    def test_finishing_a_course_starts_break_without_douyin_access(self):
        from breakguard_app import BreakGuardApp

        app = BreakGuardApp.__new__(BreakGuardApp)
        app.planner = Mock()
        app.planner.session = Mock()
        app._save_in_progress = Mock(return_value=False)
        app._confirm_study_duration = Mock(return_value=(True, None))
        app._persist_study_record = Mock(return_value=Mock(project_name="英一"))
        app._save = lambda persist, saved, **_: saved(persist(app.planner, app.machine))
        app.machine = Mock()
        app.machine.start.return_value = self.session()
        app.web_access = Mock()
        app.web_access.reconcile.return_value = True
        app.client = Mock()
        app.config = Mock(break_minutes=10)
        app.exit_compact_mode = Mock()
        app.set_status = Mock()
        app.refresh_view_state = Mock()

        app.finish_study()

        app.machine.start.assert_called_once_with(access_eligible=False)
        app.web_access.reconcile.assert_not_called()

    def test_browser_rules_preserve_existing_entries_and_install_idempotently(self):
        registry = FakeRegistry()
        registry.values[POLICY_KEYS[0]] = {"1": "unrelated.example", "3": "douyin.com"}
        with tempfile.TemporaryDirectory() as directory:
            policy = PersistentBrowserPolicy(registry, Path(directory))
            policy.install()
            self.assertTrue(policy.is_active())
            self.assertEqual(registry.values[POLICY_KEYS[0]]["1"], "unrelated.example")
            self.assertEqual(registry.values[POLICY_KEYS[0]]["3"], "douyin.com")
            before = dict(registry.values[POLICY_KEYS[0]])
            policy.install()
            self.assertEqual(registry.values[POLICY_KEYS[0]], before)
            backups = list(Path(directory).glob("*.json"))
            self.assertEqual(len(backups), 1)
            import json
            saved = json.loads(backups[0].read_text(encoding="utf-8"))
            self.assertEqual(saved[POLICY_KEYS[0]]["1"]["value"], "unrelated.example")

    def test_browser_rule_capacity_error_does_not_overwrite_existing_rules(self):
        registry = FakeRegistry()
        registry.values[POLICY_KEYS[0]] = {str(i): "unrelated.example" for i in range(1, 1001)}
        with tempfile.TemporaryDirectory() as directory:
            policy = PersistentBrowserPolicy(registry, Path(directory))
            with self.assertRaises(RuntimeError):
                policy.install()
            self.assertEqual(len(registry.values[POLICY_KEYS[0]]), 1000)
            self.assertNotIn(POLICY_KEYS[1], registry.values)
            self.assertFalse(list(Path(directory).glob("*.json")))

    def test_browser_rules_remain_active_after_guard_closes(self):
        registry = FakeRegistry()
        settings = UserProxySettings.__new__(UserProxySettings)
        settings.registry = registry
        settings._notify = Mock()
        with tempfile.TemporaryDirectory() as directory:
            policy = PersistentBrowserPolicy(registry, Path(directory))
            guard = WebAccessGuard(lambda: self.session(), settings, policy_settings=policy)
            with patch("breakguard_web_access.PORT", 0):
                self.assertTrue(guard.start())
            guard.close()
            self.assertFalse(settings.is_active())
            self.assertTrue(policy.is_active())
            self.assertTrue(guard.blocked)
            for path in POLICY_KEYS:
                self.assertTrue(set(BLOCKED_DOMAINS).issubset(registry.values[path].values()))


if __name__ == "__main__":
    unittest.main()
