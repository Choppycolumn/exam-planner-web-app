from __future__ import annotations

import queue
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from tkinter import Canvas, Tk, Toplevel, messagebox

from breakguard_activity import RuntimeActivityGuard, SessionLockMonitor, UiWatchdog
from breakguard_config import Config
from breakguard_instance import SingleInstance
from breakguard_logging import log_error, logger
from breakguard_records import StudyHistoryDialog, StudyMinutesDialog
from breakguard_runtime import DATABASE_FILE, ICON_FILE
from breakguard_settings import ScheduleSettingsDialog
from breakguard_state import BreakStateMachine, utc_iso
from breakguard_storage import BreakGuardStore
from breakguard_study import StudyPlanner, local_date
from breakguard_summary import DailySummaryDialog
from breakguard_sync import SyncWorker
from breakguard_tray import WindowsTrayIcon
from breakguard_view import ViewMixin
from breakguard_web_access import WebAccessGuard
from breakguard_widgets import CanvasButton, bring_to_front, clamp_window_to_screen, geometry_with_size, saved_window_size
from breakguard_window import WindowMixin
from liquid_style import LIQUID


class BreakGuardApp(WindowMixin, ViewMixin):
    def __init__(self, instance: SingleInstance, tray_actions: "queue.Queue[str]"):
        self.instance = instance
        self.tray_actions = tray_actions
        self.config = Config.load()
        self.store = BreakGuardStore(DATABASE_FILE)
        self.machine = BreakStateMachine(self.store, self.config.break_minutes * 60, self.config.notify_after_seconds, self.config.unfocused_after_seconds)
        self.planner = StudyPlanner(
            self.store,
            self.config.break_minutes,
            self.config.lag_grace_minutes,
            self.config.lag_repeat_minutes,
            self.config.daily_target_minutes,
        )
        self.web_access = WebAccessGuard(lambda: self.machine.session if not self.planner.session else None)
        self.last_web_access_blocked = False
        self.ui_messages: queue.Queue[str] = queue.Queue()
        self.client = SyncWorker(self.config, self.store, self.ui_messages)
        self.save_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="BreakGuardSave")
        self.pending_save = None
        self.pending_save_label = None
        self.cancel_break_after_save = False
        self.queued_click = None
        self.last_save_error_at = float("-inf")
        self.exit_after_save = False
        self.ui_watchdog = UiWatchdog()
        self.session_monitor = SessionLockMonitor()
        self._lag_check_future = None

        self.root = Tk()
        self.root.report_callback_exception = self.report_callback_exception
        self.root.title(os.environ.get("BREAK_GUARD_WINDOW_TITLE", "休息守护"))
        self.minimum_width = 428
        self.schedule_rows = self.schedule_row_count()
        self.minimum_height = self.preferred_height()
        self.normal_width, self.normal_height = saved_window_size(self.config.window_geometry, self.minimum_width, self.minimum_height)
        self.normal_geometry = geometry_with_size(self.config.window_geometry, self.normal_width, self.normal_height)
        self.compact_mode = bool(self.planner.session)
        self.width, self.height = self.compact_dimensions() if self.compact_mode else (self.normal_width, self.normal_height)
        self.root.geometry(geometry_with_size(self.config.window_geometry, self.width, self.height))
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", self.config.always_on_top)
        self.root.attributes("-alpha", min(0.995, max(0.985, self.config.opacity)))
        self.root.configure(bg=LIQUID.bg_bottom)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<ButtonPress-1>", self.start_drag)
        self.root.bind("<B1-Motion>", self.drag)
        self.root.bind("<ButtonRelease-1>", self.stop_drag)
        self.root.bind("<Motion>", self.update_resize_cursor)

        self.canvas: Canvas | None = None
        self.timer_item = self.subtitle_item = self.status_item = self.state_dot = None
        self.progress_item = self.target_item = self.primary_label_item = None
        self.segment_status_item = None
        self.button_commands = []
        self.buttons: dict[str, CanvasButton] = {}
        self.drag_offset = (0, 0)
        self.dragging = False
        self.resize_edge = ""
        self.resize_origin = None
        self.resize_target = None
        self.resize_preview: Toplevel | None = None
        self.resize_preview_canvas: Canvas | None = None
        self.resize_preview_border = None
        self.last_resize_update = 0.0
        self.hidden_to_tray = False
        self.exiting = False
        self.fullscreen: Toplevel | None = None
        self.fullscreen_canvas: Canvas | None = None
        self.fullscreen_timer_item = None
        self.fullscreen_kind = ""
        self.settings_dialog = None
        self.summary_dialog = None
        self.history_dialog = None
        self.last_fullscreen_raise = 0.0
        self.last_rollover_check = 0.0
        self.last_lag_check = 0.0
        self.last_summary_refresh = 0.0
        self._summary_future = None
        self.activity_guard = RuntimeActivityGuard()
        self.pending_excluded_seconds = 0

        self.enable_acrylic()
        self.build_ui()
        self.root.update_idletasks()
        clamp_window_to_screen(self.root, self.width, self.height)
        self.root.update_idletasks()
        self.persist_window_geometry()
        self.tray = WindowsTrayIcon(ICON_FILE, self.tray_actions)
        if not self.tray.available:
            self.set_status("系统托盘正在连接，恢复后可自动隐藏")
        self.refresh_view_state()
        self.web_access.start_background()
        self.client.start()
        self.session_monitor.start()
        self.poll_queues()
        self.tick()

    def _save_in_progress(self) -> bool:
        if self.pending_save is None:
            return False
        self.set_status("正在保存，请稍候")
        return True

    def _defer_click(self, action) -> bool:
        """Remember the latest click instead of discarding it while a save runs."""
        if getattr(self, "pending_save", None) is None:
            return False
        self.queued_click = action
        self.set_status("正在保存，完成后会继续这次操作")
        return True

    def _replay_deferred_click(self) -> None:
        action = getattr(self, "queued_click", None)
        self.queued_click = None
        if action is None:
            return
        after = getattr(getattr(self, "root", None), "after", None)
        if after is None:
            action()
            return
        after(0, action)

    def _save(self, operation, on_saved, *, label=None, on_error=None) -> None:
        if self._save_in_progress():
            return
        # Only committed state is visible to Tk. Workers never call widgets.
        planner, machine = copy(self.planner), copy(self.machine)
        planner.session = deepcopy(planner.session)
        machine.session = deepcopy(machine.session)

        def persist():
            with self.store.atomic_write():
                return operation(planner, machine)

        self.pending_save = (self.save_executor.submit(persist), planner, machine, on_saved, on_error)
        self.pending_save_label = label
        if label:
            self.set_status(label)
            self._show_pending_save()

    def _show_pending_save(self) -> None:
        if not self.pending_save_label and not self.cancel_break_after_save:
            return
        if self.canvas is not None:
            self.canvas.itemconfigure("btn_primary__label", text="正在保存")
        if self.fullscreen_canvas is not None and self.fullscreen_timer_item is not None:
            self.fullscreen_canvas.itemconfigure(self.fullscreen_timer_item, text="正在保存，请稍候")

    def _finish_pending_save(self) -> None:
        if self.pending_save is None:
            return
        future, planner, machine, on_saved, on_error = self.pending_save
        if not future.done():
            return
        self.pending_save = None
        self.pending_save_label = None
        try:
            result = future.result()
        except Exception as exc:
            self.last_save_error_at = time.monotonic()
            log_error("Break Guard local save failed", exc)
            self.refresh_view_state()
            self.set_status("保存失败，请重试")
            if self.compact_mode and self.canvas is not None:
                self.canvas.itemconfigure("btn_primary__label", text="保存失败，重试")
            if self.fullscreen_canvas is not None and self.fullscreen_timer_item is not None:
                self.fullscreen_canvas.itemconfigure(self.fullscreen_timer_item, text="保存失败，请再点一次")
            if on_error:
                on_error()
            self.exit_after_save = False
            self._replay_deferred_click()
            return
        self.planner.session = planner.session
        self.planner.observed_date = planner.observed_date
        self.planner.rollover_initialized = planner.rollover_initialized
        self.machine.session = machine.session
        on_saved(result)
        if self.exit_after_save:
            self.quit_app()
            return
        self._replay_deferred_click()

    def project_ids(self) -> list[int]:
        return [int(project["id"]) for project in self.config.available_projects[:12] if int(project.get("id", 0)) > 0]
    def project_by_id(self, project_id: int) -> dict:
        projects = [project for project in self.config.available_projects if int(project.get("id", 0)) > 0]
        if not projects:
            return {"id": 0, "name": "待分配", "color": "#64748b"}
        return next((project for project in projects if int(project["id"]) == int(project_id)), projects[0])
    def select_current_project(self, project_id: int) -> None:
        if self._defer_click(lambda: self.select_current_project(project_id)):
            return
        if self.planner.session:
            self.set_status("课程进行中，结束后再切换当前课程")
            return
        def saved(selected):
            project = self.project_by_id(selected)
            self.set_status(f"已选择课程：{project['name']}")
            self.refresh_view_state()

        self._save(lambda planner, _: planner.select_project(project_id), saved)
    def schedule_config_payload(self) -> dict:
        return {
            "dailyTargetMinutes": self.config.daily_target_minutes,
            "longStudyMinutes": self.config.long_study_minutes,
            "breakMinutes": self.config.break_minutes,
            "lagGraceMinutes": self.config.lag_grace_minutes,
            "lagRepeatMinutes": self.config.lag_repeat_minutes,
        }
    def sync_schedule_config(self) -> None:
        payload = self.schedule_config_payload()
        event_id = f"schedule_config_{int(time.time() * 1000)}"
        def enqueue():
            try:
                self.client.post_event("schedule_config_updated", event_id, note="桌面端更新每日学习设置", payload=payload)
            except Exception as exc:
                log_error("Could not queue settings sync", exc)
                self.ui_messages.put("学习设置已保存在本地，未加入网站同步，请重新保存")

        self.save_executor.submit(enqueue)
    def apply_remote_schedule(self, message: dict) -> None:
        config = message.get("config") or {}
        projects = message.get("projects") or []
        self.config.daily_target_minutes = max(30, min(960, int(config.get("dailyTargetMinutes", self.config.daily_target_minutes))))
        self.config.long_study_minutes = max(60, min(720, int(config.get("longStudyMinutes", self.config.long_study_minutes))))
        self.config.break_minutes = max(1, min(60, int(config.get("breakMinutes", self.config.break_minutes))))
        self.config.lag_grace_minutes = max(0, min(180, int(config.get("lagGraceMinutes", self.config.lag_grace_minutes))))
        self.config.lag_repeat_minutes = max(5, min(180, int(config.get("lagRepeatMinutes", self.config.lag_repeat_minutes))))
        self.config.available_projects = [
            {"id": int(item["id"]), "name": str(item["name"]), "color": str(item.get("color", "#2563eb"))}
            for item in projects if isinstance(item, dict) and item.get("id") and item.get("name")
        ]
        self.config.save()
        self.on_schedule_settings_saved(sync=False)
        self.set_status("已从网站同步课程与每日学习目标")
    def primary_action(self) -> None:
        if self.planner.session:
            self.finish_study(auto=False)
        elif self.machine.session:
            self.cancel_break()
        else:
            self.start_study()

    def toggle_segment(self) -> None:
        if self._defer_click(self.toggle_segment):
            return
        if not self.planner.session:
            self.set_status("请先开始课程")
            return
        snapshot = self.planner.segment_snapshot()
        now = time.time()

        def persist(planner, _):
            return planner.finish_segment(now) if snapshot["active"] else planner.start_segment(now)

        def saved(result):
            if snapshot["active"]:
                self.set_status(f"第 {result['sequence_number']} 段已记录")
            else:
                self.set_status(f"第 {result['next_sequence_number']} 段开始计时")
            if self.compact_mode:
                self.rebuild_compact_ui()
            else:
                self.refresh_view_state()

        self._save(persist, saved, label="正在保存分段")
    def start_study(self) -> None:
        if self.planner.session:
            return
        if self._defer_click(self.start_study):
            return
        if self.machine.session:
            self.set_status("请先结束当前休息")
            return
        summary = self._read_summary()
        if summary is None:
            return
        if summary["day_ended"]:
            reopen = messagebox.askyesno(
                "继续今天",
                "今天已经结束并生成总结。要重新开启今天并继续学习吗？",
                parent=self.root,
            )
            if not reopen:
                self.show_day_summary(summary)
                return
        project = self.project_by_id(summary["selected_project_id"])
        if int(project.get("id", 0)) <= 0:
            self.set_status("尚未同步到课程，请稍后再试")
            self.client.last_config_pull = 0.0
            self.client.wake_event.set()
            return
        now = time.time()

        def persist(planner, _):
            session = planner.start_study(now, project_id=project["id"], project_name=project["name"])
            self.client.post_event(
                "class_started",
                f"{session.session_id}_class_started",
                startedAt=session.started_iso,
                note=f"开始学习：{session.project_name}",
                payload={
                    "sessionSequence": session.sequence_number,
                    "projectId": session.project_id,
                    "projectName": session.project_name,
                    "sessionDate": session.session_date,
                },
            )
            return session

        def saved(session):
            self.hide_fullscreen()
            self.set_status(f"{session.project_name} 已开始自动计时")
            self.enter_compact_mode()

        self._save(persist, saved, label="正在保存学习状态")

    def finish_study(self, auto: bool = False) -> None:
        if not self.planner.session:
            return
        if self._defer_click(lambda: self.finish_study(auto)):
            return
        confirmed, duration_override = self._confirm_study_duration(auto)
        if not confirmed:
            return
        now = time.time()

        def persist(planner, machine):
            completed = self._persist_study_record(planner, now, duration_override, auto)
            session = machine.start(access_eligible=False)
            self.client.post_event(
                "break_started", f"{session.session_id}_started",
                startedAt=session.started_iso, note=f"{completed.project_name}学习结束后自动休息",
            )
            return completed.project_name

        def saved(project_name):
            self.exit_compact_mode()
            access_note = "抖音持续限制" if self.web_access.blocked else "抖音限制未生效，请查看日志"
            self.set_status(f"{project_name}学习完成，休息 {self.config.break_minutes} 分钟 · {access_note}")
            self.refresh_view_state()

        self._save(persist, saved, label="正在保存本次学习")

    def _confirm_study_duration(self, auto: bool = False) -> tuple[bool, int | None]:
        session = self.planner.session
        if not session:
            return True, None
        elapsed = self.planner.study_elapsed()
        duration_override = None
        if not auto and elapsed >= self.config.long_study_minutes * 60:
            duration_override = StudyMinutesDialog(
                self.root,
                title="核对本次学习时长",
                subtitle=f"计时已超过 {self.config.long_study_minutes} 分钟，可能忘记结束",
                project_name=session.project_name,
                elapsed_seconds=elapsed,
                initial_minutes=max(1, elapsed // 60),
                confirm_label="确认并结束",
                cancel_label="继续计时",
            ).wait()
            if duration_override is None:
                self.set_status("已继续计时，本次课程尚未保存")
                return False, None
        return True, duration_override

    def _persist_study_record(self, planner, now, duration_override, auto=False):
        completed, duration = planner.complete_study(now=now, duration_override_seconds=duration_override)
        self.client.post_event(
            "class_completed",
            f"{completed.session_id}_class_completed",
            startedAt=completed.started_iso,
            endedAt=utc_iso(completed.started_at + duration),
            note=f"{completed.project_name}{'到时自动' if auto else '手动'}结束学习",
            payload={
                "sessionId": completed.session_id,
                "sessionSequence": completed.sequence_number,
                "durationSeconds": duration,
                "projectId": completed.project_id,
                "projectName": completed.project_name,
                "sessionDate": completed.session_date,
            },
        )
        return completed

    def end_day(self) -> None:
        if self._defer_click(self.end_day):
            return
        duration_override = None
        if self.planner.session:
            confirmed = messagebox.askyesno(
                "结束一天",
                "当前课程仍在计时。结束课程并生成今日总结吗？\n\n本次课程会正常保存，但不会再开始课间休息。",
                parent=self.root,
            )
            if not confirmed:
                return
            confirmed, duration_override = self._confirm_study_duration()
            if not confirmed:
                return
        if self.machine.session:
            confirmed = messagebox.askyesno(
                "结束一天",
                "当前仍在课间休息。结束休息并生成今日总结吗？",
                parent=self.root,
            )
            if not confirmed:
                return
        if not self.planner.session and not self.machine.session:
            current = self._read_summary()
            if current is None:
                return
            if current["day_ended"]:
                self.show_day_summary(current)
                return
        now = time.time()
        projects = self.project_ids()

        def persist(planner, machine):
            if planner.session:
                self._persist_study_record(planner, now, duration_override)
            if machine.session:
                self._persist_break_completion(machine, now)
            return self._persist_day_summary(planner, now, projects)

        def saved(summary):
            self.hide_fullscreen()
            self.exit_compact_mode()
            self.set_status("今天已结束，进度提醒暂停到明天")
            self.refresh_view_state()
            self.show_day_summary(summary)

        self._save(persist, saved, label="正在保存今日总结")

    def _persist_day_summary(self, planner, now, projects):
        summary = planner.end_day(now, projects)
        self.store.cancel_pending_events("schedule_lag", "suppressed because the study day ended")
        self.client.post_event(
            "study_day_completed",
            f"study_day_completed_{summary['date'].replace('-', '')}_{int(now)}",
            endedAt=utc_iso(now),
            note=f"结束一天学习：{summary['session_count']} 次，{summary['study_seconds'] // 60} 分钟",
            payload={
                "sessionDate": summary["date"],
                "sessionCount": summary["session_count"],
                "studySeconds": summary["study_seconds"],
                "targetMinutes": summary["target_minutes"],
                "completionPercent": summary["completion_percent"],
                "projectBreakdown": [
                    {
                        "projectId": item["project_id"],
                        "projectName": item["project_name"],
                        "sessionCount": item["session_count"],
                        "studySeconds": item["study_seconds"],
                    }
                    for item in summary["project_breakdown"]
                ],
            },
        )
        return summary

    def show_day_summary(self, summary: dict | None = None) -> None:
        if self.summary_dialog and self.summary_dialog.window.winfo_exists():
            bring_to_front(self.summary_dialog.window)
            return
        data = summary if summary is not None else self._read_summary()
        if data is None:
            return
        self.summary_dialog = DailySummaryDialog(
            self.root,
            data,
            self.reopen_day,
            on_close=lambda: setattr(self, "summary_dialog", None),
        )

    def reopen_day(self) -> None:
        if self._defer_click(self.reopen_day):
            return
        def saved(_):
            self.set_status("今天已重新开启，可以继续学习")
            self.refresh_view_state()

        self._save(lambda planner, _: planner.reopen_day(), saved, label="正在重新开启今天")
    def open_schedule_settings(self) -> None:
        if self.settings_dialog and self.settings_dialog.window.winfo_exists():
            bring_to_front(self.settings_dialog.window)
            return
        self.settings_dialog = ScheduleSettingsDialog(self.root, self.config, self.on_schedule_settings_saved, self.open_study_history)

    def open_study_history(self) -> None:
        if self.history_dialog and self.history_dialog.window.winfo_exists():
            bring_to_front(self.history_dialog.window)
            return
        self.history_dialog = StudyHistoryDialog(
            self.root,
            self.store,
            self.update_study_session,
            self.delete_study_session,
            on_close=lambda: setattr(self, "history_dialog", None),
        )

    def update_study_session(self, session_id: str, duration_seconds: int) -> None:
        def persist(*_):
            before, after = self.store.update_study_session_duration(session_id, duration_seconds)
            self.client.post_event(
                "study_session_corrected", f"{session_id}_corrected_{int(time.time() * 1000)}",
                note=f"修正 {after['project_name']} 学习时长",
                payload={
                    "sessionId": session_id,
                    "sessionDate": after["session_date"],
                    "sessionSequence": after["sequence_number"],
                    "projectId": after["project_id"],
                    "projectName": after["project_name"],
                    "previousDurationSeconds": before["duration_seconds"],
                    "durationSeconds": after["duration_seconds"],
                },
            )
            return after

        def saved(after):
            self.set_status(f"已将 {after['project_name']} 修正为 {after['duration_seconds'] // 60} 分钟")
            self._refresh_study_history()

        self._save(persist, saved, label="正在保存学习记录", on_error=self._show_history_save_error)

    def delete_study_session(self, session_id: str) -> None:
        def persist(*_):
            record = self.store.delete_study_session(session_id)
            self.client.post_event(
                "study_session_deleted", f"{session_id}_deleted_{int(time.time() * 1000)}",
                note=f"删除 {record['project_name']} 学习记录",
                payload={
                    "sessionId": session_id,
                    "sessionDate": record["session_date"],
                    "sessionSequence": record["sequence_number"],
                    "projectId": record["project_id"],
                    "projectName": record["project_name"],
                    "previousDurationSeconds": record["duration_seconds"],
                    "durationSeconds": 0,
                },
            )
            return record

        def saved(record):
            self.set_status(f"已删除 {record['project_name']} 的学习记录")
            self._refresh_study_history()

        self._save(persist, saved, label="正在删除学习记录", on_error=self._show_history_save_error)

    def _refresh_study_history(self) -> None:
        self.refresh_view_state()
        if self.history_dialog and self.history_dialog.window.winfo_exists():
            self.history_dialog.draw()

    def _show_history_save_error(self) -> None:
        if self.history_dialog and self.history_dialog.window.winfo_exists():
            messagebox.showerror("保存失败", "学习记录未更改，请稍后重试。", parent=self.history_dialog.window)
    def on_schedule_settings_saved(self, sync: bool = True) -> None:
        self.machine.break_seconds = self.config.break_minutes * 60
        self.planner.configure(
            self.config.break_minutes,
            self.config.lag_grace_minutes,
            self.config.lag_repeat_minutes,
            self.config.daily_target_minutes,
        )
        next_rows = self.schedule_row_count()
        if next_rows != self.schedule_rows:
            self.schedule_rows = next_rows
            self.minimum_height = self.preferred_height()
            if self.compact_mode:
                self.normal_height = max(self.normal_height, self.minimum_height)
                self.normal_geometry = geometry_with_size(self.normal_geometry, self.normal_width, self.normal_height)
                self.config.window_geometry = self.normal_geometry
                self.config.save()
                if sync:
                    self.sync_schedule_config()
                return
            self.height = max(self.height, self.minimum_height)
            x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry(f"{self.width}x{self.height}+{x}+{y}")
            self.build_ui()
            self.root.update_idletasks()
            self.enable_acrylic()
            clamp_window_to_screen(self.root, self.width, self.height)
            self.persist_window_geometry()
        if sync:
            self.sync_schedule_config()
        self.set_status("每日学习设置已更新")
        self.refresh_view_state()
    def start_break(self) -> None:
        if self.machine.session or self.planner.session:
            return
        if self._defer_click(self.start_break):
            return

        def persist(_, machine):
            session = machine.start()
            self.client.post_event("break_started", f"{session.session_id}_started", startedAt=session.started_iso, note="学习结束后手动开始休息")

        def saved(_):
            self.set_status(f"休息开始，保持 {self.config.break_minutes} 分钟")
            self.refresh_view_state()

        self._save(persist, saved, label="正在保存休息状态")

    def cancel_break(self) -> None:
        if self._save_in_progress():
            if self.pending_save_label is None:
                self.cancel_break_after_save = True
                self._show_pending_save()
            return
        if not self.machine.session:
            self.hide_fullscreen()
            self.set_status("已在学习状态")
            return
        now = time.time()

        def saved(_):
            self.hide_fullscreen()
            self.set_status("休息结束，可以选择课程继续学习")
            self.refresh_view_state()

        self._save(lambda _, machine: self._persist_break_completion(machine, now), saved, label="正在结束休息")

    def _persist_break_completion(self, machine, now):
        session, overdue = machine.complete(now)
        self.client.post_event(
            "break_completed", f"{session.session_id}_completed", startedAt=session.started_iso,
            endedAt=utc_iso(now), overdueSeconds=overdue, note="用户点击我回来了",
        )

    def meal(self, kind: str) -> None:
        if self._defer_click(lambda: self.meal(kind)):
            return
        if self.planner.session or self.machine.session:
            self.set_status("请先结束当前课程或休息，再进入吃饭暂停")
            return
        label = "中午吃饭" if kind == "lunch" else "晚上吃饭"
        pause_label = "午饭" if kind == "lunch" else "晚饭"
        now = time.time()

        def persist(planner, _):
            planner.set_pause(pause_label, now)
            self.store.cancel_pending_events("schedule_lag")
            self.client.post_event(kind, endedAt=utc_iso(now), note=label)

        def saved(_):
            self.set_tone("meal")
            self.set_status(f"{label}暂停中；开始学习时自动恢复进度提醒")
            self.refresh_view_state()

        self._save(persist, saved, label="正在保存暂停状态")
    def update_study_state(self) -> None:
        if not self.planner.session:
            return
        if self.compact_mode:
            self.refresh_compact_view()
        else:
            self.refresh_view_state()
    def update_break_state(self) -> None:
        snapshot = self.machine.snapshot()
        if not snapshot["running"]:
            return
        self.refresh_break_view(snapshot)
        if snapshot["remaining"] > 0:
            return
        self.show_fullscreen(snapshot["overtime"])
        if not self._can_save_automatic() or not (snapshot["warning_due"] or snapshot["unfocused_due"]):
            return

        def persist(_, machine):
            session = machine.session
            if snapshot["warning_due"]:
                self.client.post_event("break_timeout_warning", f"{session.session_id}_warning", startedAt=session.started_iso, overdueSeconds=snapshot["overtime"], note="休息结束 1 分钟后仍未取消")
                machine.mark_warning_sent()
            if snapshot["unfocused_due"]:
                self.client.post_event("unfocused", f"{session.session_id}_unfocused", startedAt=session.started_iso, overdueSeconds=snapshot["overtime"], note="休息结束 5 分钟后仍未取消")
                machine.mark_unfocused_recorded()

        status = "不专注记录已进入同步队列" if snapshot["unfocused_due"] else "网站提醒已进入发送队列"
        self._save(persist, lambda _: self.set_status(status))

    def update_day_rollover(self) -> None:
        now = time.time()
        if self.planner.rollover_initialized and local_date(now) == self.planner.observed_date:
            return

        def persist(planner, _):
            rollover = planner.rollover_day(now)
            if rollover["changed"] or rollover["closed_dates"]:
                self.store.cancel_schedule_lag_events_before(rollover["current_date"])
            return rollover

        self._save(persist, self._render_rollover)

    def _render_rollover(self, rollover) -> None:
        if not rollover["changed"] and not rollover["closed_dates"]:
            return
        if self.fullscreen_kind == "lag":
            self.hide_fullscreen()
        if rollover["changed"]:
            self.set_status("新的一天已开始，昨日学习记录已自动收口")
        else:
            self.set_status("此前未结束的学习日已自动收口")
        self.refresh_view_state()
    def update_schedule_lag(self) -> None:
        self._schedule_lag_check(time.time())

    def _can_save_automatic(self) -> bool:
        return self.pending_save is None and time.monotonic() - self.last_save_error_at >= 5

    def _read_summary(self) -> dict | None:
        # Clicks and rollover paints must not open SQLite. A worker publishes
        # the cached summary; until then the in-memory fallback is enough to
        # decide which button label to show.
        cached = getattr(self.planner, "cached_summary", None)
        if cached is None:
            return None
        return cached(self.project_ids())

    def _session_locked(self) -> bool:
        monitor = getattr(self, "session_monitor", None)
        if monitor is None:
            return False
        return bool(monitor.is_locked())

    def tick(self) -> None:
        try:
            now = time.time()
            blocked = self.web_access.blocked
            if blocked != self.last_web_access_blocked:
                self.last_web_access_blocked = blocked
                self.set_status("抖音持续限制已就绪" if blocked else "抖音限制未生效，请查看日志")
            excluded = self.activity_guard.observe(now, self._session_locked())
            if self.planner.session:
                self.pending_excluded_seconds += excluded
            else:
                self.pending_excluded_seconds = 0
            if self.pending_excluded_seconds and self._can_save_automatic():
                pending_seconds = self.pending_excluded_seconds

                def saved(seconds):
                    self.pending_excluded_seconds -= pending_seconds
                    if seconds:
                        self.set_status(f"已自动剔除 {max(1, seconds // 60)} 分钟休眠或锁屏时间")

                self._save(lambda planner, _: planner.exclude_inactive_time(pending_seconds, now), saved)
            if self._can_save_automatic() and now - self.last_rollover_check >= 15:
                self.update_day_rollover()
                self.last_rollover_check = now
            self.update_study_state()
            self.update_break_state()
            if now - getattr(self, "last_summary_refresh", 0) >= 5:
                self._schedule_summary_refresh(now)
                self.last_summary_refresh = now
            if self._can_save_automatic() and now - self.last_lag_check >= 15:
                self._schedule_lag_check(now)
                self.last_lag_check = now
            self._show_pending_save()
        except Exception as exc:
            log_error("timer tick failed", exc)
        if not self.exiting:
            self.root.after(1000, self.tick)

    def _schedule_summary_refresh(self, now: float) -> None:
        future = getattr(self, "_summary_future", None)
        if future is not None and not future.done():
            return
        self._summary_future = self.save_executor.submit(self._background_publish_summary, now)

    def _background_publish_summary(self, now: float) -> None:
        try:
            summary = self.planner.summary(now, available_project_ids=self.project_ids())
        except Exception as exc:
            log_error("summary refresh failed", exc)
            return
        publish = getattr(self.planner, "publish_summary", None)
        if publish is not None:
            publish(summary)

    def _schedule_lag_check(self, now: float) -> None:
        if self.machine.session or self.planner.session:
            return
        future = getattr(self, "_lag_check_future", None)
        if future is not None and not future.done():
            return
        self._lag_check_future = self.save_executor.submit(self._background_lag_check, now)

    def _background_lag_check(self, now: float) -> None:
        try:
            if self.machine.session or self.planner.session:
                return
            snapshot = self.planner.lag_snapshot(now, available_project_ids=self.project_ids())
        except Exception as exc:
            log_error("schedule lag check failed", exc)
            return
        if snapshot.get("due"):
            self.ui_messages.put({"type": "lag_due", "snapshot": snapshot, "now": now})

    def _apply_lag_due(self, message: dict) -> None:
        if self.machine.session or self.planner.session or not self._can_save_automatic():
            return
        snapshot = message.get("snapshot") or {}
        if not snapshot.get("due"):
            return
        now = float(message.get("now") or time.time())
        session_date = snapshot["date"]
        repeat_seconds = self.config.lag_repeat_minutes * 60
        repeat_index = int(max(0, now - snapshot["due_at"]) // repeat_seconds)

        def persist(planner, _):
            planner.mark_lag_reminded(snapshot["project_id"], now)
            self.client.post_event(
                "schedule_lag",
                f"schedule_lag_{session_date}_{int(snapshot['inactivity_started_at'])}_{repeat_index}",
                note=f"每日学习时长未达标，已学 {snapshot['study_minutes']} / {snapshot['target_minutes']} 分钟",
                payload={
                    "sessionDate": session_date,
                    "projectId": snapshot["project_id"],
                    "studyMinutes": snapshot["study_minutes"],
                    "targetMinutes": snapshot["target_minutes"],
                    "behindMinutes": snapshot["behind_minutes"],
                },
            )

        def saved(_):
            self.set_status("学习时长未达标，已触发强提醒并同步网站")
            self.show_progress_warning(snapshot)

        self._save(persist, saved)
    def poll_queues(self) -> None:
        self.ui_watchdog.pulse()
        try:
            self._finish_pending_save()
            if not self.exiting and self.pending_save is None and self.cancel_break_after_save:
                self.cancel_break_after_save = False
                self.cancel_break()
        except Exception as exc:
            log_error("Could not display saved Break Guard state", exc)
        actions = {"show": self.show_window, "hide": self.hide_to_tray, "toggle": self.toggle_window, "reset": self.reset_window_position, "quit": self.quit_app, "test_fullscreen": lambda: self.show_fullscreen(0), "tray_ready": self.on_tray_ready}
        # Yield to Tk even if a worker is still filling its queue.
        for _ in range(32):
            if self.exiting:
                break
            try:
                action = self.tray_actions.get_nowait()
            except queue.Empty:
                break
            try:
                actions.get(action, lambda: None)()
            except Exception as exc:
                log_error(f"tray action failed: {action}", exc)
        for _ in range(32):
            if self.exiting:
                break
            try:
                message = self.ui_messages.get_nowait()
            except queue.Empty:
                break
            try:
                if isinstance(message, dict) and message.get("type") == "schedule_config":
                    self.apply_remote_schedule(message)
                elif isinstance(message, dict) and message.get("type") == "lag_due":
                    self._apply_lag_due(message)
                else:
                    self.set_status(str(message))
            except Exception as exc:
                log_error("UI message failed", exc)
        if not self.exiting:
            self.root.after(100, self.poll_queues)
    def on_tray_ready(self) -> None:
        if not self.hidden_to_tray and os.environ.get("BREAK_GUARD_QA_MODE") != "1":
            self.hide_from_taskbar()
        self.set_status("网站同步待命 · 抖音持续限制 · 托盘常驻" if self.web_access.blocked else "抖音持续限制未生效，请查看日志")
    def quit_app(self) -> None:
        if self.exiting:
            return
        if self.pending_save is not None:
            self.exit_after_save = True
            self.set_status("保存完成后退出")
            return
        self.exiting = True
        self.close_resize_preview()
        self.hide_fullscreen()
        self.root.destroy()

    @staticmethod
    def report_callback_exception(exc_type, exc, traceback) -> None:
        logger.error("Tk callback failed", exc_info=(exc_type, exc, traceback))

    def run(self) -> None:
        logger.info("Break Guard UI started")
        self.ui_watchdog.start()
        try:
            self.root.mainloop()
        finally:
            self.ui_watchdog.close()
            self.session_monitor.close()
            # A save blocked on sqlite must not keep the process wedged after
            # the window is gone. The click path already waits for pending_save
            # before destroy; cancel only work that has not started.
            self.save_executor.shutdown(wait=False, cancel_futures=True)
            for name, close in (
                ("proxy", self.web_access.close), ("sync", self.client.close),
                ("tray", self.tray.remove), ("single instance", self.instance.close),
            ):
                try:
                    close()
                except Exception as exc:
                    log_error(f"Break Guard {name} shutdown failed", exc)
            logger.info("Break Guard UI stopped")


def main() -> None:
    tray_actions: queue.Queue[str] = queue.Queue()
    instance = SingleInstance(tray_actions)
    if not instance.primary:
        instance.notify_existing()
        instance.close()
        return
    try:
        BreakGuardApp(instance, tray_actions).run()
    except Exception as exc:
        log_error("break guard crashed", exc)
        try:
            messagebox.showerror("休息守护启动失败", "程序启动失败，详细信息已写入本地日志。")
        finally:
            instance.close()
        raise
