#!/usr/bin/env python3
"""Analyze captured Liene print samples to derive the generator spec.

Parses the matched jpg/plt pairs, the project canvas.json, and the project
PNG assets, then reports the geometry we need to reproduce a print:
  - .plt structure (header, subpath count, coordinate extents)
  - plt-units-per-pixel and rotation relative to the paired jpg
  - canvas.json layout (mm sheet size, element placement, crop)
  - dimensions/roles of the project PNG assets

Run:  .venv/bin/python auto_api/analyze_samples.py
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
PAIRS = HERE / "samples" / "pairs"
PROJECT = HERE / "samples" / "project"

_TOKEN = re.compile(r"([UD])(\d+),(\d+)")


def parse_plt(text: str):
    """Return (header, subpaths) where subpaths is a list of point-lists.

    A new subpath starts at each 'U' (blade up / travel move). 'D' points are
    cutting moves appended to the current subpath.
    """
    header = text[: text.find("U")].strip() if "U" in text else text[:40]
    subpaths: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for m in _TOKEN.finditer(text):
        cmd, x, y = m.group(1), int(m.group(2)), int(m.group(3))
        if cmd == "U":
            if cur:
                subpaths.append(cur)
            cur = [(x, y)]
        else:
            cur.append((x, y))
    if cur:
        subpaths.append(cur)
    return header, subpaths


def extents(subpaths):
    xs = [p[0] for sp in subpaths for p in sp]
    ys = [p[1] for sp in subpaths for p in sp]
    return min(xs), max(xs), min(ys), max(ys)


def analyze_pairs():
    print("=" * 70)
    print("MATCHED jpg / plt PAIRS")
    print("=" * 70)
    for plt in sorted(PAIRS.glob("*.plt")):
        jpg = plt.with_suffix(".jpg")
        text = plt.read_text(errors="replace")
        header, subpaths = parse_plt(text)
        mnx, mxx, mny, mxy = extents(subpaths)
        spanx, spany = mxx - mnx, mxy - mny
        npts = sum(len(sp) for sp in subpaths)
        print(f"\n{plt.name}")
        print(f"  header       : {header!r}")
        print(f"  subpaths     : {len(subpaths)} (separate cut outlines)")
        print(f"  total points : {npts}")
        print(f"  plt X extent : {mnx}..{mxx}  span {spanx}")
        print(f"  plt Y extent : {mny}..{mxy}  span {spany}")
        if jpg.exists():
            w, h = Image.open(jpg).size
            print(f"  jpg size     : {w} x {h} px")
            # plt is landscape-ish, jpg portrait -> test 90-degree rotation:
            # plt_X should map to jpg long side (h), plt_Y to jpg short side (w)
            rx = spanx / h if h else 0
            ry = spany / w if w else 0
            print(f"  units/px (rot90): X/{h}={rx:.3f}  Y/{w}={ry:.3f}"
                  f"   ({'CONSISTENT' if abs(rx - ry) < 0.15 else 'mismatch'})")
            print(f"  => ~{(rx + ry) / 2:.3f} plt-units per image pixel")


def analyze_canvas():
    print("\n" + "=" * 70)
    print("canvas.json LAYOUT")
    print("=" * 70)
    cj = PROJECT / "canvas.json"
    if not cj.exists():
        print("  (no canvas.json)")
        return
    d = json.loads(cj.read_text())
    ci = d.get("canvasInfo", {})
    print("  fileHeader :", d.get("fileHeader"))
    print(f"  sheet      : {ci.get('width')} x {ci.get('height')} {ci.get('unit')}"
          f"  scale={ci.get('scale')}  bg={ci.get('backgroundColor')}")
    print(f"  bgImage    : {ci.get('bgImageName')}")
    print(f"  crop       : left={ci.get('cropLeft')} top={ci.get('cropTop')} "
          f"w={ci.get('cropWidth')} h={ci.get('cropHeight')}")
    for i, e in enumerate(d.get("elements", [])):
        print(f"  element[{i}] : type={e.get('type')} image={e.get('image')} "
              f"cutOutType={e.get('cutOutType')}")
        print(f"     center   : ({e.get('centerX')}, {e.get('centerY')}) mm")
        print(f"     size     : {e.get('width')} x {e.get('height')} mm  "
              f"rot={e.get('rotation')} scale={e.get('scale')}")
        print(f"     cropImage: {e.get('cropImageW')} x {e.get('cropImageH')} "
              f"@({e.get('cropImageX')},{e.get('cropImageY')}) "
              f"rot={e.get('cropImageRotation')}")


def analyze_assets():
    print("\n" + "=" * 70)
    print("PROJECT PNG ASSETS")
    print("=" * 70)
    for png in sorted(PROJECT.glob("*.png")):
        try:
            im = Image.open(png)
            w, h = im.size
            mode = im.mode
            alpha = "has-alpha" if mode in ("RGBA", "LA") or "transparency" in im.info else "opaque"
        except Exception as exc:  # noqa
            print(f"  {png.name}: ERROR {exc}")
            continue
        print(f"  {png.name:28s} {w:5d} x {h:5d}  {mode:5s}  {alpha}  "
              f"ratio={w / h:.3f}")


if __name__ == "__main__":
    analyze_pairs()
    analyze_canvas()
    analyze_assets()
