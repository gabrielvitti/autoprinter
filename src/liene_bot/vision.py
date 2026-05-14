from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

import cv2
import numpy as np
import pyautogui


@dataclass
class MatchResult:
    bbox: Tuple[int, int, int, int]
    confidence: float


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
) -> Tuple[np.ndarray, float, float]:
    pil_img = pyautogui.screenshot(region=region)
    img = np.array(pil_img)
    img_h, img_w = img.shape[:2]
    if region:
        ref_w, ref_h = region[2], region[3]
    else:
        ref_w, ref_h = pyautogui.size()
    scale_x = img_w / ref_w if ref_w else 1.0
    scale_y = img_h / ref_h if ref_h else 1.0
    return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY), scale_x, scale_y


def find_template_on_screen(
    template_path: str,
    threshold: float,
    region: Optional[Tuple[int, int, int, int]] = None,
) -> Optional[MatchResult]:
    template = _load_template(template_path, grayscale=True)
    screen, scale_x, scale_y = _screenshot(region)

    result = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
    min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)

    if max_val < threshold:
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
