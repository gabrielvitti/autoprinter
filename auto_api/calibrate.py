#!/usr/bin/env python3
"""Reverse-engineer the plt transform from a matched triple.

Given a source sticker PNG (with alpha), the canvas.json layout, and the app's
resulting cut.plt, solve the mapping  source-PNG-pixels -> plt-units  and
measure the inward inset the app applies.

Establishes, for the generator:
  - plt units per mm (and per source pixel)
  - the axis mapping / rotation (plt X <-> which image axis)
  - the origin/translation
  - the inset distance (how far inside the alpha edge the cut runs)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
PROJ = HERE / "samples" / "project"
GT = HERE / "samples" / "ground_truth" / "latest_temporary"

_TOKEN = re.compile(r"([UD])(\d+),(\d+)")


def parse_plt(text: str):
    subpaths, cur = [], []
    for m in _TOKEN.finditer(text):
        cmd, x, y = m.group(1), int(m.group(2)), int(m.group(3))
        if cmd == "U":
            if cur:
                subpaths.append(np.array(cur))
            cur = [(x, y)]
        else:
            cur.append((x, y))
    if cur:
        subpaths.append(np.array(cur))
    return subpaths


def bbox(points):  # points: Nx2
    return points[:, 0].min(), points[:, 0].max(), points[:, 1].min(), points[:, 1].max()


def main():
    canvas = json.loads((PROJ / "canvas.json").read_text())
    sheet_w = float(canvas["canvasInfo"]["width"])   # mm
    sheet_h = float(canvas["canvasInfo"]["height"])  # mm
    el = canvas["elements"][0]
    src_name = el["image"]
    el_w_mm, el_h_mm = float(el["width"]), float(el["height"])
    cx_mm, cy_mm = float(el["centerX"]), float(el["centerY"])

    # --- source sticker alpha ---
    src = PROJ / src_name
    im = Image.open(src).convert("RGBA")
    W, H = im.size
    alpha = np.array(im)[:, :, 3]
    mask = (alpha > 8).astype(np.uint8)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    contours = [c.reshape(-1, 2) for c in contours if cv2.contourArea(c) > 50]
    allpts = np.vstack(contours)
    ax0, ay0 = allpts[:, 0].min(), allpts[:, 1].min()
    ax1, ay1 = allpts[:, 0].max(), allpts[:, 1].max()

    print("=" * 68)
    print("SOURCE STICKER  ", src_name)
    print(f"  png size        : {W} x {H} px  ({len(contours)} alpha contour(s))")
    print(f"  alpha bbox px   : x {ax0}..{ax1} (w {ax1-ax0})  "
          f"y {ay0}..{ay1} (h {ay1-ay0})")
    print(f"  placed on sheet : {el_w_mm:.2f} x {el_h_mm:.2f} mm  "
          f"center ({cx_mm:.2f},{cy_mm:.2f})  sheet {sheet_w}x{sheet_h}mm")
    # px<->mm for the source image (element scaling)
    pxmm_x = W / el_w_mm
    pxmm_y = H / el_h_mm
    print(f"  source px/mm    : x {pxmm_x:.3f}  y {pxmm_y:.3f}")

    # --- app cut.plt ---
    sub = parse_plt((GT / "cut.plt").read_text())
    plt_pts = np.vstack(sub)
    px0, px1, py0, py1 = bbox(plt_pts)
    print("\n" + "=" * 68)
    print("APP cut.plt")
    print(f"  subpaths        : {len(sub)}  points {len(plt_pts)}")
    print(f"  plt X extent    : {px0}..{px1} (span {px1-px0})")
    print(f"  plt Y extent    : {py0}..{py1} (span {py1-py0})")

    # --- solve scale under 90-degree rotation ---
    # Hypothesis: plt X axis == sheet vertical (image height/Y), plt Y == image X.
    alpha_w_px = ax1 - ax0
    alpha_h_px = ay1 - ay0
    plt_spanX = px1 - px0
    plt_spanY = py1 - py0
    s_XoverH = plt_spanX / alpha_h_px  # plt-units per source-px (vertical)
    s_YoverW = plt_spanY / alpha_w_px  # plt-units per source-px (horizontal)
    print("\n" + "=" * 68)
    print("SCALE (rot90 hypothesis: plt_X<-imgY, plt_Y<-imgX)")
    print(f"  plt units / src px : X/H {s_XoverH:.4f}   Y/W {s_YoverW:.4f}"
          f"   ({'CONSISTENT' if abs(s_XoverH-s_YoverW) < 0.1 else 'MISMATCH'})")
    s = (s_XoverH + s_YoverW) / 2
    print(f"  => {s:.4f} plt-units per source pixel")
    print(f"  => {s * pxmm_x:.3f} plt-units per mm (via x)  "
          f"{s * pxmm_y:.3f} (via y)")

    # --- inset estimate: map alpha bbox -> plt frame, compare spans ---
    print("\n" + "=" * 68)
    print("INSET ESTIMATE")
    print(f"  alpha span mapped : X {alpha_h_px*s:.1f}  Y {alpha_w_px*s:.1f}  (plt units)")
    print(f"  app plt span      : X {plt_spanX}      Y {plt_spanY}")
    dX = (alpha_h_px * s - plt_spanX) / 2
    dY = (alpha_w_px * s - plt_spanY) / 2
    print(f"  half-diff (inset) : X {dX:.1f}  Y {dY:.1f}  plt units "
          f"(~{dX/(s*pxmm_x):.3f}mm / ~{dY/(s*pxmm_y):.3f}mm each side)")


if __name__ == "__main__":
    main()
