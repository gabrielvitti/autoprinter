#!/usr/bin/env python3
"""Overlay a captured app-generated cut.plt over the captured sheet image.

This is for real jobs captured from the Liene app, not for the native dylib
preview path. The app's final PLT is mapped back into sheet space with a bbox
fit and mirrored over the x-axis for viewing.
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
DEFAULT_CAPTURE_DIR = HERE / "samples" / "ground_truth" / "latest_temporary"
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


def candidate_images(capture_dir: Path) -> list[Path]:
    print_png = capture_dir / "print.png"
    if print_png.exists():
        return [print_png]
    out: list[Path] = []
    for path in sorted(capture_dir.iterdir()):
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        if path.name.startswith("thumbnail_ratio_"):
            continue
        out.append(path)
    return out


def render_overlay(image_path: Path, plt_path: Path, out_path: Path) -> Path:
    base_rgba = Image.open(image_path).convert("RGBA")
    width, height = base_rgba.size
    base = Image.alpha_composite(Image.new("RGBA", base_rgba.size, (255, 255, 255, 255)), base_rgba)
    canvas = cv2.cvtColor(np.array(base.convert("RGB")), cv2.COLOR_RGB2BGR)

    plt_subpaths = fit_plt_to_image(parse_plt(plt_path.read_text()), width, height)
    cv2.polylines(canvas, plt_subpaths, True, (0, 0, 255), 2)

    cv2.rectangle(canvas, (12, 12), (355, 52), (255, 255, 255), -1)
    cv2.rectangle(canvas, (12, 12), (355, 52), (40, 40, 40), 1)
    cv2.putText(canvas, "RED captured app cut.plt over sheet", (24, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 220), 2)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    return out_path


def render_native_overlay(
    image_path: Path,
    out_path: Path,
    media_type: int = plt_native.DEFAULT_MEDIA_TYPE,
    dilation: float = -1.0,
    angle: float = 0.0,
    kp: float = plt_native.DEFAULT_KP,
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
    cv2.polylines(canvas, plt_subpaths, True, (255, 0, 0), 2)

    cv2.rectangle(canvas, (12, 12), (430, 52), (255, 255, 255), -1)
    cv2.rectangle(canvas, (12, 12), (430, 52), (40, 40, 40), 1)
    cv2.putText(canvas, "BLUE native wrapper cut over sheet", (24, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (220, 80, 0), 2)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    return out_path


def build_side_by_side(left_path: Path, right_path: Path, out_path: Path) -> Path:
    left = cv2.imread(str(left_path))
    right = cv2.imread(str(right_path))
    if left is None or right is None:
        raise RuntimeError("failed to load overlay images for side-by-side view")

    height = max(left.shape[0], right.shape[0])
    def pad(img: np.ndarray) -> np.ndarray:
        if img.shape[0] == height:
            return img
        pad_h = height - img.shape[0]
        pad = np.full((pad_h, img.shape[1], 3), 255, dtype=np.uint8)
        return np.vstack([img, pad])

    combo = np.hstack([pad(left), pad(right)])
    cv2.imwrite(str(out_path), combo, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    return out_path


def build_contact_sheet(images: list[Path], out_path: Path) -> Path | None:
    if not images:
        return None

    thumbs: list[np.ndarray] = []
    width = 540
    for path in images:
        img = cv2.imread(str(path))
        if img is None:
            continue
        h, w = img.shape[:2]
        new_h = int(round(h * (width / w)))
        resized = cv2.resize(img, (width, new_h), interpolation=cv2.INTER_AREA)
        label_h = 42
        labeled = np.full((new_h + label_h, width, 3), 255, dtype=np.uint8)
        labeled[label_h:, :, :] = resized
        cv2.putText(labeled, path.name, (16, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (30, 30, 30), 2)
        thumbs.append(labeled)

    if not thumbs:
        return None

    max_w = max(img.shape[1] for img in thumbs)
    padded: list[np.ndarray] = []
    for img in thumbs:
        if img.shape[1] < max_w:
            pad = np.full((img.shape[0], max_w - img.shape[1], 3), 255, dtype=np.uint8)
            img = np.hstack([img, pad])
        padded.append(img)
    sheet = np.vstack(padded)
    cv2.imwrite(str(out_path), sheet, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--capture-dir", type=Path, default=DEFAULT_CAPTURE_DIR)
    ap.add_argument("--plt", type=Path, help="optional explicit cut.plt path")
    ap.add_argument("--image", type=Path, action="append", help="explicit image(s) to overlay")
    ap.add_argument("--with-native", action="store_true", help="also generate native-wrapper overlay and side-by-side")
    args = ap.parse_args()

    capture_dir = args.capture_dir
    plt_path = args.plt or (capture_dir / "cut.plt")
    if not plt_path.exists():
        raise SystemExit(f"missing PLT: {plt_path}")

    images = args.image or candidate_images(capture_dir)
    if not images:
        raise SystemExit(f"no candidate sheet images found in {capture_dir}")

    out_dir = capture_dir / "overlays"
    written: list[Path] = []
    for image_path in images:
        out_path = out_dir / f"{image_path.stem}_overlay.jpg"
        render_overlay(image_path=image_path, plt_path=plt_path, out_path=out_path)
        written.append(out_path)
        print(f"wrote {out_path}")
        if args.with_native:
            native_out = out_dir / f"{image_path.stem}_native_overlay.jpg"
            render_native_overlay(image_path=image_path, out_path=native_out)
            written.append(native_out)
            print(f"wrote {native_out}")
            side_by_side = out_dir / f"{image_path.stem}_side_by_side.jpg"
            build_side_by_side(out_path, native_out, side_by_side)
            written.append(side_by_side)
            print(f"wrote {side_by_side}")

    contact = build_contact_sheet(written, out_dir / "contact_sheet.jpg")
    if contact is not None:
        print(f"wrote {contact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
