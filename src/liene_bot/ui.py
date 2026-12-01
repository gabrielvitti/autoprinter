import os
import subprocess
import sys
import time
from typing import Optional, Tuple

import pyautogui
from pynput.keyboard import Controller, Key

IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
PRIMARY_MOD = "command" if IS_MAC else "ctrl"

_SAFETY_MONITOR = None


def set_safety_monitor(monitor) -> None:
    global _SAFETY_MONITOR
    _SAFETY_MONITOR = monitor


def _note_automation_mouse_input() -> None:
    monitor = _SAFETY_MONITOR
    if monitor is None:
        return
    try:
        monitor.note_automation_input()
    except Exception:
        return


def _note_automation_keyboard_input(duration_seconds: float = 0.25) -> None:
    monitor = _SAFETY_MONITOR
    if monitor is None:
        return
    try:
        monitor.note_automation_keyboard_input(duration_seconds)
    except Exception:
        return


def _activate_windows_app(app_name: str) -> bool:
    try:
        windows = pyautogui.getWindowsWithTitle(app_name)
    except Exception:
        return False
    if not windows:
        return False
    target = windows[0]
    try:
        target.activate()
    except Exception:
        try:
            target.minimize()
            target.restore()
            target.activate()
        except Exception:
            return False
    return True


def configure_pyautogui(click_pause: float) -> None:
    pyautogui.PAUSE = click_pause


def activate_app(app_name: str, delay: float = 0.5, app_path: Optional[str] = None) -> None:
    if IS_MAC:
        script = f'tell application "{app_name}" to activate'
        subprocess.run(["osascript", "-e", script], check=False)
    elif IS_WINDOWS:
        activated = _activate_windows_app(app_name)
        if not activated and app_path:
            try:
                subprocess.Popen([app_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
            time.sleep(1.0)
            _activate_windows_app(app_name)
    time.sleep(max(delay, 0))


def click_point(point: Tuple[int, int]) -> None:
    _note_automation_mouse_input()
    x, y = point
    pyautogui.click(x=x, y=y)


def move_point(point: Tuple[int, int], duration: float = 0.0) -> None:
    _note_automation_mouse_input()
    x, y = point
    try:
        pyautogui.moveTo(x=x, y=y, duration=max(0.0, float(duration or 0.0)))
    except Exception:
        return


def click_center() -> None:
    _note_automation_mouse_input()
    width, height = pyautogui.size()
    if width <= 0 or height <= 0:
        return
    pyautogui.click(x=width // 2, y=height // 2)


def click_app_center(app_name: str) -> None:
    try:
        windows = pyautogui.getWindowsWithTitle(app_name)
    except Exception:
        windows = []
    if windows:
        target = windows[0]
        try:
            _note_automation_mouse_input()
            center_x = int(target.left + (target.width / 2))
            center_y = int(target.top + (target.height / 2))
            pyautogui.click(x=center_x, y=center_y)
            return
        except Exception:
            pass
    click_center()


def triple_click_point(point: Tuple[int, int]) -> None:
    _note_automation_mouse_input()
    x, y = point
    pyautogui.click(x=x, y=y, clicks=3, interval=0.05)


def double_click_point(point: Tuple[int, int]) -> None:
    _note_automation_mouse_input()
    x, y = point
    pyautogui.click(x=x, y=y, clicks=2, interval=0.05)


def _paste_text_mac(text: str) -> None:
    import subprocess
    subprocess.run("pbcopy", input=text.encode(), check=True)
    kb = Controller()
    kb.press(Key.cmd)
    kb.press('v')
    kb.release('v')
    kb.release(Key.cmd)
    time.sleep(0.1)


def type_path(path_str: str, typing_interval: float) -> None:
    est_duration = max(0.0, float(typing_interval or 0)) * max(len(path_str), 1) + 0.2
    _note_automation_keyboard_input(est_duration)
    if IS_MAC:
        kb = Controller()
        for char in path_str:
            kb.press(char)
            kb.release(char)
            if typing_interval > 0:
                time.sleep(typing_interval)
    else:
        pyautogui.write(path_str, interval=typing_interval)


def open_file_dialog(path_str: str, typing_interval: float, go_to_folder_delay: float) -> None:
    initial_delay = max(0.3, go_to_folder_delay)
    time.sleep(initial_delay)
    dialog_typing_interval = max(typing_interval, 0.02)
    if IS_MAC:
        _note_automation_keyboard_input(1.0)
        pyautogui.hotkey("command", "shift", "g")
        time.sleep(0.5)
        _paste_text_mac(path_str)
        time.sleep(0.5)
        _note_automation_keyboard_input(0.5)
        kb = Controller()
        kb.press(Key.enter)
        kb.release(Key.enter)
        time.sleep(0.8)
        kb.press(Key.enter)
        kb.release(Key.enter)
        return
    if IS_WINDOWS:
        directory = os.path.dirname(path_str)
        filename = os.path.basename(path_str)
        _note_automation_keyboard_input(0.5)
        pyautogui.hotkey("ctrl", "l")
        time.sleep(max(go_to_folder_delay, 0) + 0.2)
        if directory:
            type_path(directory, dialog_typing_interval)
            time.sleep(0.1)
            _note_automation_keyboard_input(0.5)
            pyautogui.press("enter")
            time.sleep(0.4)
        # Focus the File name field, then enter the file name.
        _note_automation_keyboard_input(0.5)
        pyautogui.hotkey("alt", "n")
        time.sleep(0.1)
        _note_automation_keyboard_input(0.5)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.05)
        type_path(filename if filename else path_str, dialog_typing_interval)
        time.sleep(0.1)
        # Trigger the Open button.
        _note_automation_keyboard_input(0.5)
        pyautogui.hotkey("alt", "o")
        return
    type_path(path_str, dialog_typing_interval)
    time.sleep(0.3)
    _note_automation_keyboard_input(0.5)
    pyautogui.press("enter")


def press_backspace() -> None:
    _note_automation_keyboard_input(0.5)
    pyautogui.press("backspace")


def paste_text(text: str) -> None:
    _note_automation_keyboard_input(0.5)
    if IS_MAC:
        try:
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
        except Exception:
            type_path(text, 0)
            return
        kb = Controller()
        kb.press(Key.cmd)
        kb.press('v')
        kb.release('v')
        kb.release(Key.cmd)
        time.sleep(0.1)
        return

    if IS_WINDOWS:
        try:
            subprocess.run("clip", input=text.encode(), check=True, shell=True)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.1)
            return
        except Exception:
            type_path(text, 0)
            return

    try:
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.1)
    except Exception:
        type_path(text, 0)


