#!/usr/bin/env python3
"""Standalone monitor for the Liene Photo print-job queue.

Polls the ``jobs`` table of the app's ``ht_device_kit.db`` and prints/logs a
line every time a job's ``jobState`` (or any field) changes. Use this to learn
what the numeric states mean: queue up several prints in the Liene app and
watch the transitions, e.g. ``1`` (queued?) -> ``2`` (printing) -> ``?`` (done)
and whatever a failure looks like.

Runs independently of liene_bot, so you can drive prints by hand in the app.
Every change is appended to a dated log under the capture dest so the history
is retained for study (default retention: 7 days).

Usage:
    python3 scripts/watch_print_jobs.py
    python3 scripts/watch_print_jobs.py --poll 0.2 --retention-days 7
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_DB = (
    "~/Library/Containers/com.hannto.photomacos/Data/Library/"
    "Application Support/com.hannto.photomacos/ht_device_kit.db"
)
DEFAULT_DEST = "~/Desktop/liene_printqueue_capture"

# Best-guess labels; refine these as we learn the real meanings.
STATE_LABELS = {
    0: "0(created?)",
    1: "1(queued?)",
    2: "2(printing?)",
    3: "3(done?)",
    4: "4(failed?)",
}


def label(state) -> str:
    try:
        return STATE_LABELS.get(int(state), f"{state}(?)")
    except (TypeError, ValueError):
        return f"{state}(?)"


def read_jobs(db: Path):
    """Return {db_id: jobInfo_dict} or None if the DB can't be read."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            rows = con.execute(
                "SELECT db_id, create_time, update_time, jobInfo FROM jobs "
                "ORDER BY db_id"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    out = {}
    for db_id, create_time, update_time, jobinfo in rows:
        try:
            info = json.loads(jobinfo)
        except (TypeError, ValueError):
            info = {"_raw": jobinfo}
        info["_create_time"] = create_time
        info["_update_time"] = update_time
        out[db_id] = info
    return out


def summarize(info: dict) -> str:
    return (
        f"state={label(info.get('jobState'))} "
        f"copies={info.get('copies')} "
        f"uid={str(info.get('uid'))[:8]} "
        f"upd={info.get('_update_time')}"
    )


def prune_old_logs(log_dir: Path, retention_days: int) -> None:
    if retention_days <= 0:
        return
    cutoff = datetime.now() - timedelta(days=retention_days)
    for f in log_dir.glob("jobs_monitor_*.log"):
        try:
            if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
                f.unlink()
        except OSError:
            continue


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB, help="path to ht_device_kit.db")
    ap.add_argument("--dest", default=DEFAULT_DEST, help="where to write logs")
    ap.add_argument("--poll", type=float, default=0.3, help="poll seconds")
    ap.add_argument("--retention-days", type=int, default=7)
    args = ap.parse_args()

    db = Path(args.db).expanduser()
    dest = Path(args.dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    prune_old_logs(dest, args.retention_days)

    poll = max(0.05, args.poll)
    prev: dict | None = None

    print(f"Watching jobs table: {db}")
    print(f"Logging changes to:  {dest}/jobs_monitor_YYYY-MM-DD.log")
    print("Queue prints in the Liene app now; Ctrl-C to stop.\n")

    def emit(msg: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        line = f"{stamp}  {msg}"
        print(line, flush=True)
        logf = dest / f"jobs_monitor_{datetime.now():%Y-%m-%d}.log"
        try:
            with logf.open("a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    while True:
        cur = read_jobs(db)
        if cur is not None:
            if prev is None:
                emit(f"START: {len(cur)} existing job row(s)")
                for db_id, info in cur.items():
                    emit(f"  existing db_id={db_id} {summarize(info)}")
            else:
                for db_id, info in cur.items():
                    if db_id not in prev:
                        emit(f"NEW    db_id={db_id} {summarize(info)}")
                    elif info != prev[db_id]:
                        old = prev[db_id]
                        os_, ns = old.get("jobState"), info.get("jobState")
                        if os_ != ns:
                            emit(
                                f"CHANGE db_id={db_id} "
                                f"{label(os_)} -> {label(ns)} | {summarize(info)}"
                            )
                        else:
                            emit(f"UPDATE db_id={db_id} {summarize(info)}")
                for db_id in prev:
                    if db_id not in cur:
                        emit(f"REMOVE db_id={db_id} (job row deleted)")
            prev = cur
        time.sleep(poll)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
