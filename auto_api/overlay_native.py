#!/usr/bin/env python3
"""Overlay Liene's native cut output over the source PNG and save a JPG preview.

Red:
  final native PLT path, mapped back into image space with a bbox fit
Green:
  native binary-mask contour in the source image's exact pixel space

The green contour is exact in image space. The red contour is the final cut
path preview and is slightly approximate because the native generator applies
post-mask transforms/extensions in PLT space and we do not yet have its exact
inverse mapping.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

try:
    from . import plt_native
except ImportError:
    import plt_native

HERE = Path(__file__).resolve().parent
DEFAULT_IMAGE = HERE / "samples" / "project" / "c9716053d7c746a.png"
DEFAULT_OUT = HERE / "samples" / "native_overlay.jpg"
TOKEN = re.compile(r"([UD])(-?\d+),(-?\d+)")


def parse_plt(text: str) -> list[np.ndarray]:
    subs: list[np.ndarray] = []
    cur: list[tuple[int, int]] = []
    for match in TOKEN.finditer(text):
        cmd, x, y = match.group(1), int(match.group(2)), int(match.group(3))
        if cmd == "U":
            if cur:
                subs.append(np.array(cur, dtype=np.float32))
            cur = [(x, y)]
        else:
            cur.append((x, y))
    if cur:
        subs.append(np.array(cur, dtype=np.float32))
    return subs


def fit_plt_to_image(subpaths: list[np.ndarray], width: int, height: int) -> list[np.ndarray]:
    all_pts = np.vstack(subpaths)
    min_x, min_y = all_pts.min(axis=0)
    max_x, max_y = all_pts.max(axis=0)
    span_x = max(max_x - min_x, 1.0)
    span_y = max(max_y - min_y, 1.0)

    out: list[np.ndarray] = []
    for pts in subpaths:
        rows = (pts[:, 0] - min_x) / span_x * (height - 1)
        rows = (height - 1) - rows
        cols = (pts[:, 1] - min_y) / span_y * (width - 1)
        out.append(np.stack([cols, rows], axis=1).astype(np.int32))
    return out


def alpha_contours(image_path: Path) -> list[np.ndarray]:
    im = Image.open(image_path).convert("RGBA")
    alpha = (np.array(im)[:, :, 3] > 8).astype(np.uint8)
    contours, _ = cv2.findContours(alpha, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    return [c.reshape(-1, 2).astype(np.int32) for c in contours if cv2.contourArea(c) > 20]


def render_overlay(
    image_path: Path,
    out_path: Path,
    media_type: int,
    dilation: float,
    angle: float,
    kp: float,
) -> Path:
    base_rgba = Image.open(image_path).convert("RGBA")
    width, height = base_rgba.size
    base = Image.alpha_composite(Image.new("RGBA", base_rgba.size, (255, 255, 255, 255)), base_rgba)
    canvas = cv2.cvtColor(np.array(base.convert("RGB")), cv2.COLOR_RGB2BGR)

    plt_text = plt_native.generate_from_file(
        image_path=image_path,
        media_type=media_type,
        dilation=dilation,
        angle=angle,
        kp=kp,
    )
    plt_subpaths = fit_plt_to_image(parse_plt(plt_text), width, height)
    mask = plt_native.get_binary_mask_from_file(image_path)
    mask_im = np.frombuffer(mask.data, dtype=np.uint8).reshape(mask.height, mask.width, mask.channels)
    if mask.channels > 1:
        mask_im = mask_im[:, :, 0]
    mask_contours, _ = cv2.findContours(mask_im, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    mask_contours = [c for c in mask_contours if cv2.contourArea(c) > 20]

    cv2.polylines(canvas, mask_contours, True, (0, 180, 0), 2)
    cv2.polylines(canvas, plt_subpaths, True, (0, 0, 255), 2)

    # Small legend block in the corner so the JPG is self-explanatory.
    cv2.rectangle(canvas, (12, 12), (330, 78), (255, 255, 255), -1)
    cv2.rectangle(canvas, (12, 12), (330, 78), (40, 40, 40), 1)
    cv2.putText(canvas, "GREEN native binary mask", (24, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 140, 0), 2)
    cv2.putText(canvas, "RED final native PLT preview", (24, 64), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 220), 2)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, default=DEFAULT_IMAGE)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--media-type", type=int, default=plt_native.DEFAULT_MEDIA_TYPE)
    ap.add_argument("--dilation", type=float, default=-1.0)
    ap.add_argument("--angle", type=float, default=0.0)
    ap.add_argument("--kp", type=float, default=plt_native.DEFAULT_KP)
    args = ap.parse_args()

    out = render_overlay(
        image_path=args.image,
        out_path=args.out,
        media_type=args.media_type,
        dilation=args.dilation,
        angle=args.angle,
        kp=args.kp,
    )
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
