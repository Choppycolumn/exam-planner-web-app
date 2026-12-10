from __future__ import annotations

import tempfile
import unittest
import json
import queue
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from breakguard_config import Config
from breakguard_activity import RuntimeActivityGuard
from breakguard_secrets import protect_secret, unprotect_secret
from breakguard_study import StudyPlanner
from breakguard_state import BreakStateMachine
from breakguard_storage import BreakGuardStore
from breakguard_sync import SyncWorker


class BreakGuardCoreTests(unittest.TestCase):
    def test_windows_launcher_waits_for_the_real_application_process(self):
        root = Path(__file__).resolve().parents[1]
        vbs = (root / "launch_break_guard.vbs").read_text(encoding="utf-8")
        powershell = (root / "start_break_guard.ps1").read_text(encoding="utf-8")

        self.assertIn(", 0, True)", vbs)
        self.assertIn("WScript.Quit exitCode", vbs)
        self.assertIn("-Wait -PassThru", powershell)

    def test_tray_registration_recovers_after_a_transient_shell_failure(self):
        from breakguard_tray import WindowsTrayIcon

        tray = WindowsTrayIcon.__new__(WindowsTrayIcon)
        tray.stop_event = SimpleNamespace(is_set=Mock(return_value=False))
        tray.hwnd = 100
        tray.hicon = 200
        tray.available = False
        tray.error = ""
        tray.retry_seconds = 8.0
        tray.failure_count = 0
        tray.action_queue = queue.Queue()
        tray.win32gui = SimpleNamespace(
            NIF_ICON=1,
            NIF_MESSAGE=2,
            NIF_TIP=4,
            NIM_ADD=0,
            NIM_MODIFY=1,
            NIM_DELETE=2,
            NIM_SETVERSION=4,
            NOTIFYICON_VERSION_4=4,
            Shell_NotifyIcon=Mock(side_effect=[OSError("Explorer not ready")] * 4 + [None, None]),
        )

        self.assertFalse(tray._register_icon())
        self.assertFalse(tray.available)
        self.assertTrue(tray._register_icon())
        self.assertTrue(tray.available)
        self.assertEqual(tray.retry_seconds, 1.0)
        self.assertEqual(tray.action_queue.get_nowait(), "tray_ready")

    def test_tray_can_show_main_window_if_windows_denies_menu_focus(self):
        from breakguard_tray import WindowsTrayIcon

        tray = WindowsTrayIcon.__new__(WindowsTrayIcon)
        tray.menu_open = False
        tray.hwnd = 100
        tray.action_queue = queue.Queue()
        tray.win32con = SimpleNamespace(MF_STRING=0, MF_SEPARATOR=1)
        tray.win32gui = SimpleNamespace(
            error=OSError, CreatePopupMenu=Mock(return_value=200),
            AppendMenu=Mock(), GetCursorPos=Mock(return_value=(10, 20)),
            SetForegroundWindow=Mock(side_effect=OSError("foreground denied")),
            TrackPopupMenu=Mock(), DestroyMenu=Mock(),
        )

        tray._show_menu()

        self.assertEqual(tray.action_queue.get_nowait(), "show")
        tray.win32gui.TrackPopupMenu.assert_not_called()
        tray.win32gui.DestroyMenu.assert_called_once_with(200)
        self.assertFalse(tray.menu_open)

    def test_tray_click_defers_the_menu_outside_the_shell_callback(self):
        from breakguard_tray import WM_TRAY_MENU, WindowsTrayIcon

        tray = WindowsTrayIcon.__new__(WindowsTrayIcon)
        tray.menu_open = False
        tray.menu_pending = False
        tray.hwnd = 100
        tray.action_queue = queue.Queue()
        tray.win32con = SimpleNamespace(WM_LBUTTONDBLCLK=0x0203, WM_RBUTTONUP=0x0205, WM_CONTEXTMENU=0x007B)
        tray.win32gui = SimpleNamespace(PostMessage=Mock())
        tray._show_menu = Mock()

        tray._on_notify(0, 0, 0, 0x0205)
        tray._on_notify(0, 0, 0, 0x007B)

        tray._show_menu.assert_not_called()
        tray.win32gui.PostMessage.assert_called_once_with(100, WM_TRAY_MENU, 0, 0)
        self.assertTrue(tray._on_deferred_menu(100, WM_TRAY_MENU, 0, 0))
        tray._show_menu.assert_called_once_with()

    def test_taskbar_recreation_posts_registration_instead_of_blocking(self):
        from breakguard_tray import WindowsTrayIcon

        tray = WindowsTrayIcon.__new__(WindowsTrayIcon)
        tray.available = True
        tray.hwnd = 100
        tray.retry_message = 77
        tray.stop_event = SimpleNamespace(is_set=lambda: False)
        tray.win32gui = SimpleNamespace(PostMessage=Mock())
        tray._register_icon = Mock(return_value=True)

        self.assertTrue(tray._on_taskbar_created(0, 0, 0, 0))
        tray._register_icon.assert_not_called()
        tray.win32gui.PostMessage.assert_called_once_with(100, 77, 0, 0)
        self.assertFalse(tray.available)

    def test_tray_add_failure_reuses_the_existing_icon(self):
        from breakguard_tray import WindowsTrayIcon

        tray = WindowsTrayIcon.__new__(WindowsTrayIcon)
        tray.stop_event = SimpleNamespace(is_set=lambda: False)
        tray.hwnd = 100
        tray.hicon = 200
        tray.available = False
        tray.error = ""
        tray.retry_seconds = 8.0
        tray.failure_count = 3
        tray._registering = False
        tray.action_queue = queue.Queue()
        calls = []

        def shell(message, _data):
            calls.append(message)
            if message == 0:
                raise OSError("NIM_ADD failed")

        tray.win32gui = SimpleNamespace(
            NIF_ICON=1, NIF_MESSAGE=2, NIF_TIP=4,
            NIM_ADD=0, NIM_MODIFY=1, NIM_DELETE=2, NIM_SETVERSION=4, NOTIFYICON_VERSION_4=4,
            Shell_NotifyIcon=Mock(side_effect=shell),
        )

        self.assertTrue(tray._register_icon())
        self.assertEqual(calls, [0, 1, 4])
        self.assertTrue(tray.available)
        self.assertEqual(tray.action_queue.get_nowait(), "tray_ready")

    def test_ui_modules_import_after_split(self):
        import breakguard_app
        import breakguard_records
        import breakguard_summary
        import breakguard_view
        import breakguard_widgets
        import breakguard_window

        self.assertTrue(callable(breakguard_app.main))
        self.assertTrue(hasattr(breakguard_records, "StudyHistoryDialog"))
        self.assertTrue(hasattr(breakguard_summary, "DailySummaryDialog"))
        self.assertTrue(hasattr(breakguard_view, "ViewMixin"))
        self.assertTrue(hasattr(breakguard_window, "WindowMixin"))
        self.assertIsInstance(breakguard_widgets.IS_WINDOWS, bool)

    def test_course_row_growth_reapplies_the_windows_region(self):
        from breakguard_app import BreakGuardApp

        app = BreakGuardApp.__new__(BreakGuardApp)
        app.config = SimpleNamespace(
            break_minutes=10,
            lag_grace_minutes=20,
            lag_repeat_minutes=30,
            daily_target_minutes=600,
            available_projects=[{"id": index, "name": f"课程 {index}"} for index in range(1, 8)],
        )
        app.machine = SimpleNamespace(break_seconds=600)
        app.planner = SimpleNamespace(configure=Mock())
        app.schedule_rows = 3
        app.minimum_height = 694
        app.compact_mode = False
        app.width = app.normal_width = 428
        app.height = app.normal_height = 694
        app.normal_geometry = "428x694+100+100"
        app.root = SimpleNamespace(
            winfo_x=Mock(return_value=100),
            winfo_y=Mock(return_value=100),
            winfo_screenwidth=Mock(return_value=1920),
            winfo_screenheight=Mock(return_value=1080),
            geometry=Mock(),
            update_idletasks=Mock(),
        )
        app.build_ui = Mock()
        app.enable_acrylic = Mock()
        app.persist_window_geometry = Mock()
        app.set_status = Mock()
        app.refresh_view_state = Mock()

        app.on_schedule_settings_saved(sync=False)

        self.assertEqual(app.schedule_rows, 4)
        self.assertEqual(app.height, 748)
        app.build_ui.assert_called_once()
        app.enable_acrylic.assert_called_once()

    def test_compact_view_refreshes_an_active_course_without_summary_scope(self):
        from breakguard_view import ViewMixin

        view = ViewMixin()
        view.config = SimpleNamespace(long_study_minutes=180)
        view.planner = SimpleNamespace(
            session=SimpleNamespace(project_name="英一", started_at=1_000),
            study_elapsed=Mock(return_value=2_400),
            segment_snapshot=Mock(return_value={"active": False, "segments": [], "total_seconds": 0}),
        )
        view.canvas = Mock()
        view.buttons = {"btn_segment": Mock()}
        view.segment_status_item = None
        view.set_timer = Mock()
        view.set_tone = Mock()

        view.refresh_compact_view()

        view.set_timer.assert_called_once()
        view.canvas.itemconfigure.assert_any_call("btn_primary__label", text="结束课程")
        view.canvas.itemconfigure.assert_any_call("btn_segment__label", text="开始分段")

    def test_runtime_rollover_closes_a_stale_lag_window(self):
        from breakguard_app import BreakGuardApp

        app = BreakGuardApp.__new__(BreakGuardApp)
        app.planner = SimpleNamespace(rollover_day=Mock(return_value={
            "changed": True,
            "previous_date": "2026-08-10",
            "current_date": "2026-08-11",
            "closed_dates": ["2026-08-10"],
        }), rollover_initialized=False)
        app._save = lambda persist, saved: saved(persist(app.planner, None))
        app.store = SimpleNamespace(cancel_schedule_lag_events_before=Mock(return_value=1))
        app.fullscreen_kind = "lag"
        app.hide_fullscreen = Mock()
        app.set_status = Mock()
        app.refresh_view_state = Mock()

        app.update_day_rollover()

        app.store.cancel_schedule_lag_events_before.assert_called_once_with("2026-08-11")
        app.hide_fullscreen.assert_called_once()
        app.set_status.assert_called_once_with("新的一天已开始，昨日学习记录已自动收口")
        app.refresh_view_state.assert_called_once()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "break-guard.sqlite"
        self.store = BreakGuardStore(self.database)

    def tearDown(self):
        self.temporary.cleanup()

    def test_active_break_survives_restart(self):
        machine = BreakStateMachine(self.store, 600, 60, 300)
        session = machine.start(now=1_000)
        restored = BreakStateMachine(BreakGuardStore(self.database), 600, 60, 300)
        self.assertEqual(restored.session.session_id, session.session_id)
        self.assertEqual(restored.snapshot(now=1_100)["remaining"], 500)

    def test_thresholds_are_persisted(self):
        machine = BreakStateMachine(self.store, 600, 60, 300)
        machine.start(now=1_000)
        self.assertTrue(machine.snapshot(now=1_661)["warning_due"])
        machine.mark_warning_sent()
        restored = BreakStateMachine(BreakGuardStore(self.database), 600, 60, 300)
        self.assertFalse(restored.snapshot(now=1_661)["warning_due"])
        self.assertTrue(restored.snapshot(now=1_901)["unfocused_due"])

    def test_outbox_deduplicates_event_ids(self):
        first = self.store.enqueue_event("unfocused", {"overdueSeconds": 300}, "session_unfocused")
        second = self.store.enqueue_event("unfocused", {"overdueSeconds": 301}, "session_unfocused")
        self.assertEqual(first, second)
        self.assertEqual(self.store.pending_count(), 1)

    def test_retry_state_survives_restart(self):
        event_id = self.store.enqueue_event("break_started", {}, "session_started")
        self.store.mark_retry(event_id, 2, 30, "offline")
        restarted = BreakGuardStore(self.database)
        self.assertEqual(restarted.pending_count(), 1)

    def test_transient_failure_remains_pending_after_many_attempts(self):
        event_id = self.store.enqueue_event("class_completed", {}, "offline_class_completed")
        self.store.mark_retry(event_id, 100, 600, "timed out")

        restarted = BreakGuardStore(self.database)

        self.assertEqual(restarted.pending_count(), 1)
        self.assertEqual(restarted.failed_count(), 0)

    def test_startup_recovers_legacy_transient_failures_only(self):
        transient_id = self.store.enqueue_event("class_completed", {}, "legacy_timeout_event")
        permanent_id = self.store.enqueue_event("class_completed", {}, "legacy_auth_event")
        self.store.mark_failed(transient_id, "timed out")
        self.store.mark_failed(permanent_id, "HTTP 401")

        restarted = BreakGuardStore(self.database)

        self.assertEqual(restarted.pending_count(), 1)
        self.assertEqual(restarted.failed_count(), 1)
        self.assertEqual(restarted.next_due_event()["event_id"], transient_id)

    def test_successful_connectivity_probe_expedites_pending_events(self):
        event_id = self.store.enqueue_event("class_completed", {}, "delayed_event")
        self.store.mark_retry(event_id, 4, 600, "offline")
        config = Config(server_url="http://unused.test", token="test-token")
        worker = SyncWorker(config, self.store, queue.Queue())
        worker.store.expedite_pending_events(now=1000)

        event = self.store.next_due_event(now=1000)

        self.assertEqual(event["event_id"], event_id)

    def test_config_pull_applies_only_when_payload_changes(self):
        payload = {
            "config": {"dailyTargetMinutes": 400, "breakMinutes": 10},
            "projects": [{"id": 19, "name": "信号与系统"}],
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        messages = queue.Queue()
        worker = SyncWorker(
            Config(server_url=f"http://127.0.0.1:{server.server_port}", token="test-token"),
            self.store,
            messages,
        )
        try:
            self.assertTrue(worker._pull_schedule_config())
            first = messages.get_nowait()
            self.assertEqual(first["type"], "schedule_config")
            self.assertTrue(worker._pull_schedule_config())
            self.assertTrue(messages.empty())
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_config_pull_failure_uses_bounded_backoff(self):
        worker = SyncWorker(
            Config(server_url="http://127.0.0.1:1", token="test-token"),
            self.store,
            queue.Queue(),
        )
        with patch("breakguard_sync.time.time", return_value=1_000):
            self.assertFalse(worker._pull_schedule_config())
        self.assertEqual(worker.config_pull_failures, 1)
        self.assertEqual(worker.next_config_pull_at, 1_015)

    def test_offline_event_is_delivered_after_server_recovers(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, _format, *_args):
                return

        event_id = self.store.enqueue_event(
            "class_completed",
            {
                "startedAt": "2026-07-23T01:00:00Z",
                "endedAt": "2026-07-23T01:40:00Z",
                "payload": {"projectId": 19, "durationSeconds": 2400},
            },
            "offline_then_recovered",
        )
        unavailable = SyncWorker(
            Config(server_url="http://127.0.0.1:1", token="test-token"),
            self.store,
            queue.Queue(),
        )
        self.assertTrue(unavailable._deliver_next_event())
        self.assertEqual(self.store.pending_count(), 1)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            self.store.expedite_pending_events()
            recovered = SyncWorker(
                Config(server_url=f"http://127.0.0.1:{server.server_port}", token="test-token"),
                self.store,
                queue.Queue(),
            )
            self.assertTrue(recovered._deliver_next_event())
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

        self.assertEqual(self.store.pending_count(), 0)
        self.assertEqual(received[0]["eventId"], event_id)

    def test_permanent_sync_failure_stops_retrying(self):
        event_id = self.store.enqueue_event("break_started", {}, "invalid_token_event")
        self.store.mark_failed(event_id, "HTTP 401")
        restarted = BreakGuardStore(self.database)
        self.assertEqual(restarted.pending_count(), 0)
        self.assertEqual(restarted.failed_count(), 1)

    def test_meal_pause_cancels_pending_schedule_lag_events(self):
        self.store.enqueue_event("schedule_lag", {}, "schedule_lag_pending")
        self.store.enqueue_event("class_started", {}, "class_started_pending")
        self.assertEqual(self.store.cancel_pending_events("schedule_lag"), 1)
        self.assertEqual(self.store.pending_count(), 1)

    def test_rollover_cancels_only_stale_schedule_lag_events(self):
        self.store.enqueue_event(
            "schedule_lag",
            {"payload": {"sessionDate": "2026-08-10"}},
            "schedule_lag_2026-08-10_100_0",
        )
        self.store.enqueue_event(
            "schedule_lag",
            {"payload": {"sessionDate": "2026-08-11"}},
            "schedule_lag_2026-08-11_100_0",
        )

        self.assertEqual(self.store.cancel_schedule_lag_events_before("2026-08-11"), 1)
        self.assertEqual(self.store.pending_count(), 1)

    def test_secret_round_trip(self):
        protected = protect_secret("local-test-token")
        self.assertNotIn("local-test-token", protected)
        self.assertEqual(unprotect_secret(protected), "local-test-token")

    def planner(self):
        return StudyPlanner(self.store, 10, 20, 30, 200)

    def planner_with_target(self, target_minutes: int):
        return StudyPlanner(self.store, 10, 20, 30, target_minutes)

    def test_course_completion_persists_daily_progress(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        session = planner.start_study(start, project_id=19, project_name="信号与系统")
        completed, duration = planner.complete_study(start + 50 * 60)
        self.assertEqual(completed.session_id, session.session_id)
        self.assertEqual(duration, 3000)
        restarted = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        summary = restarted.summary(start + 3600)
        self.assertEqual(summary["session_count"], 1)
        self.assertEqual(summary["study_seconds"], 3000)

    def test_active_course_survives_restart(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner()
        session = planner.start_study(start, project_id=19, project_name="信号与系统")
        restored = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertEqual(restored.session.session_id, session.session_id)
        self.assertEqual(restored.study_elapsed(start + 600), 600)

    def test_course_uses_actual_elapsed_time_without_fixed_length(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        self.assertEqual(planner.study_elapsed(start + 75 * 60), 4500)
        self.assertIsNotNone(planner.session)
        _session, duration = planner.complete_study(start + 75 * 60)
        self.assertEqual(duration, 4500)

    def test_sleep_or_lock_gap_is_excluded_from_active_course(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        guard = RuntimeActivityGuard(long_gap_seconds=90)
        guard.observe(start)

        excluded = guard.observe(start + 10 * 60)
        planner.exclude_inactive_time(excluded, start + 10 * 60)

        self.assertEqual(excluded, 599)
        self.assertEqual(planner.study_elapsed(start + 10 * 60), 1)

    def test_session_lock_is_excluded_when_ticks_continue(self):
        guard = RuntimeActivityGuard(long_gap_seconds=90)
        guard.observe(1_000, locked=False)
        guard.observe(1_001, locked=True)
        guard.observe(1_060, locked=True)

        self.assertEqual(guard.observe(1_121, locked=False), 120)

    def test_long_course_can_be_saved_with_a_confirmed_shorter_duration(self):
        start = datetime(2026, 8, 10, 8, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=20, project_name="英一")

        _session, duration = planner.complete_study(
            start + 4 * 60 * 60,
            duration_override_seconds=30 * 60,
        )

        self.assertEqual(duration, 30 * 60)
        record = self.store.list_daily_study_sessions("2026-08-10")[0]
        self.assertEqual(record["duration_seconds"], 30 * 60)
        self.assertEqual(record["ended_at"], start + 30 * 60)

    def test_completed_session_can_be_corrected_then_deleted(self):
        start = datetime(2026, 8, 10, 8, 0).timestamp()
        planner = self.planner()
        session = planner.start_study(start, project_id=20, project_name="英一")
        planner.complete_study(start + 90 * 60)

        before, after = self.store.update_study_session_duration(session.session_id, 30 * 60)

        self.assertEqual(before["duration_seconds"], 90 * 60)
        self.assertEqual(after["duration_seconds"], 30 * 60)
        self.assertEqual(self.store.daily_study_summary("2026-08-10")["study_seconds"], 30 * 60)

        deleted = self.store.delete_study_session(session.session_id)

        self.assertEqual(deleted["duration_seconds"], 30 * 60)
        self.assertEqual(self.store.list_daily_study_sessions("2026-08-10"), [])
        self.assertEqual(self.store.daily_study_summary("2026-08-10")["study_seconds"], 0)

    def test_schedule_payload_includes_long_session_threshold(self):
        from breakguard_app import BreakGuardApp

        app = BreakGuardApp.__new__(BreakGuardApp)
        app.config = SimpleNamespace(
            daily_target_minutes=400,
            long_study_minutes=180,
            break_minutes=10,
            lag_grace_minutes=20,
            lag_repeat_minutes=30,
        )

        self.assertEqual(app.schedule_config_payload()["longStudyMinutes"], 180)

    def test_course_segments_persist_until_the_total_timer_ends(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")

        first_start = planner.start_segment(start + 5 * 60)
        self.assertTrue(first_start["active"])
        self.assertEqual(first_start["next_sequence_number"], 1)

        restored = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertTrue(restored.segment_snapshot(start + 8 * 60)["active"])
        first = restored.finish_segment(start + 15 * 60)
        self.assertEqual(first["duration_seconds"], 600)

        restored.start_segment(start + 20 * 60)
        restored.start_segment(start + 22 * 60)
        second = restored.finish_segment(start + 25 * 60)
        self.assertEqual(second["duration_seconds"], 300)
        snapshot = restored.segment_snapshot(start + 30 * 60)
        self.assertFalse(snapshot["active"])
        self.assertEqual([item["duration_seconds"] for item in snapshot["segments"]], [600, 300])
        self.assertEqual(snapshot["total_seconds"], 900)

        restarted = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertEqual(len(restarted.segment_snapshot(start + 30 * 60)["segments"]), 2)
        restarted.complete_study(start + 40 * 60)
        after_completion = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertEqual(after_completion.segment_snapshot()["segments"], [])

    def test_progress_uses_study_time(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner_with_target(120)
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 30 * 60)
        summary = planner.summary(start + 31 * 60)
        self.assertEqual(summary["study_seconds"], 1800)
        self.assertEqual(summary["target_minutes"], 120)
        self.assertEqual(summary["progress"], 0.25)

    def test_end_day_persists_summary_and_suppresses_lag_reminders(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner_with_target(120)
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 40 * 60)
        planner.start_study(start + 50 * 60, project_id=20, project_name="高等数学")
        planner.complete_study(start + 80 * 60)

        summary = planner.end_day(start + 90 * 60, [19, 20])

        self.assertTrue(summary["day_ended"])
        self.assertEqual(summary["study_seconds"], 70 * 60)
        self.assertEqual(summary["session_count"], 2)
        self.assertEqual(summary["completion_percent"], 58.3)
        self.assertEqual(
            [(item["project_name"], item["study_seconds"]) for item in summary["project_breakdown"]],
            [("信号与系统", 40 * 60), ("高等数学", 30 * 60)],
        )

        restarted = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 120)
        self.assertTrue(restarted.summary(start + 200 * 60)["day_ended"])
        self.assertEqual(restarted.lag_snapshot(start + 200 * 60)["reason"], "day_ended")

    def test_starting_again_reopens_an_ended_day(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        planner.end_day(start, [19])
        self.assertTrue(planner.summary(start)["day_ended"])

        planner.start_study(start + 60, project_id=19, project_name="信号与系统")

        self.assertFalse(planner.summary(start + 120)["day_ended"])

    def test_active_course_time_is_included_in_progress(self):
        start = datetime(2026, 7, 12, 9, 0).timestamp()
        planner = self.planner_with_target(60)
        planner.start_study(start, project_id=19, project_name="信号与系统")
        summary = planner.summary(start + 15 * 60)
        self.assertEqual(summary["study_seconds"], 900)
        self.assertEqual(summary["progress"], 0.25)

    def test_reaching_time_target_suppresses_progress_warning(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner_with_target(50)
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 50 * 60)
        self.assertFalse(planner.lag_snapshot(start + 180 * 60)["due"])

    def test_user_can_select_and_complete_any_project(self):
        start = datetime(2026, 7, 12, 10, 0).timestamp()
        planner = self.planner()
        planner.select_project(19, start)
        session = planner.start_study(start, project_id=19, project_name="信号与系统")
        self.assertEqual(session.project_id, 19)
        self.assertEqual(session.sequence_number, 1)
        planner.complete_study(start + 50 * 60)
        self.assertEqual(planner.summary(start + 51 * 60, [19, 20])["selected_project_id"], 19)
        self.assertEqual(planner.summary(start + 51 * 60, [19, 20])["session_count"], 1)

    def test_selected_project_survives_restart(self):
        now = datetime(2026, 7, 12, 8, 0).timestamp()
        self.planner().select_project(19, now)
        restored = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertEqual(restored.summary(now, [18, 19])["selected_project_id"], 19)

    def test_lag_reminder_repeats_only_after_cooldown(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 50 * 60)
        due = start + 81 * 60
        snapshot = planner.lag_snapshot(due)
        self.assertTrue(snapshot["due"])
        self.assertEqual(snapshot["project_id"], 19)
        planner.mark_lag_reminded(19, due)
        self.assertFalse(planner.lag_snapshot(due + 29 * 60)["due"])
        self.assertTrue(planner.lag_snapshot(due + 31 * 60)["due"])

    def test_switching_projects_does_not_repeat_the_same_lag_warning(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 50 * 60)
        due = start + 81 * 60

        self.assertTrue(planner.lag_snapshot(due, [19, 20])["due"])
        planner.mark_lag_reminded(19, due)
        planner.select_project(20, due + 1)

        self.assertFalse(planner.lag_snapshot(due + 2, [19, 20])["due"])
        self.assertTrue(planner.lag_snapshot(due + 31 * 60, [19, 20])["due"])

    def test_starting_study_resets_the_lag_reminder_cycle(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 50 * 60)
        first_due = start + 81 * 60
        planner.mark_lag_reminded(19, first_due)

        planner.start_study(first_due + 60, project_id=20, project_name="高等数学")
        planner.complete_study(first_due + 11 * 60)
        next_due = first_due + 42 * 60

        self.assertTrue(planner.lag_snapshot(next_due, [19, 20])["due"])

    def test_day_rollover_closes_an_unfinished_day_and_starts_clean(self):
        start = datetime(2026, 7, 12, 22, 0).timestamp()
        planner = self.planner()
        planner.observed_date = "2026-07-12"
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 40 * 60)

        rollover = planner.rollover_day(datetime(2026, 7, 13, 0, 1).timestamp())

        self.assertTrue(rollover["changed"])
        self.assertEqual(rollover["closed_dates"], ["2026-07-12"])
        self.assertIsNotNone(self.store.study_day_closure("2026-07-12"))
        self.assertFalse(planner.lag_snapshot(datetime(2026, 7, 13, 8, 0).timestamp(), [19])["due"])

    def test_meal_pause_suppresses_progress_warning_until_next_course(self):
        now = datetime(2026, 7, 12, 12, 0).timestamp()
        planner = self.planner()
        planner.set_pause("午饭", now)
        self.assertFalse(planner.lag_snapshot(now)["due"])
        planner.select_project(19, now + 30 * 60)
        self.assertEqual(planner.summary(now + 30 * 60)["paused_label"], "午饭")
        self.assertFalse(planner.lag_snapshot(now + 30 * 60)["due"])
        planner.start_study(now + 60 * 60, project_id=19, project_name="信号与系统")
        self.assertEqual(planner.summary(now + 60 * 60)["paused_label"], "")

    def test_completed_meal_pause_is_excluded_from_inactive_time(self):
        start = datetime(2026, 7, 12, 8, 0).timestamp()
        planner = self.planner()
        planner.start_study(start, project_id=19, project_name="信号与系统")
        planner.complete_study(start + 50 * 60)
        planner.set_pause("午饭", start + 55 * 60)
        planner.select_project(20, start + 100 * 60)

        restarted = StudyPlanner(BreakGuardStore(self.database), 10, 20, 30, 200)
        self.assertEqual(restarted.summary(start + 100 * 60)["paused_label"], "午饭")
        restarted.clear_pause(start + 130 * 60)

        self.assertFalse(restarted.lag_snapshot(start + 154 * 60)["due"])
        snapshot = restarted.lag_snapshot(start + 156 * 60)
        self.assertTrue(snapshot["due"])
        self.assertEqual(snapshot["inactive_minutes"], 31)
        self.assertEqual(snapshot["behind_minutes"], 1)


if __name__ == "__main__":
    unittest.main()
