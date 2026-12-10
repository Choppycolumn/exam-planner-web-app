from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from breakguard_activity import RuntimeActivityGuard, SessionLockMonitor, UiWatchdog
from breakguard_app import BreakGuardApp
from breakguard_config import Config
from breakguard_state import BreakStateMachine
from breakguard_storage import BreakGuardStore
from breakguard_study import StudyPlanner
from breakguard_sync import SyncWorker


class ResponsiveSaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "study.sqlite"
        app = self.app = BreakGuardApp.__new__(BreakGuardApp)
        app.store = BreakGuardStore(self.database)
        app.config = Config("", "")
        app.planner = StudyPlanner(app.store, 10, 20, 30, 400)
        app.machine = BreakStateMachine(app.store, 600, 60, 300)
        app.client = SyncWorker(app.config, app.store, queue.Queue())
        app.save_executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(app.save_executor.shutdown)
        app.pending_save = app.pending_save_label = None
        app.cancel_break_after_save = False
        app.queued_click = None
        app.compact_mode = False
        app.last_save_error_at = float("-inf")
        app.exit_after_save = False
        app.canvas = app.fullscreen_canvas = None
        app.set_status = Mock()
        app.refresh_view_state = Mock()
        app.hide_fullscreen = Mock()

    def test_end_break_lets_readers_run_while_writer_is_blocked(self):
        app = self.app
        session = app.machine.start()
        entered = threading.Event()
        atomic_write = app.store.atomic_write

        def track_writer():
            entered.set()
            return atomic_write()

        with closing(sqlite3.connect(self.database)) as writer, patch.object(
            app.store, "atomic_write", side_effect=track_writer,
        ):
            writer.execute("BEGIN IMMEDIATE")
            try:
                app.cancel_break()
                self.assertTrue(entered.wait(2))
                self.assertFalse(app.pending_save[0].done())
                self.assertEqual(app.store.load_session()["session_id"], session.session_id)
                self.assertEqual(app.planner.summary()["session_count"], 0)
                app._finish_pending_save()
                app.hide_fullscreen.assert_not_called()
            finally:
                writer.rollback()
        app.pending_save[0].result(timeout=3)
        app._finish_pending_save()
        self.assertIsNone(app.machine.session)
        self.assertIsNone(app.store.load_session())
        self.assertEqual(app.store.next_due_event()["event_id"], f"{session.session_id}_completed")
        app.hide_fullscreen.assert_called_once()

    def test_failed_write_rolls_back_both_break_and_outbox(self):
        app = self.app
        session = app.machine.start()
        enqueue = app.client.post_event

        def fail_after_enqueue(*args, **kwargs):
            enqueue(*args, **kwargs)
            raise sqlite3.OperationalError("simulated save failure")

        with patch.object(app.client, "post_event", side_effect=fail_after_enqueue):
            app.cancel_break()
            with self.assertRaises(sqlite3.OperationalError):
                app.pending_save[0].result(timeout=3)
            with patch("breakguard_app.log_error") as report:
                app._finish_pending_save()
                report.assert_called_once()
        self.assertEqual(app.machine.session.session_id, session.session_id)
        self.assertEqual(app.store.load_session()["session_id"], session.session_id)
        self.assertEqual(app.store.pending_count(), 0)
        app.hide_fullscreen.assert_not_called()

    def test_finishing_study_commits_study_break_and_outbox(self):
        app = self.app
        app.exit_compact_mode = Mock()
        app.web_access = Mock(blocked=True)
        now = time.time()
        session = app.planner.start_study(now - 1200, project_id=2, project_name="Test course")
        app.finish_study()
        app.pending_save[0].result(timeout=3)
        app._finish_pending_save()
        self.assertIsNone(app.planner.session)
        self.assertIsNone(app.store.load_study_session())
        self.assertEqual(app.store.study_session(session.session_id)["duration_seconds"], 1200)
        self.assertEqual(app.store.load_session()["session_id"], app.machine.session.session_id)
        self.assertEqual(app.store.pending_count(), 2)
        app.exit_compact_mode.assert_called_once()

    def test_click_during_save_is_replayed_after_the_save(self):
        app = self.app
        app.pending_save = (Mock(), None, None, None, None)
        app.root = Mock()
        ran = []
        self.assertTrue(app._defer_click(lambda: ran.append("clicked")))
        self.assertEqual(ran, [])
        app.pending_save = None
        app._replay_deferred_click()
        app.root.after.assert_called_once()
        self.assertEqual(app.root.after.call_args.args[0], 0)
        app.root.after.call_args.args[1]()
        self.assertEqual(ran, ["clicked"])
        self.assertIsNone(app.queued_click)

    def test_schedule_repaint_does_not_recreate_tiles(self):
        from breakguard_view import ViewMixin

        view = ViewMixin()
        view.width = 428
        view.canvas = Mock()
        view.canvas.create_text.return_value = 11
        view.planner = Mock()
        view.planner.session = None
        view.planner.cached_summary.return_value = {
            "selected_project_id": 1,
            "study_seconds": 0,
            "target_minutes": 400,
            "progress": 0,
            "day_ended": False,
            "paused_label": "",
        }
        view.config = Mock(available_projects=[{"id": 1, "name": "英语"}])
        view._schedule_signature = (428, ((1, "英语"),))
        view._schedule_items = {1: {"surface": 1, "marker": 2, "name": 3, "state": 4}}

        view.draw_schedule(view.planner.cached_summary())

        view.canvas.create_text.assert_not_called()
        view.canvas.delete.assert_not_called()
        view.canvas.itemconfigure.assert_called()

    def test_tick_does_not_wait_for_session_lock_or_lag_reads(self):
        app = self.app
        app.web_access = Mock(blocked=False)
        app.last_web_access_blocked = False
        app.activity_guard = RuntimeActivityGuard()
        app.session_monitor = Mock()
        app.session_monitor.is_locked.return_value = False
        app.pending_excluded_seconds = 0
        app.last_rollover_check = time.time()
        app.last_lag_check = 0
        app.exiting = False
        app.root = Mock()
        app.planner.session = None
        app.machine.session = None
        started = threading.Event()

        def slow_lag(*_args, **_kwargs):
            started.set()
            time.sleep(0.6)
            return {"due": False}

        app.planner.lag_snapshot = slow_lag
        started_at = time.monotonic()
        app.tick()
        self.assertLess(time.monotonic() - started_at, 0.3)
        app.session_monitor.is_locked.assert_called()
        self.assertTrue(started.wait(1))
        app.root.after.assert_called_once()

    def test_session_lock_sampler_stays_off_the_caller_thread(self):
        started = threading.Event()
        release = threading.Event()

        def block():
            started.set()
            release.wait(3)
            return True

        with patch("breakguard_activity.windows_session_locked", side_effect=block):
            monitor = SessionLockMonitor(interval=0.05, stale_after=30)
            try:
                monitor.start()
                started_at = time.monotonic()
                self.assertFalse(monitor.is_locked())
                self.assertLess(time.monotonic() - started_at, 0.2)
                self.assertTrue(started.wait(1))
                monitor._sampled_at = time.monotonic() - 31
                self.assertTrue(monitor.is_locked())
            finally:
                release.set()
                monitor.close()
                monitor._thread.join(timeout=2)

    def test_bring_to_front_stays_on_tk_primitives(self):
        from breakguard_widgets import bring_to_front

        window = Mock()
        started_at = time.monotonic()
        bring_to_front(window)
        self.assertLess(time.monotonic() - started_at, 0.3)
        window.deiconify.assert_called_once()
        window.lift.assert_called_once()
        window.attributes.assert_called_once_with("-topmost", True)
        window.focus_force.assert_not_called()
        self.assertNotIn("SetForegroundWindow", bring_to_front.__code__.co_names)
        self.assertNotIn("MessageBeep", bring_to_front.__code__.co_names)
        self.assertNotIn("focus_force", bring_to_front.__code__.co_names)

    def test_display_summary_backs_off_while_sqlite_is_locked(self):
        calls = []

        def locked(*_args, **_kwargs):
            calls.append(time.monotonic())
            raise sqlite3.OperationalError("database is locked")

        self.app.planner.summary = locked
        first = self.app.planner.summary_for_display()
        second = self.app.planner.summary_for_display()
        self.assertEqual(len(calls), 1)
        self.assertTrue(first.get("stale"))
        self.assertEqual(second["date"], first["date"])

    def test_short_reads_do_not_inherit_the_writer_busy_timeout(self):
        seen = []
        real_connect = sqlite3.connect

        def spy(database, timeout=5.0, *args, **kwargs):
            seen.append(timeout)
            return real_connect(database, timeout=timeout, *args, **kwargs)

        with patch("breakguard_storage.sqlite3.connect", side_effect=spy):
            with self.app.store.short_reads(0.05):
                self.app.store.daily_study_summary("2026-12-08")
            self.app.store.load_session()
        self.assertGreaterEqual(len(seen), 2)
        self.assertLessEqual(seen[0], 0.05)
        self.assertGreaterEqual(seen[-1], 5)

    def test_watchdog_reports_ui_stack_once_per_stall(self):
        watchdog = UiWatchdog(threshold=0.01)
        reported = threading.Event()
        with patch("breakguard_activity.logger.warning", side_effect=lambda *_: reported.set()) as warning:
            watchdog.start()
            try:
                self.assertTrue(reported.wait(2.5))
                self.assertIn("reported.wait", warning.call_args.args[2])
            finally:
                watchdog.close()
                watchdog.thread.join(timeout=2)
