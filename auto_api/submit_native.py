#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

try:
    from . import device_sdk_native, inject, resume_native
except ImportError:
    import device_sdk_native
    import inject
    import resume_native


APP_BUNDLE_ID = "com.hannto.photomacos"


@dataclass
class QueueJob:
    db_id: int
    job_id: int | None
    info: dict


def is_app_running(bundle_id: str = APP_BUNDLE_ID) -> bool:
    proc = subprocess.run(
        ["osascript", "-e", f'application id "{bundle_id}" is running'],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "failed to query app state")
    return proc.stdout.strip().lower() == "true"


def quit_app(bundle_id: str = APP_BUNDLE_ID) -> None:
    if not is_app_running(bundle_id=bundle_id):
        return
    proc = subprocess.run(
        ["osascript", "-e", f'tell application id "{bundle_id}" to quit'],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        if not is_app_running(bundle_id=bundle_id):
            return
        raise RuntimeError(proc.stderr.strip() or "failed to quit app")


def load_queue_job(db_row_id: int) -> QueueJob:
    con = sqlite3.connect(f"file:{inject.DB_PATH}?mode=ro", uri=True, timeout=1.0)
    try:
        row = con.execute(
            "SELECT db_id, job_id, jobInfo FROM jobs WHERE db_id = ?",
            (db_row_id,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        raise SystemExit(f"queue row not found: db_id={db_row_id}")
    info = json.loads(row[2])
    return QueueJob(db_id=row[0], job_id=row[1], info=info)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db-row-id", type=int, default=None)
    ap.add_argument("--jpg-path", type=Path, default=None)
    ap.add_argument("--plt-path", type=Path, default=None)
    ap.add_argument("--copies", type=int, default=None)
    ap.add_argument("--media-size", type=int, default=None)
    ap.add_argument("--media-type", type=int, default=None)
    ap.add_argument("--job-type", type=int, default=None)
    ap.add_argument("--channel", type=int, default=0)
    ap.add_argument("--serial", default=resume_native.SERIAL)
    ap.add_argument("--dylib", type=Path, default=None)
    ap.add_argument("--use-singleton", action="store_true")
    ap.add_argument("--quit-app", action="store_true")
    ap.add_argument("--resume-first", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    queue_job = load_queue_job(args.db_row_id) if args.db_row_id is not None else None

    jpg_path = args.jpg_path or (Path(queue_job.info["filePath"]) if queue_job else None)
    plt_path = args.plt_path or (Path(queue_job.info["pltPath"]) if queue_job else None)
    copies = args.copies if args.copies is not None else (queue_job.info.get("copies", 1) if queue_job else 1)
    media_size = args.media_size if args.media_size is not None else (queue_job.info.get("mediaSize") if queue_job else None)
    media_type = args.media_type if args.media_type is not None else (queue_job.info.get("mediaType") if queue_job else None)
    job_type = args.job_type if args.job_type is not None else (queue_job.info.get("jobType") if queue_job else None)

    if not jpg_path or not plt_path:
        raise SystemExit("must provide either --db-row-id or both --jpg-path and --plt-path")
    if media_size is None or media_type is None or job_type is None:
        raise SystemExit("must provide media/job parameters or load them from --db-row-id")
    if not jpg_path.exists():
        raise SystemExit(f"jpg not found: {jpg_path}")
    if not plt_path.exists():
        raise SystemExit(f"plt not found: {plt_path}")

    if args.quit_app:
        quit_app()

    def on_progress(job_id: int, status: int, _ctx) -> None:
        print(f"progress: device_job_id={job_id} status={status}")

    callback = device_sdk_native.CallbackFn(on_progress)
    result = device_sdk_native.submit_print_cut_job(
        jpg_path=jpg_path,
        plt_path=plt_path,
        media_size=int(media_size),
        media_type=int(media_type),
        job_type=int(job_type),
        copies=int(copies),
        channel=int(args.channel),
        dylib=args.dylib,
        serial=args.serial,
        use_singleton=args.use_singleton,
        resume_first=args.resume_first,
        progress_cb=callback,
    )

    print(
        f"submit_print_cut_job: connect_rc={result.connect_rc} "
        f"create_rc={result.create_rc} connected={result.connected} "
        f"device_job_id={result.device_job_id} "
        f"print_bytes={result.print_bytes} cut_bytes={result.cut_bytes}"
    )
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
