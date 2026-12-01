#!/usr/bin/env python3
"""Run the hands-off Liene print flow using the confirmed native submission path.

Flow:
  1. Stage <jobId>.jpg + cut.plt.
  2. Optionally insert a queue row for app-side visibility/debugging.
  3. Quit the Liene app so our external process can claim USB.
  4. Call the app's native SDK directly to create the print+cut job and stream
     one combined payload: PLT bytes first, JPG bytes second.
  5. Optionally relaunch the app afterward.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

try:
    from . import device_sdk_native, inject, resume_native
except ImportError:
    import device_sdk_native
    import inject
    import resume_native

APP_NAME = "Liene Photo"
APP_BUNDLE_ID = "com.hannto.photomacos"
DEFAULT_APP_PATH = Path("/Applications/Liene Photo.app")


@dataclass
class JobSnapshot:
    row_present: bool
    job_state: int | None
    jobdir_exists: bool


@dataclass
class PreparedJob:
    staged: inject.StagedJob
    db_row_id: int | None = None


@dataclass
class BatchItem:
    source_jpg: Path | None
    canvas_json: Path
    element_index: int
    generator: str
    native_config_json: Path | None
    native_dilation: float
    native_kp: float
    render_source: bool


def load_job_snapshot(db_path: Path, db_row_id: int, jobdir: Path) -> JobSnapshot:
    row_present = False
    job_state = None
    if db_path.exists():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = con.execute(
                "SELECT jobInfo FROM jobs WHERE db_id = ?",
                (db_row_id,),
            ).fetchone()
        finally:
            con.close()
        if row:
            row_present = True
            try:
                job_state = json.loads(row[0]).get("jobState")
            except (TypeError, json.JSONDecodeError):
                job_state = None
    return JobSnapshot(
        row_present=row_present,
        job_state=job_state,
        jobdir_exists=jobdir.exists(),
    )


def update_queue_row(db_row_id: int, device_job_id: int, job_state: int | None = None) -> None:
    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(str(inject.DB_PATH))
    try:
        row = conn.execute(
            "SELECT jobInfo FROM jobs WHERE db_id = ?",
            (db_row_id,),
        ).fetchone()
        if not row:
            return
        job_info = json.loads(row[0])
        if job_state is not None:
            job_info["jobState"] = job_state
        conn.execute(
            "UPDATE jobs SET job_id = ?, update_time = ?, jobInfo = ? WHERE db_id = ?",
            (device_job_id, now_ms, json.dumps(job_info), db_row_id),
        )
        conn.commit()
    finally:
        conn.close()


def is_app_running(bundle_id: str = APP_BUNDLE_ID) -> bool:
    proc = subprocess.run(
        ["osascript", "-e", f'application id "{bundle_id}" is running'],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "failed to query app state")
    return proc.stdout.strip().lower() == "true"


def wait_for_app_state(
    expected_running: bool,
    timeout: float,
    poll: float,
    bundle_id: str = APP_BUNDLE_ID,
) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_app_running(bundle_id=bundle_id) == expected_running:
            return
        time.sleep(poll)
    target = "running" if expected_running else "stopped"
    raise TimeoutError(f"{APP_NAME} did not become {target} within {timeout:.1f}s")


def quit_app(timeout: float, poll: float, bundle_id: str = APP_BUNDLE_ID) -> None:
    if not is_app_running(bundle_id=bundle_id):
        print(f"{APP_NAME} is not running.")
        return
    print(f"quitting {APP_NAME} ...")
    proc = subprocess.run(
        ["osascript", "-e", f'tell application id "{bundle_id}" to quit'],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0 and is_app_running(bundle_id=bundle_id):
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"osascript quit failed: {detail}")
    wait_for_app_state(expected_running=False, timeout=timeout, poll=poll, bundle_id=bundle_id)


def launch_app(
    app_path: Path,
    timeout: float,
    poll: float,
    bundle_id: str = APP_BUNDLE_ID,
) -> None:
    if not app_path.exists():
        raise FileNotFoundError(f"app bundle not found: {app_path}")
    print(f"relaunching {APP_NAME} ...")
    proc = subprocess.run(["open", "-a", str(app_path)], text=True, capture_output=True)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"open failed: {detail}")
    wait_for_app_state(expected_running=True, timeout=timeout, poll=poll, bundle_id=bundle_id)


def parse_args() -> argparse.Namespace:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--batch-json",
        type=Path,
        default=None,
        help="JSON array/object describing multiple jobs to submit sequentially in one run",
    )
    ap.add_argument(
        "--canvas-json",
        type=Path,
        default=here / "samples" / "project" / "canvas.json",
        help="project canvas.json used to generate cut.plt",
    )
    ap.add_argument("--element-index", type=int, default=0)
    ap.add_argument(
        "--source-jpg",
        type=Path,
        default=here / "samples" / "ground_truth" / "latest_temporary" / "1783478724472.jpg",
        help="sheet jpg paired with the generated cut.plt",
    )
    ap.add_argument(
        "--render-source",
        action="store_true",
        help="render the sheet jpg from canvas.json assets instead of copying --source-jpg",
    )
    ap.add_argument("--confirm", action="store_true", help="perform the real native print submission")
    ap.add_argument(
        "--queue-db",
        action="store_true",
        help="also insert a queue row into ht_device_kit.db for app-side visibility",
    )
    ap.add_argument(
        "--generator",
        choices=("python", "native"),
        default="python",
        help="cut.plt generator backend",
    )
    ap.add_argument("--native-config-json", type=Path, default=None)
    ap.add_argument("--native-dilation", type=float, default=-1.0)
    ap.add_argument("--native-kp", type=float, default=42.0)
    ap.add_argument(
        "--dylib",
        type=Path,
        default=None,
        help="optional override for libdevice_sdk.dylib",
    )
    ap.add_argument("--serial", default=resume_native.SERIAL)
    ap.add_argument("--app-path", type=Path, default=DEFAULT_APP_PATH)
    ap.add_argument("--quit-timeout", type=float, default=20.0)
    ap.add_argument("--startup-timeout", type=float, default=30.0)
    ap.add_argument("--poll", type=float, default=0.5)
    ap.add_argument("--usb-settle", type=float, default=1.5)
    ap.add_argument(
        "--keep-app-closed",
        action="store_true",
        help="do not relaunch the Liene app after native submission",
    )
    return ap.parse_args()


def load_batch_items(args: argparse.Namespace) -> list[BatchItem]:
    if args.batch_json is None:
        return [
            BatchItem(
                source_jpg=args.source_jpg,
                canvas_json=args.canvas_json,
                element_index=args.element_index,
                generator=args.generator,
                native_config_json=args.native_config_json,
                native_dilation=args.native_dilation,
                native_kp=args.native_kp,
                render_source=args.render_source,
            )
        ]

    payload = json.loads(args.batch_json.read_text())
    rows = payload["jobs"] if isinstance(payload, dict) and "jobs" in payload else payload
    if not isinstance(rows, list) or not rows:
        raise SystemExit("--batch-json must contain a non-empty array or an object with a jobs array")

    items: list[BatchItem] = []
    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise SystemExit(f"--batch-json item {idx} must be an object")
        render_source = bool(row.get("render_source", args.render_source))
        source_value = row.get("source_jpg", args.source_jpg)
        items.append(
            BatchItem(
                source_jpg=None if render_source and source_value is None else Path(source_value).expanduser(),
                canvas_json=Path(row.get("canvas_json", args.canvas_json)).expanduser(),
                element_index=int(row.get("element_index", args.element_index)),
                generator=str(row.get("generator", args.generator)),
                native_config_json=(
                    Path(row["native_config_json"]).expanduser()
                    if row.get("native_config_json") is not None
                    else args.native_config_json
                ),
                native_dilation=float(row.get("native_dilation", args.native_dilation)),
                native_kp=float(row.get("native_kp", args.native_kp)),
                render_source=render_source,
            )
        )
    return items


def stage_batch(items: list[BatchItem], queue_db: bool) -> list[PreparedJob]:
    prepared: list[PreparedJob] = []
    for idx, item in enumerate(items, start=1):
        staged = inject.create_job(
            source_jpg=item.source_jpg,
            canvas_json=item.canvas_json,
            element_index=item.element_index,
            confirm=False,
            generator=item.generator,
            native_config_json=item.native_config_json,
            native_dilation=item.native_dilation,
            native_kp=item.native_kp,
            preview_sql=queue_db,
            render_source=item.render_source,
        )
        prepared.append(PreparedJob(staged=staged))
        print(f"[{idx}/{len(items)}] staged job_id={staged.job_id} db_row_id={staged.db_row_id}")
    return prepared


def insert_queue_rows(prepared: list[PreparedJob]) -> None:
    for idx, job in enumerate(prepared, start=1):
        row_id, _backup = inject.insert_job_row(
            job.staged.job_info,
            confirm=True,
            preview_sql=False,
        )
        job.db_row_id = row_id
        print(f"[{idx}/{len(prepared)}] queue row inserted: db_row_id={row_id} job_id={job.staged.job_id}")


def submit_prepared_jobs(args: argparse.Namespace, prepared: list[PreparedJob]) -> None:
    for idx, job in enumerate(prepared, start=1):
        print(f"[{idx}/{len(prepared)}] submitting staged job_id={job.staged.job_id} ...")

        def on_progress(job_id: int, status: int, _ctx) -> None:
            print(
                f"[{idx}/{len(prepared)}] progress: staged_job_id={job.staged.job_id} "
                f"device_job_id={job_id} status={status}"
            )

        callback = device_sdk_native.CallbackFn(on_progress)
        submitted = device_sdk_native.submit_print_cut_job(
            jpg_path=job.staged.jobdir / f"{job.staged.job_id}.jpg",
            plt_path=job.staged.jobdir / "cut.plt",
            media_size=inject.MEDIA_SIZE,
            media_type=inject.MEDIA_TYPE,
            job_type=inject.JOB_TYPE,
            copies=int(job.staged.job_info.get("copies", 1)),
            channel=0,
            dylib=args.dylib,
            serial=args.serial,
            use_singleton=False,
            resume_first=True,
            progress_cb=callback,
        )
        print(
            f"[{idx}/{len(prepared)}] submit_print_cut_job: connect_rc={submitted.connect_rc} "
            f"create_rc={submitted.create_rc} connected={submitted.connected} "
            f"device_job_id={submitted.device_job_id} "
            f"print_bytes={submitted.print_bytes} cut_bytes={submitted.cut_bytes}"
        )
        if job.db_row_id is not None and submitted.device_job_id > 0:
            update_queue_row(
                db_row_id=job.db_row_id,
                device_job_id=submitted.device_job_id,
                job_state=2,
            )
        if not submitted.success:
            raise SystemExit(
                f"native createPrintCutJob/sendJobData failed for staged job {job.staged.job_id}; "
                "batch stopped with later jobs unsent."
            )


def main() -> int:
    args = parse_args()
    items = load_batch_items(args)
    prepared = stage_batch(items, queue_db=args.queue_db)

    if not args.confirm:
        print("dry run only: files staged, no native printer submission attempted.")
        return 0

    quit_app(timeout=args.quit_timeout, poll=args.poll)
    if args.usb_settle > 0:
        print(f"waiting {args.usb_settle:.1f}s for USB release ...")
        time.sleep(args.usb_settle)

    try:
        if args.queue_db:
            insert_queue_rows(prepared)
        submit_prepared_jobs(args, prepared)
    finally:
        if not args.keep_app_closed:
            launch_app(
                app_path=args.app_path,
                timeout=args.startup_timeout,
                poll=args.poll,
            )
        else:
            print("app relaunch skipped by --keep-app-closed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
