import os
import threading
import time
import logging
import platform
import shutil
import subprocess
import ctypes
import base64
import io
import json
import socket
import winreg
import re
import importlib
import urllib.request
import urllib.error
import webbrowser
from difflib import get_close_matches
from urllib.parse import quote_plus, quote
from pathlib import Path
from arachne_features import ArachneFeatures
from arachne_desktop import DesktopController
from arachne_desktop_vision import LocalOllamaVisionPlanner

N8N_WEBHOOK_URL = "https://n8n.blackforce.ca/webhook/arachne"

# Playwright is optional so Arachne still starts if it isn't installed yet.
# Install with:  pip install playwright   then   playwright install chromium
try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

CodingDebuggingService = None
try:
    from arachne_coding import CodingDebuggingService
except ImportError:  # pragma: no cover
    pass

# These runtime dependencies are optional in many environments. Keep the app
# usable in headless or partially-installed setups instead of crashing at import time.
pyttsx3 = None
try:
    pyttsx3 = importlib.import_module("pyttsx3")
except ImportError:  # pragma: no cover
    pass

webview = None
try:
    webview = importlib.import_module("webview")
except ImportError:  # pragma: no cover
    pass


# ==========================================
# SETTINGS
# ==========================================

SAMPLE_RATE = 16000
FRAME_SIZE = 1280
WAKE_THRESHOLD = 0.5

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(BASE_DIR, "arachne.html")
OVERLAY_FILE = os.path.join(BASE_DIR, "overlay.html")

LOG_FOLDER = os.path.join(
    os.environ.get("LOCALAPPDATA", BASE_DIR),
    "Arachne"
)

os.makedirs(LOG_FOLDER, exist_ok=True)
LOG_FILE = os.path.join(LOG_FOLDER, "arachne.log")

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ==========================================
# OPTIONAL PACKAGES
# ==========================================

psutil = None
try:
    psutil = importlib.import_module("psutil")
except ImportError:
    pass

ImageGrab = None
try:
    ImageGrab = importlib.import_module("PIL.ImageGrab")
except ImportError:
    try:
        from PIL import ImageGrab as ImageGrab  # type: ignore
    except ImportError:
        pass

AudioUtilities = None
try:
    AudioUtilities = importlib.import_module("pycaw.pycaw").AudioUtilities
except ImportError:
    pass

pyautogui = None
try:
    pyautogui = importlib.import_module("pyautogui")
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.15
except ImportError:
    pass


