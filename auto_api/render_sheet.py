#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

from PIL import Image


def _as_float(obj: dict, key: str, default: float = 0.0) -> float:
    value = obj.get(key, default)
    return float(value)


def _as_int_round(value: float) -> int:
    return max(1, int(round(value)))


def _parse_argb_hex(text: str | None) -> tuple[int, int, int, int]:
    if not text:
        return (255, 255, 255, 255)
    raw = text.strip().lstrip("#")
    if len(raw) == 8:
        aa, rr, gg, bb = raw[0:2], raw[2:4], raw[4:6], raw[6:8]
        return tuple(int(part, 16) for part in (rr, gg, bb, aa))
    if len(raw) == 6:
        rr, gg, bb = raw[0:2], raw[2:4], raw[4:6]
        return (int(rr, 16), int(gg, 16), int(bb, 16), 255)
    raise ValueError(f"unsupported color format: {text}")


def _resolve_output_size(canvas_info: dict, bg_path: Path | None, element: dict | None) -> tuple[int, int]:
    crop_w = _as_float(canvas_info, "cropWidth", 0.0)
    crop_h = _as_float(canvas_info, "cropHeight", 0.0)
    if crop_w > 0 and crop_h > 0:
        return _as_int_round(crop_w), _as_int_round(crop_h)
    if bg_path and bg_path.exists():
        with Image.open(bg_path) as bg_im:
            return bg_im.size
    if element is not None:
        el_w = _as_float(element, "cropImageW", 0.0)
        el_h = _as_float(element, "cropImageH", 0.0)
        if el_w > 0 and el_h > 0:
            return _as_int_round(el_w), _as_int_round(el_h)
    raise ValueError("unable to determine output size from canvas.json")


def _load_background(project_dir: Path, canvas_info: dict, out_size: tuple[int, int]) -> Image.Image:
    bg_name = canvas_info.get("bgImageName")
    color = _parse_argb_hex(canvas_info.get("backgroundColor"))
    base = Image.new("RGBA", out_size, color)
    if not bg_name:
        return base

    bg_path = project_dir / bg_name
    if not bg_path.exists():
        return base

    bg = Image.open(bg_path).convert("RGBA")
    crop_left = _as_float(canvas_info, "cropLeft", 0.0)
    crop_top = _as_float(canvas_info, "cropTop", 0.0)
    crop_w = _as_float(canvas_info, "cropWidth", float(bg.size[0]))
    crop_h = _as_float(canvas_info, "cropHeight", float(bg.size[1]))
    if crop_w > 0 and crop_h > 0:
        left = int(round(max(0.0, crop_left)))
        top = int(round(max(0.0, crop_top)))
        right = int(round(min(bg.size[0], crop_left + crop_w)))
        bottom = int(round(min(bg.size[1], crop_top + crop_h)))
        if right > left and bottom > top:
            bg = bg.crop((left, top, right, bottom))
    if bg.size != out_size:
        bg = bg.resize(out_size, Image.Resampling.LANCZOS)
    return Image.alpha_composite(base, bg)


def _prepare_element_image(project_dir: Path, el: dict) -> Image.Image:
    src = Image.open(project_dir / el["image"]).convert("RGBA")
    crop_x = _as_float(el, "cropImageX", 0.0)
    crop_y = _as_float(el, "cropImageY", 0.0)
    crop_w = _as_float(el, "cropImageW", float(src.size[0]))
    crop_h = _as_float(el, "cropImageH", float(src.size[1]))
    left = int(round(max(0.0, crop_x)))
    top = int(round(max(0.0, crop_y)))
    right = int(round(min(src.size[0], crop_x + crop_w)))
    bottom = int(round(min(src.size[1], crop_y + crop_h)))
    if right > left and bottom > top:
        src = src.crop((left, top, right, bottom))
    if str(el.get("isHorizontalFlip", "0")) == "1":
        src = src.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if str(el.get("isVerticalFlip", "0")) == "1":
        src = src.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    opacity = max(0.0, min(1.0, _as_float(el, "opacity", 1.0)))
    if opacity < 1.0:
        alpha = src.getchannel("A").point(lambda px: int(round(px * opacity)))
        src.putalpha(alpha)
    return src


def _render_element(base: Image.Image, canvas_info: dict, el: dict) -> None:
    sheet_w_mm = _as_float(canvas_info, "width")
    sheet_h_mm = _as_float(canvas_info, "height")
    if sheet_w_mm <= 0 or sheet_h_mm <= 0:
        raise ValueError("canvas width/height must be positive")

    project_dir = Path(canvas_info["_project_dir"])
    sprite = _prepare_element_image(project_dir, el)
    target_w = _as_int_round(base.size[0] * _as_float(el, "width") / sheet_w_mm)
    target_h = _as_int_round(base.size[1] * _as_float(el, "height") / sheet_h_mm)
    sprite = sprite.resize((target_w, target_h), Image.Resampling.LANCZOS)

    rotation = _as_float(el, "rotation", 0.0)
    if abs(rotation) > 1e-6:
        sprite = sprite.rotate(-rotation, resample=Image.Resampling.BICUBIC, expand=True)

    center_x = base.size[0] * _as_float(el, "centerX") / sheet_w_mm
    center_y = base.size[1] * _as_float(el, "centerY") / sheet_h_mm
    left = int(round(center_x - sprite.size[0] / 2))
    top = int(round(center_y - sprite.size[1] / 2))
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    layer.alpha_composite(sprite, (left, top))
    base.alpha_composite(layer)


def render_sheet(canvas_json: Path, out_path: Path, background_only: bool = False) -> Path:
    cfg = json.loads(canvas_json.read_text())
    canvas_info = dict(cfg["canvasInfo"])
    canvas_info["_project_dir"] = str(canvas_json.parent)
    elements = cfg.get("elements", [])

    bg_name = canvas_info.get("bgImageName")
    bg_path = canvas_json.parent / bg_name if bg_name else None
    out_size = _resolve_output_size(canvas_info, bg_path, elements[0] if elements else None)
    base = _load_background(canvas_json.parent, canvas_info, out_size)

    if not background_only:
        for el in elements:
            image_name = el.get("image")
            if not image_name:
                continue
            _render_element(base, canvas_info, el)

    rgb = Image.alpha_composite(Image.new("RGBA", base.size, (255, 255, 255, 255)), base).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rgb.save(out_path, quality=95)
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--canvas-json", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--background-only", action="store_true")
    args = ap.parse_args()
    render_sheet(
        canvas_json=args.canvas_json,
        out_path=args.out,
        background_only=args.background_only,
    )
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