def press_key(key: str) -> None:
    _note_automation_keyboard_input(0.5)
    if IS_MAC:
        kb = Controller()
        from pynput.keyboard import Key as PKey
        key_map = {
            "tab": PKey.tab, "enter": PKey.enter, "esc": PKey.esc,
            "escape": PKey.esc, "backspace": PKey.backspace, "delete": PKey.delete,
        }
        pkey = key_map.get(key.lower(), key)
        kb.press(pkey)
        kb.release(pkey)
    else:
        pyautogui.press(key)


def release_modifiers() -> None:
    for key in ("alt", "ctrl", "shift", "win"):
        try:
            pyautogui.keyUp(key)
        except Exception:
            continue


def press_alt_escape() -> None:
    _note_automation_keyboard_input(0.5)
    pyautogui.hotkey("alt", "esc")


def select_all_and_clear() -> None:
    # Try explicit chord, then hotkey fallback for stubborn apps.
    _note_automation_keyboard_input(1.0)
    pyautogui.keyDown(PRIMARY_MOD)
    pyautogui.press("a")
    pyautogui.keyUp(PRIMARY_MOD)
    time.sleep(0.05)
    _note_automation_keyboard_input(0.5)
    pyautogui.hotkey(PRIMARY_MOD, "a")
    time.sleep(0.05)
    _note_automation_keyboard_input(0.5)
    pyautogui.press("backspace")


def select_all() -> None:
    """Select all content (Ctrl/Command + A) with explicit timing."""
    _note_automation_keyboard_input(0.8)
    if IS_MAC:
        try:
            pyautogui.hotkey("command", "a")
        except Exception:
            return
        return
    # Use pynput on Windows for better consistency.
    try:
        keyboard = Controller()
        keyboard.press(Key.ctrl)
        time.sleep(0.05)
        keyboard.press("a")
        time.sleep(0.1)
        keyboard.release("a")
        time.sleep(0.05)
        keyboard.release(Key.ctrl)
    except Exception:
        try:
            pyautogui.hotkey("ctrl", "a")
        except Exception:
            return


def select_all_and_delete() -> None:
    """Select all content and delete using pynput for better app compatibility."""
    _note_automation_keyboard_input(1.5)
    keyboard = Controller()

    mod_key = Key.cmd if IS_MAC else Key.ctrl
    keyboard.press(mod_key)
    time.sleep(0.05)
    keyboard.press('a')
    time.sleep(0.1)
    keyboard.release('a')
    time.sleep(0.05)
    keyboard.release(mod_key)
    time.sleep(0.3)

    for _ in range(3):
        keyboard.press(Key.delete)
        time.sleep(0.2)
        keyboard.release(Key.delete)
        time.sleep(0.2)


def sleep_delay(seconds: float) -> None:
    time.sleep(seconds)
