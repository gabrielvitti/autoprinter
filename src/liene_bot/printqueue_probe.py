from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional


class PrintQueueProbe:
    """Background probe that snapshots the Liene Photo print queue.

    Modern Liene builds route each print through the app's sandbox container:
    the jpg + ``cut.plt`` pair is written under
    ``<deviceID>/printJob/<jobId>/`` and a row is inserted into the
    ``jobs`` table of ``ht_device_kit.db``. The device-kit then streams the job
    to the WiFi printer. We poll rapidly, recursively copy every new job file,
    and snapshot the ``jobs`` table on every change so we can learn the exact
    trigger schema and eventually inject print jobs directly.
    """

    JOB_GLOBS = ("*.jpg", "*.jpeg", "*.plt", "*.json")

    def __init__(
        self,
        watch_dirs: Iterable[str],
        dest: str,
        logger,
        poll_seconds: float = 0.3,
        jobs_db: Optional[str] = None,
    ) -> None:
        self.watch_dirs: List[Path] = [Path(d).expanduser() for d in watch_dirs]
        self.dest = Path(dest).expanduser()
        self.logger = logger
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.jobs_db: Optional[Path] = Path(jobs_db).expanduser() if jobs_db else None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_queue: dict[str, str] = {}
        self._seen_files: set[tuple] = set()
        self._last_jobs: Optional[str] = None
        self._start_ts = 0.0

    def start(self) -> None:
        self.dest.mkdir(parents=True, exist_ok=True)
        (self.dest / "files").mkdir(exist_ok=True)
        self._start_ts = time.time()
        # One-time baseline: copy whatever job files already exist so we have
        # concrete .jpg/.plt examples to study right away.
        self._capture_baseline()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self.logger.info(f"PRINTQUEUE_PROBE: capturing queue activity to {self.dest}")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _capture_baseline(self) -> None:
        base = self.dest / "baseline_samples"
        for d in self.watch_dirs:
            if not d.is_dir():
                continue
            for pattern in self.JOB_GLOBS:
                for f in d.rglob(pattern):
                    try:
                        base.mkdir(exist_ok=True)
                        shutil.copy2(f, base / f.name)
                    except OSError:
                        continue

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception as exc:  # never let the probe crash a print run
                self.logger.warning(f"PRINTQUEUE_PROBE: scan error: {exc}")
            self._stop.wait(self.poll_seconds)

    def _scan_once(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self._capture_jobs_db(ts)
        for d in self.watch_dirs:
            if not d.is_dir():
                continue
            self._capture_queue(d, ts)
            self._capture_new_files(d, ts)

    def _capture_jobs_db(self, ts: str) -> None:
        """Snapshot the ht_device_kit ``jobs`` table whenever it changes.

        This is the actual print trigger on modern builds: a row here (with a
        ``jobInfo`` JSON pointing at the jpg + plt) is what makes the device-kit
        stream a job to the printer. Capturing every change lets us see the full
        lifecycle (insert -> jobState transitions -> deletion).
        """
        if not self.jobs_db or not self.jobs_db.is_file():
            return
        try:
            con = sqlite3.connect(
                f"file:{self.jobs_db}?mode=ro", uri=True, timeout=0.5
            )
            try:
                rows = con.execute(
                    "SELECT db_id, job_id, create_time, update_time, jobInfo "
                    "FROM jobs ORDER BY db_id"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return
        snapshot = json.dumps(rows, ensure_ascii=False)
        if snapshot == self._last_jobs:
            return
        self._last_jobs = snapshot
        try:
            (self.dest / f"{ts}_jobs.json").write_text(snapshot)
        except OSError:
            return
        self.logger.info(
            f"PRINTQUEUE_PROBE: jobs table changed ({len(rows)} row(s)): "
            f"{snapshot[:900]}"
        )

    def _capture_queue(self, d: Path, ts: str) -> None:
        q = d / "printqueue.json"
        if not q.is_file():
            return
        try:
            content = q.read_text(errors="replace")
        except OSError:
            return
        if content == self._last_queue.get(str(q)):
            return
        self._last_queue[str(q)] = content
        try:
            (self.dest / f"{ts}_printqueue.json").write_text(content)
        except OSError:
            return
        stripped = content.strip()
        if stripped and stripped != "[]":
            self.logger.info(
                f"PRINTQUEUE_PROBE: NON-EMPTY queue captured: {stripped[:800]}"
            )

    def _capture_new_files(self, d: Path, ts: str) -> None:
        for pattern in self.JOB_GLOBS:
            for f in d.rglob(pattern):
                if f.name == "printqueue.json":
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                key = (str(f), st.st_size, int(st.st_mtime))
                if key in self._seen_files:
                    continue
                self._seen_files.add(key)
                # Only capture files that appeared/changed after we started, so
                # pre-existing files don't get re-copied on every run.
                if st.st_mtime < self._start_ts:
                    continue
                try:
                    shutil.copy2(f, self.dest / "files" / f"{ts}_{f.name}")
                    self.logger.info(f"PRINTQUEUE_PROBE: captured job file {f.name}")
                except OSError:
                    continue
