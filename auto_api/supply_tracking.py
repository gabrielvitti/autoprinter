"""Track a local 32-sheet Liene supply cycle."""
from __future__ import annotations

from contextlib import closing
from dataclasses import astuple, dataclass
from os import SEEK_END
from pathlib import Path
import sqlite3

try:
    from . import queue_monitor
except ImportError:  # run as a script
    import queue_monitor


STATE_PATH = Path("~/.liene_bot/supply_usage.sqlite3").expanduser()
PAPER_WARNING = 16
INK_WARNING = 32
PAPER_OUT = 5401
INK_OUT = 8101
PRINTING_FIRST_PASS = (40, 3018)
EJECTING = (40, 3031)
EJECTED = {(20, 2000), (40, 2000)}
WARNING_MESSAGES = {
    "paper": f"Paper is running low. Starting sheet {PAPER_WARNING}. Refill the paper tray soon.",
    "ink": f"Ink is running low. Starting sheet {INK_WARNING}. Replace the ribbon soon.",
}


@dataclass
class SupplyUsage:
    position: int | None = None
    log_name: str = ""
    offset: int = 0
    ejecting: bool = False
    warned: bool = False

    def record_refill(self, supply: str) -> None:
        if supply in {"ink", "both"}:
            self.position = 0
            self.warned = False
        elif supply == "paper" and self.position != 0:
            # At the cycle boundary, paper can run out just before or after
            # the ribbon. Keep the new cycle at zero in either order.
            self.position = PAPER_WARNING
            self.warned = False

    def observe(self, status: queue_monitor.DeviceStatusSnapshot) -> list[str]:
        if status.printer_state is None or status.printer_sub_state is None:
            return []
        codes = status.alert_codes()
        if INK_OUT in codes:
            self.record_refill("ink")
        elif PAPER_OUT in codes:
            self.record_refill("paper")

        device_state = (status.printer_state, status.printer_sub_state)
        # The next 2000 status after ejection marks one finished sheet, even
        # if this is a middle copy and the printer stays in its busy state.
        completed = self.ejecting and device_state in EJECTED
        self.ejecting = device_state == EJECTING
        if completed:
            self.position = ((self.position or 0) + 1) % INK_WARNING
            self.warned = False
        if device_state != PRINTING_FIRST_PASS or self.warned:
            return []

        if self.position == PAPER_WARNING - 1:
            self.warned = True
            return ["paper"]
        if self.position == INK_WARNING - 1:
            self.warned = True
            return ["ink"]
        return []


class SupplyTracker:
    def __init__(self, state_path: Path = STATE_PATH, log_dir: Path = queue_monitor.APP_LOG_DIR):
        self.state_path = state_path
        self.log_dir = log_dir

    def update(self, *, refilled: str | None = None) -> tuple[SupplyUsage, list[str]]:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.state_path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS supply_cycle (
                id INTEGER PRIMARY KEY CHECK (id = 1), position INTEGER,
                log_name TEXT NOT NULL, offset INTEGER NOT NULL,
                ejecting INTEGER NOT NULL, warned INTEGER NOT NULL
            )""")
            saved = db.execute("SELECT position, log_name, offset, ejecting, warned FROM supply_cycle WHERE id = 1").fetchone()
            usage = SupplyUsage(*saved) if saved else SupplyUsage()
            warnings = self._read_new_statuses(usage, announce=saved is not None)

            if refilled:
                usage.record_refill(refilled)

            values = astuple(usage)
            if values != saved:
                db.execute("INSERT OR REPLACE INTO supply_cycle VALUES (1, ?, ?, ?, ?, ?)", values)
        return usage, [] if refilled else [WARNING_MESSAGES[supply] for supply in warnings]

    def _read_new_statuses(self, usage: SupplyUsage, *, announce: bool) -> list[str]:
        warnings = []
        for path in sorted(self.log_dir.glob("liene_photo_pc_*.log")):
            if path.name < usage.log_name:
                continue
            try:
                with path.open("rb") as log:
                    offset = usage.offset if path.name == usage.log_name else 0
                    if offset and log.seek(0, SEEK_END) < offset:
                        # Liene can reopen the same log after a restart.
                        offset = 0
                    log.seek(offset)
                    while line := log.readline():
                        if not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        if b"op=getDeviceStatus " not in line:
                            continue
                        status = queue_monitor.parse_device_status(line.decode("utf-8", errors="replace"))
                        if status is not None:
                            triggered = usage.observe(status)
                            if announce:
                                warnings.extend(triggered)
            except FileNotFoundError:
                # Log retention can remove a rotated file between glob and open.
                continue
            usage.log_name = path.name
            usage.offset = offset
        return warnings