class _FasterWhisperPyAVCompat:
    def __init__(self, av_module):
        self._av_module = av_module

    def __getattr__(self, name):
        return getattr(self._av_module, name)

    def open(self, *args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return self._av_module.open(*args, **kwargs)


def _configure_faster_whisper_av_compat():
    import av

    major_version = int(av.__version__.split(".", 1)[0])
    if major_version < 19:
        return

    from faster_whisper import audio

    if not isinstance(audio.av, _FasterWhisperPyAVCompat):
        audio.av = _FasterWhisperPyAVCompat(audio.av)


# ==========================================
# TEXT TO SPEECH
# ==========================================

def speak(text):
    try:
        if pyttsx3 is None:
            logging.warning("Text-to-speech is unavailable because pyttsx3 is not installed.")
            return False

        logging.info("Speaking: %s", text)
        engine = pyttsx3.init()
        engine.setProperty("rate", 180)
        engine.setProperty("volume", 1.0)
        engine.say(text)
        engine.runAndWait()
        engine.stop()
        return True
    except Exception:
        logging.exception("Text-to-speech failed")
        return False


# ==========================================
# PC BRIDGE API
# ==========================================

# ==========================================
# FAST YOUTUBE (headless Playwright + MPV)
# ==========================================

def fast_youtube_search_and_play(search_query):
    """Find the first YouTube result with Playwright, then open it in MPV or a browser."""
    search_query = str(search_query or "").strip()
    if not search_query:
        return {"success": False, "message": "No YouTube search was provided."}

    if sync_playwright is None:
        return {
            "success": False,
            "message": "Playwright is not installed. Run: pip install playwright, then: playwright install chromium"
        }

    search_url = "https://www.youtube.com/results?search_query=" + quote_plus(search_query)
    first_video_url = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()

                # Skip heavy stuff we don't need (images, fonts, CSS, media) for speed.
                page.route(
                    "**/*",
                    lambda route: route.abort()
                    if route.request.resource_type in ("image", "media", "font", "stylesheet")
                    else route.continue_()
                )

                page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_selector("a#video-title", timeout=10000)
                href = page.locator("a#video-title").first.get_attribute("href")

                if href:
                    first_video_url = href if href.startswith("http") else "https://www.youtube.com" + href
            finally:
                browser.close()
    except Exception as e:
        logging.exception("fast_youtube_search_and_play failed")
        return {"success": False, "message": "Fast YouTube search failed: " + str(e)}

    if not first_video_url:
        return {"success": False, "message": "No YouTube video was found for " + search_query + "."}

    mpv_path = shutil.which("mpv")
    if mpv_path:
        try:
            subprocess.Popen([mpv_path, first_video_url])
        except Exception as error:
            return {"success": False, "message": "Could not start MPV: " + str(error)}
        message = "Playing " + search_query + " on YouTube in MPV."
    else:
        try:
            if not webbrowser.open(first_video_url):
                return {"success": False, "message": "Could not open the YouTube result in your default browser."}
        except Exception as error:
            return {"success": False, "message": "Could not open YouTube in your default browser: " + str(error)}
        message = "Opened " + search_query + " on YouTube in your default browser."

    return {
        "success": True,
        "message": message,
        "url": first_video_url
    }


class ArachnePC:
    """Safe allowlisted Windows control layer for Arachne."""

    def __init__(self):
        home = Path.home()
        self.allowed_folders = {
            "home": home,
            "downloads": home / "Downloads",
            "documents": home / "Documents",
            "desktop": home / "Desktop",
            "pictures": home / "Pictures",
            "music": home / "Music",
            "videos": home / "Videos",
            "favorites": home / "Favorites",
            "contacts": home / "Contacts",
            "links": home / "Links",
            "saved games": home / "Saved Games",
            "searches": home / "Searches",
            "onedrive": home / "OneDrive",
            "arachne": Path(BASE_DIR),
        }

        # Build a catalog of normal installed apps from Windows' own
        # Start Menu/Desktop shortcuts and App Paths registry entries.
        self.app_catalog = self._discover_installed_apps()
        window_provider = getattr(self, "_enumerate_windows", None)
        self._desktop_controller = DesktopController(
            input_driver=pyautogui,
            windows_provider=window_provider if callable(window_provider) else None,
        )
        self._desktop_vision = LocalOllamaVisionPlanner()

    def ping(self):
        logging.info("PC bridge ping received")
        return {
            "success": True,
            "message": "ARACHNE PC BRIDGE ONLINE"
        }

    def desktop_control_status(self):
        status = self._desktop_controller.status()
        vision = self._desktop_vision.status()
        status["vision"] = vision
        status["message"] = f"{status['message']} {vision['message']}"
        return status

    def enable_desktop_control(self, confirmed=False):
        status = self._desktop_controller.set_enabled(True, confirmed=bool(confirmed))
        if status.get("success"):
            return self.desktop_control_status()
        return status

    def disable_desktop_control(self):
        status = self._desktop_controller.set_enabled(False)
        self._desktop_vision.cancel()
        return status

    def begin_desktop_task(self, goal):
        return self._desktop_controller.begin_task(goal)

    def end_desktop_task(self):
        return self._desktop_controller.end_task()

    def emergency_stop_desktop_control(self):
        status = self._desktop_controller.stop()
        self._desktop_vision.cancel()
        return status

    def plan_desktop_action(self, goal, step, history=None):
        capture = self.capture_screen_for_vision()
        if not capture.get("success"):
            return capture
        try:
            decision = self._desktop_vision.plan(
                goal,
                step,
                history,
                capture["image_base64"],
            )
            self._desktop_controller._ensure_active()
            return {"success": True, "decision": decision}
        except Exception as error:
            logging.warning("Local desktop planning failed: %s", error)
            return {"success": False, "message": str(error)[:400]}

    def analyze_desktop_screen(self, prompt):
        capture = self.capture_screen_for_vision()
        if not capture.get("success"):
            return {"success": False, "answer": capture.get("message", "Screen capture failed.")}
        try:
            answer = self._desktop_vision.describe(prompt, capture["image_base64"])
            if not self._desktop_controller.status().get("enabled"):
                return {"success": False, "answer": "Desktop control was stopped during local screen analysis."}
            return {"success": True, "answer": answer}
        except Exception as error:
            logging.warning("Local desktop screen analysis failed: %s", error)
            return {"success": False, "answer": "Local screen analysis failed: " + str(error)[:400]}

    def desktop_action(self, action, payload=None, approved=False):
        request = dict(payload) if isinstance(payload, dict) else {}
        request["action"] = str(action or request.get("action") or "")
        return self.execute_ui_action(request, approved=approved)

    def stop_desktop_control(self, *args):
        status = self._desktop_controller.stop()
        self._desktop_vision.cancel()
        return status

    # ======================================
    # VOICE OVERLAY BRIDGE
    # ======================================

    def overlay_command(self, message):
        """
        Send a command from the small voice pill into the SAME askArachne()
        function used by the full HUD.
        """
        try:
            message = str(message or "").strip()

            if not message:
                return {
                    "success": False,
                    "message": "No command was provided."
                }

            if len(message) > 1000:
                return {
                    "success": False,
                    "message": "Voice command is too long."
                }

            if "window" not in globals():
                return {
                    "success": False,
                    "message": "Main window is not initialized."
                }

            script = "void askArachne(" + json.dumps(message) + ");"
            window.evaluate_js(script)

            return {
                "success": True,
                "message": "Command sent to Arachne."
            }

        except Exception as error:
            logging.exception("Overlay command bridge failed")
            return {
                "success": False,
                "message": "Could not send the overlay command: " + str(error)
            }

    def overlay_event(self, status, text=""):
        """
        Update the floating pill from the main Arachne HUD.
        """
        try:
            status = str(status or "READY")[:32]
            text = str(text or "")[:1000]

            if "overlay_window" not in globals():
                return {"success": False, "message": "Overlay is not ready."}

            script = (
                "window.setArachneOverlayState("
                + json.dumps(status)
                + ", "
                + json.dumps(text)
                + ");"
            )

            overlay_window.evaluate_js(script)

            return {"success": True}

        except Exception:
            logging.exception("Overlay status update failed")
            return {"success": False, "message": "Overlay update failed."}

    def show_main_window(self):
        try:
            if "window" not in globals():
                return {"success": False, "message": "Main window is not initialized."}
            window.show()
            try:
                window.restore()
            except Exception:
                pass
            return {"success": True, "message": "Arachne opened."}
        except Exception as error:
            logging.exception("Could not show main Arachne window")
            return {"success": False, "message": str(error)}

    def execute(self, action, target=None, value=None):
        try:
            action = str(action or "").strip().lower()
            logging.info("PC ACTION | %s | %s | %s", action, target, value)

            actions = {
                # Apps / folders / sites
                "open_app": lambda: self.open_app(target),
                "close_app": lambda: self.close_app(target),
                "refresh_apps": self.refresh_apps,
                "list_apps": self.list_apps,
                "search_apps": lambda: self.search_apps(target),
                "open_folder": lambda: self.open_folder(target),
                "open_website": lambda: self.open_website(target),
                "open_site": lambda: self.open_site(target),
                "open_system_page": lambda: self.open_system_page(target),
                "google_search": lambda: self.google_search(target),
                "fast_youtube_play": lambda: fast_youtube_search_and_play(target),

                # PC information
                "system_info": self.system_info,
                "storage": self.storage_info,
                "resources": self.resource_info,
                "battery": self.battery_info,
                "network": self.network_info,
                "uptime": self.uptime_info,
                "running_apps": self.running_apps,
                "active_window": self.active_window_info,
                "date_time": self.date_time_info,
                "screen_size": self.screen_size_info,
                "mouse_position": self.mouse_position_info,
                "capabilities": self.capabilities,

                # Screenshot / vision
                "screenshot": self.take_screenshot,
                "screen_vision": self.capture_screen_for_vision,

                # Audio / media
                "set_volume": lambda: self.set_volume(value),
                "get_volume": self.get_volume,
                "volume_up": lambda: self.media_key("volume_up"),
                "volume_down": lambda: self.media_key("volume_down"),
                "mute": lambda: self.set_mute(True),
                "unmute": lambda: self.set_mute(False),
                "play_pause": lambda: self.media_key("play_pause"),
                "media_stop": lambda: self.media_key("media_stop"),
                "next_track": lambda: self.media_key("next_track"),
                "previous_track": lambda: self.media_key("previous_track"),

                # Window management
                "minimize_window": lambda: self.window_action("minimize"),
                "maximize_window": lambda: self.window_action("maximize"),
                "restore_window": lambda: self.window_action("restore"),
                "close_window": lambda: self.window_action("close"),
                "show_desktop": lambda: self.window_action("show_desktop"),
                "switch_window": lambda: self.window_action("switch"),
                "snap_left": lambda: self.keyboard_shortcut("snap_left"),
                "snap_right": lambda: self.keyboard_shortcut("snap_right"),
                "task_view": lambda: self.keyboard_shortcut("task_view"),
                "start_menu": lambda: self.keyboard_shortcut("start_menu"),
                "search_windows": lambda: self.keyboard_shortcut("search_windows"),
                "quick_settings": lambda: self.keyboard_shortcut("quick_settings"),
                "notification_center": lambda: self.keyboard_shortcut("notification_center"),

                # Browser navigation
                "browser_back": lambda: self.keyboard_shortcut("browser_back"),
                "browser_forward": lambda: self.keyboard_shortcut("browser_forward"),
                "browser_refresh": lambda: self.keyboard_shortcut("browser_refresh"),
                "browser_hard_refresh": lambda: self.keyboard_shortcut("browser_hard_refresh"),
                "browser_home": lambda: self.keyboard_shortcut("browser_home"),
                "new_tab": lambda: self.keyboard_shortcut("new_tab"),
                "close_tab": lambda: self.keyboard_shortcut("close_tab"),
                "reopen_tab": lambda: self.keyboard_shortcut("reopen_tab"),
                "next_tab": lambda: self.keyboard_shortcut("next_tab"),
                "previous_tab": lambda: self.keyboard_shortcut("previous_tab"),
                "focus_address_bar": lambda: self.keyboard_shortcut("focus_address_bar"),
                "browser_find": lambda: self.keyboard_shortcut("browser_find"),
                "browser_history": lambda: self.keyboard_shortcut("browser_history"),
                "browser_downloads": lambda: self.keyboard_shortcut("browser_downloads"),
                "browser_fullscreen": lambda: self.keyboard_shortcut("browser_fullscreen"),
                "zoom_in": lambda: self.keyboard_shortcut("zoom_in"),
                "zoom_out": lambda: self.keyboard_shortcut("zoom_out"),
                "zoom_reset": lambda: self.keyboard_shortcut("zoom_reset"),

                # Editing / typing
                "copy": lambda: self.keyboard_shortcut("copy"),
                "paste": lambda: self.keyboard_shortcut("paste"),
                "cut": lambda: self.keyboard_shortcut("cut"),
                "undo": lambda: self.keyboard_shortcut("undo"),
                "redo": lambda: self.keyboard_shortcut("redo"),
                "save": lambda: self.keyboard_shortcut("save"),
                "save_as": lambda: self.keyboard_shortcut("save_as"),
                "select_all": lambda: self.keyboard_shortcut("select_all"),
                "find": lambda: self.keyboard_shortcut("find"),
                "print": lambda: self.keyboard_shortcut("print"),
                "escape": lambda: self.keyboard_shortcut("escape"),
                "enter": lambda: self.keyboard_shortcut("enter"),
                "tab": lambda: self.keyboard_shortcut("tab"),
                "shift_tab": lambda: self.keyboard_shortcut("shift_tab"),
                "delete_key": lambda: self.keyboard_shortcut("delete_key"),
                "backspace": lambda: self.keyboard_shortcut("backspace"),
                "page_up": lambda: self.keyboard_shortcut("page_up"),
                "page_down": lambda: self.keyboard_shortcut("page_down"),
                "home_key": lambda: self.keyboard_shortcut("home_key"),
                "end_key": lambda: self.keyboard_shortcut("end_key"),

                # Virtual desktops
                "new_virtual_desktop": lambda: self.keyboard_shortcut("new_virtual_desktop"),
                "close_virtual_desktop": lambda: self.keyboard_shortcut("close_virtual_desktop"),
                "next_virtual_desktop": lambda: self.keyboard_shortcut("next_virtual_desktop"),
                "previous_virtual_desktop": lambda: self.keyboard_shortcut("previous_virtual_desktop"),

                # Clipboard
                "get_clipboard": self.get_clipboard,
                "set_clipboard": lambda: self.set_clipboard(target),
                "clear_clipboard": self.clear_clipboard,

                # Safe system actions
                "lock_pc": self.lock_pc,
                "shutdown_pc": self.shutdown_pc,
                "restart_pc": self.restart_pc,
                "sleep_pc": self.sleep_pc,
                "hibernate_pc": self.hibernate_pc,
                "logoff_pc": self.logoff_pc,
                "open_task_manager": self.open_task_manager,
                "open_control_panel": self.open_control_panel,
                "open_run_dialog": self.open_run_dialog,
                "open_file_explorer": self.open_file_explorer,
                "open_command_prompt": self.open_command_prompt,
                "open_powershell": self.open_powershell,
                "open_terminal": self.open_terminal,
                "open_path": lambda: self.open_path(target),
                "list_directory": lambda: self.list_directory(target),
                "create_folder": lambda: self.create_folder(target),
                "create_folder_tree": lambda: self.create_folder_tree(target, value),
                "delete_file": lambda: self.delete_path(target, "file"),
                "delete_folder": lambda: self.delete_path(target, "folder"),
                "organize_folder": lambda: self.organize_folder(target, value),
                "rename_path": lambda: self.rename_path(target, value),
                "copy_path": lambda: self.copy_path(target, value),
                "read_text_file": lambda: self.read_text_file(target),
                "write_text_file": lambda: self.write_text_file(target, value),
                "search_files": lambda: self.search_files(value if value is not None else target, target if value is not None else None),
                "list_processes": self.list_processes,
                "kill_process": lambda: self.kill_process(target),
                "system_paths": self.system_paths,
                "list_drives": self.list_drives,
                "drive_info": lambda: self.drive_info(target),
                "ip_info": self.ip_info,
                "public_ip": self.public_ip,
                "wifi_networks": self.wifi_networks,
                "network_interfaces": self.network_interfaces,
                "weather_now": lambda: self.weather_now(target),
                "save_note": lambda: self.save_note(target, value),
                "list_notes": self.list_notes,
                "read_last_note": self.read_last_note,
                "focus_window": lambda: self.focus_window(target),
                "recent_files": lambda: self.recent_files(target),
                "open_recent_file": lambda: self.open_recent_file(target),
                "recent_downloads": self.recent_downloads,
                "open_recent_download": self.open_recent_download,
                "clear_temp_files": self.clear_temp_files,
                "empty_recycle_bin": self.empty_recycle_bin,
                "toggle_caps_lock": self.toggle_caps_lock,
                "toggle_num_lock": self.toggle_num_lock,
                "move_mouse_center": self.move_mouse_center,
                "click_mouse_center": self.click_mouse_center,
                "list_startup_apps": self.list_startup_apps,
                "add_startup_app": lambda: self.add_startup_app(target, value),
                "remove_startup_app": lambda: self.remove_startup_app(target),
                "set_wallpaper": lambda: self.set_wallpaper(target),
                "set_theme_dark": self.set_theme_dark,
                "set_theme_light": self.set_theme_light,
                "get_monitor_info": self.get_monitor_info,
                "get_idle_time": self.get_idle_time,
                "list_services": self.list_services,
                "start_service": lambda: self.start_service(target),
                "stop_service": lambda: self.stop_service(target),
                "restart_service": lambda: self.restart_service(target),
                "open_recycle_bin": self.open_recycle_bin,
                "open_this_pc": self.open_this_pc,
                "open_device_manager": self.open_device_manager,
                "save_work_profile": lambda: self.save_work_profile(target, value),
                "list_work_profiles": self.list_work_profiles,
                "launch_work_profile": lambda: self.launch_work_profile(target),
                "save_task": lambda: self.save_task(target, value),
                "list_tasks": self.list_tasks,
                "complete_task": lambda: self.complete_task(target),
                "update_task": lambda: self.update_task(target, value),
                "delete_task": lambda: self.delete_task(target),
                "postpone_task": lambda: self.postpone_task(target, value),
                "query_tasks": lambda: self.query_tasks(target, value or "due"),
                "task_summary": self.task_summary,
                "add_reminder": lambda: self.add_reminder(target, value),
                "list_reminders": lambda: self.list_reminders(target),
                "snooze_reminder": lambda: self.snooze_reminder(target, value or 5),
                "dismiss_reminder": lambda: self.dismiss_reminder(target),
                "pending_reminder_notifications": self.pending_reminder_notifications,
                "acknowledge_reminder_notification": lambda: self.acknowledge_reminder_notification(target),
                "create_project": lambda: self.create_project(target, value),
                "list_projects": self.list_projects,
                "activate_project": lambda: self.activate_project(target),
                "add_project_path": lambda: self.add_project_path(target, value),
                "remove_project_path": lambda: self.remove_project_path(target, value),
                "save_project_note": lambda: self.save_project_note(target, value),
                "save_project_task": lambda: self.execute_project_task(target, value),
                "project_brief": lambda: self.project_brief(target),
                "create_backup": self.create_backup,
                "list_backups": self.list_backups,
                "verify_backup": lambda: self.verify_backup(target),
                "preview_backup_restore": lambda: self.preview_backup_restore(target, value),
                "restore_backup": lambda: self.restore_backup(target, value),
                "start_macro_recording": lambda: self.start_macro_recording(target, bool(value)),
                "stop_macro_recording": self.stop_macro_recording,
                "play_macro": lambda: self.play_macro(target),
                "list_macros": self.list_macros,
                "rename_macro": lambda: self.rename_macro(target, value),
                "delete_macro": lambda: self.delete_macro(target),
                "preview_batch": lambda: self.preview_batch(value),
                "execute_approved_batch": lambda: self.execute_approved_batch(target),
                "search_action_history": lambda: self.search_action_history(target, value or 50),
                "daily_brief": self.daily_brief,
                "focus_mode": lambda: self.focus_mode(True),
                "exit_focus_mode": lambda: self.focus_mode(False),
                "brightness_up": self.brightness_up,
                "brightness_down": self.brightness_down,
                "set_brightness": lambda: self.set_brightness(value),
                "get_brightness": self.get_brightness,
                "clipboard_history": lambda: self.get_clipboard_history(limit=value if value is not None else 20),
            }

            handler = actions.get(action)
            if not handler:
                return {
                    "success": False,
                    "message": "That PC action is not allowed."
                }

            result = handler()

            if hasattr(self, "_audit"):
                audit_payload = {"action": action}
                if self._config.get("log_sensitive_actions", False):
                    audit_payload.update({"target": target, "value": value})
                else:
                    audit_payload["arguments"] = "redacted"
                self._audit("pc_action", audit_payload, success=not isinstance(result, dict) or result.get("success", True))

            if hasattr(self, "_record_macro_step"):
                self._record_macro_step(action, target, value, result)

            return result

        except Exception as error:
            logging.exception("PC action failed")
            return {
                "success": False,
                "message": "PC command failed: " + str(error)
            }

    # ======================================
    # INSTALLED APP DISCOVERY
    # ======================================

    @staticmethod
    def _normalize_app_name(name):
        name = str(name or "").strip().lower()
        name = re.sub(r"\.(exe|lnk|url)$", "", name)
        name = name.replace("&", " and ")
        name = re.sub(r"[^a-z0-9]+", " ", name)
        return " ".join(name.split())

    @staticmethod
    def _safe_catalog_name(name):
        lowered = str(name or "").strip().lower()
        blocked_terms = {
            "uninstall", "uninstaller", "setup", "installer", "install ",
            "repair", "remove ", "readme", "license", "documentation",
            "release notes", "website", "help", "manual"
        }
        return bool(lowered) and not any(term in lowered for term in blocked_terms)

    def _catalog_add(self, catalog, display_name, kind, target):
        display_name = str(display_name or "").strip()
        if not display_name or not self._safe_catalog_name(display_name):
            return

        normalized = self._normalize_app_name(display_name)
        if not normalized:
            return

        entry = {
            "name": display_name,
            "kind": kind,
            "target": str(target),
        }

        existing = catalog.get(normalized)
        if existing is None or (kind == "shortcut" and existing.get("kind") != "shortcut"):
            catalog[normalized] = entry

        stem = self._normalize_app_name(Path(str(target)).stem)
        if stem and stem not in catalog and self._safe_catalog_name(stem):
            catalog[stem] = entry

    def _discover_installed_apps(self):
        catalog = {}
        home = Path.home()

        shortcut_roots = [
            home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
                / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            home / "Desktop",
            Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
        ]

        for root in shortcut_roots:
            try:
                if not root.exists():
                    continue

                for pattern in ("*.lnk", "*.url"):
                    for path in root.rglob(pattern):
                        self._catalog_add(
                            catalog,
                            path.stem,
                            "shortcut",
                            path
                        )
            except Exception:
                logging.exception("Could not scan app shortcut folder: %s", root)

        registry_roots = [
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
        ]

        for hive, key_path in registry_roots:
            try:
                with winreg.OpenKey(hive, key_path) as root_key:
                    subkey_count = winreg.QueryInfoKey(root_key)[0]

                    for index in range(subkey_count):
                        try:
                            subkey_name = winreg.EnumKey(root_key, index)
                            with winreg.OpenKey(root_key, subkey_name) as subkey:
                                executable, _ = winreg.QueryValueEx(subkey, None)

                            executable = str(executable or "").strip().strip('"')
                            if not executable:
                                continue

                            path = Path(executable)
                            display_name = path.stem or subkey_name
                            self._catalog_add(
                                catalog,
                                display_name,
                                "executable",
                                executable
                            )
                        except Exception:
                            continue
            except FileNotFoundError:
                pass
            except PermissionError:
                pass
            except Exception:
                logging.exception("Could not scan App Paths registry key: %s", key_path)

        logging.info("Installed app catalog built with %d names", len(catalog))
        return catalog

    def refresh_apps(self):
        self.app_catalog = self._discover_installed_apps()
        return {
            "success": True,
            "action": "refresh_apps",
            "message": f"App catalog refreshed. {len(self.app_catalog)} app names found.",
            "count": len(self.app_catalog),
        }

    def list_apps(self):
        names = sorted({entry["name"] for entry in self.app_catalog.values()}, key=str.lower)
        return {
            "success": True,
            "action": "list_apps",
            "message": f"Arachne found {len(names)} installed app entries.",
            "count": len(names),
            "apps": names[:300],
            "truncated": len(names) > 300,
        }

    def search_apps(self, query):
        query = self._normalize_app_name(query)
        if not query:
            return {"success": False, "message": "No app search was provided."}

        keys = list(self.app_catalog.keys())

        exact = self.app_catalog.get(query)
        if exact:
            matches = [exact["name"]]
        else:
            contains = [
                self.app_catalog[key]["name"]
                for key in keys
                if query in key or key in query
            ]

            fuzzy_keys = get_close_matches(query, keys, n=12, cutoff=0.52)
            fuzzy = [self.app_catalog[key]["name"] for key in fuzzy_keys]

            matches = []
            seen = set()
            for name in contains + fuzzy:
                lowered = name.lower()
                if lowered not in seen:
                    seen.add(lowered)
                    matches.append(name)
                if len(matches) >= 15:
                    break

        return {
            "success": True,
            "action": "search_apps",
            "query": query,
            "matches": matches,
            "message": (
                "Matching apps: " + ", ".join(matches)
                if matches else
                "No matching installed apps were found."
            ),
        }

    def _open_discovered_app(self, requested_name):
        if not self.app_catalog:
            self.app_catalog = self._discover_installed_apps()

        query = self._normalize_app_name(requested_name)
        if not query:
            return None

        entry = self.app_catalog.get(query)

        if entry is None:
            candidates = [
                key for key in self.app_catalog
                if query == key
                or key.startswith(query + " ")
                or query.startswith(key + " ")
            ]
            if len(candidates) == 1:
                entry = self.app_catalog[candidates[0]]

        if entry is None:
            close = get_close_matches(
                query,
                list(self.app_catalog.keys()),
                n=3,
                cutoff=0.72
            )

            if len(close) == 1:
                entry = self.app_catalog[close[0]]
            elif len(close) > 1:
                if close[0] == query or not close[1].startswith(close[0]):
                    entry = self.app_catalog[close[0]]

        if entry is None:
            return None

        try:
            target = entry["target"]
            kind = entry["kind"]

            if kind == "shortcut":
                os.startfile(target)
            elif kind == "executable":
                subprocess.Popen([target])
            else:
                return None

            return {
                "success": True,
                "action": "open_app",
                "message": entry["name"] + " opened.",
                "app": entry["name"],
                "source": kind,
            }
        except Exception as error:
            logging.exception("Could not open discovered app: %s", entry)
            return {
                "success": False,
                "message": "Arachne found " + entry["name"] + " but could not open it: " + str(error)
            }

    # ======================================
    # APPLICATIONS
    # ======================================

    def open_app(self, app):
        app = str(app or "").strip().lower()

        if not app:
            return {"success": False, "message": "No application was specified."}

        if app == "spotify":
            try:
                os.startfile("spotify:")
                return {"success": True, "message": "Spotify opened."}
            except Exception:
                candidates = [
                    Path(os.environ.get("APPDATA", "")) / "Spotify" / "Spotify.exe",
                    Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "Spotify.exe",
                ]
                for path in candidates:
                    if path.exists():
                        subprocess.Popen([str(path)])
                        return {"success": True, "message": "Spotify opened."}
                return {"success": False, "message": "Spotify was not found."}

        if app == "discord":
            updater = Path(os.environ.get("LOCALAPPDATA", "")) / "Discord" / "Update.exe"
            if updater.exists():
                subprocess.Popen([str(updater), "--processStart", "Discord.exe"])
                return {"success": True, "message": "Discord opened."}
            try:
                os.startfile("discord:")
                return {"success": True, "message": "Discord opened."}
            except Exception:
                return {"success": False, "message": "Discord was not found."}

        if app == "chrome":
            candidates = [
                Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            ]
            for path in candidates:
                if path.exists():
                    subprocess.Popen([str(path)])
                    return {"success": True, "message": "Chrome opened."}
            return {"success": False, "message": "Chrome was not found."}

        if app == "edge":
            candidates = [
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ]
            for path in candidates:
                if path.exists():
                    subprocess.Popen([str(path)])
                    return {"success": True, "message": "Microsoft Edge opened."}
            return {"success": False, "message": "Microsoft Edge was not found."}

        if app == "vscode":
            candidates = [
                Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Microsoft VS Code" / "Code.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft VS Code" / "Code.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft VS Code" / "Code.exe",
            ]
            for path in candidates:
                if path.exists():
                    subprocess.Popen([str(path)])
                    return {"success": True, "message": "VS Code opened."}
            try:
                subprocess.Popen(["code"])
                return {"success": True, "message": "VS Code opened."}
            except Exception:
                return {"success": False, "message": "VS Code was not found."}

        simple_apps = {
            "notepad": ["notepad.exe"],
            "calculator": ["calc.exe"],
            "file explorer": ["explorer.exe"],
            "explorer": ["explorer.exe"],
            "terminal": ["wt.exe"],
            "windows terminal": ["wt.exe"],
            "task manager": ["taskmgr.exe"],
            "paint": ["mspaint.exe"],
            "snipping tool": ["snippingtool.exe"],
            "control panel": ["control.exe"],
            "character map": ["charmap.exe"],
            "magnifier": ["magnify.exe"],
            "on screen keyboard": ["osk.exe"],
            "wordpad": ["write.exe"],
        }

        if app in simple_apps:
            try:
                subprocess.Popen(simple_apps[app])
                return {"success": True, "message": app.title() + " opened."}
            except Exception:
                return {"success": False, "message": app.title() + " was not found."}

        uri_apps = {
            "settings": "ms-settings:",
            "camera": "microsoft.windows.camera:",
            "photos": "ms-photos:",
            "clock": "ms-clock:",
            "calculator app": "calculator:",
            "mail": "outlookmail:",
            "maps": "bingmaps:",
            "store": "ms-windows-store:",
        }

        if app in uri_apps:
            try:
                os.startfile(uri_apps[app])
                return {"success": True, "message": app.title() + " opened."}
            except Exception:
                return {"success": False, "message": app.title() + " could not be opened."}

        discovered = self._open_discovered_app(app)
        if discovered is not None:
            return discovered

        suggestions = self.search_apps(app).get("matches", [])
        return {
            "success": False,
            "message": (
                app.title() + " was not found in Arachne's installed-app catalog."
                + (
                    " Did you mean: " + ", ".join(suggestions[:5]) + "?"
                    if suggestions else
                    ""
                )
            )
        }

    def close_app(self, app):
        app = str(app or "").strip().lower()
        allowed = {
            "spotify": "Spotify.exe",
            "discord": "Discord.exe",
            "chrome": "chrome.exe",
            "edge": "msedge.exe",
            "vscode": "Code.exe",
            "notepad": "notepad.exe",
            "calculator": "CalculatorApp.exe",
            "paint": "mspaint.exe",
            "terminal": "WindowsTerminal.exe",
            "windows terminal": "WindowsTerminal.exe",
        }

        process = allowed.get(app)
        if not process:
            return {"success": False, "message": "That app is not in Arachne's close-app allowlist."}

        result = subprocess.run(
            ["taskkill", "/IM", process],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )

        if result.returncode == 0:
            return {"success": True, "message": app.title() + " closed."}

        return {"success": False, "message": app.title() + " does not appear to be running."}

    # ======================================
    # FOLDERS / WEBSITES
    # ======================================

    def open_folder(self, folder):
        folder = str(folder or "").strip().lower()
        path = self.allowed_folders.get(folder)

        if not path:
            return {"success": False, "message": "That folder is not in Arachne's allowed list."}
        if not path.exists():
            return {"success": False, "message": folder.title() + " folder was not found."}

        os.startfile(str(path))
        return {"success": True, "message": folder.title() + " opened."}

    def open_website(self, url):
        url = str(url or "").strip()
        if not (url.startswith("https://") or url.startswith("http://")):
            return {"success": False, "message": "Only normal HTTP or HTTPS websites are allowed."}

        os.startfile(url)
        return {"success": True, "message": "Website opened."}

    def open_site(self, site):
        site = str(site or "").strip().lower()
        
        sites = {
            
            # SEARCH ENGINES AND REFERENCE
            "google": "https://www.google.com",
            "bing": "https://www.bing.com",
            "duckduckgo": "https://duckduckgo.com",
            "brave search": "https://search.brave.com",
            "startpage": "https://www.startpage.com",
            "kagi": "https://kagi.com",
            "wikipedia": "https://www.wikipedia.org",
            "britannica": "https://www.britannica.com",
            "wikihow": "https://www.wikihow.com",
            "internet archive": "https://archive.org",
            "wayback machine": "https://web.archive.org",
            "wolfram alpha": "https://www.wolframalpha.com",
            "google scholar": "https://scholar.google.com",
            "semantic scholar": "https://www.semanticscholar.org",
            "researchgate": "https://www.researchgate.net",
            "arxiv": "https://arxiv.org",
            "crossref": "https://search.crossref.org",
            "worldcat": "https://search.worldcat.org",

            # AI ASSISTANTS AND AI RESEARCH
            "chatgpt": "https://chatgpt.com",
            "openai": "https://openai.com",
            "openai platform": "https://platform.openai.com",
            "anthropic": "https://www.anthropic.com",
            "claude": "https://claude.ai",
            "google gemini": "https://gemini.google.com",
            "microsoft copilot": "https://copilot.microsoft.com",
            "perplexity": "https://www.perplexity.ai",
            "poe": "https://poe.com",
            "hugging face": "https://huggingface.co",
            "hugging face models": "https://huggingface.co/models",
            "hugging face datasets": "https://huggingface.co/datasets",
            "hugging face spaces": "https://huggingface.co/spaces",
            "replicate": "https://replicate.com",
            "fal ai": "https://fal.ai",
            "together ai": "https://www.together.ai",
            "groq": "https://groq.com",
            "ollama": "https://ollama.com",
            "lm studio": "https://lmstudio.ai",
            "kaggle models": "https://www.kaggle.com/models",
            "papers with code": "https://paperswithcode.com",
            "lmsys arena": "https://lmarena.ai",
            "futurepedia": "https://www.futurepedia.io",
            "theresanaiforthat": "https://theresanaiforthat.com",
            "product hunt": "https://www.producthunt.com",

            # PROGRAMMING AND SOFTWARE DEVELOPMENT
            "github": "https://github.com",
            "github explore": "https://github.com/explore",
            "github trending": "https://github.com/trending",
            "gitlab": "https://gitlab.com",
            "bitbucket": "https://bitbucket.org",
            "stackoverflow": "https://stackoverflow.com",
            "stack overflow": "https://stackoverflow.com",
            "stack exchange": "https://stackexchange.com",
            "dev community": "https://dev.to",
            "hashnode": "https://hashnode.com",
            "codepen": "https://codepen.io",
            "codesandbox": "https://codesandbox.io",
            "stackblitz": "https://stackblitz.com",
            "replit": "https://replit.com",
            "glitch": "https://glitch.com",
            "jsfiddle": "https://jsfiddle.net",
            "leetcode": "https://leetcode.com",
            "hackerrank": "https://www.hackerrank.com",
            "codewars": "https://www.codewars.com",
            "exercism": "https://exercism.org",
            "project euler": "https://projecteuler.net",
            "advent of code": "https://adventofcode.com",
            "freecodecamp": "https://www.freecodecamp.org",
            "the odin project": "https://www.theodinproject.com",
            "roadmap.sh": "https://roadmap.sh",
            "roadmap": "https://roadmap.sh",
            "mdn": "https://developer.mozilla.org",
            "mdn web docs": "https://developer.mozilla.org",
            "w3schools": "https://www.w3schools.com",
            "geeksforgeeks": "https://www.geeksforgeeks.org",
            "tutorialspoint": "https://www.tutorialspoint.com",
            "devdocs": "https://devdocs.io",
            "read the docs": "https://readthedocs.org",
            "git book": "https://git-scm.com/book/en/v2",
            "git documentation": "https://git-scm.com/doc",
            "python docs": "https://docs.python.org/3/",
            "python package index": "https://pypi.org",
            "pypi": "https://pypi.org",
            "npm": "https://www.npmjs.com",
            "nodejs": "https://nodejs.org",
            "typescript": "https://www.typescriptlang.org",
            "rust": "https://www.rust-lang.org",
            "rust docs": "https://doc.rust-lang.org",
            "cpp reference": "https://en.cppreference.com",
            "cplusplus": "https://cplusplus.com",
            "java documentation": "https://docs.oracle.com/en/java/",
            "dev.java": "https://dev.java",
            "maven repository": "https://mvnrepository.com",
            "maven central": "https://central.sonatype.com",
            "spring": "https://spring.io",
            "vaadin": "https://vaadin.com",
            "react": "https://react.dev",
            "vue": "https://vuejs.org",
            "svelte": "https://svelte.dev",
            "nextjs": "https://nextjs.org",
            "tailwind css": "https://tailwindcss.com",
            "bootstrap": "https://getbootstrap.com",
            "vite": "https://vite.dev",
            "electron": "https://www.electronjs.org",
            "tauri": "https://tauri.app",
            "pywebview": "https://pywebview.flowrl.com",
            "fastapi": "https://fastapi.tiangolo.com",
            "flask": "https://flask.palletsprojects.com",
            "django": "https://www.djangoproject.com",
            "pytorch": "https://pytorch.org",
            "tensorflow": "https://www.tensorflow.org",
            "scikit learn": "https://scikit-learn.org",
            "numpy": "https://numpy.org",
            "pandas": "https://pandas.pydata.org",

            # CLOUD, DATABASES AND BACKEND
            "supabase": "https://supabase.com",
            "supabase dashboard": "https://supabase.com/dashboard",
            "firebase": "https://firebase.google.com",
            "appwrite": "https://appwrite.io",
            "convex": "https://www.convex.dev",
            "neon": "https://neon.tech",
            "planetscale": "https://planetscale.com",
            "mongodb": "https://www.mongodb.com",
            "mongodb atlas": "https://www.mongodb.com/products/platform/atlas-database",
            "postgresql": "https://www.postgresql.org",
            "mysql": "https://www.mysql.com",
            "redis": "https://redis.io",
            "cloudflare": "https://www.cloudflare.com",
            "cloudflare dashboard": "https://dash.cloudflare.com",
            "vercel": "https://vercel.com",
            "netlify": "https://www.netlify.com",
            "render": "https://render.com",
            "railway": "https://railway.com",
            "fly.io": "https://fly.io",
            "digitalocean": "https://www.digitalocean.com",
            "aws": "https://aws.amazon.com",
            "aws console": "https://console.aws.amazon.com",
            "microsoft azure": "https://azure.microsoft.com",
            "google cloud": "https://cloud.google.com",
            "docker hub": "https://hub.docker.com",
            "docker docs": "https://docs.docker.com",
            "kubernetes": "https://kubernetes.io",
            "terraform": "https://developer.hashicorp.com/terraform",
            "n8n": "https://n8n.io",
            "n8n docs": "https://docs.n8n.io",
            "postman": "https://www.postman.com",
            "insomnia": "https://insomnia.rest",
            "swagger": "https://swagger.io",
            "api reference": "https://www.postman.com/api-platform/api-documentation/",

            # CYBERSECURITY AND PRIVACY LEARNING
            "owasp": "https://owasp.org",
            "owasp top ten": "https://owasp.org/www-project-top-ten/",
            "portswigger academy": "https://portswigger.net/web-security",
            "tryhackme": "https://tryhackme.com",
            "hack the box": "https://www.hackthebox.com",
            "picoctf": "https://picoctf.org",
            "over the wire": "https://overthewire.org",
            "cyberchef": "https://gchq.github.io/CyberChef/",
            "have i been pwned": "https://haveibeenpwned.com",
            "kali linux docs": "https://www.kali.org/docs/",
            "mitre attack": "https://attack.mitre.org",
            "cisa": "https://www.cisa.gov",
            "privacy guides": "https://www.privacyguides.org",
            "eff": "https://www.eff.org",
            "proton": "https://proton.me",
            "tor project": "https://www.torproject.org",

            # SCHOOL, MATH AND LEARNING
            "khan academy": "https://www.khanacademy.org",
            "desmos": "https://www.desmos.com",
            "desmos calculator": "https://www.desmos.com/scientific",
            "geogebra": "https://www.geogebra.org",
            "symbolab": "https://www.symbolab.com",
            "mathway": "https://www.mathway.com",
            "brilliant": "https://brilliant.org",
            "ck12": "https://www.ck12.org",
            "openstax": "https://openstax.org",
            "quizlet": "https://quizlet.com",
            "knowt": "https://knowt.com",
            "studocu": "https://www.studocu.com",
            "course hero": "https://www.coursehero.com",
            "edx": "https://www.edx.org",
            "coursera": "https://www.coursera.org",
            "udemy": "https://www.udemy.com",
            "mit open courseware": "https://ocw.mit.edu",
            "harvard online": "https://pll.harvard.edu",
            "stanford online": "https://online.stanford.edu",
            "futurelearn": "https://www.futurelearn.com",
            "alison": "https://alison.com",
            "codecademy": "https://www.codecademy.com",
            "brilliant courses": "https://brilliant.org/courses/",
            "phet simulations": "https://phet.colorado.edu",
            "nasa education": "https://www.nasa.gov/learning-resources/",
            "national geographic education": "https://education.nationalgeographic.org",
            "canada education": "https://www.canada.ca/en/services/benefits/education.html",
            "manitoba education": "https://www.edu.gov.mb.ca",
            "duolingo": "https://www.duolingo.com",
            "wordreference": "https://www.wordreference.com",
            "reverso": "https://www.reverso.net",
            "deepl": "https://www.deepl.com",
            "grammarly": "https://www.grammarly.com",
            "languagetool": "https://languagetool.org",

            # GAME DEVELOPMENT AND 3D ART
            "blender": "https://www.blender.org",
            "blender manual": "https://docs.blender.org/manual/en/latest/",
            "blender tutorials": "https://www.youtube.com/results?search_query=Blender+tutorials",
            "unreal engine": "https://www.unrealengine.com",
            "unreal documentation": "https://dev.epicgames.com/documentation/en-us/unreal-engine",
            "unreal forums": "https://forums.unrealengine.com",
            "unity": "https://unity.com",
            "unity learn": "https://learn.unity.com",
            "godot": "https://godotengine.org",
            "godot docs": "https://docs.godotengine.org",
            "gamedev.net": "https://www.gamedev.net",
            "game developer": "https://www.gamedeveloper.com",
            "80 level": "https://80.lv",
            "polycount": "https://polycount.com",
            "artstation": "https://www.artstation.com",
            "sketchfab": "https://sketchfab.com",
            "cg cookie": "https://cgcookie.com",
            "ambientcg": "https://ambientcg.com",
            "poly haven": "https://polyhaven.com",
            "quixel megascans": "https://quixel.com/megascans",
            "fab marketplace": "https://www.fab.com",
            "itch.io": "https://itch.io",
            "itch game jams": "https://itch.io/jams",
            "game jolt": "https://gamejolt.com",
            "gamasutra archive": "https://www.gamedeveloper.com",
            "mixamo": "https://www.mixamo.com",
            "cascadeur": "https://cascadeur.com",
            "armor paint": "https://armorpaint.org",
            "substance 3d": "https://www.adobe.com/products/substance3d.html",
            "krita": "https://krita.org",
            "gimp": "https://www.gimp.org",
            "inkscape": "https://inkscape.org",
            "aseprite": "https://www.aseprite.org",
            "lospec": "https://lospec.com",
            "opengameart": "https://opengameart.org",
            "kenney assets": "https://kenney.nl/assets",
            "game-icons": "https://game-icons.net",

            # DESIGN, DRAWING AND IMAGE TOOLS
            "figma": "https://www.figma.com",
            "canva": "https://www.canva.com",
            "photopea": "https://www.photopea.com",
            "pixlr": "https://pixlr.com",
            "remove bg": "https://www.remove.bg",
            "unsplash": "https://unsplash.com",
            "pexels": "https://www.pexels.com",
            "pixabay": "https://pixabay.com",
            "wikimedia commons": "https://commons.wikimedia.org",
            "fonts google": "https://fonts.google.com",
            "dafont": "https://www.dafont.com",
            "font squirrel": "https://www.fontsquirrel.com",
            "coolors": "https://coolors.co",
            "adobe color": "https://color.adobe.com",
            "excalidraw": "https://excalidraw.com",
            "draw.io": "https://app.diagrams.net",
            "diagrams.net": "https://app.diagrams.net",
            "miro": "https://miro.com",
            "milanote": "https://milanote.com",
            "behance": "https://www.behance.net",
            "dribbble": "https://dribbble.com",
            "lottiefiles": "https://lottiefiles.com",
            "iconify": "https://iconify.design",
            "lucide icons": "https://lucide.dev",
            "heroicons": "https://heroicons.com",
            "svgrepo": "https://www.svgrepo.com",
            "simple icons": "https://simpleicons.org",

            # PRODUCTIVITY AND ORGANIZATION
            "notion": "https://www.notion.so",
            "notion templates": "https://www.notion.com/templates",
            "obsidian": "https://obsidian.md",
            "logseq": "https://logseq.com",
            "anytype": "https://anytype.io",
            "evernote": "https://evernote.com",
            "todoist": "https://todoist.com",
            "ticktick": "https://ticktick.com",
            "trello": "https://trello.com",
            "asana": "https://asana.com",
            "clickup": "https://clickup.com",
            "monday": "https://monday.com",
            "linear": "https://linear.app",
            "jira": "https://www.atlassian.com/software/jira",
            "confluence": "https://www.atlassian.com/software/confluence",
            "slack": "https://slack.com",
            "discord": "https://discord.com/app",
            "microsoft teams": "https://teams.microsoft.com",
            "google drive": "https://drive.google.com",
            "google docs": "https://docs.google.com",
            "google sheets": "https://sheets.google.com",
            "google slides": "https://slides.google.com",
            "microsoft 365": "https://www.microsoft365.com",
            "office online": "https://www.office.com",
            "outlook": "https://outlook.live.com",
            "proton mail": "https://mail.proton.me",
            "dropbox": "https://www.dropbox.com",
            "onedrive": "https://onedrive.live.com",
            "mega": "https://mega.io",
            "wetransfer": "https://wetransfer.com",
            "calendly": "https://calendly.com",
            "clockify": "https://clockify.me",
            "toggl": "https://toggl.com",
            "zapier": "https://zapier.com",
            "ifttt": "https://ifttt.com",

            # SCIENCE, SPACE AND ENGINEERING
            "nasa": "https://www.nasa.gov",
            "nasa eyes": "https://eyes.nasa.gov",
            "esa": "https://www.esa.int",
            "james webb telescope": "https://science.nasa.gov/mission/webb/",
            "space.com": "https://www.space.com",
            "spaceflight now": "https://spaceflightnow.com",
            "science daily": "https://www.sciencedaily.com",
            "nature": "https://www.nature.com",
            "science journal": "https://www.science.org",
            "national science foundation": "https://www.nsf.gov",
            "noaa": "https://www.noaa.gov",
            "usgs": "https://www.usgs.gov",
            "exploratorium": "https://www.exploratorium.edu",
            "periodic table": "https://ptable.com",
            "pubchem": "https://pubchem.ncbi.nlm.nih.gov",
            "openstreetmap": "https://www.openstreetmap.org",
            "desmos geometry": "https://www.desmos.com/geometry",
            "onshape": "https://www.onshape.com",
            "tinkercad": "https://www.tinkercad.com",
            "autodesk": "https://www.autodesk.com",
            "freecad": "https://www.freecad.org",
            "printables": "https://www.printables.com",
            "thingiverse": "https://www.thingiverse.com",
            "makerworld": "https://makerworld.com",
            "hackaday": "https://hackaday.com",
            "instructables": "https://www.instructables.com",
            "arduino": "https://www.arduino.cc",
            "arduino docs": "https://docs.arduino.cc",
            "espressif": "https://www.espressif.com",
            "esp32 docs": "https://docs.espressif.com",
            "adafruit": "https://www.adafruit.com",
            "sparkfun": "https://www.sparkfun.com",
            "electronics tutorials": "https://www.electronics-tutorials.ws",
            "all about circuits": "https://www.allaboutcircuits.com",

            # SOCCER AND SPORTS
            "fifa": "https://www.fifa.com",
            "uefa": "https://www.uefa.com",
            "premier league": "https://www.premierleague.com",
            "la liga": "https://www.laliga.com",
            "bundesliga": "https://www.bundesliga.com",
            "serie a": "https://www.legaseriea.it",
            "ligue 1": "https://www.ligue1.com",
            "mls": "https://www.mlssoccer.com",
            "canada soccer": "https://canadasoccer.com",
            "manitoba soccer": "https://www.manitobasoccer.ca",
            "transfermarkt": "https://www.transfermarkt.com",
            "worldfootball.net": "https://www.worldfootball.net",
            "fbref": "https://fbref.com",
            "understat": "https://understat.com",
            "fotmob": "https://www.fotmob.com",
            "sofascore": "https://www.sofascore.com",
            "flashscore": "https://www.flashscore.com",
            "espn": "https://www.espn.com",
            "bbc sport": "https://www.bbc.com/sport",
            "the athletic": "https://www.nytimes.com/athletic",
            "onefootball": "https://onefootball.com",
            "goal": "https://www.goal.com",
            "world football": "https://www.worldfootball.net",
            "soccerway": "https://int.soccerway.com",
            "be soccer": "https://www.besoccer.com",
            "playmaker stats": "https://www.playmakerstats.com",
            "soccerment": "https://soccerment.com",
            "coaches voice": "https://www.coachesvoice.com",
            "tifo football": "https://www.youtube.com/@TifoIRL",
            "the coaches voice": "https://www.coachesvoice.com",
            "soccer training": "https://www.soccerdrive.com",
            "world athletics": "https://worldathletics.org",
            "nba": "https://www.nba.com",
            "nhl": "https://www.nhl.com",
            "olympics": "https://olympics.com",

            # ENTERTAINMENT, VIDEO AND MUSIC
            "youtube": "https://www.youtube.com",
            "youtube music": "https://music.youtube.com",
            "spotify": "https://open.spotify.com",
            "soundcloud": "https://soundcloud.com",
            "bandcamp": "https://bandcamp.com",
            "apple music": "https://music.apple.com",
            "twitch": "https://www.twitch.tv",
            "kick": "https://kick.com",
            "vimeo": "https://vimeo.com",
            "dailymotion": "https://www.dailymotion.com",
            "netflix": "https://www.netflix.com",
            "disney plus": "https://www.disneyplus.com",
            "prime video": "https://www.primevideo.com",
            "crunchyroll": "https://www.crunchyroll.com",
            "tubi": "https://tubitv.com",
            "plex": "https://www.plex.tv",
            "imdb": "https://www.imdb.com",
            "rottentomatoes": "https://www.rottentomatoes.com",
            "letterboxd": "https://letterboxd.com",
            "the movie database": "https://www.themoviedb.org",
            "tmdb": "https://www.themoviedb.org",
            "goodreads": "https://www.goodreads.com",
            "storygraph": "https://thestorygraph.com",
            "archive of our own": "https://archiveofourown.org",
            "ao3": "https://archiveofourown.org",
            "webtoon": "https://www.webtoons.com",
            "mangadex": "https://mangadex.org",
            "marvel": "https://www.marvel.com",
            "dc": "https://www.dc.com",
            "star wars": "https://www.starwars.com",
            "wookieepedia": "https://starwars.fandom.com",
            "fandom": "https://www.fandom.com",
            "genius lyrics": "https://genius.com",

            # GAMING AND GAME COMMUNITIES
            "steam": "https://store.steampowered.com",
            "epic games": "https://store.epicgames.com",
            "gog": "https://www.gog.com",
            "itch store": "https://itch.io",
            "roblox": "https://www.roblox.com",
            "minecraft": "https://www.minecraft.net",
            "minecraft wiki": "https://minecraft.wiki",
            "modrinth": "https://modrinth.com",
            "curseforge": "https://www.curseforge.com",
            "nexus mods": "https://www.nexusmods.com",
            "mod db": "https://www.moddb.com",
            "pc gaming wiki": "https://www.pcgamingwiki.com",
            "protondb": "https://www.protondb.com",
            "howlongtobeat": "https://howlongtobeat.com",
            "speedrun.com": "https://www.speedrun.com",
            "speedrun": "https://www.speedrun.com",
            "gamefaqs": "https://gamefaqs.gamespot.com",
            "ign": "https://www.ign.com",
            "gamespot": "https://www.gamespot.com",
            "polygon": "https://www.polygon.com",
            "eurogamer": "https://www.eurogamer.net",
            "resetera": "https://www.resetera.com",
            "steamdb": "https://steamdb.info",
            "steam charts": "https://steamcharts.com",
            "backloggd": "https://backloggd.com",

            # SOCIAL AND COMMUNITY
            "reddit": "https://www.reddit.com",
            "threads": "https://www.threads.net",
            "bluesky": "https://bsky.app",
            "mastodon": "https://joinmastodon.org",
            "x": "https://x.com",
            "twitter": "https://x.com",
            "instagram": "https://www.instagram.com",
            "tiktok": "https://www.tiktok.com",
            "facebook": "https://www.facebook.com",
            "linkedin": "https://www.linkedin.com",
            "pinterest": "https://www.pinterest.com",
            "tumblr": "https://www.tumblr.com",
            "quora": "https://www.quora.com",
            "medium": "https://medium.com",
            "meetup": "https://www.meetup.com",
            "eventbrite": "https://www.eventbrite.com",
            "lemmy": "https://join-lemmy.org",
            

            # NEWS AND CURRENT EVENTS
            "bbc news": "https://www.bbc.com/news",
            "cbc news": "https://www.cbc.ca/news",
            "ctv news": "https://www.ctvnews.ca",
            "global news": "https://globalnews.ca",
            "reuters": "https://www.reuters.com",
            "associated press": "https://apnews.com",
            "the guardian": "https://www.theguardian.com",
            "the new york times": "https://www.nytimes.com",
            "the washington post": "https://www.washingtonpost.com",
            "al jazeera": "https://www.aljazeera.com",
            "npr": "https://www.npr.org",
            "the conversation": "https://theconversation.com",
            "ground news": "https://ground.news",
            "google news": "https://news.google.com",
            "weather network": "https://www.theweathernetwork.com",
            "environment canada": "https://weather.gc.ca",

            # SHOPPING AND EVERYDAY SERVICES
            "amazon canada": "https://www.amazon.ca",
            "best buy canada": "https://www.bestbuy.ca",
            "canadian tire": "https://www.canadiantire.ca",
            "walmart canada": "https://www.walmart.ca",
            "ikea canada": "https://www.ikea.com/ca/en/",
            "newegg canada": "https://www.newegg.ca",
            "memory express": "https://www.memoryexpress.com",
            "canada computers": "https://www.canadacomputers.com",
            "ebay": "https://www.ebay.ca",
            "etsy": "https://www.etsy.com",
            "redbubble": "https://www.redbubble.com",
            "printful": "https://www.printful.com",
            "shopify": "https://www.shopify.com",
            "google maps": "https://maps.google.com",
            "google translate": "https://translate.google.com",
            "google earth": "https://earth.google.com",
            "openstreetmap directions": "https://www.openstreetmap.org/directions",
            "tripadvisor": "https://www.tripadvisor.ca",
            "booking.com": "https://www.booking.com",
            "airbnb": "https://www.airbnb.ca",
            "uber": "https://www.uber.com",
            "doordash": "https://www.doordash.com",
            "skip the dishes": "https://www.skipthedishes.com",

            # MONEY, BUSINESS AND ENTREPRENEURSHIP
            "investopedia": "https://www.investopedia.com",
            "bank of canada": "https://www.bankofcanada.ca",
            "canada revenue agency": "https://www.canada.ca/en/revenue-agency.html",
            "canada business": "https://www.canada.ca/en/services/business.html",
            "stripe": "https://stripe.com",
            "paypal": "https://www.paypal.com",
            "wise": "https://wise.com",
            "y combinator": "https://www.ycombinator.com",
            "startup school": "https://www.startupschool.org",
            "indie hackers": "https://www.indiehackers.com",
            "crunchbase": "https://www.crunchbase.com",
            "statista": "https://www.statista.com",
            "trading economics": "https://tradingeconomics.com",

            # FILE CONVERSION AND UTILITIES
            "ilovepdf": "https://www.ilovepdf.com",
            "smallpdf": "https://smallpdf.com",
            "pdf24": "https://tools.pdf24.org",
            "cloudconvert": "https://cloudconvert.com",
            "convertio": "https://convertio.co",
            "exiftool": "https://exiftool.org",
            "regex101": "https://regex101.com",
            "json formatter": "https://jsonformatter.org",
            "json crack": "https://jsoncrack.com",
            "base64 decode": "https://www.base64decode.org",
            "crontab guru": "https://crontab.guru",
            "can i use": "https://caniuse.com",
            "regexr": "https://regexr.com",
            "speed test": "https://www.speedtest.net",
            "fast speed test": "https://fast.com",
            "down detector": "https://downdetector.com",
            "isitdown": "https://www.isitdownrightnow.com",
            "urlscan": "https://urlscan.io",
            "virustotal": "https://www.virustotal.com",
            "dns checker": "https://dnschecker.org",
            "whois": "https://lookup.icann.org",
            "isitwp": "https://www.isitwp.com",
            "alternative to": "https://alternativeto.net",

        }
        url = sites.get(site)
        if not url:
            return {
                "success": False,
                "message": "That website is not in Arachne's quick-site list."
            }

        try:
            os.startfile(url)
            return {
                "success": True,
                "message": site.title() + " opened."
            }
        except Exception as error:
            logging.exception("Could not open website")
            return {
                "success": False,
                "message": "Could not open website: " + str(error)
            }


    def open_system_page(self, page):
        page = str(page or "").strip().lower()
        pages = {
            "settings": "ms-settings:",
            "display": "ms-settings:display",
            "sound": "ms-settings:sound",
            "notifications": "ms-settings:notifications",
            "focus": "ms-settings:quiethours",
            "power": "ms-settings:powersleep",
            "battery": "ms-settings:batterysaver",
            "storage": "ms-settings:storagesense",
            "bluetooth": "ms-settings:bluetooth",
            "devices": "ms-settings:devices",
            "mouse": "ms-settings:mousetouchpad",
            "touchpad": "ms-settings:devices-touchpad",
            "typing": "ms-settings:typing",
            "printers": "ms-settings:printers",
            "network": "ms-settings:network",
            "wifi": "ms-settings:network-wifi",
            "ethernet": "ms-settings:network-ethernet",
            "vpn": "ms-settings:network-vpn",
            "airplane mode": "ms-settings:network-airplanemode",
            "apps": "ms-settings:appsfeatures",
            "default apps": "ms-settings:defaultapps",
            "startup apps": "ms-settings:startupapps",
            "accounts": "ms-settings:yourinfo",
            "date time": "ms-settings:dateandtime",
            "language": "ms-settings:regionlanguage",
            "gaming": "ms-settings:gaming-gamebar",
            "accessibility": "ms-settings:easeofaccess",
            "windows update": "ms-settings:windowsupdate",
            "privacy": "ms-settings:privacy",
        }
        uri = pages.get(page)
        if not uri:
            return {"success": False, "message": "That Windows Settings page is not allowlisted."}
        try:
            os.startfile(uri)
            return {"success": True, "action": "open_system_page", "message": page.title() + " settings opened."}
        except Exception as error:
            logging.exception("Could not open Windows settings page")
            return {"success": False, "message": "Could not open that settings page: " + str(error)}

    def google_search(self, query):
        query = str(query or "").strip()
        if not query:
            return {"success": False, "message": "No search query was provided."}

        os.startfile("https://www.google.com/search?q=" + quote_plus(query))
        return {"success": True, "message": "Searching Google for " + query + "."}
    # ======================================
    # SYSTEM INFORMATION
    # ======================================

    def system_info(self):
        return {
            "success": True,
            "action": "system_info",
            "message": "System information received.",
            "computer": platform.node(),
            "operating_system": platform.system(),
            "os_version": platform.release(),
            "architecture": platform.machine(),
            "processor": platform.processor(),
        }

    def storage_info(self):
        drive = os.environ.get("SystemDrive", "C:") + "\\"
        total, used, free = shutil.disk_usage(drive)
        gb = 1024 ** 3
        return {
            "success": True,
            "action": "storage",
            "message": "Storage information received.",
            "drive": drive,
            "total_gb": round(total / gb, 1),
            "used_gb": round(used / gb, 1),
            "free_gb": round(free / gb, 1),
        }

    def resource_info(self):
        if psutil is None:
            return {
                "success": False,
                "message": "CPU/RAM monitoring needs psutil. Install it with: python -m pip install psutil"
            }

        memory = psutil.virtual_memory()
        gb = 1024 ** 3
        return {
            "success": True,
            "action": "resources",
            "message": "Performance information received.",
            "cpu_percent": psutil.cpu_percent(interval=0.25),
            "ram_percent": memory.percent,
            "ram_used_gb": round(memory.used / gb, 1),
            "ram_total_gb": round(memory.total / gb, 1),
        }

    def battery_info(self):
        if psutil is None:
            return {
                "success": False,
                "message": "Battery monitoring needs psutil. Install it with: python -m pip install psutil"
            }

        battery = psutil.sensors_battery()
        if battery is None:
            return {
                "success": True,
                "action": "battery",
                "available": False,
                "message": "No battery was reported by Windows."
            }

        return {
            "success": True,
            "action": "battery",
            "available": True,
            "percent": round(battery.percent, 0),
            "plugged_in": bool(battery.power_plugged),
            "message": "Battery information received.",
        }

    def network_info(self):
        try:
            result = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            state = "unknown"
            ssid = None
            for raw_line in result.stdout.splitlines():
                line = raw_line.strip()
                lower = line.lower()
                if lower.startswith("state") and ":" in line:
                    state = line.split(":", 1)[1].strip()
                elif lower.startswith("ssid") and not lower.startswith("bssid") and ":" in line:
                    ssid = line.split(":", 1)[1].strip()

            return {
                "success": True,
                "action": "network",
                "message": "Network information received.",
                "state": state,
                "ssid": ssid,
                "hostname": socket.gethostname(),
            }
        except Exception:
            logging.exception("Network status failed")
            return {"success": False, "message": "Network status could not be read."}

    def uptime_info(self):
        if psutil is None:
            return {
                "success": False,
                "message": "Uptime needs psutil. Install it with: python -m pip install psutil"
            }

        seconds = max(0, int(time.time() - psutil.boot_time()))
        days, seconds = divmod(seconds, 86400)
        hours, seconds = divmod(seconds, 3600)
        minutes, _ = divmod(seconds, 60)

        return {
            "success": True,
            "action": "uptime",
            "message": "Uptime received.",
            "days": days,
            "hours": hours,
            "minutes": minutes,
        }

    def running_apps(self):
        if psutil is None:
            return {
                "success": False,
                "message": "Running-app detection needs psutil. Install it with: python -m pip install psutil"
            }

        friendly = {
            "spotify.exe": "Spotify",
            "discord.exe": "Discord",
            "chrome.exe": "Chrome",
            "msedge.exe": "Edge",
            "code.exe": "VS Code",
            "notepad.exe": "Notepad",
            "calculatorapp.exe": "Calculator",
            "mspaint.exe": "Paint",
            "wt.exe": "Windows Terminal",
        }

        found = set()
        for process in psutil.process_iter(["name"]):
            try:
                name = str(process.info.get("name") or "").lower()
                if name in friendly:
                    found.add(friendly[name])
            except Exception:
                continue

        apps = sorted(found)
        return {
            "success": True,
            "action": "running_apps",
            "message": "Running apps received.",
            "apps": apps,
        }

    def active_window_info(self):
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            length = user32.GetWindowTextLengthW(hwnd)
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value.strip() or "Unknown window"

            return {
                "success": True,
                "action": "active_window",
                "message": "Active window received.",
                "title": title,
            }
        except Exception:
            logging.exception("Active window lookup failed")
            return {"success": False, "message": "Arachne could not read the active window title."}

    def date_time_info(self):
        now = time.localtime()
        return {
            "success": True,
            "action": "date_time",
            "date": time.strftime("%Y-%m-%d", now),
            "time": time.strftime("%H:%M:%S", now),
            "display": time.strftime("%A, %B %d, %Y at %I:%M %p", now),
        }

    def screen_size_info(self):
        if pyautogui is None:
            return {"success": False, "message": "Screen size needs pyautogui."}
        width, height = pyautogui.size()
        return {
            "success": True,
            "action": "screen_size",
            "width": int(width),
            "height": int(height),
            "message": f"Screen size is {width} by {height}."
        }

    def mouse_position_info(self):
        if pyautogui is None:
            return {"success": False, "message": "Mouse position needs pyautogui."}
        position = pyautogui.position()
        return {
            "success": True,
            "action": "mouse_position",
            "x": int(position.x),
            "y": int(position.y),
            "message": f"Mouse is at {position.x}, {position.y}."
        }

    def capabilities(self):
        return {
            "success": True,
            "action": "capabilities",
            "message": "Arachne local capability list received.",
            "categories": {
                "apps": ["open_app", "close_app", "refresh_apps", "list_apps", "search_apps", "open_folder", "open_website", "open_site", "open_system_page", "google_search"],
                "system_info": ["system_info", "storage", "resources", "battery", "network", "uptime", "running_apps", "active_window", "date_time", "screen_size", "mouse_position", "system_paths", "ip_info", "public_ip", "network_interfaces", "wifi_networks", "drive_info", "list_drives"],
                "screen": ["screenshot", "screen_vision", "upload_image", "get_brightness", "set_brightness", "brightness_up", "brightness_down"],
                "audio_media": ["set_volume", "get_volume", "volume_up", "volume_down", "mute", "unmute", "play_pause", "media_stop", "next_track", "previous_track"],
                "productivity": ["weather_now", "save_note", "list_notes", "read_last_note", "focus_window", "recent_files", "open_recent_file", "recent_downloads", "open_recent_download", "clear_temp_files", "empty_recycle_bin", "toggle_caps_lock", "toggle_num_lock", "move_mouse_center", "click_mouse_center", "list_startup_apps", "add_startup_app", "remove_startup_app", "set_wallpaper", "set_theme_dark", "set_theme_light", "get_monitor_info", "get_idle_time", "list_services", "start_service", "stop_service", "restart_service", "open_recycle_bin", "open_this_pc", "open_device_manager", "save_work_profile", "list_work_profiles", "launch_work_profile", "save_task", "list_tasks", "complete_task", "daily_brief", "focus_mode", "exit_focus_mode", "update_task", "delete_task", "postpone_task", "query_tasks", "task_summary", "add_reminder", "list_reminders", "snooze_reminder", "dismiss_reminder", "pending_reminder_notifications", "create_project", "list_projects", "activate_project", "add_project_path", "remove_project_path", "save_project_note", "save_project_task", "project_brief", "create_backup", "list_backups", "verify_backup", "preview_backup_restore", "restore_backup", "search_action_history"],
                "automation": ["start_macro_recording", "stop_macro_recording", "play_macro", "list_macros", "rename_macro", "delete_macro", "preview_batch", "execute_approved_batch"],
                "windows": ["minimize_window", "maximize_window", "restore_window", "close_window", "show_desktop", "switch_window", "snap_left", "snap_right", "task_view", "start_menu", "search_windows", "quick_settings", "notification_center", "open_task_manager", "open_control_panel", "open_run_dialog", "open_file_explorer", "open_command_prompt", "open_powershell", "open_terminal"],
                "browser": ["browser_back", "browser_forward", "browser_refresh", "browser_hard_refresh", "browser_home", "new_tab", "close_tab", "reopen_tab", "next_tab", "previous_tab", "focus_address_bar", "browser_find", "browser_history", "browser_downloads", "browser_fullscreen", "zoom_in", "zoom_out", "zoom_reset"],
                "editing": ["copy", "paste", "cut", "undo", "redo", "save", "save_as", "select_all", "find", "print", "escape", "enter", "tab", "shift_tab", "delete_key", "backspace", "page_up", "page_down", "home_key", "end_key"],
                "virtual_desktops": ["new_virtual_desktop", "close_virtual_desktop", "next_virtual_desktop", "previous_virtual_desktop"],
                "clipboard": ["get_clipboard", "set_clipboard", "clear_clipboard", "clipboard_history"],
                "filesystem": ["open_path", "list_directory", "create_folder", "delete_file", "delete_folder", "rename_path", "copy_path", "read_text_file", "write_text_file", "search_files"],
                "processes": ["list_processes", "kill_process"],
                "power": ["lock_pc", "shutdown_pc", "restart_pc", "sleep_pc", "hibernate_pc", "logoff_pc"],
                "reminders": ["add_reminder", "list_reminders", "snooze_reminder", "dismiss_reminder", "pending_reminder_notifications", "acknowledge_reminder_notification"],
                "task_management": ["update_task", "delete_task", "postpone_task", "query_tasks", "task_summary"],
                "projects": ["create_project", "list_projects", "activate_project", "add_project_path", "remove_project_path", "save_project_note", "save_project_task", "project_brief"],
                "backups": ["create_backup", "list_backups", "verify_backup", "preview_backup_restore", "restore_backup"],
                "automation_safety": ["preview_batch", "execute_approved_batch", "search_action_history"],
                "macro_library": ["start_macro_recording", "stop_macro_recording", "play_macro", "list_macros", "rename_macro", "delete_macro"],
            }
        }

    # ======================================
    # SCREENSHOT
    # ======================================

    def take_screenshot(self):
        if ImageGrab is None:
            return {
                "success": False,
                "message": "Screenshots need Pillow. Install it with: python -m pip install pillow"
            }

        folder = Path.home() / "Pictures" / "Arachne Screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        filename = time.strftime("arachne_%Y-%m-%d_%H-%M-%S.png")
        path = folder / filename

        image = ImageGrab.grab(all_screens=True)
        image.save(path)

        return {
            "success": True,
            "action": "screenshot",
            "message": "Screenshot saved to Pictures\\Arachne Screenshots.",
            "path": str(path),
        }

    def capture_screen_for_vision(self):
        capture = self._desktop_controller.capture_authorized_screenshot()
        if capture.get("success"):
            capture["action"] = "screen_vision"
            capture["message"] = "Screen captured for vision. No image was saved."
        elif ImageGrab is None:
            capture["message"] = "Screen vision needs Pillow. Install it with: python -m pip install pillow"
        return capture

    def upload_image(self, filename, mime_type="image/png", image_base64=""):
        try:
            name = str(filename or "upload.png").strip() or "upload.png"
            mime_type = str(mime_type or "image/png")
            image_base64 = str(image_base64 or "")

            if not image_base64:
                return {
                    "success": False,
                    "message": "No image data was provided."
                }

            try:
                data = base64.b64decode(image_base64, validate=True)
            except Exception:
                return {
                    "success": False,
                    "message": "The uploaded image data was invalid."
                }

            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name) or "upload.png"
            upload_dir = Path(BASE_DIR) / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)

            timestamp = time.strftime("%Y%m%d_%H%M%S")
            path = upload_dir / f"{timestamp}_{safe_name}"
            with open(path, "wb") as handle:
                handle.write(data)

            # Keep local image upload working as before. If optional Supabase
            # environment settings exist, mirror the image into Storage too.
            remote_storage = {"status": "not_configured"}
            supabase_url = os.environ.get("ARACHNE_SUPABASE_URL", "").strip().rstrip("/")
            supabase_key = os.environ.get("ARACHNE_SUPABASE_ANON_KEY", "").strip()
            supabase_bucket = os.environ.get("ARACHNE_SUPABASE_STORAGE_BUCKET", "arachne-images").strip()
            if supabase_url and supabase_key and supabase_bucket:
                try:
                    object_path = f"images/{timestamp}_{safe_name}"
                    storage_url = (
                        f"{supabase_url}/storage/v1/object/"
                        f"{quote(supabase_bucket, safe='')}/{quote(object_path, safe='/')}"
                    )
                    storage_request = urllib.request.Request(
                        storage_url,
                        data=data,
                        headers={
                            "Authorization": f"Bearer {supabase_key}",
                            "apikey": supabase_key,
                            "Content-Type": mime_type or "application/octet-stream",
                            "x-upsert": "true",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(storage_request, timeout=25) as storage_response:
                        storage_response.read(100_000)
                    remote_storage = {"status": "uploaded", "bucket": supabase_bucket, "path": object_path}
                except Exception as storage_error:
                    logging.warning("Optional Supabase image upload failed: %s", str(storage_error)[:400])
                    remote_storage = {"status": "error", "message": str(storage_error)[:300]}

            return {
                "success": True,
                "action": "upload_image",
                "message": "Image uploaded successfully.",
                "filename": safe_name,
                "mime_type": mime_type,
                "path": str(path),
                "remote_storage": remote_storage,
            }
        except Exception as error:
            logging.exception("Image upload failed")
            return {
                "success": False,
                "message": "Image upload failed: " + str(error)
            }

    # ======================================
    # LOCAL VOICE TRANSCRIPTION (faster-whisper)
    # ======================================

    _whisper_model = None
    _whisper_device = None
    _whisper_lock = threading.Lock()

    def _load_whisper(self, device):
        _configure_faster_whisper_av_compat()
        from faster_whisper import WhisperModel  # pip install faster-whisper

        model_name = os.environ.get("ARACHNE_WHISPER_MODEL", "small.en")
        compute_type = "float16" if device == "cuda" else "int8"
        logging.info("Loading Whisper model %s on %s (%s)", model_name, device, compute_type)
        ArachnePC._whisper_model = WhisperModel(model_name, device=device, compute_type=compute_type)
        ArachnePC._whisper_device = device
        return ArachnePC._whisper_model

    def _get_local_whisper(self):
        with ArachnePC._whisper_lock:
            if ArachnePC._whisper_model is not None:
                return ArachnePC._whisper_model
            import ctranslate2

            if ctranslate2.get_cuda_device_count() == 0:
                return self._load_whisper("cpu")
            try:
                return self._load_whisper("cuda")
            except ImportError:
                raise
            except Exception:
                logging.warning("Whisper could not start on the GPU, using the CPU instead.", exc_info=True)
                return self._load_whisper("cpu")

    def preload_local_transcriber(self):
        """Load the Whisper model in the background so the first voice command is fast."""
        def worker():
            try:
                self._get_local_whisper()
            except Exception:
                logging.warning("Whisper preload failed", exc_info=True)

        threading.Thread(target=worker, daemon=True).start()
        return {"success": True, "message": "Loading the local transcriber in the background."}

    def transcribe_audio_local(self, filename, mime_type, audio_base64, language="en-US"):
        """Transcribe a recorded voice clip on this PC with faster-whisper."""
        import tempfile

        try:
            encoded_audio = str(audio_base64 or "").strip()
            if not encoded_audio:
                return {"success": False, "message": "The audio recording was empty."}
            if len(encoded_audio) > 28_000_000:
                return {"success": False, "message": "That recording is too large. Keep voice commands under 60 seconds."}
            try:
                audio_data = base64.b64decode(encoded_audio, validate=True)
            except Exception:
                return {"success": False, "message": "The audio data could not be decoded."}
            if not audio_data:
                return {"success": False, "message": "The audio recording was empty."}

            mime = str(mime_type or "").lower()
            suffix = ".ogg" if "ogg" in mime else ".m4a" if "mp4" in mime else ".webm"

            try:
                model = self._get_local_whisper()
            except ImportError:
                return {
                    "success": False,
                    "message": "Local voice transcription needs faster-whisper. Run: python -m pip install faster-whisper"
                }

            lang = str(language or "en").split("-")[0].lower() or "en"
            if "small.en" in os.environ.get("ARACHNE_WHISPER_MODEL", "small.en"):
                lang = "en"

            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
                temp_file.write(audio_data)
                temp_path = temp_file.name

            def run(active_model):
                segments, _info = active_model.transcribe(
                    temp_path,
                    language=lang,
                    vad_filter=True,
                    condition_on_previous_text=False,
                )
                return " ".join(segment.text.strip() for segment in segments).strip()

            try:
                try:
                    transcript = run(model)
                except Exception:
                    if ArachnePC._whisper_device != "cuda":
                        raise
                    # GPU libraries missing or failing: switch to the CPU once and retry.
                    logging.warning("Whisper failed on the GPU, retrying on the CPU.", exc_info=True)
                    with ArachnePC._whisper_lock:
                        model = self._load_whisper("cpu")
                    transcript = run(model)
            finally:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

            if not transcript:
                return {"success": False, "message": "I could not hear any speech in that recording. Try again a little closer to the mic."}

            return {"success": True, "transcript": transcript[:12000], "message": "Audio transcribed on this PC."}
        except Exception as error:
            logging.exception("Local audio transcription failed")
            return {
                "success": False,
                "message": "Local transcription failed.",
                "detail": str(error)[:500],
            }

    @staticmethod
    def _extract_vision_text(payload, depth=0):
        if depth > 6 or payload is None:
            return ""
        if isinstance(payload, str):
            text = payload.strip()
            if text.startswith(("{", "[")):
                try:
                    return ArachnePC._extract_vision_text(json.loads(text), depth + 1)
                except json.JSONDecodeError:
                    pass
            return text
        if isinstance(payload, list):
            for item in payload:
                text = ArachnePC._extract_vision_text(item, depth + 1)
                if text:
                    return text
            return ""
        if not isinstance(payload, dict):
            return ""

        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            text = ArachnePC._extract_vision_text(choices[0], depth + 1)
            if text:
                return text

        for key in ("content", "output", "answer", "description", "text", "response", "message", "result", "data"):
            if key in payload:
                text = ArachnePC._extract_vision_text(payload[key], depth + 1)
                if text:
                    return text
        return ""

    def analyze_camera_frame(self, prompt, mime_type, image_base64):
        """Analyze a user-selected frame through Arachne's existing vision webhook."""
        try:
            mime = str(mime_type or "").lower().strip()
            if mime not in {"image/jpeg", "image/png", "image/webp"}:
                return {"success": False, "message": "Camera frames must be JPEG, PNG, or WebP images."}

            encoded_image = str(image_base64 or "").strip()
            if not encoded_image or len(encoded_image) > 16_000_000:
                return {"success": False, "message": "The camera frame is empty or too large."}
            try:
                image_data = base64.b64decode(encoded_image, validate=True)
            except Exception:
                return {"success": False, "message": "The camera frame data could not be decoded."}
            if not image_data or len(image_data) > 12_000_000:
                return {"success": False, "message": "The camera frame is empty or too large."}

            question = str(prompt or "").strip()[:1200]
            if not question:
                question = "Describe what is visible in this image."
            request_payload = {
                "mode": "screen_vision",
                "message": question,
                "originalMessage": question,
                "clientTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "screenMimeType": mime,
                "screenImage": encoded_image,
            }
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*"}
            request = urllib.request.Request(
                N8N_WEBHOOK_URL,
                data=json.dumps(request_payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=90) as response:
                    response_body = response.read(1_000_001)
                    status_code = response.status
            except urllib.error.HTTPError as error:
                logging.warning("Camera vision endpoint returned HTTP %s", error.code)
                return {
                    "success": False,
                    "message": f"The Arachne vision workflow returned HTTP {error.code}."
                }
            except urllib.error.URLError as error:
                logging.warning("Could not reach camera vision endpoint: %s", error.reason)
                return {
                    "success": False,
                    "message": "Could not reach Arachne's vision workflow. Check your internet connection and try again."
                }

            if len(response_body) > 1_000_000:
                return {"success": False, "message": "The vision workflow response was too large."}
            try:
                response_text = response_body.decode("utf-8").strip()
                try:
                    response_data = json.loads(response_text)
                except json.JSONDecodeError:
                    response_data = response_text
            except UnicodeDecodeError:
                return {
                    "success": False,
                    "message": f"The vision workflow returned an invalid response (HTTP {status_code})."
                }

            description = self._extract_vision_text(response_data)
            if not description:
                return {
                    "success": False,
                    "message": "The vision workflow returned no description. Check its vision branch and response mapping."
                }
            return {"success": True, "description": description[:12000]}
        except Exception as error:
            logging.exception("Camera frame analysis failed")
            return {"success": False, "message": "Camera frame analysis failed: " + str(error)[:400]}

    # ======================================
    # SAFE SCREEN CONTROL
    # ======================================

    def execute_ui_action(self, payload, approved=False):
        result = self._desktop_controller.execute(payload, approved=bool(approved))
        action = str((payload or {}).get("action") or "")
        logging.info("Desktop action | %s | success=%s", action, bool(result.get("success")))
        return result

    # ======================================
    # VOLUME
    # ======================================

    def get_audio_endpoint(self):
        if AudioUtilities is None:
            return None
        try:
            device = AudioUtilities.GetSpeakers()
            return device.EndpointVolume
        except Exception:
            logging.exception("Could not get audio endpoint")
            return None

    def get_volume(self):
        endpoint = self.get_audio_endpoint()
        if endpoint is None:
            return {
                "success": False,
                "message": "Volume reading needs pycaw. Install it with: python -m pip install pycaw comtypes"
            }
        try:
            level = int(round(endpoint.GetMasterVolumeLevelScalar() * 100))
            muted = bool(endpoint.GetMute())
            return {
                "success": True,
                "action": "get_volume",
                "volume": level,
                "muted": muted,
                "message": f"Volume is {level}%." + (" Muted." if muted else "")
            }
        except Exception:
            logging.exception("Could not read volume")
            return {"success": False, "message": "Arachne could not read the current volume."}

    def set_volume(self, level):
        try:
            level = int(level)
        except Exception:
            return {"success": False, "message": "Volume must be a number from 0 to 100."}

        level = max(0, min(100, level))
        endpoint = self.get_audio_endpoint()
        if endpoint is None:
            return {
                "success": False,
                "message": "Volume control needs pycaw. Install it with: python -m pip install pycaw comtypes"
            }

        endpoint.SetMasterVolumeLevelScalar(level / 100.0, None)
        return {
            "success": True,
            "action": "set_volume",
            "message": f"Volume set to {level}%."
        }

    def set_mute(self, muted):
        endpoint = self.get_audio_endpoint()
        if endpoint is None:
            return {
                "success": False,
                "message": "Mute control needs pycaw. Install it with: python -m pip install pycaw comtypes"
            }

        endpoint.SetMute(1 if muted else 0, None)
        return {
            "success": True,
            "action": "mute" if muted else "unmute",
            "message": "Muted." if muted else "Unmuted."
        }

    # ======================================
    # MEDIA / WINDOWS / CLIPBOARD
    # ======================================

    def _tap_key(self, virtual_key, modifiers=None):
        modifiers = modifiers or []
        key_up = 0x0002
        user32 = ctypes.windll.user32

        for modifier in modifiers:
            user32.keybd_event(modifier, 0, 0, 0)

        user32.keybd_event(virtual_key, 0, 0, 0)
        user32.keybd_event(virtual_key, 0, key_up, 0)

        for modifier in reversed(modifiers):
            user32.keybd_event(modifier, 0, key_up, 0)

    def media_key(self, action):
        keys = {
            "previous_track": 0xB1,
            "next_track": 0xB0,
            "play_pause": 0xB3,
            "media_stop": 0xB2,
            "volume_down": 0xAE,
            "volume_up": 0xAF,
        }

        key = keys.get(action)
        if key is None:
            return {"success": False, "message": "Unknown media command."}

        presses = 2 if action in {"volume_up", "volume_down"} else 1
        for _ in range(presses):
            self._tap_key(key)

        messages = {
            "previous_track": "Previous track.",
            "next_track": "Next track.",
            "play_pause": "Play/pause toggled.",
            "media_stop": "Media stopped.",
            "volume_down": "Volume lowered.",
            "volume_up": "Volume raised.",
        }
        return {"success": True, "action": action, "message": messages[action]}

    def keyboard_shortcut(self, action):
        if pyautogui is None:
            return {
                "success": False,
                "message": "Keyboard shortcuts need pyautogui. Install it with: python -m pip install pyautogui"
            }

        hotkeys = {
            "snap_left": ("win", "left"),
            "snap_right": ("win", "right"),
            "task_view": ("win", "tab"),
            "search_windows": ("win", "s"),
            "quick_settings": ("win", "a"),
            "notification_center": ("win", "n"),

            "browser_back": ("alt", "left"),
            "browser_forward": ("alt", "right"),
            "browser_refresh": ("ctrl", "r"),
            "browser_hard_refresh": ("ctrl", "shift", "r"),
            "browser_home": ("alt", "home"),
            "new_tab": ("ctrl", "t"),
            "close_tab": ("ctrl", "w"),
            "reopen_tab": ("ctrl", "shift", "t"),
            "next_tab": ("ctrl", "tab"),
            "previous_tab": ("ctrl", "shift", "tab"),
            "focus_address_bar": ("ctrl", "l"),
            "browser_find": ("ctrl", "f"),
            "browser_history": ("ctrl", "h"),
            "browser_downloads": ("ctrl", "j"),
            "zoom_in": ("ctrl", "+"),
            "zoom_out": ("ctrl", "-"),
            "zoom_reset": ("ctrl", "0"),

            "copy": ("ctrl", "c"),
            "paste": ("ctrl", "v"),
            "cut": ("ctrl", "x"),
            "undo": ("ctrl", "z"),
            "redo": ("ctrl", "y"),
            "save": ("ctrl", "s"),
            "save_as": ("ctrl", "shift", "s"),
            "select_all": ("ctrl", "a"),
            "find": ("ctrl", "f"),
            "print": ("ctrl", "p"),

            "new_virtual_desktop": ("ctrl", "win", "d"),
            "close_virtual_desktop": ("ctrl", "win", "f4"),
            "next_virtual_desktop": ("ctrl", "win", "right"),
            "previous_virtual_desktop": ("ctrl", "win", "left"),
        }

        single_keys = {
            "start_menu": "win",
            "browser_fullscreen": "f11",
            "escape": "esc",
            "enter": "enter",
            "tab": "tab",
            "delete_key": "delete",
            "backspace": "backspace",
            "page_up": "pageup",
            "page_down": "pagedown",
            "home_key": "home",
            "end_key": "end",
        }

        try:
            if action == "shift_tab":
                pyautogui.hotkey("shift", "tab")
            elif action in hotkeys:
                pyautogui.hotkey(*hotkeys[action])
            elif action in single_keys:
                pyautogui.press(single_keys[action])
            else:
                return {"success": False, "message": "Unknown fixed keyboard shortcut."}

            return {
                "success": True,
                "action": action,
                "message": action.replace("_", " ").title() + " completed."
            }
        except pyautogui.FailSafeException:
            return {"success": False, "message": "Keyboard control stopped by the mouse failsafe."}
        except Exception as error:
            logging.exception("Keyboard shortcut failed")
            return {"success": False, "message": "Shortcut failed: " + str(error)}

    def window_action(self, action):
        user32 = ctypes.windll.user32

        if action == "show_desktop":
            self._tap_key(ord("D"), [0x5B])
            return {"success": True, "action": action, "message": "Desktop toggled."}

        if action == "switch":
            self._tap_key(0x09, [0x12])
            return {"success": True, "action": action, "message": "Switched window."}

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"success": False, "message": "No active window was found."}

        if action == "minimize":
            user32.ShowWindow(hwnd, 6)
            message = "Window minimized."
        elif action == "maximize":
            user32.ShowWindow(hwnd, 3)
            message = "Window maximized."
        elif action == "restore":
            user32.ShowWindow(hwnd, 9)
            message = "Window restored."
        elif action == "close":
            user32.PostMessageW(hwnd, 0x0010, 0, 0)
            message = "Window close requested."
        else:
            return {"success": False, "message": "Unknown window command."}

        return {"success": True, "action": action, "message": message}

    def get_clipboard(self):
        try:
            import tkinter as tk
            root = tk.Tk()
            root.withdraw()
            try:
                text = root.clipboard_get()
            finally:
                root.destroy()

            return {
                "success": True,
                "action": "get_clipboard",
                "message": "Clipboard read.",
                "text": str(text),
            }
        except Exception:
            return {
                "success": False,
                "message": "The clipboard does not currently contain readable text."
            }

    def set_clipboard(self, text):
        text = str(text or "")
        if not text:
            return {"success": False, "message": "No clipboard text was provided."}

        try:
            import tkinter as tk
            root = tk.Tk()
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            root.destroy()
            return {"success": True, "action": "set_clipboard", "message": "Copied to clipboard."}
        except Exception:
            logging.exception("Clipboard write failed")
            return {"success": False, "message": "Arachne could not write to the clipboard."}

    def clear_clipboard(self):
        try:
            import tkinter as tk
            root = tk.Tk()
            root.withdraw()
            root.clipboard_clear()
            root.update()
            root.destroy()
            return {"success": True, "action": "clear_clipboard", "message": "Clipboard cleared."}
        except Exception:
            logging.exception("Clipboard clear failed")
            return {"success": False, "message": "Arachne could not clear the clipboard."}

    # ======================================
    # LOCK PC
    # ======================================

    def _resolve_safe_path(self, path_value, default=None):
        if path_value is None or str(path_value).strip() == "":
            path_value = default

        raw = str(path_value).strip()
        if not raw:
            return None

        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            base = Path.home()
            expanded = str((base / expanded).resolve())

        try:
            path = Path(expanded).resolve()
        except Exception:
            return None

        home = Path.home().resolve()
        allowed_roots = [home, Path(BASE_DIR).resolve()]
        if any(path == root or str(path).startswith(str(root) + os.sep) for root in allowed_roots):
            return path

        return None

    def lock_pc(self):
        try:
            ctypes.windll.user32.LockWorkStation()
            return {
                "success": True,
                "action": "lock_pc",
                "message": "Computer locked."
            }
        except Exception:
            logging.exception("Could not lock computer")
            return {
                "success": False,
                "message": "The computer could not be locked."
            }

    def shutdown_pc(self, delay_seconds=0):
        try:
            delay = max(0, int(delay_seconds or 0))
            if delay > 0:
                subprocess.run(["shutdown", "/s", "/t", str(delay)], check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                subprocess.run(["shutdown", "/s", "/f"], check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {"success": True, "action": "shutdown_pc", "message": "Shutdown command sent."}
        except Exception as error:
            logging.exception("Shutdown command failed")
            return {"success": False, "message": "Shutdown failed: " + str(error)}

    def restart_pc(self, delay_seconds=0):
        try:
            delay = max(0, int(delay_seconds or 0))
            if delay > 0:
                subprocess.run(["shutdown", "/r", "/t", str(delay)], check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                subprocess.run(["shutdown", "/r", "/f"], check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {"success": True, "action": "restart_pc", "message": "Restart command sent."}
        except Exception as error:
            logging.exception("Restart command failed")
            return {"success": False, "message": "Restart failed: " + str(error)}

    def sleep_pc(self):
        try:
            ctypes.windll.powrprof.SetSuspendState(0, 0, 0)
            return {"success": True, "action": "sleep_pc", "message": "Sleep command sent."}
        except Exception:
            logging.exception("Sleep command failed")
            return {"success": False, "message": "Arachne could not put the PC to sleep."}

    def hibernate_pc(self):
        try:
            ctypes.windll.powrprof.SetSuspendState(1, 0, 0)
            return {"success": True, "action": "hibernate_pc", "message": "Hibernate command sent."}
        except Exception:
            logging.exception("Hibernate command failed")
            return {"success": False, "message": "Arachne could not hibernate the PC."}

    def logoff_pc(self):
        try:
            ctypes.windll.user32.ExitWindowsEx(0, 0)
            return {"success": True, "action": "logoff_pc", "message": "Logoff command sent."}
        except Exception:
            logging.exception("Logoff command failed")
            return {"success": False, "message": "Arachne could not log off the user."}

    def open_task_manager(self):
        try:
            subprocess.Popen(["taskmgr.exe"])
            return {"success": True, "action": "open_task_manager", "message": "Task Manager opened."}
        except Exception as error:
            return {"success": False, "message": "Could not open Task Manager: " + str(error)}

    def open_control_panel(self):
        try:
            os.startfile("control.exe")
            return {"success": True, "action": "open_control_panel", "message": "Control Panel opened."}
        except Exception as error:
            return {"success": False, "message": "Control Panel could not be opened: " + str(error)}

    def open_run_dialog(self):
        try:
            if pyautogui is not None:
                pyautogui.hotkey("win", "r")
            else:
                self._tap_key(0x52, [0x5B])
            return {"success": True, "action": "open_run_dialog", "message": "Run dialog opened."}
        except Exception:
            return {"success": False, "message": "Arachne could not open the Run dialog."}

    def open_file_explorer(self, path=None):
        try:
            target = self._resolve_safe_path(path, str(Path.home()))
            if target is not None and target.exists():
                os.startfile(str(target))
            else:
                os.startfile("explorer.exe")
            return {"success": True, "action": "open_file_explorer", "message": "File Explorer opened."}
        except Exception as error:
            return {"success": False, "message": "File Explorer could not be opened: " + str(error)}

    def open_command_prompt(self):
        try:
            subprocess.Popen(["cmd.exe"])
            return {"success": True, "action": "open_command_prompt", "message": "Command Prompt opened."}
        except Exception as error:
            return {"success": False, "message": "Command Prompt could not be opened: " + str(error)}

    def open_powershell(self):
        try:
            subprocess.Popen(["powershell.exe"])
            return {"success": True, "action": "open_powershell", "message": "PowerShell opened."}
        except Exception as error:
            return {"success": False, "message": "PowerShell could not be opened: " + str(error)}

    def open_terminal(self):
        try:
            subprocess.Popen(["wt.exe"])
            return {"success": True, "action": "open_terminal", "message": "Windows Terminal opened."}
        except Exception as error:
            return {"success": False, "message": "Windows Terminal could not be opened: " + str(error)}

    def open_path(self, path):
        resolved = self._resolve_safe_path(path, str(Path.home()))
        if resolved is None:
            return {"success": False, "message": "That path is not allowed."}

        try:
            if resolved.exists():
                os.startfile(str(resolved))
                return {"success": True, "action": "open_path", "message": f"Opened {resolved}."}
            return {"success": False, "message": "That path does not exist."}
        except Exception as error:
            return {"success": False, "message": "Could not open path: " + str(error)}

    def list_directory(self, path=None):
        resolved = self._resolve_safe_path(path, str(Path.home()))
        if resolved is None:
            return {"success": False, "message": "That folder is not accessible."}

        if not resolved.exists() or not resolved.is_dir():
            return {"success": False, "message": "That folder does not exist."}

        entries = []
        for child in sorted(resolved.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            entries.append({
                "name": child.name,
                "is_dir": child.is_dir(),
                "path": str(child),
            })

        return {"success": True, "action": "list_directory", "path": str(resolved), "items": entries}

    def create_folder(self, path):
        resolved = self._resolve_safe_path(path)
        if resolved is None:
            return {"success": False, "message": "That folder path is not allowed."}

        try:
            resolved.mkdir(parents=True, exist_ok=True)
            return {"success": True, "action": "create_folder", "path": str(resolved), "message": "Folder created."}
        except Exception as error:
            return {"success": False, "message": "Folder creation failed: " + str(error)}

    def create_folder_tree(self, path, subfolders):
        if not path:
            return {"success": False, "message": "A base folder path is required."}

        base = self._resolve_safe_path(path)
        if base is None:
            return {"success": False, "message": "That base folder path is not allowed."}

        folder_list = []
        if isinstance(subfolders, str):
            folder_list = [part.strip() for part in subfolders.split("/") if part.strip()]
        elif isinstance(subfolders, (list, tuple)):
            folder_list = [str(part).strip() for part in subfolders if str(part).strip()]
        else:
            return {"success": False, "message": "A folder list or path string is required."}

        if not folder_list:
            return {"success": False, "message": "No subfolders were provided."}

        created = []
        try:
            current = base
            for folder_name in folder_list:
                current = current / folder_name
                current.mkdir(parents=True, exist_ok=True)
                created.append(str(current))
            return {"success": True, "action": "create_folder_tree", "path": str(base), "created": created, "message": f"Created {len(created)} folders in {base}."}
        except Exception as error:
            return {"success": False, "message": "Folder tree creation failed: " + str(error)}

    def organize_folder(self, source_path, target_root=None):
        source = self._resolve_safe_path(source_path, str(Path.home()))
        if source is None or not source.exists() or not source.is_dir():
            return {"success": False, "message": "Source folder is invalid or not allowed."}

        destination = self._resolve_safe_path(target_root or str(source), str(source))
        if destination is None:
            return {"success": False, "message": "Target folder is invalid or not allowed."}

        category_map = {
            "images": [".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"],
            "documents": [".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".csv", ".xlsx", ".xls", ".ppt", ".pptx"],
            "audio": [".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"],
            "video": [".mp4", ".avi", ".mov", ".mkv", ".wmv", ".flv", ".webm"],
            "code": [".py", ".js", ".ts", ".html", ".css", ".json", ".xml", ".sql", ".yaml", ".yml", ".md"],
            "archives": [".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"],
            "installers": [".exe", ".msi", ".appx", ".apk", ".dmg", ".iso"],
            "misc": []
        }

        moved = 0
        skipped = []
        created_dirs = []
        try:
            for category, extensions in category_map.items():
                folder = destination / category
                if not folder.exists():
                    folder.mkdir(parents=True, exist_ok=True)
                    created_dirs.append(category)

            for item in source.iterdir():
                if item.is_dir():
                    continue

                suffix = item.suffix.lower()
                target_category = "misc"
                for category, extensions in category_map.items():
                    if suffix in extensions:
                        target_category = category
                        break

                target_dir = destination / target_category
                target_path = target_dir / item.name
                if target_path.exists() and target_path.resolve() != item.resolve():
                    candidate = target_dir / f"{item.stem}_{int(time.time())}{item.suffix}"
                    target_path = candidate

                if item.resolve() == target_path.resolve():
                    skipped.append(item.name)
                    continue

                try:
                    item.replace(target_path)
                    moved += 1
                except Exception:
                    skipped.append(item.name)

            return {
                "success": True,
                "action": "organize_folder",
                "source": str(source),
                "target": str(destination),
                "moved": moved,
                "created_dirs": created_dirs,
                "skipped": skipped,
                "message": f"Organized {moved} item(s) into {destination}."
            }
        except Exception as error:
            return {"success": False, "message": "Folder organization failed: " + str(error)}

    def delete_path(self, path, kind="file"):
        resolved = self._resolve_safe_path(path)
        if resolved is None:
            return {"success": False, "message": "That path is not allowed."}

        if not resolved.exists():
            return {"success": False, "message": "The path does not exist."}

        try:
            if kind == "folder":
                if not resolved.is_dir():
                    return {"success": False, "message": "This is not a folder."}
                shutil.rmtree(resolved)
            else:
                if resolved.is_dir():
                    return {"success": False, "message": "Use the folder delete action for directories."}
                resolved.unlink()
            return {"success": True, "action": "delete_path", "path": str(resolved), "message": f"{kind.title()} deleted."}
        except Exception as error:
            return {"success": False, "message": "Deletion failed: " + str(error)}

    def rename_path(self, old_path, new_name):
        source = self._resolve_safe_path(old_path)
        if source is None or not source.exists():
            return {"success": False, "message": "Old path is invalid or not allowed."}

        new_name = str(new_name or "").strip()
        if not new_name:
            return {"success": False, "message": "A new name must be provided."}

        destination = source.with_name(new_name)
        if destination.exists():
            return {"success": False, "message": "Destination already exists."}

        try:
            source.rename(destination)
            return {"success": True, "action": "rename_path", "old_path": str(source), "new_path": str(destination), "message": "Path renamed."}
        except Exception as error:
            return {"success": False, "message": "Rename failed: " + str(error)}

    def copy_path(self, source_path, destination_path):
        source = self._resolve_safe_path(source_path)
        if source is None or not source.exists():
            return {"success": False, "message": "Source path is invalid or not allowed."}

        destination = self._resolve_safe_path(destination_path)
        if destination is None:
            return {"success": False, "message": "Destination path is invalid or not allowed."}

        try:
            if source.is_dir():
                shutil.copytree(source, destination, dirs_exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            return {"success": True, "action": "copy_path", "message": "Path copied."}
        except Exception as error:
            return {"success": False, "message": "Copy failed: " + str(error)}

    def read_text_file(self, path):
        resolved = self._resolve_safe_path(path)
        if resolved is None or not resolved.exists() or resolved.is_dir():
            return {"success": False, "message": "That file is not readable."}

        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
            return {"success": True, "action": "read_text_file", "path": str(resolved), "text": text[:20000]}
        except Exception as error:
            return {"success": False, "message": "Could not read the file: " + str(error)}

    def write_text_file(self, path, content):
        resolved = self._resolve_safe_path(path)
        if resolved is None:
            return {"success": False, "message": "That file path is not allowed."}

        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(str(content or ""), encoding="utf-8")
            return {"success": True, "action": "write_text_file", "path": str(resolved), "message": "File saved."}
        except Exception as error:
            return {"success": False, "message": "File write failed: " + str(error)}

    def search_files(self, query, folder=None):
        q = str(query or "").strip()
        if not q:
            return {"success": False, "message": "No search query was provided."}

        root = self._resolve_safe_path(folder, str(Path.home()))
        if root is None:
            return {"success": False, "message": "That search folder is not allowed."}

        matches = []
        try:
            for candidate in root.rglob("*"):
                if candidate.is_file() and q.lower() in candidate.name.lower():
                    matches.append(str(candidate))
                    if len(matches) >= 50:
                        break
        except Exception as error:
            return {"success": False, "message": "Search failed: " + str(error)}

        return {"success": True, "action": "search_files", "query": q, "path": str(root), "matches": matches}

    def list_processes(self):
        if psutil is None:
            return {"success": False, "message": "Process listing needs psutil. Install it with: python -m pip install psutil"}

        processes = []
        for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
            try:
                info = proc.info
                if info.get("name"):
                    processes.append({
                        "pid": int(info.get("pid", 0)),
                        "name": info.get("name"),
                        "cpu_percent": round(float(info.get("cpu_percent", 0.0) or 0.0), 1),
                        "memory_percent": round(float(info.get("memory_percent", 0.0) or 0.0), 1),
                    })
            except Exception:
                continue

        processes.sort(key=lambda p: (p["memory_percent"], p["cpu_percent"]), reverse=True)
        return {"success": True, "action": "list_processes", "processes": processes[:100]}

    def kill_process(self, process_name):
        name = str(process_name or "").strip()
        if not name:
            return {"success": False, "message": "No process name was provided."}

        try:
            if str(name).isdigit():
                pid = int(name)
                proc = psutil.Process(pid)
                proc.terminate()
                return {"success": True, "action": "kill_process", "message": f"Process {pid} terminated."}

            terminated = False
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    if proc.info.get("name", "").lower() == name.lower():
                        proc.terminate()
                        terminated = True
                except Exception:
                    continue

            return {"success": True, "action": "kill_process", "message": "Process exit requested." if terminated else "No matching process was found."}
        except Exception as error:
            return {"success": False, "message": "Process termination failed: " + str(error)}

    def system_paths(self):
        return {
            "success": True,
            "action": "system_paths",
            "home": str(Path.home()),
            "downloads": str(Path.home() / "Downloads"),
            "documents": str(Path.home() / "Documents"),
            "desktop": str(Path.home() / "Desktop"),
            "pictures": str(Path.home() / "Pictures"),
            "music": str(Path.home() / "Music"),
            "videos": str(Path.home() / "Videos"),
            "appdata": os.environ.get("APPDATA"),
            "localappdata": os.environ.get("LOCALAPPDATA"),
            "programfiles": os.environ.get("PROGRAMFILES"),
        }

    def list_drives(self):
        drives = []
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            path = letter + ":\\"
            if os.path.exists(path):
                try:
                    total, used, free = shutil.disk_usage(path)
                    drives.append({
                        "letter": letter,
                        "path": path,
                        "total_gb": round(total / (1024 ** 3), 1),
                        "free_gb": round(free / (1024 ** 3), 1),
                    })
                except Exception:
                    continue

        return {"success": True, "action": "list_drives", "drives": drives}

    def drive_info(self, drive_letter=None):
        letter = str(drive_letter or "C").strip().upper()
        if not letter.endswith(":"):
            letter = letter + ":"
        path = letter + "\\"
        if not os.path.exists(path):
            return {"success": False, "message": "That drive was not found."}

        total, used, free = shutil.disk_usage(path)
        return {
            "success": True,
            "action": "drive_info",
            "drive": path,
            "total_gb": round(total / (1024 ** 3), 1),
            "used_gb": round(used / (1024 ** 3), 1),
            "free_gb": round(free / (1024 ** 3), 1),
        }

    def ip_info(self):
        interfaces = {}
        if psutil is not None:
            for name, addrs in psutil.net_if_addrs().items():
                addresses = []
                for addr in addrs:
                    if addr.family == socket.AF_INET:
                        addresses.append(addr.address)
                if addresses:
                    interfaces[name] = addresses

        try:
            host_name = socket.gethostname()
            host_ip = socket.gethostbyname(host_name)
        except Exception:
            host_name = socket.gethostname() if hasattr(socket, "gethostname") else "unknown"
            host_ip = None

        return {
            "success": True,
            "action": "ip_info",
            "hostname": host_name,
            "local_ip": host_ip,
            "interfaces": interfaces,
        }

    def public_ip(self):
        try:
            import urllib.request
            with urllib.request.urlopen("https://api.ipify.org", timeout=8) as response:
                ip = response.read().decode("utf-8").strip()
            return {"success": True, "action": "public_ip", "ip": ip}
        except Exception as error:
            return {"success": False, "message": "Public IP lookup failed: " + str(error)}

    def weather_now(self, location=None):
        try:
            import urllib.request
            location = str(location or "").strip()
            query = quote_plus(location) if location else ""
            url = f"https://wttr.in/{query}?format=j1" if query else "https://wttr.in/?format=j1"
            req = urllib.request.Request(url, headers={"User-Agent": "Arachne/1.0"})
            with urllib.request.urlopen(req, timeout=12) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))

            current = (data.get("current_condition") or [{}])[0]
            weather = (current.get("weatherDesc") or [{}])[0].get("value", "Unknown")
            location_name = location or data.get("nearest_area", [{}])[0].get("areaName", [{}])[0].get("value", "your area")
            result = {
                "success": True,
                "action": "weather_now",
                "location": location_name,
                "temperature_c": current.get("temp_C"),
                "temperature_f": current.get("temp_F"),
                "feels_like_c": current.get("FeelsLikeC"),
                "feels_like_f": current.get("FeelsLikeF"),
                "humidity": current.get("humidity"),
                "wind_kph": current.get("windspeedKmph"),
                "description": weather,
                "message": f"Weather in {location_name}: {weather}, {current.get('temp_C')}°C ({current.get('temp_F')}°F)."
            }
            return result
        except Exception as error:
            logging.exception("Weather lookup failed")
            return {"success": False, "message": "Weather lookup failed: " + str(error)}

    def _notes_dir(self):
        folder = self._resolve_safe_path(str(Path.home() / "Documents" / "Arachne Notes"), str(Path.home() / "Documents"))
        if folder is None:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def save_note(self, title, content):
        if title is None and content is None:
            return {"success": False, "message": "A note title and content are required."}

        folder = self._notes_dir()
        if folder is None:
            return {"success": False, "message": "Arachne Notes folder is not accessible."}

        note_title = str(title or "untitled note").strip() or "untitled note"
        note_text = str(content or "").strip()
        if not note_text:
            return {"success": False, "message": "A note cannot be empty."}

        safe_title = re.sub(r"[^A-Za-z0-9 _.-]+", "_", note_title) or "untitled note"
        timestamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        path = folder / f"{timestamp}_{safe_title}.txt"
        path.write_text(note_text, encoding="utf-8")
        return {
            "success": True,
            "action": "save_note",
            "message": f"Note saved: {note_title}",
            "path": str(path),
            "title": note_title,
        }

    def list_notes(self):
        folder = self._notes_dir()
        if folder is None:
            return {"success": False, "message": "Arachne Notes folder is not accessible."}

        files = []
        if folder.exists():
            for item in sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if item.is_file() and item.suffix.lower() == ".txt":
                    files.append({
                        "name": item.name,
                        "path": str(item),
                        "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.stat().st_mtime)),
                    })

        return {"success": True, "action": "list_notes", "notes": files, "message": f"{len(files)} notes found."}

    def read_last_note(self):
        notes = self.list_notes()
        if not notes.get("success"):
            return notes

        note_list = notes.get("notes") or []
        if not note_list:
            return {"success": False, "message": "No notes were found."}

        latest = note_list[0]
        try:
            with open(latest["path"], "r", encoding="utf-8") as handle:
                text = handle.read()
            return {"success": True, "action": "read_last_note", "path": latest["path"], "title": latest["name"], "text": text}
        except Exception as error:
            return {"success": False, "message": "Could not read the latest note: " + str(error)}

    def recent_files(self, folder=None, limit=10):
        folder_path = str(folder or Path.home() / "Documents").strip()
        root = self._resolve_safe_path(folder_path, str(Path.home()))
        if root is None:
            return {"success": False, "message": "That folder is not allowed."}

        files = []
        try:
            for item in sorted(root.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
                if item.is_file():
                    files.append({
                        "name": item.name,
                        "path": str(item),
                        "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.stat().st_mtime)),
                    })
                    if len(files) >= int(limit):
                        break
        except Exception as error:
            return {"success": False, "message": "Recent files lookup failed: " + str(error)}

        return {"success": True, "action": "recent_files", "path": str(root), "files": files, "message": f"{len(files)} recent files found."}

    def open_recent_file(self, folder=None):
        files = self.recent_files(folder, limit=1)
        if not files.get("success"):
            return files

        recent = files.get("files") or []
        if not recent:
            return {"success": False, "message": "No files were found in that folder."}

        target = recent[0]["path"]
        try:
            os.startfile(target)
            return {"success": True, "action": "open_recent_file", "path": target, "message": f"Opened {recent[0]['name']}"}
        except Exception as error:
            return {"success": False, "message": "Could not open the recent file: " + str(error)}

    def recent_downloads(self):
        return self.recent_files(str(Path.home() / "Downloads"), limit=10)

    def open_recent_download(self):
        return self.open_recent_file(str(Path.home() / "Downloads"))

    def clear_temp_files(self):
        temp_dir = Path(os.environ.get("TEMP", "C:/Windows/Temp"))
        if not temp_dir.exists():
            return {"success": False, "message": "Temporary folder not found."}

        removed = 0
        total = 0
        try:
            for item in temp_dir.iterdir():
                total += 1
                try:
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                    removed += 1
                except Exception:
                    continue
            return {"success": True, "action": "clear_temp_files", "deleted": removed, "scanned": total, "message": f"Cleared {removed} temporary items."}
        except Exception as error:
            return {"success": False, "message": "Temporary files could not be cleared: " + str(error)}

    def empty_recycle_bin(self):
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Clear-RecycleBin -Force"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if result.returncode == 0:
                return {"success": True, "action": "empty_recycle_bin", "message": "Recycle bin emptied."}
            return {"success": False, "message": "Recycle bin could not be emptied: " + (result.stderr or result.stdout or "unknown error")}
        except Exception as error:
            return {"success": False, "message": "Recycle bin cleanup failed: " + str(error)}

    def toggle_caps_lock(self):
        if pyautogui is None:
            return {"success": False, "message": "Caps lock toggling requires pyautogui."}
        try:
            pyautogui.press("capslock")
            return {"success": True, "action": "toggle_caps_lock", "message": "Caps Lock toggled."}
        except Exception as error:
            return {"success": False, "message": "Caps Lock toggle failed: " + str(error)}

    def toggle_num_lock(self):
        if pyautogui is None:
            return {"success": False, "message": "Num lock toggling requires pyautogui."}
        try:
            pyautogui.press("numlock")
            return {"success": True, "action": "toggle_num_lock", "message": "Num Lock toggled."}
        except Exception as error:
            return {"success": False, "message": "Num Lock toggle failed: " + str(error)}

    def move_mouse_center(self):
        if pyautogui is None:
            return {"success": False, "message": "Mouse movement requires pyautogui."}
        try:
            width, height = pyautogui.size()
            pyautogui.moveTo(width / 2, height / 2, duration=0.2)
            return {"success": True, "action": "move_mouse_center", "message": f"Mouse moved to {int(width / 2)}, {int(height / 2)}."}
        except Exception as error:
            return {"success": False, "message": "Mouse move failed: " + str(error)}

    def click_mouse_center(self):
        if pyautogui is None:
            return {"success": False, "message": "Mouse clicks require pyautogui."}
        try:
            width, height = pyautogui.size()
            pyautogui.moveTo(width / 2, height / 2, duration=0.15)
            pyautogui.click()
            return {"success": True, "action": "click_mouse_center", "message": "Mouse clicked at the center of the screen."}
        except Exception as error:
            return {"success": False, "message": "Center click failed: " + str(error)}

    def focus_window(self, target):
        if _win32gui is None:
            return {"success": False, "message": "Window focusing requires the Windows GUI module."}

        query = str(target or "").strip().lower()
        if not query:
            return {"success": False, "message": "A window name or app name is required."}

        match = None

        def enum_windows(hwnd, _):
            nonlocal match
            if _win32gui.IsWindowVisible(hwnd):
                title = _win32gui.GetWindowText(hwnd)
                if title and query in title.lower():
                    match = hwnd
                    return False
            return True

        try:
            _win32gui.EnumWindows(enum_windows, 0)
            if match is None:
                return {"success": False, "message": f"No visible window matched '{target}'."}
            _win32gui.SetForegroundWindow(match)
            return {"success": True, "action": "focus_window", "message": f"Focused window matching '{target}'."}
        except Exception as error:
            logging.exception("Could not focus window")
            return {"success": False, "message": "Window focus failed: " + str(error)}

    def _assistant_data_dir(self):
        folder = self._resolve_safe_path(str(Path.home() / "Documents" / "Arachne Assistant"), str(Path.home() / "Documents"))
        if folder is None:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def save_work_profile(self, name, items):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        profile_name = str(name or "").strip()
        if not profile_name:
            return {"success": False, "message": "A profile name is required."}

        if isinstance(items, str):
            items_list = [part.strip() for part in re.split(r"[,\n;]+", items) if part.strip()]
        elif isinstance(items, (list, tuple)):
            items_list = [str(part).strip() for part in items if str(part).strip()]
        else:
            items_list = []

        if not items_list:
            return {"success": False, "message": "A work profile needs at least one app, folder, or website."}

        safe_name = re.sub(r"[^A-Za-z0-9 _.-]+", "_", profile_name) or "work_profile"
        profile = {"name": profile_name, "items": items_list, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        path = folder / f"{safe_name}.json"
        path.write_text(json.dumps(profile, indent=2), encoding="utf-8")
        return {"success": True, "action": "save_work_profile", "path": str(path), "profile": profile_name, "message": f"Work profile '{profile_name}' saved."}

    def list_work_profiles(self):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        profiles = []
        for item in sorted(folder.glob("*.json")):
            try:
                data = json.loads(item.read_text(encoding="utf-8"))
                profiles.append({"name": data.get("name", item.stem), "path": str(item), "items": data.get("items", [])})
            except Exception:
                continue
        return {"success": True, "action": "list_work_profiles", "profiles": profiles, "message": f"{len(profiles)} profiles found."}

    def launch_work_profile(self, name):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        profile_name = str(name or "").strip()
        if not profile_name:
            return {"success": False, "message": "A profile name is required."}

        matches = []
        for item in folder.glob("*.json"):
            try:
                data = json.loads(item.read_text(encoding="utf-8"))
                if data.get("name", "").lower() == profile_name.lower() or item.stem.lower() == profile_name.lower():
                    matches.append(data)
            except Exception:
                continue

        if not matches:
            return {"success": False, "message": f"No work profile named '{profile_name}' was found."}

        profile = matches[0]
        results = []
        for entry in profile.get("items", []):
            entry_text = str(entry).strip()
            if not entry_text:
                continue
            lower = entry_text.lower()
            if lower.startswith("http://") or lower.startswith("https://"):
                results.append(self.open_website(entry_text))
            elif entry_text in self.allowed_folders:
                results.append(self.open_folder(entry_text))
            else:
                app_result = self.open_app(entry_text)
                if app_result.get("success"):
                    results.append(app_result)
                else:
                    folder_result = self.open_folder(entry_text)
                    if folder_result.get("success"):
                        results.append(folder_result)
                    else:
                        results.append({"success": False, "message": f"Could not launch '{entry_text}'."})

        return {"success": True, "action": "launch_work_profile", "profile": profile.get("name"), "results": results, "message": f"Profile '{profile.get('name')}' launched."}

    def save_task(self, task_text, category=None):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        task = str(task_text or "").strip()
        if not task:
            return {"success": False, "message": "A task description is required."}

        tasks_path = folder / "tasks.json"
        tasks = []
        if tasks_path.exists():
            try:
                tasks = json.loads(tasks_path.read_text(encoding="utf-8"))
            except Exception:
                tasks = []

        options = {}
        if isinstance(category, str) and category.strip().startswith("{"):
            try:
                options = json.loads(category)
            except json.JSONDecodeError:
                options = {}

        priority = str(options.get("priority", "normal")).lower()
        if priority not in {"low", "normal", "high", "urgent"}:
            return {"success": False, "message": "Priority must be low, normal, high, or urgent."}

        due_date = options.get("due_date")
        if due_date:
            try:
                _dt.date.fromisoformat(str(due_date)[:10])
            except ValueError:
                return {"success": False, "message": "Due date must use YYYY-MM-DD format."}

        task_entry = {
            "id": max([int(item.get("id", 0)) for item in tasks if str(item.get("id", "")).isdigit()] or [0]) + 1,
            "task": task,
            "category": str(options.get("category", "general" if options else category or "general")).strip() or "general",
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "completed": False,
            "priority": priority,
            "due_date": str(due_date)[:10] if due_date else None,
        }
        tasks.append(task_entry)
        tasks_path.write_text(json.dumps(tasks, indent=2), encoding="utf-8")
        return {"success": True, "action": "save_task", "task": task_entry, "message": f"Task saved: {task}."}

    def list_tasks(self):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        tasks_path = folder / "tasks.json"
        if not tasks_path.exists():
            return {"success": True, "action": "list_tasks", "tasks": [], "message": "No tasks were found."}

        try:
            tasks = json.loads(tasks_path.read_text(encoding="utf-8"))
        except Exception:
            return {"success": False, "message": "Tasks data could not be read."}

        return {"success": True, "action": "list_tasks", "tasks": tasks, "message": f"{len(tasks)} task(s) found."}

    def complete_task(self, task_id):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        tasks_path = folder / "tasks.json"
        if not tasks_path.exists():
            return {"success": False, "message": "No task list exists."}

        try:
            tasks = json.loads(tasks_path.read_text(encoding="utf-8"))
        except Exception:
            return {"success": False, "message": "Tasks data could not be read."}

        task_id_val = str(task_id or "").strip()
        if not task_id_val:
            return {"success": False, "message": "A task ID is required."}

        matched = False
        for task in tasks:
            if str(task.get("id")) == task_id_val:
                task["completed"] = True
                task["completed_at"] = self._now_iso()
                matched = True
                break

        if not matched:
            return {"success": False, "message": f"Task ID '{task_id_val}' was not found."}

        if not self._save_task_store(tasks):
            return {"success": False, "message": "Task was found but the updated task list could not be saved."}
        self._audit("task_completed", {"task_id": task_id_val})
        return {"success": True, "action": "complete_task", "task_id": task_id_val, "message": f"Task {task_id_val} marked complete."}

    def daily_brief(self):
        date_now = self.date_time_info()
        battery = self.battery_info()
        weather = self.weather_now()
        notes = self.list_notes()
        last_note = self.read_last_note() if notes.get("notes") else {"success": True, "text": "No notes yet."}
        recent = self.recent_files(str(Path.home() / "Documents"), limit=3)
        task_status = self.task_summary()
        reminder_status = self.list_reminders()
        project_status = self.list_projects()
        active_project = next((item for item in project_status.get("projects", []) if item.get("active")), None)

        brief = {
            "time": date_now.get("display"),
            "battery": battery,
            "weather": weather,
            "last_note": last_note.get("text", "")[:400],
            "recent_files": recent.get("files", [])[:3],
            "tasks": task_status,
            "reminders": reminder_status.get("reminders", []),
            "active_project": active_project,
        }

        lines = [
            f"Good {('morning', 'afternoon', 'evening')[int(time.strftime('%H')) // 6]} — here is your brief.",
            f"Time: {date_now.get('display')}",
            f"Battery: {battery.get('percent', 'unknown')}%" if battery.get('success') else "Battery: unavailable",
            f"Weather: {weather.get('message', 'weather unavailable')}" if weather.get('success') else "Weather: unavailable",
            f"Last note: {last_note.get('text', 'No notes yet.')[:220]}" if last_note.get('success') else "Last note: unavailable",
        ]

        if task_status.get("success"):
            lines.append("Tasks: " + task_status["message"])
            lines.extend(f"Overdue: {item.get('task', '')}" for item in task_status.get("overdue", [])[:3])
            lines.extend(f"Due today: {item.get('task', '')}" for item in task_status.get("due_today", [])[:3])
        upcoming_reminders = reminder_status.get("reminders", [])
        if upcoming_reminders:
            next_reminder = upcoming_reminders[0]
            due_text = _dt.datetime.fromtimestamp(float(next_reminder["due_at"])).strftime("%b %d at %I:%M %p")
            lines.append(f"Next reminder: {next_reminder['title']} ({due_text}).")
        if active_project:
            lines.append(f"Active project: {active_project.get('name')}.")

        return {
            "success": True,
            "action": "daily_brief",
            "brief": brief,
            "message": "\n".join(lines),
        }

    def focus_mode(self, enabled=True):
        folder = self._assistant_data_dir()
        if folder is None:
            return {"success": False, "message": "Assistant storage is not accessible."}

        state_file = folder / "focus_mode.json"
        state = {"enabled": bool(enabled), "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

        if enabled:
            self.set_theme_dark()
            if pyautogui is not None:
                try:
                    pyautogui.hotkey("win", "d")
                except Exception:
                    pass
            return {"success": True, "action": "focus_mode", "message": "Focus mode enabled. Dark theme applied and desktop cleared."}

        self.set_theme_light()
        return {"success": True, "action": "exit_focus_mode", "message": "Focus mode ended. Normal theme restored."}

    def list_startup_apps(self):
        startup_dir = Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        entries = []
        if startup_dir.exists():
            for item in sorted(startup_dir.iterdir()):
                entries.append({"name": item.name, "path": str(item), "type": "shortcut"})

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                        entries.append({"name": name, "path": str(value), "type": "registry"})
                        index += 1
                    except OSError:
                        break
        except Exception:
            pass

        return {"success": True, "action": "list_startup_apps", "apps": entries, "message": f"{len(entries)} startup items found."}

    def add_startup_app(self, app_name, app_path):
        name = str(app_name or "").strip()
        path = str(app_path or "").strip()
        if not name or not path:
            return {"success": False, "message": "A startup app name and path are required."}

        startup_dir = Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup_dir.mkdir(parents=True, exist_ok=True)
        shortcut = startup_dir / f"{name}.cmd"
        shortcut.write_text(f'@echo off\r\nstart "" "{path}"\r\n', encoding="utf-8")
        return {"success": True, "action": "add_startup_app", "path": str(shortcut), "message": f"Startup item '{name}' added."}

    def remove_startup_app(self, app_name):
        name = str(app_name or "").strip()
        if not name:
            return {"success": False, "message": "A startup app name is required."}

        startup_dir = Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        candidates = [startup_dir / f"{name}.cmd", startup_dir / f"{name}.bat", startup_dir / f"{name}.lnk"]
        removed = False
        for candidate in candidates:
            if candidate.exists():
                candidate.unlink()
                removed = True

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
                try:
                    index = 0
                    while True:
                        item_name, _, _ = winreg.EnumValue(key, index)
                        if item_name.lower() == name.lower():
                            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_WRITE) as write_key:
                                winreg.DeleteValue(write_key, item_name)
                            removed = True
                            break
                        index += 1
                except OSError:
                    pass
        except Exception:
            pass

        if removed:
            return {"success": True, "action": "remove_startup_app", "message": f"Startup item '{name}' removed."}
        return {"success": False, "message": f"No startup item named '{name}' was found."}

    def set_wallpaper(self, image_path):
        file_path = str(image_path or "").strip()
        if not file_path:
            return {"success": False, "message": "An image path is required."}

        source = Path(file_path).expanduser()
        if not source.exists() or not source.is_file():
            return {"success": False, "message": "The wallpaper file was not found."}

        try:
            ctypes.windll.user32.SystemParametersInfoW(20, 0, str(source), 3)
            return {"success": True, "action": "set_wallpaper", "path": str(source), "message": "Wallpaper updated."}
        except Exception as error:
            return {"success": False, "message": "Wallpaper update failed: " + str(error)}

    def set_theme_dark(self):
        try:
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, 0)
            winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, 0)
            return {"success": True, "action": "set_theme_dark", "message": "Dark theme applied."}
        except Exception as error:
            return {"success": False, "message": "Dark theme could not be applied: " + str(error)}

    def set_theme_light(self):
        try:
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, 1)
            return {"success": True, "action": "set_theme_light", "message": "Light theme applied."}
        except Exception as error:
            return {"success": False, "message": "Light theme could not be applied: " + str(error)}

    def get_monitor_info(self):
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-CimInstance -ClassName Win32_VideoController | Select-Object Name, CurrentHorizontalResolution, CurrentVerticalResolution | ConvertTo-Json -Compress"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.stdout.strip():
                data = json.loads(result.stdout)
                if isinstance(data, list):
                    return {"success": True, "action": "get_monitor_info", "monitors": data, "message": f"{len(data)} display(s) detected."}
                return {"success": True, "action": "get_monitor_info", "monitors": [data], "message": "Display information received."}
            return {"success": False, "message": "No monitor information was reported."}
        except Exception as error:
            return {"success": False, "message": "Monitor detection failed: " + str(error)}

    def get_idle_time(self):
        try:
            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            info = LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(info)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                idle_ms = ctypes.windll.kernel32.GetTickCount() - info.dwTime
                seconds = max(0, int(idle_ms / 1000))
                return {"success": True, "action": "get_idle_time", "seconds": seconds, "message": f"The system has been idle for {seconds} seconds."}
            return {"success": False, "message": "Idle time could not be measured."}
        except Exception as error:
            return {"success": False, "message": "Idle time check failed: " + str(error)}

    def list_services(self):
        try:
            result = subprocess.run(
                ["sc", "query", "state=all"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
            services = []
            for line in lines:
                if line.lower().startswith("service_name") or line.lower().startswith("display_name"):
                    continue
                if line.startswith("SERVICE_NAME:"):
                    services.append({"name": line.split(":", 1)[1].strip(), "state": "unknown"})
                elif line.lower().startswith("state") and ":" in line:
                    if services:
                        services[-1]["state"] = line.split(":", 1)[1].strip()
            return {"success": True, "action": "list_services", "services": services[:200], "message": f"{len(services)} services discovered."}
        except Exception as error:
            return {"success": False, "message": "Service listing failed: " + str(error)}

    def start_service(self, service_name):
        name = str(service_name or "").strip()
        allowed = ["wuauserv", "spooler", "themes", "sysmain"]
        if name.lower() not in allowed:
            return {"success": False, "message": "That service is not in Arachne's safe service allowlist."}

        try:
            result = subprocess.run(["sc", "start", name], capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            output = (result.stdout or "") + (result.stderr or "")
            return {"success": result.returncode == 0, "action": "start_service", "service": name, "message": output.strip() or f"Service '{name}' start requested."}
        except Exception as error:
            return {"success": False, "message": "Service start failed: " + str(error)}

    def stop_service(self, service_name):
        name = str(service_name or "").strip()
        allowed = ["wuauserv", "spooler", "themes", "sysmain"]
        if name.lower() not in allowed:
            return {"success": False, "message": "That service is not in Arachne's safe service allowlist."}

        try:
            result = subprocess.run(["sc", "stop", name], capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            output = (result.stdout or "") + (result.stderr or "")
            return {"success": result.returncode == 0, "action": "stop_service", "service": name, "message": output.strip() or f"Service '{name}' stop requested."}
        except Exception as error:
            return {"success": False, "message": "Service stop failed: " + str(error)}

    def restart_service(self, service_name):
        stop_result = self.stop_service(service_name)
        if not stop_result.get("success"):
            return stop_result
        time.sleep(1)
        return self.start_service(service_name)

    def open_recycle_bin(self):
        try:
            os.startfile("shell:RecycleBinFolder")
            return {"success": True, "action": "open_recycle_bin", "message": "Recycle Bin opened."}
        except Exception as error:
            return {"success": False, "message": "Recycle Bin could not be opened: " + str(error)}

    def open_this_pc(self):
        try:
            os.startfile("shell:MyComputerFolder")
            return {"success": True, "action": "open_this_pc", "message": "This PC opened."}
        except Exception as error:
            return {"success": False, "message": "This PC could not be opened: " + str(error)}

    def open_device_manager(self):
        try:
            os.startfile("devmgmt.msc")
            return {"success": True, "action": "open_device_manager", "message": "Device Manager opened."}
        except Exception as error:
            return {"success": False, "message": "Device Manager could not be opened: " + str(error)}

    def wifi_networks(self):
        try:
            result = subprocess.run(["netsh", "wlan", "show", "profiles"], capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            output = result.stdout or ""
            names = []
            for line in output.splitlines():
                if "All User Profile" in line and ":" in line:
                    names.append(line.split(":", 1)[1].strip())
            return {"success": True, "action": "wifi_networks", "networks": names}
        except Exception as error:
            return {"success": False, "message": "Wi-Fi networks could not be listed: " + str(error)}

    def network_interfaces(self):
        if psutil is None:
            return {"success": False, "message": "Network interface listing needs psutil."}

        interfaces = []
        for name, addrs in psutil.net_if_addrs().items():
            ipv4 = []
            ipv6 = []
            for addr in addrs:
                if addr.family == socket.AF_INET:
                    ipv4.append(addr.address)
                elif addr.family == socket.AF_INET6:
                    ipv6.append(addr.address)
            interfaces.append({"name": name, "ipv4": ipv4, "ipv6": ipv6})
        return {"success": True, "action": "network_interfaces", "interfaces": interfaces}

    def get_brightness(self):
        try:
            powershell = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness).CurrentBrightness"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            value = int(float((powershell.stdout or "").strip() or 0))
            return {"success": True, "action": "get_brightness", "brightness": value}
        except Exception as error:
            return {"success": False, "message": "Brightness status could not be read: " + str(error)}

    def set_brightness(self, value):
        try:
            level = int(value)
            level = max(0, min(100, level))
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods).WmiSetBrightness(1,{level})"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return {"success": True, "action": "set_brightness", "brightness": level, "message": f"Brightness set to {level}%."}
        except Exception as error:
            return {"success": False, "message": "Brightness could not be changed: " + str(error)}

    def brightness_up(self):
        current = self.get_brightness()
        if not current.get("success"):
            return current
        return self.set_brightness(max(0, min(100, int(current.get("brightness", 50)) + 10)))

    def brightness_down(self):
        current = self.get_brightness()
        if not current.get("success"):
            return current
        return self.set_brightness(max(0, min(100, int(current.get("brightness", 50)) - 10)))


# ============================================================================
# ARACHNE COMPUTER AGENT EXTENSION
# ============================================================================

import datetime as _dt
import fnmatch as _fnmatch
import hashlib as _hashlib
import shutil as _shutil
import traceback as _traceback
import uuid as _uuid
import zipfile as _zipfile
from collections import deque as _deque
from dataclasses import dataclass as _dataclass, field as _field

_win32gui = None
_win32con = None
try:
    _win32gui = importlib.import_module("win32gui")
    _win32con = importlib.import_module("win32con")
except Exception:
    pass


AGENT_DATA_DIR = os.path.join(LOG_FOLDER, "agent")
AGENT_MACRO_DIR = os.path.join(AGENT_DATA_DIR, "macros")
AGENT_WORKFLOW_DIR = os.path.join(AGENT_DATA_DIR, "workflows")
AGENT_SCREENSHOT_DIR = os.path.join(AGENT_DATA_DIR, "screenshots")
AGENT_LOG_DIR = os.path.join(AGENT_DATA_DIR, "logs")
AGENT_CONFIG_FILE = os.path.join(AGENT_DATA_DIR, "config.json")
AGENT_CLIPBOARD_FILE = os.path.join(AGENT_DATA_DIR, "clipboard_history.json")
AGENT_AUDIT_FILE = os.path.join(AGENT_LOG_DIR, "actions.jsonl")

for _directory in (
    AGENT_DATA_DIR,
    AGENT_MACRO_DIR,
    AGENT_WORKFLOW_DIR,
    AGENT_SCREENSHOT_DIR,
    AGENT_LOG_DIR,
):
    os.makedirs(_directory, exist_ok=True)


@_dataclass
class _AgentTimer:
    job_id: str
    name: str
    due_at: float
    action: str
    target: object = None
    value: object = None
    repeat_seconds: float = 0.0
    enabled: bool = True
    created_at: float = _field(default_factory=time.time)
    run_count: int = 0
    last_run: float = 0.0


class ArachneComputerAgent(ArachneFeatures, ArachnePC):
    """
    High-level local computer automation layer.
    """

    VERSION = "2.0"
    MAX_BATCH_STEPS = 150
    MAX_WORKFLOW_STEPS = 300
    MAX_MACRO_STEPS = 750
    MAX_SEARCH_RESULTS = 250
    MAX_FILE_READ_BYTES = 4_000_000
    MAX_TEXT_SEARCH_BYTES = 3_000_000

    def __init__(self):
        super().__init__()

        self._agent_lock = threading.RLock()
        self._timer_lock = threading.RLock()
        self._clipboard_lock = threading.RLock()
        self._stop_event = threading.Event()

        self._timers = {}
        self._timer_thread = None

        self._watchers = {}
        self._watcher_threads = {}

        self._clipboard_enabled = False
        self._clipboard_thread = None
        self._clipboard_last = None
        self._clipboard_history = _deque(maxlen=150)

        self._events = _deque(maxlen=1000)
        self._event_counter = 0

        self._macro_recording = False
        self._macro_name = None
        self._macro_steps = []
        self._macro_options = {
            "include_text": False,
            "include_waits": False,
        }

        self._config = self._load_config()
        self._city_intelligence_service = None
        self._city_intelligence_lock = threading.RLock()
        self._city_intelligence_remote = False
        self._city_intelligence_started_local = False
        self._coding_service = None

        self._safe_processes = {
            "spotify.exe",
            "discord.exe",
            "chrome.exe",
            "msedge.exe",
            "code.exe",
            "idea64.exe",
            "devenv.exe",
            "notepad.exe",
            "mspaint.exe",
            "calc.exe",
            "calculatorapp.exe",
            "wt.exe",
            "explorer.exe",
        }

        self._process_aliases = {
            "spotify": "spotify.exe",
            "discord": "discord.exe",
            "chrome": "chrome.exe",
            "edge": "msedge.exe",
            "vscode": "code.exe",
            "vs code": "code.exe",
            "intellij": "idea64.exe",
            "visual studio": "devenv.exe",
            "notepad": "notepad.exe",
            "paint": "mspaint.exe",
            "calculator": "calculatorapp.exe",
            "terminal": "wt.exe",
            "explorer": "explorer.exe",
        }

        self._keys = {
            "backspace", "tab", "enter", "esc", "escape", "space",
            "up", "down", "left", "right", "home", "end",
            "pageup", "pagedown", "insert", "delete",
            "f1", "f2", "f3", "f4", "f5", "f6",
            "f7", "f8", "f9", "f10", "f11", "f12",
            "shift", "ctrl", "alt", "win", "capslock",
        }

        self._start_timer_engine()

        if self._config.get("clipboard_history_enabled", False):
            self.enable_clipboard_history()

        self.start_feature_services()

        logging.info("ArachneComputerAgent %s initialized", self.VERSION)

    # ------------------------------------------------------------------
    # GENERAL HELPERS
    # ------------------------------------------------------------------

    def _result(self, success=True, action="", message="", **data):
        result = {
            "success": bool(success),
            "action": str(action or ""),
            "message": str(message or ""),
            "agent_version": self.VERSION,
        }
        result.update(self._json_safe(data))
        return result

    def _json_safe(self, value):
        try:
            json.dumps(value)
            return value
        except Exception:
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, bytes):
                return f"<bytes:{len(value)}>"
            if isinstance(value, dict):
                return {
                    str(key): self._json_safe(item)
                    for key, item in value.items()
                }
            if isinstance(value, (list, tuple, set)):
                return [
                    self._json_safe(item)
                    for item in value
                ]
            return str(value)

    def _slug(self, value, fallback="item"):
        text = str(value or "").strip().lower()
        text = re.sub(r"[^a-z0-9._ -]+", "", text)
        text = re.sub(r"\s+", "_", text)
        text = re.sub(r"_+", "_", text)
        return text.strip("._")[:100] or fallback

    def _now_iso(self):
        return _dt.datetime.now().isoformat(timespec="seconds")

    def _load_config(self):
        defaults = {
            "clipboard_history_enabled": False,
            "clipboard_persist": False,
            "macro_record_include_text": False,
            "automation_default_wait": 0.04,
            "notifications_enabled": True,
            "log_sensitive_actions": False,
            "fast_typing_interval": 0.0,
            "focus_after_open_app": True,
            "file_search_hidden": False,
        }

        try:
            if os.path.exists(AGENT_CONFIG_FILE):
                with open(
                    AGENT_CONFIG_FILE,
                    "r",
                    encoding="utf-8",
                ) as handle:
                    loaded = json.load(handle)

                if isinstance(loaded, dict):
                    defaults.update(loaded)
        except Exception:
            logging.exception("Could not load agent configuration")

        return defaults

    def _save_config(self):
        try:
            temporary = AGENT_CONFIG_FILE + ".tmp"

            with open(
                temporary,
                "w",
                encoding="utf-8",
            ) as handle:
                json.dump(
                    self._config,
                    handle,
                    indent=2,
                    ensure_ascii=False,
                )

            os.replace(
                temporary,
                AGENT_CONFIG_FILE,
            )
            return True
        except Exception:
            logging.exception("Could not save agent configuration")
            return False

    def _audit(self, event_type, payload, success=True):
        record = {
            "timestamp": time.time(),
            "iso_time": self._now_iso(),
            "event_type": str(event_type),
            "success": bool(success),
            "payload": self._json_safe(payload),
        }

        with self._agent_lock:
            self._events.append(record)
            self._event_counter += 1

        try:
            with open(
                AGENT_AUDIT_FILE,
                "a",
                encoding="utf-8",
            ) as handle:
                handle.write(
                    json.dumps(
                        record,
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except Exception:
            logging.exception("Could not write Arachne audit event")

    def _safe_root_path(self, value, allow_missing=True):
        text = str(value or "").strip()

        if not text:
            return None

        lowered = text.lower()

        if lowered in self.allowed_folders:
            path = Path(
                self.allowed_folders[lowered]
            ).resolve()

            if allow_missing or path.exists():
                return path

            return None

        path = Path(text).expanduser()

        if not path.is_absolute():
            path = Path.home() / path

        try:
            path = path.resolve()
        except Exception:
            return None

        for root in self.allowed_folders.values():
            try:
                root = Path(root).expanduser().resolve()
                path.relative_to(root)
                return path
            except Exception:
                continue

        return None

    def _json_file_path(self, folder, name):
        safe_name = self._slug(
            name,
            "item",
        )

        if not safe_name.endswith(".json"):
            safe_name += ".json"

        return Path(folder) / safe_name

    def _require_gui(self, action):
        if pyautogui is None:
            return self._result(
                False,
                action,
                "pyautogui is required for this action.",
                install="python -m pip install pyautogui",
            )
        return None

    # ------------------------------------------------------------------
    # TIMER ENGINE & CLIPBOARD HISTORY
    # ------------------------------------------------------------------

    def _start_timer_engine(self):
        with self._timer_lock:
            if self._timer_thread is None or not self._timer_thread.is_alive():
                self._timer_thread = threading.Thread(
                    target=self._timer_worker,
                    daemon=True
                )
                self._timer_thread.start()

    def _timer_worker(self):
        while not self._stop_event.is_set():
            now = time.time()
            to_run = []
            with self._timer_lock:
                for job_id, timer in list(self._timers.items()):
                    if timer.enabled and now >= timer.due_at:
                        to_run.append(timer)
                        if timer.repeat_seconds > 0:
                            timer.due_at = now + timer.repeat_seconds
                            timer.last_run = now
                            timer.run_count += 1
                        else:
                            del self._timers[job_id]

            for timer in to_run:
                try:
                    self.execute(timer.action, timer.target, timer.value)
                except Exception:
                    logging.exception("Timer job execution failed: %s", timer.job_id)

            time.sleep(0.5)

    def add_timer(self, name, delay_seconds, action, target=None, value=None, repeat_seconds=0.0):
        try:
            delay = float(delay_seconds)
            repeat = float(repeat_seconds)
        except (ValueError, TypeError):
            return self._result(False, "add_timer", "Delay and repeat must be numbers.")

        job_id = str(_uuid.uuid4())[:8]
        due_at = time.time() + delay
        timer = _AgentTimer(
            job_id=job_id,
            name=str(name or "timer"),
            due_at=due_at,
            action=str(action),
            target=target,
            value=value,
            repeat_seconds=repeat
        )
        with self._timer_lock:
            self._timers[job_id] = timer

        return self._result(
            True,
            "add_timer",
            f"Timer '{name}' scheduled in {delay} seconds.",
            job_id=job_id,
            due_at=due_at
        )

    def cancel_timer(self, job_id):
        with self._timer_lock:
            if job_id in self._timers:
                del self._timers[job_id]
                return self._result(True, "cancel_timer", f"Timer '{job_id}' cancelled.")
        return self._result(False, "cancel_timer", "Timer not found.")

    def list_timers(self):
        with self._timer_lock:
            timers = [
                {
                    "job_id": t.job_id,
                    "name": t.name,
                    "due_in": max(0, int(t.due_at - time.time())),
                    "action": t.action,
                    "repeat_seconds": t.repeat_seconds,
                    "run_count": t.run_count
                }
                for t in self._timers.values()
            ]
        return self._result(True, "list_timers", f"{len(timers)} active timers.", timers=timers)

    def enable_clipboard_history(self):
        with self._clipboard_lock:
            self._clipboard_enabled = True
            if self._clipboard_thread is None or not self._clipboard_thread.is_alive():
                self._clipboard_thread = threading.Thread(
                    target=self._clipboard_worker,
                    daemon=True
                )
                self._clipboard_thread.start()
        return self._result(True, "enable_clipboard_history", "Clipboard history monitoring enabled.")

    def disable_clipboard_history(self):
        with self._clipboard_lock:
            self._clipboard_enabled = False
        return self._result(True, "disable_clipboard_history", "Clipboard history monitoring disabled.")

    def _clipboard_worker(self):
        while not self._stop_event.is_set():
            if self._clipboard_enabled:
                res = self.get_clipboard()
                if res.get("success") and res.get("text"):
                    text = res["text"]
                    if text != self._clipboard_last:
                        self._clipboard_last = text
                        with self._clipboard_lock:
                            self._clipboard_history.appendleft({
                                "timestamp": time.time(),
                                "iso_time": self._now_iso(),
                                "text": text[:2000]
                            })
            time.sleep(1.0)

    def get_clipboard_history(self, limit=20):
        with self._clipboard_lock:
            history = list(self._clipboard_history)[:max(1, min(100, int(limit)))]
        return self._result(True, "get_clipboard_history", f"Returned {len(history)} items.", history=history)

    # ------------------------------------------------------------------
    # STATUS / CONFIGURATION
    # ------------------------------------------------------------------

    def agent_status(self):
        with self._agent_lock:
            event_count = len(self._events)
            action_count = self._event_counter

        return self._result(
            True,
            "agent_status",
            "Computer agent is online.",
            version=self.VERSION,
            action_count=action_count,
            recent_events=event_count,
            timers=len(self._timers),
            watchers=len(self._watchers),
            clipboard_history_enabled=self._clipboard_enabled,
            macro_recording=self._macro_recording,
            data_directory=AGENT_DATA_DIR,
        )

    def get_agent_config(self):
        return self._result(
            True,
            "get_agent_config",
            "Agent configuration returned.",
            config=dict(self._config),
        )

    def set_agent_config(self, key, value):
        key = str(key or "").strip()

        if key not in self._config:
            return self._result(
                False,
                "set_agent_config",
                "Unknown configuration key.",
                key=key,
                allowed=sorted(self._config.keys()),
            )

        self._config[key] = value
        saved = self._save_config()

        return self._result(
            saved,
            "set_agent_config",
            (
                "Configuration updated."
                if saved
                else "Configuration updated in memory only."
            ),
            key=key,
            value=value,
        )

    def _get_city_intelligence_service(self):
        with self._city_intelligence_lock:
            if self._city_intelligence_service is None:
                from arachne_city_intelligence.config import load_config
                from arachne_city_intelligence.monitor import CityMonitoringService

                self._city_intelligence_service = CityMonitoringService(load_config())
            return self._city_intelligence_service

    @staticmethod
    def _request_city_dashboard_api(path, method="GET"):
        from urllib.request import Request, urlopen

        if not str(path).startswith("/api/"):
            raise ValueError("Only local city API paths are allowed")
        request = Request(
            "http://127.0.0.1:8765" + path,
            data=b"{}" if method == "POST" else None,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method=method,
        )
        with urlopen(request, timeout=0.75) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise ValueError("Local city API response exceeded its size limit")
        return json.loads(payload.decode("utf-8"))

    def start_city_intelligence(self):
        try:
            service = self._get_city_intelligence_service()
            if not service.config.enabled:
                return self._result(
                    True,
                    "start_city_intelligence",
                    "City monitoring is disabled in local configuration.",
                    monitor_state="disabled",
                )
            try:
                remote_status = self._request_city_dashboard_api("/api/status")
            except Exception:
                remote_status = None
            if remote_status and remote_status.get("enabled") and remote_status.get("selected_source_count", 0):
                self._city_intelligence_remote = True
                if remote_status.get("monitor_state") not in {"running", "paused"}:
                    remote_status = self._request_city_dashboard_api("/api/monitor/start", method="POST")
                monitor_state = remote_status.get("monitor_state", "running")
                return self._result(
                    monitor_state in {"running", "paused"},
                    "start_city_intelligence",
                    "Using the existing local city monitor." if monitor_state in {"running", "paused"} else "The existing local city monitor could not start.",
                    monitor_state=monitor_state,
                )
            if not service.adapters:
                return self._result(
                    False,
                    "start_city_intelligence",
                    "No city sources are selected.",
                    monitor_state="no_sources",
                )
            service.start()
            self._city_intelligence_started_local = service.state.value == "running"
            return self._result(
                service.state.value == "running",
                "start_city_intelligence",
                "City monitoring started." if service.state.value == "running" else "City monitoring did not start.",
                monitor_state=service.state.value,
            )
        except Exception as error:
            logging.exception("Could not start city intelligence")
            return self._result(False, "start_city_intelligence", f"City monitoring could not start: {error}")

    def get_city_intelligence_status(self):
        try:
            service = self._get_city_intelligence_service()
            if self._city_intelligence_remote:
                try:
                    remote = self._request_city_dashboard_api("/api/status")
                    return self._result(
                        True,
                        "city_intelligence_status",
                        "City intelligence status returned.",
                        enabled=remote.get("enabled", False),
                        city=remote.get("city", service.config.city),
                        region=remote.get("region", service.config.region),
                        country=remote.get("country", service.config.country),
                        monitor_state=remote.get("monitor_state", "unavailable"),
                        selected_source_count=remote.get("selected_source_count", 0),
                        last_checked_at=remote.get("last_checked_at"),
                        event_count=service.store.count_events(),
                        pending_notifications=remote.get("pending_notifications", 0),
                        sources=remote.get("sources", []),
                    )
                except Exception:
                    logging.warning("Existing local city monitor stopped responding; using the desktop service.")
                    self._city_intelligence_remote = False
                    if service.config.enabled and not self._city_intelligence_started_local:
                        service.start()
                        self._city_intelligence_started_local = service.state.value == "running"
            from arachne_city_intelligence.catalog import default_source_specs

            selected = set(service.adapters)
            sources = []
            last_checked = None
            for spec in default_source_specs():
                health = service.store.get_source_health(spec.source_id)
                checked_at = health.checked_at.isoformat() if health else None
                if checked_at and (last_checked is None or checked_at > last_checked):
                    last_checked = checked_at
                sources.append({
                    "source_id": spec.source_id,
                    "name": spec.name,
                    "selected": spec.source_id in selected,
                    "status": health.status.value if health else ("disabled" if spec.source_id not in selected else "waiting"),
                    "checked_at": checked_at,
                    "last_success_at": health.last_success_at.isoformat() if health and health.last_success_at else None,
                    "consecutive_failures": health.consecutive_failures if health else 0,
                    "error_code": health.error_code if health else None,
                })

            monitor_state = service.state.value
            if not service.config.enabled:
                monitor_state = "disabled"
            elif not selected:
                monitor_state = "no_sources"
            return self._result(
                True,
                "city_intelligence_status",
                "City intelligence status returned.",
                enabled=service.config.enabled,
                city=service.config.city,
                region=service.config.region,
                country=service.config.country,
                monitor_state=monitor_state,
                selected_source_count=len(selected),
                last_checked_at=last_checked,
                event_count=service.store.count_events(),
                pending_notifications=len(service.store.pending_notifications()),
                sources=sources,
            )
        except Exception as error:
            logging.exception("Could not read city intelligence status")
            return self._result(False, "city_intelligence_status", f"City status is unavailable: {error}")

    def get_city_intelligence_events(self, filters=None):
        try:
            service = self._get_city_intelligence_service()
            filters = filters if isinstance(filters, dict) else {}
            try:
                limit = max(1, min(500, int(filters.get("limit", 250))))
            except (TypeError, ValueError):
                limit = 250
            events = service.store.list_events(limit=1000)
            category = str(filters.get("category") or "").strip().casefold()
            priority = str(filters.get("priority") or "").strip().casefold()
            state = str(filters.get("state") or "").strip().casefold()
            search = str(filters.get("search") or "").strip().casefold()
            if category:
                events = tuple(event for event in events if event.category.casefold() == category)
            if priority:
                events = tuple(event for event in events if event.priority.name.casefold() == priority)
            if state:
                events = tuple(event for event in events if event.state.value.casefold() == state)
            if search:
                events = tuple(
                    event for event in events
                    if search in " ".join((event.title or "", event.description, event.location or "", event.source_id)).casefold()
                )
            try:
                days = max(0, min(3650, int(filters.get("days", 7))))
            except (TypeError, ValueError):
                days = 7
            if days:
                cutoff = time.time() - days * 86400
                events = tuple(event for event in events if event.first_detected_at.timestamp() >= cutoff)
            return self._result(
                True,
                "city_intelligence_events",
                f"Returned {min(limit, len(events))} city report(s).",
                total=len(events),
                events=[event.to_dict() for event in events[:limit]],
            )
        except Exception as error:
            logging.exception("Could not read city intelligence events")
            return self._result(False, "city_intelligence_events", f"City reports are unavailable: {error}", events=[])

    def city_intelligence_control(self, action):
        action = str(action or "").strip().lower()
        try:
            service = self._get_city_intelligence_service()
            if action not in {"start", "pause", "resume", "stop"}:
                return self._result(False, "city_intelligence_control", "Unknown city monitoring control.")
            if self._city_intelligence_remote:
                try:
                    remote = self._request_city_dashboard_api(f"/api/monitor/{action}", method="POST")
                    return self._result(
                        bool(remote.get("ok")),
                        "city_intelligence_control",
                        f"City monitoring {action} {'completed' if remote.get('ok') else 'was not available'}.",
                        monitor_state=remote.get("monitor_state", "unavailable"),
                    )
                except Exception:
                    logging.warning("Existing local city monitor rejected or missed a control request.")
                    self._city_intelligence_remote = False
                    if service.config.enabled and not self._city_intelligence_started_local:
                        service.start()
                        self._city_intelligence_started_local = service.state.value == "running"
            operations = {
                "start": self.start_city_intelligence,
                "pause": service.pause,
                "resume": service.resume,
                "stop": service.stop,
            }
            operation = operations.get(action)
            if operation is None:
                return self._result(False, "city_intelligence_control", "Unknown city monitoring control.")
            result = operation()
            return self._result(
                bool(result),
                "city_intelligence_control",
                f"City monitoring {action} {'completed' if result else 'was not available'}.",
                monitor_state=service.state.value if service.config.enabled else "disabled",
            )
        except Exception as error:
            logging.exception("City monitoring control failed")
            return self._result(False, "city_intelligence_control", f"City monitoring control failed: {error}")

    def close_city_intelligence(self, *args):
        service = self._city_intelligence_service
        if service is None:
            return True
        try:
            closed = service.close()
            self._city_intelligence_started_local = False
            return closed
        except Exception:
            logging.exception("Could not stop city intelligence during shutdown")
            return False

    # ------------------------------------------------------------------
    # CODING & DEBUGGING FEATURE
    # ------------------------------------------------------------------

    def _get_coding_service(self):
        if CodingDebuggingService is None:
            return self._result(
                False,
                "coding_debugging",
                "Coding & Debugging is unavailable because the coding module could not be loaded.",
            )
        if self._coding_service is None:
            self._coding_service = CodingDebuggingService(audit_callback=self._audit)
        return self._coding_service

    def coding_status(self):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.status()

    def coding_select_workspace(self, path):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.select_workspace(path)

    def coding_inspect_project(self, workspace=None):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.inspect_project(workspace)

    def coding_read_file(self, path):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.read_file(path)

    def coding_search_project(self, query):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.search_project(query)

    def coding_run_task(self, task, options=None):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.run_task(task, options)

    def coding_preview_changes(self, changes, reason=""):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.preview_changes(changes, reason)

    def coding_apply_change(self, token):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.apply_change(token)

    def coding_reject_change(self, token):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.reject_change(token)

    def coding_revert_change(self, change_id):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.revert_change(change_id)

    def coding_run_command(self, command, approved=False, timeout_seconds=None):
        service = self._get_coding_service()
        if isinstance(service, dict):
            return service
        return service.run_command(command, approved, timeout_seconds)

    def recent_agent_events(self, limit=50):
        try:
            limit = max(1, min(300, int(limit)))
        except Exception:
            limit = 50

        with self._agent_lock:
            events = list(self._events)[-limit:]

        return self._result(
            True,
            "recent_agent_events",
            f"Returned {len(events)} events.",
            events=events,
        )

    def clear_agent_events(self):
        with self._agent_lock:
            self._events.clear()
        return self._result(
            True,
            "clear_agent_events",
            "Runtime event history cleared.",
        )

    # ------------------------------------------------------------------
    # FILE MANAGEMENT
    # ------------------------------------------------------------------

    def list_directory(self, path="home", recursive=False, max_results=1000):
        resolved = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if resolved is None or not resolved.is_dir():
            return self._result(
                False,
                "list_directory",
                "Folder is outside the approved roots or does not exist.",
            )

        try:
            max_results = max(
                1,
                min(5000, int(max_results)),
            )
        except Exception:
            max_results = 1000

        rows = []

        try:
            iterator = (
                resolved.rglob("*")
                if recursive
                else resolved.iterdir()
            )

            for item in iterator:
                try:
                    if (
                        not self._config.get(
                            "file_search_hidden",
                            False,
                        )
                        and item.name.startswith(".")
                    ):
                        continue

                    info = item.stat()

                    rows.append(
                        {
                            "name": item.name,
                            "path": str(item),
                            "type": (
                                "directory"
                                if item.is_dir()
                                else "file"
                            ),
                            "size": (
                                info.st_size
                                if item.is_file()
                                else None
                            ),
                            "modified": info.st_mtime,
                        }
                    )
                except Exception:
                    continue

                if len(rows) >= max_results:
                    break

            rows.sort(
                key=lambda row: (
                    row["type"] != "directory",
                    row["name"].lower(),
                )
            )

            return self._result(
                True,
                "list_directory",
                f"Listed {len(rows)} items.",
                path=str(resolved),
                recursive=bool(recursive),
                items=rows,
            )
        except Exception as error:
            return self._result(
                False,
                "list_directory",
                f"Could not list directory: {error}",
            )

    def path_info(self, path):
        resolved = self._safe_root_path(
            path,
            allow_missing=True,
        )

        if resolved is None:
            return self._result(
                False,
                "path_info",
                "Path is outside the approved folders.",
            )

        if not resolved.exists():
            return self._result(
                True,
                "path_info",
                "Path does not exist.",
                path=str(resolved),
                exists=False,
            )

        try:
            info = resolved.stat()

            return self._result(
                True,
                "path_info",
                "Path information returned.",
                path=str(resolved),
                exists=True,
                type=(
                    "directory"
                    if resolved.is_dir()
                    else "file"
                    if resolved.is_file()
                    else "other"
                ),
                size=info.st_size,
                modified=info.st_mtime,
                created=info.st_ctime,
                name=resolved.name,
                parent=str(resolved.parent),
                extension=resolved.suffix,
            )
        except Exception as error:
            return self._result(
                False,
                "path_info",
                f"Could not inspect path: {error}",
            )

    def create_folder(self, path):
        resolved = self._safe_root_path(
            path,
            allow_missing=True,
        )

        if resolved is None:
            return self._result(
                False,
                "create_folder",
                "Folder path is not approved.",
            )

        try:
            resolved.mkdir(
                parents=True,
                exist_ok=True,
            )

            return self._result(
                True,
                "create_folder",
                "Folder created.",
                path=str(resolved),
            )
        except Exception as error:
            return self._result(
                False,
                "create_folder",
                f"Could not create folder: {error}",
            )

    def read_text_file(self, path, max_bytes=None):
        resolved = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if resolved is None or not resolved.is_file():
            return self._result(
                False,
                "read_text_file",
                "Text file was not found in an approved folder.",
            )

        try:
            limit = (
                self.MAX_FILE_READ_BYTES
                if max_bytes is None
                else max(
                    1,
                    min(
                        self.MAX_FILE_READ_BYTES,
                        int(max_bytes),
                    ),
                )
            )

            size = resolved.stat().st_size

            if size > limit:
                return self._result(
                    False,
                    "read_text_file",
                    "File exceeds the read-size limit.",
                    path=str(resolved),
                    size=size,
                    max_bytes=limit,
                )

            with open(
                resolved,
                "r",
                encoding="utf-8",
                errors="replace",
            ) as handle:
                content = handle.read(limit)

            return self._result(
                True,
                "read_text_file",
                "File read.",
                path=str(resolved),
                content=content,
                size=size,
            )
        except Exception as error:
            return self._result(
                False,
                "read_text_file",
                f"Could not read file: {error}",
            )

    def write_text_file(self, path, content, overwrite=False):
        resolved = self._safe_root_path(
            path,
            allow_missing=True,
        )

        if resolved is None:
            return self._result(
                False,
                "write_text_file",
                "File path is not approved.",
            )

        if resolved.exists() and not overwrite:
            return self._result(
                False,
                "write_text_file",
                "File already exists and overwrite is false.",
            )

        try:
            resolved.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            with open(
                resolved,
                "w",
                encoding="utf-8",
            ) as handle:
                handle.write(str(content))

            return self._result(
                True,
                "write_text_file",
                "Text file written.",
                path=str(resolved),
                bytes=resolved.stat().st_size,
            )
        except Exception as error:
            return self._result(
                False,
                "write_text_file",
                f"Could not write file: {error}",
            )

    def append_text_file(self, path, content):
        resolved = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if resolved is None or not resolved.is_file():
            return self._result(
                False,
                "append_text_file",
                "File was not found.",
            )

        try:
            with open(
                resolved,
                "a",
                encoding="utf-8",
            ) as handle:
                handle.write(str(content))

            return self._result(
                True,
                "append_text_file",
                "Text appended.",
                path=str(resolved),
                bytes=resolved.stat().st_size,
            )
        except Exception as error:
            return self._result(
                False,
                "append_text_file",
                f"Could not append text: {error}",
            )

    def open_local_path(self, path):
        resolved = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if resolved is None:
            return self._result(
                False,
                "open_local_path",
                "Path is outside the approved roots.",
            )

        try:
            os.startfile(str(resolved))

            return self._result(
                True,
                "open_local_path",
                "Path opened.",
                path=str(resolved),
            )
        except Exception as error:
            return self._result(
                False,
                "open_local_path",
                f"Could not open path: {error}",
            )

    def copy_path(self, source, destination, overwrite=False):
        src = self._safe_root_path(
            source,
            allow_missing=False,
        )
        dst = self._safe_root_path(
            destination,
            allow_missing=True,
        )

        if src is None or dst is None:
            return self._result(
                False,
                "copy_path",
                "Source or destination is not approved.",
            )

        if not src.exists():
            return self._result(
                False,
                "copy_path",
                "Source does not exist.",
            )

        if dst.exists() and not overwrite:
            return self._result(
                False,
                "copy_path",
                "Destination already exists.",
            )

        try:
            dst.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            if src.is_dir():
                if dst.exists():
                    _shutil.copytree(
                        src,
                        dst,
                        dirs_exist_ok=True,
                    )
                else:
                    _shutil.copytree(
                        src,
                        dst,
                    )
            else:
                _shutil.copy2(
                    src,
                    dst,
                )

            return self._result(
                True,
                "copy_path",
                "Path copied.",
                source=str(src),
                destination=str(dst),
            )
        except Exception as error:
            return self._result(
                False,
                "copy_path",
                f"Could not copy path: {error}",
            )

    def move_path(self, source, destination, overwrite=False):
        src = self._safe_root_path(
            source,
            allow_missing=False,
        )
        dst = self._safe_root_path(
            destination,
            allow_missing=True,
        )

        if src is None or dst is None:
            return self._result(
                False,
                "move_path",
                "Source or destination is not approved.",
            )

        if not src.exists():
            return self._result(
                False,
                "move_path",
                "Source does not exist.",
            )

        if dst.exists() and not overwrite:
            return self._result(
                False,
                "move_path",
                "Destination already exists.",
            )

        try:
            dst.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            if dst.exists() and overwrite:
                if dst.is_dir():
                    _shutil.rmtree(dst)
                else:
                    dst.unlink()

            _shutil.move(
                str(src),
                str(dst),
            )

            return self._result(
                True,
                "move_path",
                "Path moved.",
                source=str(src),
                destination=str(dst),
            )
        except Exception as error:
            return self._result(
                False,
                "move_path",
                f"Could not move path: {error}",
            )

    def rename_path(self, path, new_name, overwrite=False):
        source = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if source is None:
            return self._result(
                False,
                "rename_path",
                "Source path is not approved.",
            )

        new_name = str(new_name or "").strip()

        if (
            not new_name
            or Path(new_name).name != new_name
            or new_name in {".", ".."}
        ):
            return self._result(
                False,
                "rename_path",
                "New name must be a single file or folder name.",
            )

        destination = source.parent / new_name

        if self._safe_root_path(
            destination,
            allow_missing=True,
        ) is None:
            return self._result(
                False,
                "rename_path",
                "New path would leave the approved root.",
            )

        if destination.exists() and not overwrite:
            return self._result(
                False,
                "rename_path",
                "Destination already exists.",
            )

        try:
            if destination.exists() and overwrite:
                if destination.is_dir():
                    _shutil.rmtree(destination)
                else:
                    destination.unlink()

            source.rename(destination)

            return self._result(
                True,
                "rename_path",
                "Path renamed.",
                old_path=str(source),
                new_path=str(destination),
            )
        except Exception as error:
            return self._result(
                False,
                "rename_path",
                f"Could not rename path: {error}",
            )

    def recycle_path(self, path):
        resolved = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if resolved is None or not resolved.exists():
            return self._result(
                False,
                "recycle_path",
                "Path was not found.",
            )

        try:
            import importlib

            send2trash = importlib.import_module("send2trash").send2trash
        except ImportError:
            return self._result(
                False,
                "recycle_path",
                "send2trash is required for Recycle Bin support.",
                install="python -m pip install send2trash",
            )

        try:
            send2trash(
                str(resolved)
            )

            return self._result(
                True,
                "recycle_path",
                "Path moved to the Windows Recycle Bin.",
                path=str(resolved),
            )
        except Exception as error:
            return self._result(
                False,
                "recycle_path",
                f"Could not recycle path: {error}",
            )

    # ------------------------------------------------------------------
    # FILE SEARCH
    # ------------------------------------------------------------------

    def search_files(
        self,
        query="",
        roots=None,
        extension=None,
        max_results=50,
        recursive=True,
    ):
        query = str(query or "").strip().lower()

        try:
            max_results = max(
                1,
                min(
                    self.MAX_SEARCH_RESULTS,
                    int(max_results),
                ),
            )
        except Exception:
            max_results = 50

        if roots is None:
            root_names = self.allowed_folders.keys()
        elif isinstance(roots, str):
            root_names = [roots]
        else:
            root_names = roots

        extension = str(
            extension or ""
        ).strip().lower()

        if extension and not extension.startswith("."):
            extension = "." + extension

        found = []

        for root_name in root_names:
            root = self._safe_root_path(
                root_name,
                allow_missing=False,
            )

            if root is None:
                continue

            try:
                iterator = (
                    root.rglob("*")
                    if recursive
                    else root.iterdir()
                )

                for path in iterator:
                    if len(found) >= max_results:
                        break

                    try:
                        if (
                            not self._config.get(
                                "file_search_hidden",
                                False,
                            )
                            and path.name.startswith(".")
                        ):
                            continue

                        if extension and (
                            path.suffix.lower() != extension
                        ):
                            continue

                        if path.is_dir():
                            continue

                        if query and (
                            query not in str(path).lower()
                        ):
                            continue

                        found.append(
                            {
                                "name": path.name,
                                "path": str(path),
                                "root": str(root_name),
                                "size": path.stat().st_size,
                                "modified": path.stat().st_mtime,
                            }
                        )
                    except Exception:
                        continue
            except Exception:
                logging.exception(
                    "File search failed in %s",
                    root_name,
                )

            if len(found) >= max_results:
                break

        return self._result(
            True,
            "search_files",
            f"Found {len(found)} files.",
            query=query,
            results=found,
            truncated=len(found) >= max_results,
        )

    def search_text(
        self,
        query,
        roots=None,
        extensions=None,
        max_results=50,
        case_sensitive=False,
    ):
        query = str(query or "")

        if not query:
            return self._result(
                False,
                "search_text",
                "A search query is required.",
            )

        if isinstance(extensions, str):
            extensions = [
                extensions
            ]

        extension_set = set()

        for extension in extensions or []:
            extension = str(extension).lower().strip()

            if not extension.startswith("."):
                extension = "." + extension

            extension_set.add(extension)

        needle = (
            query
            if case_sensitive
            else query.lower()
        )

        try:
            max_results = max(
                1,
                min(
                    self.MAX_SEARCH_RESULTS,
                    int(max_results),
                ),
            )
        except Exception:
            max_results = 50

        if roots is None:
            root_names = self.allowed_folders.keys()
        elif isinstance(roots, str):
            root_names = [roots]
        else:
            root_names = roots

        matches = []

        for root_name in root_names:
            root = self._safe_root_path(
                root_name,
                allow_missing=False,
            )

            if root is None:
                continue

            try:
                for path in root.rglob("*"):
                    if len(matches) >= max_results:
                        break

                    try:
                        if not path.is_file():
                            continue

                        if extension_set and (
                            path.suffix.lower()
                            not in extension_set
                        ):
                            continue

                        if not self._is_text_extension(path):
                            continue

                        if (
                            path.stat().st_size
                            > self.MAX_TEXT_SEARCH_BYTES
                        ):
                            continue

                        with open(
                            path,
                            "r",
                            encoding="utf-8",
                            errors="replace",
                        ) as handle:
                            for line_number, line in enumerate(
                                handle,
                                start=1,
                            ):
                                haystack = (
                                    line
                                    if case_sensitive
                                    else line.lower()
                                )

                                if needle in haystack:
                                    matches.append(
                                        {
                                            "path": str(path),
                                            "root": str(root_name),
                                            "line": line_number,
                                            "text": line.rstrip(),
                                        }
                                    )

                                    if len(matches) >= max_results:
                                        break
                    except Exception:
                        continue
            except Exception:
                continue

            if len(matches) >= max_results:
                break

        return self._result(
            True,
            "search_text",
            f"Found {len(matches)} matches.",
            query=query,
            matches=matches,
            truncated=len(matches) >= max_results,
        )

    def _is_text_extension(self, path):
        return path.suffix.lower() in {
            ".txt", ".md", ".markdown", ".py", ".js", ".ts",
            ".tsx", ".jsx", ".java", ".c", ".h", ".cpp",
            ".hpp", ".cs", ".json", ".xml", ".yaml", ".yml",
            ".toml", ".ini", ".cfg", ".conf", ".html", ".htm",
            ".css", ".scss", ".sql", ".csv", ".log", ".bat",
            ".cmd", ".ps1", ".sh", ".properties",
        }

    def recent_files(self, roots=None, hours=24, max_results=50):
        try:
            hours = max(
                0.1,
                min(24 * 365, float(hours)),
            )
        except Exception:
            hours = 24.0

        try:
            max_results = max(
                1,
                min(250, int(max_results)),
            )
        except Exception:
            max_results = 50

        cutoff = time.time() - hours * 3600
        files = []

        if roots is None:
            root_names = self.allowed_folders.keys()
        elif isinstance(roots, str):
            root_names = [roots]
        else:
            root_names = roots

        for root_name in root_names:
            root = self._safe_root_path(
                root_name,
                allow_missing=False,
            )

            if root is None:
                continue

            try:
                for path in root.rglob("*"):
                    try:
                        if not path.is_file():
                            continue

                        modified = path.stat().st_mtime

                        if modified < cutoff:
                            continue

                        files.append(
                            {
                                "name": path.name,
                                "path": str(path),
                                "modified": modified,
                                "size": path.stat().st_size,
                            }
                        )
                    except Exception:
                        continue
            except Exception:
                continue

        files.sort(
            key=lambda item: item["modified"],
            reverse=True,
        )

        return self._result(
            True,
            "recent_files",
            f"Found {min(len(files), max_results)} recent files.",
            files=files[:max_results],
            hours=hours,
        )

    def duplicate_file(self, path, count=1):
        source = self._safe_root_path(
            path,
            allow_missing=False,
        )

        if source is None or not source.is_file():
            return self._result(
                False,
                "duplicate_file",
                "Source file was not found.",
            )

        try:
            count = max(
                1,
                min(25, int(count)),
            )
        except Exception:
            count = 1

        created = []

        for number in range(1, count + 1):
            destination = source.with_name(
                f"{source.stem} copy {number}{source.suffix}"
            )

            while destination.exists():
                number += 1
                destination = source.with_name(
                    f"{source.stem} copy {number}{source.suffix}"
                )

            _shutil.copy2(
                source,
                destination,
            )

            created.append(
                str(destination)
            )

        return self._result(
            True,
            "duplicate_file",
            "File duplicated.",
            source=str(source),
            created=created,
        )

    def zip_paths(self, paths, destination):
        if isinstance(paths, str):
            paths = [paths]

        destination = self._safe_root_path(
            destination,
            allow_missing=True,
        )

        if destination is None:
            return self._result(
                False,
                "zip_paths",
                "Archive destination is not approved.",
            )

        if destination.suffix.lower() != ".zip":
            destination = destination.with_suffix(".zip")

        resolved = []

        for item in paths or []:
            path = self._safe_root_path(
                item,
                allow_missing=False,
            )

            if path is None or not path.exists():
                return self._result(
                    False,
                    "zip_paths",
                    f"Invalid source path: {item}",
                )

            resolved.append(path)

        try:
            destination.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            with _zipfile.ZipFile(
                destination,
                "w",
                compression=_zipfile.ZIP_DEFLATED,
            ) as archive:
                for source in resolved:
                    if source.is_file():
                        archive.write(
                            source,
                            arcname=source.name,
                        )
                    else:
                        for child in source.rglob("*"):
                            if child.is_file():
                                archive.write(
                                    child,
                                    arcname=str(
                                        Path(source.name)
                                        / child.relative_to(source)
                                    ),
                                )

            return self._result(
                True,
                "zip_paths",
                "Zip archive created.",
                destination=str(destination),
            )
        except Exception as error:
            return self._result(
                False,
                "zip_paths",
                f"Could not create archive: {error}",
            )

    def unzip_archive(self, archive_path, destination=None):
        archive = self._safe_root_path(
            archive_path,
            allow_missing=False,
        )

        if archive is None or not archive.is_file():
            return self._result(
                False,
                "unzip_archive",
                "Archive was not found.",
            )

        if destination:
            destination = self._safe_root_path(
                destination,
                allow_missing=True,
            )
        else:
            destination = archive.with_suffix("")

        if destination is None:
            return self._result(
                False,
                "unzip_archive",
                "Destination is not approved.",
            )

        try:
            destination.mkdir(
                parents=True,
                exist_ok=True,
            )

            with _zipfile.ZipFile(
                archive,
                "r",
            ) as zip_file:
                unsafe = []

                for name in zip_file.namelist():
                    candidate = (
                        destination / name
                    ).resolve()

                    try:
                        candidate.relative_to(
                            destination.resolve()
                        )
                    except Exception:
                        unsafe.append(name)

                if unsafe:
                    return self._result(
                        False,
                        "unzip_archive",
                        "Archive contains unsafe paths.",
                        unsafe_members=unsafe[:20],
                    )

                zip_file.extractall(
                    destination
                )

            return self._result(
                True,
                "unzip_archive",
                "Archive extracted.",
                destination=str(destination),
            )
        except Exception as error:
            return self._result(
                False,
                "unzip_archive",
                f"Could not extract archive: {error}",
            )

    # ------------------------------------------------------------------
    # PROCESS MANAGEMENT
    # ------------------------------------------------------------------

    def list_processes(self, query="", max_results=100):
        if psutil is None:
            return self._result(
                False,
                "list_processes",
                "psutil is required.",
                install="python -m pip install psutil",
            )

        query = str(query or "").strip().lower()

        try:
            max_results = max(
                1,
                min(500, int(max_results)),
            )
        except Exception:
            max_results = 100

        rows = []

        for process in psutil.process_iter(
            [
                "pid",
                "name",
                "status",
                "username",
                "create_time",
            ]
        ):
            try:
                info = process.info
                name = str(
                    info.get("name") or ""
                )

                if query and query not in name.lower():
                    continue

                rows.append(
                    {
                        "pid": info.get("pid"),
                        "name": name,
                        "status": info.get("status"),
                        "username": info.get("username"),
                        "create_time": info.get("create_time"),
                    }
                )
            except Exception:
                continue

            if len(rows) >= max_results:
                break

        rows.sort(
            key=lambda item: item["name"].lower()
        )

        return self._result(
            True,
            "list_processes",
            f"Returned {len(rows)} processes.",
            processes=rows,
        )

    def process_info(self, query):
        if psutil is None:
            return self._result(
                False,
                "process_info",
                "psutil is required.",
            )

        query = str(query or "").strip().lower()

        if not query:
            return self._result(
                False,
                "process_info",
                "A process name or PID is required.",
            )

        try:
            pid_filter = int(query)
        except Exception:
            pid_filter = None

        rows = []

        for process in psutil.process_iter(
            [
                "pid",
                "name",
                "status",
                "username",
                "cpu_percent",
                "memory_info",
            ]
        ):
            try:
                info = process.info

                if pid_filter is not None:
                    if info.get("pid") != pid_filter:
                        continue
                elif str(
                    info.get("name") or ""
                ).lower() != query:
                    continue

                memory = info.get(
                    "memory_info"
                )

                rows.append(
                    {
                        "pid": info.get("pid"),
                        "name": info.get("name"),
                        "status": info.get("status"),
                        "username": info.get("username"),
                        "cpu_percent": info.get("cpu_percent"),
                        "memory_bytes": (
                            memory.rss
                            if memory
                            else None
                        ),
                    }
                )
            except Exception:
                continue

        return self._result(
            True,
            "process_info",
            f"Found {len(rows)} processes.",
            processes=rows,
        )

    def is_process_running(self, query):
        if psutil is None:
            return self._result(
                False,
                "is_process_running",
                "psutil is required.",
            )

        query = str(query or "").strip().lower()
        rows = []

        for process in psutil.process_iter(
            ["pid", "name"]
        ):
            try:
                name = str(
                    process.info.get("name") or ""
                )

                if query in name.lower():
                    rows.append(
                        {
                            "pid": process.info.get("pid"),
                            "name": name,
                        }
                    )
            except Exception:
                continue

        return self._result(
            True,
            "is_process_running",
            (
                "Matching process is running."
                if rows
                else "No matching process is running."
            ),
            running=bool(rows),
            matches=rows,
        )

    def close_process(self, process_name):
        if psutil is None:
            return self._result(
                False,
                "close_process",
                "psutil is required.",
            )

        requested = self._process_aliases.get(
            str(process_name or "").strip().lower(),
            str(process_name or "").strip().lower(),
        )

        if requested not in self._safe_processes:
            return self._result(
                False,
                "close_process",
                "Process is not on the safe close allowlist.",
                process=requested,
                allowed=sorted(self._safe_processes),
            )

        closed = []

        for process in psutil.process_iter(
            ["pid", "name"]
        ):
            try:
                name = str(
                    process.info.get("name") or ""
                ).lower()

                if name != requested.lower():
                    continue

                process.terminate()

                try:
                    process.wait(
                        timeout=3
                    )
                except Exception:
                    process.kill()

                closed.append(
                    process.info.get("pid")
                )
            except Exception:
                continue

        return self._result(
            True,
            "close_process",
            (
                "Matching safe processes were closed."
                if closed
                else "No matching process was running."
            ),
            process=requested,
            closed_pids=closed,
        )

    def top_cpu_processes(self, limit=10):
        if psutil is None:
            return self._result(
                False,
                "top_cpu_processes",
                "psutil is required.",
            )

        try:
            limit = max(
                1,
                min(50, int(limit)),
            )
        except Exception:
            limit = 10

        rows = []

        for process in psutil.process_iter(
            ["pid", "name", "cpu_percent"]
        ):
            try:
                rows.append(
                    {
                        "pid": process.info.get("pid"),
                        "name": process.info.get("name"),
                        "cpu_percent": process.info.get("cpu_percent"),
                    }
                )
            except Exception:
                continue

        rows.sort(
            key=lambda row: float(
                row.get("cpu_percent") or 0
            ),
            reverse=True,
        )

        return self._result(
            True,
            "top_cpu_processes",
            "Top CPU processes collected.",
            processes=rows[:limit],
        )

    def top_memory_processes(self, limit=10):
        if psutil is None:
            return self._result(
                False,
                "top_memory_processes",
                "psutil is required.",
            )

        try:
            limit = max(
                1,
                min(50, int(limit)),
            )
        except Exception:
            limit = 10

        rows = []

        for process in psutil.process_iter(
            ["pid", "name", "memory_info"]
        ):
            try:
                memory = process.info.get(
                    "memory_info"
                )

                rows.append(
                    {
                        "pid": process.info.get("pid"),
                        "name": process.info.get("name"),
                        "memory_bytes": (
                            memory.rss
                            if memory
                            else 0
                        ),
                    }
                )
            except Exception:
                continue

        rows.sort(
            key=lambda row: row["memory_bytes"],
            reverse=True,
        )

        return self._result(
            True,
            "top_memory_processes",
            "Top memory processes collected.",
            processes=rows[:limit],
        )

    # ------------------------------------------------------------------
    # WINDOW CONTROL & AUTOMATION
    # ------------------------------------------------------------------

    def _enumerate_windows(self):
        if _win32gui is not None:
            windows = []

            def callback(hwnd, _):
                try:
                    if not _win32gui.IsWindowVisible(hwnd):
                        return

                    title = _win32gui.GetWindowText(
                        hwnd
                    ).strip()

                    if not title:
                        return

                    left, top, right, bottom = (
                        _win32gui.GetWindowRect(hwnd)
                    )

                    _, pid = _win32gui.GetWindowThreadProcessId(
                        hwnd
                    )

                    process_name = None

                    if psutil is not None:
                        try:
                            process_name = psutil.Process(
                                pid
                            ).name()
                        except Exception:
                            pass

                    windows.append(
                        {
                            "hwnd": int(hwnd),
                            "title": title,
                            "pid": int(pid),
                            "process": process_name,
                            "left": left,
                            "top": top,
                            "right": right,
                            "bottom": bottom,
                            "width": right - left,
                            "height": bottom - top,
                        }
                    )
                except Exception:
                    pass

            try:
                _win32gui.EnumWindows(
                    callback,
                    None,
                )
                return windows
            except Exception:
                pass

        user32 = ctypes.windll.user32
        windows = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_bool,
            ctypes.wintypes.HWND,
            ctypes.wintypes.LPARAM,
        )

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True

                length = user32.GetWindowTextLengthW(
                    hwnd
                )

                if length <= 0:
                    return True

                buffer = ctypes.create_unicode_buffer(
                    length + 1
                )
                user32.GetWindowTextW(
                    hwnd,
                    buffer,
                    length + 1,
                )

                title = buffer.value.strip()

                if not title:
                    return True

                rect = ctypes.wintypes.RECT()
                user32.GetWindowRect(
                    hwnd,
                    ctypes.byref(rect),
                )

                windows.append(
                    {
                        "hwnd": int(hwnd),
                        "title": title,
                        "pid": None,
                        "process": None,
                        "left": rect.left,
                        "top": rect.top,
                        "right": rect.right,
                        "bottom": rect.bottom,
                        "width": rect.right - rect.left,
                        "height": rect.bottom - rect.top,
                    }
                )

                return True
            except Exception:
                return True

        user32.EnumWindows(
            WNDENUMPROC(callback),
            0,
        )

        return windows

    def list_windows(self, query=""):
        query = str(query or "").strip().lower()

        windows = self._enumerate_windows()

        if query:
            windows = [
                item
                for item in windows
                if query in item["title"].lower()
                or query in str(
                    item.get("process") or ""
                ).lower()
            ]

        return self._result(
            True,
            "list_windows",
            f"Found {len(windows)} windows.",
            windows=windows,
        )

    def _find_window(self, query):
        query = str(query or "").strip().lower()

        if not query:
            return None

        windows = self._enumerate_windows()

        for item in windows:
            if item["title"].lower() == query:
                return item

        for item in windows:
            if query in item["title"].lower():
                return item

        for item in windows:
            if query in str(
                item.get("process") or ""
            ).lower():
                return item

        return None

    def focus_window(self, query):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "focus_window",
                "No matching window was found.",
            )

        try:
            user32 = ctypes.windll.user32

            if user32.IsIconic(found["hwnd"]):
                user32.ShowWindow(
                    found["hwnd"],
                    9,
                )

            user32.SetForegroundWindow(
                found["hwnd"]
            )

            return self._result(
                True,
                "focus_window",
                f"Focused {found['title']}.",
                window=found,
            )
        except Exception as error:
            return self._result(
                False,
                "focus_window",
                f"Could not focus window: {error}",
            )

    def move_resize_window(
        self,
        query,
        left=None,
        top=None,
        width=None,
        height=None,
    ):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "move_resize_window",
                "No matching window was found.",
            )

        try:
            user32 = ctypes.windll.user32

            left = found["left"] if left is None else int(left)
            top = found["top"] if top is None else int(top)
            width = found["width"] if width is None else max(100, int(width))
            height = found["height"] if height is None else max(100, int(height))

            user32.SetWindowPos(
                found["hwnd"],
                0,
                left,
                top,
                width,
                height,
                0x0040,
            )

            return self._result(
                True,
                "move_resize_window",
                "Window moved or resized.",
                title=found["title"],
                left=left,
                top=top,
                width=width,
                height=height,
            )
        except Exception as error:
            return self._result(
                False,
                "move_resize_window",
                f"Could not update window: {error}",
            )

    def set_window_topmost(self, query, topmost=True):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "set_window_topmost",
                "No matching window was found.",
            )

        try:
            user32 = ctypes.windll.user32

            user32.SetWindowPos(
                found["hwnd"],
                -1 if topmost else -2,
                0,
                0,
                0,
                0,
                0x0001 | 0x0002 | 0x0040,
            )

            return self._result(
                True,
                "set_window_topmost",
                "Window topmost state updated.",
                title=found["title"],
                topmost=bool(topmost),
            )
        except Exception as error:
            return self._result(
                False,
                "set_window_topmost",
                f"Could not update topmost state: {error}",
            )

    def minimize_window_by_title(self, query):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "minimize_window_by_title",
                "Window not found.",
            )

        ctypes.windll.user32.ShowWindow(
            found["hwnd"],
            6,
        )

        return self._result(
            True,
            "minimize_window_by_title",
            "Window minimized.",
        )

    def maximize_window_by_title(self, query):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "maximize_window_by_title",
                "Window not found.",
            )

        ctypes.windll.user32.ShowWindow(
            found["hwnd"],
            3,
        )

        return self._result(
            True,
            "maximize_window_by_title",
            "Window maximized.",
        )

    def restore_window_by_title(self, query):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "restore_window_by_title",
                "Window not found.",
            )

        ctypes.windll.user32.ShowWindow(
            found["hwnd"],
            9,
        )

        return self._result(
            True,
            "restore_window_by_title",
            "Window restored.",
        )

    def close_window_by_title(self, query):
        found = self._find_window(query)

        if found is None:
            return self._result(
                False,
                "close_window_by_title",
                "Window not found.",
            )

        ctypes.windll.user32.PostMessageW(
            found["hwnd"],
            0x0010,
            0,
            0,
        )

        return self._result(
            True,
            "close_window_by_title",
            "Window close request sent.",
        )

    # ------------------------------------------------------------------
    # BATCH & MACRO AUTOMATION
    # ------------------------------------------------------------------

    def run_batch(self, steps):
        if not isinstance(steps, list):
            return self._result(False, "run_batch", "Steps must be a list of commands.")

        risky_steps = [
            index for index, step in enumerate(steps, start=1)
            if isinstance(step, dict) and step.get("action") in self.FEATURE_RISKY_ACTIONS
        ]
        if risky_steps and not getattr(self, "_batch_approval_active", False):
            return self._result(
                False,
                "run_batch",
                "This batch includes high-impact actions. Preview it, then execute with the confirmation token.",
                risky_steps=risky_steps,
            )

        if len(steps) > self.MAX_BATCH_STEPS:
            return self._result(
                False,
                "run_batch",
                f"Batch exceeds maximum allowed steps ({self.MAX_BATCH_STEPS})."
            )

        results = []
        for index, step in enumerate(steps, start=1):
            if not isinstance(step, dict):
                continue

            action = step.get("action")
            target = step.get("target")
            value = step.get("value")

            res = self.execute(action, target, value)
            results.append({"step": index, "action": action, "result": res})

            if not res.get("success") and step.get("stop_on_error", True):
                return self._result(
                    False,
                    "run_batch",
                    f"Batch stopped at step {index} due to error.",
                    completed_steps=index - 1,
                    results=results
                )

            wait = step.get("wait", self._config.get("automation_default_wait", 0.04))
            if wait > 0:
                time.sleep(min(5.0, max(0.0, float(wait))))

        return self._result(
            True,
            "run_batch",
            f"Successfully executed {len(results)} steps.",
            results=results
        )

    def start_macro_recording(self, name, include_text=False):
        (Path(self._feature_agent_dir) / "macros").mkdir(parents=True, exist_ok=True)
        with self._agent_lock:
            self._macro_recording = True
            self._macro_name = self._slug(name, "macro")
            self._macro_steps = []
            self._macro_options["include_text"] = bool(include_text)

        return self._result(
            True,
            "start_macro_recording",
            f"Recording macro '{self._macro_name}'.",
            macro=self._macro_name
        )

    def stop_macro_recording(self):
        with self._agent_lock:
            if not self._macro_recording:
                return self._result(False, "stop_macro_recording", "No macro recording in progress.")

            self._macro_recording = False
            macro_name = self._macro_name
            steps = list(self._macro_steps)

            if not steps:
                self._macro_name = None
                self._macro_steps = []
                return self._result(
                    False,
                    "stop_macro_recording",
                    "No successful, safe bridge actions were captured; the macro was not saved.",
                )

            path = self._json_file_path(Path(self._feature_agent_dir) / "macros", macro_name)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump({
                        "name": macro_name,
                        "created_at": self._now_iso(),
                        "steps": steps
                    }, handle, indent=2)
            except Exception as error:
                return self._result(False, "stop_macro_recording", f"Failed to save macro: {error}")

        return self._result(
            True,
            "stop_macro_recording",
            f"Macro '{macro_name}' saved with {len(steps)} steps.",
            macro=macro_name,
            steps_count=len(steps)
        )

    def play_macro(self, name):
        path = self._json_file_path(Path(self._feature_agent_dir) / "macros", name)
        if not path.exists():
            return self._result(False, "play_macro", f"Macro '{name}' was not found.")

        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            steps = data.get("steps", [])
            return self.run_batch(steps)
        except Exception as error:
            return self._result(False, "play_macro", f"Could not load macro: {error}")


# ============================================================================
# MAIN APPLICATION ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    agent = ArachneComputerAgent()

    if os.path.exists(HTML_FILE):
        if webview is None:
            print("webview is not installed. Running headlessly. Install it with: python -m pip install pywebview")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                print("Arachne service stopped.")
        else:
            window = webview.create_window(
                "Arachne",
                HTML_FILE,
                js_api=agent,
                width=1180,
                height=700,
                resizable=True
            )
            window.events.closed += agent.close_city_intelligence
            window.events.closed += agent.stop_desktop_control
            agent.start_city_intelligence()

            if os.path.exists(OVERLAY_FILE):
                overlay_window = webview.create_window(
                    "Arachne Overlay",
                    OVERLAY_FILE,
                    js_api=agent,
                    width=320,
                    height=80,
                    frameless=True,
                    on_top=True,
                    resizable=False
                )

            webview.start()
    else:
        print("Arachne HTML interface not found. Running headlessly...")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("Arachne service stopped.")