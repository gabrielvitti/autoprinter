#!/usr/bin/env python3
"""Stage a Liene print job on disk, with optional queue DB insertion.

This module now serves two related flows:

  1. Stage a new folder:
       <container>/<userId>/printJob/<jobId>/<jobId>.jpg
       <container>/<userId>/printJob/<jobId>/cut.plt
  2. Optionally insert one row into the `jobs` table of ht_device_kit.db (same dir) with
     a jobInfo JSON blob pointing at those two files, jobState=1 (pending).
  3. Either:
     - let the app discover the queued row, or
     - hand those staged files to the native SDK directly.

THIS SESSION'S TEST: pair a REAL captured sheet jpg (so we aren't also
validating an unbuilt compositor) with a FRESHLY GENERATED cut.plt from
plt_generator.py (alpha-erosion "shaving away", no calibration) for the exact
same project -- isolating whether our cut-generation logic alone produces a
good physical cut.

Safety:
  - Backs up ht_device_kit.db before writing (once per run, timestamped).
  - Requires --confirm to actually write the DB row (real printer trigger!).
  - Without --confirm, stages files and exits -- nothing touches the live DB.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

try:
    from . import plt_native
    from . import plt_generator as gen
    from . import render_sheet
except ImportError:
    import plt_native
    import plt_generator as gen
    import render_sheet

HERE = Path(__file__).resolve().parent
CONTAINER = Path(
    "~/Library/Containers/com.hannto.photomacos/Data/Library"
).expanduser()
APP_SUPPORT = CONTAINER / "Application Support/com.hannto.photomacos"
DB_PATH = APP_SUPPORT / "ht_device_kit.db"

# --- confirmed live identifiers (see ht_device_kit.db `devices` table) ---
# This is the userId whose on-disk folder actually exists (the other device
# row's userId dir is long gone) -- i.e. the currently-active account/device.
ACTIVE_USER_ID = "189147c2307411f19318fe3844b66892"
DID = "1121LW62102WQ"
MEDIA_SIZE = 5013
MEDIA_TYPE = 2030
JOB_TYPE = 600


@dataclass
class StagedJob:
    job_id: int
    jobdir: Path
    job_info: dict
    db_row_id: int | None = None
    backup_path: Path | None = None


def backup_db() -> Path:
    ts = time.strftime("%Y%m%d_%H%M%S")
    dest = DB_PATH.parent / f"ht_device_kit.db.bak.{ts}"
    shutil.copy2(DB_PATH, dest)
    return dest


def _generate_cut_python(canvas_json: Path, plt_path: Path, element_index: int) -> str:
    return gen.generate(canvas_json, plt_path, element_index=element_index)


def _generate_cut_native(
    canvas_json: Path,
    plt_path: Path,
    element_index: int,
    native_config_json: Path | None,
    native_dilation: float,
    native_kp: float,
) -> str:
    _, el, png_path = gen.load_element(canvas_json, element_index)
    text = plt_native.generate_from_file(
        image_path=png_path,
        config_json=native_config_json.read_text() if native_config_json else None,
        media_type=MEDIA_TYPE,
        dilation=native_dilation,
        angle=float(el.get("rotation", 0.0)),
        kp=native_kp,
    )
    plt_path.write_text(text)
    return text


def stage_job(
    source_jpg: Path | None,
    canvas_json: Path,
    element_index: int = 0,
    generator: str = "python",
    native_config_json: Path | None = None,
    native_dilation: float = -1.0,
    native_kp: float = 42.0,
    render_source: bool = False,
) -> tuple[int, Path]:
    """Generate cut.plt for canvas_json's element, copy source_jpg alongside
    it into a fresh printJob/<jobId>/ folder. Returns (jobId, jobdir)."""
    job_id = int(time.time() * 1000)
    jobdir = APP_SUPPORT / ACTIVE_USER_ID / "printJob" / str(job_id)
    jobdir.mkdir(parents=True, exist_ok=True)

    dest_jpg = jobdir / f"{job_id}.jpg"
    if render_source:
        render_sheet.render_sheet(canvas_json=canvas_json, out_path=dest_jpg)
    else:
        if source_jpg is None:
            raise FileNotFoundError("source jpg is required unless render_source=True")
        shutil.copy2(source_jpg, dest_jpg)

    plt_path = jobdir / "cut.plt"
    if generator == "native":
        text = _generate_cut_native(
            canvas_json=canvas_json,
            plt_path=plt_path,
            element_index=element_index,
            native_config_json=native_config_json,
            native_dilation=native_dilation,
            native_kp=native_kp,
        )
    else:
        text = _generate_cut_python(canvas_json, plt_path, element_index)
    print(f"  staged jpg  -> {dest_jpg}  ({dest_jpg.stat().st_size} bytes)")
    print(f"  staged plt  -> {plt_path}  ({len(text)} bytes)")
    return job_id, jobdir


def build_job_info(job_id: int, jobdir: Path, *, copies: int = 1) -> dict:
    return {
        "uid": ACTIVE_USER_ID,
        "did": DID,
        "mediaSize": MEDIA_SIZE,
        "mediaType": MEDIA_TYPE,
        "jobType": JOB_TYPE,
        "copies": max(1, int(copies)),
        "filePath": str(jobdir / f"{job_id}.jpg"),
        "pltPath": str(jobdir / "cut.plt"),
        "state": None,
        "jobState": 1,
    }


def insert_job_row(
    job_info: dict,
    confirm: bool,
    *,
    preview_sql: bool = True,
) -> tuple[int | None, Path | None]:
    now_ms = int(time.time() * 1000)
    sql = (
        "INSERT INTO jobs (job_id, user_id, create_time, update_time, jobInfo) "
        "VALUES (NULL, ?, ?, ?, ?);"
    )
    params = (ACTIVE_USER_ID, now_ms, now_ms, json.dumps(job_info))

    if preview_sql:
        print("\n--- SQL that will be executed against ht_device_kit.db ---")
        print(sql)
        print(f"params: user_id={ACTIVE_USER_ID}  create_time=update_time={now_ms}")
        print(f"jobInfo: {json.dumps(job_info, indent=2)}")

    if not confirm:
        if preview_sql:
            print("\n(dry run -- pass --confirm to actually insert this row and "
                  "trigger a real print)")
        return None, None

    backup = backup_db()
    print(f"\nbacked up DB -> {backup}")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        row_id = cur.lastrowid
    finally:
        conn.close()
    print("INSERTED job row. The app should pick it up within ~10-15s if it's "
          "running and the printer is online.")
    return row_id, backup


def create_job(
    source_jpg: Path | None,
    canvas_json: Path,
    element_index: int = 0,
    confirm: bool = False,
    generator: str = "python",
    native_config_json: Path | None = None,
    native_dilation: float = -1.0,
    native_kp: float = 42.0,
    preview_sql: bool = True,
    render_source: bool = False,
) -> StagedJob:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"jobs DB not found: {DB_PATH}")
    if not render_source and (source_jpg is None or not source_jpg.exists()):
        raise FileNotFoundError(f"source jpg not found: {source_jpg}")
    if not canvas_json.exists():
        raise FileNotFoundError(f"canvas.json not found: {canvas_json}")

    source_label = "rendered-from-canvas" if render_source else source_jpg.name
    print(f"staging job (canvas={canvas_json.name}, jpg={source_label}) ...")
    job_id, jobdir = stage_job(
        source_jpg,
        canvas_json,
        element_index,
        generator=generator,
        native_config_json=native_config_json,
        native_dilation=native_dilation,
        native_kp=native_kp,
        render_source=render_source,
    )
    job_info = build_job_info(job_id, jobdir)
    db_row_id, backup_path = insert_job_row(
        job_info,
        confirm=confirm,
        preview_sql=preview_sql,
    )
    return StagedJob(
        job_id=job_id,
        jobdir=jobdir,
        job_info=job_info,
        db_row_id=db_row_id,
        backup_path=backup_path,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--canvas-json", type=Path,
                     default=HERE / "samples" / "project" / "canvas.json",
                     help="project canvas.json to generate cut.plt from")
    ap.add_argument("--element-index", type=int, default=0)
    ap.add_argument("--source-jpg", type=Path,
                     default=HERE / "samples" / "ground_truth" / "latest_temporary"
                     / "1783478724472.jpg",
                     help="sheet jpg to pair with the generated cut.plt "
                          "(default: the REAL captured jpg for the same "
                          "project, so only cut-generation is under test)")
    ap.add_argument(
        "--render-source",
        action="store_true",
        help="render the sheet jpg from canvas.json assets instead of copying --source-jpg",
    )
    ap.add_argument("--confirm", action="store_true",
                     help="actually write the DB row (real print trigger). "
                          "Without this flag, only stages files + prints the "
                          "SQL as a dry run.")
    ap.add_argument(
        "--generator",
        choices=("python", "native"),
        default="python",
        help="cut.plt generator backend; keep python as the default until the native path is physically validated",
    )
    ap.add_argument(
        "--native-config-json",
        type=Path,
        default=None,
        help="optional JSON file passed directly to libplt_generator.dylib when --generator=native",
    )
    ap.add_argument(
        "--native-dilation",
        type=float,
        default=-1.0,
        help="native generator dilation parameter (see libplt_generator log: dilation, angle, media_type, kp)",
    )
    ap.add_argument(
        "--native-kp",
        type=float,
        default=42.0,
        help="native generator kp parameter (default observed from real PLT headers/logs)",
    )
    args = ap.parse_args()
    try:
        create_job(
            source_jpg=args.source_jpg,
            canvas_json=args.canvas_json,
            element_index=args.element_index,
            confirm=args.confirm,
            generator=args.generator,
            native_config_json=args.native_config_json,
            native_dilation=args.native_dilation,
            native_kp=args.native_kp,
            render_source=args.render_source,
        )
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
