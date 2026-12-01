#!/usr/bin/env python3
"""Generate a Liene-app-compatible cut.plt from a source sticker PNG + canvas.json.

Pipeline (all reverse-engineered from captured triples in samples/ground_truth/):

  1. Load the element's source PNG alpha channel, threshold it.
  2. Erode inward by INSET_MM using a distance transform (uniform Minkowski
     erosion of the alpha silhouette) -- measured empirically at ~1.3-1.5mm
     across two different sticker sheets.
  3. Simplify each resulting contour (approxPolyDP) to a sane point count --
     real cut.plt subpaths run ~75-100 pts for a quarter-sheet-sized blob, not
     thousands of raw pixel-contour points.
  4. Map source-px -> sheet-mm using the element's canvas.json placement
     (center, width/height; rotation=0 handled, nonzero rotation TODO).
  5. Map sheet-mm -> plt units: axis swap (plt_x <- sheet-Y/vertical,
     plt_y <- sheet-X/horizontal) * UNITS_PER_MM.
  6. Mirror across the sheet's X axis -- confirmed necessary by directly
     overlaying generated cuts against the real device's own alpha layer;
     residual dropped ~7x once this flip was applied.
  7. Apply the printer's notch-calibration affine (shift + independent x/y
     stretch + rotation). This is a CALIBRATION placeholder (identity) until
     real 4-point notch-calibration data is supplied -- see CalibrationParams.
  8. Emit "IN VER0.1.0 KP42 " header, per-subpath "U x0,y0 D x0,y0 D x1,y1 ..."
     (first D always repeats the U point -- matches every captured sample),
     integer coordinates, trailing park move + " @ " footer.

None of this has been validated against a real print yet -- see
validate_generator.py to compare a generated cut.plt against a real captured
one for the same source PNG before ever sending this to a physical printer.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# --- calibrated constants (see auto_api/calibrate.py, measure_inset.py) ---
UNITS_PER_MM = 41.428
INSET_MM = 1.35          # median of the two measured jobs (1.11mm, 1.48mm)
APPROX_EPSILON_PX = 2.0  # contour simplification tolerance, source-px units


@dataclass
class CalibrationParams:
    """Printer notch-calibration affine: shift + independent x/y stretch + rotation.

    Applied AFTER the mirror, directly in plt-unit space. Defaults to identity
    (no correction) until real 4-point notch-calibration data is supplied.
    dx/dy are in plt units, rotation_deg in degrees, sx/sy are unitless scale
    factors applied along the (already axis-swapped) plt x/y axes.
    """
    sx: float = 1.0
    sy: float = 1.0
    rotation_deg: float = 0.0
    dx: float = 0.0
    dy: float = 0.0

    def apply(self, pts: np.ndarray) -> np.ndarray:
        """pts: N x 2 array of (plt_x, plt_y). Returns transformed copy."""
        th = np.radians(self.rotation_deg)
        R = np.array([[np.cos(th), -np.sin(th)], [np.sin(th), np.cos(th)]])
        scaled = pts * np.array([self.sx, self.sy])
        rotated = scaled @ R.T
        return rotated + np.array([self.dx, self.dy])

    @classmethod
    def from_notches(cls, expected_mm: np.ndarray, actual_mm: np.ndarray):
        """Solve sx, sy, rotation, dx, dy from >=2 (expected -> actual) notch
        pairs, both as N x 2 arrays of (x_mm, y_mm) sheet coordinates.

        NOTE: this fits a single rotation shared by both axes with independent
        x/y scale (matches the "shift+stretch+rotation, no shear" model that
        best explained the measured job data -- see measure_inset.py history).
        """
        exp = np.asarray(expected_mm, float) * UNITS_PER_MM
        act = np.asarray(actual_mm, float) * UNITS_PER_MM
        best = None
        for theta_deg in np.arange(-15, 15, 0.01):
            th = np.radians(theta_deg)
            Rm = np.array([[np.cos(th), -np.sin(th)], [np.sin(th), np.cos(th)]])
            u = (Rm.T @ act.T).T
            sx, cx = np.polyfit(exp[:, 0], u[:, 0], 1)
            sy, cy = np.polyfit(exp[:, 1], u[:, 1], 1)
            pred = (Rm @ np.stack([sx * exp[:, 0] + cx, sy * exp[:, 1] + cy], 1).T).T
            err = np.sqrt(((pred - act) ** 2).sum(-1)).mean()
            if best is None or err < best[0]:
                best = (err, theta_deg, sx, sy, cx, cy, Rm)
        err, theta_deg, sx, sy, cx, cy, Rm = best
        d = Rm @ np.array([cx, cy])
        return cls(sx=sx, sy=sy, rotation_deg=theta_deg, dx=d[0], dy=d[1]), err


@dataclass
class SheetLayout:
    sheet_w_mm: float
    sheet_h_mm: float


def load_element(canvas_json: Path, element_index: int = 0):
    cfg = json.loads(Path(canvas_json).read_text())
    ci = cfg["canvasInfo"]
    sheet = SheetLayout(float(ci["width"]), float(ci["height"]))
    el = cfg["elements"][element_index]
    png_path = Path(canvas_json).parent / el["image"]
    return sheet, el, png_path


def alpha_inset_contours(png_path: Path, el_w_mm: float, el_h_mm: float,
                          inset_mm: float = INSET_MM,
                          epsilon_px: float = APPROX_EPSILON_PX):
    """Return list of (col,row) source-px polygons: the alpha silhouette eroded
    inward by inset_mm and simplified."""
    im = Image.open(png_path).convert("RGBA")
    W, H = im.size
    alpha = (np.array(im)[:, :, 3] > 8).astype(np.uint8)

    px_per_mm_x = W / el_w_mm
    px_per_mm_y = H / el_h_mm
    inset_px = inset_mm * (px_per_mm_x + px_per_mm_y) / 2

    filled = np.zeros_like(alpha)
    cnts, _ = cv2.findContours(alpha, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cnts = [c for c in cnts if cv2.contourArea(c) > 50]
    cv2.drawContours(filled, cnts, -1, 1, -1)

    dt = cv2.distanceTransform(filled, cv2.DIST_L2, 5)
    eroded = (dt >= inset_px).astype(np.uint8)

    out_cnts, _ = cv2.findContours(eroded, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    polys = []
    for c in out_cnts:
        if cv2.contourArea(c) < 50:
            continue
        simplified = cv2.approxPolyDP(c, epsilon_px, True).reshape(-1, 2)
        if len(simplified) >= 4:
            polys.append(simplified.astype(float))  # (col,row) source px
    return polys, (W, H)


def px_to_sheet_mm(poly_px, W, H, el, ):
    """poly_px: N x 2 (col,row) in source px. Returns N x 2 (mm_x, mm_y) sheet coords.
    Assumes rotation=0, scale=1 (matches our validated sample); raises otherwise."""
    if abs(float(el.get("rotation", 0.0))) > 1e-6:
        raise NotImplementedError("nonzero element rotation not yet handled")
    cx_mm, cy_mm = float(el["centerX"]), float(el["centerY"])
    el_w_mm, el_h_mm = float(el["width"]), float(el["height"])
    col, row = poly_px[:, 0], poly_px[:, 1]
    mm_x = cx_mm - el_w_mm / 2 + col * (el_w_mm / W)
    mm_y = cy_mm - el_h_mm / 2 + row * (el_h_mm / H)
    return np.stack([mm_x, mm_y], axis=1)


def sheet_mm_to_plt(mm_xy, sheet: SheetLayout, calib: CalibrationParams):
    """mm_xy: N x 2 (mm_x, mm_y) sheet coords -> plt units, with axis-swap,
    mirror-across-X, and calibration affine applied."""
    mm_x, mm_y = mm_xy[:, 0], mm_xy[:, 1]
    plt_x = mm_y * UNITS_PER_MM   # sheet-Y (vertical/height) -> plt X
    plt_y = mm_x * UNITS_PER_MM   # sheet-X (horizontal/width) -> plt Y
    # mirror across the sheet's X axis (confirmed necessary empirically)
    xflip = sheet.sheet_h_mm * UNITS_PER_MM
    plt_x = xflip - plt_x
    pts = np.stack([plt_x, plt_y], axis=1)
    return calib.apply(pts)


def format_plt(subpaths_plt) -> str:
    """subpaths_plt: list of N_i x 2 float arrays of plt (x,y). Emits the exact
    observed format: header, per-subpath 'U x0,y0 D x0,y0 D x1,y1 ...', a
    trailing park move, and the '@' EOF marker."""
    lines = ["IN VER0.1.0 KP42 "]
    for sp in subpaths_plt:
        pts = np.round(sp).astype(int)
        x0, y0 = pts[0]
        toks = [f"U{x0},{y0}", f"D{x0},{y0}"]
        for x, y in pts[1:]:
            toks.append(f"D{x},{y}")
        lines.append(" ".join(toks) + " ")
    # park move: matches observed trailing "U<x>,0" pattern (park at row edge)
    if subpaths_plt:
        last_x = int(round(subpaths_plt[-1][-1, 0]))
        lines.append(f"U{last_x},0  @ ")
    else:
        lines.append("@ ")
    return "".join(lines)


def generate(canvas_json: Path, out_plt: Path, element_index: int = 0,
             inset_mm: float = INSET_MM,
             calib: CalibrationParams | None = None) -> str:
    calib = calib or CalibrationParams()
    sheet, el, png_path = load_element(canvas_json, element_index)
    polys, (W, H) = alpha_inset_contours(png_path, float(el["width"]), float(el["height"]),
                                          inset_mm=inset_mm)
    subpaths_plt = []
    for poly in polys:
        mm = px_to_sheet_mm(poly, W, H, el)
        plt_pts = sheet_mm_to_plt(mm, sheet, calib)
        subpaths_plt.append(plt_pts)
    text = format_plt(subpaths_plt)
    Path(out_plt).write_text(text)
    return text


if __name__ == "__main__":
    HERE = Path(__file__).resolve().parent
    canvas_json = HERE / "samples" / "project" / "canvas.json"
    out = HERE / "samples" / "generated_cut.plt"
    text = generate(canvas_json, out)
    print(f"wrote {out}  ({len(text)} bytes)")
