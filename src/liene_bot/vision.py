from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

import cv2
import numpy as np
import pyautogui


# Debug captures (one folder per template miss) accumulate forever otherwise —
# keep only the most recent handful so the debug dir stays bounded.
_DEBUG_MAX_CAPTURES = 50


@dataclass
class MatchResult:
    bbox: Tuple[int, int, int, int]
    confidence: float


def _prune_debug_captures(base: Path, keep: int) -> None:
    try:
        subdirs = [p for p in base.iterdir() if p.is_dir()]
    except OSError:
        return
    if len(subdirs) <= keep:
        return
    subdirs.sort(key=lambda p: p.stat().st_mtime)
    for old in subdirs[:-keep]:
        shutil.rmtree(old, ignore_errors=True)


_TEMPLATE_CACHE: Dict[str, np.ndarray] = {}


def _load_template(path: str, grayscale: bool = True) -> np.ndarray:
    key = f"{path}|gray={grayscale}"
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]

    img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE if grayscale else cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(f"Template not found or unreadable: {path}")
    _TEMPLATE_CACHE[key] = img
    return img


def _screenshot(
    region: Optional[Tuple[int, int, int, int]] = None,
):
    pil_img = pyautogui.screenshot(region=region)
    img = np.array(pil_img)
    img_h, img_w = img.shape[:2]
    if region:
        ref_w, ref_h = region[2], region[3]
    else:
        ref_w, ref_h = pyautogui.size()
    scale_x = img_w / ref_w if ref_w else 1.0
    scale_y = img_h / ref_h if ref_h else 1.0
    return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY), scale_x, scale_y, pil_img


def find_template_on_screen(
    template_path: str,
    threshold: float,
    region: Optional[Tuple[int, int, int, int]] = None,
) -> Optional[MatchResult]:
    template = _load_template(template_path, grayscale=True)
    screen, scale_x, scale_y, pil_img = _screenshot(region)

    result = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
    min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)

    if max_val < threshold:
        import os
        if os.getenv("LIENE_DEBUG_VISION"):
            print(f"[VISION] MISS {template_path} confidence={max_val:.4f} threshold={threshold}", flush=True)
            try:
                from datetime import datetime
                debug_base = Path.home() / "Desktop" / "liene_debug"
                out_dir = debug_base / datetime.now().strftime("%H%M%S_%f")
                out_dir.mkdir(parents=True, exist_ok=True)
                _prune_debug_captures(debug_base, _DEBUG_MAX_CAPTURES)
                pil_img.save(str(out_dir / "screenshot.png"))
                shutil.copy2(template_path, out_dir / Path(template_path).name)
                annotated = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
                h2, w2 = template.shape[:2]
                cv2.rectangle(annotated, max_loc, (max_loc[0] + w2, max_loc[1] + h2), (0, 0, 255), 3)
                cv2.imwrite(str(out_dir / "screenshot_annotated.png"), annotated)
                print(f"[VISION] saved debug to {out_dir}", flush=True)
            except Exception as _e:
                print(f"[VISION] debug save failed: {_e}", flush=True)
        return None

    top_left = max_loc
    h, w = template.shape[:2]
    left_px = top_left[0]
    top_px = top_left[1]
    if region:
        left_px += region[0] * scale_x
        top_px += region[1] * scale_y
    left = int(left_px / scale_x)
    top = int(top_px / scale_y)
    width = int(w / scale_x)
    height = int(h / scale_y)
    return MatchResult(bbox=(left, top, width, height), confidence=float(max_val))


def bbox_center(bbox: Tuple[int, int, int, int]) -> Tuple[int, int]:
    left, top, width, height = bbox
    return int(left + width / 2), int(top + height / 2)
