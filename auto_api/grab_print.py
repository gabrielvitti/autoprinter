#!/usr/bin/env python3
"""Capture one fully-matched Liene print 'triple' for reverse-engineering.

When you run a print in the Liene app, the app writes:
  - <userId>/printJob/<jobId>/<jobId>.jpg   (composited sheet that prints)
  - <userId>/printJob/<jobId>/cut.plt       (the cut contour)
and keeps a live project asset folder:
  - Caches/.../Project/<proj>/<page>/{canvas.json, bg png, sticker png, ...}

The printJob folder survives for the whole print (~minutes) and is only
deleted on completion, so we just watch for it to appear and snapshot
EVERYTHING (printJob files + the current project folder) into
samples/ground_truth/<jobId>/. That gives us source PNG + canvas.json +
resulting cut.plt from the same print, which is what we need to calibrate the
exact plt-units/mm and the 1-unit inset.

Run this, then start ONE print in the Liene app. Ctrl-C when captured.
"""
from __future__ import annotations

import shutil
import time
from datetime import datetime
from pathlib import Path

CONTAINER = Path(
    "~/Library/Containers/com.hannto.photomacos/Data/Library"
).expanduser()
PRINTJOB_ROOT = CONTAINER / "Application Support/com.hannto.photomacos"
PROJECT_ROOT = CONTAINER / "Caches/com.hannto.photomacos/Project"
OUT = Path(__file__).resolve().parent / "samples" / "ground_truth"


def find_printjob_dirs():
    return list(PRINTJOB_ROOT.glob("*/printJob/*"))


def newest_project_page():
    pages = [p.parent for p in PROJECT_ROOT.glob("*/*/canvas.json")]
    if not pages:
        return None
    return max(pages, key=lambda d: (d / "canvas.json").stat().st_mtime)


def snapshot(jobdir: Path):
    jobid = jobdir.name
    dest = OUT / jobid
    dest.mkdir(parents=True, exist_ok=True)
    # 1) printJob files (jpg + cut.plt)
    for f in jobdir.iterdir():
        if f.is_file():
            shutil.copy2(f, dest / f.name)
    # 2) the current project asset folder (bg + sticker + canvas.json)
    page = newest_project_page()
    if page:
        pdest = dest / "project"
        pdest.mkdir(exist_ok=True)
        for f in page.iterdir():
            if f.is_file():
                shutil.copy2(f, pdest / f.name)
    files = sorted(p.name for p in dest.rglob("*") if p.is_file())
    print(f"[{datetime.now():%H:%M:%S}] CAPTURED job {jobid} -> {dest}")
    for f in files:
        print(f"    {f}")
    return dest


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    seen: set[str] = {d.name for d in find_printjob_dirs()}
    print("Watching for a new print job...")
    print(f"  printJob root: {PRINTJOB_ROOT}")
    print("Start ONE print in the Liene app now. Ctrl-C to stop.\n")
    while True:
        for d in find_printjob_dirs():
            if d.name in seen:
                continue
            # ensure the pair is actually written before snapshotting
            has_plt = any(f.suffix == ".plt" for f in d.iterdir())
            has_jpg = any(f.suffix in (".jpg", ".jpeg") for f in d.iterdir())
            if has_plt and has_jpg:
                seen.add(d.name)
                snapshot(d)
                print("\nGot a matched triple. You can Ctrl-C, or keep it "
                      "running to capture more.\n")
        time.sleep(0.2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
