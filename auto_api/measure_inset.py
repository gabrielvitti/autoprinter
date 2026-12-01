#!/usr/bin/env python3
"""Measure the exact inward inset the app applies to the cut -- robustly.

The naive approach (assume a fixed plt/px scale, centroid-align, measure gap)
is swamped by scale error: a 7% scale mismatch over a 1500-unit blob is ~100
units ~= 2.5mm of fake gap, far bigger than the ~1mm inset we're hunting.

Key insight: an inward inset moves each blob's EDGE inward but leaves its
CENTROID fixed. So the constellation of blob centroids maps from source-px to
plt by a pure similarity (scale + rotation + translation) with NO inset
contamination. We fit that similarity (Umeyama) via ICP on the centroids --
which also nails the blob correspondence -- then apply it to the full contours
and measure the residual signed normal gap. That gap IS the inset.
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

UNITS_PER_MM = 41.428  # from calibrate.py


def parse_plt(text):
    subs, cur = [], []
    for m in _TOKEN.finditer(text):
        cmd, x, y = m.group(1), int(m.group(2)), int(m.group(3))
        if cmd == "U":
            if cur:
                subs.append(np.array(cur, float))
            cur = [(x, y)]
        else:
            cur.append((x, y))
    if cur:
        subs.append(np.array(cur, float))
    return subs


def umeyama(src, dst):
    """Least-squares similarity (scale s, rotation R, translation t) mapping
    src -> dst.  src,dst: N x 2.  Returns (s, R, t)."""
    n = src.shape[0]
    mu_s = src.mean(0)
    mu_d = dst.mean(0)
    sc = src - mu_s
    dc = dst - mu_d
    cov = (dc.T @ sc) / n
    U, D, Vt = np.linalg.svd(cov)
    S = np.eye(2)
    if np.linalg.det(U) * np.linalg.det(Vt) < 0:
        S[-1, -1] = -1
    R = U @ S @ Vt
    var_s = (sc ** 2).sum() / n
    s = (D * np.diag(S)).sum() / var_s
    t = mu_d - s * R @ mu_s
    return s, R, t


def apply_sim(pts, s, R, t):
    return (s * (R @ pts.T)).T + t


def poly_area(poly):
    return abs(cv2.contourArea(poly.astype(np.float32)))


def signed_gap(cut, alpha):
    """Median nearest-point distance from cut vertices to the alpha polygon,
    signed +inside if alpha encloses more area than cut (cut is inset)."""
    d = np.sqrt(((cut[:, None, :] - alpha[None, :, :]) ** 2).sum(-1)).min(1)
    gap = float(np.median(d))
    return gap if poly_area(alpha) > poly_area(cut) else -gap


def main():
    cut_sub = [c for c in parse_plt((GT / "cut.plt").read_text()) if len(c) >= 4]
    cut_cent = np.array([c.mean(0) for c in cut_sub])  # (plt_x, plt_y)

    cfg = json.loads((PROJ / "canvas.json").read_text())
    im = Image.open(PROJ / cfg["elements"][0]["image"]).convert("RGBA")
    alpha = (np.array(im)[:, :, 3] > 8).astype(np.uint8)
    contours, _ = cv2.findContours(alpha, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    contours = [c.reshape(-1, 2) for c in contours if cv2.contourArea(c) > 50]
    # alpha contour points in (row, col) so axis-order matches (plt_x, plt_y)
    alpha_rc = [np.stack([c[:, 1].astype(float), c[:, 0].astype(float)], 1)
                for c in contours]
    alpha_cent = np.array([a.mean(0) for a in alpha_rc])

    # --- ICP on centroids to get the inset-free similarity ---
    # init: rough uniform scale + global centroid shift
    s = 3.3
    R = np.eye(2)
    t = cut_cent.mean(0) - s * alpha_cent.mean(0)
    match = None
    for _ in range(12):
        mapped = apply_sim(alpha_cent, s, R, t)
        # match each cut blob to nearest mapped alpha blob
        d = np.sqrt(((cut_cent[:, None] - mapped[None]) ** 2).sum(-1))
        match = d.argmin(1)
        s, R, t = umeyama(alpha_cent[match], cut_cent)

    ang = np.degrees(np.arctan2(R[1, 0], R[0, 0]))
    print(f"cut blobs {len(cut_sub)}   alpha blobs {len(alpha_rc)}")
    print(f"fitted similarity: scale {s:.4f} plt/px  rot {ang:+.2f} deg  "
          f"({s * 12.551:.3f} plt/mm)")
    resid = np.linalg.norm(apply_sim(alpha_cent[match], s, R, t) - cut_cent, axis=1)
    print(f"centroid fit residual: median {np.median(resid):.1f}  "
          f"max {resid.max():.1f} plt units\n")

    print(f"{'cut#':>4} {'pts':>4} {'a#':>3} {'gap_u':>7} {'gap_mm':>7} {'sign':>5}")
    insets = []
    for i, cs in enumerate(cut_sub):
        j = int(match[i])
        ap = apply_sim(alpha_rc[j], s, R, t)
        gap = signed_gap(cs, ap)
        insets.append(gap)
        print(f"{i:>4} {len(cs):>4} {j:>3} {gap:>7.1f} "
              f"{gap / UNITS_PER_MM:>7.3f} {'+in' if gap > 0 else '-out':>5}")

    arr = np.array(insets)
    inside = arr[arr > 0]
    print("\n" + "=" * 52)
    print(f"median inset (all)    : {np.median(arr):.1f} u = "
          f"{np.median(arr) / UNITS_PER_MM:.3f} mm")
    if len(inside):
        print(f"median inset (inside) : {np.median(inside):.1f} u = "
              f"{np.median(inside) / UNITS_PER_MM:.3f} mm")
    print(f"cut inside alpha      : {(arr > 0).sum()}/{len(arr)} blobs")


if __name__ == "__main__":
    main()
