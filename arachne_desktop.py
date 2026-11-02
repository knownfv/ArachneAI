"""Permission-gated Windows desktop actions for Arachne's screen agent."""

import base64
import ctypes
import hashlib
import io
import re
import threading
import time


_CONSEQUENTIAL_TEXT = re.compile(
    r"\b(delete|remove|send|submit|purchase|buy|checkout|pay|transfer|publish|"
    r"post|share|invite|confirm|place order|cancel subscription|cancel account|"
    r"shutdown|restart|format|overwrite|reset|install|uninstall|log out|sign out)\b",
    re.IGNORECASE,
)
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


class DesktopController:
    MAX_TASK_SECONDS = 300
    MAX_TEXT_LENGTH = 500
    MAX_SCROLL_STEPS = 20

    def __init__(
        self,
        input_driver=None,
        screenshot_provider=None,
        uia_factory=None,
        windows_provider=None,
        screen_bounds_provider=None,
    ):
        self._input = input_driver if input_driver is not None else self._load_input_driver()
        self._screenshot_provider = screenshot_provider
        self._uia_factory = uia_factory
        self._windows_provider = windows_provider
        self._screen_bounds_provider = screen_bounds_provider
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._enabled = False
        self._active = False
        self._deadline = None
        self._goal = ""

    @staticmethod
    def _load_input_driver():
        try:
            import pyautogui
        except ImportError:
            return None
        return pyautogui

    def status(self):
        with self._lock:
            return {
                "success": True,
                "enabled": self._enabled,
                "running": self._active and not self._stop_event.is_set(),
                "message": "Desktop control is enabled for this session."
                if self._enabled
                else "Desktop control is disabled.",
            }

    def set_enabled(self, enabled, confirmed=False):
        if not enabled:
            self.stop()
            return self.status()
        if not confirmed:
            return {
                "success": False,
                "enabled": False,
                "message": "Explicit confirmation is required to enable desktop control.",
            }
        if self._input is None:
            return {
                "success": False,
                "enabled": False,
                "message": "Desktop control requires PyAutoGUI. Install it with: python -m pip install pyautogui",
            }
        with self._lock:
            self._stop_event.clear()
            self._enabled = True
        return self.status()

    def begin_task(self, goal):
        with self._lock:
            if not self._enabled:
                return {"success": False, "message": "Enable desktop control in Settings before asking Arachne to operate the computer."}
            if self._active:
                return {"success": False, "message": "A desktop-control task is already running."}
            if self._input is None:
                return {"success": False, "message": "PyAutoGUI is unavailable; desktop control cannot start."}
            self._stop_event.clear()
            self._active = True
            self._deadline = time.monotonic() + self.MAX_TASK_SECONDS
            self._goal = str(goal or "").strip()[:2000]
        return {"success": True, "message": "Desktop-control task started."}

    def end_task(self):
        with self._lock:
            self._active = False
            self._deadline = None
            self._goal = ""
        return self.status()

    def stop(self):
        self._stop_event.set()
        with self._lock:
            self._enabled = False
            self._active = False
            self._deadline = None
            self._goal = ""
        return {
            "success": True,
            "enabled": False,
            "running": False,
            "message": "Desktop control stopped and disabled.",
        }

    def close(self, *args):
        self.stop()

    def _ensure_active(self):
        with self._lock:
            if self._stop_event.is_set():
                raise RuntimeError("Desktop control was stopped.")
            if not self._enabled or not self._active:
                raise RuntimeError("A confirmed desktop-control task is not active.")
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self.stop()
                raise RuntimeError("Desktop-control task timed out and was stopped.")

    @staticmethod
    def confirmation_reason(payload):
        action = str(payload.get("action") or "").strip().lower()
        description = " ".join(
            str(payload.get(key) or "")
            for key in ("target", "name", "label", "reason", "window_title")
        )
        key = str(payload.get("key") or "").strip().lower()
        keys = payload.get("keys") or []
        if not isinstance(keys, (list, tuple)):
            keys = []
        hotkey = tuple(str(item).strip().lower() for item in keys)

        if action in {"click", "double_click", "right_click", "uia_click"} and not description.strip():
            return "Arachne could not identify the control it intends to click."
        if action == "press" and key in {"delete", "backspace"}:
            return "Arachne wants to delete or remove content."
        if action == "press" and key == "enter" and not description.strip():
            return "Arachne wants to press Enter in an unidentified control."
        if action == "hotkey" and hotkey in {
            ("ctrl", "x"),
            ("ctrl", "w"),
            ("alt", "f4"),
            ("ctrl", "enter"),
        }:
            return "Arachne wants to cut content, close a window, or submit a form."
        if _CONSEQUENTIAL_TEXT.search(description):
            return "Arachne identified a potentially consequential control or task."
        return ""

    def screenshot(self):
        try:
            self._ensure_active()
            capture = self._encode_screenshot()
            if capture.get("success"):
                self._ensure_active()
            return capture
        except Exception as error:
            return {"success": False, "action": "desktop.screenshot", "message": str(error)}

    def capture_authorized_screenshot(self):
        try:
            with self._lock:
                if not self._enabled or self._stop_event.is_set():
                    raise RuntimeError("Enable desktop control before sharing a screen image with the vision service.")
            capture = self._encode_screenshot()
            with self._lock:
                if capture.get("success") and (not self._enabled or self._stop_event.is_set()):
                    raise RuntimeError("Desktop control was stopped before the screen image could be shared.")
            return capture
        except Exception as error:
            return {"success": False, "action": "desktop.screenshot", "message": str(error)}

    def _encode_screenshot(self):
        try:
            image = self._capture()
            max_width = 1600
            if image.width > max_width:
                ratio = max_width / float(image.width)
                image = image.resize((max_width, max(1, int(image.height * ratio))))
            image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=78, optimize=True)
            return {
                "success": True,
                "action": "desktop.screenshot",
                "mime_type": "image/jpeg",
                "image_base64": base64.b64encode(output.getvalue()).decode("ascii"),
                "width": image.width,
                "height": image.height,
                "saved": False,
            }
        except Exception as error:
            return {"success": False, "action": "desktop.screenshot", "message": str(error)}

    def get_windows(self, query=""):
        try:
            self._ensure_active()
            needle = str(query or "").strip().casefold()
            windows = self._enumerate_windows()
            if needle:
                windows = [
                    item
                    for item in windows
                    if needle in item["title"].casefold()
                    or needle in str(item.get("process") or "").casefold()
                ]
            return {"success": True, "action": "desktop.get_windows", "windows": windows[:50]}
        except Exception as error:
            return {"success": False, "action": "desktop.get_windows", "message": str(error)}

    def _uia_desktop(self):
        if self._uia_factory:
            return self._uia_factory()
        from pywinauto import Desktop
        return Desktop(backend="uia")

    def _enumerate_windows(self):
        if self._windows_provider:
            return self._windows_provider()
        try:
            desktop = self._uia_desktop()
            windows = []
            for window in desktop.windows():
                try:
                    if not window.is_visible():
                        continue
                    rectangle = window.rectangle()
                    title = window.window_text().strip()
                    if not title:
                        continue
                    info = window.element_info
                    windows.append({
                        "title": title,
                        "process_id": int(getattr(info, "process_id", 0) or 0),
                        "control_type": str(getattr(info, "control_type", "") or ""),
                        "left": int(rectangle.left),
                        "top": int(rectangle.top),
                        "right": int(rectangle.right),
                        "bottom": int(rectangle.bottom),
                    })
                except Exception:
                    continue
            return windows
        except ImportError:
            return self._enumerate_win32_windows()
        except Exception as error:
            try:
                return self._enumerate_win32_windows()
            except Exception as fallback_error:
                raise RuntimeError(
                    f"UI Automation window discovery failed ({error}); Win32 fallback failed ({fallback_error})."
                ) from error

    @staticmethod
    def _enumerate_win32_windows():
        try:
            import win32gui
            import win32process
        except ImportError as error:
            raise RuntimeError("Window discovery requires pywinauto or pywin32.") from error

        windows = []

        def append_window(handle, _):
            if not win32gui.IsWindowVisible(handle):
                return
            title = win32gui.GetWindowText(handle).strip()
            if not title:
                return
            left, top, right, bottom = win32gui.GetWindowRect(handle)
            _, process_id = win32process.GetWindowThreadProcessId(handle)
            windows.append({
                "title": title,
                "process_id": int(process_id),
                "left": left,
                "top": top,
                "right": right,
                "bottom": bottom,
            })

        win32gui.EnumWindows(append_window, None)
        return windows

    def _find_window(self, title):
        needle = str(title or "").strip().casefold()
        if not needle:
            raise ValueError("A window title is required.")
        matches = [
            window for window in self._enumerate_windows()
            if needle in window["title"].casefold()
        ]
        if not matches:
            raise LookupError(f"No visible window matched '{title}'.")
        return matches[0]

    def focus_window(self, title):
        try:
            self._ensure_active()
            match = self._find_window(title)
            try:
                window = self._uia_desktop().window(title=match["title"])
                window.set_focus()
            except Exception:
                import win32gui
                import win32con
                handle = win32gui.FindWindow(None, match["title"])
                if not handle:
                    raise LookupError("The matched window is no longer available.")
                if win32gui.IsIconic(handle):
                    win32gui.ShowWindow(handle, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(handle)
            return {
                "success": True,
                "action": "desktop.focus_window",
                "message": "Window focus requested; verify the active window on the next observation.",
                "window": match,
                "verification": "pending_observation",
            }
        except Exception as error:
            return {"success": False, "action": "desktop.focus_window", "message": str(error)}

    def _uia_element(self, payload):
        title = str(payload.get("window_title") or "").strip()
        if not title:
            raise ValueError("UI Automation actions require a window_title.")
        desktop = self._uia_desktop()
        window = desktop.window(title_re=f".*{re.escape(title)}.*")
        window.wait("visible", timeout=3)
        criteria = {}
        automation_id = str(payload.get("automation_id") or "").strip()
        name = str(payload.get("name") or payload.get("target") or "").strip()
        control_type = str(payload.get("control_type") or "").strip()
        if automation_id:
            criteria["auto_id"] = automation_id
        if name:
            criteria["title"] = name
        if control_type:
            criteria["control_type"] = control_type
        if not automation_id and not name:
            raise ValueError("UI Automation requires a specific name or automation_id.")
        element = window.child_window(**criteria).wrapper_object()
        if not element.is_visible() or not element.is_enabled():
            raise RuntimeError("The requested UI Automation control is not visible and enabled.")
        return window, element

    def _screen(self):
        return self._capture()

    def _capture(self):
        if self._screenshot_provider:
            return self._screenshot_provider()
        from PIL import ImageGrab
        return ImageGrab.grab(all_screens=True)

    def _screen_digest(self, x=None, y=None):
        image = self._screen()
        if x is not None and y is not None:
            try:
                if 0 <= x < image.width and 0 <= y < image.height:
                    image = image.crop((
                        max(0, x - 180),
                        max(0, y - 180),
                        min(image.width, x + 180),
                        min(image.height, y + 180),
                    ))
            except AttributeError:
                pass
        return hashlib.sha256(image.tobytes()).digest()

    def _coordinates(self, payload, allow_window_center=False):
        if payload.get("x") is None or payload.get("y") is None:
            if allow_window_center and payload.get("window_title"):
                window = self._find_window(payload["window_title"])
                return (
                    int((window["left"] + window["right"]) / 2),
                    int((window["top"] + window["bottom"]) / 2),
                )
            raise ValueError("Screen coordinates are required.")
        nx = max(0.0, min(1000.0, float(payload["x"])))
        ny = max(0.0, min(1000.0, float(payload["y"])))
        left, top, width, height = self._screen_bounds()
        return (
            left + int((nx / 1000.0) * max(1, width - 1)),
            top + int((ny / 1000.0) * max(1, height - 1)),
        )

    def _screen_bounds(self):
        if self._screen_bounds_provider:
            return self._screen_bounds_provider()
        width, height = self._input.size()
        left, top = 0, 0
        try:
            user32 = ctypes.windll.user32
            left = int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
            top = int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
            width = int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
            height = int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
            if width <= 0 or height <= 0:
                raise OSError("Windows returned invalid virtual-screen dimensions.")
        except (AttributeError, OSError):
            width, height = self._input.size()
            left, top = 0, 0
        return left, top, width, height

    def execute(self, payload, approved=False):
        payload = payload if isinstance(payload, dict) else {}
        try:
            self._ensure_active()
            action = str(payload.get("action") or "").strip().lower()
            if action.startswith("desktop."):
                action = action.split(".", 1)[1]
            action = {"type": "type_text"}.get(action, action)
            if action in {"uia_click", "uia_double_click"}:
                confirmation_action = "uia_click" if action == "uia_click" else "double_click"
            else:
                confirmation_action = action
            confirmation_payload = dict(payload)
            confirmation_payload["action"] = confirmation_action
            confirmation_reason = self.confirmation_reason(confirmation_payload)
            if confirmation_reason and not approved:
                return {
                    "success": False,
                    "confirmation_required": True,
                    "action": action,
                    "message": confirmation_reason + " Confirm before Arachne continues.",
                }

            if action == "screenshot":
                return self.screenshot()
            if action in {"move", "click", "double_click", "right_click", "scroll"}:
                return self._execute_pointer_action(action, payload)
            if action in {"type", "type_text"}:
                return self._execute_type(payload)
            if action == "press":
                return self._execute_press(payload)
            if action == "hotkey":
                return self._execute_hotkey(payload)
            if action == "uia_click":
                return self._execute_uia_click(payload, double=False)
            if action == "uia_double_click":
                return self._execute_uia_click(payload, double=True)
            if action == "focus_window":
                return self.focus_window(payload.get("window_title") or payload.get("target"))
            if action == "get_windows":
                return self.get_windows(payload.get("query"))
            if action == "wait":
                seconds = max(0.1, min(3.0, float(payload.get("seconds", 0.5))))
                if self._stop_event.wait(seconds):
                    raise RuntimeError("Desktop control was stopped.")
                self._ensure_active()
                return {"success": True, "action": action, "message": "Wait completed."}
            return {"success": False, "action": action, "message": "That desktop action is not supported."}
        except Exception as error:
            fail_safe_exception = getattr(self._input, "FailSafeException", ())
            if fail_safe_exception and isinstance(error, fail_safe_exception):
                self.stop()
            return {"success": False, "action": str(payload.get("action") or ""), "message": str(error)}

    def _execute_pointer_action(self, action, payload):
        if action in {"scroll", "move", "click", "double_click", "right_click"}:
            has_uia_target = any(
                payload.get(key)
                for key in ("automation_id", "name", "target", "control_type")
            )
            if action == "scroll" and has_uia_target:
                _, element = self._uia_element(payload)
                rectangle = element.rectangle()
                x = int((rectangle.left + rectangle.right) / 2)
                y = int((rectangle.top + rectangle.bottom) / 2)
            else:
                x, y = self._coordinates(payload, allow_window_center=action == "scroll")

        self._ensure_active()
        if action == "move":
            duration = max(0.0, min(0.6, float(payload.get("duration", 0.15))))
            self._input.moveTo(x, y, duration=duration)
            return {"success": True, "action": action, "message": "Pointer moved.", "x": x, "y": y}

        if action == "scroll":
            amount = max(-self.MAX_SCROLL_STEPS, min(self.MAX_SCROLL_STEPS, int(payload.get("amount", 0))))
            if amount == 0:
                return {"success": False, "action": action, "message": "Scroll amount must not be zero."}
            self._input.moveTo(x, y, duration=0)
            before = self._screen_digest(x, y)
            self._input.scroll(amount, x=x, y=y)
            time.sleep(0.25)
            self._ensure_active()
            after = self._screen_digest(x, y)
            if before == after:
                return {
                    "success": False,
                    "action": action,
                    "verified": False,
                    "message": "No visible screen movement was verified; the target may not be scrollable or may be at its boundary.",
                }
            return {
                "success": True,
                "action": action,
                "verified": True,
                "message": "Scrolling changed the visible screen.",
                "x": x,
                "y": y,
            }

        self._input.moveTo(x, y, duration=0.1)
        if action == "right_click":
            self._input.click(x, y, button="right")
        elif action == "double_click":
            self._input.doubleClick(x, y, interval=0.12, button="left")
        else:
            self._input.click(x, y, button="left")
        return {
            "success": True,
            "action": action,
            "message": "Input dispatched; the next screen observation must verify its effect.",
            "x": x,
            "y": y,
            "verification": "pending_observation",
        }

    def _execute_type(self, payload):
        text = str(payload.get("text") or "")
        if not text:
            return {"success": False, "action": "type_text", "message": "No text was provided."}
        if len(text) > self.MAX_TEXT_LENGTH:
            return {
                "success": False,
                "action": "type_text",
                "message": f"Text is limited to {self.MAX_TEXT_LENGTH} characters per action.",
            }
        self._ensure_active()
        text = text.replace("\r", " ").replace("\n", " ")
        for offset in range(0, len(text), 10):
            self._ensure_active()
            self._input.write(text[offset:offset + 10], interval=0.015)
        return {
            "success": True,
            "action": "type_text",
            "message": "Text entered; verify the field contents on the next observation.",
            "verification": "pending_observation",
        }

    def _execute_press(self, payload):
        key = str(payload.get("key") or "").strip().lower()
        allowed = {
            "enter", "tab", "esc", "escape", "up", "down", "left", "right",
            "home", "end", "pageup", "pagedown", "space", "backspace",
            "delete", "insert", "f5", "f11",
        }
        if key not in allowed:
            return {"success": False, "action": "press", "message": "That key is not allowed for desktop control."}
        if key == "escape":
            key = "esc"
        self._ensure_active()
        self._input.press(key)
        return {
            "success": True,
            "action": "press",
            "message": f"Key '{key}' dispatched; verify the screen before continuing.",
            "verification": "pending_observation",
        }

    def _execute_hotkey(self, payload):
        keys = payload.get("keys") or []
        if not isinstance(keys, list):
            return {"success": False, "action": "hotkey", "message": "Hotkey keys must be a list."}
        keys = tuple(str(key).strip().lower() for key in keys)
        allowed = {
            ("ctrl", "l"), ("ctrl", "f"), ("ctrl", "a"), ("ctrl", "c"),
            ("ctrl", "v"), ("ctrl", "x"), ("ctrl", "z"), ("ctrl", "y"),
            ("ctrl", "s"), ("ctrl", "p"), ("ctrl", "t"), ("ctrl", "w"),
            ("ctrl", "tab"), ("ctrl", "shift", "tab"), ("ctrl", "shift", "t"),
            ("ctrl", "enter"), ("alt", "tab"), ("alt", "left"), ("alt", "right"),
            ("alt", "f4"), ("shift", "tab"), ("win", "left"), ("win", "right"),
        }
        if keys not in allowed:
            return {"success": False, "action": "hotkey", "message": "That key combination is not allowed for desktop control."}
        self._ensure_active()
        self._input.hotkey(*keys)
        return {
            "success": True,
            "action": "hotkey",
            "message": "Key combination dispatched; verify the screen before continuing.",
            "verification": "pending_observation",
        }

    def _execute_uia_click(self, payload, double):
        _, element = self._uia_element(payload)
        self._ensure_active()
        if double:
            element.double_click_input()
        else:
            element.click_input()
        return {
            "success": True,
            "action": "uia_double_click" if double else "uia_click",
            "message": "UI Automation input dispatched; verify the resulting screen.",
            "verification": "pending_observation",
        }
