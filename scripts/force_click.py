import time
import pyautogui

def main() -> int:
    pyautogui.moveTo(1350, 300, duration=0.1)
    pyautogui.click(1350, 300)
    time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
