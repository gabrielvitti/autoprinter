#!/usr/bin/env python3
"""Visual overlay: app cut.plt (red) vs source-alpha contour (green).

Renders both in the plt coordinate frame so we can SEE how the app's cut
relates to the sticker's alpha outline -- exposes rotation/flip/inset at a
glance. Saves overlay.png to samples/ and the Desktop.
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


def parse_plt(text):
    subs, cur = [], []
    for m in _TOKEN.finditer(text):
        cmd, x, y = m.group(1), int(m.group(2)), int(m.group(3))
        if cmd == "U":
            if cur:
                subs.append(np.array(cur, np.int32))
            cur = [(x, y)]
        else:
            cur.append((x, y))
    if cur:
        subs.append(np.array(cur, np.int32))
    return subs


def main():
    sub = parse_plt((GT / "cut.plt").read_text())
    plt_pts = np.vstack(sub)
    PX = plt_pts[:, 0].max() + 80
    PY = plt_pts[:, 1].max() + 80
    # canvas image: plt X = vertical, plt Y = horizontal -> H=PX, W=PY
    canvas = np.zeros((PX, PY, 3), np.uint8)

    # draw app cut in RED (x->row, y->col)
    for s in sub:
        pts = np.stack([s[:, 1], s[:, 0]], axis=1)  # (col,row)->(x,y for cv)
        cv2.polylines(canvas, [pts], False, (0, 0, 255), 2)

    # source alpha contours, transformed with uniform scale + rot90
    cfg = json.loads((PROJ / "canvas.json").read_text())
    el = cfg["elements"][0]
    im = Image.open(PROJ / el["image"]).convert("RGBA")
    alpha = (np.array(im)[:, :, 3] > 8).astype(np.uint8)
    contours, _ = cv2.findContours(alpha, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    contours = [c.reshape(-1, 2) for c in contours if cv2.contourArea(c) > 50]
    allpts = np.vstack(contours)
    ax0, ay0 = allpts[:, 0].min(), allpts[:, 1].min()

    s = 3.185  # plt units per source px (from calibrate.py, long-axis fit)
    px0, py0 = plt_pts[:, 0].min(), plt_pts[:, 1].min()

    def draw(flip_y, color):
        img = canvas.copy()
        for c in contours:
            col = c[:, 0].astype(float)  # image x
            row = c[:, 1].astype(float)  # image y
            plt_x = s * (row - ay0) + px0
            if flip_y:
                W = im.size[0]
                plt_y = s * ((W - col) - ax0) + py0
            else:
                plt_y = s * (col - ax0) + py0
            pts = np.stack([plt_y, plt_x], axis=1).astype(np.int32)
            cv2.polylines(img, [pts], True, color, 2)
        return img

    out_noflip = draw(False, (0, 255, 0))
    out_flip = draw(True, (0, 255, 255))
    # stack side by side
    combo = np.hstack([out_noflip, out_flip])
    outp = HERE / "samples" / "overlay.png"
    cv2.imwrite(str(outp), combo)
    desk = Path("~/Desktop/auto_api_overlay.png").expanduser()
    cv2.imwrite(str(desk), combo)
    print(f"wrote {outp}")
    print(f"wrote {desk}")
    print("LEFT: green=source alpha, no Y-flip | RIGHT: cyan=source alpha, Y-flipped")
    print("RED (both) = app cut.plt. Whichever green/cyan overlaps red is the mapping.")


if __name__ == "__main__":
    main()
