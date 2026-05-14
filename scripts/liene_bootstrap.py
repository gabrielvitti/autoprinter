import sys
import time
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml
import pyautogui
from pynput.keyboard import Controller, Key

from src.liene_bot import ui


def load_config() -> dict:
    config_path = Path(__file__).resolve().parents[1] / "config.yaml"
    if not config_path.exists():
        return {}
    with config_path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else {}


def is_liene_foreground(app_name: str) -> bool:
    """Check if Liene is the active foreground window."""
    try:
        import ctypes
        
        # Get the title of the foreground window
        GetWindowText = ctypes.windll.user32.GetWindowTextW
        GetForegroundWindow = ctypes.windll.user32.GetForegroundWindow
        
        hwnd = GetForegroundWindow()
        buffer_size = 256
        buffer = ctypes.create_unicode_buffer(buffer_size)
        GetWindowText(hwnd, buffer, buffer_size)
        window_title = buffer.value
        
        print(f"Foreground window: {window_title}")
        return app_name.lower() in window_title.lower()
    except Exception as e:
        print(f"Warning: Could not check foreground window: {e}")
        return False


def main() -> int:
    config = load_config()
    app_name = config.get("app_name", "Liene Photo")
    app_path = config.get("app_path")
    activate_delay = float(config.get("app_activate_delay", 0.5))

    if app_name:
        print(f"Activating app: {app_name}")
        ui.activate_app(app_name, activate_delay, app_path)
        time.sleep(1.5)
        
        # Verify Liene is in foreground
        if not is_liene_foreground(app_name):
            print("ERROR: Liene is not in foreground. Aborting delete sequence.")
            return 1
    else:
        print("No app_name configured; skipping app activation")
        return 1

    # Focus canvas and clear.
    print("Clicking to focus canvas")
    pyautogui.click(1925, 900)
    time.sleep(0.3)

    # Press 'c' to make circle.
    print("Pressing 'c'")
    keyboard = Controller()
    keyboard.press('c')
    time.sleep(0.1)
    keyboard.release('c')
    time.sleep(0.3)

    # Select all and delete.
    print("Selecting all and deleting")
    keyboard.press(Key.ctrl)
    time.sleep(0.05)
    keyboard.press('a')
    time.sleep(0.1)
    keyboard.release('a')
    time.sleep(0.05)
    keyboard.release(Key.ctrl)
    time.sleep(0.3)
    
    print("Pressing delete multiple times")
    for i in range(3):
        keyboard.press(Key.delete)
        time.sleep(0.2)
        keyboard.release(Key.delete)
        time.sleep(0.2)

    print("Bootstrap click/delete test complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
