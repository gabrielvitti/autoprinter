#!/usr/bin/env python3
"""Watch the Liene app for a real job capture, then render overlay JPGs."""
from __future__ import annotations

import shutil
import time
from datetime import datetime
from pathlib import Path

try:
    from . import overlay_captured
except ImportError:
    import overlay_captured

CONTAINER = Path(
    "~/Library/Containers/com.hannto.photomacos/Data/Library"
).expanduser()
PRINTJOB_ROOT = CONTAINER / "Application Support/com.hannto.photomacos"
PROJECT_ROOT = CONTAINER / "Caches/com.hannto.photomacos/Project"
OUT_ROOT = Path(__file__).resolve().parent / "samples" / "ground_truth"
LATEST = OUT_ROOT / "latest_temporary"


def find_printjob_dirs() -> list[Path]:
    return list(PRINTJOB_ROOT.glob("*/printJob/*"))


def newest_project_page() -> Path | None:
    pages = [p.parent for p in PROJECT_ROOT.glob("*/*/canvas.json")]
    if not pages:
        return None
    return max(pages, key=lambda d: (d / "canvas.json").stat().st_mtime)


def reset_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def snapshot(jobdir: Path) -> Path:
    jobid = jobdir.name
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = OUT_ROOT / f"{stamp}_{jobid}"
    dest.mkdir(parents=True, exist_ok=True)
    reset_dir(LATEST)

    for f in jobdir.iterdir():
        if f.is_file():
            shutil.copy2(f, dest / f.name)
            shutil.copy2(f, LATEST / f.name)

    page = newest_project_page()
    if page:
        for f in page.iterdir():
            if f.is_file():
                shutil.copy2(f, dest / f.name)
                shutil.copy2(f, LATEST / f.name)

    print(f"[{datetime.now():%H:%M:%S}] captured job {jobid} -> {dest}")
    return dest


def wait_for_next_job() -> Path:
    seen: set[str] = {d.name for d in find_printjob_dirs()}
    print("Watching for a new Liene app print job...")
    print(f"  printJob root: {PRINTJOB_ROOT}")
    print("Start ONE real print in the app now.\n")
    while True:
        for d in find_printjob_dirs():
            if d.name in seen:
                continue
            files = list(d.iterdir())
            has_plt = any(f.suffix == ".plt" for f in files)
            has_jpg = any(f.suffix.lower() in (".jpg", ".jpeg") for f in files)
            if has_plt and has_jpg:
                seen.add(d.name)
                return snapshot(d)
        time.sleep(0.2)


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    captured = wait_for_next_job()
    plt_path = captured / "cut.plt"
    images = overlay_captured.candidate_images(captured)
    if not images:
        raise SystemExit(f"captured {captured}, but no candidate sheet images were found")

    out_dir = captured / "overlays"
    written: list[Path] = []
    for image_path in images:
        out_path = out_dir / f"{image_path.stem}_overlay.jpg"
        overlay_captured.render_overlay(image_path=image_path, plt_path=plt_path, out_path=out_path)
        written.append(out_path)
        print(f"wrote {out_path}")
        native_out = out_dir / f"{image_path.stem}_native_overlay.jpg"
        overlay_captured.render_native_overlay(image_path=image_path, out_path=native_out)
        written.append(native_out)
        print(f"wrote {native_out}")
        side_by_side = out_dir / f"{image_path.stem}_side_by_side.jpg"
        overlay_captured.build_side_by_side(out_path, native_out, side_by_side)
        written.append(side_by_side)
        print(f"wrote {side_by_side}")

    contact = overlay_captured.build_contact_sheet(written, out_dir / "contact_sheet.jpg")
    if contact is not None:
        print(f"wrote {contact}")
    print(f"\nLatest captured set: {captured}")
    if LATEST.exists():
        print(f"Latest mirror: {LATEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
