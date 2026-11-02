"""Local-first productivity features used by the Arachne desktop bridge."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path


class ArachneFeatures:
    """Feature APIs mixed into ArachneComputerAgent."""

    FEATURE_BACKUP_CATEGORIES = {
        "tasks", "reminders", "projects", "profiles", "notes", "macros", "config"
    }
    MAX_BACKUP_FILE_BYTES = 25 * 1024 * 1024
    MAX_BACKUP_TOTAL_BYTES = 200 * 1024 * 1024
    FEATURE_RISKY_ACTIONS = {
        "delete_file", "delete_folder", "shutdown_pc", "restart_pc", "logoff_pc",
        "kill_process", "stop_service", "restart_service", "clear_temp_files",
        "empty_recycle_bin", "write_text_file", "restore_backup"
    }

    @property
    def _feature_agent_dir(self):
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Arachne" / "agent"

    def start_feature_services(self):
        self._batch_preview_tokens = {}
        self._restore_preview_tokens = {}
        self._feature_thread = threading.Thread(
            target=self._reminder_worker,
            name="ArachneReminderScheduler",
            daemon=True,
        )
        self._feature_thread.start()

    def execute_project_task(self, project_name, task_text):
        return self.save_project_task(project_name, task_text)

    def _record_macro_step(self, action, target, value, result):
        if not getattr(self, "_macro_recording", False):
            return
        if not isinstance(result, dict) or not result.get("success"):
            return
        recordable_actions = {
            "open_app", "open_site", "open_website", "play_pause", "media_stop",
            "next_track", "previous_track", "volume_up", "volume_down", "mute", "unmute",
            "minimize_window", "maximize_window", "restore_window", "show_desktop",
            "switch_window", "snap_left", "snap_right", "task_view", "start_menu",
        }
        if action not in recordable_actions:
            return

        step = {"action": action}
        if action in {"open_app", "open_site", "open_website"}:
            step["target"] = str(target or "")[:160]
        with self._agent_lock:
            if len(self._macro_steps) < self.MAX_MACRO_STEPS:
                self._macro_steps.append(step)

    def _feature_json_path(self, filename):
        folder = self._assistant_data_dir()
        if folder is None:
            return None
        return folder / filename

    def _feature_read_json(self, path, fallback):
        try:
            if path is not None and path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            self._audit("feature_store_read_failed", {"path": str(path)}, success=False)
        return fallback

    def _feature_write_json(self, path, value):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(value, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, path)
            return True
        except Exception:
            return False

    def _load_reminders(self):
        reminders = self._feature_read_json(self._feature_json_path("reminders.json"), [])
        return reminders if isinstance(reminders, list) else []

    def _save_reminders(self, reminders):
        return self._feature_write_json(self._feature_json_path("reminders.json"), reminders)

    def _reminder_worker(self):
        while not self._stop_event.is_set():
            try:
                now = time.time()
                reminders = self._load_reminders()
                changed = False
                for reminder in reminders:
                    if reminder.get("status") != "scheduled":
                        continue
                    try:
                        due_at = float(reminder.get("due_at", 0))
                    except (TypeError, ValueError):
                        continue
                    if due_at > now:
                        continue

                    reminder["notification_pending"] = True
                    reminder["last_triggered_at"] = now
                    repeat_seconds = max(0, int(reminder.get("repeat_seconds", 0) or 0))
                    if repeat_seconds:
                        missed = max(0, int((now - due_at) // repeat_seconds))
                        reminder["missed_intervals"] = missed
                        reminder["due_at"] = due_at + (missed + 1) * repeat_seconds
                    else:
                        reminder["status"] = "fired"
                    changed = True
                    self._audit("reminder_fired", {"id": reminder.get("id"), "title": reminder.get("title")})

                if changed:
                    self._save_reminders(reminders)
            except Exception:
                self._audit("reminder_scheduler_error", {}, success=False)
            self._stop_event.wait(1.0)

    def add_reminder(self, title, options=None):
        title = str(title or "").strip()
        if not title:
            return self._result(False, "add_reminder", "A reminder title is required.")

        if isinstance(options, str):
            try:
                options = json.loads(options) if options.strip() else {}
            except json.JSONDecodeError:
                return self._result(False, "add_reminder", "Reminder options must be valid JSON.")
        options = options if isinstance(options, dict) else {}

        try:
            due = options.get("due_at")
            if isinstance(due, (int, float)):
                due_at = float(due)
            elif due:
                parsed = datetime.fromisoformat(str(due).replace("Z", "+00:00"))
                due_at = parsed.timestamp()
            else:
                delay = float(options.get("delay_seconds", 0))
                due_at = time.time() + delay
            repeat_seconds = max(0, int(options.get("repeat_seconds", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            return self._result(False, "add_reminder", "Provide a valid reminder date or delay.")

        if due_at <= time.time() or due_at > time.time() + 10 * 365 * 86400:
            return self._result(False, "add_reminder", "Reminder time must be in the future and within ten years.")

        reminder = {
            "id": uuid.uuid4().hex[:10],
            "title": title[:300],
            "due_at": due_at,
            "repeat_seconds": repeat_seconds,
            "status": "scheduled",
            "notification_pending": False,
            "created_at": self._now_iso(),
        }
        reminders = self._load_reminders()
        reminders.append(reminder)
        if not self._save_reminders(reminders):
            return self._result(False, "add_reminder", "Could not save the reminder.")
        self._audit("reminder_created", {"id": reminder["id"], "title": reminder["title"]})
        return self._result(True, "add_reminder", f"Reminder scheduled: {title}.", reminder=reminder)

    def list_reminders(self, status="active"):
        status = str(status or "active").strip().lower()
        reminders = self._load_reminders()
        if status in {"active", "open"}:
            reminders = [item for item in reminders if item.get("status") == "scheduled"]
        elif status != "all":
            reminders = [item for item in reminders if item.get("status") == status]
        reminders.sort(key=lambda item: float(item.get("due_at", 0)))
        return self._result(True, "list_reminders", f"{len(reminders)} reminder(s).", reminders=reminders)

    def snooze_reminder(self, reminder_id, minutes=5):
        try:
            delay = max(1, min(10080, int(minutes))) * 60
        except (TypeError, ValueError):
            return self._result(False, "snooze_reminder", "Snooze time must be minutes.")
        reminders = self._load_reminders()
        for reminder in reminders:
            if str(reminder.get("id")) == str(reminder_id):
                reminder.update({
                    "status": "scheduled",
                    "due_at": time.time() + delay,
                    "notification_pending": False,
                    "snoozed_at": self._now_iso(),
                })
                if not self._save_reminders(reminders):
                    break
                self._audit("reminder_snoozed", {"id": reminder_id, "minutes": delay // 60})
                return self._result(True, "snooze_reminder", f"Reminder snoozed for {delay // 60} minutes.")
        return self._result(False, "snooze_reminder", "Reminder not found or could not be saved.")

    def dismiss_reminder(self, reminder_id):
        reminders = self._load_reminders()
        for reminder in reminders:
            if str(reminder.get("id")) == str(reminder_id):
                reminder.update({"status": "dismissed", "notification_pending": False, "dismissed_at": self._now_iso()})
                if self._save_reminders(reminders):
                    self._audit("reminder_dismissed", {"id": reminder_id})
                    return self._result(True, "dismiss_reminder", "Reminder dismissed.")
                break
        return self._result(False, "dismiss_reminder", "Reminder not found or could not be saved.")

    def pending_reminder_notifications(self):
        reminders = [item for item in self._load_reminders() if item.get("notification_pending")]
        return self._result(True, "pending_reminder_notifications", f"{len(reminders)} notification(s).", reminders=reminders)

    def acknowledge_reminder_notification(self, reminder_id):
        reminders = self._load_reminders()
        for reminder in reminders:
            if str(reminder.get("id")) == str(reminder_id):
                reminder["notification_pending"] = False
                if self._save_reminders(reminders):
                    return self._result(True, "acknowledge_reminder_notification", "Reminder notification acknowledged.")
                break
        return self._result(False, "acknowledge_reminder_notification", "Reminder not found.")

    def _load_task_store(self):
        tasks = self._feature_read_json(self._feature_json_path("tasks.json"), [])
        return tasks if isinstance(tasks, list) else []

    def _save_task_store(self, tasks):
        return self._feature_write_json(self._feature_json_path("tasks.json"), tasks)

    def update_task(self, task_id, updates):
        if isinstance(updates, str):
            try:
                updates = json.loads(updates)
            except json.JSONDecodeError:
                return self._result(False, "update_task", "Task updates must be valid JSON.")
        if not isinstance(updates, dict):
            return self._result(False, "update_task", "Provide task fields to update.")
        allowed = {"task", "category", "due_date", "priority"}
        changes = {key: value for key, value in updates.items() if key in allowed}
        if not changes:
            return self._result(False, "update_task", "No supported task fields were provided.")
        if "priority" in changes and str(changes["priority"]).lower() not in {"low", "normal", "high", "urgent"}:
            return self._result(False, "update_task", "Priority must be low, normal, high, or urgent.")
        if "due_date" in changes and changes["due_date"]:
            try:
                date.fromisoformat(str(changes["due_date"])[:10])
            except ValueError:
                return self._result(False, "update_task", "Due date must use YYYY-MM-DD format.")

        tasks = self._load_task_store()
        for task in tasks:
            if str(task.get("id")) == str(task_id):
                task.update(changes)
                task["updated"] = self._now_iso()
                if self._save_task_store(tasks):
                    self._audit("task_updated", {"task_id": task_id, "fields": sorted(changes)})
                    return self._result(True, "update_task", f"Task {task_id} updated.", task=task)
                break
        return self._result(False, "update_task", "Task not found or could not be saved.")

    def delete_task(self, task_id):
        tasks = self._load_task_store()
        remaining = [task for task in tasks if str(task.get("id")) != str(task_id)]
        if len(remaining) == len(tasks):
            return self._result(False, "delete_task", "Task not found.")
        if not self._save_task_store(remaining):
            return self._result(False, "delete_task", "Could not save the updated task list.")
        self._audit("task_deleted", {"task_id": task_id})
        return self._result(True, "delete_task", f"Task {task_id} deleted.")

    def postpone_task(self, task_id, days=1):
        try:
            days = max(1, min(3650, int(days)))
        except (TypeError, ValueError):
            return self._result(False, "postpone_task", "Postponement must be a number of days.")
        tasks = self._load_task_store()
        for task in tasks:
            if str(task.get("id")) == str(task_id):
                start = date.today()
                if task.get("due_date"):
                    try:
                        start = date.fromisoformat(str(task["due_date"])[:10])
                    except ValueError:
                        pass
                task["due_date"] = (start + timedelta(days=days)).isoformat()
                task["updated"] = self._now_iso()
                if self._save_task_store(tasks):
                    return self._result(True, "postpone_task", f"Task postponed to {task['due_date']}.", task=task)
                break
        return self._result(False, "postpone_task", "Task not found or could not be saved.")

    def query_tasks(self, status="open", sort_by="due", priority=None):
        status = str(status or "open").lower()
        priority = str(priority or "").lower()
        today = date.today().isoformat()
        tasks = self._load_task_store()
        if status in {"open", "active"}:
            tasks = [task for task in tasks if not task.get("completed")]
        elif status == "completed":
            tasks = [task for task in tasks if task.get("completed")]
        elif status == "overdue":
            tasks = [task for task in tasks if not task.get("completed") and task.get("due_date") and str(task["due_date"])[:10] < today]
        elif status == "today":
            tasks = [task for task in tasks if not task.get("completed") and str(task.get("due_date", ""))[:10] == today]
        elif status != "all":
            return self._result(False, "query_tasks", "Status must be open, completed, overdue, today, or all.")
        if priority:
            tasks = [task for task in tasks if str(task.get("priority", "normal")).lower() == priority]
        if str(sort_by).lower() == "priority":
            order = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
            tasks.sort(key=lambda task: (order.get(str(task.get("priority", "normal")).lower(), 2), task.get("due_date") or "9999"))
        elif str(sort_by).lower() == "created":
            tasks.sort(key=lambda task: task.get("created", ""), reverse=True)
        else:
            tasks.sort(key=lambda task: task.get("due_date") or "9999")
        return self._result(True, "query_tasks", f"{len(tasks)} task(s) matched.", tasks=tasks, filter=status, sort=sort_by)

    def task_summary(self):
        tasks = self._load_task_store()
        today = date.today()
        open_tasks = [task for task in tasks if not task.get("completed")]
        overdue = []
        due_today = []
        upcoming = []
        for task in open_tasks:
            raw_due = str(task.get("due_date") or "")[:10]
            try:
                due = date.fromisoformat(raw_due)
            except ValueError:
                continue
            if due < today:
                overdue.append(task)
            elif due == today:
                due_today.append(task)
            elif due <= today + timedelta(days=7):
                upcoming.append(task)
        return self._result(
            True,
            "task_summary",
            f"{len(overdue)} overdue, {len(due_today)} due today, {len(upcoming)} due within 7 days.",
            total_open=len(open_tasks), overdue=overdue, due_today=due_today, upcoming=upcoming,
        )

    def _load_projects(self):
        projects = self._feature_read_json(self._feature_json_path("projects.json"), [])
        return projects if isinstance(projects, list) else []

    def _save_projects(self, projects):
        return self._feature_write_json(self._feature_json_path("projects.json"), projects)

    def _find_project(self, name, projects=None):
        query = str(name or "").strip().lower()
        projects = self._load_projects() if projects is None else projects
        return next((item for item in projects if item.get("id", "").lower() == query or item.get("name", "").lower() == query), None)

    def create_project(self, name, root=None):
        name = str(name or "").strip()
        if not name:
            return self._result(False, "create_project", "A project name is required.")
        projects = self._load_projects()
        project_id = self._slug(name, "project")
        if self._find_project(project_id, projects):
            return self._result(False, "create_project", "A project with that name already exists.")
        if root:
            project_root = self._safe_root_path(root, allow_missing=True)
            if project_root is None:
                return self._result(False, "create_project", "Project folders must be inside an approved Arachne folder.")
        else:
            project_root = Path.home() / "Documents" / "Projects" / project_id
        try:
            project_root.mkdir(parents=True, exist_ok=True)
        except Exception as error:
            return self._result(False, "create_project", f"Could not create the project folder: {error}")
        project = {
            "id": project_id,
            "name": name[:120],
            "paths": [str(project_root.resolve())],
            "notes": [],
            "created_at": self._now_iso(),
        }
        projects.append(project)
        if not self._save_projects(projects):
            return self._result(False, "create_project", "Project was created but its metadata could not be saved.")
        self._audit("project_created", {"project": project_id})
        return self._result(True, "create_project", f"Project '{name}' created.", project=project)

    def list_projects(self):
        projects = self._load_projects()
        active_data = self._feature_read_json(self._feature_json_path("active_project.json"), {})
        active_id = active_data.get("project_id") if isinstance(active_data, dict) else None
        for project in projects:
            project["active"] = project.get("id") == active_id
        return self._result(True, "list_projects", f"{len(projects)} project(s).", projects=projects)

    def activate_project(self, name):
        project = self._find_project(name)
        if not project:
            return self._result(False, "activate_project", "Project not found.")
        active = {"project_id": project["id"], "activated_at": self._now_iso()}
        if not self._feature_write_json(self._feature_json_path("active_project.json"), active):
            return self._result(False, "activate_project", "Could not save active project.")
        self._audit("project_activated", {"project": project["id"]})
        return self._result(True, "activate_project", f"Project '{project['name']}' is active.", project=project)

    def add_project_path(self, name, path):
        project = self._find_project(name)
        if not project:
            return self._result(False, "add_project_path", "Project not found.")
        safe_path = self._safe_root_path(path, allow_missing=False)
        if safe_path is None or not safe_path.is_dir():
            return self._result(False, "add_project_path", "Choose an existing folder inside an approved Arachne location.")
        safe_path = str(safe_path.resolve())
        if safe_path not in project["paths"]:
            project["paths"].append(safe_path)
        projects = self._load_projects()
        projects = [project if item.get("id") == project.get("id") else item for item in projects]
        if not self._save_projects(projects):
            return self._result(False, "add_project_path", "Could not save project folders.")
        return self._result(True, "add_project_path", "Folder linked to project. No files were moved.", project=project)

    def remove_project_path(self, name, path):
        project = self._find_project(name)
        if not project:
            return self._result(False, "remove_project_path", "Project not found.")
        safe_path = self._safe_root_path(path, allow_missing=True)
        if safe_path is None:
            return self._result(False, "remove_project_path", "Folder path is not allowed.")
        resolved = str(safe_path.resolve())
        if resolved not in project["paths"]:
            return self._result(False, "remove_project_path", "That folder is not linked to the project.")
        if len(project["paths"]) == 1:
            return self._result(False, "remove_project_path", "A project must keep at least one folder linked.")
        project["paths"].remove(resolved)
        projects = self._load_projects()
        projects = [project if item.get("id") == project.get("id") else item for item in projects]
        if not self._save_projects(projects):
            return self._result(False, "remove_project_path", "Could not save project folders.")
        return self._result(True, "remove_project_path", "Folder unlinked; files were not deleted.", project=project)

    def save_project_note(self, name, text):
        project = self._find_project(name)
        text = str(text or "").strip()
        if not project or not text:
            return self._result(False, "save_project_note", "Choose a project and provide note text.")
        note = {"id": uuid.uuid4().hex[:10], "text": text[:8000], "created_at": self._now_iso()}
        project["notes"].append(note)
        project["notes"] = project["notes"][-100:]
        projects = self._load_projects()
        projects = [project if item.get("id") == project.get("id") else item for item in projects]
        if not self._save_projects(projects):
            return self._result(False, "save_project_note", "Could not save the project note.")
        return self._result(True, "save_project_note", "Note saved to the project.", note=note)

    def save_project_task(self, name, task_text, options=None):
        project = self._find_project(name)
        task_text = str(task_text or "").strip()
        if not project or not task_text:
            return self._result(False, "save_project_task", "Choose a project and provide a task.")
        if isinstance(options, str):
            try:
                options = json.loads(options) if options else {}
            except json.JSONDecodeError:
                options = {}
        options = options if isinstance(options, dict) else {}
        priority = str(options.get("priority", "normal")).lower()
        if priority not in {"low", "normal", "high", "urgent"}:
            return self._result(False, "save_project_task", "Priority must be low, normal, high, or urgent.")
        tasks = self._load_task_store()
        task = {
            "id": max([int(item.get("id", 0)) for item in tasks if str(item.get("id", "")).isdigit()] or [0]) + 1,
            "task": task_text[:500],
            "category": project["id"],
            "project_id": project["id"],
            "created": self._now_iso(),
            "completed": False,
            "priority": priority,
            "due_date": options.get("due_date"),
        }
        if not self._save_task_store(tasks + [task]):
            return self._result(False, "save_project_task", "Could not save the project task.")
        return self._result(True, "save_project_task", f"Project task saved: {task_text}.", task=task)

    def project_brief(self, name=None):
        active = self._feature_read_json(self._feature_json_path("active_project.json"), {})
        name = name or (active.get("project_id") if isinstance(active, dict) else None)
        project = self._find_project(name)
        if not project:
            return self._result(False, "project_brief", "No matching active project. Create or activate a project first.")
        tasks = [item for item in self._load_task_store() if item.get("project_id") == project["id"] and not item.get("completed")]
        lines = [f"{project['name']}", f"Folders: {len(project['paths'])}", f"Open tasks: {len(tasks)}"]
        lines.extend(f"- {item['task']} [{item.get('priority', 'normal')}]" for item in tasks[:12])
        lines.extend(f"Latest note: {project['notes'][-1]['text'][:300]}" for _ in [0] if project.get("notes"))
        return self._result(True, "project_brief", "\n".join(lines), project=project, tasks=tasks)

    def _backup_root(self):
        folder = self._assistant_data_dir()
        if folder is None:
            return None
        root = folder / "backups"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _backup_sources(self):
        assistant = self._assistant_data_dir()
        sources = []
        if assistant:
            known = {
                "tasks.json": "tasks",
                "reminders.json": "reminders",
                "projects.json": "projects",
                "active_project.json": "projects",
                "focus_mode.json": "config",
            }
            for filename, category in known.items():
                path = assistant / filename
                if path.is_file():
                    sources.append((category, path, f"assistant/{filename}"))
            for path in assistant.glob("*.json"):
                if path.name not in known:
                    sources.append(("profiles", path, f"assistant/{path.name}"))

        documents = Path.home() / "Documents"
        notes_dir = documents / "Arachne Notes"
        if notes_dir.is_dir():
            for path in notes_dir.rglob("*"):
                if path.is_file():
                    sources.append(("notes", path, f"notes/{path.relative_to(notes_dir).as_posix()}"))

        agent_dir = Path(self._feature_agent_dir)
        config = agent_dir / "config.json"
        if config.is_file():
            sources.append(("config", config, "agent/config.json"))
        macro_dir = agent_dir / "macros"
        if macro_dir.is_dir():
            for path in macro_dir.glob("*.json"):
                if path.is_file():
                    sources.append(("macros", path, f"agent/macros/{path.name}"))
        return sources

    def create_backup(self):
        backup_root = self._backup_root()
        if backup_root is None:
            return self._result(False, "create_backup", "Assistant storage is unavailable.")
        sources = self._backup_sources()
        manifest = {"created_at": self._now_iso(), "files": []}
        archive_path = backup_root / f"arachne_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.zip"
        try:
            oversized = [str(path.name) for _, path, _ in sources if path.stat().st_size > self.MAX_BACKUP_FILE_BYTES]
            total_size = sum(path.stat().st_size for _, path, _ in sources if path.stat().st_size <= self.MAX_BACKUP_FILE_BYTES)
            if oversized:
                return self._result(False, "create_backup", "Some files exceed the 25 MB per-file backup limit.", skipped=oversized)
            if total_size > self.MAX_BACKUP_TOTAL_BYTES:
                return self._result(False, "create_backup", "Selected assistant data exceeds the 200 MB backup limit.", total_bytes=total_size)
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for category, path, archive_name in sources:
                    data = path.read_bytes()
                    archive.writestr(archive_name, data)
                    manifest["files"].append({
                        "path": archive_name,
                        "category": category,
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    })
                archive.writestr("manifest.json", json.dumps(manifest, indent=2))
            self._audit("backup_created", {"backup": archive_path.name, "files": len(sources)})
            return self._result(True, "create_backup", f"Backup created with {len(sources)} files.", backup_id=archive_path.stem, path=str(archive_path), files=len(sources))
        except Exception as error:
            try:
                archive_path.unlink(missing_ok=True)
            except OSError:
                pass
            return self._result(False, "create_backup", f"Backup failed: {error}")

    def list_backups(self):
        root = self._backup_root()
        if root is None:
            return self._result(False, "list_backups", "Assistant storage is unavailable.")
        items = [{
            "id": path.stem,
            "path": str(path),
            "size": path.stat().st_size,
            "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
        } for path in sorted(root.glob("arachne_*.zip"), key=lambda item: item.stat().st_mtime, reverse=True)]
        return self._result(True, "list_backups", f"{len(items)} backup(s).", backups=items)

    def _find_backup(self, backup_id):
        root = self._backup_root()
        candidate = Path(str(backup_id or "")).name
        if root is None or not re.fullmatch(r"arachne_[A-Za-z0-9_-]+|[A-Za-z0-9_-]+", candidate):
            return None
        if not candidate.endswith(".zip"):
            candidate += ".zip"
        path = (root / candidate).resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError:
            return None
        return path if path.is_file() else None

    def verify_backup(self, backup_id):
        path = self._find_backup(backup_id)
        if path is None:
            return self._result(False, "verify_backup", "Backup not found.")
        try:
            with zipfile.ZipFile(path, "r") as archive:
                corrupt = archive.testzip()
                if corrupt:
                    return self._result(False, "verify_backup", f"Archive CRC check failed at {corrupt}.")
                manifest = json.loads(archive.read("manifest.json"))
                failures = []
                for item in manifest.get("files", []):
                    digest = hashlib.sha256(archive.read(item["path"])).hexdigest()
                    if digest != item.get("sha256"):
                        failures.append(item["path"])
            return self._result(not failures, "verify_backup", "Backup integrity verified." if not failures else "Backup hash mismatch.", backup_id=path.stem, failures=failures, files=len(manifest.get("files", [])))
        except Exception as error:
            return self._result(False, "verify_backup", f"Could not verify backup: {error}")

    def preview_backup_restore(self, backup_id, categories=None):
        path = self._find_backup(backup_id)
        if path is None:
            return self._result(False, "preview_backup_restore", "Backup not found.")
        if isinstance(categories, str):
            try:
                categories = json.loads(categories) if categories.startswith("[") else [part.strip() for part in categories.split(",")]
            except json.JSONDecodeError:
                categories = [part.strip() for part in categories.split(",")]
        categories = set(categories or self.FEATURE_BACKUP_CATEGORIES)
        if not categories or not categories.issubset(self.FEATURE_BACKUP_CATEGORIES):
            return self._result(False, "preview_backup_restore", "Select only supported backup categories.", allowed=sorted(self.FEATURE_BACKUP_CATEGORIES))
        verified = self.verify_backup(path.stem)
        if not verified.get("success"):
            return verified
        assistant = self._assistant_data_dir()
        conflicts = []
        selected = []
        try:
            with zipfile.ZipFile(path, "r") as archive:
                manifest = json.loads(archive.read("manifest.json"))
                for item in manifest.get("files", []):
                    if item.get("category") not in categories:
                        continue
                    selected.append(item)
                    target = self._restore_target(item["path"], assistant)
                    if target and target.exists():
                        conflicts.append(item["path"])
        except Exception as error:
            return self._result(False, "preview_backup_restore", f"Could not preview restore: {error}")
        token = uuid.uuid4().hex
        self._restore_preview_tokens[token] = {
            "backup_id": path.stem,
            "categories": sorted(categories),
            "expires_at": time.time() + 300,
        }
        return self._result(True, "preview_backup_restore", f"Restore preview: {len(selected)} file(s), {len(conflicts)} overwrite conflict(s).", backup_id=path.stem, categories=sorted(categories), files=selected, conflicts=conflicts, confirmation_token=token)

    def _restore_target(self, archive_name, assistant):
        pure = Path(archive_name)
        parts = pure.parts
        if not parts or any(part in {"..", ""} for part in parts):
            return None
        if parts[0] == "assistant" and assistant is not None:
            root, relative = assistant.resolve(), Path(*parts[1:])
        elif parts[0] == "notes":
            root, relative = (Path.home() / "Documents" / "Arachne Notes").resolve(), Path(*parts[1:])
        elif parts[0] == "agent":
            root, relative = Path(self._feature_agent_dir).resolve(), Path(*parts[1:])
        else:
            return None
        target = (root / relative).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        return target

    def restore_backup(self, backup_id, options):
        if isinstance(options, str):
            try:
                options = json.loads(options)
            except json.JSONDecodeError:
                return self._result(False, "restore_backup", "Restore options must be valid JSON.")
        options = options if isinstance(options, dict) else {}
        token = str(options.get("confirmation_token") or "")
        preview = self._restore_preview_tokens.pop(token, None)
        if not preview or preview.get("backup_id") != str(backup_id) or preview.get("expires_at", 0) < time.time():
            return self._result(False, "restore_backup", "Run a fresh restore preview and provide its confirmation token.")
        if options.get("overwrite") is not True:
            return self._result(False, "restore_backup", "Set overwrite=true only after reviewing the preview conflicts.")
        path = self._find_backup(backup_id)
        verified = self.verify_backup(backup_id)
        if path is None or not verified.get("success"):
            return self._result(False, "restore_backup", "Backup failed validation or was not found.")
        assistant = self._assistant_data_dir()
        restored = []
        try:
            with zipfile.ZipFile(path, "r") as archive:
                manifest = json.loads(archive.read("manifest.json"))
                selected = [item for item in manifest.get("files", []) if item.get("category") in preview["categories"]]
                for item in selected:
                    target = self._restore_target(item["path"], assistant)
                    if target is None:
                        raise ValueError("Backup contains a path outside the restore allowlist.")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temporary = target.with_suffix(target.suffix + ".restore.tmp")
                    temporary.write_bytes(archive.read(item["path"]))
                    os.replace(temporary, target)
                    restored.append(item["path"])
            self._audit("backup_restored", {"backup": path.stem, "categories": preview["categories"], "files": len(restored)})
            return self._result(True, "restore_backup", f"Restored {len(restored)} file(s).", restored=restored)
        except Exception as error:
            return self._result(False, "restore_backup", f"Restore stopped after {len(restored)} file(s): {error}", restored=restored)

    def list_macros(self):
        folder = Path(self._feature_agent_dir) / "macros"
        folder.mkdir(parents=True, exist_ok=True)
        macros = []
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                macros.append({"name": data.get("name", path.stem), "steps": len(data.get("steps", [])), "created_at": data.get("created_at"), "path": str(path)})
            except Exception:
                continue
        return self._result(True, "list_macros", f"{len(macros)} macro(s).", macros=macros)

    def rename_macro(self, old_name, new_name):
        folder = Path(self._feature_agent_dir) / "macros"
        folder.mkdir(parents=True, exist_ok=True)
        old_path = self._json_file_path(folder, old_name)
        new_path = self._json_file_path(folder, new_name)
        if not old_path.is_file():
            return self._result(False, "rename_macro", "Macro not found.")
        if new_path.exists():
            return self._result(False, "rename_macro", "A macro with that name already exists.")
        try:
            data = json.loads(old_path.read_text(encoding="utf-8"))
            data["name"] = self._slug(new_name, "macro")
            if not self._feature_write_json(new_path, data):
                return self._result(False, "rename_macro", "Could not save the renamed macro.")
            old_path.unlink()
            return self._result(True, "rename_macro", f"Macro renamed to '{data['name']}'.", macro=data["name"])
        except Exception as error:
            return self._result(False, "rename_macro", f"Could not rename macro: {error}")

    def delete_macro(self, name):
        path = self._json_file_path(Path(self._feature_agent_dir) / "macros", name)
        try:
            path.unlink()
            self._audit("macro_deleted", {"macro": path.stem})
            return self._result(True, "delete_macro", f"Macro '{path.stem}' deleted.")
        except FileNotFoundError:
            return self._result(False, "delete_macro", "Macro not found.")
        except OSError as error:
            return self._result(False, "delete_macro", f"Could not delete macro: {error}")

    def preview_batch(self, steps):
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except json.JSONDecodeError:
                return self._result(False, "preview_batch", "Batch steps must be valid JSON.")
        if not isinstance(steps, list) or not steps or len(steps) > self.MAX_BATCH_STEPS:
            return self._result(False, "preview_batch", f"Provide 1 to {self.MAX_BATCH_STEPS} steps.")
        allowed = {action for values in self.capabilities().get("categories", {}).values() for action in values}
        plan = []
        risky = []
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.get("action") not in allowed:
                return self._result(False, "preview_batch", f"Step {index} has an unsupported action.", step=index)
            action = step["action"]
            is_risky = action in self.FEATURE_RISKY_ACTIONS
            if is_risky:
                risky.append(index)
            plan.append({"step": index, "action": action, "target": step.get("target"), "requires_confirmation": is_risky})
        token = uuid.uuid4().hex
        self._batch_preview_tokens[token] = {"steps": steps, "expires_at": time.time() + 300}
        return self._result(True, "preview_batch", f"Previewed {len(plan)} action(s); {len(risky)} require explicit approval.", plan=plan, risky_steps=risky, confirmation_token=token)

    def execute_approved_batch(self, token):
        preview = self._batch_preview_tokens.pop(str(token or ""), None)
        if not preview or preview.get("expires_at", 0) < time.time():
            return self._result(False, "execute_approved_batch", "Preview is missing or expired. Preview the batch again.")
        self._audit("approved_batch_started", {"steps": len(preview["steps"])})
        self._batch_approval_active = True
        try:
            return self.run_batch(preview["steps"])
        finally:
            self._batch_approval_active = False

    def search_action_history(self, query="", limit=50):
        try:
            limit = max(1, min(300, int(limit)))
        except (TypeError, ValueError):
            limit = 50
        query = str(query or "").strip().lower()
        audit_file = Path(self._feature_agent_dir) / "logs" / "actions.jsonl"
        records = []
        if audit_file.is_file():
            try:
                for line in audit_file.read_text(encoding="utf-8").splitlines()[-5000:]:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not query or query in json.dumps(record, ensure_ascii=False).lower():
                        records.append(record)
            except OSError as error:
                return self._result(False, "search_action_history", f"Could not read action history: {error}")
        return self._result(True, "search_action_history", f"Found {len(records[-limit:])} event(s).", events=records[-limit:])