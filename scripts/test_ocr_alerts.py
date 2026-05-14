import sys
import shutil
from pathlib import Path

try:
    import pyautogui
except Exception:
    pyautogui = None

try:
    import pytesseract
except Exception:
    pytesseract = None

from urllib import request

URL = "https://ntfy.sh/Chibi-Printer-Alert"


def notify(message: str) -> None:
    data = message.encode("utf-8")
    req = request.Request(URL, data=data, method="POST")
    req.add_header("Content-Type", "text/plain; charset=utf-8")
    with request.urlopen(req, timeout=5) as resp:
        resp.read()


def main() -> int:
    if pyautogui is None:
        print("pyautogui not available")
        return 2
    if pytesseract is None:
        print("pytesseract not installed")
        return 2

    tesseract_path = shutil.which("tesseract")
    if not tesseract_path:
        default_path = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
        if default_path.exists():
            pytesseract.pytesseract.tesseract_cmd = str(default_path)
        else:
            print("tesseract not found on PATH")
            return 2

    try:
        image = pyautogui.screenshot()
        text = pytesseract.image_to_string(image.convert("L")).lower()
    except Exception as exc:
        print(f"OCR failed: {exc}")
        return 3

    has_ink = "ink" in text
    has_paper = "paper" in text

    if has_ink and has_paper:
        message = "Ink and paper need replacing"
    elif has_ink:
        message = "Replace ink"
    elif has_paper:
        message = "Replace paper"
    else:
        message = "Unknown error"

    print(message)
    try:
        notify(message)
        print("Sent.")
    except Exception as exc:
        print(f"Send failed: {exc}")
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
