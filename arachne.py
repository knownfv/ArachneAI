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
from urllib.parse import quote_plus
from pathlib import Path

import numpy as np
import openwakeword
from openwakeword.model import Model
import pyttsx3
import sounddevice as sd
import webview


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

try:
    import psutil
except ImportError:
    psutil = None

try:
    from PIL import ImageGrab
except ImportError:
    ImageGrab = None

try:
    from pycaw.pycaw import AudioUtilities
except ImportError:
    AudioUtilities = None

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.15
except ImportError:
    pyautogui = None


# ==========================================
# TEXT TO SPEECH
# ==========================================

def speak(text):
    try:
        logging.info("Speaking: %s", text)
        engine = pyttsx3.init()
        engine.setProperty("rate", 180)
        engine.setProperty("volume", 1.0)
        engine.say(text)
        engine.runAndWait()
        engine.stop()
    except Exception:
        logging.exception("Text-to-speech failed")


# ==========================================
# PC BRIDGE API
# ==========================================

class ArachnePC:
    """Safe allowlisted Windows control layer for Arachne."""

    def __init__(self):
        home = Path.home()
        self.allowed_folders = {
            "downloads": home / "Downloads",
            "documents": home / "Documents",
            "desktop": home / "Desktop",
            "pictures": home / "Pictures",
            "music": home / "Music",
            "videos": home / "Videos",
            "arachne": Path(BASE_DIR),
        }

    def ping(self):
        logging.info("PC bridge ping received")
        return {
            "success": True,
            "message": "ARACHNE PC BRIDGE ONLINE"
        }

    # ======================================
    # VOICE OVERLAY BRIDGE
    # ======================================

    def overlay_command(self, message):
        """
        Send a command from the small voice pill into the SAME askArachne()
        function used by the full HUD. This means the overlay automatically
        inherits local media commands, screen vision, screen control, n8n,
        memory, Gmail, and every future router improvement made in arachne.html.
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
        Called by arachne.html whenever the user sends something or
        Arachne produces a result.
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
            # Overlay updates are cosmetic; they must never break Arachne.
            logging.exception("Overlay status update failed")
            return {"success": False, "message": "Overlay update failed."}

    def show_main_window(self):
        try:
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
                "open_app": lambda: self.open_app(target),
                "close_app": lambda: self.close_app(target),
                "open_folder": lambda: self.open_folder(target),
                "open_website": lambda: self.open_website(target),
                "open_site": lambda: self.open_site(target),
                "google_search": lambda: self.google_search(target),
                "system_info": self.system_info,
                "storage": self.storage_info,
                "resources": self.resource_info,
                "battery": self.battery_info,
                "network": self.network_info,
                "uptime": self.uptime_info,
                "running_apps": self.running_apps,
                "active_window": self.active_window_info,
                "screenshot": self.take_screenshot,
                "screen_vision": self.capture_screen_for_vision,
                "set_volume": lambda: self.set_volume(value),
                "volume_up": lambda: self.media_key("volume_up"),
                "volume_down": lambda: self.media_key("volume_down"),
                "mute": lambda: self.set_mute(True),
                "unmute": lambda: self.set_mute(False),
                "play_pause": lambda: self.media_key("play_pause"),
                "next_track": lambda: self.media_key("next_track"),
                "previous_track": lambda: self.media_key("previous_track"),
                "minimize_window": lambda: self.window_action("minimize"),
                "maximize_window": lambda: self.window_action("maximize"),
                "restore_window": lambda: self.window_action("restore"),
                "close_window": lambda: self.window_action("close"),
                "show_desktop": lambda: self.window_action("show_desktop"),
                "switch_window": lambda: self.window_action("switch"),
                "get_clipboard": self.get_clipboard,
                "set_clipboard": lambda: self.set_clipboard(target),
                "clear_clipboard": self.clear_clipboard,
                "lock_pc": self.lock_pc,
            }

            handler = actions.get(action)
            if not handler:
                return {
                    "success": False,
                    "message": "That PC action is not allowed."
                }

            return handler()

        except Exception as error:
            logging.exception("PC action failed")
            return {
                "success": False,
                "message": "PC command failed: " + str(error)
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
            "terminal": ["wt.exe"],
            "task manager": ["taskmgr.exe"],
            "paint": ["mspaint.exe"],
            "snipping tool": ["snippingtool.exe"],
            "control panel": ["control.exe"],
        }

        if app in simple_apps:
            try:
                subprocess.Popen(simple_apps[app])
                return {"success": True, "message": app.title() + " opened."}
            except Exception:
                return {"success": False, "message": app.title() + " was not found."}

        if app == "settings":
            os.startfile("ms-settings:")
            return {"success": True, "message": "Windows Settings opened."}

        return {
            "success": False,
            "message": app.title() + " is not in Arachne's allowed app list."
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
            "youtube": "https://www.youtube.com/",
            "gmail": "https://mail.google.com/",
            "github": "https://github.com/",
            "google": "https://www.google.com/",
            "chatgpt": "https://chatgpt.com/",
            "n8n": "https://n8n.blackforce.ca/",
        }

        url = sites.get(site)
        if not url:
            return {"success": False, "message": "That website is not in Arachne's quick-site list."}

        os.startfile(url)
        return {"success": True, "message": site.title() + " opened."}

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
        """Capture the current screens in memory for an explicit vision request."""
        if ImageGrab is None:
            return {
                "success": False,
                "message": "Screen vision needs Pillow. Install it with: python -m pip install pillow"
            }

        try:
            image = ImageGrab.grab(all_screens=True).convert("RGB")

            max_width = 1600
            if image.width > max_width:
                ratio = max_width / float(image.width)
                image = image.resize((max_width, max(1, int(image.height * ratio))))

            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=72, optimize=True)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")

            return {
                "success": True,
                "action": "screen_vision",
                "message": "Screen captured for vision.",
                "mime_type": "image/jpeg",
                "image_base64": encoded,
                "width": image.width,
                "height": image.height,
            }
        except Exception as error:
            logging.exception("Screen vision capture failed")
            return {"success": False, "message": "Screen capture failed: " + str(error)}

    # ======================================
    # SAFE SCREEN CONTROL
    # ======================================

    def execute_ui_action(self, payload):
        """Execute one low-risk, allowlisted UI action proposed by screen vision."""
        if pyautogui is None:
            return {
                "success": False,
                "message": "Screen control needs pyautogui. Install it with: python -m pip install pyautogui"
            }

        try:
            payload = payload or {}
            action = str(payload.get("action") or "").strip().lower()

            if action == "click" or action == "double_click":
                try:
                    nx = float(payload.get("x"))
                    ny = float(payload.get("y"))
                except Exception:
                    return {"success": False, "message": "Click coordinates were missing."}

                # Vision returns normalized coordinates from 0..1000.
                nx = max(0.0, min(1000.0, nx))
                ny = max(0.0, min(1000.0, ny))
                width, height = pyautogui.size()
                x = int((nx / 1000.0) * max(1, width - 1))
                y = int((ny / 1000.0) * max(1, height - 1))

                pyautogui.moveTo(x, y, duration=0.15)
                if action == "double_click":
                    pyautogui.doubleClick(x, y, interval=0.12, button="left")
                else:
                    pyautogui.click(x, y, button="left")

                return {
                    "success": True,
                    "action": action,
                    "message": f"{action.replace('_', ' ').title()} completed.",
                    "x": x,
                    "y": y,
                }

            if action == "scroll":
                try:
                    amount = int(payload.get("amount", 0))
                except Exception:
                    amount = 0
                amount = max(-8, min(8, amount))
                if amount == 0:
                    return {"success": False, "message": "Scroll amount was zero."}
                pyautogui.scroll(amount)
                return {"success": True, "action": action, "message": "Scrolled."}

            if action == "type_text":
                text = str(payload.get("text") or "")
                if not text:
                    return {"success": False, "message": "No text was provided."}
                if len(text) > 500:
                    return {"success": False, "message": "Arachne will not type more than 500 characters in one screen action."}
                # Keep this to normal text entry, not multiline scripting.
                text = text.replace("\r", " ").replace("\n", " ")
                pyautogui.write(text, interval=0.015)
                return {"success": True, "action": action, "message": "Text entered."}

            if action == "press":
                key = str(payload.get("key") or "").strip().lower()
                allowed_keys = {
                    "enter", "tab", "esc", "escape", "up", "down", "left", "right",
                    "home", "end", "pageup", "pagedown", "space", "backspace"
                }
                if key not in allowed_keys:
                    return {"success": False, "message": "That keyboard key is not allowed for screen control."}
                if key == "escape":
                    key = "esc"
                pyautogui.press(key)
                return {"success": True, "action": action, "message": f"Pressed {key}."}

            if action == "hotkey":
                keys = payload.get("keys") or []
                if not isinstance(keys, list):
                    return {"success": False, "message": "Hotkey keys must be a list."}
                keys = tuple(str(k).strip().lower() for k in keys)
                allowed_hotkeys = {
                    ("ctrl", "l"),
                    ("ctrl", "f"),
                    ("ctrl", "a"),
                    ("ctrl", "c"),
                    ("ctrl", "v"),
                    ("ctrl", "t"),
                    ("alt", "tab"),
                    ("shift", "tab"),
                }
                if keys not in allowed_hotkeys:
                    return {"success": False, "message": "That hotkey is not allowed for screen control."}
                pyautogui.hotkey(*keys)
                return {"success": True, "action": action, "message": "Hotkey completed."}

            if action == "wait":
                try:
                    seconds = float(payload.get("seconds", 1.0))
                except Exception:
                    seconds = 1.0
                seconds = max(0.25, min(3.0, seconds))
                time.sleep(seconds)
                return {"success": True, "action": action, "message": "Wait completed."}

            return {
                "success": False,
                "message": "That screen-control action is not allowed."
            }

        except pyautogui.FailSafeException:
            logging.warning("PyAutoGUI failsafe triggered")
            return {
                "success": False,
                "message": "Screen control stopped by the mouse failsafe."
            }
        except Exception as error:
            logging.exception("Screen UI action failed")
            return {
                "success": False,
                "message": "Screen action failed: " + str(error)
            }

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
            "volume_down": "Volume lowered.",
            "volume_up": "Volume raised.",
        }
        return {"success": True, "action": action, "message": messages[action]}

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


pc_api = ArachnePC()


# ==========================================
# WAKE WORD LISTENER
# ==========================================

def wake_word_listener():
    try:
        logging.info("Loading wake-word system")
        openwakeword.utils.download_models()
        model = Model()

        logging.info("Wake-word model loaded")
        logging.info("ARACHNE LISTENER ONLINE")

        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME_SIZE
        ) as stream:

            logging.info("Microphone stream opened")

            while True:
                audio, overflowed = stream.read(FRAME_SIZE)

                if overflowed:
                    logging.warning("Microphone overflow")

                audio_frame = audio.flatten()
                predictions = model.predict(audio_frame)

                for wakeword, score in predictions.items():
                    if score >= WAKE_THRESHOLD:
                        logging.info("Wake word detected: %s %.2f", wakeword, score)

                        window.show()
                        try:
                            window.restore()
                        except Exception:
                            pass

                        speak("Yes?")
                        time.sleep(2)
                        model.reset()
                        break

    except Exception:
        logging.exception("WAKE WORD LISTENER CRASHED")


# ==========================================
# BACKGROUND START
# ==========================================

def start_arachne():
    try:
        logging.info("Starting background listener")
        listener = threading.Thread(
            target=wake_word_listener,
            daemon=True
        )
        listener.start()
    except Exception:
        logging.exception("Could not start listener thread")


# ==========================================
# DESKTOP WINDOW
# ==========================================

window = webview.create_window(
    title="ARACHNE",
    url=HTML_FILE,
    js_api=pc_api,
    width=1400,
    height=900,
    min_size=(900, 600),
    resizable=True,
    hidden=False
)


# ==========================================
# FLOATING VOICE PILL
# ==========================================

overlay_window = webview.create_window(
    title="ARACHNE VOICE",
    url=OVERLAY_FILE,
    js_api=pc_api,
    width=300,
    height=64,
    resizable=False,
    frameless=True,
    on_top=True,
    background_color="#070a0f"
)


def initialize_overlay():
    """
    Clip the native Windows overlay window into a real pill shape.
    This affects the actual window, not only the HTML inside it.
    """
    try:
        time.sleep(1.0)

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        hwnd = user32.FindWindowW(None, "ARACHNE VOICE")
        if not hwnd:
            logging.warning("Could not find ARACHNE VOICE native window.")
            return

        width = 300
        height = 64

        region = gdi32.CreateRoundRectRgn(
            0,
            0,
            width + 1,
            height + 1,
            height,
            height
        )

        user32.SetWindowRgn(hwnd, region, True)
        logging.info("Voice overlay pill initialized.")

    except Exception:
        # Never allow the decorative window shape to crash Arachne.
        logging.exception("Could not initialize voice overlay pill")



# ==========================================
# START ARACHNE
# ==========================================

if __name__ == "__main__":
    logging.info("==============================")
    logging.info("ARACHNE STARTING")
    logging.info("==============================")

    try:
        webview.start(
            initialize_overlay,
            debug=False
        )
    except Exception:
        logging.exception("ARACHNE MAIN APP CRASHED")
