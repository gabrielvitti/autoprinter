from __future__ import annotations

import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

try:
    from pynput import keyboard
except Exception:  # pragma: no cover
    keyboard = None

try:
    from pynput import mouse
except Exception:  # pragma: no cover
    mouse = None

try:
    import pyautogui
except Exception:  # pragma: no cover
    pyautogui = None


class SafetyError(RuntimeError):
    pass


class StopRequested(SafetyError):
    pass


class PopupDetected(SafetyError):
    def __init__(self, template_path: str):
        super().__init__(f"Popup detected: {template_path}")
        self.template_path = template_path


@dataclass
class SafetyConfig:
    popup_templates: List[str]
    popup_threshold: float
    panic_on_mouse_move: bool = False
    mouse_min_pixels: int = 8
    mouse_grace_seconds: float = 0.45
    panic_on_q: bool = False
    keyboard_grace_seconds: float = 0.25
    remove_watch_task_on_panic: bool = False


class SafetyMonitor:
    def __init__(self, config: SafetyConfig, logger_handle):
        self.config = config
        self.logger = logger_handle
        self.stop_event = threading.Event()
        self._listener = None
        self._mouse_listener = None
        self._suppress_popups = False
        self._watch_task_removed = False
        self._automation_input_until = 0.0
        self._automation_keyboard_until = 0.0
        self._q_taps: list[float] = []
        self._popup_checks_enabled = False

    def start_kill_switch(self) -> None:
        if keyboard is None:
            self.logger.warning("pynput not available; kill switch disabled")
            return

        pressed = set()

        def on_press(key):
            pressed.add(key)
            char = getattr(key, "char", None)
            now = time.time()
            cmd_pressed = (
                keyboard.Key.cmd in pressed
                or keyboard.Key.cmd_l in pressed
                or keyboard.Key.cmd_r in pressed
            )
            if cmd_pressed and keyboard.Key.shift in pressed and char in {"p", "P"}:
                self.logger.error("Kill switch triggered (Cmd+Shift+P)")
                self.stop_event.set()
                self._end_watch_task()
                return False
            if (
                keyboard.Key.ctrl in pressed
                and keyboard.Key.alt in pressed
                and char in {"q", "Q"}
            ):
                self.logger.error("Kill switch triggered (Ctrl+Alt+Q)")
                self.stop_event.set()
                self._end_watch_task()
                return False
            if bool(getattr(self.config, "panic_on_q", False)) and char in {"q", "Q"}:
                # If the bot is actively typing (e.g. filenames like asset_1_Q2.png),
                # a single 'q' press is ignored to avoid false kills. To always stop,
                # double-tap 'q' quickly.
                self._q_taps = [t for t in self._q_taps if now - t <= 1.0]
                self._q_taps.append(now)
                if len(self._q_taps) < 2 and now < self._automation_keyboard_until:
                    return
                if (
                    keyboard.Key.ctrl in pressed
                    or keyboard.Key.alt in pressed
                    or cmd_pressed
                ):
                    return
                self.logger.error("Manual Q pressed; stopping automation")
                self.stop_event.set()
                self._end_watch_task()
                if bool(getattr(self.config, "remove_watch_task_on_panic", False)):
                    self._remove_watch_task()
                return False
            if (
                keyboard.Key.ctrl in pressed
                and keyboard.Key.alt in pressed
                and char in {"w", "W"}
            ):
                self.logger.error("Watch task remove triggered (Ctrl+Alt+W)")
                self.stop_event.set()
                self._end_watch_task()
                self._remove_watch_task()
                return False

        def on_release(key):
            pressed.discard(key)

        self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._listener.daemon = True
        self._listener.start()

    def note_automation_input(self) -> None:
        """Tell the safety monitor that the bot is driving mouse input right now.

        This creates a short grace window where mouse-move events are ignored so that
        a "panic on mouse move" feature doesn't instantly trip on the bot's own clicks.
        """
        now = time.time()
        grace = float(getattr(self.config, "mouse_grace_seconds", 0.45) or 0.45)
        until = now + max(grace, 0.0)
        if until > self._automation_input_until:
            self._automation_input_until = until

    def note_automation_keyboard_input(self, duration_seconds: float = 0.25) -> None:
        """Tell the safety monitor that the bot is driving keyboard input right now."""
        now = time.time()
        duration = float(duration_seconds or 0)
        grace = float(getattr(self.config, "keyboard_grace_seconds", 0.25) or 0.25)
        until = now + max(duration, 0.0) + max(grace, 0.0)
        if until > self._automation_keyboard_until:
            self._automation_keyboard_until = until

    def start_mouse_failsafe(self) -> None:
        """Stop the bot when the user moves the mouse (manual override)."""
        if not bool(getattr(self.config, "panic_on_mouse_move", False)):
            return
        if mouse is None:
            self.logger.warning("pynput mouse not available; mouse failsafe disabled")
            return
        if self._mouse_listener is not None:
            return

        min_pixels = int(getattr(self.config, "mouse_min_pixels", 8) or 8)
        if min_pixels < 0:
            min_pixels = 0

        last_pos = {"x": None, "y": None}

        def should_panic(x: int, y: int) -> bool:
            now = time.time()
            if now < self._automation_input_until:
                return False
            if last_pos["x"] is None or last_pos["y"] is None:
                return False
            dx = abs(int(x) - int(last_pos["x"]))
            dy = abs(int(y) - int(last_pos["y"]))
            return (dx + dy) >= min_pixels

        def on_move(x, y):
            if should_panic(x, y):
                self.logger.error("Mouse movement detected; stopping automation")
                self.stop_event.set()
                if bool(getattr(self.config, "remove_watch_task_on_panic", False)):
                    self._remove_watch_task()
                return False
            last_pos["x"] = int(x)
            last_pos["y"] = int(y)

        def on_click(x, y, button, pressed):
            if not pressed:
                return
            if time.time() < self._automation_input_until:
                return
            self.logger.error("Mouse click detected; stopping automation")
            self.stop_event.set()
            if bool(getattr(self.config, "remove_watch_task_on_panic", False)):
                self._remove_watch_task()
            return False

        self._mouse_listener = mouse.Listener(on_move=on_move, on_click=on_click)
        self._mouse_listener.daemon = True
        self._mouse_listener.start()

    def check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("Stop requested by kill switch")

    _LAUNCHD_LABEL = "com.liene_bot.shopify_watch"

    def _launchd_uid(self) -> str:
        import os
        return str(os.getuid())

    def _remove_watch_task(self) -> None:
        if self._watch_task_removed:
            return
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["schtasks.exe", "/Delete", "/F", "/TN", "AutoPrinter.ShopifyWatch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._watch_task_removed = True
                self.logger.error("Watch task AutoPrinter.ShopifyWatch removed")
            except Exception as exc:
                self.logger.warning(f"Failed to remove watch task: {exc}")
        elif sys.platform == "darwin":
            try:
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{self._launchd_uid()}", self._LAUNCHD_LABEL],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._watch_task_removed = True
                self.logger.error(f"Watch task {self._LAUNCHD_LABEL} unloaded")
            except Exception as exc:
                self.logger.warning(f"Failed to remove watch task: {exc}")

    def _end_watch_task(self) -> None:
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["schtasks.exe", "/End", "/TN", "AutoPrinter.ShopifyWatch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                return
        elif sys.platform == "darwin":
            try:
                subprocess.run(
                    ["launchctl", "stop", self._LAUNCHD_LABEL],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                return

    def disable_watch_task(self) -> None:
        """Disable the scheduled watch task while a print run is in progress."""
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["schtasks.exe", "/Change", "/Disable", "/TN", "AutoPrinter.ShopifyWatch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.logger.warning("Watch task AutoPrinter.ShopifyWatch disabled")
            except Exception as exc:
                self.logger.warning(f"Failed to disable watch task: {exc}")
        elif sys.platform == "darwin":
            # On Mac the shell script uses a lock dir so concurrent runs are already
            # prevented. Stopping the launchd job is a belt-and-suspenders measure.
            try:
                subprocess.run(
                    ["launchctl", "stop", self._LAUNCHD_LABEL],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.logger.warning(f"Watch task {self._LAUNCHD_LABEL} stopped")
            except Exception as exc:
                self.logger.warning(f"Failed to stop watch task: {exc}")

    def enable_watch_task(self) -> None:
        """Re-enable the scheduled watch task after a print run completes."""
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["schtasks.exe", "/Change", "/Enable", "/TN", "AutoPrinter.ShopifyWatch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.logger.warning("Watch task AutoPrinter.ShopifyWatch enabled")
            except Exception as exc:
                self.logger.warning(f"Failed to enable watch task: {exc}")
        elif sys.platform == "darwin":
            # launchd will fire on its own interval — no action needed.
            pass

    def remove_watch_task(self) -> None:
        """Remove the Windows scheduled watch task, if present.

        Intended as a safety valve when the bot enters a broken/repeating state.
        """
        self._remove_watch_task()

    def check_popups(self) -> None:
        if not self._popup_checks_enabled:
            return
        if self._suppress_popups:
            return
        templates: Iterable[str] = self.config.popup_templates or []
        threshold = float(self.config.popup_threshold or 0)
        if not templates or threshold <= 0:
            return
        try:
            from .vision import find_template_on_screen
        except Exception:
            return
        for template_path in templates:
            if not template_path:
                continue
            try:
                match = find_template_on_screen(template_path, threshold)
            except FileNotFoundError:
                continue
            except Exception:
                continue
            if match:
                raise PopupDetected(template_path)

    def detect_popup(self) -> Optional[str]:
        """Best-effort popup detection (does not raise)."""
        templates: Iterable[str] = self.config.popup_templates or []
        threshold = float(self.config.popup_threshold or 0)
        if not templates or threshold <= 0:
            return None
        try:
            from .vision import find_template_on_screen
        except Exception:
            return None
        for template_path in templates:
            if not template_path:
                continue
            try:
                match = find_template_on_screen(template_path, threshold)
            except FileNotFoundError:
                continue
            except Exception:
                continue
            if match:
                return template_path
        return None

    @contextmanager
    def enable_popup_checks(self):
        prev = self._popup_checks_enabled
        self._popup_checks_enabled = True
        try:
            yield
        finally:
            self._popup_checks_enabled = prev

    def request_stop(self) -> None:
        self.stop_event.set()
        self._end_watch_task()

    @contextmanager
    def ignore_popups(self):
        self._suppress_popups = True
        try:
            yield
        finally:
            self._suppress_popups = False

    @contextmanager
    def ignore_mouse_events(self):
        """Temporarily ignore mouse-move/click events for the mouse fail-safe."""
        prev_until = self._automation_input_until
        self._automation_input_until = time.time() + 3600.0
        try:
            yield
        finally:
            self._automation_input_until = prev_until

    @contextmanager
    def ignore_keyboard_events(self):
        """Temporarily ignore keyboard events for the Q fail-safe."""
        prev_until = self._automation_keyboard_until
        self._automation_keyboard_until = time.time() + 3600.0
        try:
            yield
        finally:
            self._automation_keyboard_until = prev_until


def save_screenshot(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        subprocess.run(["screencapture", "-x", path], check=False)
        time.sleep(0.2)
        return
    if pyautogui is None:
        return
    try:
        image = pyautogui.screenshot()
        image.save(path)
    except Exception:
        return
