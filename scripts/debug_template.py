"""
Saves a screenshot and the target template to ~/Desktop/liene_debug/
so you can visually compare what the bot sees vs what it's looking for.

Usage:
    python scripts/debug_template.py [template_key]

Example:
    python scripts/debug_template.py make_it
    python scripts/debug_template.py upload
"""

import shutil
import sys
from pathlib import Path

import cv2
import numpy as np
import pyautogui
import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.yaml"
OUT_DIR = Path.home() / "Desktop" / "liene_debug"

template_key = sys.argv[1] if len(sys.argv) > 1 else "upload"

with CONFIG_PATH.open() as f:
    config = yaml.safe_load(f)

template_rel = config.get("paths", {}).get("templates", {}).get(template_key)
if not template_rel:
    sys.exit(f"Template key '{template_key}' not found in config.yaml")

template_path = Path(template_rel)
if not template_path.is_absolute():
    template_path = ROOT / template_path
template_path = template_path.resolve()

if not template_path.exists():
    sys.exit(f"Template file not found: {template_path}")

OUT_DIR.mkdir(parents=True, exist_ok=True)

pil_img = pyautogui.screenshot()
screenshot_path = OUT_DIR / "screenshot.png"
pil_img.save(screenshot_path)
print(f"Screenshot saved: {screenshot_path}")

dest_template = OUT_DIR / f"template_{template_key}.png"
shutil.copy2(template_path, dest_template)
print(f"Template copied: {dest_template}")

screen = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2GRAY)
template = cv2.imread(str(template_path), cv2.IMREAD_GRAYSCALE)
result = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
_, max_val, _, max_loc = cv2.minMaxLoc(result)
threshold = config.get("template_threshold", 0.88)
print(f"Best match confidence: {max_val:.4f} (threshold: {threshold}) -> {'PASS' if max_val >= threshold else 'FAIL'}")

annotated = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
h, w = template.shape[:2]
top_left = max_loc
bottom_right = (top_left[0] + w, top_left[1] + h)
cv2.rectangle(annotated, top_left, bottom_right, (0, 0, 255), 3)
annotated_path = OUT_DIR / "screenshot_annotated.png"
cv2.imwrite(str(annotated_path), annotated)
print(f"Annotated screenshot: {annotated_path}  (red box = best match location)")
print(f"\nOpen folder: open '{OUT_DIR}'")
